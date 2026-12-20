"""Relay accounts and New API/Sub2API import adapters.

Remembered passwords and browser sessions are stored in the private account
file so they can move with the existing WebDAV configuration bundle. Public
snapshots never expose those values.
"""

from __future__ import annotations

import copy
from contextlib import AbstractContextManager, contextmanager, nullcontext
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from http.client import HTTPException
from http.cookies import CookieError, SimpleCookie
import hashlib
import json
import math
import os
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from pathlib import Path
import random
import re
import ssl
import threading
import time
from typing import Any
from urllib.parse import quote, urljoin, urlsplit, urlunsplit
import urllib.error
import urllib.request
import uuid

from ...api_base import _NoRedirect, trust_context
from ...browser_identity import browser_request_headers
from ...public_names import imported_public_name
from ...webdav.core import SyncError as WebDAVError, WebDAVClient, WebDAVLoginLeaseBusy, WebDAVLoginLeaseError
from ..persistence import AtomicJSONStore, PersistenceError, read_bytes
from ._shared import (
    RemoteReadCapacityExceeded,
    RemoteReadDeadlineExceeded,
    run_bounded_remote_read,
)
from ..runtime_settings_schema import relay_balance_observation_epoch
from ..scheduled_tasks import RELAY_NEGATIVE_BALANCE, RELAY_SIGNED_IN_BALANCE, TaskResult, task_exception_detail
from ..security import safe_exception_message


DOMAIN_NAME = "relay_accounts"
ACCOUNT_TYPES = ("newapi", "sub2api")
_LOGIN_CHECK_FIELDS = ("login_status", "login_observed_at", "session_limit_at", "auto_login_unconfirmed")
_VERIFIED_LOGIN_FIELDS = (*_LOGIN_CHECK_FIELDS, "username", "user_id", "session", "session_issued_at", "last_updated_at")
# The page each station family serves one surface at, relative to the station's
# own origin.  This is a property of the family, so it lives here and nowhere
# else: every host that shows a station page reads the table from this domain
# (the snapshot publishes it, and Core's own browser sign-in resolves it here).
# A copy printed in each host is how the sign-in window drew a marketing home
# on the web host alone -- the macOS leaf had been taught `/login`, Core never
# was -- and a station's `/` is its front door, not its form: measured on
# api.sisct2.xyz (2026-11-16), sub2api answers `/` with "立即开始" and puts the
# form one route further at `/login`.
STATION_SURFACES: dict[str, dict[str, str]] = {
    "newapi": {"sign_in": "login", "dashboard": "console", "usage_logs": "usage-logs"},
    "sub2api": {"sign_in": "login", "dashboard": "dashboard", "usage_logs": "usage"},
}
STATION_SURFACE_KINDS = ("sign_in", "dashboard", "usage_logs")
LOGIN_STATUSES = ("signed_out", "signed_in", "expired", "unknown")
RESOURCE_STATUSES = ("idle", "ready", "unavailable")
RESOURCE_ERRORS = ("none", "login_expired", "no_api_keys", "no_models", "unavailable")
PENDING_CLEANUP_KINDS = ("credentials",)
PENDING_OPERATION_KINDS = (
    "api_key_create",
    "api_key_update",
    "api_key_set_group",
    "api_key_set_enabled",
    "api_key_delete",
)
PENDING_OPERATION_STATES = (
    "staged",
    "remote_applied",
    "local_pending",
    "completed",
    "failed",
)
DEPENDENCY_POLICIES = ("delete_models", "detach", "detach_disabled", "rebind")
MAX_ACCOUNTS = 64
MAX_STATIONS = MAX_ACCOUNTS
MAX_PENDING_CLEANUPS = MAX_ACCOUNTS
# A removal tombstone outlives the row it names: it is what stops a sync from
# reinstating a station this machine has already deleted.  One per station and
# one per account, with the same ceiling as the rows themselves.
MAX_REMOVED_ROWS = MAX_ACCOUNTS + MAX_STATIONS
MAX_PENDING_OPERATIONS = 512
# API-key creates stay serial per station. One station returned 429 after ten
# creates in fourteen seconds, so each Apply sends at most eight and leaves a
# margin below that observed threshold. The HTTP client adds a gap between all
# requests to the origin.
MAX_CREATES_PER_APPLY = 8
#: How many times one journaled create may be reconciled before it is written
#: off.  A lost response leaves a create that may or may not exist on the
#: station: read the key list, and if the key is not there after this many
#: reads, it never was.  Keeping it pending forever is not caution, it is a
#: journal entry nothing can ever resolve -- measured on ai.api-server.cc
#: (2026-12-10) as seventy-five entries that survived every later Apply.
MAX_CREATE_RECONCILES = 3
#: How many times one journaled operation may be *sent* before it is written
#: off.  A send that raised without an answer may have landed, so the first few
#: go on to reconciliation; a station that keeps refusing this one operation is
#: not an unknown answer, it is a no, and the journal stops carrying it.
MAX_OPERATION_SENDS = 3

# How long one refused create keeps its batch from being sent again.
#
# A rate limit states its own window when it can, and that value wins.  When it
# does not, this is the pause: the upstream budget refills over an hour, so
# retrying inside minutes only spends more of it.  A ban is not a window -- it
# lasts until an administrator lifts it -- so it is stamped far enough out that
# the unattended alignment stops asking, and the pane's own Apply clears the
# stamp once a person asks again.
DEFAULT_CREATE_REFUSAL_SECONDS = 15 * 60
CREATE_BANNED_SECONDS = 24 * 60 * 60
MAX_MODELS = 512
MAX_RESOURCES = 256
MAX_RESOURCE_ID = 128
MAX_GROUPS = 256
MAX_GROUP_ID = 160
# A New API fork resolves the ``New-Api-User`` header as a decimal integer, so
# this is a digit string bounded well inside a 64-bit primary key.
MAX_STATION_USER_ID = 32
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
# One write attempt keeps the long bound: a mutation is never replayed, so it
# has exactly one chance to finish.
REQUEST_TIMEOUT_SECONDS = 12.0
# A read the station drops (the connection stalls instead of answering) is how
# a relay commonly fails, and a GET is safe to send again: each attempt gets a
# longer bound — the first short, so a dropped connection costs seconds instead
# of a write-sized wait, and never more than the write bound in total. Measured
# against a station that stalled most new connections while a healthy answer
# arrived in 0.25 s, three attempts turn "one dropped connection = 12 s and a
# failed refresh" into "one dropped connection = ~2 s and the same answer".
READ_ATTEMPT_SECONDS = (2.0, 3.0, 4.0)
# Documentary reads — the balance, the session probe, the per-group rate
# table that sits on top of the group list, and a single key's own gateway
# catalog — never
# hold a refresh's round trip: one short attempt answers them, and a station
# that stalls on one loses only that summary, never the key list the refresh is
# for.
OPTIONAL_READ_TIMEOUT_SECONDS = 2.0
# Resource-key material is part of one Get Models action. Bound its wall time
# too; the per-socket attempt schedule below cannot stop a slow-drip response.
MODEL_LIST_KEY_READ_WALL_TIMEOUT_SECONDS = 15.0
OPTIONAL_READ_PATHS = frozenset(
    {
        "/api/user/self",
        "/api/status",
        "/api/v1/user/profile",
        "/api/v1/auth/me",
        "/api/v1/groups/rates",
        # A stalled catalog does not fail the entire key refresh.
        "/v1/models",
    }
)
# Only the balance sweep across stations uses a pool.
RESOURCE_REFRESH_MAX_WORKERS = 8
# Requests for one station remain strictly serial, with a small random gap that
# keeps normal sign-in responsive while preventing a burst of key/catalog calls.
RELAY_REQUEST_INTERVAL_SECONDS = (0.5, 1.0)
RELAY_RATE_LIMIT_FALLBACK_SECONDS = 60.0
# An ordinary refresh reuses a key's own answer within this window. 刷新
# (`force`) asks again, even if the key already answered with an empty list.
KEY_CATALOG_REUSE_SECONDS = 30 * 60
DETECTION_RESPONSE_BYTES = MAX_RESPONSE_BYTES
DETECTION_TIMEOUT_SECONDS = 3.0
# How long one balance observation answers for.  A pane entry probes the session
# and then refreshes the key list, and both ask the same profile: the second ask
# cannot learn anything the first did not state a second earlier.  The window is
# deliberately short -- a person pressing 刷新 a moment later is asking the
# station again, and that answer may not come from this one.
BALANCE_REUSE_SECONDS = 10.0
# The station's display unit (``/api/status`` -> ``quota_per_unit``) is site
# configuration rather than account state, so it is read once per origin and
# re-read after this long instead of beside every balance.
QUOTA_UNIT_REUSE_SECONDS = 300.0
_SECRET_FIELDS = frozenset(
    {
        "access_token",
        "api_key",
        "authorization",
        "cookie",
        "cookies",
        "password",
        "refresh_token",
        "secret",
        "token",
        "tokens",
    }
)


class RelayAccountsError(ValueError):
    """An error safe to return across the Core boundary."""


# A sentinel for one token field a station reported in a shape New API cannot
# store.  It is distinct from every legal value (including ``None`` and ``0``),
# so a caller can tell "the station did not report this" from "the station
# reported something broken".
_REJECT_FIELD = object()


class RelayTransportError(RelayAccountsError):
    """A request that never reached an answer, so a read may be sent again."""

    def __init__(self) -> None:
        super().__init__("Relay is unavailable")


class RelayRateLimitedError(RelayAccountsError):
    def __init__(self, retry_after: float) -> None:
        self.retry_after = retry_after
        super().__init__("Relay requests are temporarily rate limited")


class RelaySessionRejectedError(RelayAccountsError):
    """The station explicitly rejected the session presented to it."""

    def __init__(self) -> None:
        super().__init__("Relay login has expired")


class RelayVerificationRequiredError(RelayAccountsError):
    def __init__(self) -> None:
        super().__init__("Relay requires additional security verification")


class RelayOperationRefusedError(RelayAccountsError):
    """The station answered, and refused this one write.

    A refusal is the station's own decision, not an ambiguous transport result:
    a rate-limited create (429 ``API_KEY_CREATE_RATE_LIMITED``) and an account
    the station has stopped minting keys for (403 ``API_KEY_CREATE_BANNED``,
    "账号异常，请联系管理员解封") both answer with a reason.  Nothing about the
    request changes by sending it again, so a batch that treats this like a
    dropped connection re-sends every remaining create into the same wall --
    which is what turned one refusal into 61 journaled creates and the ban that
    followed them.

    ``code`` is the station's own error code when it named one, and
    ``retry_after`` is the pause the station asked for, in seconds, when it
    stated one.
    """

    def __init__(self, code: str = "", retry_after: float = 0.0) -> None:
        super().__init__("Relay refused the operation")
        self.code = code
        self.retry_after = retry_after

    @property
    def banned(self) -> bool:
        return self.code == "API_KEY_CREATE_BANNED"


class _RelayReadSuperseded(RelayAccountsError):
    """The selected account or session changed during a remote read."""

    def __init__(self) -> None:
        super().__init__("Relay account changed while the request was running")


class RelayLoginSaveError(RelayAccountsError):
    """The session was accepted, but its local write did not complete."""


class RelayResourceRemoved(RelayAccountsError):
    """The station answered its key list, and this key is not on it.

    Kept apart from every other unreadable key because the answers are
    opposite: a read nobody could make leaves a credential the app already
    holds usable, while a successful read that omits the key is the station
    stating the key is gone.  Reusing the stored value there keeps a dead route
    linked and reports success while every request fails upstream.
    """

    def __init__(self) -> None:
        super().__init__("Relay API key is unavailable")


class RelayLoginRefusedError(RelayAccountsError):
    """A sign-in this app must not retry, and must not record as 未登录.

    Two very different situations share this shape, and both mean the same
    thing to a caller: the station never rejected a *credential*, so the login
    observation on disk must stand exactly as it is and the pane has to name
    the reason instead of claiming the account is signed out.

    * the station caps this account's concurrent sessions and refused to mint
      another one (see :class:`RelaySessionLimitError`);
    * this app is deliberately not asking again yet (see
      :class:`RelayLoginBackoffError`).
    """

    def __init__(self, message: str) -> None:
        super().__init__(message)


class RelaySessionLimitError(RelayLoginRefusedError):
    """A station that refused a sign-in because the account is already signed in.

    The credential is not what the station rejected: the account holds as many
    concurrent sessions as the site allows, so re-authenticating from a
    remembered password can only be refused the same way.  Callers keep the
    login state they already have instead of recording a 未登录 the station
    never stated, and the pane names the reason rather than sending the user to
    retype a password that is fine.

    Repeated sign-ins are the usual way an account *reaches* the cap, so this
    refusal also starts the wait below: the one response that cannot help is
    asking again on the next entry, which is what a stuck pane would do.
    """

    def __init__(self) -> None:
        super().__init__("Relay login was refused because the account is signed in elsewhere")


class RelayLoginBackoffError(RelayLoginRefusedError):
    """A sign-in this app is holding back after one recent refusal.

    A refused sign-in says nothing new a second later: the station's own answer
    was just taken, and every retry costs another session issuance on an
    account whose session count is the thing that ran out.  The wait is a
    throttle on this app's own eagerness, never a verdict about the password.
    """

    def __init__(self, seconds: float | None = None) -> None:
        self.seconds = seconds
        message = "Relay login is waiting out a recent refusal before asking again"
        if isinstance(seconds, (int, float)) and seconds > 0:
            message = f"Relay login is waiting {math.ceil(seconds)}s before asking again"
        super().__init__(message)


class RelayLoginCoordinationError(RelayLoginRefusedError):
    """Automatic login was held back by shared-machine coordination."""

    def __init__(self, *, waiting: bool = False, detail: str = "") -> None:
        self.reason = "sync_waiting" if waiting else "sync_unavailable"
        super().__init__("Waiting for the shared relay session" if waiting else detail or "WebDAV login coordination is unavailable")


class RelayPasswordRejectedError(RelayAccountsError):
    """The station answered the login request and did not accept the credential."""


class RelayLoginIdentityError(RelayAccountsError):
    """The station refused the shape of the sign-in identity, not the password.

    sub2api signs in by email and validates that field before it looks at
    anything else, so an account name where an address belongs is answered 400
    with a field-validation sentence.  The distinction matters to the caller: a
    rejected password is a credential verdict worth backing off from, while this
    is a request this app can fix by asking for the address, and the station
    never judged the account at all.
    """


def _runtime_root(value: Path | str | None) -> Path:
    if value is not None:
        return Path(value).expanduser()
    configured = os.environ.get("LITELLM_RUNTIME_ROOT", "").strip() or os.environ.get(
        "YOUNG_ROUTER_HOME", ""
    ).strip()
    return Path(configured).expanduser() if configured else Path.home() / ".young-router"


def _text(value: object, label: str, *, limit: int = 240, required: bool = True) -> str:
    result = value.strip() if isinstance(value, str) else ""
    if (required and not result) or len(result.encode("utf-8")) > limit or any(char in result for char in "\x00\r\n"):
        raise RelayAccountsError(f"{label} is invalid")
    return result


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _session_event_stamp() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _observed_seconds_ago(value: object) -> float | None:
    """How long ago one stored observation was made, or None if it cannot say.

    The account pane's own re-check window reads the same value, so both sides
    agree on what "just observed" means.
    """

    observed = _updated_at(value)
    if not observed:
        return None
    try:
        timestamp = datetime.fromisoformat(observed.replace("Z", "+00:00"))
    except ValueError:
        return None
    return (datetime.now(timezone.utc) - timestamp).total_seconds()


def _updated_at(value: object, *, timespec: str = "seconds") -> str:
    if not isinstance(value, str) or not value.strip():
        return ""
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return ""
    if parsed.tzinfo is None:
        return ""
    return parsed.astimezone(timezone.utc).isoformat(timespec=timespec).replace("+00:00", "Z")


def _origin(value: object) -> str:
    raw = _text(value, "Relay origin", limit=2048)
    if "://" not in raw:
        raw = f"https://{raw.lstrip('/')}"
    try:
        parsed = urlsplit(raw)
    except ValueError:
        raise RelayAccountsError("Relay origin is invalid") from None
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
        raise RelayAccountsError("Relay origin is invalid")
    if parsed.query or parsed.fragment:
        raise RelayAccountsError("Relay origin is invalid")
    hostname = parsed.hostname.rstrip(".").lower()
    # Preserve the actual request host. A bare host may only redirect to www,
    # and authenticated station requests deliberately never follow redirects.
    loopback = hostname == "localhost" or hostname.endswith(".localhost") or hostname in {
        "127.0.0.1",
        "::1",
        "0:0:0:0:0:0:0:1",
    }
    if parsed.scheme != "https" and not loopback:
        raise RelayAccountsError("Relay origin must use HTTPS unless it is localhost")
    path_parts = [part for part in parsed.path.split("/") if part]
    # Pasted dashboard or API URLs should open the relay's browser site, not a
    # login endpoint or the OpenAI-compatible API route. Preserve an actual
    # deployment base path while trimming only universally known leaf paths.
    while path_parts and path_parts[-1].lower() in {"login", "signin", "sign-in", "dashboard", "v1"}:
        path_parts.pop()
    path = "/" + "/".join(path_parts) if path_parts else ""
    return urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))


def _api_base(value: object) -> str:
    """Normalize a relay API base while preserving its trailing ``/v1``."""

    raw = _text(value, "Relay API base", limit=2048)
    had_v1 = urlsplit(raw if "://" in raw else f"https://{raw.lstrip('/')}").path.rstrip("/").lower().endswith("/v1")
    origin = _origin(raw)
    return f"{origin}/v1" if had_v1 else origin


def _relay_api_base(value: object) -> str:
    """EVA's documented API host is separate from its browser dashboard."""
    base = _api_base(value)
    parsed = urlsplit(base)
    if parsed.hostname in {"eveapis.com", "www.eveapis.com"}:
        return urlunsplit((parsed.scheme, "api.eveapis.com", parsed.path, "", ""))
    return base


def normalize_relay_origin(value: object) -> str:
    """Return the one persisted origin spelling used by relay surfaces."""

    return _origin(value)


def _origin_key(value: str) -> tuple[str, str, int | None] | None:
    """Return a normalized origin tuple without preserving a response URL."""

    try:
        parsed = urlsplit(value)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            return None
        scheme = parsed.scheme.lower()
        port = parsed.port
        if (scheme == "https" and port == 443) or (scheme == "http" and port == 80):
            port = None
        hostname = parsed.hostname.rstrip(".").lower()
        return (scheme, hostname, port)
    except ValueError:
        return None


def station_surface_path(account_type: object, surface: object) -> str:
    """The path one station family serves a surface at, or "".

    A pending account has no family yet ("" and "auto" both mean "settle it
    from the station's own answer"), so an unknown type is answered by the
    path every family agrees on -- which is exactly the case for the sign-in
    form, where both families say `login`.  A surface they disagree on
    (the dashboard) has no family-free answer and returns nothing rather than
    picking one of them.
    """

    family = account_type if isinstance(account_type, str) else ""
    stated = STATION_SURFACES.get(family, {}).get(surface if isinstance(surface, str) else "", "")
    if stated:
        return stated
    agreed = {
        above[surface]
        for above in STATION_SURFACES.values()
        if isinstance(surface, str) and above.get(surface)
    }
    return agreed.pop() if len(agreed) == 1 else ""


def station_surface_address(origin: str, surface: object, account_type: object) -> str:
    """One surface's address for a station origin, never a bare origin.

    A station whose origin already carries the leaf (a pasted dashboard URL
    that kept its base path) is not given it twice.
    """

    raw_base = str(origin).strip()
    if not raw_base:
        return ""
    base = _origin(raw_base).rstrip("/")
    path = station_surface_path(account_type, surface).strip("/")
    if not base or not path:
        return base
    if base.rstrip("/").endswith("/" + path):
        return base
    return f"{base}/{path}"


def _relay_endpoint(origin: str, path: str) -> str:
    """Build one fixed relay endpoint without allowing an origin escape."""

    if (
        not isinstance(path, str)
        or not path.startswith("/")
        or path.startswith("//")
        or "://" in path
        or "\x00" in path
    ):
        raise RelayAccountsError("Relay detection endpoint is invalid")
    normalized = _origin(origin)
    endpoint = urljoin(normalized.rstrip("/") + "/", path.lstrip("/"))
    if _origin_key(endpoint) != _origin_key(normalized):
        raise RelayAccountsError("Relay detection endpoint is invalid")
    return endpoint


def _contains_secret(value: object, *, key: str = "") -> bool:
    normalized = key.strip().lower().replace("-", "_")
    if normalized == "remember_password":
        return False
    if normalized in _SECRET_FIELDS or any(marker in normalized for marker in ("password", "cookie", "token", "secret")):
        return True
    if isinstance(value, Mapping):
        return any(_contains_secret(item, key=str(name)) for name, item in value.items())
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return any(_contains_secret(item) for item in value)
    return False


def _account_id(value: object) -> str:
    result = _text(value, "Relay account", limit=96)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,95}", result):
        raise RelayAccountsError("Relay account is invalid")
    return result


def _station_id(value: object) -> str:
    result = _text(value, "Relay station", limit=96)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,95}", result):
        raise RelayAccountsError("Relay station is invalid")
    return result


def _operation_id(value: object) -> str:
    result = _text(value, "Relay operation", limit=96)
    if not re.fullmatch(r"op-[A-Za-z0-9][A-Za-z0-9._-]{0,92}", result):
        raise RelayAccountsError("Relay operation is invalid")
    return result


def _dependency_policy(value: object, *, default: str = "detach") -> str:
    result = str(value or default).strip().lower().replace("-", "_")
    if result not in DEPENDENCY_POLICIES:
        raise RelayAccountsError("Relay dependency policy is invalid")
    return result


def _station_name(value: object, fallback: str = "") -> str:
    result = value.strip() if isinstance(value, str) else ""
    if not result:
        result = fallback.strip()
    if not result or len(result.encode("utf-8")) > 160 or any(char in result for char in "\x00\r\n"):
        raise RelayAccountsError("Relay station name is invalid")
    return result


def _username_key(value: object) -> str:
    """How two usernames are compared: the same person, whatever the case."""

    return str(value or "").strip().casefold()


def _station_origin_key(value: str) -> str:
    """Canonical identity for one relay deployment base URL.

    Group identity lower-cases hosts, removes the www alias and default ports,
    and trims a trailing slash so equivalent base URLs share one station.
    """

    normalized = _origin(value)
    parsed = urlsplit(normalized)
    identity = _origin_key(normalized)
    if identity is None:
        raise RelayAccountsError("Relay origin is invalid")
    scheme, hostname, port = identity
    hostname = hostname.removeprefix("www.")
    if ":" in hostname and not hostname.startswith("["):
        hostname = f"[{hostname}]"
    netloc = hostname if port is None else f"{hostname}:{port}"
    path = parsed.path.rstrip("/")
    return urlunsplit((scheme, netloc, path, "", ""))


def _station_display_name(origin: str) -> str:
    parsed = urlsplit(origin)
    hostname = (parsed.hostname or "").strip().rstrip(".")
    if hostname:
        return hostname
    return origin


def _label_is_station_origin(label: object, origin: object) -> bool:
    """Whether an account label is only another spelling of its station URL.

    Account labels are user-facing metadata, not a second URL store.  Older
    records used the URL as the label, so a station rename left a stale
    ``https://www.example`` string behind even after the station origin was
    canonicalized.  Only labels that parse to the same station identity are
    eligible for repair; ordinary names remain user-owned.
    """

    if not isinstance(label, str) or not label.strip() or not isinstance(origin, str) or not origin.strip():
        return False
    raw = label.strip()
    # A bare host is still an URL-shaped label, while a normal name such as
    # "Relay" is not treated as one unless it resolves to the station itself.
    candidate = raw if "://" in raw else f"https://{raw.lstrip('/')}"
    try:
        parsed = urlsplit(candidate)
    except ValueError:
        return False
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or parsed.path.strip("/")
    ):
        return False
    try:
        return _station_origin_key(candidate) == _station_origin_key(str(origin))
    except RelayAccountsError:
        return False


def _account_label_for_station(label: object, station: Mapping[str, str]) -> str:
    """Repair only a URL-shaped account label while retaining normal names."""

    value = label.strip() if isinstance(label, str) else ""
    if not _label_is_station_origin(value, station.get("origin", "")):
        return value
    station_name = str(station.get("name", "")).strip()
    if station_name and not _label_is_station_origin(station_name, station.get("origin", "")):
        return station_name
    return _station_display_name(str(station.get("origin", "")))


def _private_station(
    raw: Mapping[str, Any],
    *,
    fallback_name: str = "",
    fallback_type: str = "",
) -> dict[str, str]:
    station_type = str(raw.get("type", raw.get("station_type", fallback_type)))
    if station_type not in ACCOUNT_TYPES:
        raise RelayAccountsError("Relay station type is invalid")
    origin_value = raw.get("origin", raw.get("base_url"))
    origin = _origin(origin_value)
    name = _station_name(raw.get("name", raw.get("label", "")), fallback_name or _station_display_name(origin))
    return {
        "id": _station_id(raw.get("id")),
        "name": name,
        "origin": origin,
        "type": station_type,
    }


def _station_user_id(value: object) -> str:
    """Validate one station account id used by the ``New-Api-User`` header.

    A New API fork resolves the header with ``strconv.Atoi`` and then compares
    it to the session's own user, so the only value that can ever work is the
    station's own numeric primary key.  It is therefore kept as an opaque digit
    string: never guessed, never synthesized from a label, and dropped the
    moment a station stops reporting one.
    """

    if isinstance(value, bool):
        result = ""
    elif isinstance(value, (int, str)):
        result = str(value).strip()
    else:
        result = ""
    if not result or len(result) > MAX_STATION_USER_ID or not result.isdigit():
        return ""
    return result


def _station_account_headers(station_type: object, user_id: object) -> dict[str, str]:
    if station_type == "newapi" and (resolved := _station_user_id(user_id)):
        return {"New-Api-User": resolved}
    return {}


def _resource_id(value: object) -> str:
    result = value.strip() if isinstance(value, str) else ""
    if (
        not result
        or len(result.encode("utf-8")) > MAX_RESOURCE_ID
        or any(char in result for char in "\x00\r\n")
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", result)
    ):
        raise RelayAccountsError("Relay API resource is invalid")
    return result


def _resource_name(value: object, fallback: str) -> str:
    result = value.strip() if isinstance(value, str) else ""
    if not result:
        result = fallback
    if len(result.encode("utf-8")) > 160 or any(char in result for char in "\x00\r\n"):
        raise RelayAccountsError("Relay API resource is invalid")
    return result


def _group_id(value: object, *, required: bool = False) -> str:
    """Validate an upstream relay group identifier without normalizing it."""

    if isinstance(value, bool):
        result = ""
    elif isinstance(value, (str, int)):
        result = str(value).strip()
    else:
        result = ""
    if (
        (required and not result)
        or len(result.encode("utf-8")) > MAX_GROUP_ID
        or any(char in result for char in "\x00\r\n")
    ):
        raise RelayAccountsError("Relay API group is invalid")
    return result


def _group_multiplier(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        raw_multiplier = value
    elif isinstance(value, str) and value.strip():
        raw_multiplier = value.strip()
    else:
        return None
    try:
        multiplier = float(raw_multiplier)
    except ValueError:
        return None
    if not math.isfinite(multiplier) or multiplier < 0:
        return None
    return multiplier


def _safe_group(raw: Mapping[str, Any]) -> dict[str, Any]:
    group_id = _group_id(raw.get("id", raw.get("group_id")), required=True)
    name = _resource_name(raw.get("name", raw.get("group_name", group_id)), group_id)
    result: dict[str, Any] = {"id": group_id, "name": name}
    multiplier = _group_multiplier(raw.get("rate_multiplier", raw.get("ratio", raw.get("multiplier"))))
    if multiplier is not None:
        result["multiplier"] = multiplier
    return result


def _safe_groups(raw: object) -> list[dict[str, Any]]:
    if raw is None:
        return []
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes, bytearray)) or len(raw) > MAX_GROUPS:
        raise RelayAccountsError("Relay API groups are invalid")
    groups = [_safe_group(item) for item in raw if isinstance(item, Mapping)]
    if len(groups) != len(raw) or len({item["id"] for item in groups}) != len(groups):
        raise RelayAccountsError("Relay API groups are invalid")
    return groups


def _safe_resource(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Keep only non-secret API resource metadata in snapshots and storage."""

    resource_id = _resource_id(raw.get("id"))
    name = _resource_name(
        raw.get("name", raw.get("api_name", raw.get("key_name"))),
        f"API {resource_id.rsplit('-', 1)[-1]}",
    )
    api_base = _api_base(raw.get("api_base")) if raw.get("api_base") else ""
    models = _model_names(raw.get("models", []))
    hint = ""
    for key in ("key_hint", "key_name"):
        candidate = raw.get(key)
        if isinstance(candidate, str) and candidate.strip():
            hint = candidate.strip()
            break
    if len(hint.encode("utf-8")) > 160 or any(char in hint for char in "\x00\r\n"):
        hint = ""
    group_id = _group_id(raw.get("group_id"))
    group_name = _resource_name(raw.get("group_name"), group_id) if group_id else ""
    return {
        "id": resource_id,
        "name": name,
        "api_name": name,
        "api_base": api_base,
        "key_hint": hint,
        "enabled": raw.get("enabled") is not False,
        "models": models,
        # When a read last answered for this key's models; an observation, like
        # the account's own 余额/登录 stamps, not content a person set.
        "models_observed_at": _updated_at(raw.get("models_observed_at")),
        # The group the key belonged to when that answer was read.  A key's
        # catalog belongs to its group: moving the key makes the old list a
        # fact about a group it no longer serves, so it is neither reused nor
        # painted under the new group.
        "models_group_id": _group_id(raw.get("models_group_id")),
        "group_id": group_id,
        "group_name": group_name,
    }


def _safe_resources(raw: object) -> list[dict[str, Any]]:
    if raw is None:
        return []
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes, bytearray)) or len(raw) > MAX_RESOURCES:
        raise RelayAccountsError("Relay API resources are invalid")
    resources = [_safe_resource(item) for item in raw if isinstance(item, Mapping)]
    if len(resources) != len(raw) or len({item["id"] for item in resources}) != len(resources):
        raise RelayAccountsError("Relay API resources are invalid")
    return resources


def _balance(value: object) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise RelayAccountsError("Relay account balance is invalid")
    try:
        result = float(value)
    except OverflowError:
        raise RelayAccountsError("Relay account balance is invalid") from None
    if not math.isfinite(result):
        raise RelayAccountsError("Relay account balance is invalid")
    return result


def _private_account(raw: Mapping[str, Any]) -> dict[str, Any]:
    account_type = str(raw.get("type", ""))
    if account_type not in ACCOUNT_TYPES:
        raise RelayAccountsError("Relay account type is invalid")
    status = str(raw.get("login_status", "unknown"))
    if status not in LOGIN_STATUSES:
        status = "unknown"
    resource_status = str(raw.get("resource_status", "idle"))
    if resource_status not in RESOURCE_STATUSES:
        resource_status = "idle"
    resource_error = str(raw.get("resource_error", "none"))
    if resource_error not in RESOURCE_ERRORS:
        resource_error = "none"
    raw_origin = raw.get("origin", raw.get("base_url", ""))
    origin = _origin(raw_origin) if raw_origin else ""
    remember_password = raw.get("remember_password") is True
    # Keeping the *login* is a separate decision from keeping the password.
    # The two native hosts always write the session into their own credential
    # store, so "session only" is their floor; a page host has no such store,
    # and refusing the session here is what made a session-only account sign in
    # again on every visit (and, after the login state became synced, what made
    # it report 未登录 on every machine).  An account from an older document has
    # no such field: it keeps what its own login produced, which is the floor
    # above.
    remember_session = raw.get("remember_session") is not False
    auto_grouping = raw.get("auto_grouping") is True
    raw_session = raw.get("session", {})
    if raw_session is None:
        raw_session = {}
    if not isinstance(raw_session, Mapping):
        raise RelayAccountsError("Relay session storage is invalid")
    unknown_session_fields = set(raw_session).difference({"cookie", "access_token", "refresh_token"})
    if unknown_session_fields:
        raise RelayAccountsError("Relay session storage is invalid")
    session = {
        key: _text(raw_session.get(key, ""), "Relay session", limit=32768, required=False)
        for key in ("cookie", "access_token", "refresh_token")
    }
    if not session["cookie"] and not session["access_token"]:
        session = {}
    if not remember_session:
        session = {}
    return {
        "id": _account_id(raw.get("id")),
        "station_id": _station_id(raw.get("station_id")) if raw.get("station_id") else "",
        "type": account_type,
        "label": _text(raw.get("label"), "Relay label", limit=160),
        # The station owns the durable URL. An old document may still carry an
        # account copy, so retain it only as an in-memory migration value until
        # _decode_storage links the account to its station.
        "origin": origin,
        "username": _text(raw.get("username", ""), "Relay username", limit=320, required=False),
        "login_status": status,
        "remember_password": remember_password,
        "remember_session": remember_session,
        "auto_grouping": auto_grouping,
        "password": _text(raw.get("password", ""), "Relay password", limit=4096, required=False) if remember_password else "",
        "session": session,
        "balance": _balance(raw.get("balance")),
        "balance_observed_at": _updated_at(raw.get("balance_observed_at")),
        "last_updated_at": _updated_at(raw.get("last_updated_at")),
        # When the login itself was last observed, which is what the pane's
        # re-check window measures.  It is deliberately not ``last_updated_at``:
        # a resource read records its own time there, and a failed one must not
        # renew a login observation it never made.
        "login_observed_at": _updated_at(raw.get("login_observed_at")),
        "session_issued_at": _updated_at(raw.get("session_issued_at"), timespec="microseconds"),
        "session_limit_at": _updated_at(raw.get("session_limit_at"), timespec="microseconds"),
        "auto_login_unconfirmed": raw.get("auto_login_unconfirmed") is True,
        # The station's own account id, which a New API fork requires as the
        # ``New-Api-User`` header beside the session cookie.  It is the id the
        # station itself reported, so it always belongs to the session that
        # proved it; an unrecognized value is dropped instead of sent.
        "user_id": _station_user_id(raw.get("user_id")),
        "resource_status": resource_status,
        "resource_error": resource_error,
        "resources": _safe_resources(raw.get("resources", [])),
        # The last value this app read for each of the station's keys.  A key
        # value is what a provider slot and a route materialize; an account
        # whose dashboard session has lapsed can no longer be asked for it, and
        # refusing then turns routes that already worked into upstream
        # rejections.  Private storage only: it never crosses a snapshot.
        "resource_keys": {
            str(key): str(value)
            for key, value in (raw.get("resource_keys") or {}).items()
            if isinstance(key, str)
            and key.strip()
            and isinstance(value, str)
            and value.strip()
            and len(value.encode("utf-8")) <= 4096
            and not any(char in value for char in "\x00\r\n")
        }
        if isinstance(raw.get("resource_keys"), Mapping)
        else {},
        # The names the station's own last answer stated per key, kept apart
        # from ``resources`` because that list also carries the work staged onto
        # it.  Only Core holds it: a pane reads the row, and a provider slot
        # reads the name here so a staged rename never becomes the slot's own.
        "station_resource_names": {
            str(key): str(value)
            for key, value in (raw.get("station_resource_names") or {}).items()
            if isinstance(key, str)
            and key.strip()
            and isinstance(value, str)
            and value.strip()
            and len(value.encode("utf-8")) <= 160
            and not any(char in value for char in "\x00\r\n")
        }
        if isinstance(raw.get("station_resource_names"), Mapping)
        else {},
        # The group the station's own last answer reported per key, kept apart
        # from ``resources`` for the same reason as the names: a staged group
        # pick paints the row before the station accepts it, and a catalog the
        # key's ``/v1/models`` answers meanwhile belongs to the station's own
        # group, not the staged one.
        "station_resource_groups": {
            str(key): str(value).strip()
            for key, value in (raw.get("station_resource_groups") or {}).items()
            if isinstance(key, str)
            and key.strip()
            and isinstance(value, (str, int))
            and not isinstance(value, bool)
            and str(value).strip()
            and len(str(value).strip().encode("utf-8")) <= MAX_GROUP_ID
            and not any(char in str(value).strip() for char in "\x00\r\n")
        }
        if isinstance(raw.get("station_resource_groups"), Mapping)
        else {},
        "groups": _safe_groups(raw.get("groups", [])),
    }


def _reloaded_account(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Read one stored account back, keeping a login a credential still backs.

    A determination is durable: 已登录 is the account's state, one machine's
    answer is the other machine's (the WebDAV merge orders the two by the same
    stamp), and dropping it here made every restart -- and every pull, which
    reloads this store -- forget a login nothing had questioned.  The pane then
    probed again on the next entry, and an account at the station's session cap
    paid for that with a refusal.

    What must not survive is a *claim* with nothing behind it: 已登录 beside an
    empty session is not a state anything can act on, and the next read would
    have to prove it anyway.  Only that pair goes back to ``unknown``.
    """

    account = _private_account(raw)
    session = account.get("session")
    usable = isinstance(session, Mapping) and bool(session.get("cookie") or session.get("access_token"))
    if account["login_status"] == "signed_in" and not usable:
        account["login_status"] = "unknown"
        # The stamp measured an observation that no longer speaks: carrying it
        # would let a claim with nothing behind it answer the pane's window.
        account["login_observed_at"] = ""
    return account


def _has_saved_password(account: Mapping[str, Any]) -> bool:
    return bool(account.get("remember_password") and account.get("username") and account.get("password"))


def _public_account(account: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": str(account.get("id", "")),
        "station_id": str(account.get("station_id", "")),
        "type": str(account.get("type", "")),
        "label": str(account.get("label", "")),
        "origin": str(account.get("origin", "")),
        "username": str(account.get("username", "")),
        "login_status": str(account.get("login_status", "unknown")),
        "remember_password": account.get("remember_password") is True,
        # Whether this account keeps its login (the session) without keeping
        # the password: 仅记住登录态, the answer the post-login prompt offers.
        "remember_session": account.get("remember_session") is not False,
        "auto_grouping": account.get("auto_grouping") is True,
        "password_saved": _has_saved_password(account),
        "balance": _balance(account.get("balance")),
        # A background or manual read can leave a displayed balance whose
        # freshness has expired or been invalidated by a failed read.
        "balance_observed_at": _updated_at(account.get("balance_observed_at")),
        "last_updated_at": str(account.get("last_updated_at", "")),
        # A login observation ages in the pane's own clock, so the re-check
        # window is applied before a station round trip is even considered.
        # Only the outcomes that are a statement about the login refresh it: a
        # resource read that failed says nothing about the session and must not
        # make an old probe look fresh.
        "login_observed_seconds_ago": _observed_seconds_ago(account.get("login_observed_at")),
        "resource_status": str(account.get("resource_status", "idle")),
        "resource_error": str(account.get("resource_error", "none")),
        "resources": copy.deepcopy(account.get("resources", [])),
        "groups": copy.deepcopy(account.get("groups", [])),
    }


def _stored_account(account: Mapping[str, Any]) -> dict[str, Any]:
    stored = _public_account(account)
    # A station is the sole owner of its deployment URL. Account snapshots
    # still expose the derived value for existing clients, while durable
    # account rows carry only station_id so a URL cannot drift in two places.
    stored.pop("origin", None)
    stored.pop("password_saved", None)
    stored.pop("login_observed_seconds_ago", None)
    # The login *observation* is durable, because it is the account's state and
    # a state that dies with the process is one no other machine can follow:
    # a restart -- or a WebDAV pull, which reloads this store -- used to read
    # the document back with no stamp, so the pane's re-check window always
    # said "ask the station again" and an entry re-authenticated a login that
    # was never in doubt.  The stamp is the moment, and the window still bounds
    # it: an old one asks for a real check, a recent one settles it.
    stored["login_observed_at"] = _updated_at(account.get("login_observed_at"))
    stored["session_limit_at"] = account["session_limit_at"]
    stored["session_issued_at"] = account["session_issued_at"]
    stored["auto_login_unconfirmed"] = account.get("auto_login_unconfirmed") is True
    stored["password"] = str(account.get("password", ""))
    stored["session"] = copy.deepcopy(account.get("session", {}))
    stored["remember_session"] = account.get("remember_session") is not False
    # The keys this app has already read survive a restart for the same reason
    # the password and the session do: they are the only way to answer for a
    # station that is not signed in.
    stored["resource_keys"] = copy.deepcopy(account.get("resource_keys", {}))
    # The group the station last reported per key survives a restart with the
    # staged journal: a group move staged before the restart is still painted on
    # the row, and a listing read afterwards must be matched against the group
    # the station actually reported rather than the staged one.
    stored["station_resource_groups"] = copy.deepcopy(account.get("station_resource_groups", {}))
    # The station's own account id belongs to the session it was captured with,
    # so it is durable session material exactly like the cookie: a Core restart
    # that dropped it would send dashboard reads that no New API fork answers.
    # It stays out of ``_public_account`` because nothing outside Core needs it.
    stored["user_id"] = _station_user_id(account.get("user_id"))
    return stored


def _public_station(station: Mapping[str, Any], account_count: int) -> dict[str, Any]:
    origin = str(station.get("origin", ""))
    return {
        "id": str(station.get("id", "")),
        "name": str(station.get("name", "")),
        "origin": origin,
        # Keep the explicit alias because callers may call this value a base
        # URL while the relay account API historically called it an origin.
        "base_url": origin,
        "url": origin,
        "type": str(station.get("type", "")),
        "account_count": max(0, int(account_count)),
    }


def _pending_cleanup(raw: Mapping[str, Any]) -> dict[str, str]:
    """Validate the durable, secret-free cleanup tombstone for one account."""

    kind = str(raw.get("kind", ""))
    if kind not in PENDING_CLEANUP_KINDS:
        raise RelayAccountsError("Relay cleanup storage is invalid")
    return {
        "account_id": _account_id(raw.get("account_id")),
        "label": _text(raw.get("label"), "Relay label", limit=160),
        "kind": kind,
    }


def _public_pending_cleanup(cleanup: Mapping[str, Any]) -> dict[str, str]:
    """Return only opaque account metadata; credentials stay native-only."""

    return {
        "account_id": str(cleanup.get("account_id", "")),
        "label": str(cleanup.get("label", "")),
        "kind": str(cleanup.get("kind", "")),
    }


def _removed_row(raw: Mapping[str, Any], label: str) -> dict[str, str]:
    """Validate one durable removal tombstone: the id, and when it was removed.

    The id is the whole value here: nothing else about a removed station or
    account is kept, because the only question a sync asks is whether that id
    may come back.  ``removed_at`` exists so a reader -- and a test -- can tell
    an old decision from a fresh one.
    """

    return {
        "id": _text(raw.get("id"), label, limit=96),
        "removed_at": _updated_at(raw.get("removed_at")) or _utc_now_iso(),
    }


def _removals_changed(raw: object, kept: list[dict[str, str]]) -> bool:
    """Whether loading this list had to drop a row, so the file needs rewriting.

    A pruned tombstone that is not written back is worse than no pruning: the
    next bundle a peer reads would still carry it and delete the row it names.
    """

    if raw is None:
        return False
    if not isinstance(raw, list):
        return True
    raw_ids = [str(item.get("id", "")) for item in raw if isinstance(item, Mapping)]
    return raw_ids != [row["id"] for row in kept]


def _pending_operation(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Validate one durable, secret-free relay Apply operation."""

    if _contains_secret(raw):
        raise RelayAccountsError("Relay operation storage is invalid")
    kind = str(raw.get("kind", ""))
    state = str(raw.get("state", "staged"))
    if kind not in PENDING_OPERATION_KINDS or state not in PENDING_OPERATION_STATES:
        raise RelayAccountsError("Relay operation storage is invalid")
    raw_changes = raw.get("changes", {})
    if not isinstance(raw_changes, Mapping) or set(raw_changes).difference({"name", "group_id", "enabled"}):
        raise RelayAccountsError("Relay operation storage is invalid")
    changes: dict[str, Any] = {}
    if "name" in raw_changes:
        changes["name"] = _resource_name(raw_changes.get("name"), "API")
    if "group_id" in raw_changes:
        changes["group_id"] = _group_id(raw_changes.get("group_id"))
    if "enabled" in raw_changes:
        if not isinstance(raw_changes.get("enabled"), bool):
            raise RelayAccountsError("Relay operation storage is invalid")
        changes["enabled"] = raw_changes["enabled"]
    raw_known_ids = raw.get("known_resource_ids", [])
    if not isinstance(raw_known_ids, list) or len(raw_known_ids) > MAX_RESOURCES:
        raise RelayAccountsError("Relay operation storage is invalid")
    known_resource_ids = [_resource_id(item) for item in raw_known_ids]
    if len(set(known_resource_ids)) != len(known_resource_ids):
        raise RelayAccountsError("Relay operation storage is invalid")
    result: dict[str, Any] = {
        "id": _operation_id(raw.get("id")),
        "kind": kind,
        "state": state,
        "station_id": _station_id(raw.get("station_id")),
        "account_id": _account_id(raw.get("account_id")),
        "resource_id": _resource_id(raw.get("resource_id")),
        "changes": changes,
        "dependency_policy": _dependency_policy(raw.get("dependency_policy")),
        "known_resource_ids": known_resource_ids,
        "created_at": _updated_at(raw.get("created_at")) or _utc_now_iso(),
        "updated_at": _updated_at(raw.get("updated_at")) or _utc_now_iso(),
    }
    remote_resource_id = raw.get("remote_resource_id")
    if remote_resource_id:
        result["remote_resource_id"] = _resource_id(remote_resource_id)
    reconciles = raw.get("reconciles")
    if type(reconciles) is int and reconciles > 0:
        result["reconciles"] = min(reconciles, MAX_CREATE_RECONCILES)
    sends = raw.get("sends")
    if type(sends) is int and sends > 0:
        result["sends"] = min(sends, MAX_OPERATION_SENDS)
    if raw.get("automatic_grouping") is True:
        result["automatic_grouping"] = True
    error = raw.get("error")
    if isinstance(error, str) and error.strip():
        result["error"] = _text(error, "Relay operation error", limit=240)
    return result


def _public_pending_operation(operation: Mapping[str, Any]) -> dict[str, Any]:
    """Project only identifiers and status; never request bodies or secrets."""

    result: dict[str, Any] = {
        "id": str(operation.get("id", "")),
        "kind": str(operation.get("kind", "")),
        "state": str(operation.get("state", "staged")),
        "status": str(operation.get("state", "staged")),
        "station_id": str(operation.get("station_id", "")),
        "account_id": str(operation.get("account_id", "")),
        "resource_id": str(operation.get("resource_id", "")),
        "dependency_policy": str(operation.get("dependency_policy", "detach")),
    }
    error = operation.get("error")
    if isinstance(error, str) and error:
        result["error"] = error
    return result


def _raise_login_refusal(exc: urllib.error.HTTPError) -> None:
    """Raise the station's own reason for refusing one sign-in.

    A password form is answered by more than "wrong password": a New API fork
    caps concurrent sessions (409 ``AUTH_SESSION_LIMIT``), a locked account
    refuses, and a two-factor account asks for its code.  Each is a different
    next step for the user, so the code the station sent is named when this app
    knows it, and the generic refusal covers everything else -- never "the
    password is wrong" when the station said otherwise.

    One more answer belongs here because it is not a credential verdict: a
    station that signs in by email answers a bare account name with 400 and a
    field-validation sentence.  Reported as "the username or password is
    invalid" it sends the person to retype a password the station never read.
    """

    code = ""
    message = ""
    payload = None
    try:
        body = exc.read(MAX_RESPONSE_BYTES + 1)
        payload = json.loads(body.decode("utf-8"))
        if isinstance(payload, Mapping):
            code = str(payload.get("code", "")).strip().upper()
            raw_message = payload.get("message")
            message = raw_message if isinstance(raw_message, str) else ""
    except Exception:
        code = ""
    _check_rate_limit(exc.code, payload, exc.headers)
    if code == "AUTH_SESSION_LIMIT":
        raise RelaySessionLimitError() from None
    if code in {"AUTH_2FA_REQUIRED", "AUTH_TOTP_REQUIRED"}:
        raise RelayPasswordRejectedError("Relay login requires verification") from None
    if _login_refusal_names_the_email_field(exc, message):
        raise RelayLoginIdentityError("Relay login needs an email address") from None
    if exc.code in {401, 403}:
        raise RelayPasswordRejectedError("Relay username or password is invalid") from None
    raise RelayAccountsError("Relay returned an unsuccessful login response") from None


def _login_refusal_names_the_email_field(exc: urllib.error.HTTPError, message: str) -> bool:
    """Whether the station refused the shape of the identity, not the password.

    sub2api validates its login body with a struct tag, so a name where an
    address belongs comes back as a 400 whose message names the ``email`` tag
    (``Key: 'LoginRequest.Email' Error:Field validation for 'Email' failed on the
    'email' tag``).  The test is deliberately about that sentence rather than
    about every 400: a fork may refuse for other reasons, and only this one is
    answered by typing an address.
    """

    if exc.code != 400 or not message:
        return False
    lowered = message.casefold()
    return "email" in lowered and ("validation" in lowered or "tag" in lowered)


# What a New API fork writes when the session it was shown is not accepted.
# A station can also state this refusal in the response body.
_SESSION_REFUSAL_MARKERS = (
    "未登录",
    "登录已过期",
    "未登錄",
    "登錄已過期",
    "not logged in",
    "login has expired",
    "login expired",
    "session expired",
    "invalid session",
    "invalid refresh token",
    "refresh token expired",
    "刷新令牌无效",
    "刷新令牌已过期",
    "please log in",
    "please sign in",
    "unauthorized",
    "authentication required",
)


def _payload_refuses_session(payload: object) -> bool:
    """Whether an answered read states that the session it carried is dead.

    A generic permission error says nothing about the session. The station
    must both report failure and name the authentication problem.
    """

    if not isinstance(payload, Mapping) or _rejects_account_header(payload) or not (
        payload.get("success") is False or payload.get("code") in (401, 403, "401", "403")
    ):
        return False
    message = " ".join(
        value.strip().lower()
        for key in ("message", "error", "msg")
        if isinstance((value := payload.get(key)), str) and value.strip()
    )
    return any(marker in message for marker in _SESSION_REFUSAL_MARKERS)


def _rejects_account_header(payload: Mapping[str, Any]) -> bool:
    return any(
        "new-api-user" in value.lower()
        for key in ("message", "error", "msg")
        if isinstance((value := payload.get(key)), str)
    )


def _reject_relay_response(error: urllib.error.HTTPError) -> None:
    payload = None
    if error.code in {400, 401, 403, 429, 503}:
        try:
            body = error.read(MAX_RESPONSE_BYTES + 1)
            payload = json.loads(body) if body else {}
        except (ValueError, OSError, HTTPException):
            pass
    _check_rate_limit(error.code, payload, error.headers)
    if isinstance(payload, Mapping) and payload.get("code") == "SECURITY_PROOF_REQUIRED":
        raise RelayVerificationRequiredError() from None
    # A missing identity header is a request problem. A bare 403 can be a WAF
    # or ACL, so only an explicit authentication response can replace a login.
    if isinstance(payload, Mapping):
        if _rejects_account_header(payload):
            raise RelayAccountsError("Relay rejected the account header") from None
        refusal = _payload_operation_refusal(error, payload)
        if refusal is not None:
            raise refusal
        if error.code == 401 or _payload_refuses_session(payload):
            raise RelaySessionRejectedError() from None
    raise RelayAccountsError("Relay request was rejected") from None


#: The station's own codes for "not this write, and not now".  A fork adds these
#: on top of the upstream rate limit: ``API_KEY_CREATE_RATE_LIMITED`` is a 429
#: with a stated window, and ``API_KEY_CREATE_BANNED`` is a 403 the fork answers
#: with "账号异常，请联系管理员解封" once its own create budget was spent.  Both
#: are decisions, so neither is retried by the batch that met one.
_OPERATION_REFUSAL_CODES = frozenset({"API_KEY_CREATE_RATE_LIMITED", "API_KEY_CREATE_BANNED"})


def _payload_operation_refusal(
    error: urllib.error.HTTPError, payload: Mapping[str, Any]
) -> RelayOperationRefusedError | None:
    """The station's refusal of this write, when the answer names one.

    Read before the session verdict: a 403 that names the create ban is about
    the key the batch was minting, not about the sign-in, and reporting it as
    "login has expired" sent the user to sign in again over a session that was
    working -- the same session the batch had used for every create before it.
    """

    code = payload.get("code")
    named = str(code).strip().upper() if isinstance(code, (str, int)) and not isinstance(code, bool) else ""
    if named in _OPERATION_REFUSAL_CODES:
        return RelayOperationRefusedError(named, _retry_after_seconds(payload, error.headers))
    message = payload.get("message")
    if error.code == 403 and isinstance(message, str) and "解封" in message:
        # A fork that states the ban in prose only.  The sentence is the one
        # its own console shows; the code beside it is this app's.
        return RelayOperationRefusedError("API_KEY_CREATE_BANNED", _retry_after_seconds(payload, error.headers))
    return None


def _check_rate_limit(status: int, payload: object, headers: Any) -> None:
    data = payload if isinstance(payload, Mapping) else {}
    code = str(data.get("code", "")).upper()
    message = " ".join(str(data.get(k, "")) for k in ("message", "msg", "error")).lower()
    if status == 429 or code in {"429", "RATE_LIMITED", "TOO_MANY_REQUESTS", "API_KEY_CREATE_RATE_LIMITED"} or any(
        marker in message for marker in ("请求过于频繁", "请求太频繁", "too many requests", "rate limit exceeded")
    ):
        default = DEFAULT_CREATE_REFUSAL_SECONDS if code == "API_KEY_CREATE_RATE_LIMITED" else RELAY_RATE_LIMIT_FALLBACK_SECONDS
        raise RelayRateLimitedError(_retry_after_seconds(data, headers) or default) from None


def _retry_after_seconds(payload: Mapping[str, Any], headers: Any) -> float:
    """How long the station asked this caller to wait, in seconds.

    A 429 states it either as a header or inside its body; an absent or
    unreadable value is zero, which the caller reads as "no stated window" and
    answers with its own backoff.
    """

    candidates: list[object] = [
        payload.get("retry_after"),
        payload.get("retryAfter"),
        payload.get("retry_after_seconds"),
    ]
    details = payload.get("details")
    if isinstance(details, Mapping):
        candidates.extend([details.get("retry_after"), details.get("retryAfter")])
    header = headers.get("Retry-After") if headers else None
    if header is not None:
        candidates.append(header)
    delay = 0.0
    for candidate in candidates:
        if isinstance(candidate, bool) or not isinstance(candidate, (int, float, str)):
            continue
        try:
            value = float(candidate)
        except ValueError:
            try:
                value = parsedate_to_datetime(candidate).timestamp() - time.time()
            except (ValueError, TypeError, OverflowError):
                continue
        if math.isfinite(value):
            delay = max(delay, value)
    return delay


def _session_payload_succeeded(payload: object) -> bool:
    return isinstance(payload, Mapping) and (
        payload.get("success") is not False and payload.get("code", 0) in (0, "0")
    )


def _response_cookie_values(headers: Iterable[str]) -> dict[str, str]:
    values: dict[str, str] = {}
    for header in headers:
        parsed = SimpleCookie()
        try:
            parsed.load(header)
        except CookieError:
            continue
        values.update((name, morsel.value) for name, morsel in parsed.items())
    return values


def _json_data(payload: object) -> object:
    if not isinstance(payload, Mapping):
        return payload
    current: object = payload
    for _ in range(3):
        if not isinstance(current, Mapping) or "data" not in current:
            break
        current = current["data"]
    return current


def _catalog_confirmed_recently(observed: object) -> bool:
    """Whether one stored catalog was answered by the station this window."""

    age = _observed_seconds_ago(observed)
    return age is not None and age < KEY_CATALOG_REUSE_SECONDS


def _catalog_belongs_to_group(resource: Mapping[str, Any]) -> bool:
    """Whether a stored catalog was answered for the group the row names now."""

    try:
        return _group_id(resource.get("group_id")) == _group_id(
            resource.get("models_group_id")
        )
    except RelayAccountsError:
        return False


def _catalog_confirmed_for_group(resource: Mapping[str, Any]) -> bool:
    """Whether the row holds a fresh answer for the group it currently names."""

    return _catalog_belongs_to_group(resource) and _catalog_confirmed_recently(
        resource.get("models_observed_at")
    )


def _key_catalog_error(resources: Sequence[Mapping[str, Any]]) -> str:
    enabled = [row for row in resources if row["enabled"]]
    if enabled and all(
        not row["models"] and _catalog_confirmed_for_group(row) for row in enabled
    ):
        return "no_models"
    return "none"


def _stored_catalogs(resources: object) -> dict[tuple[str, str], tuple[list[str], str]]:
    """Each key's last gateway answer, including an answered empty list.

    The answer belongs to the group it was observed in.  Rows written before
    the marker existed cannot prove that, so they are not reused; the next read
    asks the key again and repairs the row.
    """

    catalogs: dict[tuple[str, str], tuple[list[str], str]] = {}
    if not isinstance(resources, Sequence) or isinstance(resources, (str, bytes, bytearray)):
        return catalogs
    for resource in resources:
        if not isinstance(resource, Mapping):
            continue
        observed = _updated_at(resource.get("models_observed_at"))
        if (
            observed
            and resource.get("enabled") is not False
            and _catalog_belongs_to_group(resource)
        ):
            identity = (_resource_id(resource.get("id")), _group_id(resource.get("group_id")))
            catalogs[identity] = (_model_names(resource.get("models", [])), observed)
    return catalogs


def _model_names(payload: object) -> list[str]:
    candidates = _json_data(payload)
    if isinstance(candidates, Mapping):
        candidates = candidates.get("models", candidates.get("items", []))
    if not isinstance(candidates, Sequence) or isinstance(candidates, (str, bytes, bytearray)):
        return []
    return _model_names_from(candidates)


def _answered_model_names(payload: object) -> list[str] | None:
    """This payload's model list, or ``None`` when it is not a model list at all.

    ``_model_names`` answers ``[]`` for both an empty catalog and a body this
    reader did not recognise, which is right for a stored value and wrong for a
    live read: a station that answers ``{"detail": "..."}`` with status 200
    taught this caller nothing, and reading that as "no models" is what let one
    failed read empty a row.  A caller that persists an *answer* uses this one,
    so an unrecognised body keeps the catalog it already has.
    """

    if isinstance(payload, Mapping) and (payload.get("error") or not _session_payload_succeeded(payload)):
        return None
    data = _json_data(payload)
    if isinstance(data, Mapping):
        if "models" in data:
            data = data["models"]
        elif "items" in data:
            data = data["items"]
        else:
            return None
    if not isinstance(data, Sequence) or isinstance(data, (str, bytes, bytearray)):
        return None
    names = _model_names_from(data)
    return names if names or not data else None


def _model_names_from(candidates: Sequence[object]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for item in candidates:
        value: object = item
        if isinstance(item, Mapping):
            value = item.get("id", item.get("name", item.get("model")))
        if not isinstance(value, str):
            continue
        model = value.strip()
        if not model or len(model.encode("utf-8")) > 256 or any(ord(char) < 32 for char in model):
            continue
        if model not in seen:
            seen.add(model)
            result.append(model)
        if len(result) >= MAX_MODELS:
            break
    return result


def _newapi_token_enabled(value: object) -> bool:
    if type(value) is int:
        return value == 1
    return isinstance(value, str) and value.strip().lower() in {"1", "active", "enabled"}


class RelayHTTPClient:
    """Small redirect-free client for authenticated relay requests."""

    def __init__(
        self,
        opener: object | None = None,
        *,
        optional_paths: frozenset[str] = OPTIONAL_READ_PATHS,
    ):
        self._optional_paths = optional_paths
        if opener is None:
            context = trust_context()
            opener = urllib.request.build_opener(
                _NoRedirect(), urllib.request.HTTPSHandler(context=context)
            )
        self._opener = opener
        self._locks: dict[str, threading.Lock] = {}
        self._next_request: dict[str, float] = {}
        self._limited_until: dict[str, float] = {}
        self._save_cooldown: Callable[[str, float], None] = lambda _origin, _until: None

    def restore_request_cooldowns(self, deadlines: Mapping[str, float], save: Callable[[str, float], None]) -> None:
        self._save_cooldown = save
        for origin, deadline in deadlines.items():
            remaining = deadline - time.time()
            if remaining > 0:
                station = _station_origin_key(origin)
                self._limited_until[station] = max(self._limited_until.get(station, 0), time.monotonic() + remaining)
                self._next_request[station] = self._limited_until[station] + random.uniform(*RELAY_REQUEST_INTERVAL_SECONDS)

    def rate_limit_remaining(self, origin: str) -> float:
        return max(0.0, self._limited_until.get(_station_origin_key(origin), 0.0) - time.monotonic())

    @contextmanager
    def _station_request(self, origin: str):
        # Classify the answer before releasing the lane. Even an already
        # waiting caller must see the cooldown before opening a socket.
        station = _station_origin_key(origin)
        with self._locks.setdefault(station, threading.Lock()):
            remaining = self.rate_limit_remaining(origin)
            if remaining:
                raise RelayRateLimitedError(remaining)
            delay = self._next_request.get(station, 0.0) - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            try:
                yield
            except RelayRateLimitedError as exc:
                self._limited_until[station] = time.monotonic() + exc.retry_after
                self._save_cooldown(station, time.time() + exc.retry_after)
                raise
            finally:
                resume = max(time.monotonic(), self._limited_until.get(station, 0.0))
                self._next_request[station] = resume + random.uniform(*RELAY_REQUEST_INTERVAL_SECONDS)

    def _request_json(
        self,
        origin: str,
        path: str,
        *,
        headers: Mapping[str, str],
        method: str,
        body: Mapping[str, Any] | None = None,
        set_cookies: list[str] | None = None,
    ) -> object:
        if method not in {"GET", "POST", "PUT", "DELETE"}:
            raise RelayAccountsError("Relay request method is invalid")
        bounds = self._request_policy(path, method=method)
        for index, timeout in enumerate(bounds):
            try:
                with self._station_request(origin):
                    return self._request_json_once(
                        origin, path, headers=headers, method=method, body=body,
                        timeout=timeout, set_cookies=set_cookies,
                    )
            except RelayTransportError:
                # The station never answered. A read is safe to send again, and
                # its next attempt gets the next bound; a write is only ever
                # given one attempt by ``_request_policy``.
                if index + 1 >= len(bounds):
                    raise
        raise RelayAccountsError("Relay is unavailable")

    def _request_policy(self, path: str, *, method: str) -> tuple[float, ...]:
        """Return the bound of each attempt a request is given, in order.

        A write gets one long attempt and is never replayed. A read gets the
        escalating bounds in ``READ_ATTEMPT_SECONDS``, so a dropped connection
        fails fast and is resent while a station that is merely slow still gets
        its long attempt; a documentary read gets the one short attempt that
        keeps it off the refresh's critical path.
        """

        if method != "GET":
            return (REQUEST_TIMEOUT_SECONDS,)
        if path.split("?", 1)[0] in self._optional_paths:
            return (OPTIONAL_READ_TIMEOUT_SECONDS,)
        return READ_ATTEMPT_SECONDS

    def _request_json_once(
        self,
        origin: str,
        path: str,
        *,
        headers: Mapping[str, str],
        method: str,
        body: Mapping[str, Any] | None,
        timeout: float,
        set_cookies: list[str] | None,
    ) -> object:
        url = _relay_endpoint(origin, path)
        request_body = None
        request_headers = {**browser_request_headers(), **dict(headers)}
        if body is not None:
            request_body = json.dumps(dict(body), ensure_ascii=False).encode("utf-8")
            request_headers.setdefault("Content-Type", "application/json")
        request = urllib.request.Request(
            url,
            data=request_body,
            headers=request_headers,
            method=method,
        )
        try:
            with self._opener.open(request, timeout=timeout) as response:  # type: ignore[attr-defined]
                status = getattr(response, "status", response.getcode())
                body = response.read(MAX_RESPONSE_BYTES + 1)
                if set_cookies is not None:
                    set_cookies.extend(response.headers.get_all("Set-Cookie") or ())
        except urllib.error.HTTPError as exc:
            _reject_relay_response(exc)
        except Exception:
            raise RelayTransportError() from None
        if not isinstance(status, int) or status < 200 or status >= 300 or len(body) > MAX_RESPONSE_BYTES:
            raise RelayAccountsError("Relay returned an invalid response")
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise RelayAccountsError("Relay returned an invalid response") from None
        _check_rate_limit(status, payload, getattr(response, "headers", None))
        if _payload_refuses_session(payload):
            raise RelaySessionRejectedError()
        return payload

    def json(self, origin: str, path: str, *, headers: Mapping[str, str]) -> object:
        return self._request_json(origin, path, headers=headers, method="GET")

    def post(
        self,
        origin: str,
        path: str,
        *,
        headers: Mapping[str, str],
        body: Mapping[str, Any] | None = None,
    ) -> object:
        return self._request_json(origin, path, headers=headers, method="POST", body=body)

    def put(
        self,
        origin: str,
        path: str,
        *,
        headers: Mapping[str, str],
        body: Mapping[str, Any] | None = None,
    ) -> object:
        return self._request_json(origin, path, headers=headers, method="PUT", body=body)

    def delete(self, origin: str, path: str, *, headers: Mapping[str, str]) -> object:
        return self._request_json(origin, path, headers=headers, method="DELETE")

    def refresh_newapi_session(
        self, origin: str, *, headers: Mapping[str, str], session: Mapping[str, str],
    ) -> dict[str, str] | None:
        """Exchange the dashboard refresh cookie without posting a password."""

        cookies = _response_cookie_values((session.get("cookie", ""),))
        if not cookies.get("new_api_refresh"):
            return None
        # The rejected access token is not part of the refresh credential.
        refresh_headers = {key: value for key, value in headers.items() if key != "Authorization"}
        set_cookies: list[str] = []
        payload = self._request_json(
            origin, "/api/user/auth/refresh", headers=refresh_headers, method="POST", set_cookies=set_cookies,
        )
        data = _json_data(payload)
        token = data.get("access_token") if isinstance(data, Mapping) else None
        if not isinstance(token, str) or not token.strip() or not _session_payload_succeeded(payload):
            raise RelayAccountsError("Relay returned an invalid session refresh")
        cookies.update(_response_cookie_values(set_cookies))
        return {
            **session,
            "access_token": token.strip(),
            "cookie": "; ".join(f"{key}={value}" for key, value in sorted(cookies.items()) if value),
        }

    def refresh_sub2api_session(self, origin: str, *, session: Mapping[str, str]) -> dict[str, str] | None:
        """Renew a sub2api session the way that station's own console does.

        A sub2api fork renews through its *cookie*, not through a JSON body:
        the console posts `{}` to `/api/v1/auth/refresh` with the whole jar
        attached, and the station answers with a new `access_token` plus a
        rotated `sub2_refresh` cookie.  Measured on ai.api-server.cc
        (2026-12-09), that station accepts nothing else -- a body carrying
        `refresh_token` answers `401 refresh session is missing`, and a jar
        without the CSRF header answers `403 CSRF validation failed` while one
        without `Origin` answers `403 request origin is not allowed`.

        Rotation is the part that used to lose the session. The response
        *replaces* `sub2_refresh`, so the cookie the answer carries has to be
        kept with the new token: returning the old jar left the account holding
        a refresh token the station had already spent, which is why a second
        renewal answered `401 refresh token has been reused` and the only way
        back in was a password.  The old body form is still tried for the
        stations that state their refresh token there instead.
        """

        refresh_token = session.get("refresh_token")
        refresh_value = refresh_token if isinstance(refresh_token, str) else ""
        cookies = _response_cookie_values((str(session.get("cookie", "")),))
        renewed_cookie = ""
        if cookies.get("sub2_refresh") or "sub2_csrf" in cookies:
            set_cookies: list[str] = []
            headers = {
                "Cookie": str(session.get("cookie", "")),
                "Origin": _origin(origin),
                "Referer": f"{_origin(origin)}/",
                # The station checks this header against the `sub2_csrf` cookie
                # it was handed at sign-in; without it the renewal is refused
                # as a cross-site request.
                "X-CSRF-Token": cookies.get("sub2_csrf", ""),
                "X-User-UI-Request": "1",
            }
            try:
                payload = self._request_json(
                    origin, "/api/v1/auth/refresh", headers=headers, method="POST",
                    body={}, set_cookies=set_cookies,
                )
            except (RelaySessionRejectedError, RelayRateLimitedError):
                # The station answered about *this* session (a spent refresh
                # token, a jar it no longer holds).  The body form asks the same
                # station the same question, so it is not sent a second time.
                raise
            except RelayAccountsError:
                # A request-shape refusal (a fork that wants the token in the
                # body, or a missing CSRF cookie).  The old form is still worth
                # one attempt, and it is the only one left.
                payload = None
            data = _json_data(payload) if payload is not None else None
            token = data.get("access_token") if isinstance(data, Mapping) else None
            if (
                isinstance(token, str) and token.strip()
                and payload is not None and _session_payload_succeeded(payload)
            ):
                cookies.update(_response_cookie_values(set_cookies))
                renewed_cookie = "; ".join(
                    f"{name}={value}" for name, value in sorted(cookies.items()) if value
                )
                rotated = data.get("refresh_token")
                return {
                    **session,
                    "cookie": renewed_cookie,
                    "access_token": token.strip(),
                    "refresh_token": (
                        rotated.strip()
                        if isinstance(rotated, str) and rotated.strip()
                        else refresh_value
                    ),
                }
        if not refresh_value:
            return None
        payload = self.post(
            origin, "/api/v1/auth/refresh", headers={"X-User-UI-Request": "1"},
            body={"refresh_token": refresh_value},
        )
        data = _json_data(payload)
        token = data.get("access_token") if isinstance(data, Mapping) else None
        if not _session_payload_succeeded(payload) or not isinstance(token, str) or not token.strip():
            raise RelayAccountsError("Relay returned an invalid session refresh")
        rotated = data.get("refresh_token")
        return {
            **session,
            **({"cookie": renewed_cookie} if renewed_cookie else {}),
            "access_token": token.strip(),
            "refresh_token": rotated.strip() if isinstance(rotated, str) and rotated.strip() else refresh_value,
        }

    def password_login(
        self,
        origin: str,
        account_type: str,
        username: str,
        password: str,
    ) -> dict[str, str]:
        with self._station_request(origin):
            return self._password_login(origin, account_type, username, password)

    def _password_login(self, origin: str, account_type: str, username: str, password: str) -> dict[str, str]:
        if account_type == "newapi":
            path = "/api/user/login"
            fields = {"username": username, "password": password}
        elif account_type == "sub2api":
            path = "/api/v1/auth/login"
            # sub2api signs in by email and nothing else: its own request type
            # tags the field `email`, so a bare account name is refused before
            # the password is ever read (measured on ai.api-server.cc,
            # 2026-12-10: `{"email":"riveryang6"}` answered 400 "Field
            # validation for 'Email' failed on the 'email' tag" while the same
            # person's address signed in).  A station row may hold either, so the
            # field is filled with an address when the value is one, and the
            # caller's name is tried as written when it is not -- never silently
            # rewritten into something the station would accept for somebody
            # else.
            fields = {"email": username, "password": password}
        else:
            raise RelayAccountsError("Relay account type is invalid")
        request = urllib.request.Request(
            _relay_endpoint(origin, path),
            data=json.dumps(fields, ensure_ascii=False).encode("utf-8"),
            headers={
                **browser_request_headers(),
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with self._opener.open(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:  # type: ignore[attr-defined]
                status = getattr(response, "status", response.getcode())
                body = response.read(MAX_RESPONSE_BYTES + 1)
                set_cookie_headers = response.headers.get_all("Set-Cookie") or []
        except urllib.error.HTTPError as exc:
            # The station answered and refused the sign-in.  Its own reason is
            # read before the status is flattened: a New API fork that caps
            # concurrent sessions answers 409 ``AUTH_SESSION_LIMIT``, and
            # reporting that as "the password is invalid" sent the user to
            # retype a password the station had never rejected -- the account
            # was already signed in elsewhere, and only the caller can decide
            # what to do about that.
            _raise_login_refusal(exc)
        except Exception:
            # The station was never reached, so this is not an answer about the
            # account: the transport error is kept as its own type so a caller
            # never records a login observation it did not make.
            raise RelayTransportError() from None
        if not isinstance(status, int) or status < 200 or status >= 300 or len(body) > MAX_RESPONSE_BYTES:
            raise RelayAccountsError("Relay login was rejected")
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise RelayAccountsError("Relay returned an invalid response") from None
        _check_rate_limit(status, payload, response.headers)
        if isinstance(payload, Mapping):
            if payload.get("code") == "AUTH_SESSION_LIMIT":
                raise RelaySessionLimitError()
            if payload.get("success") is False:
                raise RelayPasswordRejectedError("Relay login was rejected")
        data = _json_data(payload)
        if not isinstance(data, Mapping):
            raise RelayAccountsError("Relay login was rejected")
        if data.get("require_2fa") is True or data.get("requires_2fa") is True:
            raise RelayPasswordRejectedError("Relay login requires verification")
        user = data.get("user") if isinstance(data.get("user"), Mapping) else {}
        accepted_username = next(
            (
                value.strip()
                for value in (user.get("username"), user.get("email"), username)
                if isinstance(value, str) and value.strip()
            ),
            "",
        )
        # The login answer is the one place a station states its own account id
        # for the session it just minted, so a New API fork is asked for it
        # here.  Only a plain non-negative integer is kept: the header a fork
        # parses with ``strconv.Atoi`` accepts nothing else.
        reported_id = user.get("id", data.get("id"))
        station_user_id = ""
        if not isinstance(reported_id, bool):
            if isinstance(reported_id, int) and reported_id >= 0:
                station_user_id = str(reported_id)
            elif isinstance(reported_id, str) and reported_id.strip().isdigit():
                station_user_id = _station_user_id(reported_id)
        access_token = data.get("access_token")
        refresh_token = data.get("refresh_token")
        cookie_values = _response_cookie_values(set_cookie_headers)
        cookie = "; ".join(f"{name}={value}" for name, value in sorted(cookie_values.items()))
        result = {
            "username": accepted_username,
            "cookie": cookie,
            "access_token": access_token.strip() if isinstance(access_token, str) else "",
            "refresh_token": refresh_token.strip() if isinstance(refresh_token, str) else "",
            "user_id": station_user_id,
        }
        if not result["username"] or not (result["cookie"] or result["access_token"]):
            raise RelayAccountsError("Relay login was rejected")
        return result

    def probe(self, origin: str, path: str) -> tuple[int, Mapping[str, Any] | None]:
        with self._station_request(origin):
            return self._probe(origin, path)

    def _probe(self, origin: str, path: str) -> tuple[int, Mapping[str, Any] | None]:
        """Read a small, unauthenticated endpoint for station type detection.

        Detection never follows redirects, never sends browser or account
        credentials, and keeps both the response and the result inside Core.
        Callers receive only a classified station type from the domain.
        """

        endpoint = _relay_endpoint(origin, path)
        request = urllib.request.Request(
            endpoint,
            headers={
                **browser_request_headers(),
                "Cache-Control": "no-store",
            },
            method="GET",
        )
        response: object | None = None
        try:
            try:
                response = self._opener.open(request, timeout=DETECTION_TIMEOUT_SECONDS)  # type: ignore[attr-defined]
            except urllib.error.HTTPError as exc:
                if exc.code == 429:
                    _reject_relay_response(exc)
                # A 401 from a known endpoint is a useful, credential-free
                # type signal. Its response body remains local to this method.
                response = exc
            except Exception:
                return 0, None
            status = getattr(response, "status", getattr(response, "code", None))
            geturl = getattr(response, "geturl", None)
            response_url = geturl() if callable(geturl) else endpoint
            if (
                not isinstance(status, int)
                or _origin_key(response_url) != _origin_key(endpoint)
            ):
                return 0, None
            reader = getattr(response, "read", None)
            if not callable(reader):
                return 0, None
            body = reader(DETECTION_RESPONSE_BYTES + 1)
            if not isinstance(body, bytes) or len(body) > DETECTION_RESPONSE_BYTES:
                return status, None
            try:
                payload = json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                return status, None
            _check_rate_limit(status, payload, getattr(response, "headers", None))
            return status, dict(payload) if isinstance(payload, Mapping) else None
        finally:
            closer = getattr(response, "close", None)
            if callable(closer):
                try:
                    closer()
                except Exception:
                    pass


def _is_newapi_status(status: int, payload: Mapping[str, Any] | None) -> bool:
    return 200 <= status < 300 and isinstance(payload, Mapping) and isinstance(payload.get("success"), bool)


def _is_sub2api_keys(status: int, payload: Mapping[str, Any] | None) -> bool:
    if status not in {200, 401, 403} or not isinstance(payload, Mapping):
        return False
    # Sub2API keeps this envelope for both an authenticated key list and its
    # unauthenticated response. Do not inspect or return its message content.
    return "code" in payload and "message" in payload


class _GatedLoginLease:
    """A shared WebDAV login lease whose requests lend the relay write lane."""

    def __init__(self, lease: Any, gate: Callable[[], AbstractContextManager[None]]) -> None:
        self._lease = lease
        self._gate = gate

    def __enter__(self) -> "_GatedLoginLease":
        self._lease.__enter__()
        return self

    def __exit__(self, *args: object) -> Any:
        with self._gate():
            return self._lease.__exit__(*args)

    def read_attempt(self) -> dict[str, Any] | None:
        with self._gate():
            return self._lease.read_attempt()

    def write_attempt(self, at: str, state: str, *, retry_at: int = 0) -> None:
        with self._gate():
            self._lease.write_attempt(at, state, retry_at=retry_at)


class _RecoveryFlight:
    """The one recovery an account has in flight, shared by its callers."""

    def __init__(self) -> None:
        self.done = threading.Event()
        self.result: dict[str, Any] | None = None
        self.error: BaseException | None = None


class RelayAccountsDomain:
    name = DOMAIN_NAME
    _io_gate = staticmethod(nullcontext)
    _session_write_gate = staticmethod(nullcontext)
    _shared_recovery = staticmethod(lambda: None)
    _session_saved = staticmethod(lambda: None)
    _login_progress = staticmethod(lambda _account_id, _state, _login_status: None)

    def bind_io_gate(self, gate: Callable[[], AbstractContextManager[None]]) -> None:
        self._io_gate = gate

    def bind_session_write_gate(self, gate: Callable[[], AbstractContextManager[None]]) -> None:
        self._session_write_gate = gate

    def bind_shared_recovery(
        self, client: Callable[[], WebDAVClient | None], session_saved: Callable[[], None],
    ) -> None:
        self._shared_recovery = client
        self._session_saved = session_saved

    def bind_login_progress(self, publish: Callable[[str, str, str], None]) -> None:
        self._login_progress = publish

    def __init__(
        self,
        runtime_root: Path | str | None = None,
        *,
        storage_path: Path | str | None = None,
        http_client: RelayHTTPClient | None = None,
    ) -> None:
        root = _runtime_root(runtime_root)
        self.storage_path = Path(storage_path).expanduser() if storage_path else root / ".litellm-runtime" / "relay-accounts.json"
        self._store = AtomicJSONStore(self.storage_path)
        self.journal_path = self.storage_path.with_name("relay-apply-operations.json")
        self._journal_store = AtomicJSONStore(self.journal_path)
        self._request_cooldowns: dict[str, float] = {}
        self._http = http_client or RelayHTTPClient()
        self._key_proof_required: set[str] = set()
        self._stations: list[dict[str, str]] = []
        self._accounts: list[dict[str, Any]] = []
        # The active copy stays process-local. An explicitly remembered login
        # also has a durable private copy beside the plaintext password.
        self._session_secrets: dict[str, dict[str, str]] = {}
        self._pending_login_saves: dict[str, tuple[tuple[str, ...], bool]] = {}
        # A password a person typed into the station's own page (the page host
        # has no webview to read it from, so Core watches the browser it opened).
        # It is held only between the verified sign-in and the post-login
        # answer: keeping it is that answer, and the window closing unasked is
        # the "session only" default.  Private memory, never a snapshot.
        self._captured_passwords: dict[str, str] = {}
        # The last balance a station stated, per account, and the moment it stops
        # answering; see ``BALANCE_REUSE_SECONDS``.
        self._balance_observations: dict[str, tuple[float, float, str]] = {}
        # The display unit the station reports, per origin; see
        # ``quota_unit``.
        self._quota_units: dict[str, tuple[float, float]] = {}
        # Raw API keys remain process-local. They are populated from an
        # authenticated refresh/read and never enter snapshots or storage.
        self._resource_secret_cache: dict[str, str] = {}
        # The recovery in flight per account.  Concurrent callers share its
        # answer instead of posting a second password while the first one is
        # waiting on the station or the shared WebDAV lease.
        self._recovery_lock = threading.Lock()
        self._recovery_flights: dict[str, _RecoveryFlight] = {}
        # The keys whose catalog the last read of an account actually answered
        # for, per account.  A read that could not be made keeps the stored list
        # and is deliberately absent here: a resolution must not treat that list
        # as the station's current answer and skip its own retry.
        self._fresh_catalogs: dict[str, set[str]] = {}
        # When this app last had a sign-in refused, per account.  A refused
        # sign-in is the station's answer about this moment, and asking again a
        # second later cannot change it -- while each attempt asks the station
        # to mint another session, on an account whose session count is exactly
        # what ran out. Transient failures are process-local; the station's
        # session-cap refusal also goes on the account and survives restart.
        self._login_refusals: dict[str, float] = {}
        # Safe outcomes of actual POSTs, also used to select the retry window.
        self._login_failures: dict[str, str] = {}
        # When the current failure was first seen.  A coordination failure that
        # repeats does not restart this clock: a sync server that stays
        # unreachable earns a few fast checks, then the ordinary sweep, instead
        # of a request every minute for as long as the process lives.
        self._login_failure_at: dict[str, float] = {}
        # When the station last refused to mint a key, per account, with the
        # code it refused with.  A rate limit and a ban are both decisions, not
        # ambiguous results, so the batch that met one stops; this stamp is what
        # keeps the unattended alignment from walking back into the same refusal
        # every thirty minutes until the station's own window has passed.
        self._create_refusals: dict[str, tuple[float, str, float]] = {}
        # Accounts whose freshly minted session has not yet had a sync of its
        # own.  The WebDAV claim that protected the attempt is deleted only
        # after that sync has published the session, so a peer never sees the
        # gap between a password POST and the bundle carrying its result.
        self._completed_login_claims: dict[str, str] = {}
        # A native browser-session erase can fail after account deletion. Keep
        # only an opaque tombstone so the UI can retry after a restart.
        self._pending_credential_cleanups: list[dict[str, str]] = []
        # Removals, not absences.  The durable document is compared as a whole
        # by the WebDAV sync, and "this machine never had it" is
        # indistinguishable from "this machine deleted it" -- which is how a
        # deleted station came back from another machine's older bundle.  These
        # name the ids this store removed and when, so the merge can refuse to
        # reinstate them.
        self._removed_stations: list[dict[str, str]] = []
        self._removed_accounts: list[dict[str, str]] = []
        # Account, station, and relay-key CRUD are one explicit draft.  Login
        # and metadata refresh may update the same in-memory state, but never
        # smuggle a draft change across the persistence boundary.
        self._pending_operations: list[dict[str, Any]] = []
        self._sending_operation: dict[str, Any] | None = None
        # Keep the pre-toggle resource state only while an automatic-grouping
        # toggle is still part of the unapplied draft. Turning it off before
        # Apply must undo the local alignment preview; after Apply the baseline
        # is discarded so manual edits continue from the current grouping.
        self._auto_grouping_draft_baselines: dict[str, dict[str, Any]] = {}
        # The remote deletes one alignment pass staged, published to dispatchers
        # so the coordinator can retire the linked slots they belonged to.
        self._last_alignment_dependencies: dict[str, Any] = {}
        # One Apply's account reads, keyed by account id.  A journal with
        # several operations on one account ran a full station round trip for
        # each of them *plus* one per reconcile pass, all inside the store lock
        # every window reads through; nothing local is written between those
        # calls, so they can share the first read.  Every remote write drops
        # the account's entry, so a pass that changed a key observes the change.
        self._apply_read_memo: dict[str, dict[str, Any]] = {}
        self._draft_staged = False
        self._import_staged = False
        # Binding counts are derived by the provider/model domain. They are
        # deliberately process-local and contain only stable IDs and counts.
        self._binding_summary: dict[tuple[str, str, str], dict[str, Any]] = {}
        self._last_action: dict[str, Any] = {}
        self._baseline_bytes: bytes | None = None
        self.revision = 0
        self.reload()

    def _stored_payload(self) -> dict[str, Any]:
        """Return the complete durable relay document, including opt-in secrets.

        This value is deliberately private: callers must use ``snapshot`` for
        the IPC-safe view.  It is shared by persistence and trusted package
        export so the package cannot accidentally omit remembered sessions or
        passwords that are required to restore a selected relay account.
        """

        return {
            "version": 3,
            "stations": [copy.deepcopy(station) for station in self._stations],
            "accounts": [_stored_account(account) for account in self._accounts],
            "pending_credential_cleanups": [
                _public_pending_cleanup(cleanup)
                for cleanup in self._pending_credential_cleanups
            ],
            "removed_stations": [copy.deepcopy(row) for row in self._removed_stations],
            "removed_accounts": [copy.deepcopy(row) for row in self._removed_accounts],
        }

    def _journal_payload(self) -> dict[str, Any]:
        """Return the durable no-secret remote-operation journal."""

        return {
            "version": 1,
            "operations": [copy.deepcopy(operation) for operation in self._pending_operations],
            "request_cooldowns": {origin: deadline for origin, deadline in self._request_cooldowns.items() if deadline > time.time()},
        }

    def _read_journal(self) -> list[dict[str, Any]]:
        try:
            payload = self._journal_store.read(default={"version": 1, "operations": []})
        except PersistenceError as exc:
            raise RelayAccountsError(safe_exception_message(exc)) from None
        if not isinstance(payload, Mapping) or payload.get("version", 1) != 1:
            raise RelayAccountsError("Relay operation storage is invalid")
        for origin, deadline in payload.get("request_cooldowns", {}).items():
            if isinstance(origin, str) and type(deadline) in (int, float) and math.isfinite(deadline) and deadline > time.time():
                key = _station_origin_key(origin)
                self._request_cooldowns[key] = max(self._request_cooldowns.get(key, 0), deadline)
        if isinstance(self._http, RelayHTTPClient):
            self._http.restore_request_cooldowns(self._request_cooldowns, self._save_request_cooldown)
        raw_operations = payload.get("operations", [])
        if not isinstance(raw_operations, list) or len(raw_operations) > MAX_PENDING_OPERATIONS:
            raise RelayAccountsError("Relay operation storage is invalid")
        operations = [_pending_operation(item) for item in raw_operations if isinstance(item, Mapping)]
        if len(operations) != len(raw_operations) or len({item["id"] for item in operations}) != len(operations):
            raise RelayAccountsError("Relay operation storage is invalid")
        return self._prune_orphan_operations(operations)

    def _prune_orphan_operations(self, operations: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Drop journaled work whose account is not in the durable document.

        An operation names the account it belongs to, so one whose account is
        gone can never run: ``_operation_account`` refuses it and Apply reports
        ``account_unavailable`` every time.  Left in place it is worse than
        dead weight, because a non-empty journal is what makes the reload mark
        the draft dirty — and a dirty draft is what makes ``_persist`` refuse
        *every* write.  A store that had ever lost an account therefore stopped
        saving anything at all: a new station lived in memory, the file never
        changed again, and the next restart silently dropped it.  The account's
        own removal is what retired the work, so the residue is discarded here,
        on read, before it can pin the draft.
        """

        if not operations:
            return []
        known = {str(account.get("id", "")) for account in self._accounts}
        retained = [operation for operation in operations if str(operation.get("account_id", "")) in known]
        if len(retained) != len(operations):
            # The durable journal is rewritten so the next reload reads a clean
            # one instead of depending on this prune running again.
            self._pending_operations = retained
            self._persist_journal()
        return retained

    def _save_request_cooldown(self, origin: str, deadline: float) -> None:
        self._request_cooldowns[origin] = max(self._request_cooldowns.get(origin, 0), deadline)
        self._persist_journal()

    def _persist_journal(self) -> None:
        try:
            if self._pending_operations or any(deadline > time.time() for deadline in self._request_cooldowns.values()):
                self._journal_store.write(self._journal_payload())
            elif self.journal_path.exists():
                # AtomicJSONStore has no delete primitive. An empty journal is
                # enough to make replay state unambiguous after a restart.
                self._journal_store.write({"version": 1, "operations": []})
        except PersistenceError as exc:
            raise RelayAccountsError(safe_exception_message(exc)) from None

    def _has_staged_changes(self) -> bool:
        return self._draft_staged or self._import_staged or bool(self._pending_operations)

    def _crud_projection(self) -> dict[str, Any]:
        """Return the persisted CRUD shape without volatile cleanup tombstones.

        Pending credential cleanups never count as staged changes, so they are
        excluded here as well. Comparing this projection against the durable
        baseline decides whether an in-draft add that was removed again
        cancels out to a clean draft.
        """

        payload = self._stored_payload()
        return {
            "stations": payload.get("stations", []),
            "accounts": payload.get("accounts", []),
        }

    def _baseline_crud_projection(self) -> dict[str, Any]:
        default: dict[str, Any] = {"stations": [], "accounts": []}
        raw = self._baseline_bytes
        if not raw:
            return default
        try:
            loaded = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return default
        if not isinstance(loaded, Mapping):
            return default
        return {
            "stations": loaded.get("stations", []),
            "accounts": loaded.get("accounts", []),
        }

    def _draft_staged_from_baseline(self) -> bool:
        """Recompute the CRUD staged flag by diffing against durable storage.

        Removing an account or station that was only added inside the current
        unapplied draft must return the draft to clean, so closing the window
        does not ask the user to discard changes that never effectively
        existed. Any remaining difference (including login/session metadata)
        conservatively keeps the draft dirty.
        """

        return self._crud_projection() != self._baseline_crud_projection()

    def _read_storage_bytes(self) -> bytes | None:
        try:
            return read_bytes(self.storage_path)
        except PersistenceError as exc:
            raise RelayAccountsError(safe_exception_message(exc)) from None

    def _persist(self, *, force: bool = False) -> None:
        # No ordinary relay CRUD may write the durable account file until the
        # shared Apply coordinator explicitly commits it.
        if self._has_staged_changes() and not force:
            return
        try:
            self._store.write(self._stored_payload())
            self._baseline_bytes = self._read_storage_bytes()
        except PersistenceError as exc:
            raise RelayAccountsError(safe_exception_message(exc)) from None

    def _persist_login_fields(
        self, account: Mapping[str, Any], fields: tuple[str, ...], *, new_account: bool = False,
    ) -> None:
        # A verified login updates the saved identity even during a CRUD draft.
        # Write just its authentication fields, never the draft's station or keys.
        if not self._has_staged_changes():
            self._persist()
            return
        document = json.loads(self._baseline_bytes) if self._baseline_bytes else {
            "version": 3, "accounts": [], "stations": [],
        }
        saved = next((row for row in document["accounts"] if row["id"] == account["id"]), None)
        if saved is not None and any(saved.get(key) != account[key] for key in ("station_id", "type")):
            return  # An edited site still belongs to its unapplied draft.
        if saved is None and not new_account:
            return  # A manually added draft is persisted by its own Apply.
        if self._read_storage_bytes() != self._baseline_bytes:
            raise RelayAccountsError("Relay account storage changed; reload before saving the sign-in")
        stored = _stored_account(account)
        if saved is None:
            station_id = account["station_id"]
            saved_station = next((row for row in document["stations"] if row["id"] == station_id), None)
            if saved_station is None:
                document["stations"].append(copy.deepcopy(self._stations[self._station_index(station_id)]))
            elif (
                saved_station.get("type") != account["type"]
                or saved_station.get("origin") != self._station_origin(account["station_id"])
            ):
                raise RelayAccountsError("Apply the edited relay station before saving its new account")
            document["accounts"].append(stored)
        else:
            saved.update((key, stored[key]) for key in fields)
        try:
            self._store.write(document)
            self._baseline_bytes = self._read_storage_bytes()
        except PersistenceError as exc:
            raise RelayAccountsError(safe_exception_message(exc)) from None

    def _save_verified_login(self, account: Mapping[str, Any], fields: tuple[str, ...], *, new_account: bool = False) -> None:
        account_id = account["id"]
        if pending := self._pending_login_saves.get(account_id):
            fields = tuple(dict.fromkeys((*pending[0], *fields)))
            new_account = new_account or pending[1]
        try:
            self._persist_login_fields(account, fields, new_account=new_account)
        except RelayAccountsError as exc:
            self._pending_login_saves[account_id] = (fields, new_account)
            raise RelayLoginSaveError(str(exc)) from None
        except Exception as exc:
            self._pending_login_saves[account_id] = (fields, new_account)
            raise RelayLoginSaveError(safe_exception_message(exc)) from None
        self._pending_login_saves.pop(account_id, None)
        if "session_issued_at" in fields and account["session_issued_at"]:
            self._session_saved()

    def flush_pending_login_saves(self) -> None:
        """A bundle install must not replace a session still waiting to be saved."""
        for account_id in tuple(self._pending_login_saves):
            self._save_verified_login(self._accounts[self._index(account_id)], ())

    def transaction_checkpoint(self) -> dict[str, Any]:
        """Capture only mutable relay state; the HTTP client stays shared."""

        return {
            "stations": copy.deepcopy(self._stations),
            "accounts": copy.deepcopy(self._accounts),
            "session_secrets": copy.deepcopy(self._session_secrets),
            "resource_secret_cache": copy.deepcopy(self._resource_secret_cache),
            "pending_credential_cleanups": copy.deepcopy(self._pending_credential_cleanups),
            "removed_stations": copy.deepcopy(self._removed_stations),
            "removed_accounts": copy.deepcopy(self._removed_accounts),
            "pending_operations": copy.deepcopy(self._pending_operations),
            "auto_grouping_draft_baselines": copy.deepcopy(self._auto_grouping_draft_baselines),
            "draft_staged": self._draft_staged,
            "import_staged": self._import_staged,
            "binding_summary": copy.deepcopy(self._binding_summary),
            "last_action": copy.deepcopy(self._last_action),
            "baseline_bytes": self._baseline_bytes,
            "revision": self.revision,
        }

    def restore_transaction(self, checkpoint: Mapping[str, Any]) -> None:
        stations = checkpoint.get("stations")
        accounts = checkpoint.get("accounts")
        secrets = checkpoint.get("session_secrets")
        resource_secrets = checkpoint.get("resource_secret_cache")
        pending_cleanups = checkpoint.get("pending_credential_cleanups")
        removed_stations = checkpoint.get("removed_stations")
        removed_accounts = checkpoint.get("removed_accounts")
        pending_operations = checkpoint.get("pending_operations")
        auto_grouping_draft_baselines = checkpoint.get("auto_grouping_draft_baselines")
        draft_staged = checkpoint.get("draft_staged")
        import_staged = checkpoint.get("import_staged")
        binding_summary = checkpoint.get("binding_summary")
        last_action = checkpoint.get("last_action")
        baseline_bytes = checkpoint.get("baseline_bytes")
        revision = checkpoint.get("revision")
        if (
            not isinstance(stations, list)
            or any(not isinstance(item, Mapping) for item in stations)
            or not isinstance(accounts, list)
            or not isinstance(secrets, Mapping)
            or not isinstance(resource_secrets, Mapping)
            or not isinstance(pending_cleanups, list)
            or not isinstance(removed_stations, list)
            or not isinstance(removed_accounts, list)
            or not isinstance(pending_operations, list)
            or not isinstance(auto_grouping_draft_baselines, Mapping)
            or type(draft_staged) is not bool
            or type(import_staged) is not bool
            or not isinstance(binding_summary, Mapping)
            or not isinstance(last_action, Mapping)
            or (baseline_bytes is not None and not isinstance(baseline_bytes, bytes))
            or type(revision) is not int
        ):
            raise RelayAccountsError("Relay account rollback failed")
        self._stations = copy.deepcopy([dict(item) for item in stations])
        self._accounts = copy.deepcopy(accounts)
        self._session_secrets = copy.deepcopy(dict(secrets))
        self._resource_secret_cache = copy.deepcopy(dict(resource_secrets))
        self._pending_credential_cleanups = copy.deepcopy(pending_cleanups)
        self._removed_stations = copy.deepcopy(removed_stations)
        self._removed_accounts = copy.deepcopy(removed_accounts)
        self._pending_operations = copy.deepcopy(pending_operations)
        self._auto_grouping_draft_baselines = copy.deepcopy(dict(auto_grouping_draft_baselines))
        self._draft_staged = draft_staged
        self._import_staged = import_staged
        self._binding_summary = copy.deepcopy(dict(binding_summary))
        self._last_action = copy.deepcopy(dict(last_action))
        self._baseline_bytes = baseline_bytes
        self.revision = revision

    def restore_apply_transaction(self, checkpoint: Mapping[str, Any]) -> None:
        # Apply can renew a session while resolving a linked key. Its rollback
        # restores settings, but must not put a spent session back on disk.
        prior = {account["id"]: account for account in checkpoint["accounts"]}
        renewed = {
            account["id"]: account for account in self._accounts
            if (old := prior.get(account["id"])) is not None
            and all(old[key] == account[key] for key in ("station_id", "type"))
            and account["session"] and any(old[key] != account[key] for key in ("session", "auto_login_unconfirmed"))
        }
        self.restore_transaction(checkpoint)
        for account_id, session_owner in renewed.items():
            account = self._accounts[self._index(account_id)]
            account.update((key, copy.deepcopy(session_owner[key])) for key in _VERIFIED_LOGIN_FIELDS)
            self._session_secrets[account_id] = copy.deepcopy(account["session"])
            self._save_verified_login(account, _VERIFIED_LOGIN_FIELDS)

    def _index(self, value: object) -> int:
        account_id = _account_id(value)
        for index, account in enumerate(self._accounts):
            if account["id"] == account_id:
                return index
        raise RelayAccountsError("Relay account is unavailable")

    def _station_index(self, value: object) -> int:
        station_id = _station_id(value)
        for index, station in enumerate(self._stations):
            if station["id"] == station_id:
                return index
        raise RelayAccountsError("Relay station is unavailable")

    def _station_origin(self, station_id: object) -> str:
        return self._stations[self._station_index(station_id)]["origin"]

    def _account_origin(self, account: Mapping[str, Any]) -> str:
        return self._station_origin(account["station_id"])

    def _station_for_origin(self, origin: str) -> int | None:
        key = _station_origin_key(origin)
        for index, station in enumerate(self._stations):
            if _station_origin_key(station["origin"]) == key:
                return index
        return None

    def _station_account_count(self, station_id: str) -> int:
        return sum(1 for account in self._accounts if account.get("station_id") == station_id)

    def _new_station(self, *, name: object, origin: object, station_type: object, station_id: object | None = None) -> dict[str, str]:
        normalized_origin = _origin(origin)
        parsed_type = str(station_type)
        if parsed_type not in ACCOUNT_TYPES:
            raise RelayAccountsError("Relay station type is invalid")
        station = _private_station(
            {
                "id": station_id or f"station-{uuid.uuid4().hex}",
                "name": name,
                "origin": normalized_origin,
                "type": parsed_type,
            }
        )
        if self._station_for_origin(station["origin"]) is not None:
            raise RelayAccountsError("Relay station already exists")
        if len(self._stations) >= MAX_STATIONS:
            raise RelayAccountsError("Relay station limit reached")
        return station

    @staticmethod
    def _invalidate_account_session(account: Mapping[str, Any], origin: str) -> dict[str, Any]:
        """Move an account to a new host without reusing old credentials."""

        next_account = copy.deepcopy(dict(account))
        next_account["origin"] = origin
        next_account["login_status"] = "signed_out"
        next_account["password"] = ""
        next_account["session"] = {}
        next_account["session_issued_at"] = ""
        next_account["session_limit_at"] = ""
        next_account["auto_login_unconfirmed"] = False
        # The account id names a user on the old host: keeping it would send a
        # header that host never issued.
        next_account["user_id"] = ""
        next_account["balance"] = None
        next_account["balance_observed_at"] = ""
        next_account["last_updated_at"] = ""
        next_account["resource_status"] = "idle"
        next_account["resource_error"] = "none"
        next_account["resources"] = []
        next_account["groups"] = []
        return next_account

    def _retain_pending_cleanup(self, *, account_id: str, label: str, kind: str) -> None:
        cleanup = _pending_cleanup(
            {"account_id": account_id, "label": label, "kind": kind}
        )
        retained = [
            item
            for item in self._pending_credential_cleanups
            if not (item["account_id"] == cleanup["account_id"] and item["kind"] == cleanup["kind"])
        ]
        if len(retained) >= MAX_PENDING_CLEANUPS:
            raise RelayAccountsError("Relay credential cleanup limit reached")
        self._pending_credential_cleanups = [*retained, cleanup]

    def set_binding_summary(self, summary: object) -> None:
        """Accept provider-derived link counts without exposing provider state.

        The Core coordinator may call this before taking a snapshot. The
        summary is never persisted because providers/models remain the source
        of truth for bindings.
        """

        raw_items = summary.get("resources", []) if isinstance(summary, Mapping) else summary
        if raw_items is None:
            raw_items = []
        if not isinstance(raw_items, Sequence) or isinstance(raw_items, (str, bytes, bytearray)):
            raise RelayAccountsError("Relay binding summary is invalid")
        parsed: dict[tuple[str, str, str], dict[str, Any]] = {}
        for raw in raw_items:
            if not isinstance(raw, Mapping):
                raise RelayAccountsError("Relay binding summary is invalid")
            key = (
                _station_id(raw.get("station_id")),
                _account_id(raw.get("account_id")),
                _resource_id(raw.get("resource_id")),
            )
            count = raw.get("linked_model_count", raw.get("model_count", 0))
            if type(count) is not int or count < 0:
                raise RelayAccountsError("Relay binding summary is invalid")
            status = str(raw.get("binding_status", "linked" if count else "independent"))
            parsed[key] = {
                "linked_model_count": count,
                "binding_status": status[:64] if status else "independent",
            }
        self._binding_summary = parsed

    def abandoned_operation_count(self) -> int:
        """The operations this Core has written off, for the Apply that reports them.

        A written-off operation is finished work with a reason attached, not
        outstanding work.  The coordinator asks this so a station that refused
        the same create three times does not refuse the Apply that has to clear
        it: without it the journal could never drain, because the pass that would
        finalize the failure raised before reaching the finalize.
        """

        return sum(1 for operation in self._pending_operations if operation.get("state") == "failed")

    def _pending_operation_summary(self) -> dict[str, int]:
        summary = {
            "total": len(self._pending_operations),
            "staged": 0,
            "remote_applied": 0,
            "local_pending": 0,
            "completed": 0,
            "failed": 0,
            "destructive": 0,
        }
        for operation in self._pending_operations:
            state = str(operation.get("state", "staged"))
            if state in summary:
                summary[state] += 1
            if operation.get("kind") == "api_key_delete":
                summary["destructive"] += 1
        return summary

    def _resource_binding_summary(self, station_id: str, account_id: str, resource_id: str) -> dict[str, Any]:
        return self._binding_summary.get(
            (station_id, account_id, resource_id),
            {"linked_model_count": 0, "binding_status": "independent"},
        )

    def snapshot(self) -> dict[str, Any]:
        accounts: list[dict[str, Any]] = []
        for account in self._accounts:
            public = _public_account(account)
            station_id = str(account.get("station_id", ""))
            account_id = str(account.get("id", ""))
            if account_id in self._pending_login_saves:
                public.update(login_status="unknown", login_observed_seconds_ago=None)
            failure = self._login_failures.get(account_id)
            if failure == "session_limit":
                failure = None  # The durable refusal and its deadline own the hint.
            if not failure and account["session_limit_at"] and self._login_refusal_remaining(account_id):
                failure = "session_limit"
            if not failure and account["auto_login_unconfirmed"] and account["login_status"] == "expired":
                failure = "session_unconfirmed"
            if failure and (failure.startswith("sync_") or _has_saved_password(account)) and account["login_status"] != "signed_in":
                public["login_failure"] = failure
                if failure == "session_limit":
                    public["login_failure_at"] = account["session_limit_at"]
            account_operations = [
                operation for operation in self._pending_operations if operation.get("account_id") == account_id
            ]
            linked_model_count = 0
            for resource in public["resources"]:
                resource_id = str(resource.get("id", ""))
                binding = self._resource_binding_summary(station_id, account_id, resource_id)
                resource_operations = [
                    operation
                    for operation in account_operations
                    if resource_id in {operation.get("resource_id"), operation.get("remote_resource_id")}
                ]
                resource["linked_model_count"] = int(binding.get("linked_model_count", 0))
                resource["binding_status"] = str(binding.get("binding_status", "independent"))
                resource["last_synced_at"] = str(account.get("last_updated_at", ""))
                resource["pending_operation_count"] = len(resource_operations)
                resource["pending_operation_kinds"] = [
                    str(operation.get("kind", "")) for operation in resource_operations
                ]
                resource["pending_delete"] = any(
                    operation.get("kind") == "api_key_delete" for operation in resource_operations
                )
                linked_model_count += resource["linked_model_count"]
            public["linked_model_count"] = linked_model_count
            public["pending_operation_count"] = len(account_operations)
            limiter = getattr(self._http, "rate_limit_remaining", None)
            public["request_retry_after_seconds"] = math.ceil(limiter(account["origin"])) if callable(limiter) else 0
            accounts.append(public)
        stations: list[dict[str, Any]] = []
        for station in self._stations:
            public = _public_station(station, self._station_account_count(station["id"]))
            station_accounts = [account for account in accounts if account.get("station_id") == station["id"]]
            public["linked_model_count"] = sum(int(account.get("linked_model_count", 0)) for account in station_accounts)
            public["pending_operation_count"] = sum(
                int(account.get("pending_operation_count", 0)) for account in station_accounts
            )
            stations.append(public)
        pending_cleanups = [
            _public_pending_cleanup(cleanup)
            for cleanup in self._pending_credential_cleanups
        ]
        pending_operations = [
            _public_pending_operation(operation)
            for operation in self._pending_operations
        ]
        return {
            "domain": self.name,
            "revision": self.revision,
            "stations": stations,
            "station_count": len(stations),
            "accounts": accounts,
            "account_count": len(accounts),
            # The tombstones are secret-free (an id, a label, a kind), and the
            # *only* half that can erase a native keychain entry is the host, so
            # this list has to survive the snapshot.  The storage key names the
            # credential it is about; this one may not — a name carrying
            # ``credential`` is redacted to the string ``configured`` on the way
            # out, which is how the pane's 重试清理 row and the host's own
            # confirmation of a Core-side removal both read an empty list.
            "pending_cleanups": pending_cleanups,
            "pending_operations": pending_operations,
            "pending_operation_count": len(pending_operations),
            "pending_operation_summary": self._pending_operation_summary(),
            # The window one login observation answers later checks for.  The
            # account pane reads it (with each account's own observation age)
            # to decide whether entering the pane needs a station round trip at
            # all, so both sides apply one number.
            "session_recheck_seconds": self._session_recheck_seconds(),
            # Where each station family serves its sign-in form, its console and
            # its usage log.  Published because every host that opens a station
            # page needs the same answer, and a host that keeps its own copy is
            # a host that can disagree: the macOS leaf had been taught `/login`
            # while Core still opened the origin, so the sign-in window drew the
            # station's marketing home on the web host alone.
            "station_surfaces": {family: dict(paths) for family, paths in STATION_SURFACES.items()},
            "last_action": copy.deepcopy(self._last_action),
        }

    def draft_state(self) -> object:
        if not self._has_staged_changes():
            return {}
        # Core owns this value in-process. It is intentionally richer than the
        # snapshot so remembered credentials can still be committed without
        # ever crossing IPC.
        return {
            "storage": self._stored_payload(),
            "operations": self._journal_payload()["operations"],
        }

    def _migration_station(
        self,
        account: Mapping[str, Any],
        *,
        used_ids: set[str],
        used_origins: set[str],
    ) -> dict[str, str]:
        if len(used_ids) >= MAX_STATIONS:
            raise RelayAccountsError("Relay station limit reached")
        origin = _origin(account.get("origin"))
        key = _station_origin_key(origin)
        if key in used_origins:
            raise RelayAccountsError("Relay station storage is invalid")
        station_id = f"station-{uuid.uuid4().hex}"
        while station_id in used_ids:
            station_id = f"station-{uuid.uuid4().hex}"
        return _private_station(
            {
                "id": station_id,
                "name": account.get("station_name", account.get("label", "")),
                "origin": origin,
                "type": account.get("type"),
            },
            fallback_name=_station_display_name(origin),
        )

    def _decode_storage(
        self,
        loaded: Mapping[str, Any],
    ) -> tuple[
        list[dict[str, str]],
        list[dict[str, Any]],
        list[dict[str, str]],
        list[dict[str, str]],
        list[dict[str, str]],
        bool,
    ]:
        """Validate one durable relay document without mutating disk or state."""

        if not isinstance(loaded, Mapping):
            raise RelayAccountsError("Relay account storage is invalid")
        if loaded.get("version", 1) not in {1, 3}:
            raise RelayAccountsError("Relay account storage version is unsupported")
        raw_accounts = loaded.get("accounts", [])
        if not isinstance(raw_accounts, list) or len(raw_accounts) > MAX_ACCOUNTS:
            raise RelayAccountsError("Relay account storage is invalid")
        accounts = [_reloaded_account(item) for item in raw_accounts if isinstance(item, Mapping)]
        if len(accounts) != len(raw_accounts) or len({item["id"] for item in accounts}) != len(accounts):
            raise RelayAccountsError("Relay account storage is invalid")

        raw_stations = loaded.get("stations", [])
        if not isinstance(raw_stations, list) or len(raw_stations) > MAX_STATIONS:
            raise RelayAccountsError("Relay station storage is invalid")

        # Station identity is the normalized deployment origin, not the
        # display name.  Deduplicate persisted stations before attaching
        # accounts so older or hand-edited files cannot create two groups for
        # one base URL.
        stations: list[dict[str, str]] = []
        station_by_id: dict[str, dict[str, str]] = {}
        station_by_origin: dict[str, dict[str, str]] = {}
        station_aliases: dict[str, str] = {}
        for raw in raw_stations:
            if not isinstance(raw, Mapping):
                raise RelayAccountsError("Relay station storage is invalid")
            raw_origin = raw.get("origin", raw.get("base_url", ""))
            raw_key = _station_origin_key(str(raw_origin))
            fallback_type = next(
                (
                    str(account.get("type", ""))
                    for account in accounts
                    if isinstance(account, Mapping)
                    and str(account.get("origin", "")).strip()
                    and _station_origin_key(str(account.get("origin", ""))) == raw_key
                ),
                "newapi",
            )
            station = _private_station(raw, fallback_type=fallback_type)
            if station["id"] in station_by_id:
                raise RelayAccountsError("Relay station storage is invalid")
            key = _station_origin_key(station["origin"])
            existing = station_by_origin.get(key)
            if existing is not None:
                station_aliases[station["id"]] = existing["id"]
                continue
            stations.append(station)
            station_by_id[station["id"]] = station
            station_by_origin[key] = station

        # Files written before the station model have no ``stations`` array.
        # Create one group per normalized account origin and use the first
        # account label as a stable migration name.
        migrated_missing_station = False
        relinked_accounts = False
        for account in accounts:
            raw_station_id = account.get("station_id", "")
            station: dict[str, str] | None = None
            if isinstance(raw_station_id, str) and raw_station_id:
                station = station_by_id.get(station_aliases.get(raw_station_id, raw_station_id))
            if station is None:
                key = _station_origin_key(account["origin"])
                station = station_by_origin.get(key)
            if station is None:
                station = self._migration_station(
                    account,
                    used_ids=set(station_by_id),
                    used_origins=set(station_by_origin),
                )
                stations.append(station)
                station_by_id[station["id"]] = station
                station_by_origin[_station_origin_key(station["origin"])] = station
                migrated_missing_station = True
            # The station URL is the source of truth for every account in a
            # group.  This repairs old records with an absent or stale
            # ``station_id`` while preserving the account's other metadata.
            if account.get("station_id") != station["id"] or account.get("origin") != station["origin"]:
                relinked_accounts = True
            account["station_id"] = station["id"]
            account["origin"] = station["origin"]
            repaired_label = _account_label_for_station(account.get("label"), station)
            if account.get("label") != repaired_label:
                relinked_accounts = True
                account["label"] = repaired_label

        raw_cleanups = loaded.get("pending_credential_cleanups", [])
        if not isinstance(raw_cleanups, list) or len(raw_cleanups) > MAX_PENDING_CLEANUPS:
            raise RelayAccountsError("Relay cleanup storage is invalid")
        pending_cleanups = [_pending_cleanup(item) for item in raw_cleanups if isinstance(item, Mapping)]
        cleanup_keys = {(item["account_id"], item["kind"]) for item in pending_cleanups}
        account_ids = {account["id"] for account in accounts}
        has_invalid_cleanup_owner = any(
            cleanup["kind"] == "credentials" and cleanup["account_id"] in account_ids
            for cleanup in pending_cleanups
        )
        if (
            len(pending_cleanups) != len(raw_cleanups)
            or len(cleanup_keys) != len(pending_cleanups)
            or has_invalid_cleanup_owner
        ):
            raise RelayAccountsError("Relay cleanup storage is invalid")
        removed_stations = self._decode_removals(
            loaded.get("removed_stations"),
            label="Relay station",
            present=station_by_id,
        )
        removed_accounts = self._decode_removals(
            loaded.get("removed_accounts"),
            label="Relay account",
            present=account_ids,
        )
        migrated = (
            loaded.get("version") != 3
            or "stations" not in loaded
            or migrated_missing_station
            or relinked_accounts
            or any(not isinstance(item.get("station_id"), str) or not item.get("station_id") for item in raw_accounts if isinstance(item, Mapping))
            or len(stations) != len(raw_stations)
            or any(
                isinstance(item, Mapping) and ("origin" in item or "base_url" in item)
                for item in raw_accounts
            )
            or _removals_changed(loaded.get("removed_stations"), removed_stations)
            or _removals_changed(loaded.get("removed_accounts"), removed_accounts)
        )
        return stations, accounts, pending_cleanups, removed_stations, removed_accounts, migrated

    def _decode_removals(self, raw: object, *, label: str, present: Collection[str]) -> list[dict[str, str]]:
        """Validate one tombstone list, dropping ids the document holds again.

        A document that carries both a row and a tombstone for the same id says
        two things at once.  The row is the later fact -- an import, a package,
        a sign-in that reused the file -- so the tombstone is dropped rather
        than failing the whole file: nothing is protected by keeping it, and
        rejecting saves the reader nothing.
        """

        if raw is None:
            return []
        if not isinstance(raw, list) or len(raw) > MAX_REMOVED_ROWS:
            raise RelayAccountsError("Relay removal storage is invalid")
        rows = [_removed_row(item, label) for item in raw if isinstance(item, Mapping)]
        if len(rows) != len(raw):
            raise RelayAccountsError("Relay removal storage is invalid")
        kept: list[dict[str, str]] = []
        seen: set[str] = set()
        for row in rows:
            if row["id"] in seen:
                continue
            seen.add(row["id"])
            if row["id"] in present:
                continue
            kept.append(row)
        return kept

    def _replace_storage_state(self, loaded: Mapping[str, Any]) -> bool:
        (
            stations,
            accounts,
            pending_cleanups,
            removed_stations,
            removed_accounts,
            migrated,
        ) = self._decode_storage(loaded)
        self._stations = stations
        self._accounts = accounts
        self._pending_credential_cleanups = pending_cleanups
        self._removed_stations = removed_stations
        self._removed_accounts = removed_accounts
        # A reload or package replacement invalidates every process-local
        # credential. Reusing an account id from another file must never reuse
        # the previous file's browser session or API-key cache.
        self._session_secrets = {}
        self._pending_login_saves.clear()
        self._balance_observations.clear()
        self._resource_secret_cache = {}
        return migrated

    def persistence_paths(self) -> tuple[Path, ...]:
        return (self.storage_path,)

    def external_disk_state(self) -> dict[str, bool]:
        current = self._read_storage_bytes()
        return {"changed": current != self._baseline_bytes, "exists": current is not None}

    def external_disk_identity(self) -> str:
        current = self._read_storage_bytes()
        return "missing" if current is None else hashlib.sha256(b"present\0" + current).hexdigest()

    def rebase_external_disk(self) -> dict[str, Any]:
        self._baseline_bytes = self._read_storage_bytes()
        self.revision += 1
        return self.snapshot()

    def reload(self) -> dict[str, Any]:
        try:
            loaded = self._store.read(
                default={"version": 1, "accounts": [], "pending_credential_cleanups": []}
            )
        except PersistenceError as exc:
            raise RelayAccountsError(safe_exception_message(exc)) from None
        if not isinstance(loaded, Mapping):
            raise RelayAccountsError("Relay account storage is invalid")
        migrated = self._replace_storage_state(loaded)
        # The prune runs before the draft flag is derived: the flag is what
        # decides whether this store may be written at all.
        self._pending_operations = self._read_journal()
        self._auto_grouping_draft_baselines = {}
        self._draft_staged = bool(self._pending_operations)
        self._import_staged = False
        self._last_action = {}
        self._binding_summary = {}
        self._baseline_bytes = self._read_storage_bytes()
        if migrated:
            self._persist(force=True)
        self.revision += 1
        return self.snapshot()

    def detect_type(self, origin: object) -> dict[str, str | None]:
        """Classify a relay using fixed public endpoints only.

        The two probes have deliberately narrow signatures: New API exposes a
        public ``/api/status`` response with a boolean ``success`` field,
        while Sub2API's key endpoint keeps its ``code``/``message`` envelope
        even when it correctly rejects an unauthenticated request.  No
        response body, HTTP status, URL, or error text leaves this method.
        """

        normalized = _origin(origin)
        probe = getattr(self._http, "probe", None)
        if not callable(probe):
            return {"detected_type": None, "confidence": "unknown"}

        def read(path: str) -> tuple[int, Mapping[str, Any] | None]:
            try:
                result = probe(normalized, path)
            except Exception:
                return 0, None
            if (
                not isinstance(result, tuple)
                or len(result) != 2
                or type(result[0]) is not int
            ):
                return 0, None
            return result[0], result[1] if isinstance(result[1], Mapping) else None

        status, payload = read("/api/status")
        if _is_newapi_status(status, payload):
            return {"detected_type": "newapi", "confidence": "high"}

        status, payload = read("/api/v1/keys?page=1&page_size=1")
        if _is_sub2api_keys(status, payload):
            return {"detected_type": "sub2api", "confidence": "high"}
        return {"detected_type": None, "confidence": "unknown"}

    def _account_station(
        self,
        data: Mapping[str, Any],
        account_type: str,
    ) -> tuple[dict[str, str], str]:
        """Resolve an account's station, creating one for a new base URL."""

        nested = data.get("station")
        station_data = dict(nested) if isinstance(nested, Mapping) else {}
        station_id_value = data.get("station_id", station_data.get("id"))
        station_name_value = data.get("station_name", station_data.get("name", data.get("name")))
        station_type_value = data.get("station_type", station_data.get("type", account_type))
        station_origin_value = data.get(
            "station_origin",
            station_data.get("origin", station_data.get("base_url", data.get("base_url"))),
        )

        if station_id_value:
            station = self._stations[self._station_index(station_id_value)]
            account_origin_value = data.get("origin", station["origin"])
            account_origin = _origin(account_origin_value)
            if _station_origin_key(account_origin) != _station_origin_key(station["origin"]):
                raise RelayAccountsError("Relay account origin does not match the selected station")
            return station, station["origin"]

        account_origin_value = data.get("origin", station_origin_value)
        account_origin = _origin(account_origin_value)
        if station_origin_value:
            candidate_origin = _origin(station_origin_value)
            if _station_origin_key(candidate_origin) != _station_origin_key(account_origin):
                raise RelayAccountsError("Relay station origin does not match the account origin")
        else:
            candidate_origin = account_origin
        existing_index = self._station_for_origin(candidate_origin)
        if existing_index is not None:
            return self._stations[existing_index], self._stations[existing_index]["origin"]

        station_name = station_name_value
        if not station_name:
            station_name = data.get("label") or _station_display_name(candidate_origin)
        station = self._new_station(
            name=station_name,
            origin=candidate_origin,
            station_type=station_type_value,
        )
        self._stations.append(station)
        return station, station["origin"]

    def _update_station(self, data: Mapping[str, Any]) -> None:
        station_id = data.get("id", data.get("station_id"))
        index = self._station_index(station_id)
        current = self._stations[index]
        old_origin = current["origin"]
        origin_value = data.get("origin", data.get("base_url", old_origin))
        new_origin = _origin(origin_value)
        new_name = _station_name(
            data.get(
                "name",
                data.get("station_name", data.get("display_name", data.get("label", current["name"]))),
            ),
            current["name"],
        )
        new_type = str(data.get("type", data.get("station_type", data.get("account_type", current["type"]))))
        if new_type not in ACCOUNT_TYPES:
            raise RelayAccountsError("Relay station type is invalid")

        duplicate_index = self._station_for_origin(new_origin)
        if duplicate_index is not None and duplicate_index != index:
            # An explicit URL edit onto an existing deployment merges the two
            # groups.  The edited group's name/type win because the user just
            # confirmed those values in the station editor.
            target = self._stations[duplicate_index]
            target["name"] = new_name
            target["type"] = new_type
            source_id = current["id"]
            target_id = target["id"]
            for account_index, account in enumerate(self._accounts):
                if account.get("station_id") not in {source_id, target_id}:
                    continue
                origin_changed = _station_origin_key(str(account.get("origin", ""))) != _station_origin_key(target["origin"])
                type_changed = str(account.get("type", "")) != new_type
                if origin_changed or type_changed:
                    self._session_secrets.pop(str(account["id"]), None)
                    moved = self._invalidate_account_session(account, target["origin"])
                else:
                    moved = copy.deepcopy(account)
                    moved["origin"] = target["origin"]
                moved["type"] = new_type
                moved["station_id"] = target_id
                moved["label"] = _account_label_for_station(moved.get("label"), target)
                self._accounts[account_index] = _private_account(moved)
            self._stations.pop(index)
            self._remember_removal(station_ids=(source_id,))
            return

        self._stations[index] = {
            "id": current["id"],
            "name": new_name,
            "origin": new_origin,
            "type": new_type,
        }
        origin_changed = _station_origin_key(old_origin) != _station_origin_key(new_origin)
        for account_index, account in enumerate(self._accounts):
            if account.get("station_id") != current["id"]:
                continue
            if origin_changed:
                self._session_secrets.pop(str(account["id"]), None)
                updated = self._invalidate_account_session(account, new_origin)
            else:
                updated = copy.deepcopy(account)
                updated["origin"] = new_origin
            if str(account.get("type", "")) != new_type:
                self._session_secrets.pop(str(account["id"]), None)
                updated = self._invalidate_account_session(account, new_origin)
            updated["type"] = new_type
            updated["label"] = _account_label_for_station(updated.get("label"), self._stations[index])
            self._accounts[account_index] = _private_account(updated)

    def _move_account_to_station(self, index: int, station: Mapping[str, str]) -> None:
        account = self._accounts[index]
        old_station_id = str(account.get("station_id", ""))
        old_origin = str(account.get("origin", ""))
        new_origin = str(station["origin"])
        origin_changed = _station_origin_key(old_origin) != _station_origin_key(new_origin)
        if origin_changed:
            self._session_secrets.pop(str(account["id"]), None)
            updated = self._invalidate_account_session(account, new_origin)
        else:
            updated = copy.deepcopy(account)
            updated["origin"] = new_origin
        updated["station_id"] = station["id"]
        updated["label"] = _account_label_for_station(updated.get("label"), station)
        self._accounts[index] = _private_account(updated)
        if old_station_id and old_station_id != station["id"] and self._station_account_count(old_station_id) == 0:
            self._stations = [item for item in self._stations if item["id"] != old_station_id]
            self._remember_removal(station_ids=(old_station_id,))

    def _new_pending_operation(
        self,
        *,
        kind: str,
        account: Mapping[str, Any],
        resource_id: object,
        changes: Mapping[str, Any] | None = None,
        dependency_policy: object = "detach",
        known_resource_ids: Sequence[str] = (),
    ) -> dict[str, Any]:
        if len(self._pending_operations) >= MAX_PENDING_OPERATIONS:
            raise RelayAccountsError("Relay operation limit reached")
        operation = _pending_operation(
            {
                "id": f"op-{uuid.uuid4().hex}",
                "kind": kind,
                "state": "staged",
                "station_id": account.get("station_id"),
                "account_id": account.get("id"),
                "resource_id": resource_id,
                "changes": dict(changes or {}),
                "dependency_policy": dependency_policy,
                "known_resource_ids": list(known_resource_ids),
                "created_at": _utc_now_iso(),
                "updated_at": _utc_now_iso(),
            }
        )
        self._pending_operations.append(operation)
        self._draft_staged = True
        return operation

    def _pending_for_resource(self, account_id: str, resource_id: str) -> list[dict[str, Any]]:
        sending = self._sending_operation
        if sending is not None and (sending.get("account_id"), sending.get("resource_id")) == (account_id, resource_id):
            raise RelayAccountsError("This relay API key already has an operation in progress")
        return [
            operation
            for operation in self._pending_operations
            if operation.get("account_id") == account_id
            and resource_id in {operation.get("resource_id"), operation.get("remote_resource_id")}
            and operation.get("state") != "completed"
        ]

    def _update_pending_operation(self, operation: dict[str, Any], **updates: object) -> None:
        candidate = copy.deepcopy(operation)
        candidate.update(updates)
        candidate["updated_at"] = _utc_now_iso()
        operation.clear()
        operation.update(_pending_operation(candidate))

    def _reapply_pending_resource_changes(self, index: int) -> None:
        """Re-apply this account's staged edits onto a fresh station reading.

        Called after a successful read so one account shape carries both the
        station's facts and the changes this Core has staged but not yet sent.
        A resource the station no longer reports is skipped: the operation stays
        in the journal and Apply reports it, which is the honest answer for work
        whose target moved.
        """

        account = self._accounts[index]
        account_id = str(account.get("id", ""))
        for operation in self._pending_operations:
            if operation.get("account_id") != account_id:
                continue
            if operation.get("state") in {"completed"}:
                continue
            kind = operation.get("kind")
            resource_id = str(
                operation.get("remote_resource_id") or operation.get("resource_id") or ""
            )
            if not resource_id:
                continue
            if kind == "api_key_delete":
                # The row leaves the sheet as soon as its retirement is staged,
                # so the group it owned must travel with the journal: alignment
                # reads the groups that still have a key to understand the
                # layout, and a group whose only key is being retired is not an
                # empty group.  A delete staged before this was recorded gets
                # its group here, while the resource still names it.
                retired = next(
                    (
                        item
                        for item in self._accounts[index].get("resources", [])
                        if isinstance(item, Mapping) and item.get("id") == resource_id
                    ),
                    None,
                )
                if isinstance(retired, Mapping) and not operation.get("changes", {}).get("group_id"):
                    self._update_pending_operation(
                        operation,
                        changes={**dict(operation.get("changes", {})), "group_id": str(retired.get("group_id", ""))},
                    )
                updated = copy.deepcopy(self._accounts[index])
                updated["resources"] = [
                    item
                    for item in updated.get("resources", [])
                    if item.get("id") != resource_id
                ]
                self._accounts[index] = _private_account(updated)
                continue
            if kind == "api_key_create":
                # A create this Core staged has no row on the station yet, so the
                # read that just landed cannot describe it: without this the
                # draft row a create added disappeared at the next refresh while
                # its journal entry lived on.  自动分组 then saw a group with no
                # key of its own at every pass and staged a second create for the
                # same group, and a third — the journal grew one duplicate per
                # interval tick, and the pane could no longer say which of them
                # the group's one key was.
                if operation.get("state") == "staged" and not operation.get("remote_resource_id"):
                    self._append_pending_create_preview(index, operation)
                continue
            if kind not in {"api_key_update", "api_key_set_group", "api_key_set_enabled"}:
                continue
            try:
                self._replace_resource_preview(index, resource_id, operation.get("changes", {}))
            except RelayAccountsError:
                # The station stopped reporting this key; the journal keeps the
                # operation and Apply states it rather than inventing a row.
                continue

    def _append_pending_create_preview(self, index: int, operation: Mapping[str, Any]) -> None:
        """Put a staged create's own draft row back onto a fresh station reading.

        The row is derived from the operation, never stored, so re-deriving it
        after every read reproduces the same line instead of accumulating one
        copy per refresh.  Its id is the operation's temporary ``pending-`` id,
        which is what makes the alignment see the group as already carrying the
        key it staged.
        """

        account = copy.deepcopy(self._accounts[index])
        resource_id = str(operation.get("resource_id", ""))
        if not resource_id:
            return
        resources = [
            item for item in account.get("resources", []) if isinstance(item, Mapping)
        ]
        if any(item.get("id") == resource_id for item in resources):
            return
        changes = operation.get("changes", {})
        group_id = str(changes.get("group_id", ""))
        group = next(
            (
                item
                for item in account.get("groups", [])
                if isinstance(item, Mapping) and str(item.get("id", "")) == group_id
            ),
            None,
        )
        account["resources"] = [
            *[dict(item) for item in resources],
            _safe_resource(
                {
                    "id": resource_id,
                    "name": changes.get("name"),
                    "api_base": f"{_relay_api_base(account['origin']).rstrip('/')}/v1",
                    "enabled": changes.get("enabled") is not False,
                    "models": [],
                    "group_id": group_id,
                    "group_name": str(group.get("name", group_id)) if isinstance(group, Mapping) else group_id,
                }
            ),
        ]
        self._accounts[index] = _private_account(account)

    def _replace_resource_preview(self, index: int, resource_id: str, changes: Mapping[str, Any]) -> None:
        account = copy.deepcopy(self._accounts[index])
        resources = account.get("resources", [])
        replaced = False
        for item_index, item in enumerate(resources):
            if item.get("id") != resource_id:
                continue
            candidate = dict(item)
            if (
                ("group_id" in changes and changes["group_id"] != item.get("group_id"))
                or (changes.get("enabled") is True and item.get("enabled") is not True)
            ):
                candidate["models"] = []
                candidate["models_observed_at"] = ""
                candidate["models_group_id"] = ""
            if "name" in changes:
                candidate["name"] = changes["name"]
                candidate["api_name"] = changes["name"]
            if "group_id" in changes:
                candidate["group_id"] = changes["group_id"]
                selected_group = next(
                    (
                        group
                        for group in account.get("groups", [])
                        if isinstance(group, Mapping) and group.get("id") == changes["group_id"]
                    ),
                    None,
                )
                candidate["group_name"] = (
                    str(selected_group.get("name", changes["group_id"]))
                    if isinstance(selected_group, Mapping)
                    else str(changes["group_id"])
                )
            if "enabled" in changes:
                candidate["enabled"] = changes["enabled"]
            resources[item_index] = _safe_resource(candidate)
            replaced = True
            break
        if not replaced:
            raise RelayAccountsError("The selected relay API resource is unavailable")
        account["resources"] = resources
        self._accounts[index] = _private_account(account)

    def _remember_removal(self, *, station_ids: tuple[str, ...] = (), account_ids: tuple[str, ...] = ()) -> None:
        """Record ids this store removed, so a sync cannot reinstate them.

        A removal is durable content, not the absence of content: the store's
        own bytes are what the WebDAV sync compares, and "this machine never
        had it" reads exactly like "this machine deleted it".  One line per id,
        stamped once -- a repeated removal of an id already named here keeps
        the earlier stamp, because the decision was made then.
        """

        stamp = _utc_now_iso()
        for bucket, identifiers in (
            (self._removed_stations, station_ids),
            (self._removed_accounts, account_ids),
        ):
            known = {row["id"] for row in bucket}
            for identifier in identifiers:
                if not identifier or identifier in known:
                    continue
                bucket.append({"id": identifier, "removed_at": stamp})
                known.add(identifier)
            del bucket[: max(0, len(bucket) - MAX_REMOVED_ROWS)]

    def _remove_account_local(self, account_id: object, *, dependency_policy: object) -> dict[str, Any]:
        index = self._index(account_id)
        account = self._accounts[index]
        policy = _dependency_policy(dependency_policy)
        resources = [
            {
                "station_id": str(account.get("station_id", "")),
                "account_id": str(account.get("id", "")),
                "resource_id": str(resource.get("id", "")),
            }
            for resource in account.get("resources", [])
            if isinstance(resource, Mapping)
        ]
        self._pending_operations = [
            operation for operation in self._pending_operations if operation.get("account_id") != account["id"]
        ]
        self._pending_credential_cleanups = [
            cleanup
            for cleanup in self._pending_credential_cleanups
            if cleanup["account_id"] != account["id"]
        ]
        self._retain_pending_cleanup(account_id=account["id"], label=account["label"], kind="credentials")
        station_id = str(account.get("station_id", ""))
        self._accounts.pop(index)
        self._session_secrets.pop(account["id"], None)
        self._balance_observations.pop(account["id"], None)
        self._clear_resource_cache(account["id"])
        # The station that loses its last account goes with it, and both ids are
        # remembered: an older bundle from another machine still lists them.
        station_removed = bool(station_id) and self._station_account_count(station_id) == 0
        if station_removed:
            self._stations = [item for item in self._stations if item["id"] != station_id]
        self._remember_removal(
            station_ids=(station_id,) if station_removed else (),
            account_ids=(account["id"],),
        )
        self._draft_staged = self._draft_staged_from_baseline()
        return {
            "kind": "account_remove",
            "account_id": account["id"],
            "station_id": station_id,
            "dependency_policy": policy,
            "resources": resources,
        }

    def _remove_station_local(self, station_id: object, *, dependency_policy: object) -> dict[str, Any]:
        station = self._stations[self._station_index(station_id)]
        policy = _dependency_policy(dependency_policy)
        account_ids = [
            str(account["id"])
            for account in self._accounts
            if account.get("station_id") == station["id"]
        ]
        resources: list[dict[str, str]] = []
        for account_id in account_ids:
            details = self._remove_account_local(account_id, dependency_policy=policy)
            resources.extend(details["resources"])
        self._stations = [item for item in self._stations if item["id"] != station["id"]]
        self._remember_removal(station_ids=(station["id"],), account_ids=tuple(account_ids))
        self._draft_staged = self._draft_staged_from_baseline()
        return {
            "kind": "station_remove",
            "station_id": station["id"],
            "account_ids": account_ids,
            "dependency_policy": policy,
            "resources": resources,
        }

    def stage_provider_station_release(self, station_id: str) -> None:
        """Stage the station half of a provider delete without publishing or saving it."""

        self._last_action = self._remove_station_local(station_id, dependency_policy="detach")
        self.revision += 1

    def _removal_preview(self, kind: str, data: Mapping[str, Any]) -> dict[str, Any]:
        if kind == "station":
            station = self._stations[self._station_index(data.get("id", data.get("station_id")))]
            accounts = [account for account in self._accounts if account.get("station_id") == station["id"]]
            policies = ["delete_models", "detach", "rebind"]
        elif kind == "account":
            account = self._accounts[self._index(data.get("id", data.get("account_id")))]
            station = None
            accounts = [account]
            policies = ["delete_models", "detach", "rebind"]
        elif kind == "api_key":
            account = self._accounts[self._index(data.get("account_id", data.get("id")))]
            resource = self._selected_resource(account, data.get("resource_id", data.get("key_id")))
            binding = self._resource_binding_summary(
                str(account.get("station_id", "")),
                str(account.get("id", "")),
                str(resource.get("id", "")),
            )
            return {
                "kind": "api_key_delete_preview",
                "account_id": account["id"],
                "station_id": account["station_id"],
                "resource_id": resource["id"],
                "linked_model_count": int(binding.get("linked_model_count", 0)),
                "dependency_policies": ["delete_models", "rebind", "detach_disabled", "detach"],
            }
        else:
            raise RelayAccountsError("Relay removal preview is invalid")
        resources: list[dict[str, Any]] = []
        linked_model_count = 0
        for account in accounts:
            for resource in account.get("resources", []):
                if not isinstance(resource, Mapping):
                    continue
                binding = self._resource_binding_summary(
                    str(account.get("station_id", "")),
                    str(account.get("id", "")),
                    str(resource.get("id", "")),
                )
                count = int(binding.get("linked_model_count", 0))
                linked_model_count += count
                resources.append(
                    {
                        "station_id": str(account.get("station_id", "")),
                        "account_id": str(account.get("id", "")),
                        "resource_id": str(resource.get("id", "")),
                        "linked_model_count": count,
                    }
                )
        result = {
            "kind": f"{kind}_remove_preview",
            "account_count": len(accounts),
            "resource_count": len(resources),
            "linked_model_count": linked_model_count,
            "dependency_policies": policies,
            "resources": resources,
        }
        if station is not None:
            result["station_id"] = station["id"]
        else:
            result["account_id"] = accounts[0]["id"]
            result["station_id"] = accounts[0]["station_id"]
        return result

    def dispatch(self, action: str, payload: object | None = None) -> dict[str, Any]:
        if not isinstance(payload, Mapping):
            data: dict[str, Any] = {}
        else:
            data = dict(payload)
        if _contains_secret(data):
            raise RelayAccountsError("Relay credentials require a trusted native capability")
        name = str(action).strip().lower().replace("-", "_").replace(".", "_")
        if name in {"detect_type", "account_detect_type", "relay_detect_type"}:
            if set(data) != {"origin"}:
                raise RelayAccountsError("Relay detection input is invalid")
            return self.detect_type(data.get("origin"))
        details: dict[str, Any] = {}
        if name in {"station_remove_preview", "relay_station_remove_preview"}:
            details = self._removal_preview("station", data)
        elif name in {"account_remove_preview", "relay_account_remove_preview"}:
            details = self._removal_preview("account", data)
        elif name in {"api_key_delete_preview", "relay_api_key_delete_preview"}:
            details = self._removal_preview("api_key", data)
        elif name in {"station_add", "relay_station_add", "add_station"}:
            station = self._new_station(
                name=data.get("name", data.get("station_name", data.get("label", ""))),
                origin=data.get("origin", data.get("base_url")),
                station_type=data.get("type", data.get("station_type", "newapi")),
            )
            self._stations.append(station)
            self._draft_staged = True
            details = {"kind": "station_add", "station_id": station["id"]}
        elif name in {"add", "account_add", "relay_add"}:
            if len(self._accounts) >= MAX_ACCOUNTS:
                raise RelayAccountsError("Relay account limit reached")
            account_type = str(data.get("type", ""))
            if account_type not in ACCOUNT_TYPES:
                raise RelayAccountsError("Relay account type is invalid")
            station_ids_before = {station["id"] for station in self._stations}
            station, account_origin = self._account_station(data, account_type)
            label = _account_label_for_station(
                data.get("label", data.get("username", station["name"])), station
            )
            try:
                account = _private_account(
                    {
                        "id": uuid.uuid4().hex,
                        "station_id": station["id"],
                        "type": account_type,
                        "label": label,
                        "origin": account_origin,
                        "username": data.get("username", ""),
                        "login_status": "signed_out",
                        "remember_password": data.get("remember_password") is True,
                        "password": "",
                        "session": {},
                        "balance": None,
                        "last_updated_at": "",
                        "resource_status": "idle",
                        "resource_error": "none",
                        "resources": [],
                        "groups": [],
                    }
                )
            except Exception:
                if station["id"] not in station_ids_before:
                    self._stations = [item for item in self._stations if item["id"] != station["id"]]
                raise
            self._accounts.append(account)
            self._draft_staged = True
            details = {"kind": "account_add", "account_id": account["id"], "station_id": station["id"]}
        elif name in {"station_update", "relay_station_update", "update_station"}:
            station_id = _station_id(data.get("id", data.get("station_id")))
            self._update_station(data)
            self._draft_staged = True
            details = {"kind": "station_update", "station_id": station_id}
        elif name in {"station_remove", "relay_station_remove", "remove_station", "station_delete"}:
            details = self._remove_station_local(
                data.get("id", data.get("station_id")),
                dependency_policy=data.get("dependency_policy", data.get("policy", "delete_models")),
            )
        elif name in {"api_key_create", "relay_api_key_create", "account_api_key_create"}:
            self.create_api_key(
                str(data.get("account_id", data.get("id", ""))),
                data.get("name"),
                group_id=data.get("group_id"),
                enabled=data.get("enabled", True),
            )
            details = {"kind": "api_key_create", "account_id": str(data.get("account_id", data.get("id", "")))}
        elif name in {"api_key_update", "relay_api_key_update", "account_api_key_update"}:
            self.update_api_key(
                str(data.get("account_id", data.get("id", ""))),
                data.get("resource_id", data.get("key_id")),
                data.get("name"),
            )
            details = {"kind": "api_key_update", "account_id": str(data.get("account_id", data.get("id", ""))), "resource_id": str(data.get("resource_id", data.get("key_id", "")))}
        elif name in {"api_key_set_enabled", "relay_api_key_set_enabled", "account_api_key_set_enabled"}:
            self.set_api_key_enabled(
                str(data.get("account_id", data.get("id", ""))),
                data.get("resource_id", data.get("key_id")),
                data.get("enabled"),
            )
            details = {"kind": "api_key_set_enabled", "account_id": str(data.get("account_id", data.get("id", ""))), "resource_id": str(data.get("resource_id", data.get("key_id", "")))}
        elif name in {"api_key_set_group", "relay_api_key_set_group", "account_api_key_set_group"}:
            self.set_api_key_group(
                str(data.get("account_id", data.get("id", ""))),
                data.get("resource_id", data.get("key_id")),
                data.get("group_id"),
            )
            details = {"kind": "api_key_set_group", "account_id": str(data.get("account_id", data.get("id", ""))), "resource_id": str(data.get("resource_id", data.get("key_id", "")))}
        elif name in {"api_key_set_auto_grouping", "relay_api_key_set_auto_grouping", "account_api_key_set_auto_grouping", "account_set_auto_grouping", "relay_account_set_auto_grouping"}:
            account_id = str(data.get("account_id", data.get("id", "")))
            enabled = data.get("enabled")
            self.set_auto_grouping(account_id, enabled)
            # Switching the layout on runs the same alignment the explicit
            # align action runs, so it retires the same keys and reports them
            # the same way.  Reporting only the switch here was the defect that
            # left a group the station had already dropped with its models: the
            # key was deleted by the Apply while nothing ever released the
            # provider slot and routes that named it.
            if enabled is True and self._last_alignment_dependencies.get("resources"):
                details = dict(self._last_alignment_dependencies)
            else:
                details = {"kind": "api_key_set_auto_grouping", "account_id": account_id}
        elif name in {"api_key_auto_group_align", "relay_api_key_auto_group_align", "account_auto_group_align", "relay_account_auto_group_align"}:
            account_id = str(data.get("account_id", data.get("id", "")))
            self.align_auto_grouping(account_id)
            # The alignment stages remote deletes like any other API-key write,
            # so it reports them the same way: the coordinator applies the
            # dependency policy to the keys it retires before it calls the
            # station, instead of leaving their provider slots dangling.
            details = dict(self._last_alignment_dependencies) or {"kind": "api_key_auto_group_align", "account_id": account_id}
        elif name in {"api_key_delete", "relay_api_key_delete", "account_api_key_delete"}:
            account_id = str(data.get("account_id", data.get("id", "")))
            resource_id = _resource_id(data.get("resource_id", data.get("key_id")))
            self.delete_api_key(
                account_id,
                resource_id,
                dependency_policy=data.get("dependency_policy", data.get("policy", "delete_models")),
            )
            account = self._accounts[self._index(account_id)]
            details = {
                "kind": "api_key_delete",
                "account_id": account_id,
                "station_id": account["station_id"],
                "resource_id": resource_id,
                "dependency_policy": _dependency_policy(
                    data.get("dependency_policy", data.get("policy", "delete_models")),
                    default="delete_models",
                ),
                "resources": [
                    {
                        "station_id": account["station_id"],
                        "account_id": account_id,
                        "resource_id": resource_id,
                    }
                ],
            }
        elif name in {"api_key_detach", "relay_api_key_detach", "account_api_key_detach"}:
            account_id = str(data.get("account_id", data.get("id", "")))
            resource_id = _resource_id(data.get("resource_id", data.get("key_id")))
            self.detach_api_key(
                account_id,
                resource_id,
            )
            account = self._accounts[self._index(account_id)]
            details = {
                "kind": "api_key_detach",
                "account_id": account_id,
                "station_id": account["station_id"],
                "resource_id": resource_id,
                "dependency_policy": "detach",
                "resources": [
                    {
                        "station_id": account["station_id"],
                        "account_id": account_id,
                        "resource_id": resource_id,
                    }
                ],
            }
        elif name in {"delete", "account_delete", "account_remove", "relay_delete", "relay_account_remove", "remove_account"}:
            # Deleting an account takes the keys it owns with it.  ``detach``
            # was the default here, and what it left behind is the state a
            # person reports as broken: a provider key with no account name, a
            # 中转站关联 section with no rows, and a note about a key "not on the
            # station".  The station's own keys are untouched either way -- this
            # is the local copy.
            details = self._remove_account_local(
                data.get("id", data.get("account_id")),
                dependency_policy=data.get("dependency_policy", data.get("policy", "delete_models")),
            )
        elif name in {
            "credential_cleanup_confirm",
            "credential_cleanup_confirmed",
            "relay_credential_cleanup_confirm",
        }:
            account_id = _account_id(data.get("id", data.get("account_id")))
            kind = str(data.get("kind", ""))
            if kind not in PENDING_CLEANUP_KINDS:
                raise RelayAccountsError("Relay cleanup is invalid")
            self._pending_credential_cleanups = [
                cleanup
                for cleanup in self._pending_credential_cleanups
                if not (cleanup["account_id"] == account_id and cleanup["kind"] == kind)
            ]
            details = {"kind": "credential_cleanup_confirm", "account_id": account_id}
        elif name in {"update", "account_update", "relay_update"}:
            index = self._index(data.get("id"))
            current = copy.deepcopy(self._accounts[index])
            for key in ("label", "username"):
                if key in data:
                    current[key] = data[key]
            label_value = current.get("label")
            username_value = current.get("username")
            if "station_id" in data:
                station = self._stations[self._station_index(data.get("station_id"))]
                self._move_account_to_station(index, station)
                current = copy.deepcopy(self._accounts[index])
            elif "origin" in data or "base_url" in data:
                origin = _origin(data.get("origin", data.get("base_url")))
                station_index = self._station_for_origin(origin)
                if station_index is None:
                    station = self._new_station(
                        name=self._stations[self._station_index(current.get("station_id"))]["name"] if current.get("station_id") else current["label"],
                        origin=origin,
                        station_type=current["type"],
                    )
                    self._stations.append(station)
                else:
                    station = self._stations[station_index]
                self._move_account_to_station(index, station)
                current = copy.deepcopy(self._accounts[index])
            if "label" in data:
                current["label"] = label_value
            if "username" in data:
                current["username"] = username_value
            if "remember_password" in data:
                current["remember_password"] = data["remember_password"] is True
                if not current["remember_password"]:
                    current["password"] = ""
            self._accounts[index] = _private_account(current)
            self._draft_staged = True
            details = {"kind": "account_update", "account_id": current["id"]}
        else:
            raise RelayAccountsError("The requested relay action is unavailable")
        self._last_action = details
        self._persist()
        self.revision += 1
        return self.snapshot()

    @staticmethod
    def _apply_issue(
        code: str,
        *,
        account_id: str = "",
        resource_id: str = "",
    ) -> dict[str, str]:
        """Create a stable no-secret issue suitable for IPC projection."""

        result = {"code": code, "message": "Relay synchronization requires attention"}
        if account_id:
            result["account_id"] = account_id
        if resource_id:
            result["resource_id"] = resource_id
        return result

    def _operation_account(self, operation: Mapping[str, Any]) -> tuple[int, dict[str, Any]] | None:
        account_id = str(operation.get("account_id", ""))
        try:
            index = self._index(account_id)
        except RelayAccountsError:
            return None
        account = self._accounts[index]
        if account.get("station_id") != operation.get("station_id"):
            return None
        return index, account

    def prepare_apply(self, payload: object | None = None) -> dict[str, Any]:
        """Validate the draft without writing disk or issuing HTTP requests."""

        del payload
        issues: list[dict[str, str]] = []
        if self._read_storage_bytes() != self._baseline_bytes:
            issues.append(self._apply_issue("external_disk_changed"))
        for operation in self._pending_operations:
            if operation.get("state") in {"completed"}:
                continue
            account_result = self._operation_account(operation)
            account_id = str(operation.get("account_id", ""))
            resource_id = str(operation.get("resource_id", ""))
            if account_result is None:
                issues.append(self._apply_issue("account_unavailable", account_id=account_id, resource_id=resource_id))
                continue
            _, account = account_result
            # Remote work needs usable credentials, not a fresh browser
            # sign-in: an in-memory or explicitly remembered session can still
            # authenticate this Apply, and the login observation must not be
            # what decides whether the journaled work may run.
            if not self._has_session_credentials(account):
                issues.append(self._apply_issue("login_required", account_id=account_id, resource_id=resource_id))
                continue
            if operation.get("kind") not in {"api_key_create", "api_key_delete"}:
                try:
                    self._selected_resource(account, resource_id)
                except RelayAccountsError:
                    issues.append(self._apply_issue("resource_unavailable", account_id=account_id, resource_id=resource_id))
            if operation.get("kind") == "api_key_set_group":
                group_id = str(operation.get("changes", {}).get("group_id", ""))
                if group_id not in {
                    str(group.get("id", ""))
                    for group in account.get("groups", [])
                    if isinstance(group, Mapping)
                }:
                    issues.append(self._apply_issue("group_unavailable", account_id=account_id, resource_id=resource_id))
        operations = [_public_pending_operation(operation) for operation in self._pending_operations]
        non_destructive = [operation for operation in operations if operation["kind"] != "api_key_delete"]
        destructive = [operation for operation in operations if operation["kind"] == "api_key_delete"]
        return {
            "ready": not issues,
            "status": "applied" if not issues else "failed",
            "operations": operations,
            "non_destructive": non_destructive,
            "destructive": destructive,
            "completed_operations": 0,
            "pending_operations": len(operations),
            "issues": issues,
        }

    def validate(self, payload: object | None = None) -> dict[str, Any]:
        prepared = self.prepare_apply(payload)
        return {"valid": prepared["ready"], "issues": prepared["issues"]}

    def _mark_operation_uncertain(self, operation: dict[str, Any]) -> None:
        """Retain an ambiguous remote result for read-only reconciliation.

        A transport failure can occur after the relay accepted a mutation.  A
        later Apply must refresh the stable resource before it ever retries a
        create or delete, rather than treating the exception as proof that no
        remote work happened.
        """

        self._update_pending_operation(
            operation,
            state="local_pending",
            error="Relay API key operation requires reconciliation",
        )
        self._persist_journal()

    def _mark_operation_failed(self, operation: dict[str, Any], reason: str) -> None:
        """Record an operation the station refused or the account cannot run.

        The distinction from `_mark_operation_uncertain` is the whole point: a
        refusal is an answer, and an answer does not need reconciling.  Keeping
        one as `local_pending` is what turned a single refused create into a
        journal that never drained -- measured on ai.api-server.cc
        (2026-12-10) as eighty entries that survived every later Apply and
        refused unrelated edits.  Only a lost response leaves doubt to resolve;
        everything else is finished, and finished work leaves the journal.
        """

        self._update_pending_operation(operation, state="failed", error=reason)
        self._persist_journal()

    @staticmethod
    def _response_resource_id(account: Mapping[str, Any], payload: object) -> str | None:
        value = _json_data(payload)
        if not isinstance(value, Mapping):
            return None
        raw_id = value.get("id", value.get("key_id"))
        if account.get("type") == "newapi":
            if type(raw_id) is int:
                return f"newapi-{raw_id}"
            return None
        if isinstance(raw_id, (str, int)) and not isinstance(raw_id, bool):
            candidate = str(raw_id).strip()
            if candidate:
                return f"sub2api-{candidate}"
        return None

    def _execute_create_operation(self, account: Mapping[str, Any], operation: dict[str, Any]) -> None:
        changes = operation.get("changes", {})
        key_name = self._api_key_name(changes.get("name"))
        if account["type"] == "newapi":
            body: dict[str, Any] = {"name": key_name, "unlimited_quota": True}
            # A New API token carries its group as a plain top-level field, and
            # the station's own column defaults to the empty string when the
            # create omits it.  A key created for a group must therefore state
            # that group in the same request: the one-key-per-group layout is
            # named after its group, and a key the station filed under no group
            # is exactly the row that never appears under the group it was
            # created for.  This writes the group name alone -- the station's
            # own ``auto`` grouping, its candidate list, and its cross-group
            # retry stay the user's own configuration and are never touched.
            group_id = _group_id(changes.get("group_id"))
            if group_id:
                body["group"] = group_id
            payload = self._api_key_request(
                account,
                method="post",
                path="/api/token/",
                body=body,
            )
        else:
            # A sub2api key states its group in the create request itself, and
            # the station's own console does exactly that (`POST /keys` with
            # `{name, group_id}`).  A create that named only the key left every
            # key the automatic layout minted filed under 无分组: measured on
            # ai.api-server.cc (2026-12-10), the layout created fourteen keys by
            # their group names and the station listed all fourteen as 无分组,
            # so the one-key-per-group layout was never actually reached and the
            # key's own `/v1/models` answered with the station's union instead of
            # its group's catalog.
            #
            # The group is written here, in the create, rather than by the
            # metadata pass that follows it: that pass only re-groups a resource
            # whose refreshed `group_id` disagrees, and a key the station filed
            # under no group is exactly the row the automatic layout then reads
            # as an orphan.
            body: dict[str, Any] = {"name": key_name}
            group_id = _group_id(changes.get("group_id"))
            if group_id:
                try:
                    body["group_id"] = int(group_id)
                except ValueError:
                    raise RelayAccountsError("Relay API group is invalid") from None
            payload = self._api_key_request(
                account,
                method="post",
                path="/api/v1/keys",
                body=body,
            )
        updates: dict[str, Any] = {"state": "remote_applied"}
        # The station's key list changed: later passes must observe it.
        self._mark_account_written(str(account.get("id", "")))
        remote_resource_id = self._response_resource_id(account, payload)
        if remote_resource_id:
            updates["remote_resource_id"] = remote_resource_id
        self._update_pending_operation(operation, **updates)
        self._persist_journal()

    def _execute_existing_operation(self, account: Mapping[str, Any], operation: dict[str, Any]) -> None:
        # A key this pass renames, re-groups, disables, or deletes changes the
        # very list the memo holds, so a read from before it is stale.
        self._mark_account_written(str(account.get("id", "")))
        resource_id = str(operation.get("resource_id", ""))
        remote_id = self._api_key_remote_id(account, resource_id)
        changes = operation.get("changes", {})
        kind = operation.get("kind")
        if kind == "api_key_update":
            key_name = self._api_key_name(changes.get("name"))
            if account["type"] == "newapi":
                self._set_newapi_key_metadata(account, remote_id, {"name": key_name})
            else:
                self._api_key_request(
                    account,
                    method="put",
                    path=f"/api/v1/keys/{quote(remote_id, safe='')}",
                    body={"name": key_name},
                )
        elif kind == "api_key_set_group":
            group_id = _group_id(changes.get("group_id"), required=account["type"] == "sub2api")
            if account["type"] == "newapi":
                self._set_newapi_key_metadata(account, remote_id, {"group": group_id})
            else:
                try:
                    upstream_group_id = int(group_id)
                except ValueError:
                    raise RelayAccountsError("Relay API group is invalid") from None
                self._api_key_request(
                    account,
                    method="put",
                    path=f"/api/v1/keys/{quote(remote_id, safe='')}",
                    body={"group_id": upstream_group_id},
                )
        elif kind == "api_key_set_enabled":
            enabled = changes.get("enabled")
            if not isinstance(enabled, bool):
                raise RelayAccountsError("Relay API key status is invalid")
            if account["type"] == "newapi":
                self._api_key_request(
                    account,
                    method="put",
                    path="/api/token/?status_only=true",
                    body={"id": int(remote_id), "status": 1 if enabled else 2},
                )
            else:
                self._api_key_request(
                    account,
                    method="put",
                    path=f"/api/v1/keys/{quote(remote_id, safe='')}",
                    body={"status": "active" if enabled else "inactive"},
                )
        elif kind == "api_key_delete":
            if account["type"] == "newapi":
                path = f"/api/token/{int(remote_id)}"
            else:
                path = f"/api/v1/keys/{quote(remote_id, safe='')}"
            self._api_key_request(account, method="delete", path=path)
            self._forget_resource_key(account["id"], resource_id)
        else:
            raise RelayAccountsError("The requested relay operation is unavailable")
        self._update_pending_operation(operation, state="remote_applied")
        self._persist_journal()

    def _apply_create_metadata(self, account: Mapping[str, Any], operation: dict[str, Any]) -> bool:
        changes = operation.get("changes", {})
        resource_id = str(operation.get("resource_id", ""))
        remote_id = self._api_key_remote_id(account, resource_id)
        resource = self._selected_resource(account, resource_id)
        wrote = False
        name = changes.get("name")
        if isinstance(name, str) and resource.get("name") != name:
            if account["type"] == "newapi":
                self._set_newapi_key_metadata(account, remote_id, {"name": name})
            else:
                self._api_key_request(
                    account,
                    method="put",
                    path=f"/api/v1/keys/{quote(remote_id, safe='')}",
                    body={"name": name},
                )
            wrote = True
        group_id = changes.get("group_id")
        if group_id and str(resource.get("group_id", "")) != _group_id(
            group_id, required=account["type"] != "newapi"
        ):
            if account["type"] == "newapi":
                self._set_newapi_key_metadata(account, remote_id, {"group": _group_id(group_id)})
            else:
                try:
                    upstream_group_id = int(_group_id(group_id, required=True))
                except ValueError:
                    raise RelayAccountsError("Relay API group is invalid") from None
                self._api_key_request(
                    account,
                    method="put",
                    path=f"/api/v1/keys/{quote(remote_id, safe='')}",
                    body={"group_id": upstream_group_id},
                )
            wrote = True
        if changes.get("enabled") is False and resource.get("enabled") is not False:
            if account["type"] == "newapi":
                self._api_key_request(
                    account,
                    method="put",
                    path="/api/token/?status_only=true",
                    body={"id": int(remote_id), "status": 2},
                )
            else:
                self._api_key_request(
                    account,
                    method="put",
                    path=f"/api/v1/keys/{quote(remote_id, safe='')}",
                    body={"status": "inactive"},
                )
            wrote = True
        return wrote

    @staticmethod
    def _resource_matches_changes(resource: Mapping[str, Any], changes: Mapping[str, Any]) -> bool:
        """Return whether a refreshed resource proves an operation applied."""

        if "name" in changes and resource.get("name") != changes.get("name"):
            return False
        if "group_id" in changes and str(resource.get("group_id", "")) != str(changes.get("group_id", "")):
            return False
        if "enabled" in changes and resource.get("enabled") is not changes.get("enabled"):
            return False
        return True

    def _refresh_resources_for_apply(
        self,
        account_id: str,
        *,
        keys_only: bool = True,
        only_resources: Iterable[str] | None = None,
    ) -> dict[str, Any]:
        """Read one account once per Apply, remembering which read it was.

        Two callers ask this domain for account facts during an Apply, and they
        need different things:

        * the journal's *reconciliation* — "did my write land?" — needs each
          key's id, name, group, and enabled flag, which is one page;
        * ``binding_materials`` needs each key's *catalog*, because a linked
          route is judged against what its key can call.

        A full read also fetches groups, balance and each requested key's
        gateway catalog. Reconciliation uses the key page and then reads only
        the catalogs the confirmed writes changed.

        The memo is keyed by the *kind* of read, so a reconciliation can never
        be answered with a key list whose catalogs another caller fetched (or
        the reverse).  A full read satisfies either caller: it contains
        everything the key-only read does.  Every remote writer drops the
        account's entries, so a pass after a mutation still observes the change.
        ``only_resources`` is part of that key: a read that learned one key's
        catalog cannot answer a caller asking about another.
        """

        memo = self._apply_read_memo
        entry = memo.get(account_id)
        requested_scope = frozenset(only_resources) if only_resources is not None else None
        if entry is not None and (entry.get("keys_only") is False or keys_only):
            covered = entry.get("resources")
            if covered is None or (
                requested_scope is not None and requested_scope <= frozenset(covered)
            ):
                return entry["value"]
        value = self.refresh_resources(
            account_id,
            _for_apply=True,
            keys_only=keys_only,
            only_resources=requested_scope,
        )
        memo[account_id] = {
            "keys_only": keys_only,
            "resources": None if requested_scope is None else sorted(requested_scope),
            "value": value,
        }
        return value

    def _mark_account_written(self, account_id: str) -> None:
        """Drop an account's remembered read, because a write just changed it."""

        self._apply_read_memo.pop(account_id, None)

    def begin_apply_reads(self) -> None:
        """Start one Apply's read memo.

        The journal runs four passes over the same accounts — execute and
        reconcile, once per phase — and only a pass that actually writes a key
        changes what the station reports.  Every pass therefore reuses the
        first read of the account, and a write drops exactly that account's
        entry.  Without this the same key list was fetched once per pass, so a
        routine Apply paid two full dashboard round trips plus one gateway
        catalog per key *per pass*, all inside the store lock.
        """

        self._apply_read_memo.clear()

    def end_apply_reads(self) -> None:
        """Drop the memo so the next Apply observes fresh station facts."""

        self._apply_read_memo.clear()

    def execute_pending_operations(
        self,
        prepared: Mapping[str, Any] | None = None,
        *,
        phase: str = "non_destructive",
    ) -> dict[str, Any]:
        """Execute journaled remote writes. ``prepare_apply`` itself has none."""

        if phase not in {"non_destructive", "destructive"}:
            raise RelayAccountsError("Relay Apply phase is invalid")
        plan = dict(prepared) if isinstance(prepared, Mapping) else self.prepare_apply()
        if plan.get("ready") is not True:
            return {
                "status": "failed",
                "completed_operations": 0,
                "pending_operations": len(self._pending_operations),
                "issues": list(plan.get("issues", [])),
            }
        selected_kinds = {"api_key_delete"} if phase == "destructive" else set(PENDING_OPERATION_KINDS).difference({"api_key_delete"})
        candidates = [
            operation
            for operation in self._pending_operations
            if operation.get("kind") in selected_kinds and operation.get("state") == "staged"
        ]
        if not candidates:
            return {
                "status": "applied",
                "completed_operations": 0,
                "pending_operations": len(self._pending_operations),
                "issues": [],
            }
        # Persist stable identifiers and staged state before the first remote
        # side effect. The journal intentionally excludes all credentials.
        self._persist_journal()
        issues: list[dict[str, str]] = []
        completed = 0
        creates = [operation for operation in candidates if operation.get("kind") == "api_key_create"]
        others = [operation for operation in candidates if operation.get("kind") != "api_key_create"]
        # Keep each mutation sequential and stop below the station's observed
        # burst-refusal point. A later pass resumes the remaining journal rows.
        create_budget = MAX_CREATES_PER_APPLY
        refused: RelayOperationRefusedError | None = None
        for operation in [*creates, *others]:
            if not self._operation_is_current(operation, state="staged"):
                continue
            if operation.get("kind") == "api_key_create":
                if create_budget <= 0:
                    # Left staged on purpose: the next pass (or the scheduled
                    # alignment) continues where this one stopped.
                    continue
                # An account the station just refused to mint for keeps its
                # remaining creates staged until that window has passed.  A
                # ban has no window, so only a person asking again clears it
                # (see `clear_create_refusal`).
                if self.create_refusal_seconds(operation.get("account_id")) > 0:
                    continue
                create_budget -= 1
            account_result = self._operation_account(operation)
            account_id = str(operation.get("account_id", ""))
            resource_id = str(operation.get("resource_id", ""))
            if account_result is None:
                # The account this work belonged to is gone.  Nothing can ever
                # complete it, so it is finished: report it once and let it
                # leave the journal instead of blocking every later Apply.
                issues.append(self._apply_issue("account_unavailable", account_id=account_id, resource_id=resource_id))
                self._update_pending_operation(operation, state="failed", error="Relay account is unavailable")
                self._persist_journal()
                continue
            _, account = account_result
            self._sending_operation = operation
            try:
                if operation.get("kind") == "api_key_create":
                    # A previously reconciled create has a stable resource
                    # ID.  Retry only its remaining metadata, never POST a
                    # second remote key with the same display name.
                    if operation.get("remote_resource_id") or not str(operation.get("resource_id", "")).startswith("pending-"):
                        self._apply_create_metadata(account, operation)
                        self._update_pending_operation(operation, state="remote_applied", error="")
                        self._persist_journal()
                    else:
                        self._execute_create_operation(account, operation)
                else:
                    self._execute_existing_operation(account, operation)
            except RelayOperationRefusedError as error:
                # The station answered, and said no.  Sending the rest of the
                # batch is the one thing that must not happen: every remaining
                # create meets the same refusal, and a fork counts those attempts
                # against the account.  The batch stops here and the refusal is
                # reported once.
                #
                # The operation itself is finished, not pending.  It used to keep
                # `staged` so a later pass could send it after the window passed,
                # which needed the journal to remember work the station had
                # already answered about -- and that memory is what blocked
                # unrelated edits for as long as the account stayed refused.  A
                # refusal is an answer: the key was not created, the user is told,
                # and nothing is left to reconcile.  A person who wants the key
                # asks again, which is the only thing that can change the answer.
                refused = error
                issues.append(self._apply_issue(
                    "relay_create_banned" if error.banned else "relay_create_rate_limited",
                    account_id=account_id,
                    resource_id=resource_id,
                ))
                self._note_create_refusal(account_id, error)
                if self._operation_is_current(operation):
                    self._update_pending_operation(
                        operation,
                        state="failed",
                        error="The relay station refused to create this key",
                    )
                    self._persist_journal()
                # The creates this batch never reached ask the same station the
                # same question, so they get the same answer: refused.  Leaving
                # them staged kept a journal entry per group alive for as long as
                # the refusal lasted, and every later Apply had to walk past it.
                for rest in creates:
                    if not self._operation_is_current(rest, state="staged"):
                        continue
                    self._update_pending_operation(
                        rest,
                        state="failed",
                        error="The relay station refused to create this key",
                    )
                self._persist_journal()
                break
            except RelayRateLimitedError:
                # This request was refused or never sent because the origin is
                # cooling down. Retain all remaining work without replaying it.
                self._update_pending_operation(operation, state="staged", error="")
                self._persist_journal()
                issues.append(self._apply_issue("relay_rate_limited", account_id=account_id, resource_id=resource_id))
                break
            except Exception:
                # A transport failure is the one case where the answer is
                # unknown: the request may have reached the station.  That is
                # what reconciliation exists for -- but only for a while.  The
                # same operation failing to send, over and over, is not an
                # unknown answer; it is a station that will not take this work,
                # and the count of attempts is what tells the two apart.
                issues.append(self._apply_issue("remote_operation_failed", account_id=account_id, resource_id=resource_id))
                if self._operation_is_current(operation):
                    seen = int(operation.get("sends") or 0) + 1
                    if seen >= MAX_OPERATION_SENDS:
                        self._update_pending_operation(
                            operation,
                            sends=seen,
                            state="failed",
                            error="The relay station did not accept this operation",
                        )
                        self._persist_journal()
                    else:
                        self._update_pending_operation(operation, sends=seen)
                        self._mark_operation_uncertain(operation)
                continue
            finally:
                self._sending_operation = None
            completed += 1
        if phase == "non_destructive" and refused is None and not any(item["code"] == "relay_rate_limited" for item in issues):
            created_by_account: dict[str, list[dict[str, Any]]] = {}
            for operation in creates:
                if not self._operation_is_current(operation, state="remote_applied"):
                    continue
                account_id = str(operation.get("account_id", ""))
                created_by_account.setdefault(account_id, []).append(operation)

            # Reconcile serial creates from one authoritative key-list read per
            # account instead of making the same read after every create. Each
            # POST remains journaled before the next one, so a restart can
            # resolve a lost response without replaying it.
            for account_id, account_operations in created_by_account.items():
                if self._operation_account(account_operations[0]) is None:
                    for operation in account_operations:
                        issues.append(self._apply_issue("account_unavailable", account_id=account_id))
                        self._update_pending_operation(operation, state="failed", error="Relay account is unavailable")
                    self._persist_journal()
                    continue
                try:
                    self._refresh_resources_for_apply(account_id)
                except Exception:
                    for operation in account_operations:
                        if not self._operation_is_current(operation, state="remote_applied"):
                            continue
                        issues.append(self._apply_issue("remote_operation_failed", account_id=account_id, resource_id=str(operation.get("resource_id", ""))))
                        self._mark_operation_uncertain(operation)
                    continue
                for operation in account_operations:
                    if not self._operation_is_current(operation, state="remote_applied"):
                        continue
                    account_result = self._operation_account(operation)
                    if account_result is None or not self._reconcile_created_resource(account_result[1], operation):
                        self._update_pending_operation(
                            operation,
                            state="local_pending",
                            error="Created relay API key requires reconciliation",
                        )
                        issues.append(self._apply_issue("created_resource_unresolved", account_id=account_id, resource_id=str(operation.get("resource_id", ""))))
                        continue
                    self._sending_operation = operation
                    try:
                        if self._apply_create_metadata(account_result[1], operation):
                            self._mark_account_written(account_id)
                        self._update_pending_operation(operation, state="remote_applied", error="")
                        self._persist_journal()
                    except Exception:
                        issues.append(self._apply_issue("remote_operation_failed", account_id=account_id, resource_id=str(operation.get("resource_id", ""))))
                        if self._operation_is_current(operation):
                            self._mark_operation_uncertain(operation)
                    finally:
                        self._sending_operation = None
        return {
            "status": "partial" if issues else "applied",
            "completed_operations": completed,
            "pending_operations": len(self._pending_operations),
            "issues": issues,
        }

    def _operation_is_current(self, operation: Mapping[str, Any], *, state: str | None = None) -> bool:
        return (state is None or operation.get("state") == state) and any(
            entry is operation for entry in self._pending_operations
        )

    def _reconcile_created_resource(self, account: Mapping[str, Any], operation: dict[str, Any]) -> bool:
        resources = account.get("resources", [])
        if not isinstance(resources, list):
            return False
        remote_id = operation.get("remote_resource_id")
        candidate: Mapping[str, Any] | None = None
        if isinstance(remote_id, str):
            candidate = next(
                (resource for resource in resources if isinstance(resource, Mapping) and resource.get("id") == remote_id),
                None,
            )
        if candidate is None:
            known_ids = set(operation.get("known_resource_ids", []))
            desired_name = str(operation.get("changes", {}).get("name", ""))
            candidates = [
                resource
                for resource in resources
                if isinstance(resource, Mapping)
                and resource.get("id") not in known_ids
                and resource.get("name") == desired_name
            ]
            if len(candidates) == 1:
                candidate = candidates[0]
        if candidate is None:
            return False
        resolved_id = _resource_id(candidate.get("id"))
        self._update_pending_operation(
            operation,
            resource_id=resolved_id,
            remote_resource_id=resolved_id,
            state="remote_applied",
        )
        return True

    def reconcile_apply(
        self,
        prepared: Mapping[str, Any] | None = None,
        *,
        phase: str = "non_destructive",
    ) -> dict[str, Any]:
        """Refresh remote facts and reconcile journal IDs without remote writes."""

        del prepared
        if phase not in {"non_destructive", "destructive"}:
            raise RelayAccountsError("Relay Apply phase is invalid")
        wanted_kinds = {"api_key_delete"} if phase == "destructive" else set(PENDING_OPERATION_KINDS).difference({"api_key_delete"})
        affected_account_ids = list(dict.fromkeys(
            str(operation.get("account_id", ""))
            for operation in self._pending_operations
            if operation.get("kind") in wanted_kinds and operation.get("state") in {"remote_applied", "local_pending"}
        ))
        issues: list[dict[str, str]] = []
        for account_id in affected_account_ids:
            try:
                public = self._refresh_resources_for_apply(account_id)
            except Exception:
                issues.append(self._apply_issue("refresh_failed", account_id=account_id))
                continue
            if public.get("resource_status") != "ready":
                issues.append(self._apply_issue("refresh_failed", account_id=account_id))
                continue
            account_result = self._operation_account({
                "account_id": account_id,
                "station_id": next(
                    (operation.get("station_id") for operation in self._pending_operations if operation.get("account_id") == account_id),
                    "",
                ),
            })
            if account_result is None:
                issues.append(self._apply_issue("account_unavailable", account_id=account_id))
                continue
            account_index, account = account_result
            catalog_ids: set[str] = set()
            for operation in self._pending_operations:
                if operation.get("account_id") != account_id or operation.get("kind") not in wanted_kinds:
                    continue
                if operation.get("state") not in {"remote_applied", "local_pending", "failed"}:
                    continue
                if operation.get("kind") == "api_key_create":
                    if not self._reconcile_created_resource(account, operation):
                        # A lost create response may have allocated an unknown
                        # key.  Without a stable remote ID (or a unique refreshed
                        # match) replaying POST would risk creating a duplicate,
                        # so the entry waits for another read -- but only so many
                        # reads.  After that the key is not there, and a journal
                        # entry that says otherwise is a promise this app cannot
                        # keep: it kept the whole Apply blocked by work that will
                        # never resolve.  The count is durable, so a restart does
                        # not start the waiting over.
                        seen = int(operation.get("reconciles") or 0) + 1
                        written_off = seen >= MAX_CREATE_RECONCILES
                        if not written_off:
                            # Only a read that is still waiting for an answer is
                            # an issue.  A written-off entry is finished: it was
                            # reported, nothing can change it, and raising here
                            # would abort the Apply that has to clear it.
                            issues.append(self._apply_issue(
                                "created_resource_unresolved",
                                account_id=account_id,
                                resource_id=str(operation.get("resource_id", "")),
                            ))
                        self._update_pending_operation(
                            operation,
                            reconciles=seen,
                            state="failed" if written_off else "local_pending",
                            error=(
                                "The relay API key this operation promised was never found"
                                if written_off
                                else "Created relay API key requires reconciliation"
                            ),
                        )
                        self._persist_journal()
                        continue
                    resource_id = str(operation.get("resource_id", ""))
                    resource = self._selected_resource(account, resource_id)
                    if not self._resource_matches_changes(resource, operation.get("changes", {})):
                        issues.append(self._apply_issue("resource_change_not_applied", account_id=account_id, resource_id=resource_id))
                        self._update_pending_operation(
                            operation,
                            state="staged",
                            error="Relay API key change requires retry",
                        )
                        continue
                    self._replace_resource_preview(account_index, resource_id, operation.get("changes", {}))
                    account = self._accounts[account_index]
                if operation.get("kind") == "api_key_delete":
                    resource_still_present = any(
                        isinstance(resource, Mapping) and resource.get("id") == operation.get("resource_id")
                        for resource in account.get("resources", [])
                    )
                    if resource_still_present:
                        issues.append(self._apply_issue("deleted_resource_still_present", account_id=account_id, resource_id=str(operation.get("resource_id", ""))))
                        self._update_pending_operation(
                            operation,
                            state="staged",
                            error="Relay API key deletion requires retry",
                        )
                        continue
                elif operation.get("kind") != "api_key_create":
                    try:
                        resource = self._selected_resource(account, str(operation.get("resource_id", "")))
                    except RelayAccountsError:
                        issues.append(self._apply_issue("resource_unavailable", account_id=account_id, resource_id=str(operation.get("resource_id", ""))))
                        self._update_pending_operation(
                            operation,
                            state="staged",
                            error="Relay API key change requires retry",
                        )
                        continue
                    if not self._resource_matches_changes(resource, operation.get("changes", {})):
                        issues.append(self._apply_issue("resource_change_not_applied", account_id=account_id, resource_id=str(operation.get("resource_id", ""))))
                        # Keep the user's staged value visible while the
                        # journal truthfully reports that the remote fact is
                        # still awaiting retry.
                        self._replace_resource_preview(
                            account_index,
                            str(operation.get("resource_id", "")),
                            operation.get("changes", {}),
                        )
                        account = self._accounts[account_index]
                        self._update_pending_operation(
                            operation,
                            state="staged",
                            error="Relay API key change requires retry",
                        )
                        continue
                    self._replace_resource_preview(
                        account_index,
                        str(operation.get("resource_id", "")),
                        operation.get("changes", {}),
                    )
                self._update_pending_operation(operation, state="local_pending", error="")
                if (
                    operation["kind"] in {"api_key_create", "api_key_set_group"}
                    or (operation["kind"] == "api_key_set_enabled" and operation["changes"].get("enabled") is True)
                ):
                    # A reconciled create always has the station's id here.
                    catalog_ids.add(operation["resource_id"])
            if catalog_ids:
                self._read_applied_key_catalogs(account_index, catalog_ids)
        self._persist_journal()
        return {
            "status": "partial" if issues else "applied",
            "completed_operations": 0,
            "pending_operations": len(self._pending_operations),
            "issues": issues,
        }

    def _read_applied_key_catalogs(self, index: int, resource_ids: set[str]) -> None:
        """Fill confirmed keys before commit using the key list already read."""

        account = self._accounts[index]
        targets = [
            row for row in account["resources"]
            if row["id"] in resource_ids and row["enabled"]
            and not _catalog_confirmed_for_group(row)
        ]
        if not targets:
            return
        keys = {row["id"]: self._stored_resource_key(account, row) for row in targets}
        missing_tokens = [
            int(resource_id.removeprefix("newapi-")) for resource_id, key in keys.items()
            if not key and account["type"] == "newapi"
        ]
        headers = self._headers(account) if missing_tokens and self._has_session_credentials(account) else None
        with self._io_gate():
            if headers is not None:
                values = self._newapi_key_values(account, missing_tokens, headers)
                keys.update((f"newapi-{token_id}", key) for token_id, key in values.items())
            catalogs = self._gateway_catalogs(account, keys)
        current = self._operation_account({"account_id": account["id"], "station_id": account["station_id"]})
        if current is None or current[1] is not account:
            return
        for row in targets:
            resource_id = row["id"]
            if key := keys[resource_id]:
                account["resource_keys"][resource_id] = key
                self._resource_secret_cache[self._resource_cache_key(account["id"], resource_id)] = key
                row["key_hint"] = self._key_hint(key)
            if resource_id in catalogs:
                row["models"] = catalogs[resource_id]
                row["models_observed_at"] = _utc_now_iso()
                row["models_group_id"] = str(row.get("group_id", ""))
            elif not _catalog_belongs_to_group(row):
                # A moved key's old list belongs to the group it left; keep
                # the row empty until the new group's own answer arrives.
                row["models"] = []
                row["models_observed_at"] = ""
                row["models_group_id"] = ""
        if account["resource_status"] == "ready":
            account["resource_error"] = _key_catalog_error(account["resources"])

    def commit_apply(self, payload: object | None = None) -> dict[str, Any]:
        """Commit only local relay state after the coordinator materializes keys."""

        del payload
        if self._read_storage_bytes() != self._baseline_bytes:
            raise RelayAccountsError("Relay accounts changed on disk; reload and try again")
        self._persist(force=True)
        self._auto_grouping_draft_baselines.clear()
        self._import_staged = False
        self._draft_staged = any(
            operation.get("state") == "staged" for operation in self._pending_operations
        )
        self.revision += 1
        return {
            "status": "partial" if self._pending_operations else "applied",
            "completed_operations": 0,
            "pending_operations": len(self._pending_operations),
            "issues": [],
        }

    def finalize_apply(self, payload: object | None = None) -> dict[str, Any]:
        """Finalize only operations whose remote and local work both completed."""

        del payload
        retained: list[dict[str, Any]] = []
        completed = 0
        for operation in self._pending_operations:
            if operation.get("state") == "local_pending" and not operation.get("error"):
                completed += 1
                continue
            # A failed operation is finished.  Its reason was reported by the
            # pass that found it, and nothing about it can be resolved by
            # running it again: the station refused it, or the account it
            # belonged to is gone.  Retaining it kept the journal -- and the
            # Apply that reads the journal -- blocked by work nobody could
            # complete; measured on ai.api-server.cc (2026-12-10) as eighty
            # entries that outlived every later Apply.
            if operation.get("state") == "failed":
                continue
            retained.append(operation)
        if completed:
            if self._read_storage_bytes() != self._baseline_bytes:
                raise RelayAccountsError("Relay accounts changed on disk; reload and try again")
            self._persist(force=True)
        self._pending_operations = retained
        self._persist_journal()
        self._draft_staged = bool(retained) or self._import_staged
        self.revision += 1
        return {
            "status": "partial" if retained else "applied",
            "completed_operations": completed,
            "pending_operations": len(retained),
            "issues": [],
        }

    def apply(self, payload: object | None = None) -> dict[str, Any]:
        """Compatibility Apply path when no cross-domain coordinator is present."""

        prepared = self.prepare_apply(payload)
        if not prepared["ready"]:
            raise RelayAccountsError("Relay Apply is not ready")
        first = self.execute_pending_operations(prepared, phase="non_destructive")
        reconciled = self.reconcile_apply(prepared, phase="non_destructive")
        committed = self.commit_apply()
        deleted = self.execute_pending_operations(prepared, phase="destructive")
        delete_reconciled = self.reconcile_apply(prepared, phase="destructive")
        finalized = self.finalize_apply()
        issues = [
            # The execute pass's own findings always survive: a station that
            # refused to mint a key is the reason this Apply stopped, and it is
            # the one thing the pane has to state.  It used to be dropped
            # whenever the reconcile pass found nothing to say -- which is
            # exactly the case a refusal leaves behind, since a refused create
            # never reached the station and so has nothing to reconcile.
            *first["issues"],
            *reconciled["issues"],
            *committed["issues"],
            *deleted["issues"],
            *delete_reconciled["issues"],
            *finalized["issues"],
        ]
        return {
            "status": "partial" if issues or finalized["pending_operations"] else "applied",
            "completed_operations": sum(
                int(result["completed_operations"])
                for result in (first, reconciled, committed, deleted, delete_reconciled, finalized)
            ),
            "pending_operations": int(finalized["pending_operations"]),
            "issues": issues,
        }

    def export(self, *, include_sensitive: bool = False) -> dict[str, Any]:
        """Export a package-ready durable relay document.

        ``include_sensitive`` is used exclusively when Core writes a selected
        local package. The normal result intentionally stays equivalent to the
        public snapshot, so account passwords and browser sessions never cross
        the IPC boundary.
        """

        if include_sensitive:
            return {"domain": self.name, "storage": self._stored_payload()}
        return self.snapshot()

    def import_package(self, payload: object) -> None:
        """Stage a complete relay-store replacement without writing to disk."""

        if not isinstance(payload, Mapping):
            raise RelayAccountsError("Relay account package is invalid")
        data = dict(payload)
        domain = data.get("domain")
        if domain is not None and domain != self.name:
            raise RelayAccountsError("Relay account package is invalid")
        if set(data).difference({"domain", "storage"}) or not isinstance(data.get("storage"), Mapping):
            raise RelayAccountsError("Relay account package is invalid")
        # Validate and replace only after parsing the entire durable document.
        self._replace_storage_state(dict(data["storage"]))
        self._import_staged = True
        self.revision += 1

    def secret_present(self, field: str, target: str | None = None) -> bool:
        if target is None:
            raise RelayAccountsError("The requested relay credential is unavailable")
        if field == "api_key":
            account_id, resource_id = self._secret_target(target)
            account = self._accounts[self._index(account_id)]
            resource = self._selected_resource(account, resource_id)
            return bool(resource.get("key_hint"))
        if field == "password":
            # The remembered password the host's own sign-in page fills back
            # in.  It is a per-account value, not a per-resource one, so the
            # target is the account id itself.
            account = self._accounts[self._index(target)]
            return bool(account.get("remember_password")) and bool(account.get("password"))
        if field != "session":
            raise RelayAccountsError("The requested relay credential is unavailable")
        account = self._accounts[self._index(target)]
        secrets = self._session_secrets.get(target) or (
            account.get("session") if isinstance(account.get("session"), Mapping) else {}
        )
        return bool(secrets.get("cookie") or secrets.get("access_token"))

    def stage_secret(self, field: str, target: str | None, value: str) -> None:
        """Accept an opaque native browser credential payload into memory only."""

        if field != "session" or target is None:
            raise RelayAccountsError("The requested relay credential is unavailable")
        index = self._index(target)
        account = copy.deepcopy(self._accounts[index])
        try:
            payload = json.loads(value)
        except json.JSONDecodeError:
            raise RelayAccountsError("Relay login result is invalid") from None
        if not isinstance(payload, Mapping) or set(payload).difference({"username", "cookie", "access_token", "refresh_token", "user_id"}):
            raise RelayAccountsError("Relay login result is invalid")
        username = _text(payload.get("username"), "Relay username", limit=320)
        cookie = payload.get("cookie", "")
        token = payload.get("access_token", "")
        if not isinstance(cookie, str) or not isinstance(token, str) or not (cookie or token):
            raise RelayAccountsError("Relay login result is incomplete")
        self._session_secrets[target] = {
            key: _text(payload.get(key), "Relay login result", limit=32768)
            for key in ("cookie", "access_token", "refresh_token")
            if isinstance(payload.get(key), str) and payload.get(key)
        }
        captured_user_id = _station_user_id(payload.get("user_id"))
        if captured_user_id:
            account["user_id"] = captured_user_id
        account["username"] = username
        account["login_status"] = "signed_in"
        account["login_observed_at"] = _utc_now_iso()
        account["last_updated_at"] = account["login_observed_at"]
        account["resource_status"] = "idle"
        account["resource_error"] = "none"
        account["resources"] = []
        account["groups"] = []
        self._accounts[index] = _private_account(account)
        self._persist()
        self.revision += 1

    def trusted_secret_value(self, field: str, target: str | None = None) -> str:
        """Read one API key only for a native, one-time plaintext lease.

        A key that is already known locally is local data: the account's
        login status only records what the last session check observed, so it
        never blocks this read.  The read resolves the station credential on
        its own and fails only when no key or no dashboard session exists.
        """

        if field == "password":
            # The remembered password is handed only to the host that owns the
            # sign-in page it was saved from, through the same one-time native
            # lease as a key: an account that stopped remembering has none.
            if target is None:
                raise RelayAccountsError("The requested relay credential is unavailable")
            account = self._accounts[self._index(target)]
            if not account.get("remember_password"):
                raise RelayAccountsError("The requested relay credential is unavailable")
            password = account.get("password", "")
            if not isinstance(password, str) or not password:
                raise RelayAccountsError("The requested relay credential is unavailable")
            return password
        if field == "session":
            # The dashboard session, handed only to the host that owns the
            # browser which installed it, through the same one-time lease as a
            # key or a password.  Core already holds it (the live store after a
            # sign-in, or the remembered session after a restart) and the
            # ``relay/session`` route is what a later window needs it for: a
            # dashboard opened from the account row is a *different* browser
            # instance from the one that signed in, and a session cookie cannot
            # be planted in the user's own browser at all.
            #
            # This is a read of local data about a login Core already holds; it
            # mints nothing and contacts no station, so an aged-out observation
            # cannot turn it into a sign-in attempt.
            if target is None:
                raise RelayAccountsError("The requested relay credential is unavailable")
            account = self._accounts[self._index(target)]
            live = self._session_secrets.get(target, {})
            stored = account.get("session") if isinstance(account.get("session"), Mapping) else {}
            payload: dict[str, str] = {}
            for key in ("cookie", "access_token", "refresh_token"):
                value = live.get(key) if isinstance(live.get(key), str) and live.get(key) else stored.get(key)
                if isinstance(value, str) and value:
                    payload[key] = value
            if not payload.get("cookie") and not payload.get("access_token"):
                raise RelayAccountsError("The requested relay credential is unavailable")
            user_id = str(account.get("user_id") or "").strip()
            # A sub2api console refuses a token it cannot date: the client reads
            # ``token_expires_at`` and drops the session when it is absent or
            # already past.  The station issues an access token with an hours-long
            # life, so the lease states one from now; the client's own refresh
            # (with the refresh token beside it) then extends it, exactly as it
            # does after a sign-in.
            expires_at = ""
            if payload.get("access_token"):
                expires_at = str(int((time.time() + 3600) * 1000))
            return json.dumps(
                {
                    "origin": account["origin"],
                    "type": account["type"],
                    "username": str(account.get("username") or ""),
                    "user_id": user_id,
                    "expires_at": expires_at,
                    **payload,
                },
                ensure_ascii=False,
            )
        if field != "api_key" or target is None:
            raise RelayAccountsError("The requested relay credential is unavailable")
        account_id, resource_id = self._secret_target(target)
        account = self._accounts[self._index(account_id)]
        return self._read_key(account, self._selected_resource(account, resource_id))

    def add_account_for_login(
        self,
        *,
        account_id: str,
        account_type: str,
        label: str,
        origin: str,
        station_id: str | None = None,
        station_name: str | None = None,
        station_type: str | None = None,
        station_origin: str | None = None,
        remember_password: bool = False,
    ) -> dict[str, Any]:
        """Create the account shell for an in-flight native browser login.

        The host starts the login webview before the account exists, so no
        slot is reserved when the flow is cancelled. The host-supplied id is
        the same pending id the native session store already keys the captured
        credentials under, and the station binding mirrors ``account.add``.
        """

        if len(self._accounts) >= MAX_ACCOUNTS:
            raise RelayAccountsError("Relay account limit reached")
        if account_type not in ACCOUNT_TYPES:
            raise RelayAccountsError("Relay account type is invalid")
        checked_id = _account_id(account_id)
        if any(account["id"] == checked_id for account in self._accounts):
            raise RelayAccountsError("Relay account already exists")
        data: dict[str, Any] = {
            "origin": _origin(origin),
            "label": _text(label, "Relay label", limit=160),
        }
        if station_id:
            data["station_id"] = station_id
        if station_name:
            data["station_name"] = station_name
        if station_type:
            data["station_type"] = station_type
        if station_origin:
            data["station_origin"] = station_origin
        station_ids_before = {station["id"] for station in self._stations}
        station, account_origin = self._account_station(data, account_type)
        data["label"] = _account_label_for_station(data["label"], station)
        try:
            account = _private_account(
                {
                    "id": checked_id,
                    "station_id": station["id"],
                    "type": account_type,
                    "label": data["label"],
                    "origin": account_origin,
                    "username": "",
                    "login_status": "signed_out",
                    "remember_password": remember_password is True,
                    "password": "",
                    "session": {},
                    "balance": None,
                    "last_updated_at": "",
                    "resource_status": "idle",
                    "resource_error": "none",
                    "resources": [],
                    "groups": [],
                }
            )
        except Exception:
            if station["id"] not in station_ids_before:
                self._stations = [item for item in self._stations if item["id"] != station["id"]]
            raise
        self._accounts.append(account)
        # A completed sign-in is a fact, not an edit waiting for Apply: the host
        # reaches this method only after the sign-in page is done and the
        # post-login question (keep the password, or keep just the session) has
        # been answered, so there is nothing left for the user to confirm.
        # Marking it as a staged draft was wrong twice over — it made every
        # later ``_persist`` in this login return early, so the account and its
        # session existed only in memory and a Core restart lost them (which is
        # why a station that had just been signed in could not be found on disk
        # at all).
        #
        # Accept the credentials and save the new account together. Writing
        # this empty shell first would leave it behind after a failed sign-in.
        self._last_action = {"kind": "account_add", "account_id": checked_id, "station_id": station["id"]}
        self.revision += 1
        return _public_account(account)

    def account_for_login_identity(self, *, origin: object, username: object) -> str:
        """The account that already *is* this login, or "".

        Adding an account by station asks for a login; the identity it proves
        arrives later, as the username the station answers with.  A person who
        signs the same account in again — after a password change, a lost
        session, or simply by pressing add a second time — is not adding a
        second account, and a list that shows `someone@example.com` three times
        for one station is the wrong answer: the rows each claim a different
        balance and only one of them can be right.

        A signed-in row wins over a signed-out one, and an older row over a
        newer one, so a re-login lands on the row the person has been using.
        """

        host = _station_origin_key(_origin(origin))
        wanted = _username_key(username)
        if not host or not wanted:
            return ""
        candidates: list[tuple[int, int, str]] = []
        for index, account in enumerate(self._accounts):
            if _station_origin_key(str(account.get("origin", ""))) != host:
                continue
            if _username_key(account.get("username")) != wanted:
                continue
            # Signed in first, then the row that has been there longest.
            signed_in = 0 if str(account.get("login_status", "")) == "signed_in" else 1
            candidates.append((signed_in, index, str(account.get("id", ""))))
        if not candidates:
            return ""
        candidates.sort()
        return candidates[0][2]

    def accept_login_result(
        self,
        account_id: str,
        *,
        username: str,
        cookie: str = "",
        access_token: str = "",
        refresh_token: str = "",
        password: str = "",
        user_id: object = "",
        remember_password: bool | None = None,
        remember_session: bool | None = None,
        auto_grouping: bool | None = None,
        preserve_resources: bool = False,
        new_account: bool = False,
        auto_login_unconfirmed: bool = False,
    ) -> dict[str, Any]:
        """Trusted native/browser boundary for one completed login.

        ``remember_password`` is a tri-state: ``None`` keeps the stored
        preference (used when no password was typed), while ``True``/``False``
        apply the post-login choice made in the host's subordinate prompt —
        ``False`` clears the saved password, and nothing else.
        ``remember_session`` is the same tri-state for keeping the login
        itself, and ``False`` is the one answer that also drops the session.
        The two are separate switches because the prompt's second answer is
        exactly "keep the login, not the password": merging them made that
        answer drop the session too, so a session-only account was signed out
        again on its very next visit.
        ``auto_grouping`` is the same tri-state for the prompt's third answer:
        ``True`` turns 自动分组 on with the sign-in, so the resource read that
        follows it can stage the one-key-per-group layout.

        ``user_id`` is the station's own account id, captured by the host from
        the session it just proved.  It is what a New API fork requires as the
        ``New-Api-User`` header beside the cookie, and it is recorded only when
        it is a plain decimal id: a fork that reports something else must not
        have a guessed value sent at it.  An absent id keeps whatever this
        account already held, so a routine re-login never erases it.

        A sign-in states the login and nothing about the money.  The hosts hand
        over the dashboard quota their own probe read, and this used to publish
        it as the balance -- measured live, that number and the station's profile
        API disagreed by tens of dollars, so the row visibly changed seconds
        after 登录.  The refresh behind the sign-in is the account's one balance
        read, from the same reader every later refresh uses.
        """

        index = self._index(account_id)
        account = copy.deepcopy(self._accounts[index])
        username_value = _text(username, "Relay username", limit=320)
        # Both supported relay families can authenticate their dashboard API
        # with the browser session cookie.  Some deployments additionally
        # surface an access token in local storage, but treating that token as
        # mandatory makes an otherwise verified multi-account browser session
        # impossible to restore or import.
        required_secret = access_token or cookie
        if not isinstance(required_secret, str) or not required_secret.strip():
            raise RelayAccountsError("Relay login result is incomplete")
        secrets: dict[str, str] = {}
        if cookie:
            secrets["cookie"] = _text(cookie, "Relay cookie", limit=32768)
        if access_token:
            secrets["access_token"] = _text(access_token, "Relay access token", limit=32768)
        if refresh_token:
            secrets["refresh_token"] = _text(refresh_token, "Relay refresh token", limit=32768)
        if remember_password is not None:
            account["remember_password"] = remember_password is True
        if remember_session is not None:
            account["remember_session"] = remember_session is True
        if auto_grouping is not None:
            account["auto_grouping"] = auto_grouping is True
        captured_user_id = _station_user_id(user_id)
        if captured_user_id:
            account["user_id"] = captured_user_id
        observed_at = _utc_now_iso()
        # The probe's ``quota`` is deliberately unused: see the docstring.  A
        # sign-in states the login; the refresh it triggers states the money.
        account.update(
            {
                "username": username_value,
                "login_status": "signed_in",
                "auto_login_unconfirmed": auto_login_unconfirmed,
                # The login itself was just proven, which is the fact the pane's
                # re-check window measures.
                "login_observed_at": observed_at,
                "last_updated_at": observed_at,
                "resource_status": "idle",
                "resource_error": "none",
            }
        )
        if not preserve_resources:
            account["resources"] = []
            account["groups"] = []
        if account["remember_password"] and password:
            account["password"] = _text(password, "Relay password", limit=4096)
        if not account["remember_password"]:
            account["password"] = ""
        # The session is kept when the account keeps its login, which is not
        # the same question as keeping the password: 仅记住登录态 states exactly
        # that pair, and a host that asks it (the page host has no credential
        # store of its own) has no other place to put the cookie.
        if account.get("remember_session") is not False:
            prior = account["session"]
            if any(prior.get(key, "") != secrets.get(key, "") for key in ("cookie", "access_token", "refresh_token")):
                account["session_issued_at"] = _session_event_stamp()
            account["session"] = copy.deepcopy(secrets)
        else:
            account["session"] = {}
            account["session_issued_at"] = ""
            # The in-memory lane is the same answer: a login this account does
            # not keep is not one Core should keep issuing requests with.
            self._session_secrets.pop(account_id, None)
        self._accounts[index] = _private_account(account)
        if account.get("remember_session") is not False:
            self._session_secrets[account_id] = secrets
        # A login just proved itself, so any refusal this account was waiting
        # out is answered: the wait only ever meant "this app is not asking
        # again yet", and there is nothing left to ask.
        self.clear_login_refusal(account_id)
        if account.get("remember_session") is not False and account.get("session"):
            # The claim that guarded this attempt is needed until the session
            # it minted reaches the shared bundle.  Hold its identity here; the
            # first successful sync after that publishes it can delete it.
            self._completed_login_claims[account_id] = "\0".join(self._relay_login_identity(account))
        self.revision += 1
        fields = _VERIFIED_LOGIN_FIELDS
        if remember_password is not None or password and account["remember_password"]:
            fields += ("remember_password", "password")
        if remember_session is not None:
            fields += ("remember_session",)
        if auto_grouping is not None:
            fields += ("auto_grouping",)
        self._save_verified_login(self._accounts[index], fields, new_account=new_account)
        return _public_account(self._accounts[index])

    def store_rotated_refresh_token(self, account_id: str, refresh_token: str) -> None:
        """Keep a refresh token the station rotated during a usage read.

        A Sub2API dashboard invalidates the refresh token it just honored, so
        the successor is the only value that can mint the next token.  The
        access token itself is never stored: it expires in hours and is minted
        on demand, and a persisted copy is what went stale before.  The refresh
        token is different — losing it means signing in again — so it is written
        back with the session it belongs to.
        """

        value = _text(refresh_token, "Relay refresh token", limit=32768)
        if not value:
            return
        try:
            index = self._index(account_id)
        except RelayAccountsError:
            return
        account = self._accounts[index]
        session = account.get("session")
        if not isinstance(session, dict):
            session = {}
        if session.get("refresh_token") == value:
            return
        session["refresh_token"] = value
        account["session"] = session
        secrets = self._session_secrets.get(account_id)
        if isinstance(secrets, dict):
            secrets["refresh_token"] = value
        self._accounts[index] = _private_account(account)
        self._persist()
        self.revision += 1

    def settle_login_status(self, account_id: str, status: str) -> dict[str, Any]:
        """Record one host session observation, or hold one that is already proven.

        The pane asks the host to restore a saved session every time it mounts,
        and each mount used to republish the pre-probe observation: the row
        flicked to 登录中 and then back through whatever the station answered,
        even when the host asked two seconds earlier.  A session Core already
        holds and has just used is not an open question.

        Two observations are therefore kept instead of overwritten:

        * ``expired`` is always recorded -- a station that rejected its own
          session is the freshest fact about it.
        * ``signed_out`` is recorded only while the account holds no session
          Core can still use.  A live session is not signed out just because
          the host's probe said so; that probe is unauthenticated, and the
          station's own answer to an authenticated read is what retires a
          session (see :meth:`_refresh_resources_once`).

        Both outcomes stay secret-free, so this never retains credentials.
        """

        index = self._index(account_id)
        account = self._accounts[index]
        if (status == "signed_out" and self._has_session_credentials(account)) or (
            account["login_status"] == status and account["login_observed_at"]
        ):
            return _public_account(account)
        return self.set_login_status(account_id, status)

    def restore_saved_session(self, account_id: str) -> dict[str, Any] | None:
        with self._session_write_gate():
            if restored := self.probe_saved_session(account_id):
                return restored
            return self._run_recovery(
                account_id,
                lambda: self._recover_rejected_session(account_id, allow_password=False),
            )

    def probe_saved_session(self, account_id: str) -> dict[str, Any] | None:
        """Verify and activate an explicitly remembered browser session.

        ``None`` is the one answer that says "this session is not usable".  It
        is deliberately *not* the answer to a station that could not be asked:
        a refused read (a timeout, a dropped connection, a 5xx) is a fact about
        the network, and reporting it as an unusable session is what let an
        offline moment record an account as signed out.  Such a read raises
        instead, so the caller distinguishes "the station said no" from "the
        station was not reached" and only the former may retire a login.
        """

        index = self._index(account_id)
        account = copy.deepcopy(self._accounts[index])
        if account_id in self._pending_login_saves:
            self._save_verified_login(account, ())
            return _public_account(account)
        issued = str(account.get("session_issued_at", ""))
        restored = self._probe_session_candidate(account, self._session_secrets.get(account_id) or account["session"])
        if restored is not None:
            return restored
        current = self._accounts[self._index(account_id)]
        if str(current.get("session_issued_at", "")) != issued:
            # A concurrent caller published a new session while the rejected
            # one was being probed; ask the replacement before reporting a
            # failed check, or a password POST would follow a working login.
            fresh = copy.deepcopy(current)
            return self._probe_session_candidate(fresh, self._session_secrets.get(account_id) or fresh["session"])
        return None

    def _probe_session_candidate(
        self, account: dict[str, Any], session: Mapping[str, str], *, from_peer: bool = False,
    ) -> dict[str, Any] | None:
        account_id = account["id"]
        secrets = {
            key: value
            for key in ("cookie", "access_token", "refresh_token")
            if isinstance((value := session.get(key)), str) and value
        }
        cookie = secrets.get("cookie", "")
        token = secrets.get("access_token", "")
        if not cookie and not token:
            return None
        # The verification read carries the same header every later dashboard
        # read does: a fork that requires its account id would otherwise reject
        # this probe and report a healthy session as signed out.
        headers = self._session_headers(secrets, user_id=account.get("user_id"), station_type=account.get("type"))
        path = self._session_profile_path(account["type"])
        try:
            profile = self._read_session_profile(account["origin"], path, headers)
        except RelaySessionRejectedError:
            return None
        self._session_secrets[account_id] = secrets
        account["login_status"] = "signed_in"
        account["login_observed_at"] = _utc_now_iso()
        account["last_updated_at"] = account["login_observed_at"]
        # The profile this probe just read *is* the balance read.  Settling both
        # in one write is what lets the pane state 已登录 and the money beside it
        # at the same moment; the refresh that follows is then a key list rather
        # than a second copy of the question it already answered.  A station
        # whose display unit cannot be read still signs in -- the balance is a
        # summary of the account, never the login itself.
        try:
            balance = self._balance_from_profile(account, profile)
        except RelayAccountsError:
            self._invalidate_balance_observation(account)
        else:
            self._record_balance(account, (balance, account["login_observed_at"]))
        index = self._index(account_id)
        self._accounts[index] = _private_account(account)
        self._confirm_session(account_id)
        if from_peer:
            self._save_verified_login(self._accounts[index], (*_LOGIN_CHECK_FIELDS, "session", "session_issued_at", "user_id"))
        else:
            self._persist_login_fields(self._accounts[index], _LOGIN_CHECK_FIELDS)
        self.revision += 1
        return _public_account(self._accounts[index])

    def _refresh_rejected_session(
        self, account: Mapping[str, Any], session: Mapping[str, str], headers: Mapping[str, str],
    ) -> dict[str, Any] | None:
        try:
            if account["type"] == "newapi":
                refresh = getattr(self._http, "refresh_newapi_session", None)
                if callable(refresh):
                    with self._io_gate():
                        renewed = refresh(account["origin"], headers=headers, session=session)
                else:
                    renewed = None
            else:
                refresh = getattr(self._http, "refresh_sub2api_session", None)
                if callable(refresh):
                    with self._io_gate():
                        renewed = refresh(account["origin"], session=session)
                else:
                    renewed = None
        except RelaySessionRejectedError:
            return None
        if renewed is None:
            return None
        return self.accept_login_result(
            account["id"], username=account["username"], **renewed, preserve_resources=True,
            auto_login_unconfirmed=account["auto_login_unconfirmed"],
        )

    def restore_saved_password(self, account_id: str) -> dict[str, Any]:
        """Online usage takes the same relay writer as the pane and maintenance."""
        with self._session_write_gate():
            if restored := self.probe_saved_session(account_id):
                return restored
            recovered = self.recover_rejected_login(account_id)
            return recovered or _public_account(self._accounts[self._index(account_id)])

    def recover_rejected_login(
        self, account_id: str, *, observed_status: str = "", retry_limit_at: str = "",
    ) -> dict[str, Any] | None:
        """The caller holds the local writer and just proved rejection or absence."""
        return self._run_recovery(
            account_id,
            lambda: self._recover_rejected_session(
                account_id, allow_password=True, observed_status=observed_status, retry_limit_at=retry_limit_at,
            ),
        )

    def _run_recovery(
        self, account_id: str, operation: Callable[[], dict[str, Any] | None],
    ) -> dict[str, Any] | None:
        """Run this account's one recovery; concurrent callers share its answer.

        The owner lends the relay writer lane while it talks to the station or
        the shared WebDAV lease (the recovery's network calls go through
        ``_io_gate``).  A waiter waits with the same lane lent, so it neither
        blocks the owner from returning nor starts a second password POST.
        """

        with self._recovery_lock:
            flight = self._recovery_flights.get(account_id)
            owner = flight is None
            if owner:
                flight = _RecoveryFlight()
                self._recovery_flights[account_id] = flight
        if not owner:
            with self._io_gate():
                flight.done.wait()
            if flight.error is not None:
                raise flight.error
            return copy.deepcopy(flight.result) if flight.result is not None else None
        try:
            flight.result = operation()
        except BaseException as exc:
            flight.error = exc
            raise
        finally:
            with self._recovery_lock:
                if self._recovery_flights.get(account_id) is flight:
                    self._recovery_flights.pop(account_id, None)
            flight.done.set()
        return flight.result

    def _relay_login_identity(
        self, account: Mapping[str, Any], *, origin: str = ""
    ) -> tuple[str, str, str]:
        station_origin = origin or str(account.get("origin", ""))
        if not station_origin:
            station_origin = self._account_origin(account)
        return (
            _station_origin_key(station_origin),
            str(account.get("type", "")),
            _username_key(account.get("username", "")),
        )

    def _peer_login(self, account: dict[str, Any], document: Mapping[str, Any]) -> dict[str, Any] | None:
        identity = self._relay_login_identity(account)
        peer = None
        latest = account["session_issued_at"]
        station_origins = {
            str(station.get("id", "")): str(station.get("origin", ""))
            for station in document.get("stations", ())
            if isinstance(station, Mapping)
        }
        for row in document.get("accounts", ()):
            if not isinstance(row, dict) or row.get("type") != account["type"]:
                continue
            if _username_key(row.get("username")) != identity[2]:
                continue
            row_origin = str(row.get("origin", "")) or station_origins.get(str(row.get("station_id", "")), "")
            if not row_origin or self._relay_login_identity(row, origin=row_origin) != identity:
                continue
            if account["user_id"] and row.get("user_id") and account["user_id"] != _station_user_id(row["user_id"]):
                continue
            issued = _updated_at(row.get("session_issued_at"), timespec="microseconds")
            if issued <= latest or row.get("remember_session") is False:
                continue
            candidate = _private_account({
                **account,
                "session": row.get("session"),
                "session_issued_at": issued,
                "user_id": row.get("user_id") or account["user_id"],
                "auto_login_unconfirmed": row.get("auto_login_unconfirmed"),
            })
            if candidate["session"]:
                peer, latest = candidate, issued
        return peer

    def _recover_rejected_session(
        self, account_id: str, *, allow_password: bool, observed_status: str = "", retry_limit_at: str = "",
    ) -> dict[str, Any] | None:
        account = self._accounts[self._index(account_id)]
        has_session = self._has_session_credentials(account)
        if has_session:
            # A rejected credential proves expiry even when an older row says
            # signed_out without an observation. That label alone proves nothing.
            observed_status = (
                "signed_out" if account["login_status"] == "signed_out" and account["login_observed_at"] else "expired"
            )
        elif observed_status not in {"signed_out", "expired"}:
            observed_status = ""

        def note_rejection() -> None:
            current = self._accounts[self._index(account_id)]
            if observed_status and (current["login_status"] != observed_status or not current["login_observed_at"]):
                self.settle_login_status(account_id, observed_status)

        def can_refresh(session: Mapping[str, str]) -> bool:
            if account["type"] == "sub2api":
                return bool(session.get("refresh_token"))
            return bool(_response_cookie_values((session.get("cookie", ""),)).get("new_api_refresh"))

        def can_post() -> bool:
            return allow_password and _has_saved_password(account) and (
                bool(observed_status) or self._can_recover_without_session(account)
            )

        local_session = self._session_secrets.get(account_id) or account["session"]
        can_read_peer = account["remember_session"] and bool(account["username"])
        if not (can_read_peer or can_refresh(local_session) or can_post()):
            note_rejection()
            return None
        try:
            shared = self._shared_recovery()

            def read_peer() -> dict[str, Any] | None:
                if not (shared and can_read_peer):
                    return None
                # Reading the shared bundle is a WebDAV round trip (up to the
                # sync timeout plus retries).  Lend the relay writer while it
                # runs so a delete or a toggle does not sit behind the station.
                with self._io_gate():
                    document = shared.read_relay_document()
                return self._peer_login(account, document)

            peer = read_peer()
            if peer:
                if restored := self._probe_session_candidate(peer, peer["session"], from_peer=True):
                    return restored
                observed_status = "expired"
            if not (can_refresh(peer["session"] if peer else local_session) or can_post()):
                note_rejection()
                return None

            identity = "\0".join(self._relay_login_identity(account))
            lease_holder: Any = nullcontext()
            if shared:
                with self._io_gate():
                    lease_holder = _GatedLoginLease(shared.acquire_login_lease(identity), self._io_gate)
            with lease_holder as lease:
                # The preceding read was unlocked; a prior holder may have
                # published a new session while this device was acquiring the lease.
                latest = read_peer()
                if latest and latest != peer:
                    if restored := self._probe_session_candidate(latest, latest["session"], from_peer=True):
                        return restored
                    observed_status = "expired"
                recovery_account = latest or account
                session = latest["session"] if latest else local_session
                issued = recovery_account["session_issued_at"]
                attempt = lease.read_attempt() if lease else None
                if attempt and issued <= _updated_at(attempt["at"], timespec="microseconds"):
                    is_cap = attempt["state"] == "session_limit"
                    attempt_deadline = self._login_attempt_deadline(attempt)
                    # A pending marker is read under a lease this Core just
                    # acquired, so the attempt that wrote it no longer holds the
                    # lease: either it published its session, or its Core died
                    # before it could.  The marker's own deadline is the window in
                    # which that session can still arrive through the shared
                    # bundle.  Past it the attempt is an answer that never came,
                    # and keeping the account waiting on it forever is what made
                    # one crashed sign-in block every later automatic recovery.
                    if attempt["state"] == "pending":
                        if attempt_deadline > time.time():
                            raise RelayLoginCoordinationError(waiting=True)
                    elif not (is_cap and retry_limit_at == attempt["at"]) and attempt_deadline > time.time():
                        if is_cap and account["session_limit_at"] < attempt["at"]:
                            account["session_limit_at"] = attempt["at"]
                            self._persist_login_fields(account, ("session_limit_at",))
                        raise RelayLoginBackoffError(attempt_deadline - time.time())

                attempt_at = max(issued, _session_event_stamp())
                started_refresh = can_refresh(session)
                if started_refresh:
                    if lease:
                        lease.write_attempt(
                            attempt_at, "pending",
                            retry_at=math.ceil(time.time() + self._login_pending_seconds()),
                        )
                    headers = self._session_headers(session, user_id=recovery_account["user_id"], station_type=account["type"])
                    if renewed := self._refresh_rejected_session(recovery_account, session, headers):
                        return renewed

                note_rejection()
                account = self._accounts[self._index(account_id)]
                if not (can_post() and self._can_recover_without_session(account)):
                    if lease and started_refresh:
                        lease.write_attempt(attempt_at, "retry", retry_at=math.ceil(time.time() + self._login_refusal_seconds()))
                    return None
                if account["auto_login_unconfirmed"] or recovery_account["auto_login_unconfirmed"]:
                    raise RelayLoginRefusedError("Relay has not accepted the session from the previous automatic sign-in")
                remaining = self._login_refusal_remaining(account_id, ignore_session_limit=retry_limit_at == account["session_limit_at"])
                if remaining > 0:
                    if lease and started_refresh:
                        state = "session_limit" if account["session_limit_at"] else "retry"
                        lease.write_attempt(account["session_limit_at"] or attempt_at, state, retry_at=math.ceil(time.time() + remaining))
                    raise RelayLoginBackoffError(remaining)
                if lease:
                    lease.write_attempt(
                        attempt_at, "pending",
                        retry_at=math.ceil(time.time() + self._login_pending_seconds()),
                    )
                self._login_progress(account_id, "running", "")
                progress_state = "done"
                try:
                    return self._submit_saved_password(account_id)
                except (RelaySessionLimitError, RelayPasswordRejectedError) as error:
                    if lease:
                        is_cap = isinstance(error, RelaySessionLimitError)
                        seconds = self._session_limit_refusal_seconds() if is_cap else self._login_refusal_seconds()
                        stamped_at = self._accounts[self._index(account_id)]["session_limit_at"] if is_cap else attempt_at
                        lease.write_attempt(stamped_at, "session_limit" if is_cap else "retry", retry_at=math.ceil(time.time() + seconds))
                    raise
                except Exception:
                    progress_state = "failed"
                    raise
                finally:
                    final_status = self._accounts[self._index(account_id)]["login_status"] if progress_state == "done" else ""
                    self._login_progress(account_id, progress_state, final_status)
        except RelayLoginBackoffError:
            note_rejection()
            raise
        except (RelayLoginCoordinationError, WebDAVError, OSError) as error:
            note_rejection()
            failure = error if isinstance(error, RelayLoginCoordinationError) else RelayLoginCoordinationError(
                waiting=isinstance(error, WebDAVLoginLeaseBusy),
                detail=str(error) if isinstance(error, WebDAVLoginLeaseError) else "",
            )
            if not self._login_refusal_remaining(account_id):
                self._note_shared_login_failure(account_id, failure.reason)
            if getattr(error, "retry_after", 0.0):
                # The sync host asked for a long pause; a minute-by-minute
                # re-check would only wake the same answer, so the ordinary
                # sweep owns the retry until that window is over.
                self._login_failure_at[account_id] = time.monotonic() - self.SHARED_LOGIN_RETRY_SECONDS
            raise failure from None

    def _submit_saved_password(self, account_id: str) -> dict[str, Any]:
        account = self._accounts[self._index(account_id)]
        try:
            with self._io_gate():
                result = self._http.password_login(
                    account["origin"], account["type"], account["username"], account["password"]
                )
        except RelaySessionLimitError:
            # The station will not mint another session because this account
            # already holds as many as the site allows.  That refusal is not
            # about the password and cannot be waited out on a short window: it
            # lasts exactly as long as the sessions filling the cap, so the wait
            # it starts is the cap's own.
            self._note_login_refusal(account_id, reason="session_limit")
            raise
        except RelayPasswordRejectedError:
            self.clear_login_refusal(account_id)
            self._note_login_refusal(account_id)
            self.set_login_status(account_id, "signed_out")
            self._persist_login_fields(self._accounts[self._index(account_id)], ("session_limit_at",))
            raise
        except RelayAccountsError:
            # A POST that timed out may have reached the station. Hold the
            # next attempt just as for a refusal, without inventing a verdict.
            self._note_login_refusal(account_id, reason="unavailable")
            raise
        if not isinstance(result, Mapping):
            self._note_login_refusal(account_id, reason="unavailable")
            raise RelayAccountsError("Relay returned an invalid login result")
        return self.accept_login_result(
            account_id,
            username=str(result.get("username") or account["username"]),
            cookie=str(result.get("cookie", "")),
            access_token=str(result.get("access_token", "")),
            refresh_token=str(result.get("refresh_token", "")),
            user_id=result.get("user_id", ""),
            preserve_resources=True,
            auto_login_unconfirmed=True,
        )

    def login_prefill(self, account_id: str, *, account_type: object, origin: object) -> dict[str, Any]:
        """Fill the saved site's own form for manual submission."""

        account = self._accounts[self._index(account_id)]
        if account["origin"] != _origin(origin) or account["type"] != account_type:
            raise RelayAccountsError("Relay account does not match the saved site")
        return {
            "username": account["username"],
            "password": account["password"],
            "remember_password": account["remember_password"],
        }

    def capture_password(self, account_id: str, value: object) -> None:
        """Hold a password a person typed into the station's own form.

        Between the verified sign-in and the post-login question: the answer is
        what decides whether it is stored, and the value never crosses a
        snapshot or a page.
        """

        self._index(account_id)
        if isinstance(value, str) and value.strip():
            self._captured_passwords[str(account_id)] = _text(value, "Relay password", limit=4096)

    def login_preferences(self, account_id: str) -> dict[str, Any]:
        """What this account keeps after a sign-in: the password, and the login.

        Read by the page host right after a verified sign-in, because the
        boundary's own answer is a fixed four-field shape both native bridges
        check exactly -- adding a field there failed every native sign-in.  The
        two answers the post-login question needs live on the account anyway.
        """

        index = self._index(account_id)
        account = self._accounts[index]
        return {
            "remember_password": account.get("remember_password") is True,
            "password_saved": bool(account.get("password")),
            "remember_session": account.get("remember_session") is not False,
        }

    def settle_captured_password(self, account_id: str, *, keep: bool) -> dict[str, Any]:
        """Apply the post-login answer about a password the person typed.

        ``keep`` is 记住密码: the account remembers the password (the captured
        one, or the one it already had when nothing was captured).  ``not keep``
        is 仅记住登录态: the login stays, the password does not.  Either answer
        spends the captured value, so a question answered twice cannot keep a
        password the person declined.
        """

        index = self._index(account_id)
        captured = self._captured_passwords.get(str(account_id), "")
        if not keep and captured:
            self.cache_login_key_values(account_id, captured)
        account = copy.deepcopy(self._accounts[self._index(account_id)])
        account["remember_password"] = keep is True
        if keep is True:
            if captured:
                account["password"] = captured
        else:
            account["password"] = ""
        account["last_updated_at"] = _utc_now_iso()
        self._accounts[index] = _private_account(account)
        self._save_verified_login(self._accounts[index], ("remember_password", "password", "last_updated_at"))
        self._captured_passwords.pop(str(account_id), None)
        self.revision += 1
        return _public_account(self._accounts[index])

    def sign_in_with_password(
        self,
        account_id: str,
        *,
        username: str,
        password: str,
        remember_password: bool | None = None,
        new_account: bool = False,
    ) -> dict[str, Any]:
        """Mint one session from a password a person typed into a host.

        The two native hosts hand this app a cookie their own WebKit minted, so
        a browser page cannot follow them: a cookie another tab minted lives on
        the station's origin, which page script may not read, and the station's
        login page cannot be run under this app's own origin (it is another
        site, with its own CSP, cookies and redirects).  What a page *can* do is
        ask for the station account's own credentials and let Core post the same
        form the station's page would have posted.  That is why the page's
        sign-in surface is a form and not an embedded page, and why a station
        that answers with a captcha or a third-party redirect has to name the
        desktop app as the place to finish.

        ``restore_saved_password`` is the other caller of the same protocol; it
        replays the password the account already remembers.  Both end in
        :meth:`accept_login_result`, so the verified-session boundary and the
        password decision are the same here as on a native host.
        """

        index = self._index(account_id)
        account = copy.deepcopy(self._accounts[index])
        login = getattr(self._http, "password_login", None)
        username_value = _text(username, "Relay username", limit=320)
        password_value = _text(password, "Relay password", limit=4096)
        if account_id in self._pending_login_saves and _username_key(username_value) == _username_key(account["username"]):
            self._save_verified_login(account, ())
            return _public_account(account)
        if not callable(login):
            raise RelayAccountsError("Relay login result is incomplete")
        # The station, not this app, says whether the account is accepted: a
        # refusal is answered with the station's own reason (a capped account
        # keeps its observation, a wrong password is a rejected credential) and
        # a station that was never reached is a transport error, not a verdict.
        with self._io_gate():
            result = login(account["origin"], account["type"], username_value, password_value)
        if not isinstance(result, Mapping):
            raise RelayAccountsError("Relay login was rejected")
        return self.accept_login_result(
            account_id,
            username=str(result.get("username") or username_value),
            cookie=str(result.get("cookie", "")),
            access_token=str(result.get("access_token", "")),
            refresh_token=str(result.get("refresh_token", "")),
            password=password_value,
            user_id=result.get("user_id", ""),
            remember_password=remember_password,
            new_account=new_account,
        )

    def verify_browser_session(
        self,
        *,
        origin: object,
        account_type: object,
        cookie: object,
        access_token: object = "",
        refresh_token: object = "",
        user_id: object = "",
    ) -> dict[str, str]:
        """Ask the station whether the cookie a real browser holds is a login.

        This is the page host's answer to the native hosts' login window: Core
        opened a browser at the station's own address, the person signed in
        there, and Core read the cookie that browser holds.  A cookie read from
        a jar is not by itself a login — the station never said anything about
        it — so the session is asked for a profile first, with the same headers
        every later dashboard read sends (a New API fork takes its account id as
        ``New-Api-User``; the page's own storage is where that id and any token
        beside the cookie come from).

        It answers the facts the caller needs and writes nothing: the sign-in
        itself goes through ``accept_login_result`` in one place, exactly as the
        native hosts' completed sign-ins do, so a pending account is only
        created by a verified session.
        """

        origin_value = _origin(origin)
        type_value = str(account_type or "")
        if type_value not in ACCOUNT_TYPES:
            raise RelayAccountsError("Relay account type is invalid")
        # A sub2api-style station authenticates its dashboard with a bearer
        # token from local storage and sets no cookie at all: measured on
        # api.sisct2.xyz, whose browser held `auth_token` and an empty jar.
        # Requiring the cookie first made such a sign-in unverifiable while the
        # person was, in fact, signed in.
        cookie_value = _text(cookie, "Relay cookie", limit=32768, required=False)
        token_value = _text(access_token, "Relay access token", limit=32768, required=False)
        station_user_id = _station_user_id(user_id)
        headers = self._session_headers(
            {"cookie": cookie_value, "access_token": token_value}, user_id=station_user_id, station_type=type_value,
        )
        if not headers:
            raise RelayAccountsError("Relay login result is incomplete")
        profile = self._read_session_profile(origin_value, self._session_profile_path(type_value), headers)
        user = profile.get("user") if isinstance(profile.get("user"), Mapping) else profile
        username = next(
            (
                value.strip()
                for value in (
                    user.get("username"),
                    user.get("display_name"),
                    user.get("email"),
                )
                if isinstance(value, str) and value.strip()
            ),
            "",
        )
        if not station_user_id:
            station_user_id = _station_user_id(user.get("id"))
        return {
            "username": username,
            "user_id": station_user_id,
            "access_token": token_value,
            "cookie": cookie_value,
            "refresh_token": _text(refresh_token, "Relay refresh token", limit=32768, required=False),
        }

    def set_login_status(self, account_id: str, status: str) -> dict[str, Any]:
        """Record one station outcome that did not yield a usable session.

        This deliberately accepts only terminal, secret-free outcomes. A
        ``signed_in`` state must still pass through :meth:`accept_login_result`
        so the Core has the verified session in memory for a later relay
        import.

        The result is one account *observation*, never a statement about the
        station's API keys and never a verdict about the credential.  Both the
        last verified key list and the remembered session therefore survive it:
        the cookie is the only thing that can be *asked* whether it still works,
        so discarding it on a note this app wrote itself left the next read with
        nothing to probe and made it ask the station to mint a brand-new
        session.  A session the station actually refuses is retired by the probe
        that received that refusal, not by a bookkeeping call here.
        """

        if status not in {"signed_out", "expired"}:
            raise RelayAccountsError("Relay login status is invalid")
        index = self._index(account_id)
        account = copy.deepcopy(self._accounts[index])
        account["login_status"] = status
        account["login_observed_at"] = _utc_now_iso()
        account["last_updated_at"] = account["login_observed_at"]
        # A session check says nothing about the station's API keys.  The
        # result is recorded as the account's login observation only: the last
        # verified key list and its resource state stay exactly as they were,
        # so locally known keys keep loading and stay usable while the account
        # reads signed out or expired.  Only a real resource read may replace,
        # empty, or downgrade that list.
        self._invalidate_balance_observation(account)
        self._accounts[index] = _private_account(account)
        self._session_secrets.pop(account_id, None)
        self._persist()
        self.revision += 1
        return _public_account(self._accounts[index])

    # One login observation answers later checks of the same account for this
    # long.  A check is a station round trip, and every mount of the account
    # pane runs one, so without a window each entry re-authenticated and
    # re-read the site.  The pane applies the window before it asks the host to
    # probe; Core applies the same number to its own answer below, so an
    # observation that arrives anyway still cannot rewrite a fresh one.
    DEFAULT_SESSION_RECHECK_SECONDS = 60.0
    SESSION_RECHECK_KEY = "YOUNG_ROUTER_RELAY_SESSION_RECHECK_SECONDS"

    def _session_recheck_seconds(self) -> float:
        """The configured window, read from the runtime settings file.

        Read per check rather than cached so a change applies on the next
        mount, and a settings file that cannot be read leaves the default in
        place instead of failing a session check.
        """

        from ._shared import _default_runtime_settings_path

        try:
            from ..runtime_settings_io import load_specs, read_settings_file

            values = read_settings_file(_default_runtime_settings_path(), load_specs())
            raw = str(values.get(self.SESSION_RECHECK_KEY, "")).strip()
            seconds = float(raw) if raw else self.DEFAULT_SESSION_RECHECK_SECONDS
        except Exception:
            seconds = self.DEFAULT_SESSION_RECHECK_SECONDS
        if not math.isfinite(seconds) or seconds < 0:
            return self.DEFAULT_SESSION_RECHECK_SECONDS
        return seconds

    def recent_login_check_answer(self, account_id: str) -> dict[str, Any] | None:
        """This account's own answer to a check its observation still covers.

        An outcome that has been determined is settled, not a question to ask
        again: the pane re-checks its station session on every mount, so an
        account that already read 未登录 was re-probed on every entry -- the row
        flicked through 登录中 and back to 未登录 without anything having changed,
        because a check that can only repeat its own last answer is not a check.
        Both terminal outcomes this Core determined therefore answer later
        checks inside the window:

        * ``signed_in`` -- a session this Core verified and still holds.
        * ``signed_out`` -- a recent observation with no password to try, or
          after a login attempt this Core is still waiting to retry. A stored
          signed-out observation alone does not establish that the password
          was tried here.

        ``expired`` is deliberately excluded.  It is the station rejecting its
        own session, and re-authenticating with the remembered password is how
        an account comes back without the user's help -- answering that check
        from the observation would freeze the account out of its own recovery.

        The stamp is durable and travels with the store, so a determination
        outlives the process that made it -- including one another machine
        made, which is how a login observed on one machine answers the pane on
        the second.  What keeps a frozen 未登录 from being permanent is the
        window itself: an observation older than ``session_recheck_seconds``
        answers nothing and the station is asked for real.
        """

        window = self._session_recheck_seconds()
        if window <= 0:
            return None
        index = self._index(account_id)
        account = self._accounts[index]
        if account_id in self._pending_login_saves:
            return None
        status = account.get("login_status")
        if status not in {"signed_in", "signed_out"}:
            return None
        if status == "signed_in" and not self._has_session_credentials(account):
            return None
        if status == "signed_out" and _has_saved_password(account) and not self._login_refusal_remaining(account_id):
            return None
        age = _observed_seconds_ago(account.get("login_observed_at"))
        if age is None or age >= window:
            return None
        return _public_account(account)

    def login_check_is_recent(self, account_id: str) -> bool:
        """Whether this account's login observation is still inside its window.

        The observation is the account's own ``login_observed_at``, which is
        stamped by exactly the outcomes that are a statement about the login: a
        sign-in, a restored session, a determined 未登录, and an authenticated
        dashboard read the station answered (the balance among them).  A read
        that failed states nothing and stamps nothing, so it cannot make an old
        probe look fresh.
        """

        return self.recent_login_check_answer(account_id) is not None

    @staticmethod
    def _session_headers(secrets: object, *, user_id: object = "", station_type: object = "") -> dict[str, str]:
        """Return dashboard headers for one stored session, if it has one.

        ``New-Api-User`` travels with the account's own captured id rather than
        with the session secrets: it is the station's primary key for the user
        that session proved, and a fork that resolves it rejects the read
        without it (``未提供 New-Api-User``), with a foreign id
        (``New-Api-User 与登录用户不匹配``), and with a non-numeric one.  An account
        that never captured an id sends no header at all, which is what the
        stock New API endpoint accepts.  The header belongs to the New API
        family alone, so a sub2api station never receives one.
        """

        if not isinstance(secrets, Mapping):
            return {}
        cookie = secrets.get("cookie")
        token = secrets.get("access_token")
        headers: dict[str, str] = {}
        if isinstance(cookie, str) and cookie:
            headers["Cookie"] = cookie
        if isinstance(token, str) and token:
            headers["Authorization"] = f"Bearer {token}"
        if headers:
            headers.update(_station_account_headers(station_type, user_id))
        return headers

    def _has_session_credentials(self, account: Mapping[str, Any]) -> bool:
        """Whether Core can still issue one station request for this account."""

        account_id = str(account.get("id", ""))
        if self._session_headers(self._session_secrets.get(account_id, {})):
            return True
        return bool(self._session_headers(account.get("session")))

    def maintenance_account_ids(self, *, grouping: bool) -> list[str]:
        if grouping:
            return [
                account["id"] for account in self._accounts
                if account["auto_grouping"] and account["login_status"] == "signed_in"
                and self._has_session_credentials(account)
            ]
        return [account["id"] for account in self._accounts if self._can_poll_session(account)]

    def waiting_for_shared_login_ids(self) -> list[str]:
        """Accounts another device or the sync server may answer soon.

        ``sync_waiting`` means another device holds the lease; its session can
        arrive on the next sync, so the maintenance loop re-reads it on its
        short window.  ``sync_unavailable`` means this device could not reach
        or use the lease; that is often a throttled server that clears on its
        own, so it gets the same short window for a bounded while.  A failure
        that keeps repeating does not extend that window, so a server that
        stays down falls back to the ordinary sweep instead of a request every
        minute forever.
        """

        now = time.monotonic()
        waiting: list[str] = []
        for account in self._accounts:
            reason = self._login_failures.get(account["id"])
            if reason == "sync_waiting":
                waiting.append(account["id"])
            elif reason == "sync_unavailable":
                since = self._login_failure_at.get(account["id"])
                if since is not None and now - since < self.SHARED_LOGIN_RETRY_SECONDS:
                    waiting.append(account["id"])
        return waiting

    def pending_login_claim_identities(self) -> dict[str, str]:
        """Accounts whose new session needs one published sync before cleanup.

        The queue is read at the start of a sync, so a login that finishes while
        that sync is running stays queued for the next one: its session was not
        in the document this run published.
        """

        result: dict[str, str] = {}
        for account_id, identity in list(self._completed_login_claims.items()):
            try:
                account = self._accounts[self._index(account_id)]
            except RelayAccountsError:
                self._completed_login_claims.pop(account_id, None)
                continue
            if account["login_status"] != "signed_in" or not self._has_session_credentials(account):
                self._completed_login_claims.pop(account_id, None)
                continue
            result[account_id] = identity
        return result

    def forget_login_claim(self, account_id: str) -> None:
        """The claim behind this session was deleted; stop tracking it."""

        self._completed_login_claims.pop(str(account_id), None)

    def _can_poll_session(self, account: Mapping[str, Any]) -> bool:
        return (
            self._has_session_credentials(account) or self._can_recover_without_session(account)
            or self._login_failures.get(account["id"]) in {"sync_waiting", "sync_unavailable"}
        )

    def _can_recover_without_session(self, account: Mapping[str, Any]) -> bool:
        return _has_saved_password(account) and bool(account["login_observed_at"]) and (
            account["login_status"] in {"signed_out", "expired"}
        )

    def mark_group_poll_operations(self) -> None:
        """Mark the batch just staged by a timer on an otherwise clean draft."""

        for operation in self._pending_operations:
            operation["automatic_grouping"] = True

    def group_poll_retry_account(self) -> str | None:
        if not self._pending_operations:
            return None
        account_id = self._pending_operations[0]["account_id"]
        if all(
            row["account_id"] == account_id
            for row in self._pending_operations
        ) and account_id in self.maintenance_account_ids(grouping=True):
            return account_id
        return None

    def grouping_retry_after(self, account_id: str) -> int:
        account = self._accounts[self._index(account_id)]
        limiter = getattr(self._http, "rate_limit_remaining", None)
        return math.ceil(max(self.create_refusal_seconds(account_id), limiter(account["origin"]) if callable(limiter) else 0))

    @staticmethod
    def _session_profile_path(kind: str) -> str:
        return "/api/user/self" if kind == "newapi" else "/api/v1/auth/me"

    def _read_session_profile(self, origin: str, path: str, headers: Mapping[str, str]) -> Mapping[str, Any]:
        with self._io_gate():
            payload = self._http.json(origin, path, headers=headers)
        profile = _json_data(payload)
        if not _session_payload_succeeded(payload) or not isinstance(profile, Mapping):
            raise RelayAccountsError("Relay returned an invalid session profile")
        user = profile.get("user")
        identity = user if isinstance(user, Mapping) else profile
        if not (
            _station_user_id(identity.get("id"))
            or any(isinstance(identity.get(key), str) and identity[key].strip() for key in ("username", "email", "display_name"))
            or any(_balance(profile.get(key)) is not None for key in ("quota", "balance"))
        ):
            raise RelayAccountsError("Relay returned an invalid session profile")
        return profile

    def poll_session(
        self, account_id: str, *, io_gate: Callable[[], AbstractContextManager[None]],
        cancelled: Callable[[], bool],
    ) -> tuple[TaskResult, bool]:
        """Check the saved session and try one recovery when it is refused."""

        account = next((row for row in self._accounts if row["id"] == account_id), None)
        if account is None:
            return TaskResult("skipped"), False
        if account_id in self._pending_login_saves:
            try:
                self._save_verified_login(account, ())
            except RelayLoginSaveError as error:
                return TaskResult("failed", task_exception_detail(error, phase="save_session")), False
            return TaskResult("succeeded"), True
        if not self._can_poll_session(account):
            return TaskResult("skipped"), False
        if self.recent_login_check_answer(account_id) is not None:
            return TaskResult("skipped"), False
        has_session = self._has_session_credentials(account)
        origin, kind = account["origin"], account["type"]
        observed_at = account["login_observed_at"]
        baseline = self._baseline_bytes
        headers = self._headers(account) if has_session else {}
        status = account["login_status"]
        if has_session:
            try:
                with io_gate():
                    self._read_session_profile(origin, self._session_profile_path(kind), headers)
            except RelaySessionRejectedError:
                status = "expired"
            except RelayAccountsError as error:
                return TaskResult("failed", task_exception_detail(error, phase="check_session")), False
            else:
                status = "signed_in"

        current = next((row for row in self._accounts if row["id"] == account_id), None)
        if cancelled() or current is not account or (
            current["origin"] != origin or current["type"] != kind
            or current["login_observed_at"] != observed_at
            or (has_session and self._headers(current) != headers)
            or self._baseline_bytes != baseline or self._read_storage_bytes() != baseline
        ):
            return TaskResult("skipped"), False
        # Persist only the observation on the saved identity. A background
        # check can finish while this account has other edits in a draft.
        document = json.loads(baseline) if baseline else {}
        saved = next((row for row in document.get("accounts", ()) if row["id"] == account_id), None)
        if saved is None or any(saved.get(key) != current[key] for key in ("station_id", "type", "username")):
            return TaskResult("skipped"), False
        outcome = TaskResult("succeeded")
        if status != "signed_in":
            try:
                # Without a session to probe, use only the account's existing
                # observation. A shared-session retry does not prove logout.
                recovered = self.recover_rejected_login(account_id)
            except (RelayLoginBackoffError, RelayLoginCoordinationError) as error:
                if isinstance(error, RelayLoginCoordinationError) and error.reason != "sync_waiting":
                    return TaskResult("failed", task_exception_detail(error, phase="restore_login")), True
                return TaskResult("skipped"), True
            except RelayLoginSaveError as error:
                return TaskResult("failed", task_exception_detail(error, phase="save_session")), True
            except RelayPasswordRejectedError as error:
                return TaskResult("failed", task_exception_detail(error, phase="restore_login")), True
            except RelayAccountsError as error:
                return TaskResult("failed", task_exception_detail(error, phase="restore_login")), True
            if recovered:
                return outcome, True
            current = self._accounts[self._index(account_id)]
        if not has_session:
            if outcome.outcome == "failed":
                return outcome, True
            return TaskResult("skipped"), False
        observed_at = _utc_now_iso()
        current.update(login_status=status, login_observed_at=observed_at)
        if status == "expired":
            self._invalidate_balance_observation(current)
        else:
            self._confirm_session(account_id)
        self._persist_login_fields(current, (*_LOGIN_CHECK_FIELDS, "balance_observed_at"))
        self.revision += 1
        return outcome, True

    def _headers(self, account: Mapping[str, Any]) -> dict[str, str]:
        """Resolve dashboard headers for one station read or write.

        The in-memory session is preferred.  After a Core restart it is
        empty even though the user explicitly saved the session, and a failed
        session check pops it as well; the remembered session is a local
        credential, so it is reused here instead of gating every read on the
        account's login status.
        """

        account_id = str(account.get("id", ""))
        user_id = account.get("user_id")
        station_type = account.get("type")
        headers = self._session_headers(
            self._session_secrets.get(account_id, {}), user_id=user_id, station_type=station_type
        )
        if headers:
            return headers
        session = account.get("session")
        headers = self._session_headers(session, user_id=user_id, station_type=station_type)
        if not headers:
            raise RelayAccountsError("Relay login is unavailable")
        self._session_secrets[account_id] = {
            key: value
            for key, value in (
                ("cookie", session.get("cookie")),
                ("access_token", session.get("access_token")),
                ("refresh_token", session.get("refresh_token")),
            )
            if isinstance(value, str) and value
        }
        return headers

    @staticmethod
    def _resource_cache_key(account_id: object, resource_id: object) -> str:
        return f"{_account_id(account_id)}:{_resource_id(resource_id)}"

    def _clear_resource_cache(self, account_id: object) -> None:
        prefix = f"{_account_id(account_id)}:"
        self._resource_secret_cache = {
            key: value for key, value in self._resource_secret_cache.items() if not key.startswith(prefix)
        }

    @staticmethod
    def _secret_target(target: object) -> tuple[str, str]:
        if not isinstance(target, str) or ":" not in target:
            raise RelayAccountsError("The requested relay credential is unavailable")
        account_id, resource_id = target.split(":", 1)
        return _account_id(account_id), _resource_id(resource_id)

    def _station_key_name(self, account: Mapping[str, Any], resource: Mapping[str, Any]) -> str:
        """The name the station's own last answer stated for one key.

        The account's key list is not that answer.  It is the station's reading
        *plus* the work this Core has staged onto it: 自动分组's alignment
        rewrites the key's own row with the name it is about to write, so a
        lookup by id in that list answers with the name the app is asking for.
        A rename is a change to the key itself, and a provider slot is named
        after the key it binds — so the slot must follow what the station said,
        never what this app is asking it to say.  The station's own spellings
        are therefore kept apart from the list (``station_resource_names``),
        captured from the read that produced it and replaced by the next one.
        """

        recorded = account.get("station_resource_names")
        if isinstance(recorded, Mapping):
            name = recorded.get(str(resource.get("id", "")))
            if isinstance(name, str) and name.strip():
                return name.strip()
        return _resource_name(resource.get("name"), "API")

    def _station_key_group(self, account: Mapping[str, Any], resource: Mapping[str, Any]) -> str:
        """The group the station's own last answer reported for this key.

        ``resources`` also carries the group a staged pick paints onto the row;
        a listing the key answers before that write lands belongs to the
        station's group, not the draft.  Keeping the station's reading apart is
        what lets a catalog answer say which group it was read for.
        """

        recorded = account.get("station_resource_groups")
        if isinstance(recorded, Mapping):
            group_id = recorded.get(str(resource.get("id", "")))
            if isinstance(group_id, str):
                try:
                    return _group_id(group_id)
                except RelayAccountsError:
                    pass
        return _group_id(resource.get("group_id"))

    @staticmethod
    def _resource_label(item: Mapping[str, Any], index: int, *, prefix: str) -> tuple[str, str]:
        raw_id = item.get("id", item.get("key_id", item.get("name", index + 1)))
        item_id = str(raw_id).strip() if isinstance(raw_id, (str, int)) else str(index + 1)
        item_id = re.sub(r"[^A-Za-z0-9._:-]", "-", item_id).strip("-") or str(index + 1)
        resource_id = f"{prefix}-{item_id}"[:MAX_RESOURCE_ID]
        name = _resource_name(item.get("name", item.get("label", item.get("id"))), f"API {index + 1}")
        return resource_id, name

    @staticmethod
    def _key_hint(value: object) -> str:
        # A resource can signal that it has a usable credential, but even a
        # masked-looking prefix/suffix is still credential material and must
        # not cross the ordinary Core snapshot boundary.
        return "configured" if isinstance(value, str) and value.strip() else ""

    def _newapi_key_values(self, account: Mapping[str, Any], token_ids: Sequence[object], headers: Mapping[str, str]) -> dict[int, str]:
        """Read the key values one New API key list leaves empty.

        New API's token list reports each key identity with its own redaction
        marker in place of the value, so the credential a model needs from a
        key this Core has never read comes from the key's own endpoint — the
        one read whose result the cache above later answers every caller from.

        Read the selected keys together and leave the results with this round.
        """

        # Use the same account snapshot as the token listing. Carry each
        # already-read value into the returned rows, since the commit rebuilds
        # the cache from those rows.
        known = account.get("resource_keys", {})
        values = {token_id: known[f"newapi-{token_id}"] for token_id in token_ids
                  if type(token_id) is int and known.get(f"newapi-{token_id}")}
        missing = {token_id for token_id in token_ids if type(token_id) is int} - values.keys()
        if not missing:
            return values

        def read(token_id: int) -> tuple[int, str]:
            try:
                payload = self._newapi_key_payload(account, token_id, headers)
            except (RelayRateLimitedError, RelayVerificationRequiredError):
                raise
            except Exception:
                # A key this read cannot answer stays unknown instead of
                # becoming a wrong value; the caller reports it as such.
                return token_id, ""
            key = payload.get("key") if isinstance(payload, Mapping) else None
            if not isinstance(key, str) or not key.strip():
                return token_id, ""
            value = key.strip()
            return token_id, value if value.startswith("sk-") else f"sk-{value}"

        for token_id in sorted(missing):
            token_id, value = read(token_id)
            if value:
                values[token_id] = value
                self._remember_resource_key(account, f"newapi-{token_id}", value)
        return values

    def _newapi_key_payload(
        self, account: Mapping[str, Any], token_id: int, headers: Mapping[str, str]
    ) -> object:
        path = f"/api/token/{token_id}/key"
        origin = account["origin"]
        if origin not in self._key_proof_required:
            try:
                return _json_data(self._http.post(origin, path, headers=headers))
            except RelayVerificationRequiredError:
                self._key_proof_required.add(origin)
        password = account.get("password", "") if _has_saved_password(account) else self._captured_passwords.get(str(account.get("id", "")), "")
        if not password or not origin.startswith("https://"):
            raise RelayVerificationRequiredError()
        values = self._newapi_verified_key_values(account, [token_id], headers, password)
        return {"key": values[token_id]}

    def _newapi_verified_key_values(
        self, account: Mapping[str, Any], token_ids: Sequence[int], headers: Mapping[str, str], password: str,
        *, cache_each: bool = False,
    ) -> dict[int, str]:
        origin = account["origin"]
        if not password or not origin.startswith("https://"):
            raise RelayVerificationRequiredError()
        scope = "api_key.read_secret"
        methods = _json_data(self._http.json(
            account["origin"], f"/api/verify/methods?scope={scope}", headers=headers,
        ))
        if not isinstance(methods, Mapping) or methods.get("scope") != scope or methods.get("password_encryption_enabled") is not False or not any(
            isinstance(method, Mapping) and method.get("method") == "password" and method.get("available") is True
            for method in methods.get("methods", [])
        ):
            raise RelayVerificationRequiredError()
        try:
            proof = _json_data(self._http.post(
                origin, "/api/verify", headers=headers,
                body={"method": "password", "scope": scope, "context": {"token_ids": list(token_ids)}, "password": password},
            ))
        except RelayRateLimitedError:
            raise
        except RelayAccountsError:
            raise RelayVerificationRequiredError() from None
        if (not isinstance(proof, Mapping) or proof.get("scope") != scope or proof.get("method") != "password"
                or not isinstance(proof.get("proof_token"), str) or not proof["proof_token"]
                or not isinstance(proof.get("expires_at"), (int, float)) or proof["expires_at"] <= time.time()):
            raise RelayVerificationRequiredError()
        values = {}
        for token_id in token_ids:
            # This station exposes verified secrets through its batch endpoint.
            # Read one key per paced request, including during login caching.
            batch = _json_data(self._http.post(
                origin, "/api/token/batch/keys",
                headers={**headers, "X-Security-Proof": proof["proof_token"]},
                body={"ids": [token_id]},
            ))
            keys = batch.get("keys") if isinstance(batch, Mapping) else None
            if not isinstance(keys, Mapping):
                raise RelayVerificationRequiredError()
            value = keys.get(token_id, keys.get(str(token_id)))
            if not isinstance(value, str) or not value.strip():
                raise RelayVerificationRequiredError()
            values[token_id] = value.strip()
            if cache_each:
                normalized = value.strip()
                self._remember_resource_key(account, f"newapi-{token_id}", normalized if normalized.startswith("sk-") else f"sk-{normalized}")
                self._persist_login_fields(self._accounts[self._index(str(account["id"]))], ("resource_keys",))
        return values

    def cache_login_key_values(self, account_id: str, password: str) -> None:
        """Use this login's password before discarding it, keeping only keys."""
        account = self._accounts[self._index(account_id)]
        if account["type"] != "newapi" or not password:
            return
        refreshed = self.refresh_resources(account_id, keys_only=True)
        if refreshed.get("resource_status") != "ready":
            raise RelayAccountsError("The account is signed in but its keys could not be cached")
        account = self._accounts[self._index(account_id)]
        targets = [int(row["id"].removeprefix("newapi-")) for row in account["resources"]
                   if row["id"].startswith("newapi-") and row["enabled"] and not self._stored_resource_key(account, row)]
        if not targets:
            return
        headers = self._headers(account)
        while targets and account["origin"] not in self._key_proof_required:
            try:
                payload = _json_data(self._http.post(account["origin"], f"/api/token/{targets[0]}/key", headers=headers))
            except RelayVerificationRequiredError:
                self._key_proof_required.add(account["origin"])
            else:
                value = payload.get("key") if isinstance(payload, Mapping) else None
                if not isinstance(value, str) or not value.strip():
                    raise RelayAccountsError("The account is signed in but its keys could not be cached")
                value = value.strip()
                self._remember_resource_key(account, f"newapi-{targets.pop(0)}", value if value.startswith("sk-") else f"sk-{value}")
        if targets and account["origin"] in self._key_proof_required:
            values = self._newapi_verified_key_values(account, targets, headers, password, cache_each=True)
            for token_id, value in values.items():
                self._remember_resource_key(account, f"newapi-{token_id}", value if value.startswith("sk-") else f"sk-{value}")
        self._persist_login_fields(self._accounts[self._index(account_id)], ("resource_keys", "resources"))

    def _newapi_resources(
        self,
        account: Mapping[str, Any],
        headers: Mapping[str, str] | None = None,
        *,
        keys_only: bool = False,
        only_resources: frozenset[str] | None = None,
        refresh_catalogs: bool = False,
    ) -> list[dict[str, Any]]:
        """Read each New API key's own model catalog, with bounded reuse."""

        headers = dict(headers or self._headers(account))
        tokens = _json_data(
            self._http.json(account["origin"], "/api/token/?p=1&size=100", headers=headers)
        )
        if isinstance(tokens, Mapping):
            tokens = tokens.get("items", [])
        if not isinstance(tokens, Sequence) or isinstance(tokens, (str, bytes, bytearray)):
            raise RelayAccountsError("Relay API key list is invalid")

        indexed_tokens = [
            (item, index, *self._resource_label(item, index, prefix="newapi"))
            for index, item in enumerate(tokens)
            if isinstance(item, Mapping) and type(item.get("id")) is int
        ]
        catalog_scope = frozenset(only_resources) if only_resources is not None else None
        previous = _stored_catalogs(account.get("resources"))
        targets = [
            item for item, _index, resource_id, _name in indexed_tokens
            if not keys_only
            and _newapi_token_enabled(item.get("status"))
            and (catalog_scope is None or resource_id in catalog_scope)
            and (
                catalog_scope is not None
                or refresh_catalogs
                or not _catalog_confirmed_recently(previous.get((resource_id, _group_id(item.get("group"))), ([], ""))[1])
            )
        ]
        # A read that did not ask about a key's catalog learned nothing about
        # it: keys_only refreshes (reconciliation, background grouping, login
        # key caching) and a scoped refresh must keep the stored answer even
        # after its reuse window, or 分组管理's 模型列表 empties while 获取模型
        # still lists the same key's live roster.  Only a read that actually
        # asked this key may drop an aged answer that went unanswered.
        target_ids = {item.get("id") for item in targets}
        values = self._newapi_key_values(account, [item["id"] for item in targets], headers) if targets else {}
        catalogs = self._gateway_catalogs(account, values)

        resources: list[dict[str, Any]] = []
        for item, _index, resource_id, name in indexed_tokens:
            token_id = item.get("id")
            group_id = _group_id(item.get("group"))
            enabled = _newapi_token_enabled(item.get("status"))
            models, observed = previous.get((resource_id, group_id), ([], ""))
            if not enabled or (token_id in target_ids and not _catalog_confirmed_recently(observed)):
                models, observed = [], ""
            catalog_fresh = token_id in catalogs
            if catalog_fresh:
                models = catalogs[token_id]
                observed = _utc_now_iso()
            resources.append(
                {
                    "id": resource_id,
                    "name": name,
                    "api_base": f"{_relay_api_base(account['origin']).rstrip('/')}/v1",
                    "key_hint": self._key_hint(item.get("key")),
                    "enabled": enabled,
                    "models": list(models),
                    "models_observed_at": observed,
                    "models_group_id": group_id if observed else "",
                    "group_id": group_id,
                    "group_name": group_id,
                    "_token_id": token_id,
                    "_key": values.get(token_id, ""),
                    "_catalog_fresh": catalog_fresh,
                }
            )
        return resources

    def _sub2api_resources(
        self,
        account: Mapping[str, Any],
        headers: Mapping[str, str] | None = None,
        *,
        for_apply: bool = False,
        keys_only: bool = False,
        only_resources: frozenset[str] | None = None,
        refresh_catalogs: bool = False,
    ) -> list[dict[str, Any]]:
        """Load keys and each key's own `/v1/models` catalog.

        The dashboard's channel list describes station configuration and cannot
        answer which models an individual key serves.
        """

        headers = dict(headers or self._headers(account))
        keys = _json_data(self._http.json(
            account["origin"], "/api/v1/keys?page=1&page_size=100", headers=headers,
        ))
        if isinstance(keys, Mapping):
            keys = keys.get("items", [])
        if not isinstance(keys, Sequence) or isinstance(keys, (str, bytes, bytearray)):
            raise RelayAccountsError("Relay API key list is invalid")
        key_items: list[tuple[int, str, bool, str, str, str, str]] = []
        for index, item in enumerate(keys):
            if not isinstance(item, Mapping):
                continue
            key = item.get("key")
            if not isinstance(key, str) or not key.strip():
                continue
            enabled = str(item.get("status", "")).lower() in {"active", "enabled"}
            resource_id, name = self._resource_label(item, index, prefix="sub2api")
            group_id = _group_id(item.get("group_id"))
            group = item.get("group")
            group_name = _resource_name(group.get("name"), group_id) if isinstance(group, Mapping) and group_id else group_id
            key_items.append((index, key.strip(), enabled, resource_id, name, group_id, group_name))

        stored_catalogs = _stored_catalogs(account.get("resources"))
        # Apply reads the named keys. Ordinary pane reads reuse recent answers,
        # and an explicit refresh asks every enabled key again.
        if keys_only:
            gateway_items = []
        else:
            named = frozenset(only_resources or ())
            gateway_items = [
                entry for entry in key_items
                if entry[2]
                and ((only_resources is not None and entry[3] in named) or (
                    only_resources is None and (
                        for_apply
                        or refresh_catalogs
                        or not _catalog_confirmed_recently(stored_catalogs.get((entry[3], entry[5]), ([], ""))[1])
                    )
                ))
            ]
        gateway_models = self._gateway_catalogs(account, {entry[0]: entry[1] for entry in gateway_items})
        # See _newapi_resources: a key this read did not ask about keeps the
        # catalog it already carries, even after KEY_CATALOG_REUSE_SECONDS.
        read_indexes = {entry[0] for entry in gateway_items}

        resources: list[dict[str, Any]] = []
        for index, key, enabled, resource_id, name, group_id, group_name in key_items:
            gateway_list = gateway_models.get(index)
            resource_models, observed = stored_catalogs.get((resource_id, group_id), ([], ""))
            if not enabled or (index in read_indexes and not _catalog_confirmed_recently(observed)):
                resource_models, observed = [], ""
            catalog_fresh = gateway_list is not None
            if catalog_fresh:
                resource_models = list(gateway_list)
                observed = _utc_now_iso()
            resources.append(
                {
                    "id": resource_id,
                    "name": name,
                    "api_base": f"{_relay_api_base(account['origin']).rstrip('/')}/v1",
                    "key_hint": self._key_hint(key),
                    "enabled": enabled,
                    "models": resource_models,
                    # Only an answer restamps the catalog.  A refresh that had
                    # to fall back to the stored list leaves the age where it
                    # was, so the next one asks the key again instead of
                    # buying this memory another window.
                    "models_observed_at": observed,
                    "models_group_id": group_id if observed else "",
                    "group_id": group_id,
                    "group_name": group_name,
                    "_key": key.strip(),
                    "_catalog_fresh": catalog_fresh,
                }
            )
        return resources

    def _newapi_groups(self, account: Mapping[str, Any], headers: Mapping[str, str] | None = None) -> list[dict[str, Any]]:
        headers = dict(headers or self._headers(account))
        payload = _json_data(
            self._http.json(account["origin"], "/api/user/self/groups", headers=headers)
        )
        if not isinstance(payload, Mapping):
            raise RelayAccountsError("Relay API groups are invalid")
        return _safe_groups([
            {
                "id": name,
                "name": name,
                "ratio": value.get("ratio", value.get("multiplier")) if isinstance(value, Mapping) else None,
            }
            for name, value in payload.items()
        ])

    def _sub2api_groups(self, account: Mapping[str, Any], headers: Mapping[str, str] | None = None) -> list[dict[str, Any]]:
        headers = dict(headers or self._headers(account))
        payload = _json_data(self._http.json(account["origin"], "/api/v1/groups/available", headers=headers))
        try:
            raw_rates = _json_data(self._http.json(account["origin"], "/api/v1/groups/rates", headers=headers))
        except RelayRateLimitedError:
            raise
        except RelayAccountsError:
            raw_rates = {}
        if not isinstance(payload, Sequence) or isinstance(payload, (str, bytes, bytearray)):
            raise RelayAccountsError("Relay API groups are invalid")
        groups = _safe_groups(payload)
        if isinstance(raw_rates, Mapping):
            rates = {_group_id(group_id): _group_multiplier(rate) for group_id, rate in raw_rates.items()}
            for group in groups:
                user_multiplier = rates.get(group["id"])
                if user_multiplier is not None:
                    group["multiplier"] = user_multiplier
        return groups

    def _read_account_balance(
        self, account: Mapping[str, Any], headers: Mapping[str, str]
    ) -> tuple[float, str]:
        """Read the optional profile and return its balance with one timestamp."""

        path = "/api/v1/user/profile" if account["type"] == "sub2api" else "/api/user/self"
        payload = self._http.json(account["origin"], path, headers=headers)
        if isinstance(payload, Mapping) and (
            payload.get("success") is False
            or (account["type"] == "sub2api" and payload.get("code", 0) not in (0, "0"))
        ):
            raise RelayAccountsError("Relay account balance is unavailable")
        profile = _json_data(payload)
        observed_at = _utc_now_iso()
        return self._balance_from_profile(account, profile), observed_at

    def _balance_from_profile(self, account: Mapping[str, Any], profile: object) -> float:
        """The money one profile answer states, or this app's own refusal.

        One conversion for both families, because the login probe and the
        refresh each hold a profile payload: a balance that came from one reader
        and a different number from the other is two answers to one question.
        """

        if not isinstance(profile, Mapping):
            raise RelayAccountsError("Relay account balance is unavailable")
        if account["type"] == "sub2api":
            balance = _balance(profile.get("balance"))
            if balance is None:
                raise RelayAccountsError("Relay account balance is unavailable")
            return balance
        return self._balance_from_quota(account, profile.get("quota"))

    def _balance_from_quota(self, account: Mapping[str, Any], quota: object) -> float:
        """Turn one New API ``quota`` into money with the site's own unit."""

        amount = _balance(quota)
        if amount is None:
            raise RelayAccountsError("Relay account balance is unavailable")
        unit = self.quota_unit(str(account["origin"]))
        if unit is None:
            raise RelayAccountsError("Relay account balance is unavailable")
        money = amount / unit
        if not math.isfinite(money):
            raise RelayAccountsError("Relay account balance is unavailable")
        return money

    def quota_unit(self, origin: str) -> float | None:
        """The station's display unit, read once per origin per process.

        ``/api/status`` is public site configuration, not something about this
        account: reading it beside every balance spent a round trip on a number
        that does not change.  A station this process could not read answers
        ``None`` and is asked again next time, so a momentary failure costs one
        balance rather than five minutes of them.

        The usage log reads it too, because a New API log row states its charge
        in the same credits a balance does; one reader of one number is what
        keeps a log row and the balance above it in the same dollars.
        """

        now = time.monotonic()
        cached = self._quota_units.get(origin)
        if cached is not None and cached[0] > now:
            return cached[1]
        unit: float | None = None
        try:
            status = _json_data(self._http.json(origin, "/api/status", headers={}))
            if isinstance(status, Mapping):
                unit = _balance(status.get("quota_per_unit"))
        except Exception:
            unit = None
        if unit is None or unit <= 0:
            return None
        self._quota_units[origin] = (now + QUOTA_UNIT_REUSE_SECONDS, unit)
        return unit

    def _recent_balance(self, account: Mapping[str, Any]) -> tuple[float, str] | None:
        """The balance and original observation this account still covers."""

        account_id = str(account["id"])
        observed = self._balance_observations.get(account_id)
        if observed is None:
            return None
        if observed[0] <= time.monotonic() or observed[1:] != (
            account["balance"], account["balance_observed_at"],
        ):
            self._balance_observations.pop(account_id, None)
            return None
        return observed[1], observed[2]

    def _record_balance(self, account: dict[str, Any], reading: tuple[float, str]) -> None:
        account["balance"], account["balance_observed_at"] = reading
        self._balance_observations[account["id"]] = (time.monotonic() + BALANCE_REUSE_SECONDS, *reading)

    def _invalidate_balance_observation(self, account: dict[str, Any]) -> None:
        # Keep the displayed value and the negative-account retry cadence.
        # Without the stamp the proxy will permit a route again.
        account["balance_observed_at"] = ""
        self._balance_observations.pop(account["id"], None)

    # After one refused sign-in, this app waits before asking the station
    # again.  A refusal is the station's answer about *this* moment, and asking
    # again a second later cannot change it -- while every attempt costs one
    # session issuance on an account whose session count is exactly what ran
    # out.  The wait is per account and process-local: a restart, a fresh user
    # action (a real sign-in, which clears it), and an origin change each get to
    # ask immediately, because those are new facts rather than a repeat.
    LOGIN_REFUSAL_BACKOFF_SECONDS = 60.0
    LOGIN_REFUSAL_BACKOFF_KEY = "YOUNG_ROUTER_RELAY_LOGIN_BACKOFF_SECONDS"
    # A refusal that names the site's concurrent-session cap is not a moment's
    # answer: the cap stays reached for as long as the sessions filling it
    # live, and a station issues those for about a day.  Asking again on the
    # one-minute window above spent another session attempt every minute for as
    # long as a pane was open, which is how the account kept getting flagged.
    # The wait therefore outlasts the sessions that caused it, so nothing this
    # app does automatically asks again until the station's own sessions have
    # had time to age out.
    LOGIN_SESSION_LIMIT_BACKOFF_SECONDS = 6 * 60 * 60.0
    LOGIN_SESSION_LIMIT_BACKOFF_KEY = "YOUNG_ROUTER_RELAY_SESSION_LIMIT_BACKOFF_SECONDS"
    # A pending declaration is cancelled by the session it publishes, not by the
    # attempt that wrote it: the next Core reads it only after the writer's lease
    # is gone, so a session that sign-in minted can still arrive through a sync
    # this device has not seen yet.  The window covers the sync a completed
    # sign-in queues, its own retry, and the session probe that follows.  After
    # it the declaration describes an attempt whose station answer was never
    # recorded (its Core died, or its save and sync both failed); without a
    # deadline the marker withheld automatic login for every later attempt,
    # forever.
    LOGIN_PENDING_SECONDS = 4 * 60.0
    # How long a coordination failure keeps the maintenance loop's short
    # re-check.  A throttled or briefly unreachable sync server deserves one;
    # one that stays down belongs to the ordinary sweep.
    SHARED_LOGIN_RETRY_SECONDS = 10 * 60.0

    def _login_pending_seconds(self) -> float:
        """How long a pending declaration may withhold the next attempt."""

        return self.LOGIN_PENDING_SECONDS

    def _login_attempt_deadline(self, attempt: Mapping[str, Any]) -> float:
        """When the attempt recorded in ``attempt`` stops withholding login.

        New records carry their own deadline.  A ``pending`` record written by an
        older version carries ``retry_at == 0``; its attempt stamp starts the
        same window so a stuck record expires instead of blocking a restart.
        """

        retry_at = attempt.get("retry_at")
        if type(retry_at) is int and retry_at > 0:
            return float(retry_at)
        age = _observed_seconds_ago(attempt.get("at"))
        if age is None:
            # The record cannot say when it was written; let it withhold one
            # window rather than turning an unreadable marker into a POST.
            return time.time() + self._login_pending_seconds()
        return time.time() + self._login_pending_seconds() - age

    def _login_refusal_seconds(self) -> float:
        """The configured wait after a refused sign-in, in seconds.

        Read per use rather than cached, so a change applies to the next
        refusal, and a settings file that cannot be read leaves the default in
        place instead of disabling the throttle.
        """

        return self._runtime_seconds(self.LOGIN_REFUSAL_BACKOFF_KEY, self.LOGIN_REFUSAL_BACKOFF_SECONDS)

    def _session_limit_refusal_seconds(self) -> float:
        """The configured wait after the station answers its session cap."""

        return self._runtime_seconds(
            self.LOGIN_SESSION_LIMIT_BACKOFF_KEY, self.LOGIN_SESSION_LIMIT_BACKOFF_SECONDS
        )

    def _runtime_seconds(self, key: str, default: float) -> float:
        """One duration from the runtime settings file, or ``default``.

        A settings file that cannot be read leaves the default in place instead
        of disabling the throttle it configures.
        """

        from ._shared import _default_runtime_settings_path

        try:
            from ..runtime_settings_io import load_specs, read_settings_file

            values = read_settings_file(_default_runtime_settings_path(), load_specs())
            raw = str(values.get(key, "")).strip()
            seconds = float(raw) if raw else default
        except Exception:
            seconds = default
        if not math.isfinite(seconds) or seconds < 0:
            return default
        return seconds

    def _note_shared_login_failure(self, account_id: str, reason: str) -> None:
        """Record one coordination failure without restarting its window.

        A repeating failure is the same server fact; extending the fast
        re-check every time it repeats is what turns a down sync server into a
        request every minute.
        """

        if self._login_failures.get(account_id) != reason:
            self._login_failure_at[account_id] = time.monotonic()
        self._login_failures[account_id] = reason

    def _login_refusal_remaining(self, account_id: str, *, ignore_session_limit: bool = False) -> float:
        """Seconds left of this account's post-refusal wait, or ``0``."""

        account = self._accounts[self._index(account_id)]
        stamped = self._login_refusals.get(account_id)
        if stamped is None:
            elapsed = _observed_seconds_ago(account["session_limit_at"])
            if elapsed is None:
                return 0.0
            reason = "session_limit"
        else:
            elapsed = time.monotonic() - stamped
            reason = self._login_failures.get(account_id)
        # The wait the refusal itself started is kept beside it: a cap is not a
        # rejected password, and reading the short window for both is what let a
        # capped account be asked once a minute forever.
        if reason == "session_limit" and ignore_session_limit:
            return 0.0
        window = self._session_limit_refusal_seconds() if reason == "session_limit" else self._login_refusal_seconds()
        return max(0.0, window - elapsed)

    def _note_login_refusal(self, account_id: str, *, reason: str = "rejected") -> None:
        """Start this account's wait, so the next entry does not re-ask."""

        self._login_refusals[str(account_id)] = time.monotonic()
        self._login_failures[str(account_id)] = reason
        # This is a station answer, not a coordination state; the short
        # coordination re-check does not apply to it.
        self._login_failure_at.pop(str(account_id), None)
        if reason == "session_limit":
            account = self._accounts[self._index(account_id)]
            account["session_limit_at"] = _session_event_stamp()
            self._persist_login_fields(account, ("session_limit_at",))

    def _note_create_refusal(self, account_id: str, error: RelayOperationRefusedError) -> None:
        """Remember how long this account must not mint keys again.

        The station's own window wins when it stated one; a ban has no window,
        because only an administrator lifts it, so it is stamped far enough out
        that the thirty-minute alignment stops asking.  A person asking again
        through the pane clears the stamp (see ``clear_create_refusal``): a ban
        that was lifted by hand must not keep waiting out a guess this app made.
        """

        if error.banned:
            seconds = CREATE_BANNED_SECONDS
        elif error.retry_after > 0:
            seconds = max(error.retry_after, 1.0)
        else:
            seconds = DEFAULT_CREATE_REFUSAL_SECONDS
        self._create_refusals[str(account_id)] = (time.monotonic() + seconds, error.code, seconds)

    def create_refusal_seconds(self, account_id: object) -> float:
        """How long this account still must wait before minting a key, if any."""

        entry = self._create_refusals.get(str(account_id or ""))
        if entry is None:
            return 0.0
        expires_at = entry[0]
        remaining = expires_at - time.monotonic()
        if remaining <= 0:
            self._create_refusals.pop(str(account_id), None)
            return 0.0
        return remaining

    def create_refusal(self, account_id: object) -> dict[str, Any]:
        """The station's last refusal to mint a key, for a pane that reports it."""

        entry = self._create_refusals.get(str(account_id or ""))
        if entry is None or self.create_refusal_seconds(account_id) <= 0:
            return {}
        return {"code": entry[1], "seconds": math.ceil(entry[2])}

    def clear_create_refusal(self, account_id: object) -> None:
        """Forget a create refusal because a person asked again, or one landed."""

        self._create_refusals.pop(str(account_id or ""), None)

    def clear_login_refusal(self, account_id: str) -> None:
        """Forget a refusal because the login itself succeeded."""

        self._login_refusals.pop(str(account_id), None)
        self._login_failures.pop(str(account_id), None)
        self._login_failure_at.pop(str(account_id), None)
        self._accounts[self._index(account_id)]["session_limit_at"] = ""

    def _confirm_session(self, account_id: str) -> None:
        self.clear_login_refusal(account_id)
        self._accounts[self._index(account_id)]["auto_login_unconfirmed"] = False

    def _renew_remembered_session(self, account_id: str) -> bool:
        """Make one station session usable again, probing before signing in.

        A station session lives about two days while a window can stay open for
        longer, and every authenticated read — a resource refresh, a key
        materialization, and the Apply that binds them — depends on it.

        The order here is the whole point, and it used to be wrong.  A session
        is first *asked* whether it still works (:meth:`restore_saved_session`),
        and only a credential the station explicitly refuses is replaced by a
        remembered-password sign-in.  Signing in is the expensive, one-way step:
        it asks the station to mint another session, so an account at the site's
        concurrent-session cap can never sign in again -- including this app
        itself, and including from the password that the user never changed.
        Probing costs one authenticated read and mints nothing, so a cookie that
        still works is reused and the account's session count never grows.

        ``False`` means "this did not produce a usable session"; the caller
        reports the read it could not make and the login observation stays as it
        was.
        """

        with self._session_write_gate():
            account = self._accounts[self._index(account_id)]
            issued = str(account.get("session_issued_at", ""))
            restored = self.probe_saved_session(account_id)
            if restored is None:
                current = self._accounts[self._index(account_id)]
                if str(current.get("session_issued_at", "")) != issued:
                    # A concurrent caller published a new session while this
                    # probe was in flight; the refusal belonged to the replaced
                    # session, so ask the new one before signing in again.
                    restored = self.probe_saved_session(account_id)
            if restored is None:
                restored = self.recover_rejected_login(account_id)
            return bool(restored and restored["login_status"] == "signed_in")

    def _with_renewed_session(self, account_id: str, read: Callable[[], Any]) -> Any:
        """Run one authenticated station read, renewing the session once.

        The retry is what keeps the app's surfaces agreeing: a session that
        aged out mid-session must not make the group manager's key read and the
        Apply's own binding resolution disagree about whether the same key
        exists.  Bounded to one renewal — a session the station rejects even
        after that is the account's real answer.  Renewal itself probes before
        it signs in, and a refusal propagates so the caller reports the reason
        instead of a login state nobody established.
        """

        try:
            return read()
        except RelaySessionRejectedError:
            if not self._renew_remembered_session(account_id):
                raise
        return read()

    def refresh_resources(
        self,
        account_id: str,
        *,
        _for_apply: bool = False,
        keys_only: bool = False,
        force: bool = False,
        only_resources: Iterable[str] | None = None,
        for_grouping: bool = False,
    ) -> dict[str, Any]:
        """Load selectable metadata after native login without staging providers.

        A session the station rejected is renewed from the remembered password
        and the read is sent once more, because an aged-out session used to end
        here as `login_expired` — which the Apply path then reported as the
        linked key being unavailable, discarding the very session it needed.

        ``keys_only`` asks for the one page a journal reconciliation needs —
        which keys exist, what they are called, which group each sits in, and
        whether it is enabled.  The catalogs, the per-group rates, and the
        balance are what the *panes* render, and paying for them here held
        Core's store lock for the ten seconds a channel page can take while the
        user was pressing ＋ in the model chooser.

        ``force`` is the pane's own 刷新: the person asked the station again, so
        the balance reuse that answers an entry's probe-then-refresh pair does
        not answer this.  Without it the first presses of 刷新 within
        ``BALANCE_REUSE_SECONDS`` redrew the number the entry had just read
        instead of the one the station was holding now.

        ``only_resources`` names the keys whose catalogs this read has to ask
        for -- an Apply that resolves one binding needs that key's answer, not
        the whole account's.  Everything else the round carries (the key list,
        the groups, the balance) is one answer for the account and is read once
        either way.
        """

        # A read replaces this account's whole resource list, so any read a
        # journal already remembered for it is superseded.  Without this an
        # Apply's memo could hand a *later* reconciliation the state from
        # before a pane refresh the user made in between — the reconciliation
        # would then compare a staged change against a key list that predates
        # it and report a write as not applied.
        account = self._accounts[self._index(account_id)]
        if account_id in self._pending_login_saves:
            self._save_verified_login(account, ())
        self._apply_read_memo.pop(account_id, None)
        result, rejected = self._refresh_resources_once(
            account_id,
            _for_apply=_for_apply,
            keys_only=keys_only,
            force=force,
            only_resources=only_resources,
            for_grouping=for_grouping,
        )
        if for_grouping or result.get("resource_status") == "skipped":
            return result
        account = self._accounts[self._index(account_id)]
        needs_recovery = rejected or (
            not self._has_session_credentials(account) and self._can_recover_without_session(account)
        )
        if not needs_recovery:
            return _public_account(self._accounts[self._index(account_id)])
        try:
            renewed = self._renew_remembered_session(account_id)
        except RelayLoginSaveError:
            raise
        except RelayAccountsError:
            # An inconclusive profile or a refused login leaves the last
            # verified keys and the original resource error in place.
            renewed = False
        if renewed:
            result, rejected = self._refresh_resources_once(
                account_id,
                _for_apply=_for_apply,
                keys_only=keys_only,
                force=force,
                only_resources=only_resources,
            )
            if not rejected:
                return result
            # A newly issued credential may also be rejected. Only the profile
            # can distinguish a dead session from a denied resource; no second
            # renewal is authorized by this read.
            if self._accounts[self._index(account_id)]["auto_login_unconfirmed"]:
                try:
                    if self.probe_saved_session(account_id) is None:
                        self.set_login_status(account_id, "expired")
                except RelayLoginSaveError:
                    raise
                except RelayAccountsError:
                    pass  # An unanswered profile leaves the session observation alone.
        account = self._accounts[self._index(account_id)]
        if rejected and account["login_status"] in {"expired", "signed_out"} and account["resource_error"] == "unavailable":
            account["resource_error"] = "login_expired"
            if not _for_apply:
                self._persist()
        return _public_account(account)

    def _refresh_resources_once(
        self,
        account_id: str,
        *,
        _for_apply: bool = False,
        keys_only: bool = False,
        force: bool = False,
        only_resources: Iterable[str] | None = None,
        for_grouping: bool = False,
    ) -> tuple[dict[str, Any], bool]:
        """Read the station's key list and group catalog in one round.

        The key list and the group catalog are what the caller waits for; the
        balance and the per-group rates are summaries and answer under the
        documentary read policy, so a station that stalls on one of them delays
        the round by seconds instead of holding the key list for a write-sized
        timeout.

        ``keys_only`` reads the key page alone.  It is what a journal
        reconciliation needs — see ``refresh_resources`` — and it keeps the
        catalogs the account already carries, because a key's model list is not
        part of the question "did my write land?".
        """

        account = copy.deepcopy(self._accounts[self._index(account_id)])
        catalog_scope = frozenset(only_resources) if only_resources is not None else None
        previous_resources = copy.deepcopy(account.get("resources", []))
        previous_groups = copy.deepcopy(account.get("groups", []))
        # The group catalog is independent of the key list.  It is also what
        # 自动分组 needs when the account currently holds no keys: alignment
        # creates one key per current group, so discarding the group answer on
        # a no_api_keys read left a checked switch with nothing to align to.
        groups = previous_groups
        private_resources: list[dict[str, Any]] = []
        balance: tuple[float, str] | None = None
        balance_read = False
        # A refresh needs usable credentials, not a fresh browser sign-in: a
        # remembered session still reads the station, and an account without
        # any session fails in the first read below with the same unavailable
        # result instead of refusing here on its login observation.
        try:
            headers = self._headers(account)
        except RelayAccountsError:
            headers = {}
        session = dict(self._session_secrets.get(account_id) or account["session"])

        try:
            if not headers:
                raise RelayAccountsError("Relay login is unavailable")
            if keys_only:
                with self._io_gate():
                    private_resources = (
                        self._newapi_resources(account, headers, keys_only=True)
                        if account["type"] == "newapi"
                        else self._sub2api_resources(account, headers, keys_only=True)
                    )
                resources = _safe_resources(private_resources)
                groups = previous_groups
                if not resources:
                    raise RelayAccountsError("Relay has no API keys")
            else:
                cached = None if force or for_grouping else self._recent_balance(account)
                balance_read = cached is None and not for_grouping
                with self._io_gate():
                    try:
                        if balance_read:
                            balance = self._read_account_balance(account, headers)
                    except RelayRateLimitedError:
                        raise
                    except Exception:
                        # An optional balance failure cannot empty the key list.
                        pass
                    try:
                        groups = (self._newapi_groups if account["type"] == "newapi" else self._sub2api_groups)(account, headers)
                    except RelayRateLimitedError:
                        raise
                    except RelayAccountsError:
                        if for_grouping:
                            # Alignment consumes this round's group catalog.
                            # Reusing an old list could retire newly moved keys.
                            raise
                        # Group selection is an enhancement to a usable key list.
                        # Keep the last verified choices when an older relay omits
                        # this optional dashboard endpoint.
                        groups = previous_groups
                    private_resources = (
                        self._newapi_resources(account, headers, keys_only=for_grouping, only_resources=catalog_scope, refresh_catalogs=force or _for_apply)
                        if account["type"] == "newapi"
                        else self._sub2api_resources(account, headers, keys_only=for_grouping, for_apply=_for_apply, only_resources=catalog_scope, refresh_catalogs=force)
                    )
                resources = _safe_resources(private_resources)
                if not resources:
                    raise RelayAccountsError("Relay has no API keys")
        except RelayAccountsError as exc:
            failure = exc
        else:
            failure = None

        index = next((i for i, row in enumerate(self._accounts) if row["id"] == account_id), None)
        if index is None or (for_grouping and self.external_disk_state()["changed"]):
            return {"resource_status": "skipped"}, False
        current = self._accounts[index]
        # A concurrent profile check may update observations for the same
        # session. An account edit, key edit, or credential rotation invalidates
        # the in-flight read instead, including any rejection it returned.
        observed_fields = {*_LOGIN_CHECK_FIELDS, "balance", "balance_observed_at", "last_updated_at"}
        if (
            any(current.get(key) != value for key, value in account.items() if key not in observed_fields)
            or (self._session_secrets.get(account_id) or current["session"]) != session
        ):
            return {"resource_status": "skipped"}, False
        balance_updated = (current["balance"], current["balance_observed_at"]) != (account["balance"], account["balance_observed_at"])
        account = copy.deepcopy(current)
        if balance_read and balance is None and not balance_updated:
            self._invalidate_balance_observation(account)
        elif balance is not None and not balance_updated:
            self._record_balance(account, balance)
            account.update(login_status="signed_in", login_observed_at=account["balance_observed_at"])
        self._clear_resource_cache(account_id)
        self._fresh_catalogs[account_id] = {row["id"] for row in private_resources if row.get("_catalog_fresh")}
        account.setdefault("resource_keys", {})
        for row in private_resources:
            if value := row.get("_key"):
                account["resource_keys"][row["id"]] = value
                self._resource_secret_cache[self._resource_cache_key(account_id, row["id"])] = value

        if failure is not None:
            message = str(failure).lower()
            if isinstance(failure, RelaySessionRejectedError):
                # A key or catalog endpoint may deny an authenticated account.
                # Its 401 requests a profile probe; it is not a logout event.
                resource_error = "login_expired" if account["login_status"] == "expired" else "unavailable"
            elif "no api keys" in message:
                resource_error = "no_api_keys"
            else:
                resource_error = "unavailable"
            # An answered empty key list is still valid account metadata.
            account["resource_status"] = "ready" if resource_error == "no_api_keys" else "unavailable"
            account["last_updated_at"] = _utc_now_iso()
            account["resource_error"] = resource_error
            if resource_error == "no_api_keys":
                account["resources"] = []
            else:
                account["resources"] = previous_resources
            # Grouping still needs the groups when there are no keys yet.
            account["groups"] = groups if resource_error == "no_api_keys" else previous_groups
            self._accounts[index] = _private_account(account)
            if not _for_apply:
                # An answered error can replace the rows, so the staged edits
                # in flight must be painted back over it for the panes; an
                # Apply-time read stays the station's own answer.
                self._reapply_pending_resource_changes(index)
                self._persist()
                self.revision += 1
            return _public_account(self._accounts[index]), isinstance(failure, RelaySessionRejectedError)
        account["resources"] = resources
        account["groups"] = groups
        # The station's own names, before the fold below paints this Core's
        # staged edits over the rows: a rename staged for a key is not the
        # station's answer, and only the station's answer may rename the
        # provider slot that binds the key.
        account["station_resource_names"] = {
            str(resource.get("id", "")): str(resource.get("name", ""))
            for resource in resources
            if isinstance(resource, Mapping)
            and str(resource.get("id", ""))
            and str(resource.get("name", ""))
        }
        account["station_resource_groups"] = {
            str(resource.get("id", "")): str(resource.get("group_id", ""))
            for resource in resources
            if isinstance(resource, Mapping)
            and str(resource.get("id", ""))
            and str(resource.get("group_id", ""))
        }
        # A key read the station answered is the session being accepted: the
        # account is signed in even when the separate balance/profile read
        # failed.  Marking it only from the balance read left the pane saying
        # 未登录 beside a key list the same session had just read.
        account["login_status"] = "signed_in"
        account["login_observed_at"] = _utc_now_iso()
        account["resource_status"] = "ready"
        account["last_updated_at"] = _utc_now_iso()
        account["resource_error"] = _key_catalog_error(resources)
        self._accounts[index] = _private_account(account)
        self._confirm_session(account_id)
        # A read reports the station's own state, and a staged edit has not
        # reached the station yet — so an ordinary read must not overwrite the
        # preview of work this Core already holds.  Without this, 自动分组's
        # alignment (which stages one rename per key) was visible only until the
        # next read: opening the sheet, or any mount probe, replaced the renamed
        # rows with the station's old names, and the switch looked like it had
        # done nothing even though the renames were staged and applied
        # correctly.  Re-applying the staged changes keeps one account shape: the
        # station's facts plus the edits in flight.
        #
        # The Apply-time read is deliberately excluded.  It exists to answer
        # "did my write land?" — ``reconcile_apply`` compares what the station
        # reports against the staged change to decide whether to retire the
        # operation or hand it back for another attempt.  Painting the staged
        # change onto that reading would make an operation whose write never
        # reached the station look applied and silently drop it.  The read stays
        # the station's own answer; only the reads that feed the panes fold in
        # the work in flight.  It runs after the account is written because it
        # reads that value back.
        if not _for_apply:
            self._reapply_pending_resource_changes(index)
            self._persist()
            self.revision += 1
        return _public_account(self._accounts[index]), False

    def balance_refresh_schedule(
        self, negative_seconds: float, signed_in_seconds: float
    ) -> dict[str, tuple[float, dict[str, float | None]]]:
        negative: dict[str, float | None] = {}
        signed_in: dict[str, float | None] = {}
        for account in self._accounts:
            account_id = account["id"]
            stamp = relay_balance_observation_epoch(account["balance_observed_at"])
            balance = account["balance"]
            if balance is not None and balance <= 0 and negative_seconds > 0:
                negative[account_id] = stamp
            elif account["login_status"] == "signed_in" and signed_in_seconds > 0:
                signed_in[account_id] = stamp
        return {
            RELAY_NEGATIVE_BALANCE: (negative_seconds, negative),
            RELAY_SIGNED_IN_BALANCE: (signed_in_seconds, signed_in),
        }

    def refresh_balances(
        self,
        account_ids: Iterable[str],
        *,
        io_gate: Callable[[], AbstractContextManager[None]] = nullcontext,
        cancelled: Callable[[], bool] = lambda: False,
    ) -> tuple[dict[str, TaskResult], bool]:
        """Read profiles outside the write lane, then publish valid answers."""

        selected = set(account_ids)
        targets: list[tuple[dict[str, Any], str, str, dict[str, str], tuple[float | None, str, str]]] = []
        for account in self._accounts:
            if account["id"] not in selected:
                continue
            try:
                headers = self._headers(account)
            except RelayAccountsError:
                headers = {}
            previous = account["balance"], account["balance_observed_at"], account["login_status"]
            targets.append((account, account["origin"], account["type"], headers, previous))
        if not targets or cancelled():
            return {}, False

        def read(target: tuple[dict[str, Any], str, str, dict[str, str], tuple[float | None, str, str]]) -> tuple[tuple[float, str] | None, TaskResult]:
            _, origin, account_type, headers, _ = target
            if cancelled():
                return None, TaskResult("skipped")
            if not headers:
                return None, TaskResult("failed", {"phase": "read_balance", "message": "No saved relay session"})
            try:
                return self._read_account_balance({"origin": origin, "type": account_type}, headers), TaskResult("succeeded")
            except RelayAccountsError as exc:
                return None, TaskResult("failed", task_exception_detail(exc, phase="read_balance"))

        with io_gate(), ThreadPoolExecutor(max_workers=min(len(targets), RESOURCE_REFRESH_MAX_WORKERS)) as executor:
            readings = list(executor.map(read, targets))
        if cancelled():
            return {}, False

        current = {account["id"]: account for account in self._accounts}
        # A deleted or replaced row cannot consume a reading made with its
        # predecessor's session, even when the result was a failed read.
        updates = [
            (account, reading, result)
            for (account, _, _, _, previous), (reading, result) in zip(targets, readings, strict=True)
            if current.get(account["id"]) is account
            and previous == (account["balance"], account["balance_observed_at"], account["login_status"])
            and result.outcome != "skipped"
        ]
        if not updates or self._read_storage_bytes() != self._baseline_bytes:
            return {}, False
        self._write_balance_observations([(account, reading) for account, reading, _ in updates])
        changed = False
        outcomes = {}
        for account, reading, result in updates:
            before = account["balance"], account["balance_observed_at"]
            outcomes[account["id"]] = result
            if reading is None:
                self._invalidate_balance_observation(account)
            else:
                self._record_balance(account, reading)
            changed |= before != (account["balance"], account["balance_observed_at"])
        if changed:
            self.revision += 1
        return outcomes, changed

    def _write_balance_observations(
        self, updates: Sequence[tuple[dict[str, Any], tuple[float, str] | None]]
    ) -> None:
        """Write only balance fields on existing durable account identities."""

        if self._baseline_bytes is None:
            return
        payload = json.loads(self._baseline_bytes)
        rows = {row["id"]: row for row in payload["accounts"]}
        changed = False
        for account, reading in updates:
            row = rows.get(account["id"])
            if row is None or any(row.get(key) != account[key] for key in ("station_id", "type", "username")):
                continue
            if reading is None:
                reading = row.get("balance"), ""
            if reading != (row.get("balance"), row.get("balance_observed_at", "")):
                row["balance"], row["balance_observed_at"] = reading
                changed = True
        if changed:
            try:
                self._store.write(payload)
                self._baseline_bytes = self._read_storage_bytes()
            except PersistenceError as exc:
                raise RelayAccountsError(safe_exception_message(exc)) from None

    @staticmethod
    def _api_key_name(value: object, *, fallback: str = "") -> str:
        return _text(value if value is not None else fallback, "Relay API key name", limit=160)

    @staticmethod
    def _api_key_mutation_succeeded(payload: object) -> None:
        if isinstance(payload, Mapping) and payload.get("success") is False:
            raise RelayAccountsError("Relay API key operation was rejected")

    def _api_key_request(
        self,
        account: Mapping[str, Any],
        *,
        method: str,
        path: str,
        body: Mapping[str, Any] | None = None,
    ) -> object:
        request = getattr(self._http, method, None)
        if not callable(request):
            raise RelayAccountsError("Relay API key management is unavailable")
        try:
            # A restarted or reloaded Apply must reconcile an uncertain write
            # before sending it again. Persist that fact before the request.
            operation = self._sending_operation
            if operation is not None:
                if not self._operation_is_current(operation):
                    raise _RelayReadSuperseded()
                if operation.get("state") != "local_pending":
                    self._mark_operation_uncertain(operation)
            payload = self._key_management_io(account, request, path, **({} if body is None else {"body": body}))
            if operation is not None and not self._operation_is_current(operation):
                raise _RelayReadSuperseded()
        except (RelayOperationRefusedError, RelayRateLimitedError):
            # A refusal is the station's answer that it did *not* perform this
            # write, so the operation is not ambiguous and must not stay marked
            # as possibly-created: it goes back to staged, where the next pass
            # (after the station's window) sends it once.
            if operation is not None and self._operation_is_current(operation):
                self._update_pending_operation(operation, state="staged", error="")
                self._persist_journal()
            raise
        except RelayAccountsError:
            raise
        except Exception:
            raise RelayAccountsError("Relay API key operation was rejected") from None
        self._api_key_mutation_succeeded(payload)
        # The station answered this write, so whatever window an earlier refusal
        # put this account in is over: the next create belongs to this pass.
        self.clear_create_refusal(account.get("id"))
        return payload

    def _key_management_io(self, account: Mapping[str, Any], request: Callable[..., object], path: str, **kwargs: object) -> object:
        current = self._accounts[self._index(account["id"])]
        if current["origin"] != account["origin"] or current["station_id"] != account["station_id"]:
            raise _RelayReadSuperseded()
        headers = self._headers(current)
        with self._io_gate():
            result = request(account["origin"], path, headers=headers, **kwargs)
        current = self._accounts[self._index(account["id"])]
        if current["origin"] != account["origin"] or current["station_id"] != account["station_id"]:
            raise _RelayReadSuperseded()
        return result

    def _api_key_remote_id(self, account: Mapping[str, Any], resource_id: object) -> str:
        prefix = "newapi-" if account["type"] == "newapi" else "sub2api-"
        selected = _resource_id(resource_id)
        resources = account.get("resources", [])
        resource = next(
            (
                item
                for item in resources
                if isinstance(item, Mapping) and item.get("id") == selected
            ),
            None,
        ) if isinstance(resources, list) else None
        if not isinstance(resource, Mapping):
            # A delete this Core already staged is the one caller whose target
            # the account no longer lists.  ``_reapply_pending_resource_changes``
            # hides a retired row — the sheet must not show a key the layout is
            # about to remove — so resolving the operation through the stored
            # list refused the very deletion the journal holds.  The staged id
            # is the station's own id with this Core's prefix, which is exactly
            # what the delete needs to name.
            if (
                not selected.startswith(prefix)
                or not any(
                    operation.get("kind") == "api_key_delete"
                    and operation.get("resource_id") == selected
                    for operation in self._pending_operations
                )
            ):
                raise RelayAccountsError("The selected relay API resource is unavailable")
            resource = {"id": selected}
        raw_id = str(resource.get("id", ""))
        if not raw_id.startswith(prefix):
            raise RelayAccountsError("The selected relay API resource is unavailable")
        remote_id = raw_id.removeprefix(prefix)
        if not remote_id:
            raise RelayAccountsError("The selected relay API resource is unavailable")
        if account["type"] == "newapi":
            try:
                int(remote_id)
            except ValueError:
                raise RelayAccountsError("The selected relay API resource is unavailable") from None
        return remote_id

    def _newapi_token_for_update(self, account: Mapping[str, Any], remote_id: str) -> dict[str, Any]:
        try:
            payload = _json_data(
                self._key_management_io(account, self._http.json, f"/api/token/{int(remote_id)}")
            )
        except RelayAccountsError:
            raise
        except Exception:
            raise RelayAccountsError("Relay API key operation was rejected") from None
        if not isinstance(payload, Mapping) or type(payload.get("id")) is not int or payload["id"] != int(remote_id):
            raise RelayAccountsError("The selected relay API resource is unavailable")
        return dict(payload)

    # The fields one New API token carries, with the value its own JSON binding
    # uses when a station omits the field.  A PUT binds into a fresh struct and
    # writes every field back, so an omitted field is not "leave it alone" — it
    # is the zero value, which is exactly what a station that did not serialize
    # the field holds.  Carrying the documented default through is therefore
    # faithful, while refusing the whole edit (what a strict check did) left an
    # older or slimmer fork unable to rename a key at all.
    _NEWAPI_TOKEN_DEFAULTS: dict[str, object] = {
        "expired_time": -1,
        "remain_quota": 0,
        "unlimited_quota": False,
        "model_limits_enabled": False,
        "model_limits": "",
        "cross_group_retry": False,
    }

    @classmethod
    def _newapi_update_payload(cls, token: Mapping[str, Any], changes: Mapping[str, Any]) -> dict[str, Any]:
        token_id = token.get("id")
        if type(token_id) is not int:
            raise RelayAccountsError("The selected relay API resource is unavailable")
        name = _resource_name(token.get("name"), f"API {token_id}")

        def reported(field: str, kind: type) -> object:
            """One token field, or the binding default when it is not reported.

            A field the station states with the wrong shape is a broken answer
            and still refused: only a genuinely absent field falls back.
            """

            if field not in token or token.get(field) is None:
                return cls._NEWAPI_TOKEN_DEFAULTS[field]
            value = token.get(field)
            if kind is int:
                return value if type(value) is int else _REJECT_FIELD
            if kind is bool:
                return value if isinstance(value, bool) else _REJECT_FIELD
            return value if isinstance(value, str) else _REJECT_FIELD

        expired_time = reported("expired_time", int)
        remain_quota = reported("remain_quota", int)
        unlimited_quota = reported("unlimited_quota", bool)
        model_limits_enabled = reported("model_limits_enabled", bool)
        model_limits = reported("model_limits", str)
        cross_group_retry = reported("cross_group_retry", bool)
        if _REJECT_FIELD in (
            expired_time,
            remain_quota,
            unlimited_quota,
            model_limits_enabled,
            model_limits,
            cross_group_retry,
        ):
            raise RelayAccountsError("Relay API key configuration is invalid")
        # ``allow_ips`` is nullable in New API and was added after the original
        # token shape, so a station may report null, "", or nothing at all; all
        # three mean the same thing here and none of them is an error.
        allow_ips = token.get("allow_ips")
        if not isinstance(allow_ips, str):
            allow_ips = ""
        payload: dict[str, Any] = {
            "id": token_id,
            "name": name,
            "expired_time": expired_time,
            "remain_quota": remain_quota,
            "unlimited_quota": unlimited_quota,
            "model_limits_enabled": model_limits_enabled,
            "model_limits": model_limits,
            "allow_ips": allow_ips,
            # A group the station did not report is the empty group it stores.
            "group": _group_id(token.get("group")),
            "cross_group_retry": cross_group_retry,
        }
        payload.update(changes)
        return payload

    def _set_newapi_key_metadata(
        self,
        account: Mapping[str, Any],
        remote_id: str,
        changes: Mapping[str, Any],
    ) -> None:
        token = self._newapi_token_for_update(account, remote_id)
        self._api_key_request(
            account,
            method="put",
            path="/api/token/",
            body=self._newapi_update_payload(token, changes),
        )

    def _stage_resource_change(
        self,
        account_id: str,
        resource_id: object,
        *,
        kind: str,
        changes: Mapping[str, Any],
        _allow_auto_grouping: bool = False,
    ) -> dict[str, Any]:
        index = self._index(account_id)
        account = self._accounts[index]
        if account.get("auto_grouping") is True and not _allow_auto_grouping:
            raise RelayAccountsError("Relay API keys are managed by automatic grouping")
        selected_id = _resource_id(resource_id)
        self._selected_resource(account, selected_id)
        pending = self._pending_for_resource(account["id"], selected_id)
        if any(operation.get("kind") == "api_key_delete" for operation in pending):
            raise RelayAccountsError("The selected relay API resource is pending deletion")
        create = next((operation for operation in pending if operation.get("kind") == "api_key_create"), None)
        if create is not None and create.get("state") == "staged":
            merged = dict(create.get("changes", {}))
            merged.update(changes)
            self._update_pending_operation(create, changes=merged)
        else:
            operation = next((operation for operation in pending if operation.get("kind") == kind and operation.get("state") == "staged"), None)
            if operation is None:
                operation = self._new_pending_operation(
                    kind=kind,
                    account=account,
                    resource_id=selected_id,
                    changes=changes,
                )
            else:
                merged = dict(operation.get("changes", {}))
                merged.update(changes)
                self._update_pending_operation(operation, changes=merged)
        self._replace_resource_preview(index, selected_id, changes)
        self._draft_staged = True
        return _public_account(self._accounts[index])

    def create_api_key(
        self,
        account_id: str,
        name: object = None,
        *,
        group_id: object = None,
        enabled: object = True,
        _allow_auto_grouping: bool = False,
    ) -> dict[str, Any]:
        index = self._index(account_id)
        account = self._accounts[index]
        if account.get("auto_grouping") is True and not _allow_auto_grouping:
            raise RelayAccountsError("Relay API keys are managed by automatic grouping")
        if not isinstance(enabled, bool):
            raise RelayAccountsError("Relay API key status is invalid")
        existing = account.get("resources", [])
        count = len(existing) if isinstance(existing, list) else 0
        key_name = self._api_key_name(name, fallback=f"API {count + 1}")
        selected_group = _group_id(group_id, required=False) if group_id is not None else ""
        if selected_group:
            groups = account.get("groups", [])
            if not isinstance(groups, list) or selected_group not in {
                group.get("id") for group in groups if isinstance(group, Mapping)
            }:
                raise RelayAccountsError("Relay API group is unavailable")
        temporary_id = f"pending-{uuid.uuid4().hex}"
        changes: dict[str, Any] = {"name": key_name, "enabled": enabled}
        if selected_group:
            changes["group_id"] = selected_group
        self._new_pending_operation(
            kind="api_key_create",
            account=account,
            resource_id=temporary_id,
            changes=changes,
            known_resource_ids=[
                str(resource.get("id", ""))
                for resource in existing
                if isinstance(resource, Mapping)
            ],
        )
        group_name = selected_group
        if selected_group:
            group = next(
                (item for item in account.get("groups", []) if isinstance(item, Mapping) and item.get("id") == selected_group),
                None,
            )
            if isinstance(group, Mapping):
                group_name = str(group.get("name", selected_group))
        updated = copy.deepcopy(account)
        updated["resources"] = [
            *[dict(item) for item in existing if isinstance(item, Mapping)],
            _safe_resource(
                {
                    "id": temporary_id,
                    "name": key_name,
                    "api_base": f"{_relay_api_base(account['origin']).rstrip('/')}/v1",
                    "enabled": enabled,
                    "models": [],
                    "group_id": selected_group,
                    "group_name": group_name,
                }
            ),
        ]
        self._accounts[index] = _private_account(updated)
        self._draft_staged = True
        return _public_account(self._accounts[index])

    def update_api_key(
        self,
        account_id: str,
        resource_id: object,
        name: object,
        *,
        _allow_auto_grouping: bool = False,
    ) -> dict[str, Any]:
        return self._stage_resource_change(
            account_id,
            resource_id,
            kind="api_key_update",
            changes={"name": self._api_key_name(name)},
            _allow_auto_grouping=_allow_auto_grouping,
        )

    def set_api_key_group(
        self,
        account_id: str,
        resource_id: object,
        group_id: object,
        *,
        _allow_auto_grouping: bool = False,
    ) -> dict[str, Any]:
        index = self._index(account_id)
        account = self._accounts[index]
        if account.get("auto_grouping") is True and not _allow_auto_grouping:
            raise RelayAccountsError("Relay API keys are managed by automatic grouping")
        selected_group = _group_id(group_id, required=account["type"] == "sub2api")
        groups = account.get("groups", [])
        if not isinstance(groups, list) or selected_group not in {
            group.get("id") for group in groups if isinstance(group, Mapping)
        }:
            raise RelayAccountsError("Relay API group is unavailable")
        return self._stage_resource_change(
            account_id,
            resource_id,
            kind="api_key_set_group",
            changes={"group_id": selected_group},
            _allow_auto_grouping=_allow_auto_grouping,
        )

    def set_api_key_enabled(
        self,
        account_id: str,
        resource_id: object,
        enabled: object,
        *,
        _allow_auto_grouping: bool = False,
    ) -> dict[str, Any]:
        if not isinstance(enabled, bool):
            raise RelayAccountsError("Relay API key status is invalid")
        index = self._index(account_id)
        account = self._accounts[index]
        if account.get("auto_grouping") is True and not _allow_auto_grouping:
            raise RelayAccountsError("Relay API keys are managed by automatic grouping")
        resource = self._selected_resource(account, resource_id)
        group_id = str(resource.get("group_id", "")).strip()
        if enabled and group_id:
            groups = account.get("groups", [])
            if not isinstance(groups, list) or not any(
                isinstance(group, Mapping) and str(group.get("id", "")) == group_id
                for group in groups
            ):
                raise RelayAccountsError("Relay API group is unavailable")
        return self._stage_resource_change(
            account_id,
            resource_id,
            kind="api_key_set_enabled",
            changes={"enabled": enabled},
            _allow_auto_grouping=_allow_auto_grouping,
        )

    def align_auto_grouping(self, account_id: str) -> dict[str, Any]:
        """Stage one enabled, group-named key for every current relay group.

        Existing keys are preferred over newly-created keys.  When a group
        already has multiple keys, the first key in the relay's stable list is
        retained and every later key is staged for deletion. Keys that still
        reference a group removed from the current group list are also staged
        for deletion. Keys without a current group are not useful to the
        automatic one-key-per-group layout either, so they are staged for
        deletion at the same time.

        A group whose key is gone — the station renamed the group, so the key
        still names the group it used to be in — is filled by *re-homing* an
        orphan rather than by deleting the orphan and creating a replacement.
        The two are the same layout and not the same key: the resource id is the
        identity a provider slot binds, so deleting the key a slot holds and
        creating a fresh one leaves that slot pointing at a key the station no
        longer serves.  The route then reads as a dangling key while its group's
        multiplier never arrives, and the credential the station issued for that
        group is thrown away for a new one.  An orphan is therefore preferred
        over a create, and the one whose own name already reads as the group's
        name goes first: that is the key the rename happened to.

        An account with no current group list has no layout to align to: every
        key would look ungrouped and be staged for deletion, so alignment waits
        for a resource refresh that reports groups instead.
        """

        # One pass reports the keys it retires in *this* call and nothing else.
        # The dispatcher reads ``_last_alignment_dependencies`` to release the
        # linked provider slots a retirement strands, so a pass that retires
        # nothing (an early return, or a second pass whose keys are already
        # staged for deletion) must not hand over the previous pass's list: the
        # state it described has already been released, and nothing about this
        # pass is being asked for.
        self._last_alignment_dependencies = {}
        index = self._index(account_id)
        account = self._accounts[index]
        if account.get("auto_grouping") is not True:
            return _public_account(account)
        groups = [
            group for group in account.get("groups", [])
            if isinstance(group, Mapping) and str(group.get("id", ""))
        ]
        if not groups:
            return _public_account(account)
        resources = [
            resource for resource in account.get("resources", [])
            if isinstance(resource, Mapping)
        ]
        before_resources = tuple(
            (
                str(resource.get("id", "")),
                str(resource.get("name", "")),
                str(resource.get("group_id", "")),
                resource.get("enabled") is True,
            )
            for resource in resources
        )
        before_operations = tuple(
            (
                str(operation.get("id", "")),
                str(operation.get("kind", "")),
                str(operation.get("resource_id", "")),
                tuple(sorted((str(key), repr(value)) for key, value in dict(operation.get("changes", {})).items())),
            )
            for operation in self._pending_operations
        )
        valid_group_ids = {str(group.get("id", "")) for group in groups}
        account_operations = [
            operation for operation in self._pending_operations
            if operation.get("account_id") == account.get("id")
            and operation.get("state") != "completed"
        ]
        pending_by_resource: dict[str, list[dict[str, Any]]] = {}
        for operation in account_operations:
            for resource_id in {
                str(operation.get("resource_id", "")),
                str(operation.get("remote_resource_id", "")),
            } - {""}:
                pending_by_resource.setdefault(resource_id, []).append(operation)
        pending_delete_ids = {
            resource_id
            for resource_id, operations in pending_by_resource.items()
            if any(operation.get("kind") == "api_key_delete" for operation in operations)
        }
        resources_by_group: dict[str, list[Mapping[str, Any]]] = {}
        for resource in resources:
            group_id = str(resource.get("group_id", ""))
            if group_id:
                resources_by_group.setdefault(group_id, []).append(resource)
        # A group whose only key is staged for retirement is not an empty
        # group.  The refresh hides that key from the pane, so alignment no
        # longer sees a resource naming the group — and used to mint a
        # replacement for a group that was just retired.  One cleanup pass then
        # left two keys for the same group (the one being deleted and its
        # replacement), and the next pass retired one of those, which created a
        # third.  The retirement itself records the group it frees, so wait for
        # Apply instead of inventing work beside it.
        retiring_group_ids = {
            str(operation.get("changes", {}).get("group_id", ""))
            for operation in account_operations
            if operation.get("kind") == "api_key_delete"
        } - {""}
        # A group whose key this layout already staged a create for is not an
        # empty group either.  That create is not a remote row yet, so no
        # refresh can report it, and every pass that ran before its Apply
        # therefore read the group as still unowned and minted *another* key for
        # it.  Measured on ai.api-server.cc (2026-12-10), one sign-in with
        # 自动分组 on left sixty-one journal rows for twenty-four groups: fourteen
        # groups had four pending creates each, because the alignment interval
        # and every refresh re-ran against a station whose creates had not been
        # applied yet.  The pending create is the whole of the work this pass
        # would add, so wait for Apply exactly as a retirement already makes it
        # wait.
        staged_create_group_ids = {
            str(operation.get("changes", {}).get("group_id", ""))
            for operation in account_operations
            if operation.get("kind") == "api_key_create"
        } - {""}
        # Every remote deletion this pass stages, with the policy that governs
        # it.  A retirement is not one call site: a group's duplicates are
        # retired inside the layout loop, and the keys no group adopted are
        # retired afterwards.  Reporting only the second set left the first
        # set's provider slots and routes behind — the group kept a key while
        # the slot the user had imported for the duplicate stayed in the
        # document, answering with the credential the station had just revoked.
        # Only a staged remote delete can strand a slot: a pending create this
        # pass drops never reached the station, so nothing could have bound it.
        retired: list[dict[str, str]] = []

        def retire(resource_id: str) -> None:
            if not resource_id:
                return
            self.delete_api_key(
                account_id,
                resource_id,
                dependency_policy="delete_models",
                _allow_auto_grouping=True,
            )
            if not any(
                operation.get("kind") == "api_key_delete"
                and operation.get("state") == "staged"
                for operation in self._pending_for_resource(str(account["id"]), resource_id)
            ):
                return
            retired.append(
                {
                    "station_id": str(account.get("station_id", "")),
                    "account_id": str(account.get("id", "")),
                    "resource_id": resource_id,
                }
            )

        # Every key whose group the station no longer offers.  These are the
        # candidates a group with no key of its own is filled from, and only
        # what is left over afterwards is retired.
        orphans = [
            resource for resource in resources
            if str(resource.get("id", ""))
            and str(resource.get("group_id", "")) not in valid_group_ids
            and str(resource.get("id", "")) not in pending_delete_ids
        ]
        orphan_order = {str(orphan.get("id", "")): position for position, orphan in enumerate(orphans)}
        orphans_by_name: dict[str, list[Mapping[str, Any]]] = {}
        for orphan in orphans:
            name = str(orphan.get("name", "")).strip().casefold()
            if name:
                orphans_by_name.setdefault(name, []).append(orphan)
        adopted_orphan_ids: set[str] = set()

        def matching_orphan(group_name: str) -> Mapping[str, Any] | None:
            target = group_name.strip().casefold()
            if not target:
                return None
            selected: Mapping[str, Any] | None = None
            selected_order = len(orphans)
            for end in range(1, len(target) + 1):
                candidates = orphans_by_name.get(target[:end], ())
                orphan = next(
                    (item for item in candidates if str(item.get("id", "")) not in adopted_orphan_ids),
                    None,
                )
                if orphan is None:
                    continue
                order = orphan_order[str(orphan.get("id", ""))]
                if order < selected_order:
                    selected = orphan
                    selected_order = order
            return selected

        for group in groups:
            group_id = str(group.get("id", ""))
            group_name = _resource_name(group.get("name"), group_id)
            matching = resources_by_group.get(group_id, [])
            if not matching:
                if group_id in retiring_group_ids or group_id in staged_create_group_ids:
                    # The group's key is on its way out, or one this pass already
                    # staged is on its way in.  Filling the group now would put a
                    # second key beside it.
                    continue
                # Re-home an orphan before minting a key: the orphan already
                # holds the credential this group's routes were answered with,
                # and its resource id is what a provider slot binds.
                adopted = matching_orphan(group_name)
                if adopted is None:
                    self.create_api_key(
                        account_id,
                        group_name,
                        group_id=group_id,
                        enabled=True,
                        _allow_auto_grouping=True,
                    )
                    continue
                adopted_orphan_ids.add(str(adopted.get("id", "")))
                matching = [adopted]
                resource_id = str(adopted.get("id", ""))
                self.set_api_key_group(
                    account_id,
                    resource_id,
                    group_id,
                    _allow_auto_grouping=True,
                )
                self.update_api_key(
                    account_id,
                    resource_id,
                    group_name,
                    _allow_auto_grouping=True,
                )
                if adopted.get("enabled") is not True:
                    self.set_api_key_enabled(
                        account_id,
                        resource_id,
                        True,
                        _allow_auto_grouping=True,
                    )
                continue
            pending_deletes = {
                str(resource.get("id", ""))
                for resource in matching
                if str(resource.get("id", "")) in pending_delete_ids
            }
            available = [
                resource for resource in matching
                if str(resource.get("id", "")) not in pending_deletes
            ]
            if not available:
                # A previous alignment may already have submitted every
                # duplicate for deletion.  Wait for Apply/reconciliation
                # before creating a replacement key for this group.
                continue
            primary = available[0]
            for duplicate in available[1:]:
                duplicate_id = str(duplicate.get("id", ""))
                if duplicate_id:
                    retire(duplicate_id)
            resource_id = str(primary.get("id", ""))
            if str(primary.get("name", "")) != group_name:
                self.update_api_key(
                    account_id,
                    resource_id,
                    group_name,
                    _allow_auto_grouping=True,
                )
            if primary.get("enabled") is not True:
                self.set_api_key_enabled(
                    account_id,
                    resource_id,
                    True,
                    _allow_auto_grouping=True,
                )
        # Whatever no group adopted is retired: a key filed under a group the
        # station no longer offers is not part of a one-key-per-group layout, and
        # leaving it would put a row in the pane that no group can explain.
        # The account records each resource with the dependency policy that
        # governs it, and the coordinator applies that policy to the linked
        # provider slot and its routes before the station call.
        for orphan in orphans:
            resource_id = str(orphan.get("id", ""))
            if resource_id not in adopted_orphan_ids:
                retire(resource_id)
        # A pass that retires nothing reports nothing: the dispatcher hands these
        # rows straight to the provider dependency policy, so an empty list is
        # only a slower way of saying the same thing.
        self._last_alignment_dependencies = (
            {
                "kind": "api_key_auto_group_align",
                "account_id": str(account.get("id", "")),
                "station_id": str(account.get("station_id", "")),
                "dependency_policy": "delete_models",
                "resources": retired,
            }
            if retired
            else {}
        )
        self._accounts[index]["auto_grouping"] = True
        self._accounts[index] = _private_account(self._accounts[index])
        after_resources = tuple(
            (
                str(resource.get("id", "")),
                str(resource.get("name", "")),
                str(resource.get("group_id", "")),
                resource.get("enabled") is True,
            )
            for resource in self._accounts[index].get("resources", [])
            if isinstance(resource, Mapping)
        )
        after_operations = tuple(
            (
                str(operation.get("id", "")),
                str(operation.get("kind", "")),
                str(operation.get("resource_id", "")),
                tuple(sorted((str(key), repr(value)) for key, value in dict(operation.get("changes", {})).items())),
            )
            for operation in self._pending_operations
        )
        if before_resources != after_resources or before_operations != after_operations:
            self._draft_staged = True
        return _public_account(self._accounts[index])

    def _operations_of(self, account_id: str) -> list[dict[str, Any]]:
        """The journal rows this account staged, in their journal order."""

        return [
            operation
            for operation in self._pending_operations
            if operation.get("account_id") == account_id
        ]

    def _restore_auto_grouping_draft(self, account_id: str) -> dict[str, Any] | None:
        baseline = self._auto_grouping_draft_baselines.pop(account_id, None)
        if baseline is None:
            return None
        index = self._index(account_id)
        restored = copy.deepcopy(self._accounts[index])
        restored["resources"] = copy.deepcopy(baseline["resources"])
        restored["groups"] = copy.deepcopy(baseline["groups"])
        restored["auto_grouping"] = baseline["auto_grouping"] is True
        self._accounts[index] = _private_account(restored)
        # Revert this account's rows to the snapshot and leave every other
        # account's staged work where it is.
        self._pending_operations = [
            operation
            for operation in self._pending_operations
            if operation.get("account_id") != account_id
        ] + copy.deepcopy(baseline["pending_operations"])
        self._persist_journal()
        self._draft_staged = bool(baseline["draft_staged"]) or bool(self._pending_operations)
        return _public_account(self._accounts[index])

    def set_auto_grouping(self, account_id: str, enabled: object) -> dict[str, Any]:
        if not isinstance(enabled, bool):
            raise RelayAccountsError("Relay automatic grouping setting is invalid")
        index = self._index(account_id)
        account = self._accounts[index]
        canonical_account_id = str(account["id"])
        # A toggle-off restores the draft this switch staged, so a retirement
        # from an earlier pass is not this call's answer either.  Every entry
        # point that can run alignment reports only what it just retired.
        self._last_alignment_dependencies = {}
        if not enabled:
            restored = self._restore_auto_grouping_draft(canonical_account_id)
            if restored is not None:
                return restored
        if enabled and not account.get("auto_grouping"):
            self._auto_grouping_draft_baselines.setdefault(
                canonical_account_id,
                {
                    "resources": copy.deepcopy(account.get("resources", [])),
                    "groups": copy.deepcopy(account.get("groups", [])),
                    "auto_grouping": account.get("auto_grouping") is True,
                    # Only this account's journal rows.  The list is
                    # store-wide, and another account's edits staged after
                    # this switch was turned on are not this switch's to
                    # revert: restoring the whole list dropped them without a
                    # word.
                    "pending_operations": copy.deepcopy(
                        self._operations_of(canonical_account_id)
                    ),
                    "draft_staged": self._draft_staged,
                },
            )
        account = copy.deepcopy(account)
        account["auto_grouping"] = enabled
        self._accounts[index] = _private_account(account)
        self._draft_staged = True
        if enabled:
            return self.align_auto_grouping(account_id)
        return _public_account(self._accounts[index])

    def delete_api_key(
        self,
        account_id: str,
        resource_id: object,
        *,
        dependency_policy: object = "delete_models",
        _allow_auto_grouping: bool = False,
    ) -> dict[str, Any]:
        index = self._index(account_id)
        account = self._accounts[index]
        if account.get("auto_grouping") is True and not _allow_auto_grouping:
            raise RelayAccountsError("Relay API keys are managed by automatic grouping")
        selected_id = _resource_id(resource_id)
        self._selected_resource(account, selected_id)
        policy = _dependency_policy(dependency_policy, default="delete_models")
        pending = self._pending_for_resource(account["id"], selected_id)
        create = next((operation for operation in pending if operation.get("kind") == "api_key_create"), None)
        if create is not None and create.get("state") == "staged":
            self._pending_operations = [operation for operation in self._pending_operations if operation is not create]
            updated = copy.deepcopy(account)
            updated["resources"] = [
                item for item in updated.get("resources", []) if item.get("id") != selected_id
            ]
            self._accounts[index] = _private_account(updated)
            self._draft_staged = True
            return _public_account(self._accounts[index])
        deleting = next((operation for operation in pending if operation.get("kind") == "api_key_delete"), None)
        if deleting is not None:
            if deleting.get("state") != "staged":
                raise RelayAccountsError("The selected relay API resource is already being deleted")
            self._update_pending_operation(deleting, dependency_policy=policy)
        else:
            self._pending_operations = [
                operation
                for operation in self._pending_operations
                if not (
                    operation.get("account_id") == account["id"]
                    and operation.get("resource_id") == selected_id
                    and operation.get("state") == "staged"
                )
            ]
            self._new_pending_operation(
                kind="api_key_delete",
                account=account,
                resource_id=selected_id,
                changes={"group_id": str(self._selected_resource(account, selected_id).get("group_id", ""))},
                dependency_policy=policy,
            )
        self._draft_staged = True
        return _public_account(self._accounts[index])

    def detach_api_key(self, account_id: str, resource_id: object) -> dict[str, Any]:
        index = self._index(account_id)
        account = self._accounts[index]
        if account.get("auto_grouping") is True:
            raise RelayAccountsError("Relay API keys are managed by automatic grouping")
        selected_id = _resource_id(resource_id)
        self._selected_resource(account, selected_id)
        pending = self._pending_for_resource(account["id"], selected_id)
        deleting = next((operation for operation in pending if operation.get("kind") == "api_key_delete"), None)
        if deleting is None:
            return _public_account(self._accounts[index])
        if deleting.get("state") != "staged":
            raise RelayAccountsError("The remote relay API key deletion has already started")
        self._pending_operations = [operation for operation in self._pending_operations if operation is not deleting]
        self._draft_staged = True
        return _public_account(self._accounts[index])

    def _selected_resource(self, account: Mapping[str, Any], resource_id: object) -> dict[str, Any]:
        selected = _resource_id(resource_id)
        resources = account.get("resources", [])
        if not isinstance(resources, list):
            raise RelayAccountsError("Relay API resources are unavailable")
        resource = next((item for item in resources if isinstance(item, Mapping) and item.get("id") == selected), None)
        if not isinstance(resource, Mapping):
            raise RelayAccountsError("The selected relay API resource is unavailable")
        return dict(resource)

    def _read_key(
        self,
        account: Mapping[str, Any],
        resource: Mapping[str, Any],
        *,
        fresh: bool = False,
    ) -> str:
        """Read one station API key value, renewing an aged-out session once.

        This is the read a provider-key materialization depends on, and it is
        authenticated by the same dashboard session as the rest of the station
        API: a session that expired since the last refresh must mint a new one
        here rather than report the key as unavailable.

        ``fresh`` is the caller that is about to *use* the value to materialize a
        binding.  This process's cache answers "the key existed when it was last
        read", which is not the same fact: a station that dropped the key since
        then would keep a dead route linked.  One read of the account's key page
        (sub2api) or of the token itself (New API) is that fact, and it is the
        only one this caller needs — never the account-wide refresh that also
        lists every other key's catalog.

        A station that cannot be asked — a session that lapsed and a password
        the station has stopped accepting, a timeout, a connection this host
        cannot make — is not an answer about the key.  The value this app read
        the last time is then the credential the account has, and it is
        returned instead of refusing: the alternative is every route that was
        working turning into an upstream rejection because a cookie aged out.
        The one exception is the station *answering* that the key is gone
        (``RelayResourceRemoved``), which is a statement about the key and must
        never be papered over with the value it used to have.
        """

        account_id = str(account.get("id", ""))
        try:
            return self._with_renewed_session(
                account_id,
                lambda: self._read_key_once(self._accounts[self._index(account_id)], resource, fresh=fresh),
            )
        except _RelayReadSuperseded:
            raise
        except RelayResourceRemoved:
            # The station answered about the key itself, so the value this app
            # still holds is the residue of a credential nobody can revoke.
            # Forget it: no later read may answer with it.
            self._forget_resource_key(account_id, resource.get("id"))
            raise
        except Exception:
            stored = self._stored_resource_key(account, resource)
            if stored:
                return stored
            raise

    @staticmethod
    def _stored_resource_key(account: Mapping[str, Any], resource: Mapping[str, Any]) -> str:
        """The value this app last read for one key, or ""."""

        stored = account.get("resource_keys")
        if isinstance(stored, Mapping):
            value = stored.get(_resource_id(resource.get("id")))
            if isinstance(value, str) and value.strip():
                return value.strip()
        return ""

    def _forget_resource_key(self, account_id: object, resource_id: object) -> None:
        """Drop one key this app held, from memory and from the document."""

        resolved = str(account_id)
        self._resource_secret_cache.pop(self._resource_cache_key(resolved, resource_id), None)
        try:
            index = self._index(resolved)
        except Exception:
            return
        current = copy.deepcopy(self._accounts[index])
        stored = dict(current.get("resource_keys") or {})
        if stored.pop(_resource_id(resource_id), None) is None:
            return
        current["resource_keys"] = stored
        self._accounts[index] = _private_account(current)
        self._persist()

    def _remember_resource_key(self, account: Mapping[str, Any], resource_id: object, value: str) -> str:
        """Keep one station key in this process and in the durable document.

        The account's key values are the credentials a provider slot and its
        routes materialize.  Keeping them beside the account is what lets a
        later read be answered while the station is signed out or unreachable,
        and what makes that answer survive a Core restart.
        """

        normalized = value.strip()
        if not normalized:
            return ""
        account_id = str(account.get("id", ""))
        resolved = _resource_id(resource_id)
        self._resource_secret_cache[self._resource_cache_key(account_id, resolved)] = normalized
        stored = account.get("resource_keys")
        keys = dict(stored) if isinstance(stored, Mapping) else {}
        if keys.get(resolved) == normalized:
            return normalized
        keys[resolved] = normalized
        # The mapping this read was given is written back by a refresh that is
        # still building the account, so it has to carry the value too: setting
        # only `self._accounts[index]` let the refresh's own copy of the
        # account -- built before this write -- replace it a moment later.
        if isinstance(account, dict):
            account["resource_keys"] = keys
        try:
            index = self._index(account_id)
        except RelayAccountsError:
            # An account this document does not carry yet (a login being built):
            # the mapping the caller holds is the only place it can live.
            return normalized
        if self._accounts[index] is not account:
            current = copy.deepcopy(self._accounts[index])
            merged = dict(current.get("resource_keys") or {})
            merged[resolved] = normalized
            current["resource_keys"] = merged
            self._accounts[index] = _private_account(current)
        self._persist()
        return normalized

    def _read_key_once(
        self,
        account: Mapping[str, Any],
        resource: Mapping[str, Any],
        *,
        fresh: bool = False,
    ) -> str:
        cache_key = self._resource_cache_key(account["id"], resource["id"])
        cached = self._resource_secret_cache.get(cache_key)
        if not fresh and isinstance(cached, str) and cached:
            return cached
        account_id = account["id"]
        headers = self._headers(account)
        session = dict(self._session_secrets.get(account_id, {}))
        original = copy.deepcopy(account)

        def check_current() -> None:
            current = next((row for row in self._accounts if row["id"] == account_id), None)
            identity = ("origin", "station_id", "type", "username", "user_id", "password", "remember_password")
            if (current is None or any(current.get(key) != original.get(key) for key in identity)
                    or self._session_secrets.get(account_id, {}) != session):
                raise _RelayReadSuperseded()
            if (any(row.get("id") == resource["id"] for row in original.get("resources", []))
                    and not any(row.get("id") == resource["id"] for row in current.get("resources", []))):
                raise _RelayReadSuperseded()

        def read(request: Callable[[], object]) -> object:
            try:
                with self._io_gate():
                    return run_bounded_remote_read(
                        request,
                        timeout=MODEL_LIST_KEY_READ_WALL_TIMEOUT_SECONDS,
                    )
            except (RemoteReadCapacityExceeded, RemoteReadDeadlineExceeded):
                raise RelayTransportError() from None
            finally:
                # A rejection from an old session must not renew a replacement.
                check_current()

        if account["type"] == "sub2api":
            keys = _json_data(read(lambda: self._http.json(original["origin"], "/api/v1/keys?page=1&page_size=100", headers=headers)))
            if isinstance(keys, Mapping):
                keys = keys.get("items", [])
            if not isinstance(keys, Sequence) or isinstance(keys, (str, bytes, bytearray)):
                raise RelayAccountsError("Relay API key list is invalid")
            candidates = [item for item in keys if isinstance(item, Mapping)]
            # The list arrives whole, so the whole account is kept: the next
            # key the sheet reveals is a cache hit instead of a second round
            # trip to the station.
            self._cache_station_keys(account, candidates)
            # Resource IDs are derived from the upstream key ID. Prefer that
            # stable identifier over a display name: duplicate key names are
            # legal and must not reveal or import the wrong credential.  The
            # comparison derives the id the same way the resource list did, so
            # a station that names its keys with ``key_id`` answers here too.
            wanted_id = resource["id"].removeprefix("sub2api-")
            candidate = next(
                (
                    item
                    for index, item in enumerate(candidates)
                    if self._resource_label(item, index, prefix="sub2api")[0].removeprefix("sub2api-") == wanted_id
                ),
                None,
            )
            if candidate is None:
                # A resource whose stored id was derived from the station's label
                # (an older answer without key ids) is repaired by that label —
                # but only while exactly one key carries it.  Duplicate labels are
                # legal, and guessing between them hands this slot another key's
                # credential; that key then answers a route it does not belong to.
                wanted_name = resource["name"]
                named = [
                    item
                    for item in candidates
                    if _resource_name(item.get("name", item.get("label", item.get("id"))), "")
                    == wanted_name
                ]
                if len(named) == 1:
                    candidate = named[0]
            # No last-resort guess: a station whose only key carries neither the
            # stored id nor the stored label has lost the key this resource
            # names, and answering with some other key would materialize a
            # credential onto a slot that never held it.  The slot is reported
            # unavailable instead.
            key = candidate.get("key") if isinstance(candidate, Mapping) else None
            if not isinstance(key, str) or not key.strip():
                raise RelayResourceRemoved()
            return self._remember_resource_key(account, resource["id"], key)
        token_id_text = resource["id"].removeprefix("newapi-")
        try:
            token_id = int(token_id_text)
        except ValueError:
            raise RelayAccountsError("The selected relay API resource is unavailable")
        payload = read(lambda: self._newapi_key_payload(original, token_id, headers))
        key = payload.get("key") if isinstance(payload, Mapping) else None
        if not isinstance(key, str) or not key.strip():
            raise RelayAccountsError("Relay API key is unavailable")
        value = key.strip()
        value = value if value.startswith("sk-") else f"sk-{value}"
        return self._remember_resource_key(account, resource["id"], value)

    def _cache_station_keys(self, account: Mapping[str, Any], candidates: Sequence[Mapping[str, Any]]) -> None:
        """Keep every key one station answer carried, not only the requested one.

        A sub2api key list arrives whole while the group manager reveals one
        key at a time, so the rest of the answer is cached under the same
        resource ids the resource refresh derives.  One round trip therefore
        covers the account instead of one per key the user looks at.
        """

        for index, item in enumerate(candidates):
            value = item.get("key")
            if not isinstance(value, str) or not value.strip():
                continue
            resource_id, _ = self._resource_label(item, index, prefix="sub2api")
            self._remember_resource_key(account, resource_id, value)

    @staticmethod
    def _resource_multiplier(account: Mapping[str, Any], resource: Mapping[str, Any]) -> float | None:
        group_id = str(resource.get("group_id", ""))
        if not group_id:
            return None
        group = next(
            (
                item
                for item in account.get("groups", [])
                if isinstance(item, Mapping) and item.get("id") == group_id
            ),
            None,
        )
        return _group_multiplier(group.get("multiplier")) if isinstance(group, Mapping) else None

    def _relay_source(
        self,
        account: Mapping[str, Any],
        resource: Mapping[str, Any],
        *,
        include_key: bool = False,
        fresh_key: bool = False,
    ) -> dict[str, Any]:
        """Build one stable source descriptor; keys stay private by default."""

        source: dict[str, Any] = {
            "station_id": _station_id(account.get("station_id")),
            "account_id": _account_id(account.get("id")),
            "resource_id": _resource_id(resource.get("id")),
            "provider_name": f"relay-{_station_id(account.get('station_id'))}",
            "api_base": _api_base(resource.get("api_base")),
            "enabled": resource.get("enabled") is not False,
            # The name is the station's own last answer, never the preview of a
            # rename this Core has staged: a provider slot is named after the key
            # it binds, and the name a user is asking for is not yet a fact about
            # the station.  A rename that lands renames the slot with it.
            "name": self._station_key_name(account, resource),
            "api_key_name": self._station_key_name(account, resource),
            # The group the station last reported for this key, so a catalog
            # listing records which group's answer it is.
            "group_id": self._station_key_group(account, resource),
            "models": _model_names(resource.get("models", [])),
            "source_models": _model_names(resource.get("models", [])),
        }
        multiplier = self._resource_multiplier(account, resource)
        if multiplier is not None:
            source["multiplier"] = multiplier
        if include_key:
            source["api_key"] = self._read_key(account, resource, fresh=fresh_key)
        return source

    def binding_source(self, source: object) -> dict[str, Any]:
        """Resolve one existing relay resource to a secret-free stable source.

        Provider-key imports happen before Apply, so this deliberately reads
        only the persisted relay metadata.  Credentials and an up-to-date API
        base are resolved later by :meth:`binding_materials` during Apply.
        """

        if isinstance(source, Mapping) and isinstance(source.get("source"), Mapping):
            source = source["source"]
        if not isinstance(source, Mapping):
            raise RelayAccountsError("Relay binding source is invalid")
        station_id = _station_id(source.get("station_id"))
        account_id = _account_id(source.get("account_id"))
        resource_id = _resource_id(source.get("resource_id"))
        if resource_id.startswith("pending-"):
            raise RelayAccountsError("Apply the relay API key before importing it")
        account_result = self._operation_account(
            {"station_id": station_id, "account_id": account_id}
        )
        if account_result is None:
            raise RelayAccountsError("Relay account is unavailable")
        _, account = account_result
        try:
            resource = self._selected_resource(account, resource_id)
        except RelayAccountsError:
            # The account's key list is empty or unread (a sign-in replaced it,
            # or the station could not be asked).  The source being resolved
            # already names the key -- station, account and key id -- which is
            # what an import needs; the credential comes from the document at
            # Apply time.  Refusing here is what made 获取模型 answer "the relay
            # API key is unavailable" for a key this app still held.
            resource = self._source_resource_fallback(account, resource_id, source)
        if resource.get("enabled") is not True:
            raise RelayAccountsError("Enable the relay API key before importing it")
        return self._relay_source(account, resource)

    def key_catalog_account_headers(self, source: Mapping[str, Any]) -> dict[str, str]:
        """Resolve the account header for an explicit listing with this key."""

        resolved = self._operation_account(source)
        if resolved is None:
            raise RelayAccountsError("Relay account is unavailable")
        _, account = resolved
        return _station_account_headers(account["type"], account["user_id"])

    def selected_key_catalog(self, target: object) -> list[str] | None:
        account_id, resource_id = self._secret_target(target)
        account = self._accounts[self._index(account_id)]
        resource = self._selected_resource(account, resource_id)
        if not resource["enabled"]:
            return []
        if _catalog_confirmed_for_group(resource):
            return resource["models"]
        key = self._stored_resource_key(account, resource)
        if not key:
            # The key's own value has not been cached yet (a freshly created
            # key, or a Core that loaded the account list without its
            # secrets).  Resolve it the way 获取模型 does instead of answering
            # unavailable while the chooser can still list this key's models.
            try:
                key = self._read_key(account, resource)
            except RelayAccountsError:
                return None
            account = self._accounts[self._index(account_id)]
            resource = self._selected_resource(account, resource_id)
            if not key:
                return None
        source = {"station_id": account["station_id"], "account_id": account_id, "resource_id": resource_id,
                  "group_id": self._station_key_group(account, resource)}
        with self._io_gate():
            models = self._gateway_catalog(account, key)
        if models is None or not self.record_key_catalog(source, models):
            return None
        return models

    def record_key_catalog(self, source: object, models: object) -> bool:
        """Record one key's own model answer as the key's catalog.

        获取模型 asks a relay key's ``/v1/models`` directly, and that answer
        used to live only in the chooser: 分组管理 paints the catalog the last
        account refresh stored, so the same key showed one list in the sheet
        and another in the chooser until a refresh happened to re-read it.  A
        listing is the station answering for this very key, so it is also the
        fresher copy of what the sheet shows -- and, with a stamp, the
        confirmation that lets the next refresh reuse it instead of asking
        again.

        The source names the key by station, account and id; nothing is
        written when those no longer resolve to a row this account carries (a
        key deleted, or another account's source).  Returns whether the row was
        written at all; a stamp alone is an observation and does not move this
        domain's revision.
        """

        if not isinstance(source, Mapping):
            return False
        try:
            account_id = _account_id(source.get("account_id"))
            resource_id = _resource_id(source.get("resource_id"))
            station_id = _station_id(source.get("station_id"))
        except RelayAccountsError:
            return False
        source_group: str | None = None
        if "group_id" in source:
            try:
                source_group = _group_id(source.get("group_id"))
            except RelayAccountsError:
                return False
        names = _model_names(models)
        with self._io_gate():
            try:
                index = self._index(account_id)
            except RelayAccountsError:
                return False
            account = self._accounts[index]
            if account.get("station_id") != station_id:
                return False
            rows = account.get("resources")
            if not isinstance(rows, list):
                return False
            position = next(
                (
                    index
                    for index, item in enumerate(rows)
                    if isinstance(item, Mapping) and item.get("id") == resource_id
                ),
                None,
            )
            if position is None:
                return False
            row_group = _group_id(rows[position].get("group_id"))
            # A listing is the station's answer for the group the key has
            # there.  Writing it onto a row that a staged group move has
            # already repainted would pin the old group's catalog under the
            # new group id, with a fresh stamp that stops the Apply from
            # reading the new group at all.
            if source_group is not None and source_group != row_group:
                return False
            changed = _model_names(rows[position].get("models", [])) != names
            updated = copy.deepcopy(dict(rows[position]))
            updated["models"] = names
            updated["models_observed_at"] = _utc_now_iso()
            updated["models_group_id"] = row_group
            rows[position] = updated
            if account["resource_status"] == "ready":
                account["resource_error"] = _key_catalog_error(rows)
            self._accounts[index] = _private_account(account)
            self._persist()
            if changed:
                self.revision += 1
            return True

    @staticmethod
    def _source_resource_fallback(
        account: Mapping[str, Any],
        resource_id: str,
        source: Mapping[str, Any],
    ) -> dict[str, Any]:
        """A resource descriptor for a source the account can no longer list.

        Everything a binding reads from a resource -- its id, its address, the
        name the station last answered with -- is either in the source or on
        the account.  The station's own key list is what used to supply the
        rest, and a key this Core already holds does not need that list to be
        used: the address is the station the key was minted on.
        """

        name = source.get("api_key_name", source.get("name", ""))
        models = source.get("source_models", source.get("models", []))
        stated_base = source.get("api_base")
        api_base = ""
        if isinstance(stated_base, str) and stated_base.strip():
            api_base = _relay_api_base(stated_base)
        elif isinstance(account.get("origin"), str) and str(account.get("origin")).strip():
            api_base = _relay_api_base(account.get("origin"))
        return {
            "id": resource_id,
            "name": name if isinstance(name, str) else "",
            "api_base": api_base,
            "enabled": source.get("enabled") is not False,
            "models": list(models) if isinstance(models, (list, tuple)) else [],
        }

    def station_identities(self) -> list[dict[str, str]]:
        """Every station's id and origin, for a coordinator that resolves sites.

        The public snapshot carries accounts, resources and binding counts as
        well; a provider delete only needs to match an address to a station, so
        it reads this instead of paying for the rest.
        """

        return [
            {"id": str(station.get("id", "")), "origin": str(station.get("origin", ""))}
            for station in self._stations
        ]

    def stations_holding_a_login(self) -> list[str]:
        """The stations whose accounts were *observed* to be signed in or out.

        A sign-in -- a password typed, a station page completed -- is work a
        person did, and it is the only thing the key list, the balance and
        every provider slot on that station are read through.  Startup repair
        treats such a station as content rather than as the leftover of a
        dismissed window: the sweep cannot tell those apart, and guessing
        "leftover" once erased a station, its 23 keys and the provider bound to
        it.  The stamp is the evidence -- a claim with no observation behind it
        (`login_observed_at` empty) is a row, not a sign-in, and stays
        repairable.
        """

        return sorted(
            {
                str(account.get("station_id", "")).strip()
                for account in self._accounts
                if str(account.get("station_id", "")).strip()
                and str(account.get("login_observed_at", "")).strip()
            }
        )

    def provider_station_source(self, source: object) -> dict[str, str]:
        """Resolve the one non-secret station identity used by a provider."""

        if not isinstance(source, Mapping):
            raise RelayAccountsError("Relay station is unavailable")
        station_id = _station_id(source.get("station_id", source.get("id")))
        station = self._stations[self._station_index(station_id)]
        return {
            "station_id": station["id"],
            "name": station["name"],
            "api_base": _relay_api_base(station["origin"]),
        }

    @staticmethod
    def _binding_source_rows(sources: object | None) -> object:
        if isinstance(sources, Mapping):
            return sources.get("resources", sources.get("sources", []))
        return sources

    def refresh_binding_sources(self, sources: object | None = None) -> dict[str, Any]:
        """Refresh linked relay accounts before materializing dynamic bindings.

        This is an Apply-time read-only step. It deliberately reuses stable
        account/resource IDs and never guesses a replacement by display name.

        The catalog read is scoped to the resources ``sources`` names: an Apply
        resolves the keys its own edit touches, so reading every other key's
        gateway catalog is a request per key for an answer nobody here uses.
        The account-level pages (key list, groups, balance) are still one read,
        because they answer for the account as a whole.
        """

        raw_sources = self._binding_source_rows(sources)
        if raw_sources is None:
            raw_sources = [
                {"station_id": account.get("station_id"), "account_id": account.get("id")}
                for account in self._accounts
            ]
        if not isinstance(raw_sources, Sequence) or isinstance(raw_sources, (str, bytes, bytearray)):
            raise RelayAccountsError("Relay binding sources are invalid")
        account_ids: list[str] = []
        # The keys this read is *for*.  A dependency-only Apply names one key,
        # and reading the rest of the account's catalogs on its behalf is what
        # turned one new binding into one gateway request per key (19 of them on
        # a 19-key account) for keys no route of this Apply touches.
        resources_by_account: dict[str, set[str]] = {}
        issues: list[dict[str, str]] = []
        for raw in raw_sources:
            if not isinstance(raw, Mapping):
                raise RelayAccountsError("Relay binding sources are invalid")
            station_id = _station_id(raw.get("station_id"))
            account_id = _account_id(raw.get("account_id"))
            account_result = self._operation_account(
                {"station_id": station_id, "account_id": account_id}
            )
            if account_result is None:
                issues.append(self._apply_issue("account_unavailable", account_id=account_id))
                continue
            if account_id not in account_ids:
                account_ids.append(account_id)
            resource_id = raw.get("resource_id")
            if resource_id:
                resources_by_account.setdefault(account_id, set()).add(_resource_id(resource_id))
        refreshed = 0
        refreshed_resources: list[list[str]] = []
        for account_id in account_ids:
            only_resources = resources_by_account.get(account_id)
            try:
                # A binding is judged against what its key can call, so this
                # caller needs the catalogs the reconciliation skips -- of the
                # keys it names, and of no others.
                result = self._refresh_resources_for_apply(
                    account_id,
                    keys_only=False,
                    only_resources=only_resources,
                )
            except Exception:
                issues.append(self._apply_issue("refresh_failed", account_id=account_id))
                continue
            refreshed_resources.extend(
                [account_id, resource_id]
                for resource_id in sorted(self._fresh_catalogs.get(account_id, ()))
            )
            if result.get("resource_status") != "ready":
                issues.append(self._apply_issue("refresh_failed", account_id=account_id))
            else:
                refreshed += 1
        return {
            "refreshed_accounts": refreshed,
            "refreshed_resources": refreshed_resources,
            "issues": issues,
        }

    def _gateway_catalog(self, account: Mapping[str, Any], api_key: object) -> list[str] | None:
        """Return the model list one relay key can actually call.

        The key's own endpoint is the only catalog source. New API forks may
        also require the station user id alongside the key; without that header
        a valid key is refused and every newly grouped row appears empty.

        ``None`` means this read learned nothing (no credential, a rejected or
        dropped request), while ``[]`` is the gateway stating that this key can
        call nothing. Only an answer may empty a row, and a
        failure that silently became an empty list also used to be able to take
        a working catalog with it.
        """

        key = api_key.strip() if isinstance(api_key, str) else ""
        if not key:
            return None
        try:
            payload = self._http.json(
                _relay_api_base(account["origin"]),
                "/v1/models",
                headers={
                    "Authorization": f"Bearer {key}",
                    **_station_account_headers(account.get("type"), account.get("user_id")),
                },
            )
        except RelayRateLimitedError:
            raise
        except RelayAccountsError:
            # A failed key listing says nothing about which models it serves.
            return None
        return _answered_model_names(payload)

    def _gateway_catalogs(self, account: Mapping[str, Any], keys: Mapping[Any, str]) -> dict[Any, list[str]]:
        """Read one key at a time and stop immediately on a rate limit."""

        catalogs = {}
        for key_id, key in keys.items():
            catalog = self._gateway_catalog(account, key)
            if catalog is not None:
                catalogs[key_id] = catalog
        return catalogs

    def _cached_source_keys(self, raw_sources: Sequence[object]) -> dict[tuple[str, str], str]:
        """Snapshot the key values this Core already holds for these sources.

        A linked key that is already known locally is cached data, and model
        management is deliberately decoupled from relay sign-in: the only thing
        a binding needs from the relay is the key value itself.  Snapshotting
        here is what lets a station that cannot be read still materialize a key
        the app already holds, because the apply-time refresh clears the
        credential cache before it tries to read the station.
        """

        cached: dict[tuple[str, str], str] = {}
        for raw in raw_sources:
            if not isinstance(raw, Mapping):
                continue
            try:
                account_id = _account_id(raw.get("account_id"))
                resource_id = _resource_id(raw.get("resource_id"))
            except Exception:
                continue
            value = self._resource_secret_cache.get(
                self._resource_cache_key(account_id, resource_id)
            )
            if isinstance(value, str) and value:
                cached[(account_id, resource_id)] = value
        return cached

    def _source_key_issue(self, issue: Mapping[str, Any]) -> tuple[str, str]:
        """Read the account/resource one binding issue names, if it names one."""

        source = issue.get("source") if isinstance(issue.get("source"), Mapping) else {}
        account_id = str(issue.get("account_id", source.get("account_id", ""))).strip()
        resource_id = str(issue.get("resource_id", source.get("resource_id", ""))).strip()
        return account_id, resource_id

    def binding_materials(
        self,
        sources: object | None = None,
        *,
        refresh: bool = False,
        slot_credentials: object | None = None,
        catalogs: bool = True,
    ) -> dict[str, Any]:
        """Resolve private relay binding material for the Core Apply coordinator.

        A station read is a best-effort *improvement* here, never a
        precondition: the relay is consulted to learn a key, a catalog, or a
        multiplier it has not reported yet, while a key this Core already holds
        materializes from cached data even when the station cannot be read at
        all (no dashboard session, an expired one, or a station that is down).
        Model management therefore stays decoupled from relay sign-in — only the
        key value itself is shared, and it needs no sign-in to be used.

        A source ``slot_credentials`` covers resolves from the document, and the
        station is not asked about it: the credential is the only thing a
        binding needs from the relay, so the read could not change an answer
        already on disk.  That is what keeps an Apply off the station — an
        account refresh plus one gateway catalog per key is what an edit used to
        spend inside the store lock, once per linked key in the whole document.
        A source the slots do not cover still reads the station, because a key
        only it could reveal has to come from somewhere.  The same answer
        therefore serves a dependency-only Apply and a model edit.

        This method is intentionally *not* used by ``snapshot`` or generic
        actions. Its return value can contain ``api_key`` and must remain
        inside Core while it is passed straight to provider materialization.

        One failure is deliberately *not* softened by the fallback below.  When
        the account was read and does not list a requested source, the source is
        reported as ``resource_removed`` and the credential this Core holds is
        left unused: it is the residue of a key the station no longer serves, so
        reusing it would mark a dead route as linked and let every Apply about it
        report success while its requests fail upstream.  A station that could
        not be *read* stays deferred, exactly as before, because an answer
        nobody received is not evidence that a key is gone.

        ``catalogs`` is false for a caller that wants the credential alone (the
        listing 获取模型 asks for): that caller's own read *is* the catalog, so
        resolving one here would ask the same key twice.
        """

        raw_sources = self._binding_source_rows(sources)
        if raw_sources is None:
            raw_sources = [
                {
                    "station_id": account.get("station_id"),
                    "account_id": account.get("id"),
                    "resource_id": resource.get("id"),
                }
                for account in self._accounts
                for resource in account.get("resources", [])
                if isinstance(resource, Mapping)
            ]
        if not isinstance(raw_sources, Sequence) or isinstance(raw_sources, (str, bytes, bytearray)):
            raise RelayAccountsError("Relay binding sources are invalid")
        # Snapshot before the refresh: an apply-time station read clears the
        # credential cache, and that same read is what a station refusing the
        # session makes impossible.
        cached_keys = self._cached_source_keys(raw_sources)
        if isinstance(slot_credentials, Mapping):
            for raw_key, value in slot_credentials.items():
                if not isinstance(value, str) or not value:
                    continue
                try:
                    account_id, resource_id = raw_key
                except (TypeError, ValueError):
                    continue
                cached_keys.setdefault((str(account_id), str(resource_id)), value)
        # A local-only caller resolves entirely from what the *document* already
        # persists on its slots — not from this process's read cache, which may
        # hold a key whose slot has never been materialized.  That is only
        # possible when every source it needs is carried on a slot: a key only
        # the station could reveal still needs the station, so it takes the
        # ordinary path below rather than failing.  The distinction is what keeps
        # "add a model to a key I already have" a local edit while leaving an
        # import that has never been materialized able to reach the station.
        held_sources: set[tuple[str, str]] = set()
        if isinstance(slot_credentials, Mapping) and slot_credentials:
            for raw_key, value in slot_credentials.items():
                if not isinstance(value, str) or not value:
                    continue
                try:
                    account_id, resource_id = raw_key
                except (TypeError, ValueError):
                    continue
                held_sources.add((str(account_id), str(resource_id)))
        refresh_issues: list[dict[str, str]] = []
        # The keys this call's own station read already answered for.  Their
        # catalogs are in the account state below, so asking the gateway for the
        # same key again is the duplicate this set exists to skip.
        refreshed_sources: set[tuple[str, str]] = set()
        # A source the document already covers needs nothing from the station.
        # Asking anyway is what made an Apply a station transaction: the caller
        # resolves *every* linked key in the document, so one model edit — or
        # the shell's own debounced Apply after any relay edit — re-read the
        # whole account set, a dashboard refresh plus one gateway catalog per
        # key, all inside the store lock.  Only the sources the slots do not
        # cover are read; a key only the station could reveal still comes from
        # it, and a station that refuses one states its own outcome below.
        uncovered = [
            raw
            for raw in raw_sources
            if not (
                isinstance(raw, Mapping)
                and (
                    _account_id(raw.get("account_id")),
                    _resource_id(raw.get("resource_id")),
                )
                in held_sources
            )
        ]
        if refresh and uncovered:
            try:
                refresh_result = self.refresh_binding_sources(uncovered)
            except Exception:
                # A station that cannot be read is not a verdict about a key the
                # app already holds; each source below states its own outcome.
                refresh_result = {"issues": []}
            if isinstance(refresh_result, Mapping):
                raw_issues = refresh_result.get("issues")
                if isinstance(raw_issues, Sequence) and not isinstance(raw_issues, (str, bytes, bytearray)):
                    refresh_issues = [dict(item) for item in raw_issues if isinstance(item, Mapping)]
                raw_refreshed = refresh_result.get("refreshed_resources")
                if isinstance(raw_refreshed, Sequence) and not isinstance(raw_refreshed, (str, bytes, bytearray)):
                    for entry in raw_refreshed:
                        if not isinstance(entry, Sequence) or isinstance(entry, (str, bytes, bytearray)) or len(entry) != 2:
                            continue
                        refreshed_sources.add((str(entry[0]), str(entry[1])))
        # A source the station itself answered about: the account was read and
        # this key is not among its resources.  Derived from the account's own
        # resource list rather than from an issue code, because that list is
        # the fact — the read that produced it succeeded.
        unlisted_sources: set[tuple[str, str]] = set()
        for raw in raw_sources:
            if not isinstance(raw, Mapping):
                continue
            try:
                account_id = _account_id(raw.get("account_id"))
                resource_id = _resource_id(raw.get("resource_id"))
            except Exception:
                continue
            account_result = self._operation_account(
                {"station_id": raw.get("station_id"), "account_id": account_id}
            )
            if account_result is None:
                # No account to answer with, so nothing was read about this
                # source and its absence is not established either.
                continue
            _, read_account = account_result
            if read_account.get("resource_status") != "ready":
                # A read that did not succeed cannot tell "this key is gone"
                # apart from "the station was never reached".
                continue
            resources = read_account.get("resources")
            if not isinstance(resources, Sequence) or isinstance(resources, (str, bytes, bytearray)):
                continue
            if any(
                isinstance(item, Mapping) and item.get("id") == resource_id
                for item in resources
            ):
                continue
            unlisted_sources.add((account_id, resource_id))
        materials: list[dict[str, Any]] = []
        issues: list[dict[str, str]] = []
        # A source that resolved has nothing to report, whatever the station
        # read said: a refresh that could not be made is not a problem when the
        # data it would have refreshed was not needed.
        deferred_issues: dict[tuple[str, str], dict[str, str]] = {}
        for issue in refresh_issues:
            key = self._source_key_issue(issue)
            if any(key):
                deferred_issues[key] = issue
        resolved: set[tuple[str, str]] = set()
        for raw in raw_sources:
            if not isinstance(raw, Mapping):
                raise RelayAccountsError("Relay binding sources are invalid")
            station_id = _station_id(raw.get("station_id"))
            account_id = _account_id(raw.get("account_id"))
            resource_id = _resource_id(raw.get("resource_id"))
            account: Mapping[str, Any] | None = None
            try:
                _, account = self._operation_account(
                    {"station_id": station_id, "account_id": account_id}
                ) or (None, None)
                if account is None:
                    raise RelayAccountsError("Relay account is unavailable")
                resource = self._selected_resource(account, resource_id)
            except Exception:
                if (account_id, resource_id) in unlisted_sources:
                    # The station answered and does not serve this key.  That is
                    # a different fact from a selection that could not be made,
                    # and it has its own code because the two lead to opposite
                    # answers further out: the document's own value is a fine
                    # substitute for a key nobody could read about, and the
                    # residue of a key the station has dropped.  Naming it here
                    # is what refuses the write and marks the pane's row.
                    issues.append(
                        self._apply_issue(
                            "resource_removed",
                            account_id=account_id,
                            resource_id=resource_id,
                        )
                    )
                    continue
                # The account holds no key list to select from -- a sign-in
                # cleared it, or the station could not be read -- but this
                # Core may still hold the key itself (a slot persisted its
                # value, or an earlier read cached it).  That key is what
                # 获取模型 asks with: refusing here turned a credential this app
                # already had into "the relay API key is unavailable", so the
                # route could not be listed while signed out even though the
                # station's own gateway answers a key that needs no session.
                stored_key = cached_keys.get((account_id, resource_id)) if account is not None else None
                if account is None or not stored_key:
                    issues.append(self._apply_issue("resource_unavailable", account_id=account_id, resource_id=resource_id))
                    continue
                resource = self._source_resource_fallback(account, resource_id, raw)
                # The key this read would have fetched is the one already in
                # hand, so the station is not asked at all.
                held_sources.add((account_id, resource_id))
            if resource_id.startswith("pending-"):
                issues.append(self._apply_issue("created_resource_unresolved", account_id=account_id, resource_id=resource_id))
                continue
            # A source this Core already holds needs nothing from the station:
            # its credential is the document's own persisted data.  Only a
            # source the slots do not cover is read from the station.
            reads_allowed = (account_id, resource_id) not in held_sources
            # A source this call's own station read just answered for already
            # has its credential and catalog on the account; asking for either
            # again is the duplicate that made one Apply key cost two requests.
            just_read = (account_id, resource_id) in refreshed_sources
            try:
                if not reads_allowed:
                    raise RelayTransportError()
                material = self._relay_source(
                    account,
                    resource,
                    include_key=True,
                    fresh_key=not just_read,
                )
            except RelayResourceRemoved:
                # The station answered and this key is not on it; the value a
                # slot or a cache still holds is the residue of a key nobody can
                # revoke, so it must not resolve the binding.
                issues.append(
                    self._apply_issue(
                        "resource_removed",
                        account_id=account_id,
                        resource_id=resource_id,
                    )
                )
                continue
            except _RelayReadSuperseded:
                issues.append(self._apply_issue("resource_key_unavailable", account_id=account_id, resource_id=resource_id))
                continue
            except Exception:
                # The station could not hand over the key value.  A key this
                # Core already holds is that value: using it keeps a local
                # model edit independent of whether the station is signed in.
                stored = cached_keys.get((account_id, resource_id))
                if not stored:
                    issues.append(self._apply_issue("resource_key_unavailable", account_id=account_id, resource_id=resource_id))
                    continue
                material = self._relay_source(account, resource)
                material["api_key"] = stored
            # A key this round already answered for needs no second request.
            # A credential-only caller makes its own listing request.
            if catalogs and not just_read and reads_allowed:
                with self._io_gate():
                    catalog = self._gateway_catalog(account, material.get("api_key", ""))
            else:
                catalog = None
            material["catalog_authoritative"] = reads_allowed and catalogs and (
                catalog is not None or _catalog_confirmed_for_group(resource)
            )
            if catalog is not None:
                material["models"] = list(catalog)
                material["source_models"] = list(catalog)
                self.record_key_catalog(material, catalog)
            materials.append(material)
            resolved.add((account_id, resource_id))
            if material["enabled"] is not True:
                issues.append(self._apply_issue("resource_disabled", account_id=account_id, resource_id=resource_id))
        # Report the station read only where it left a source unresolved.  An
        # account-level failure (a station that could not be read at all) names
        # no resource, so it stays a row of its own and marks that account's
        # keys whole — but only while none of them resolved from cached data.
        for key, issue in deferred_issues.items():
            account_id, resource_id = key
            account_resolved = any(
                resolved_account == account_id for resolved_account, _ in resolved
            )
            if resource_id:
                if (account_id, resource_id) in resolved:
                    continue
            elif account_resolved:
                continue
            issues.append(issue)
        return {"resources": materials, "issues": issues}

    def resolve_bindings(self, sources: object | None = None) -> dict[str, Any]:
        """Alias retained for a coordinator that models this as resolution."""

        return self.binding_materials(sources)

    def import_resources(
        self,
        account_id: str,
        resource_ids: object,
        providers_domain: object,
        *,
        mode: object = "linked",
        import_mode: object | None = None,
    ) -> dict[str, Any]:
        """Stage selected resources as linked (default) or independent models."""

        prepared = self.prepare_resource_import(account_id, resource_ids, mode=import_mode if import_mode is not None else mode)
        return self.stage_resource_import(prepared, providers_domain)

    def prepare_resource_import(self, account_id: str, resource_ids: object, *, mode: object) -> dict[str, Any]:
        index = self._index(account_id)
        account = self._accounts[index]
        selected_mode = str(mode).strip().lower()
        if selected_mode not in {"linked", "independent"}:
            raise RelayAccountsError("Relay import mode is invalid")
        if not isinstance(resource_ids, Sequence) or isinstance(resource_ids, (str, bytes, bytearray)):
            raise RelayAccountsError("Select at least one relay API resource")
        requested = [_resource_id(value) for value in resource_ids]
        if not requested or len(set(requested)) != len(requested) or len(requested) > MAX_RESOURCES:
            raise RelayAccountsError("Select at least one relay API resource")
        selected = [self._selected_resource(account, value) for value in requested]
        if any(resource.get("enabled") is False for resource in selected):
            raise RelayAccountsError("Enable the selected relay API resource before importing")
        return {
            "account_id": account_id,
            "mode": selected_mode,
            "sources": [self._relay_source(account, resource) for resource in selected],
            "keys": [self._read_key(account, resource) for resource in selected] if selected_mode == "independent" else [],
        }

    def stage_resource_import(self, prepared: Mapping[str, Any], providers_domain: object) -> dict[str, Any]:
        account = self._accounts[self._index(prepared["account_id"])]
        sources = prepared["sources"]
        selected_mode = prepared["mode"]
        selected = [self._selected_resource(account, source["resource_id"]) for source in sources]
        if any(resource.get("enabled") is False for resource in selected) or [
            self._relay_source(account, resource) for resource in selected
        ] != sources:
            raise RelayAccountsError("Relay API resources changed during import")
        dispatch = getattr(providers_domain, "dispatch", None)
        snapshotter = getattr(providers_domain, "snapshot", None)
        if not callable(dispatch) or not callable(snapshotter):
            raise RelayAccountsError("Provider/model settings are unavailable")
        if selected_mode == "linked":
            stage_linked = getattr(providers_domain, "stage_relay_import", None)
            try:
                if callable(stage_linked):
                    snapshot = stage_linked(sources, import_mode="linked")
                else:
                    snapshot = dispatch("relay.import", {"sources": sources, "import_mode": "linked"})
            except Exception as exc:
                raise RelayAccountsError("Provider/model import could not be staged") from exc
            imported_models = sum(len(source["models"]) for source in sources)
            self.revision += 1
            return {
                "imported": True,
                "import_mode": "linked",
                "account_id": account["id"],
                "station_id": account["station_id"],
                "resource_count": len(selected),
                "provider_id": sources[0]["provider_name"] if sources else "",
                "model_count": imported_models,
                "sources": sources,
                "providers": snapshot,
            }

        exporter = getattr(providers_domain, "export", None)
        if not callable(exporter):
            raise RelayAccountsError("Provider/model settings are unavailable")
        private = exporter(include_sensitive=True)
        providers = private.get("providers", []) if isinstance(private, Mapping) else []
        if not isinstance(providers, list):
            raise RelayAccountsError("Provider/model settings are unavailable")
        provider_id = f"relay-{account['id'][:12]}"
        existing = next((item for item in providers if isinstance(item, Mapping) and str(item.get("name", "")) == provider_id), None)
        provider = copy.deepcopy(dict(existing)) if isinstance(existing, Mapping) else {"name": provider_id, "api_keys": [], "models": []}
        provider["api_base"] = str(selected[0]["api_base"])
        api_keys = [dict(item) for item in provider.get("api_keys", []) if isinstance(item, Mapping)]
        models = [dict(item) for item in provider.get("models", []) if isinstance(item, Mapping)]
        imported_models = 0
        selected_names = [str(resource.get("name", "")) for resource in selected]
        for resource, key in zip(selected, prepared["keys"], strict=True):
            key_name = _resource_name(resource["name"], "default")
            if selected_names.count(key_name) > 1:
                key_name = _resource_name(
                    f"{key_name} ({str(resource['id']).rsplit('-', 1)[-1]})",
                    key_name,
                )
            api_keys = [item for item in api_keys if str(item.get("name", "")) != key_name]
            api_keys.append({"name": key_name, "value": key})
            models = [item for item in models if str(item.get("api_key_name", "")) != key_name]
            for model in resource["models"]:
                # Independent mode writes the rows itself, so it states the one
                # spelling an import files (``public_names.imported_public_name``)
                # beside the station's own id.  The linked path reaches the same
                # rule through ``stage_relay_import``; a roster spelled in title
                # case must not become the name a client has to match case for.
                models.append(
                    {
                        "model_name": imported_public_name(model),
                        "litellm_model": f"openai/{model}",
                        "provider": provider_id,
                        "api_base": resource["api_base"],
                        "api_key_name": key_name,
                        "api_key": key,
                        "enabled": True,
                        "model_enabled": True,
                        "order": 0,
                        "deployment_id": uuid.uuid4().hex[:8],
                        "upstream_url_surface": "openai/responses",
                    }
                )
                imported_models += 1
        provider["api_keys"] = api_keys
        provider["api_key"] = api_keys[0]["value"] if api_keys else ""
        provider["models"] = models
        try:
            current = snapshotter()
            current_providers = current.get("providers", []) if isinstance(current, Mapping) else []
            exists = any(isinstance(item, Mapping) and provider_id in {str(item.get("id", "")), str(item.get("name", ""))} for item in current_providers)
            snapshot = dispatch("provider.patch" if exists else "provider.add", {"provider_id": provider_id, "changes": provider} if exists else {"provider": provider})
        except Exception as exc:
            raise RelayAccountsError("Provider/model import could not be staged") from exc
        self.revision += 1
        return {
            "imported": True,
            "import_mode": "independent",
            "account_id": account["id"],
            "station_id": account["station_id"],
            "resource_count": len(selected),
            "provider_id": provider_id,
            "model_count": imported_models,
            "sources": sources,
            "providers": snapshot,
        }

__all__ = [
    "ACCOUNT_TYPES",
    "DETECTION_RESPONSE_BYTES",
    "DETECTION_TIMEOUT_SECONDS",
    "DOMAIN_NAME",
    "MAX_STATIONS",
    "RelayAccountsDomain",
    "RelayAccountsError",
    "RelayHTTPClient",
]
