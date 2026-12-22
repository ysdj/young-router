"""Providers and models staged settings domain."""

from __future__ import annotations

import copy
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import socket
import ssl
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Mapping, Sequence
from typing import Any
from urllib.parse import urlsplit

from ...config.schema import (
    LITELLM_ADAPTER_PREFIXES,
    MENU_PROVIDER_AUTH_KEY,
    MENU_PROVIDER_CHANNEL_KEY,
    MENU_PROVIDER_SOURCE_KEY,
    MENU_RELAY_KEYS_KEY,
    MENU_RELAY_KEYS_VERSION,
    MODEL_CONCURRENCY_KEY,
    MODEL_CONCURRENCY_MAX,
    MODEL_NOTE_MAX_CHARS,
    MODEL_ORDER_MODES,
    PUBLIC_MODEL_CONTEXT_KEY,
    RESPONSES_COMPACTION_CAPABILITY_ALIASES,
    WEB_SEARCH_CAPABILITY_ALIASES,
    WEB_SEARCH_CAPABILITY_CONTAINERS,
    WEB_SEARCH_CAPABILITY_LISTS,
    _menu_order,
    _positive_int,
    _provider_key_id,
    _provider_auth,
    _provider_channel,
    _provider_source,
    _relay_source,
    _stable_provider_key_id,
    default_upstream_protocol_mode,
    infer_upstream_fallback_surface,
)

from ...adapters import claude_bench as claude_bench_adapter
from ...adapters import llm_fingerprint as fingerprint_adapter
from ...adapters import modelprint as modelprint_adapter
from ...adapters import our_free_model as our_free_model_module
from ...adapters import workbuddy as workbuddy_module
from ... import adapters as managed_adapters
from ...browser_identity import browser_request_headers
from ...public_names import display_upstream_model, import_name_case, imported_public_name, public_name_key
from ...values import explicit_bool
from ...values import int_or_none as _int_or_none
from ...api_base import api_base_for_surface, infer_api_surface, isolated_http_opener, normalize_configured_api_base, service_root
from ...generic_tasks import (
    DOCUMENTED_TASK_MODES,
    documentation_url,
    documented_task_models,
    is_missing_task,
    tasks_url,
)
from ..entity_ops import EntityOp, index_entities
from .. import account_credits
from ..codex_persistent import (
    CODEX_PERSISTENT_TURN_BUDGET,
    SUPPORTS_CODEX_PERSISTENT_MODE,
    codex_persistent_declaration,
)
from ..oplog import note
from ..security import (
    REDACT_TEXT,
    redact,
    safe_error_message,
    safe_exception_message,
)
from ._shared import (
    DomainError,
    RemoteReadCapacityExceeded,
    RemoteReadDeadlineExceeded,
    _action_name,
    _copy_mapping,
    _default_provider_config_path,
    _direction_destination,
    _index,
    _mapping,
    _move,
    _runtime_root_for_config,
    _safe_problem,
    _selected_identifier,
    run_bounded_remote_read,
    runtime_setting_text,
    runtime_settings_path_for,
)


# The order every route of an imported roster starts on.  A catalog import
# brings peer routes, not a ranked list, so they all begin on the same slot and
# the picker's ordering is the user's to set.  A ranked default would encode the
# catalog's own enumeration into a routing decision nobody made.
IMPORTED_MODEL_ORDER = 0

# The managed account integrations this domain projects.  A module declares its
# auth kinds and the provider id each one serves; everything below that reasons
# about "an account whose own worker owns the credential" reads this list
# instead of naming a product.
_MANAGED_ACCOUNT_MODULES = (workbuddy_module,)

# The one field a managed lane's observation record carries that is not a fact
# a pane draws.  Every read restamps it, so comparing it would make each poll
# look like news and advance the shared revision for a row that did not change;
# the age the pane applies Core's window to is derived from it at projection
# time, so it stays accurate without being part of the compared value.
_MANAGED_OBSERVED_STAMP = "observed_at"

# Every action whose answer can move an account row a window draws.  The
# OpenAI login actions stage nothing; a managed lane's read stages nothing
# either, so Core learns whether either moved something through
# ``take_auth_observation_change`` rather than through the draft.
_ACCOUNT_OBSERVATION_ACTIONS = frozenset({
    "provider_auth_status",
    "service_provider_auth_status",
    "provider_auth_start",
    "service_provider_auth_start",
    "provider_auth_cancel",
    "provider_auth_logout",
    "service_provider_auth_cancel",
    "service_provider_auth_logout",
    # The desktop-app lanes: each read answers the account question and, on the
    # first one after a restart, is the only thing that ever observes it.
    "workbuddy_status",
    "workbuddy_models",
})

def _public_name_for_lane_id(model_id: str, name_case: object = "lower") -> str:
    """The public name an imported lane id starts on: the id, as an import files it.

    This used to strip the free lane's ``-free`` suffix, on the theory that the
    suffix states the lane rather than the model.  That reasoning does not hold
    for a roster whose ids are the upstream's *public* names: ``big-pickle`` and
    ``openrouter/free`` are the names clients call, and rewriting them invented
    a second spelling that no upstream document contains.  Renaming a model is
    the user's decision, made in the pane that lists them, so an import carries
    the id and files it under the spelling the import settled
    (``public_names.imported_public_name``); the upstream keeps its own.
    """

    return imported_public_name(model_id, name_case=name_case)


def _route_key_renamed(route_key: str, public_model: str) -> str:
    """A route key's ``model=`` segment, restated on a renamed public model.

    The key is a `` / ``-joined list of ``name=value`` segments; only the
    group's own segment moves, so a key that states no ``model=`` is left
    exactly as it was.
    """

    return " / ".join(
        f"model={public_model}" if segment.strip().startswith("model=") else segment
        for segment in route_key.split(" / ")
    )


def _positive_or_zero(value: object) -> int | None:
    """A route's stated cap, where ``0`` is a value and absent is ``None``.

    ``None`` is what the pane needs to draw "follows the runtime default"; a
    route that states ``0`` is unlimited and must not read as unset.
    """

    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str) and not value.strip():
        return None
    parsed = _int_or_none(value)
    return parsed if parsed is not None and parsed >= 0 else None


def _largest(value: object) -> int | None:
    """The largest positive number in a stated set, or ``None`` when it states none.

    A catalog entry publishes the window sizes it accepts as a list, so the
    number a route can actually reach is the largest of them rather than any
    one position in the list.
    """

    if not isinstance(value, Sequence) or isinstance(value, (str, bytes, bytearray)):
        return None
    numbers = [
        number
        for number in (_positive_int(item) for item in value)
        if number is not None
    ]
    return max(numbers) if numbers else None


# The relay issue code that says the station answered and does not list this
# source: the account was read, the key is not among the keys it serves.  The
# separate code matters because the two are opposites further out — a station
# nobody could read is no verdict about a key the document holds, while a
# station that says a key is gone makes the document's copy of its value the
# residue of a credential the user cannot revoke.  ``_relay_absent_source`` is
# the one reader of that meaning.
_RELAY_ABSENT_RESOURCE_CODES = frozenset({"resource_removed"})

#: The Runtime Settings key a route with no cap of its own follows.  Stated once
#: so the proxy's default, the schema entry, and the number the model detail
#: explains are the same setting rather than three spellings of it.
MODEL_CONCURRENCY_SETTING_KEY = "YOUNG_ROUTER_MODEL_CONCURRENCY_LIMIT"


def _relay_absent_source(value: object) -> tuple[str, str] | None:
    """Read the account/resource pair an absence issue names, when it is one.

    A source the station no longer lists is gone whatever the document still
    persists for it, so this is what lets a caller tell "the station answered
    and this key is not on it" apart from "the station could not be read".  The
    pair is the binding's identity: an account belongs to exactly one station,
    so its id already names which station the answer came from.
    """
    if not isinstance(value, Mapping):
        return None
    if str(value.get("code", "")).strip() not in _RELAY_ABSENT_RESOURCE_CODES:
        return None
    source = value.get("source") if isinstance(value.get("source"), Mapping) else {}
    account_id = str(value.get("account_id", source.get("account_id", ""))).strip()
    resource_id = str(value.get("resource_id", source.get("resource_id", ""))).strip()
    if not account_id or not resource_id:
        return None
    return (account_id, resource_id)


def _relay_site_key(value: object) -> tuple[str, str, int | None] | None:
    """Canonical relay site identity used to compare provider and station URLs.

    The www alias is part of the station's canonical identity. A trailing
    ``/v1`` API path does not change the site, so a provider base URL that
    differs only in that suffix is treated as the same site.
    """

    raw = str(value or "").strip()
    if not raw:
        return None
    if "://" not in raw:
        raw = f"https://{raw.lstrip('/')}"
    try:
        parsed = urlsplit(raw)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            return None
        scheme = parsed.scheme.lower()
        port = parsed.port
        if (scheme == "https" and port == 443) or (scheme == "http" and port == 80):
            port = None
        hostname = parsed.hostname.rstrip(".").lower()
        if hostname.startswith("www.") and len(hostname) > 4:
            hostname = hostname[4:]
        return (scheme, hostname, port)
    except ValueError:
        return None


def _provider_issue_label(provider: Mapping[str, Any]) -> str:
    """Slug a provider's label for a stable, path-free issue location.

    The pane points at a provider row by label, never by an index into a
    document the user cannot see; a label that carries punctuation is reduced
    to a token so the same location never reads as a filesystem path.
    """

    label = str(provider.get("display_name") or provider.get("name") or "").strip()
    return re.sub(r"[^A-Za-z0-9_-]+", "-", label).strip("-") or "provider"


def _key_for_model(keys: Sequence[Mapping[str, Any]], model: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """Resolve one model's key against already-normalized slots.

    ``ProvidersModelsDomain._model_provider_key`` normalizes the provider's key
    list first; a caller that already holds it (validation) uses this, so the
    same resolution is not run twice.  The order is the same: the slot id the
    model carries, the name it carries, and the provider's default for a model
    that names no key at all.
    """

    key_id = str(model.get("provider_key_id", "")).strip()
    if key_id:
        for item in keys:
            if str(item.get("id", "")).strip() == key_id:
                return item
    key_name = str(model.get("api_key_name", "")).strip()
    if key_name:
        for item in keys:
            if str(item.get("name", "")).strip() == key_name:
                return item
        return None
    if key_id:
        # The route states a slot the provider does not carry: it asks for that
        # slot, not for the provider's first one, so nothing resolves here until
        # the user picks a key again.  Only a route that states nothing at all
        # follows the provider's default.
        return None
    return keys[0] if keys else None


def _environment_text(value: object) -> str:
    """Resolve a configured value that may be an ``os.environ/`` reference."""

    if not isinstance(value, str):
        return ""
    text = value.strip()
    if not text.startswith("os.environ/"):
        return text
    return _environment_reference(text.removeprefix("os.environ/").strip())


def _environment_reference(name: str) -> str:
    """Resolve one ``os.environ/`` reference owned by this deployment.

    Core publishes the loopback base URLs and the bearer of its own managed
    services for the proxy child. A Core-side read resolves the same values,
    so a probe and the proxy child can never disagree about one route.
    """

    value = os.environ.get(name, "").strip()
    if value:
        return value
    for module in (workbuddy_module, our_free_model_module):
        published = str(module.published_environment().get(name, "")).strip()
        if published:
            return published
    return ""


def _model_is_live(provider: Mapping[str, Any], model: Mapping[str, Any]) -> bool:
    """Whether a model reaches the runtime list, exactly as the dumper decides.

    ``config.api.save_config`` writes one provider's live models to
    ``model_list`` and its parked ones to the disabled companion, and the read
    side appends every live entry before every parked one.  The staged draft
    must already state that order: a row \uff0b created while the provider and
    the row are on is live, so appending it after the parked rows made it hop
    over them on the first Apply, the moment the document was written.
    """

    provider_enabled = provider.get("enabled") is not False
    model_enabled = model.get("model_enabled", model.get("enabled", True)) is not False
    return provider_enabled and model_enabled


def _provider_entities(projection: Mapping[str, Any]) -> dict[str, Mapping[str, Any]]:
    """This projection's providers, keyed by the id the row itself states."""

    return index_entities(projection.get("providers"), "id", "name")


#: The projection fields the provider and route rows already carry.  Everything
#: else in this domain's snapshot -- the registry's context table, the binding
#: issues a refused write named, whether the document exists -- is resolved
#: beside the rows and cannot be named by an entity op.
_PROJECTION_ROW_FIELDS = frozenset({"domain", "revision", "providers", "provider_count"})


def _projection_beside_rows(projection: Mapping[str, Any]) -> dict[str, Any]:
    """The part of a snapshot that no provider or route op describes."""

    return {
        key: value
        for key, value in projection.items()
        if key not in _PROJECTION_ROW_FIELDS
    }


#: The ``tiktoken`` encoder the speed test counts output with.  Built once per
#: process for the same reason the context guard's encoder is: loading a
#: vocabulary costs far more than any measurement it then feeds.
_SPEED_TEST_ENCODER: Any = None


class ProvidersModelsDomain:
    """Staged providers/models editing through ``young_router.config``."""

    # Core supplies its single-domain I/O context. Direct domain callers do not hold a lane.
    _io_gate = staticmethod(nullcontext)

    def bind_io_gate(self, gate):
        self._io_gate = gate

    name = "providers_models"
    _MODEL_LIST_PROTOCOL = "openai-models-v1"
    _MODEL_LIST_TIMEOUT_SECONDS = 5.0
    # urllib's timeout is an idle-socket timeout, not an end-to-end deadline.
    # Bound the whole read separately so a slow-drip upstream cannot keep the
    # Get Models IPC request open for minutes.
    _MODEL_LIST_WALL_TIMEOUT_SECONDS = 15.0
    _MAX_MODEL_LIST_BYTES = 2 * 1024 * 1024
    _MAX_MODEL_CANDIDATES = 256
    # "Unreachable" must mean the same thing the router means by it: the probe
    # waits for a first event exactly as long as this deployment lets the proxy
    # wait for one, so the pane's verdict follows Runtime Settings (Timeouts →
    # First-event timeout) instead of a private ceiling. 120s is that setting's
    # schema default and the proxy's own fallback (the three are pinned
    # together by ``test_runtime_schema_defaults_match_proxy_defaults``); an
    # explicit env override still wins.  It read 300 here for as long as the
    # pane published 120, which made this probe wait two and a half times
    # longer than the router before calling a route unreachable.
    _MODEL_PROBE_TIMEOUT_SECONDS = 120.0
    _MODEL_PROBE_TIMEOUT_SETTING_KEY = "YOUNG_ROUTER_STREAM_START_TIMEOUT_SECONDS"
    # Measured on a live edge: roughly half of the TLS connections from this
    # host are dropped with ``SSL: UNEXPECTED_EOF_WHILE_READING`` within ~5s -
    # httpx and urllib alike, so it is the edge, not this transport. Three
    # attempts on a dropped connection keep a working route from reading as
    # unavailable. Only the transport is retried: an HTTP status and a read
    # timeout are verdicts.
    _MODEL_PROBE_ATTEMPTS = 3
    _MODEL_PROBE_RETRY_DELAY_SECONDS = 0.4
    # A listing is a user-triggered read, so each press sends one request.
    # Transport failures and HTTP statuses are returned directly.
    # A relay that answers its first byte slowly still answers; deployments can
    # raise this without a rebuild when their edge is consistently slower.
    _MODEL_PROBE_TIMEOUT_ENV = "YOUNG_ROUTER_MODEL_PROBE_TIMEOUT_SECONDS"
    _MAX_MODEL_PROBE_BYTES = 256 * 1024
    # A "flash" route is pressed for a speed reading instead of an availability
    # reading: the token rate the route serves its own recommended protocol at,
    # measured over a bounded window.  The window is what makes two readings
    # comparable, and its start is bounded because a route that answers
    # instantly has not been measured at all: the first tokens of a stream are
    # the model reading the prompt (a rate computed across that wait reports the
    # queue, not the generation), so the clock starts on the first content token
    # and the run keeps asking for more until the window closes.  Six seconds
    # sits inside the 5-8 s band a user will sit through, and one press is one
    # measurement -- there is no retry ladder here, because a second run under
    # the same name would report a different number.
    _SPEED_TEST_WINDOW_SECONDS = 6.0
    #: The floor and ceiling the window is clamped to.  A deployment may raise
    #: or lower it without a rebuild -- an edge that stalls at 5 s still answers
    #: -- but a value outside this band is not a measurement of the same thing
    #: as every other host's reading, so it is clamped rather than obeyed.
    _SPEED_TEST_MIN_WINDOW_SECONDS = 5.0
    _SPEED_TEST_MAX_WINDOW_SECONDS = 8.0
    _SPEED_TEST_WINDOW_ENV = "YOUNG_ROUTER_SPEED_TEST_WINDOW_SECONDS"
    #: How many streamed turns one window may cover.  Each round exists because
    #: the previous answer ended, so this only bounds a route that answers in
    #: a single token over and over; every ordinary model finishes far fewer
    #: rounds than this inside six seconds.
    _SPEED_TEST_MAX_ROUNDS = 32
    # The output the run asks for.  It is a ceiling, not a target: the window
    # is what ends the measurement, so this only has to outlast a fast route's
    # eight seconds (a 300 tok/s route emits ~2400 tokens there) without asking
    # any upstream for a budget it would refuse.
    _SPEED_TEST_MAX_OUTPUT_TOKENS = 4096
    #: No model on these routes streams above this many answer tokens a second.
    #: A relay that waits for the whole answer and then replays its saved
    #: deltas shows thousands of tokens per second over the sub-second drain:
    #: that is the buffer emptying, not generation, so the reading is a burst
    #: with no rate to publish.  300 tok/s is already a fast route above; a
    #: ceiling six times beyond that leaves every real stream in range.
    _SPEED_TEST_MAX_STREAM_RATE = 2000.0
    #: The published field names, spelled out because the redactor classifies a
    #: key by the words in it and a bare ``tokens`` reads as a bearer token
    #: there: ``{"tokens": 300}`` arrives at the pane as the string
    #: ``configured``.  A count has to say "count" (``output_token_count``), and
    #: a rate has to say it too (``output_token_count_per_second``), or the
    #: number the press measured is replaced by a presence marker on the way out.
    #:
    #: The prompt the run streams.  It asks for prose rather than a word: a
    #: route that answers "OK" and stops would report the rate of one token.
    _SPEED_TEST_PROMPT = (
        "Write a continuous explanation of how a computer boots, in as much "
        "detail as you can. Do not stop early and do not ask questions."
    )
    #: The instruction every Responses request carries beside that prompt.
    #: Stating the task there keeps a tuned account from answering briefly, and
    #: keeps a relay on its ordinary streaming path: measured on hanbao
    #: 2026-12-22, a Responses request without it (the speed test's old bare
    #: string input) sat behind sub2api.timing for ~100 s and then flushed
    #: 4000+ deltas in about a second, while the same request with this field
    #: streamed token by token from the first second.
    _SPEED_TEST_INSTRUCTIONS = "You are measuring throughput. Answer at length."
    # The inputs a stored probe result is a claim about: which address was
    # called, which model name was asked for, which protocol was tried, and
    # which credential answered.  Editing one of them leaves the finding
    # describing a route that no longer exists, so it is dropped rather than
    # shown beside the route the user now has.
    _PROBE_INPUT_KEYS = frozenset(
        {
            "litellm_model",
            "api_base",
            "api_key",
            "api_key_name",
            "provider_key_id",
            "account_ref",
            "upstream_url_surface",
            "upstream_protocol_mode",
        }
    )
    # The deep test runs the staged modelprint probe table against the route.
    # The probe set sends at most 17 small requests per run and spends no more
    # than a few thousand tokens, so this ceiling is only a backstop for an
    # endpoint that stretches every round trip; it stays well above the
    # availability probe's budget so a slow scan never reads as silence.
    _DEGRADATION_PROBE_TIMEOUT_SECONDS = 300.0
    _DEGRADATION_PROBE_TIMEOUT_ENV = "YOUNG_ROUTER_DEGRADATION_PROBE_TIMEOUT_SECONDS"
    # The 上下文 press asks the route's claimed window first, then falls back
    # to the rungs below it (8k ... 1M, ~2.2M filler tokens if the whole
    # ladder runs).  It is its own press, so it gets its own budget instead of
    # the fingerprint scan's -- one 1M request on a slow route outlives the
    # scan's whole window.
    _CONTEXT_PROBE_TIMEOUT_SECONDS = 600.0
    _CONTEXT_PROBE_TIMEOUT_ENV = "YOUNG_ROUTER_CONTEXT_PROBE_TIMEOUT_SECONDS"
    # What one press of the probe button asks for.  They are separate because
    # they cost wildly different amounts: reachability is a handful of requests
    # and a few seconds, identity is the fingerprint table, and precision is a
    # distribution battery.  A user who wants to know whether a route is alive
    # should not pay for a fingerprint, and a pane that offers one button for
    # all three makes the cheap question cost as much as the expensive one.
    _PROBE_KINDS = ("reachability", "identity", "precision", "speed", "context", "full")
    #: Each measurement sends only its own requests.  Reachability is the
    #: separate question about the protocol matrix.
    _PROBE_KIND_LAYERS = {
        "reachability": ("reachability",),
        "identity": ("identity",),
        "precision": ("precision",),
        "speed": ("speed",),
        "context": ("context",),
        "full": ("identity", "precision", "speed"),
    }
    _API_KEY_TARGET_SEPARATOR = "\x1f"
    # The provider wizard stages the key it is about to give a provider it has
    # not created yet, so one secret target names the wizard's own token
    # instead of a provider id: ``__wizard_provider__<token>\x1f<key name>``.
    # ``provider.add`` adopts the staged value when it creates that provider.
    _WIZARD_KEY_TARGET_PREFIX = "__wizard_provider__"
    # A wizard that never finishes must not accumulate credentials for the
    # life of the process; the oldest token goes when a newer one arrives.
    _MAX_PENDING_PROVIDER_KEYS = 4
    _WEB_SEARCH_CAPABILITY_ALIASES = WEB_SEARCH_CAPABILITY_ALIASES.copy()
    # Explicit per-model opt-in for encrypted remote Responses compaction. A
    # unified alias maps onto the canonical field; nothing may infer this
    # capability from a provider name, model name, or gpt version.
    _RESPONSES_COMPACTION_CAPABILITY_ALIASES = RESPONSES_COMPACTION_CAPABILITY_ALIASES.copy()
    _WEB_SEARCH_CAPABILITY_CONTAINERS = WEB_SEARCH_CAPABILITY_CONTAINERS
    _WEB_SEARCH_CAPABILITY_LISTS = WEB_SEARCH_CAPABILITY_LISTS
    _WEB_SEARCH_CAPABILITY_MARKERS = {
        "web_search",
        "web_search_preview",
        "web_search_options",
        "server_tool_web_search",
        "openrouter_web_search",
        "openrouter.web_search",
    }

    def __init__(
        self,
        config_path: Path | str | None = None,
        *,
        runtime_settings_path: Path | str | None = None,
        auth_manager: object | None = None,
        workbuddy: object | None = None,
        our_free_model: object | None = None,
    ):
        self.config_path = Path(config_path).expanduser() if config_path else _default_provider_config_path()
        self.runtime_settings_path = (
            Path(runtime_settings_path).expanduser()
            if runtime_settings_path is not None
            else runtime_settings_path_for(_runtime_root_for_config(self.config_path))
        )
        self.auth_manager = auth_manager
        self.workbuddy = workbuddy
        self.our_free_model = our_free_model
        self._raw: dict[str, Any] = {}
        self._draft: dict[str, Any] = {}
        self._probe_overlay: dict[str, dict[str, dict[str, Any]]] = {}
        self._disk_revision: object = None
        self._exists = False
        self._provider_editor_ids: dict[int, str] = {}
        self._model_editor_ids: dict[int, str] = {}
        # Editor ids must survive every rebuild of the draft: Core reloads,
        # rollback restores, and copies replace the mapping objects, and a
        # regenerated id strands the RN pane (a stale provider id made deleting
        # a new model fail with "The selected provider is unavailable").
        self._provider_editor_keys: dict[str, str] = {}
        self._model_editor_keys: dict[str, str] = {}
        self._cosmetic_binding = False
        # Key values staged by a wizard for a provider it has not created yet.
        self._pending_provider_keys: dict[str, dict[str, str]] = {}
        # Why the last relay-bound Apply refused, as secret-free rows the pane
        # can mark: a binding failure is a property of one relay key or one
        # linked route, and the pane must point at it instead of only stating
        # that the change is not in effect.
        self._binding_issues: list[dict[str, str]] = []
        # The last validation answer and the draft digest it was computed for.
        # A domain read validates the same draft several times per commit (the
        # store's pre-Apply pass and the adapter's own), and each pass serializes
        # the whole provider document; `_validate` answers from here while the
        # digest is unchanged and every draft replacement drops it.
        self._validation_cache: tuple[str, dict[str, Any]] | None = None
        # The document the last successful validation probe rendered.  The
        # Apply that follows writes those bytes instead of rendering the
        # whole configuration a second time.
        self._render_snapshot: dict[str, str | None] | None = None
        # What the last live read reported for a managed account, per provider
        # id.  A snapshot projects this instead of calling the worker: see
        # `_managed_projection_status`.
        self._managed_accounts_observed: dict[str, dict[str, Any]] = {}
        # The per-model rate each managed account last published, per variant.
        # Keys are model ids, and the values are the numbers themselves: a
        # route set to follow its rate reads this at Apply time instead of
        # spending a live catalog read while it writes.
        self._published_rates: dict[str, dict[str, float]] = {}
        # The context window an upstream publishes for a model, by the two
        # identities such an answer arrives under.  A worker's own catalog
        # states one window per model for every route that reads it, so it is
        # keyed by the catalog variant; a provider's own ``/v1/models`` listing
        # states one for this provider alone, so it is keyed by the provider's
        # editor id.  An upstream that publishes a window is the authority for
        # its own route — the same public name is served by routes whose
        # windows differ — and both are remembered from a read the user asked
        # for, so no projection ever pays for one.
        self._catalog_windows: dict[str, dict[str, int]] = {}
        self._listing_windows: dict[str, dict[str, int]] = {}
        # The reasoning ladder each managed account last published, per model
        # id.  Kept beside the windows: the route's own upstream is the
        # authority for the tiers it accepts, and its catalog states them in
        # the same read that names the model.
        self._catalog_reasoning: dict[str, dict[str, dict[str, object]]] = {}
        # Which picker group each lane model belongs to, as the upstream stated
        # it in the same answer that named the model.
        self._lane_routes: dict[str, dict[str, str]] = {}
        # The producer the lane's catalog stated for each model id.  Kept beside
        # the routes for the same reason: an import that has to disambiguate a
        # public name must name the producer its own catalog named, not one this
        # side guessed from an id.
        self._lane_channels_by_id: dict[str, dict[str, str]] = {}
        # The surface each row answers on, per lane, as the upstream routed it.
        self._lane_wires_by_id: dict[str, dict[str, str]] = {}
        self.revision = 0
        # What the last credential read observed, per provider: the account
        # rows a projection draws.  A login observation changes no settings
        # draft -- nothing is staged, nothing is dirty -- so the projection
        # that carries it is only ever rebuilt when *someone* moves the shared
        # revision.  ``CoreStore`` did not, so a memoized projection kept
        # answering the state from before the sign-in: the pane polled a row
        # that stayed 登录已过期 while Core's own live answer was authorizing,
        # and the device code it had just issued could never be shown.
        self._auth_observation: dict[str, Any] = {}
        #: What the last login action observed, beside the projection's own
        #: baseline.  ``None`` means nothing has been read yet, so the first
        #: read establishes the baseline instead of claiming a change.
        self._auth_last_observed: dict[str, Any] | None = None
        self._auth_observation_changed = False
        self.reload()

    def _auth_manager(self):
        if self.auth_manager is None:
            from ..provider_auth import ProviderAuthManager

            self.auth_manager = ProviderAuthManager(_runtime_root_for_config(self.config_path))
        return self.auth_manager

    def _workbuddy(self):
        """The WorkBuddy worker owner; created on demand for a bare domain."""

        if self.workbuddy is None:
            from ...adapters.workbuddy import WorkBuddyRuntime

            self.workbuddy = WorkBuddyRuntime(_runtime_root_for_config(self.config_path))
        return self.workbuddy

    def _our_free_model_runtime(self):
        """The Our Free Model worker owner; created on demand for a bare domain."""

        if self.our_free_model is None:
            from ...adapters.our_free_model import OurFreeModelRuntime

            self.our_free_model = OurFreeModelRuntime(
                _runtime_root_for_config(self.config_path)
            )
        return self.our_free_model

    @staticmethod
    def _managed_account_module(auth: Mapping[str, Any]) -> Any:
        """The adapter module that owns one auth kind, or ``None``."""

        kind = str(auth.get("kind", ""))
        for module in _MANAGED_ACCOUNT_MODULES:
            if kind in getattr(module, "AUTH_KIND_TO_PROVIDER", {}):
                return module
        return None

    @staticmethod
    def _managed_account_module_for_provider(provider_id: str) -> Any:
        """The adapter module that owns one provider id, or ``None``."""

        for module in _MANAGED_ACCOUNT_MODULES:
            if provider_id in getattr(module, "PROVIDER_TO_AUTH_KIND", {}):
                return module
        return None

    def _managed_account_runtime(self, module: Any) -> Any:
        """The runtime that owns one adapter module's worker."""

        return self._workbuddy()

    def _managed_account_remember(self, document: Mapping[str, Any]) -> None:
        """Record what one live managed-account read reported, per region."""

        providers = document.get("providers")
        if not isinstance(providers, Mapping):
            return
        for provider_id, entry in providers.items():
            module = self._managed_account_module_for_provider(str(provider_id))
            if module is None or not isinstance(entry, Mapping):
                continue
            auth = {"kind": getattr(module, "PROVIDER_TO_AUTH_KIND", {}).get(str(provider_id), "")}
            self._managed_account_observe(auth, entry)

    @staticmethod
    def _empty_document() -> dict[str, str | None]:
        # The config parser accepts a document with no providers. Do not create
        # this document on disk; it merely keeps a missing installation
        # renderable until the user explicitly restores/imports a config.
        # Provider anchors must precede model aliases in the emitted YAML.
        # Keep this first-run document in that order before any staged linked
        # deployment causes the dumper to introduce aliases.
        return {"config": "providers: {}\n\nmodel_list: []\n", "disabled": None}

    def _load(self) -> dict[str, Any]:
        from ...config import load as config_load

        try:
            payload = config_load.load_config(self.config_path)
        except FileNotFoundError:
            return {
                "providers": [],
                "document": self._empty_document(),
                "disk_revision": {"config": {"exists": False, "sha256": ""}, "disabled": {"exists": False, "sha256": ""}},
                "exists": False,
            }
        except Exception as exc:
            raise _safe_problem(exc, "Provider/model configuration could not be loaded") from None
        if not isinstance(payload.get("providers"), list) or not isinstance(payload.get("document"), Mapping):
            raise DomainError("Provider/model configuration is invalid")
        return {
            "providers": copy.deepcopy(payload["providers"]),
            "document": copy.deepcopy(dict(payload["document"])),
            "disk_revision": copy.deepcopy(payload.get("revision")),
            "exists": True,
        }

    def _editor_id(self, item: Mapping[str, Any], *, model: bool = False) -> str:
        registry = self._model_editor_ids if model else self._provider_editor_ids
        identity = id(item)
        cached = registry.get(identity)
        if cached is not None:
            return cached
        keyed = self._model_editor_keys if model else self._provider_editor_keys
        stable_key = (
            str(item.get("deployment_id", "")).strip().lower()
            if model
            else str(item.get("name", "")).strip()
        )
        editor_id = keyed.get(stable_key) if stable_key else None
        if editor_id is None:
            editor_id = ("model-" if model else "provider-") + uuid.uuid4().hex
            if stable_key:
                keyed[stable_key] = editor_id
        registry[identity] = editor_id
        return editor_id

    @staticmethod
    def _provider_editor_key(provider: Mapping[str, Any], index: int) -> str:
        name = str(provider.get("name", "")).strip()
        return name if name else f"#{index}"

    @staticmethod
    def _model_editor_key(model: Mapping[str, Any], index: int) -> str:
        deployment_id = str(model.get("deployment_id", "")).strip().lower()
        return deployment_id if deployment_id else f"#{index}"

    def _editor_id_bindings(self) -> tuple[dict[str, str], dict[tuple[str, str], str]]:
        provider_bindings: dict[str, str] = {}
        model_bindings: dict[tuple[str, str], str] = {}
        providers = self._draft.get("providers", [])
        if not isinstance(providers, list):
            return provider_bindings, model_bindings
        for provider_index, provider in enumerate(providers):
            if not isinstance(provider, Mapping):
                continue
            provider_key = self._provider_editor_key(provider, provider_index)
            provider_bindings[provider_key] = self._editor_id(provider)
            models = provider.get("models", [])
            if not isinstance(models, list):
                continue
            for model_index, model in enumerate(models):
                if isinstance(model, Mapping):
                    model_bindings[(provider_key, self._model_editor_key(model, model_index))] = self._editor_id(model, model=True)
        return provider_bindings, model_bindings

    def _restore_editor_id_bindings(
        self,
        provider_bindings: Mapping[str, str],
        model_bindings: Mapping[tuple[str, str], str],
    ) -> None:
        self._provider_editor_ids.clear()
        self._model_editor_ids.clear()
        providers = self._draft.get("providers", [])
        if not isinstance(providers, list):
            return
        for provider_index, provider in enumerate(providers):
            if not isinstance(provider, Mapping):
                continue
            provider_key = self._provider_editor_key(provider, provider_index)
            provider_id = provider_bindings.get(provider_key)
            if provider_id is not None:
                self._provider_editor_ids[id(provider)] = provider_id
            models = provider.get("models", [])
            if not isinstance(models, list):
                continue
            for model_index, model in enumerate(models):
                if not isinstance(model, Mapping):
                    continue
                model_id = model_bindings.get((provider_key, self._model_editor_key(model, model_index)))
                if model_id is not None:
                    self._model_editor_ids[id(model)] = model_id

    def _copy_model_for_edit(self, model: Mapping[str, Any]) -> dict[str, Any]:
        copied = _copy_mapping(model, "model")
        self._model_editor_ids[id(copied)] = self._editor_id(model, model=True)
        return copied

    def _copy_provider_for_edit(self, provider: Mapping[str, Any]) -> dict[str, Any]:
        copied = _copy_mapping(provider, "provider")
        self._provider_editor_ids[id(copied)] = self._editor_id(provider)
        source_models = provider.get("models")
        copied_models = copied.get("models")
        if isinstance(source_models, list) and isinstance(copied_models, list):
            for source_model, copied_model in zip(source_models, copied_models):
                if isinstance(source_model, Mapping) and isinstance(copied_model, Mapping):
                    self._model_editor_ids[id(copied_model)] = self._editor_id(source_model, model=True)
        return copied

    def _register_new_provider(self, provider: Mapping[str, Any]) -> None:
        self._editor_id(provider)
        models = provider.get("models")
        if isinstance(models, list):
            for model in models:
                if isinstance(model, Mapping):
                    self._editor_id(model, model=True)

    def _probe_model_key(self, model: Mapping[str, Any]) -> str:
        """Return the editor identity so one model's result never aliases another's."""

        return self._editor_id(model, model=True)

    def _forget_probe_result(self, provider: Mapping[str, Any], model: Mapping[str, Any]) -> None:
        """Drop one stored probe result; the route it described has changed."""

        provider_name = str(provider.get("name", "")).strip()
        self._probe_overlay.get(provider_name, {}).pop(self._probe_model_key(model), None)

    def _forget_provider_probe_results(self, provider: Mapping[str, Any]) -> None:
        """Drop every stored result of one provider: its address or key material moved."""

        self._probe_overlay.pop(str(provider.get("name", "")).strip(), None)

    @staticmethod
    def _forget_codex_persistent(model: dict[str, Any]) -> None:
        """A declaration belongs to the upstream and credential of this deployment."""

        extra = model.get("model_info_extra")
        if not isinstance(extra, Mapping):
            return
        if SUPPORTS_CODEX_PERSISTENT_MODE in extra or CODEX_PERSISTENT_TURN_BUDGET in extra:
            model["model_info_extra"] = {
                key: value for key, value in extra.items()
                if key not in (SUPPORTS_CODEX_PERSISTENT_MODE, CODEX_PERSISTENT_TURN_BUDGET)
            }

    def _forget_provider_codex_persistent(
        self, provider: Mapping[str, Any], *, key_id: str = "",
    ) -> None:
        for model in provider.get("models", ()):
            if isinstance(model, dict):
                if key_id:
                    selected = self._model_provider_key(provider, model)
                    if selected is None or selected["id"] != key_id:
                        continue
                self._forget_codex_persistent(model)

    def _forget_key_probe_results(self, provider: Mapping[str, Any], key: Mapping[str, Any]) -> None:
        """Drop the results of the routes that answer with one provider key.

        The key a route answers with is the key the probe measured its
        credential on, so the model is resolved the same way the credential is
        (a route that names no key follows the provider's own default).
        """

        overlay = self._probe_overlay.get(str(provider.get("name", "")).strip())
        if not overlay:
            return
        key_id = str(key.get("id", "")).strip()
        models = provider.get("models")
        if not isinstance(models, Sequence) or isinstance(models, (str, bytes, bytearray)):
            return
        for model in models:
            if not isinstance(model, Mapping):
                continue
            selected = self._model_provider_key(provider, model)
            if selected is None or str(selected.get("id", "")).strip() != key_id:
                continue
            self._forget_probe_result(provider, model)

    @staticmethod
    def _upstream_model_prefix(
        model: Mapping[str, Any], provider: Mapping[str, Any] | None = None
    ) -> str:
        if provider is not None:
            try:
                auth_kind = ProvidersModelsDomain._provider_auth_state(provider)["kind"]
            except DomainError:
                auth_kind = "api_key"
            if auth_kind == "openai_login":
                return "chatgpt"
        surface = str(model.get("upstream_url_surface", "")).strip()
        return "anthropic" if surface == "anthropic" else "openai"

    @staticmethod
    def _default_upstream_surface(
        provider: Mapping[str, Any],
        model: Mapping[str, Any],
        *,
        codex_persistent: bool = False,
    ) -> str:
        """The surface a route is given when it states none of its own.

        One fact, one home: an account-backed provider serves its credentials
        over exactly one surface, so a route that has not chosen yet starts
        there.  A route that *has* chosen keeps its choice — the pane offers
        both protocol mode and backup protocol on every route, and re-deciding
        for the user would silently discard the one field he came to edit.
        """

        surface, _mode = ProvidersModelsDomain._account_route_defaults(provider)
        if surface:
            return surface
        # The address itself can name the wire: an Anthropic-compatible root
        # (``https://api.minimax.cn/anthropic``) serves Messages for every model
        # under it, including ones whose names say nothing about a protocol.
        # The model-name heuristic is only the fallback for a base that names
        # no surface of its own.
        base_surface = infer_api_surface(str(model.get("api_base", "")).strip()) or infer_api_surface(
            ProvidersModelsDomain._provider_api_base(provider)
        )
        if base_surface:
            return base_surface
        if codex_persistent:
            return "openai/responses"
        return infer_upstream_fallback_surface(model.get("litellm_model"))

    @staticmethod
    def _account_route_defaults(provider: Mapping[str, Any]) -> tuple[str, str]:
        """``(surface, protocol mode)`` for a provider that owns its transport.

        A subscription or desktop-app account is reached through one mounted
        wire format, so its routes start pinned to it (``fixed``) instead of
        probing a surface the account cannot serve.  A plain key authenticates
        any surface, so those routes start on the inferred one and stay free to
        follow the client (``fallback``).  A provider this function does not
        recognize states no default, and its routes keep whatever they carry.
        """

        auth_kind = ProvidersModelsDomain._provider_auth_state(provider)["kind"]
        if auth_kind == "openai_login":
            return "openai/responses", "fixed"
        if auth_kind in workbuddy_module.WORKBUDDY_AUTH_KINDS:
            # Both workers mount Chat Completions alone, so a route on one of
            # these accounts never probes a Responses endpoint that cannot
            # exist.
            return "openai/chat", "fixed"
        if auth_kind in our_free_model_module.OUR_FREE_MODEL_AUTH_KINDS:
            # The gateway serves both surfaces but each *row* answers on the one
            # the package routes it to, and only the catalog states which.  A
            # provider-level default here would be a guess about the row: this
            # used to pin every route to Responses, and the rows the package
            # serves over Chat Completions answered 404 -- reported as "no such
            # protocol" for a protocol the row never offered.  A route states
            # its own surface (the import writes it); one that states none gets
            # no pin, so the inference on ``litellm_model`` decides.
            return "", "fallback"
        if auth_kind == "api_key":
            return "", "fallback"
        return "", "fixed"

    @classmethod
    def _canonical_upstream_model(
        cls,
        value: object,
        model: Mapping[str, Any],
        provider: Mapping[str, Any] | None = None,
    ) -> str:
        name = str(value or "").strip()
        if not name:
            return ""
        if "/" in name:
            existing_prefix, raw_name = name.split("/", 1)
            if existing_prefix in {"openai", "anthropic", "chatgpt"}:
                name = raw_name.strip()
            elif existing_prefix in LITELLM_ADAPTER_PREFIXES:
                # An adapter this app does not manage stays exactly as the file
                # states it; nesting it under openai/ would change which
                # provider serves the route.
                return name
        if not name:
            return ""
        prefix = cls._upstream_model_prefix(model, provider)
        return f"{prefix}/{name}"

    def _account_backed_model_without_credential(
        self, provider: Mapping[str, Any], model: Mapping[str, Any]
    ) -> bool:
        """Whether a route of an account-backed row can answer with nothing.

        Such a row serves each route on one credential: an account it owns or a
        key it carries.  A route that names neither the row's default account
        nor a key it carries is a deployment with no way to authenticate, and
        the write emits none for it — so the draft must say that, instead of
        validating and then silently dropping a model the pane still lists.
        """

        try:
            auth_kind = self._provider_auth_state(provider)["kind"]
        except DomainError:
            return False
        if auth_kind != "openai_login":
            return False
        if str(model.get("provider_key_id", "")).strip() or str(
            model.get("api_key_name", "")
        ).strip():
            return False
        return self._model_account_ref(provider, model) == ""

    def _model_account_ref(
        self, provider: Mapping[str, Any], model: Mapping[str, Any]
    ) -> str:
        """The signed-in account this route answers with, or nothing.

        An account-backed row's routes each answer with one credential: an
        account's own adapter or a key at the service address.  The account is
        not a key slot, so it is projected as its own field — the pane files
        each route under the account it names, and a route that names a key
        states no account here.

        Read from the account list rather than the model's own stored text, so
        a route that names nothing reads as the row's default account (the
        first one it owns) instead of appearing under no group at all.
        """

        try:
            auth_kind = self._provider_auth_state(provider)["kind"]
        except DomainError:
            return ""
        if auth_kind != "openai_login":
            return ""
        if str(model.get("provider_key_id", "")).strip() or str(
            model.get("api_key_name", "")
        ).strip():
            # A key-backed route answers with that key, not with an account.
            return ""
        named = str(model.get("account_ref", "")).strip()
        accounts = self._provider_accounts(provider)
        if named:
            return named
        return accounts[0]["ref"] if accounts else ""

    @staticmethod
    def _binding_health(
        model: Mapping[str, Any],
        keys_by_id: Mapping[str, Mapping[str, Any]],
    ) -> dict[str, str]:
        provider_key_id = str(model.get("provider_key_id", "")).strip()
        override = model.get("binding_health")

        def preserved_problem() -> dict[str, str] | None:
            if not isinstance(override, Mapping):
                return None
            status = str(override.get("status", "")).strip()
            # Link state belongs to the selected ProviderKey, not to the
            # model.  Keep only concrete Apply-time failures as an override.
            if not status or status in {"linked", "independent"}:
                return None
            detail = str(override.get("detail", "")).strip()
            return {"status": status, **({"detail": detail} if detail else {})}

        if not provider_key_id:
            problem = preserved_problem()
            if problem is not None:
                return problem
            return {"status": "independent"}
        key = keys_by_id.get(provider_key_id)
        if key is None:
            return {
                "status": "missing_provider_key",
                "detail": "The linked provider key is unavailable",
            }
        source = key.get("source", {})
        if not isinstance(source, Mapping) or source.get("kind") != "relay":
            return {"status": "independent"}
        problem = preserved_problem()
        if problem is not None:
            return problem
        return {"status": "linked"}

    def _safe_provider(self, provider: object, index: int) -> dict[str, Any]:
        if not isinstance(provider, Mapping):
            return {
                "id": f"provider-{index + 1}",
                "name": "",
                "enabled": False,
                "provider_type": "custom",
                "auth_kind": "api_key",
                "auth_status": "signed_out",
                "auth_active": False,
                "relay_station_id": "",
                "api_key_names": [],
                "models": [],
            }
        name = str(provider.get("name", "")).strip()
        provider_source = self._provider_source_state(provider)
        provider_auth = self._provider_auth_state(provider)
        keys = self._provider_api_keys(provider)
        configured_key = bool(provider.get("api_key"))
        api_key_names: list[str] = []
        key_configured: dict[str, bool] = {}
        key_configured_by_id: dict[str, bool] = {}
        keys_by_id: dict[str, Mapping[str, Any]] = {}
        key_states: list[dict[str, Any]] = []
        if isinstance(keys, Sequence) and not isinstance(keys, (str, bytes, bytearray)):
            for item in keys:
                if not isinstance(item, Mapping):
                    continue
                key_name = str(item.get("name", "")).strip()
                if key_name and key_name not in api_key_names:
                    api_key_names.append(key_name)
                key_value = item.get("value", "")
                configured = isinstance(key_value, str) and bool(key_value.strip())
                provider_key_id = str(item.get("id", "")).strip()
                if key_name:
                    key_configured[key_name] = configured
                if provider_key_id:
                    key_configured_by_id[provider_key_id] = configured
                    keys_by_id[provider_key_id] = item
                configured_key = configured_key or configured
        models: list[dict[str, Any]] = []
        raw_models = provider.get("models", [])
        if isinstance(raw_models, Sequence) and not isinstance(raw_models, (str, bytes, bytearray)):
            for model_index, model in enumerate(raw_models):
                if not isinstance(model, Mapping):
                    continue
                model_key_name = str(model.get("api_key_name", "")).strip()
                provider_key_id = str(model.get("provider_key_id", "")).strip()
                model_api_key = model.get("api_key")
                model_key = (
                    key_configured_by_id.get(provider_key_id, False)
                    if provider_key_id
                    else key_configured.get(model_key_name, False)
                    if model_key_name
                    else isinstance(model_api_key, str) and bool(model_api_key.strip())
                )
                litellm_extra = model.get("litellm_extra", {})
                if not isinstance(litellm_extra, Mapping):
                    litellm_extra = {}
                safe_litellm_extra = {
                    key: redact(value, _key=key)
                    for key, value in litellm_extra.items()
                    if key in {"rpm", "tpm", "timeout", "allowed_openai_params", "drop_params", "additional_drop_params"}
                }
                live_probe = self._probe_overlay.get(name, {}).get(self._probe_model_key(model), {})
                model_info_extra = model.get("model_info_extra", {})
                image_model_metadata = (
                    model_info_extra.get("image_model_metadata")
                    if isinstance(model_info_extra, Mapping)
                    else None
                )
                model_enabled = model.get("model_enabled", model.get("enabled", True)) is not False
                effective_order = model.get("effective_order", model.get("order", 0))
                manual_order = model.get("manual_order", model.get("order", 0))
                selected_key = keys_by_id.get(provider_key_id)
                relay_selected = (
                    isinstance(selected_key, Mapping)
                    and isinstance(selected_key.get("source"), Mapping)
                    and selected_key["source"].get("kind") == "relay"
                )
                raw_order_mode = str(model.get("order_mode", "manual")).strip() or "manual"
                # A mode whose authority went away is projected as manual: the
                # station stopped publishing the group's rate, or the account
                # behind it changed.  The same question the write path asks
                # decides it, so a mode the editor accepted is never reported
                # back as a different one.
                order_mode = (
                    raw_order_mode
                    if raw_order_mode != "relay_multiplier"
                    or self._route_has_rate_authority(provider, selected_key)
                    else "manual"
                )
                models.append(
                    {
                        "id": str(model.get("deployment_id") or model.get("model_name") or self._editor_id(model, model=True)),
                        "editor_id": self._editor_id(model, model=True),
                        "model_name": str(model.get("model_name", "")),
                        "name": str(model.get("model_name", "")),
                        "display_name": str(model.get("model_name", "")),
                        "litellm_model": str(model.get("litellm_model", "")),
                        "upstream_model": display_upstream_model(model.get("litellm_model", "")),
                        "provider": str(model.get("provider", name)),
                        "api_base": REDACT_TEXT(str(model.get("api_base", ""))),
                        "api_key_name": model_key_name,
                        "provider_key_id": provider_key_id,
                        # Which account of this row the route answers with, when
                        # it answers with one.  A route serves exactly one
                        # credential, so the pane files it under the account it
                        # names instead of listing it under every account the
                        # row owns.  An account is not a key slot, so this is
                        # its own field; a key-backed route states none.
                        "account_ref": self._model_account_ref(provider, model),
                        # Relation state is derived from the chosen ProviderKey
                        # so a stale legacy model field cannot claim a relay
                        # association after the key was changed.
                        "catalog_mode": "relay_linked" if relay_selected else "independent",
                        "source_model_id": str(model.get("source_model_id", "")) if relay_selected else "",
                        "order_mode": order_mode,
                        "manual_order": manual_order,
                        "effective_order": effective_order,
                        # The public model's declared Codex window, as the
                        # group writes it on every route; absent means the
                        # client resolves the model's own default.  Read-only
                        # here: the pane states the group's number and the
                        # public-model pane is where it is set.
                        "max_input_tokens": _positive_int(model.get("max_input_tokens")),
                        # The window this route's own upstream states for it,
                        # when its catalog published one.  Read-only for the
                        # same reason it is worth showing: no one here decides
                        # it, and it is what the route will actually accept.
                        "upstream_context_window": self._published_window(provider, model),
                        # Which pool of this lane serves the route.  Derived
                        # from the upstream id, exactly as the window above is
                        # read from what the catalog states, so it survives
                        # the round-trip through a saved document that keeps
                        # only the keys it knows.  Absent for every lane but
                        # this one, and for a route no catalog answered for.
                        "lane_source": self._lane_source(provider, model),
                        "binding_health": self._binding_health(model, keys_by_id),
                        "enabled": model_enabled,
                        "model_enabled": model_enabled,
                        "order": effective_order,
                        "ssl_verify": str(model.get("ssl_verify", "")),
                        "ssl_verify_present": bool(model.get("ssl_verify_present")),
                        "deployment_id": str(model.get("deployment_id", "")),
                        "upstream_url_surface": str(model.get("upstream_url_surface", "")),
                        "upstream_protocol_mode": str(model.get("upstream_protocol_mode", "fallback")),
                        # How many requests this route may serve at once, when it
                        # states a cap of its own.  ``None`` is not a missing
                        # value: it says the route follows the runtime's global
                        # limit, which is what the pane draws as the inherited
                        # default rather than as an empty box.  ``0`` is the
                        # route's own "no cap".
                        "max_concurrency": _positive_or_zero(model.get(MODEL_CONCURRENCY_KEY)),
                        # The surfaces this route can be measured on.  The pane
                        # offers a protocol choice on a route that has one; a
                        # route served by a worker this deployment runs answers
                        # on exactly one, so offering the other two would be
                        # offering a choice the route cannot honour.
                        "probe_surfaces": self._probe_surfaces(
                            self._model_api_base(provider, model),
                            model,
                            provider,
                            serves_images=self._serves_images(model),
                            serves_video=self._serves_video(model),
                        ),
                        # Whether this route only generates images.  The pane
                        # draws no 公开上下文 row for one: a generator holds no
                        # conversation, so a window is not a fact about it and
                        # there is nothing for the field to state.
                        "serves_images": self._serves_images(model),
                        # Whether this route only generates video.  The pane
                        # uses it to offer a single 探测 button that runs
                        # 连通性 alone and to drop the 公开上下文 row too.
                        "serves_video": self._serves_video(model),
                        "supports_responses_image_generation_tool": bool(model.get("supports_responses_image_generation_tool")),
                        "supports_responses_image_generation_tool_present": bool(model.get("supports_responses_image_generation_tool_present")),
                        "image_model_metadata": copy.deepcopy(image_model_metadata) if isinstance(image_model_metadata, Mapping) else None,
                        "litellm_extra": safe_litellm_extra,
                        # The user's own note about this route, in their own
                        # words.  Core neither reads nor rewrites it; the field
                        # states it and every write replaces it whole.
                        "note": str(model.get("note", "")),
                        "api_key_configured": model_key,
                        "deep_probe": self._deep_probe_plan(model),
                        "probe": redact(live_probe) if live_probe else None,
                    }
                )
        model_counts: dict[str, int] = {}
        for model in models:
            key_id = str(model.get("provider_key_id", "")).strip()
            key_name = str(model.get("api_key_name", "")).strip()
            count_key = key_id or key_name
            if count_key:
                model_counts[count_key] = model_counts.get(count_key, 0) + 1
        if isinstance(keys, Sequence) and not isinstance(keys, (str, bytes, bytearray)):
            for item in keys:
                if not isinstance(item, Mapping):
                    continue
                key_name = str(item.get("name", "")).strip()
                if not key_name or any(state["name"] == key_name for state in key_states):
                    continue
                key_value = item.get("value", "")
                provider_key_id = str(item.get("id", "")).strip()
                key_states.append(
                    {
                        "id": provider_key_id,
                        "name": key_name,
                        "configured": isinstance(key_value, str) and bool(key_value.strip()),
                        "model_count": model_counts.get(provider_key_id or key_name, 0),
                        "source": copy.deepcopy(item.get("source", {"kind": "independent"})),
                        # Core states which of these slots is its own, so a
                        # surface never has to re-derive it from the auth kind
                        # and can never miss a service that mints one.  A
                        # managed slot carries a reference Core holds, not a
                        # secret of the user's: it is neither editable nor
                        # copyable, whatever the provider's auth kind is.
                        "managed": self._key_slot_is_managed(key_value),
                    }
                )
        return {
            "id": name or self._editor_id(provider),
            "editor_id": self._editor_id(provider),
            "name": name,
            "enabled": provider.get("enabled") is not False,
            "provider_type": provider_source["kind"],
            "relay_station_id": provider_source.get("station_id", ""),
            # Which channel of its integration this row is, as a stored tag.  A
            # pane that renamed a provider still reports the channel it serves.
            "channel": self._provider_channel_state(provider),
            "auth_kind": provider_auth["kind"],
            "auth_status": self._provider_auth_status(provider, provider_auth),
            "auth_configured": self._provider_auth_configured(provider, provider_auth),
            # The last state a live read observed, so a projection can show the
            # account and its credit without paying for another worker call.
            "auth_observed": self._managed_observed_account(provider_auth),
            # How long ago that observation was made, so the pane applies Core's
            # own account window before it asks for a read.
            "auth_observed_seconds_ago": self._managed_observed_age_seconds(provider_auth),
            "auth_active": self._provider_auth_active(provider_auth),
            # One row per account this provider owns: the pane lists them the
            # way a station lists its accounts, and each one answers, acts, and
            # serves on its own.
            "accounts": self._provider_account_states(provider, provider_auth),
            # Which account stands behind this row, when the credential itself
            # names one.  A sign-out action over a row that only says "OpenAI"
            # asks the person to end a session they cannot identify.
            "auth_account": self._provider_auth_account(provider_auth),
            "api_base": REDACT_TEXT(str(provider.get("api_base", ""))),
            "api_key_configured": configured_key,
            "api_key_names": api_key_names,
            # Safe presence/count metadata for the editor. Credential values
            # remain inside the Core draft and native secure-input capability.
            "key_states": key_states,
            "models": models,
            # Unknown non-secret provider metadata remains visible only when
            # it is safe; the full object remains in the private draft.
            "extra": redact(provider.get("extra", {})),
        }

    def snapshot(self) -> dict[str, Any]:
        providers = self._draft.get("providers", [])
        safe = [self._safe_provider(provider, index) for index, provider in enumerate(providers) if isinstance(provider, Mapping)]
        # What this projection just drew, for the account rows.  A login or
        # account read stages nothing, so the only thing that can make the
        # memoized projection stale is the credential moving underneath it.
        # Recording the drawn state here is what gives ``auth_observation()`` a
        # baseline to compare against, and it costs nothing: the rows above were
        # already read to draw them.
        drawn: dict[str, Any] = {}
        for row in safe:
            editor_id = str(row.get("editor_id", ""))
            if row.get("auth_kind") == "openai_login":
                drawn[editor_id] = {
                    "status": row.get("auth_status"),
                    "accounts": [
                        {"ref": account.get("ref"), "status": account.get("status")}
                        for account in (row.get("accounts") or [])
                    ],
                }
                continue
            kind = {"kind": row.get("auth_kind")}
            if self._managed_account_module(kind) is None:
                continue
            drawn[editor_id] = {
                "status": row.get("auth_status"),
                "observed": self._managed_observation_facts(kind, observed=row.get("auth_observed")),
            }
        self._auth_observation = drawn
        return {
            "domain": self.name,
            "revision": self.revision,
            "exists": self._exists,
            "providers": safe,
            "provider_count": len(safe),
            "model_contexts": self._model_context_projection(),
            # The concurrency cap a route that states none follows.  Sent with the
            # same snapshot the routes arrive in, so the model detail states the
            # number the proxy will actually use instead of a copy of the schema
            # default the pane would otherwise have to keep in step.
            "model_concurrency_default": self._model_concurrency_default(),
            "binding_issues": [dict(item) for item in self._binding_issues],
            # The window one service account read answers later reads for.  The
            # provider pane reads it (with each provider's own observation age
            # above) so entering the pane twice inside the window costs no
            # worker round trip, exactly as the relay account pane applies
            # ``session_recheck_seconds``.
            "service_account_recheck_seconds": self._workbuddy_recheck_seconds(),
            "raw_editor_available": True,
        }

    def diff(
        self, previous: Mapping[str, Any], current: Mapping[str, Any]
    ) -> list[EntityOp]:
        """Name the providers and routes that changed between two snapshots.

        This is the one domain whose rows have their own identity, and the one
        an ``add`` lands in: a new provider is one ``provider:`` upsert instead
        of the whole projection. Each provider row already carries all of its
        routes. A separate model removal would target a public name that can
        still belong to a different provider after this row is replaced.

        Fields beside the rows -- ``model_contexts``, ``binding_issues``, the
        session window, whether the document exists -- are not carried by any
        provider or route, so no entity op can name them; they travel through
        ``beside_row_changes`` instead.  A window that received only the row
        ops would keep the registry table it had, and a model Core just added
        (or renamed) would draw 无 for its public context until an unrelated
        read replaced the whole state.
        """

        ops: list[EntityOp] = []
        previous_providers = _provider_entities(previous)
        current_providers = _provider_entities(current)
        for key, value in current_providers.items():
            if previous_providers.get(key) != value:
                ops.append(EntityOp(self.name, "upsert", f"provider:{key}", value))
        for key in previous_providers:
            if key not in current_providers:
                ops.append(EntityOp(self.name, "remove", f"provider:{key}"))
        return ops

    def beside_row_changes(
        self, previous: Mapping[str, Any], current: Mapping[str, Any]
    ) -> dict[str, Any]:
        """The projection fields beside the rows, as the smallest patch for them.

        ``model_contexts`` is keyed by public name and carries three numbers per
        name: a model add or rename changes one entry, and sending the whole
        table would make a one-row edit the size of the registry.  A changed
        entry therefore travels alone (the window merges it into the table it
        holds), which is also the one field an entity op cannot name.  A name
        that left the table is not stated: no row carries it any more, so no
        pane can read it, and the next full projection drops it.

        Every other field beside the rows is small -- the binding issue a
        refused write named, the concurrency cap, whether the document exists --
        so it travels whole.  The domain revision is deliberately absent: it
        moves on every commit, and a commit that moved nothing else is already a
        no-op to the emitter.
        """

        changed: dict[str, Any] = {}
        for key in _projection_beside_rows(current):
            before = previous.get(key) if isinstance(previous, Mapping) else None
            value = current.get(key)
            if before == value:
                continue
            if key == "model_contexts" and isinstance(before, Mapping) and isinstance(value, Mapping):
                entries = {
                    name: entry
                    for name, entry in value.items()
                    if before.get(name) != entry
                }
                if entries:
                    changed[key] = entries
                continue
            changed[key] = copy.deepcopy(value)
        return changed

    def _model_concurrency_default(self) -> int:
        """The runtime's global concurrency limit, as a route inherits it."""

        value = runtime_setting_text(MODEL_CONCURRENCY_SETTING_KEY, path=self.runtime_settings_path)
        parsed = _int_or_none(value)
        return parsed if parsed is not None and 0 <= parsed <= MODEL_CONCURRENCY_MAX else 128

    def _context_registry(self):
        """The read-only registry that resolves public-model metadata.

        The Codex domain owns the writable cache and the network refresh; this
        instance only reads what is already on disk, so a pane snapshot never
        reaches the network.
        """

        registry = getattr(self, "_model_context_registry", None)
        if registry is not None:
            return registry
        from ..model_contexts import ModelContextRegistry, default_context_cache_path

        registry = ModelContextRegistry(
            runtime_config_path=self.config_path,
            runtime_settings_path=self.runtime_settings_path,
            # The installation's one cache, resolved from the root this
            # document belongs to rather than from the document's own
            # directory.  ``self.config_path.parent`` is the runtime
            # directory, so a cache derived there was a second file that the
            # Codex domain never refreshes: the pane then answered from a copy
            # frozen the day the refresh started writing the real one.
            cache_path=default_context_cache_path(
                _runtime_root_for_config(self.config_path)
            ),
            refresh_enabled=False,
            # The windows this pane already holds from the catalog reads it
            # performed.  Handed over rather than written down: the numbers are
            # the upstreams', and this domain is the only place that read them.
            stated_windows=self._live_stated_windows,
            stated_reasoning=self._live_stated_reasoning,
        )
        self._model_context_registry = registry
        return registry

    def _live_stated_windows(self) -> dict[str, int]:
        """Every window a catalog read has reported, keyed by upstream model id.

        Live, not stored: each entry is what an upstream answered the last time
        this domain read it.  The reads that record windows answer different
        questions -- one is a provider's own ``/v1/models`` listing, the other
        an integration's catalog -- so both are merged here.

        This is a *source*, not a decision.  The registry consults it only for a
        model it cannot resolve from any profile, which is what keeps a lane's
        generic fallback from overriding a window the app already knows
        (``ModelContextRegistry._stated_contexts``).
        """

        windows: dict[str, int] = {}
        for listing in (*self._catalog_windows.values(), *self._listing_windows.values()):
            if not isinstance(listing, Mapping):
                continue
            for model_id, window in listing.items():
                name = str(model_id or "").strip()
                if name and isinstance(window, int) and not isinstance(window, bool) and window > 0:
                    windows[name] = window
        return windows

    def _live_stated_reasoning(self) -> dict[str, dict[str, object]]:
        """Every reasoning ladder a catalog read has reported, by upstream id.

        This is the same live source as the windows above, for the same reason:
        a pane that just refreshed must publish the ladder its own upstream
        stated before the write reaches the cache the proxy reads.
        """

        readings: dict[str, dict[str, object]] = {}
        for catalog in self._catalog_reasoning.values():
            if not isinstance(catalog, Mapping):
                continue
            for model_id, fact in catalog.items():
                if isinstance(model_id, str) and isinstance(fact, Mapping):
                    readings[model_id] = dict(fact)
        return readings

    def _public_model_context_registry(self):
        """Registry used by explicit model-list reads for public fallbacks."""

        registry = getattr(self, "_public_model_contexts", None)
        if registry is not None:
            return registry
        from ..model_contexts import ModelContextRegistry, default_context_cache_path

        registry = ModelContextRegistry(
            runtime_config_path=self.config_path,
            runtime_settings_path=self.runtime_settings_path,
            # One cache per installation, for the reason above.
            cache_path=default_context_cache_path(
                _runtime_root_for_config(self.config_path)
            ),
            refresh_enabled=True,
            # The same live readings, for the same reason: an explicit
            # model-list read answers from this registry, and it must not
            # publish the unknown-model default for a route whose own upstream
            # stated its window.
            stated_windows=self._live_stated_windows,
            stated_reasoning=self._live_stated_reasoning,
        )
        self._public_model_contexts = registry
        return registry

    def _public_image_metadata(
        self,
        model_ids: Sequence[str],
    ) -> dict[str, dict[str, Any]]:
        likely_image_ids = [
            model_id
            for model_id in model_ids
            if any(
                marker in str(model_id).casefold()
                for marker in (
                    "image",
                    "imagen",
                    "flux",
                    "dall-e",
                    "dalle",
                    "stable-diffusion",
                    "recraft",
                    "ideogram",
                    "nano-banana",
                    "qwen-image",
                    "wan2.",
                )
            )
        ]
        if not likely_image_ids:
            return {}
        try:
            # A projection reads what the registry already holds.  The public
            # context sources are refreshed on Core's background lane — a
            # snapshot is polled by every window and must not wait out an
            # eight-second remote ceiling because an image route is present.
            return self._public_model_context_registry().image_metadata_for_model_ids(
                likely_image_ids,
                refresh=False,
            )
        except Exception:
            return {}

    def _model_context_projection(self) -> dict[str, Any]:
        """Registry defaults for every public model the draft exposes.

        Keys are the public model names; each value is the metadata a client
        resolves when the user has not set a custom limit.  A public model the
        registry cannot resolve still reports the unknown-window default rather
        than disappearing from the pane.

        One public model is one key (``public_name_key``): the pane looks the
        window up by the group it draws, and the group's declaration reaches
        every route that serves the name.  The key is the name the document
        states -- the import settled its case once -- so the pane's field and
        the saved group table name the group the same way.
        """

        names: list[str] = []
        for provider in self._draft.get("providers", []):
            if not isinstance(provider, Mapping):
                continue
            models = provider.get("models", [])
            if not isinstance(models, list):
                continue
            for model in models:
                if not isinstance(model, Mapping):
                    continue
                name = public_name_key(model.get("model_name", ""))
                if name and name not in names:
                    names.append(name)
        if not names:
            return {}
        try:
            registry = self._context_registry()
        except Exception:
            # A pane snapshot is a projection; a registry problem must not
            # take the whole providers workspace down with it.
            return {}
        projection: dict[str, Any] = {}
        for name in names:
            try:
                # Two numbers, two questions, so both are published rather than
                # one standing in for the other.  ``context_window`` is what this
                # app hands a client -- the group's declaration when it has one,
                # else the app's fallback (``default_record_for``, which keeps
                # its GPT floor for a relay route) -- and it is the same number
                # the managed catalog writes, because both resolve through
                # ``record_for``.  ``recommended_context_window`` is the value
                # the public catalogues recommend for the name, which the pane's
                # help mark states beside it; neither a declaration nor the
                # app's own floor is reported back as the recommendation.
                record = registry.record_for(name)
                recommended = registry.recommended_record_for(name)
            except Exception:
                continue
            projection[name] = {
                "context_window": record.context_window,
                "max_context_window": record.max_context_window,
                "recommended_context_window": recommended.context_window,
            }
        return projection

    def draft_state(self) -> object:
        return copy.deepcopy(self._draft)

    def transaction_checkpoint(self) -> dict[str, Any]:
        """Capture mutable provider state without copying the auth manager.

        ``ProviderAuthManager`` owns locks and worker threads, so it is not a
        transaction value.  The provider domain only needs its staged source
        data and editor/probe bookkeeping to restore an Apply that fails.
        """

        has_last_operation = hasattr(self, "_last_operation")
        provider_bindings, model_bindings = self._editor_id_bindings()
        return {
            "raw": copy.deepcopy(self._raw),
            "draft": copy.deepcopy(self._draft),
            "pending_provider_keys": copy.deepcopy(self._pending_provider_keys),
            "probe_overlay": copy.deepcopy(self._probe_overlay),
            "binding_issues": copy.deepcopy(self._binding_issues),
            "disk_revision": copy.deepcopy(self._disk_revision),
            "exists": self._exists,
            "provider_editor_keys": copy.deepcopy(self._provider_editor_keys),
            "model_editor_keys": copy.deepcopy(self._model_editor_keys),
            "editor_id_bindings": (provider_bindings, model_bindings),
            "revision": self.revision,
            "has_last_operation": has_last_operation,
            "last_operation": copy.deepcopy(getattr(self, "_last_operation", None)),
        }

    def restore_transaction(self, checkpoint: Mapping[str, Any]) -> None:
        """Restore the mutable state captured by :meth:`transaction_checkpoint`."""

        self._raw = copy.deepcopy(checkpoint["raw"])
        self._draft = copy.deepcopy(checkpoint["draft"])
        self._validation_cache = None
        self._render_snapshot = None
        self._pending_provider_keys = copy.deepcopy(checkpoint.get("pending_provider_keys", {}))
        self._probe_overlay = copy.deepcopy(checkpoint["probe_overlay"])
        self._binding_issues = copy.deepcopy(checkpoint["binding_issues"])
        self._disk_revision = copy.deepcopy(checkpoint["disk_revision"])
        self._exists = bool(checkpoint["exists"])
        self._provider_editor_keys = checkpoint["provider_editor_keys"].copy()
        self._model_editor_keys = checkpoint["model_editor_keys"].copy()
        provider_bindings, model_bindings = checkpoint["editor_id_bindings"]
        self._restore_editor_id_bindings(provider_bindings, model_bindings)
        self.revision = int(checkpoint["revision"])
        if checkpoint.get("has_last_operation"):
            self._last_operation = copy.deepcopy(checkpoint.get("last_operation"))
        else:
            self.__dict__.pop("_last_operation", None)

    def _replace_draft(self, providers: object, document: object | None = None) -> None:
        from ...config.load import load_config_document, normalize_config_document

        if not isinstance(providers, list):
            raise DomainError("Providers must be an array")
        source = self._draft.get("document", self._empty_document()) if document is None else document
        try:
            normalized = normalize_config_document(source)
            # This validates the complete source document before staging it.
            load_config_document(normalized)
        except Exception as exc:
            raise _safe_problem(exc, "Provider/model configuration is invalid") from None
        self._draft = {"providers": copy.deepcopy(providers), "document": copy.deepcopy(normalized)}
        self._validation_cache = None
        self._render_snapshot = None
        self._provider_editor_ids.clear()
        self._model_editor_ids.clear()
        self._probe_overlay.clear()

    def _set_raw(self, data: Mapping[str, Any]) -> None:
        from ...config.load import load_config_document, normalize_config_document

        document = data.get("document")
        if document is None:
            config_text = data.get("config", data.get("config_text", data.get("raw_yaml", data.get("text"))))
            disabled_text = data.get("disabled", data.get("disabled_text"))
            if not isinstance(config_text, str):
                raise DomainError("Provider/model YAML must be text")
            document = {"config": config_text, "disabled": disabled_text}
        try:
            normalized = normalize_config_document(document)
            loaded = load_config_document(normalized)
        except Exception as exc:
            raise _safe_problem(exc, "Provider/model configuration is invalid") from None
        self._draft = {"providers": copy.deepcopy(loaded["providers"]), "document": copy.deepcopy(loaded["document"])}
        self._validation_cache = None
        self._render_snapshot = None
        self._provider_editor_ids.clear()
        self._model_editor_ids.clear()
        self._probe_overlay.clear()

    def _import_selected(self, data: Mapping[str, Any]) -> None:
        """Stage an explicitly selected external config through its existing parser."""

        source = data.get("path")
        if not isinstance(source, str) or not source:
            raise DomainError("Select a provider configuration file")
        try:
            from .. import external_provider_import

            self._stage_import_result(external_provider_import.import_explicit(Path(source)))
        except DomainError:
            raise
        except Exception as exc:
            raise _safe_problem(exc, "Provider configuration could not be imported") from None

    def _stage_import_result(self, imported: object) -> None:
        providers = imported.get("providers") if isinstance(imported, Mapping) else None
        if not isinstance(providers, list):
            raise DomainError("Provider configuration could not be imported")
        self._replace_draft(providers)
        summary = imported.get("summary", {}) if isinstance(imported, Mapping) else {}
        self._last_operation = {
            "operation": "import",
            "summary": redact(summary) if isinstance(summary, Mapping) else {},
        }

    def _import_codex_current(self) -> None:
        try:
            from .. import external_provider_import

            self._stage_import_result(external_provider_import.import_codex_current())
        except DomainError:
            raise
        except Exception as exc:
            raise _safe_problem(exc, "Provider configuration could not be imported") from None

    def _import_claude_current(self) -> None:
        try:
            from .. import external_provider_import

            self._stage_import_result(external_provider_import.import_claude_current())
        except DomainError:
            raise
        except Exception as exc:
            raise _safe_problem(exc, "Provider configuration could not be imported") from None

    def _import_link(self, link: str) -> None:
        try:
            from .. import external_provider_import

            self._stage_import_result(external_provider_import.import_link(link))
        except DomainError:
            raise
        except Exception as exc:
            raise _safe_problem(exc, "Provider configuration could not be imported") from None

    @staticmethod
    def _provider_api_base(provider: Mapping[str, Any]) -> str:
        """Get the provider's effective base without projecting it to clients."""

        base = _environment_text(provider.get("api_base"))
        if base:
            return base
        models = provider.get("models", [])
        if isinstance(models, Sequence) and not isinstance(models, (str, bytes, bytearray)):
            for model in models:
                if not isinstance(model, Mapping):
                    continue
                candidate = _environment_text(model.get("api_base"))
                if candidate:
                    return candidate
        return ""

    @classmethod
    def _provider_credential(
        cls,
        provider: Mapping[str, Any],
        api_key_name: str | None = None,
    ) -> tuple[str, str]:
        """Choose one named Bearer credential without returning it to callers."""

        def credential_value(value: object) -> str:
            if not isinstance(value, str):
                return ""
            text = value.strip()
            if not text.startswith("os.environ/"):
                return text
            variable = text.removeprefix("os.environ/").strip()
            return _environment_reference(variable)

        keys = cls._provider_api_keys(provider)
        if api_key_name is not None:
            selected_name = cls._api_key_name(api_key_name)
            key_index = cls._api_key_index(keys, selected_name)
            value = credential_value(keys[key_index].get("value"))
            if not value:
                raise DomainError("The selected API key has no value")
            return selected_name, value

        direct = credential_value(provider.get("api_key"))
        if direct:
            credential = direct
            matching_names = [
                str(item.get("name", "")).strip()
                for item in keys
                if credential_value(item.get("value")) == credential
            ]
            selected_name = "default" if "default" in matching_names else (matching_names[0] if matching_names else "")
            return selected_name, credential

        configured: list[tuple[str, str]] = []
        for item in keys:
            value = credential_value(item.get("value"))
            if not value:
                continue
            configured.append((str(item.get("name", "")).strip(), value))
        for name, value in configured:
            if name == "default":
                return name, value
        return configured[0] if configured else ("", "")

    @classmethod
    def _model_endpoint(cls, api_base: str) -> str | None:
        """Normalize an OpenAI-compatible base to its model-list endpoint."""

        root = service_root(normalize_configured_api_base(api_base))
        return f"{root}/v1/models" if isinstance(root, str) and root else None

    @classmethod
    def _model_responses_compaction_capabilities(
        cls,
        item: Mapping[str, Any],
    ) -> dict[str, bool]:
        """Extract the explicit per-model compaction opt-in.

        Reads only declared boolean keys (canonical first, then the unified
        alias) from the record or its capability containers. Absence means
        "unknown", never "supported".
        """

        capabilities: dict[str, bool] = {}
        visited: set[int] = set()

        def visit(container: object, depth: int = 0) -> None:
            if not isinstance(container, Mapping) or depth > 2 or id(container) in visited:
                return
            visited.add(id(container))
            for key in cls._RESPONSES_COMPACTION_CAPABILITY_ALIASES:
                if key not in container:
                    continue
                parsed = explicit_bool(container.get(key))
                if parsed is not None:
                    capabilities.setdefault(
                        cls._RESPONSES_COMPACTION_CAPABILITY_ALIASES[key],
                        parsed,
                    )
            if depth >= 2:
                return
            for key in cls._WEB_SEARCH_CAPABILITY_CONTAINERS:
                nested = container.get(key)
                if isinstance(nested, Mapping):
                    visit(nested, depth + 1)

        visit(item)
        return capabilities

    @classmethod
    def _model_web_search_capabilities(
        cls,
        item: Mapping[str, Any],
    ) -> dict[str, bool]:
        capabilities: dict[str, bool] = {}
        marker_found = False
        visited: set[int] = set()

        def visit(container: object, depth: int = 0) -> None:
            nonlocal marker_found
            if not isinstance(container, Mapping) or depth > 2 or id(container) in visited:
                return
            visited.add(id(container))
            for source_key, target_key in cls._WEB_SEARCH_CAPABILITY_ALIASES.items():
                if source_key not in container:
                    continue
                parsed = explicit_bool(container.get(source_key))
                if parsed is not None:
                    # Prefer a canonical/top-level declaration over aliases
                    # or nested copies when a gateway repeats the field.
                    capabilities.setdefault(target_key, parsed)
            for key in cls._WEB_SEARCH_CAPABILITY_LISTS:
                values = container.get(key)
                if not isinstance(values, list):
                    continue
                for value in values:
                    marker = value
                    if isinstance(value, Mapping):
                        marker = value.get("type")
                        if marker is None and key != "tools":
                            marker = value.get("name", value.get("id"))
                    if not isinstance(marker, str):
                        continue
                    normalized = marker.strip().lower().replace("-", "_").replace(":", "_")
                    if normalized in cls._WEB_SEARCH_CAPABILITY_MARKERS:
                        marker_found = True
            if depth >= 2:
                return
            for key in cls._WEB_SEARCH_CAPABILITY_CONTAINERS:
                nested = container.get(key)
                if isinstance(nested, Mapping):
                    visit(nested, depth + 1)

        visit(item)
        if marker_found and "supports_web_search" not in capabilities:
            capabilities["supports_web_search"] = True
        return capabilities

    @classmethod
    def _model_image_metadata(cls, item: Mapping[str, Any]) -> dict[str, Any]:
        """Keep the provider's live image-model contract, when published.

        OpenRouter-compatible catalogs expose this through ``architecture`` and
        ``supported_parameters``.  Other gateways sometimes use the same
        fields at the top level.  This is deliberately a small allowlist: the
        catalog is provider input, not an arbitrary object to persist into the
        user's configuration.
        """

        architecture = item.get("architecture")
        architecture = architecture if isinstance(architecture, Mapping) else {}
        modalities = item.get("modalities")
        modalities = modalities if isinstance(modalities, Mapping) else {}
        input_modalities = architecture.get("input_modalities", modalities.get("input"))
        output_modalities = architecture.get("output_modalities", modalities.get("output"))
        if not isinstance(input_modalities, list):
            input_modalities = []
        if not isinstance(output_modalities, list):
            output_modalities = []
        model_type = str(item.get("type") or "").strip().lower()
        is_image = (
            model_type == "image"
            or "image" in {str(value).strip().lower() for value in output_modalities}
            or "image" in str(architecture.get("modality") or "").lower().split("->")[-1]
        )
        if not is_image:
            return {}

        metadata: dict[str, Any] = {"type": "image"}
        for key, values in (
            ("input_modalities", input_modalities),
            ("output_modalities", output_modalities),
        ):
            normalized = [
                str(value).strip()
                for value in values[:16]
                if isinstance(value, str) and value.strip()
            ]
            if normalized:
                metadata[key] = normalized

        supported = item.get("supported_parameters")
        if isinstance(supported, list):
            values = [
                str(value).strip()
                for value in supported[:128]
                if isinstance(value, str) and value.strip()
            ]
            if values:
                metadata["supported_parameters"] = list(dict.fromkeys(values))

        defaults = item.get("default_parameters")
        if isinstance(defaults, Mapping):
            safe_defaults: dict[str, Any] = {}
            for key, value in list(defaults.items())[:64]:
                if not isinstance(key, str) or not key.strip():
                    continue
                if isinstance(value, (str, int, float, bool)) or value is None:
                    safe_defaults[key.strip()] = value
            if safe_defaults:
                metadata["default_parameters"] = safe_defaults

        for key in ("id", "canonical_slug", "canonical_model_id", "name", "last_updated"):
            value = item.get(key)
            if isinstance(value, str) and value.strip():
                metadata[key] = value.strip()
        return metadata

    @classmethod
    def _model_catalog(
        cls,
        payload: object,
    ) -> tuple[list[str], dict[str, dict[str, Any]], dict[str, int], list[str]] | None:
        from ..model_contexts import payload_states_video_generation

        if not isinstance(payload, Mapping) or payload.get("error") or payload.get("success") is False:
            return None
        data = payload.get("data")
        if not isinstance(data, list):
            return None
        candidates: list[str] = []
        capabilities: dict[str, dict[str, Any]] = {}
        windows: dict[str, int] = {}
        video_models: list[str] = []
        seen: set[str] = set()
        for item in data:
            value = item.get("id") if isinstance(item, Mapping) else item
            if not isinstance(value, str):
                continue
            candidate = REDACT_TEXT(value.strip())
            if not candidate or len(candidate) > 256 or any(ord(char) < 32 for char in candidate):
                continue
            window = cls._model_listing_window(item) if isinstance(item, Mapping) else None
            if window is not None:
                windows.setdefault(candidate, window)
            if isinstance(item, Mapping) and payload_states_video_generation(item):
                video_models.append(candidate)
            metadata = (
                {
                    **cls._model_web_search_capabilities(item),
                    **cls._model_responses_compaction_capabilities(item),
                    **cls._model_codex_persistent_capabilities(item),
                }
                if isinstance(item, Mapping)
                else {}
            )
            image_metadata = (
                cls._model_image_metadata(item)
                if isinstance(item, Mapping)
                else {}
            )
            if image_metadata:
                metadata["image_model_metadata"] = image_metadata
            if metadata:
                # Some gateways repeat an id while attaching capability
                # metadata only to one of the records. Merge missing fields
                # across duplicates, while keeping the first explicit value
                # deterministic if records disagree.
                existing_metadata = capabilities.setdefault(candidate, {})
                for key, parsed in metadata.items():
                    existing_metadata.setdefault(key, parsed)
            if candidate in seen:
                continue
            seen.add(candidate)
            candidates.append(candidate)
            if len(candidates) >= cls._MAX_MODEL_CANDIDATES:
                break
        if data and not candidates:
            return None
        return candidates, capabilities, windows, video_models

    @staticmethod
    def _model_codex_persistent_capabilities(item: Mapping[str, Any]) -> dict[str, Any]:
        declared = codex_persistent_declaration(item)
        if declared:
            return declared
        for key in ("model_info", "capabilities"):
            nested = item.get(key)
            if isinstance(nested, Mapping) and (declared := codex_persistent_declaration(nested)):
                return declared
        return {}

    @classmethod
    def _model_listing_window(cls, item: Mapping[str, Any]) -> int | None:
        """The context window one ``/v1/models`` record states, if it states one.

        The spellings are the ones the context registry already reads out of a
        public model record, so one JSON vocabulary has one reading in this
        app.  A listing that states nothing answers ``None``: an absent window
        is not a zero, and the pane draws no row for it.
        """

        limits = item.get("limit")
        limits = limits if isinstance(limits, Mapping) else {}
        return (
            _positive_int(item.get("context_window"))
            or _positive_int(item.get("contextWindow"))
            or _positive_int(item.get("context_length"))
            or _positive_int(item.get("max_input_tokens"))
            or _positive_int(limits.get("context"))
            or _positive_int(limits.get("input"))
        )

    def _fetch_provider_models(
        self,
        provider: Mapping[str, Any],
        provider_id: str,
        api_key_name: str | None = None,
        *,
        account_headers: Mapping[str, str] | None = None,
    ) -> dict[str, Any]:
        """Fetch one standard `/v1/models` list without exposing remote details."""

        selected_key_name, credential = self._provider_credential(provider, api_key_name)
        api_base = self._provider_api_base(provider)
        endpoint = self._model_endpoint(api_base)
        summary: dict[str, Any] = {
            "operation": "fetch_models",
            "provider_id": provider_id,
            "protocols": [self._MODEL_LIST_PROTOCOL],
        }
        if selected_key_name:
            summary["api_key_name"] = selected_key_name
        if endpoint is None:
            return {
                **summary,
                "available": False,
                "detail": "The provider model endpoint is not configured",
                "models": [],
                "model_count": 0,
            }

        headers = browser_request_headers()
        if account_headers:
            headers.update(account_headers)
        if tasks := tasks_url(normalize_configured_api_base(api_base)):
            if not credential:
                return {
                    **summary, "available": False, "attempts": 0,
                    "detail": "The provider task endpoint requires an API key",
                    "models": [], "model_count": 0,
                }
            if documentation := documentation_url(tasks):
                endpoint = documentation
            else:
                endpoint = tasks + "/__young_router_protocol_probe__"
                headers["X-Card-Key"] = credential
            summary["protocols"] = [self._IMAGE_PROBE_SURFACE, self._VIDEO_PROBE_SURFACE]
        elif credential:
            if infer_api_surface(api_base) == "anthropic":
                # Anthropic-compatible roots authenticate with the Messages
                # wire's own header.  MiniMax's documented list endpoint under
                # ``/anthropic`` accepts ``X-Api-Key`` and answered Bearer with
                # a rejection, so the wizard could not list its models even
                # though the same key and base served Messages.
                headers["X-Api-Key"] = credential
                headers.setdefault("anthropic-version", "2023-06-01")
            else:
                headers["Authorization"] = f"Bearer {credential}"
        # The request owns the endpoint and credential selected before lending
        # the lane. Edits during the read cannot redirect this credential.
        with self._io_gate():
            result = self._read_provider_models(endpoint, headers, summary)
        # Only publish a completed listing, never a worker's late reply after
        # the read deadline. The pane and proxy share this registry cache.
        if video_models := result.pop("video_models", None):
            self._context_registry().remember_video_generator(video_models)
        if image_models := result.pop("image_models", None):
            self._context_registry().remember_image_generator(image_models)
        return result

    def _read_provider_models(self, endpoint: str, headers: Mapping[str, str], summary: dict[str, Any]) -> dict[str, Any]:
        try:
            return run_bounded_remote_read(
                lambda: self._read_provider_models_once(endpoint, headers, summary),
                timeout=self._MODEL_LIST_WALL_TIMEOUT_SECONDS,
            )
        except RemoteReadDeadlineExceeded:
            return {
                **summary,
                "available": False,
                "attempts": 1,
                "timed_out": True,
                "detail": "The provider model endpoint exceeded the 15-second listing deadline",
                "models": [],
                "model_count": 0,
            }
        except RemoteReadCapacityExceeded:
            return {
                **summary,
                "available": False,
                "attempts": 0,
                "detail": "The provider model endpoint is busy with other catalog reads",
                "models": [],
                "model_count": 0,
            }

    def _read_provider_models_once(self, endpoint: str, headers: Mapping[str, str], summary: dict[str, Any]) -> dict[str, Any]:
        request = urllib.request.Request(endpoint, headers=headers, method="GET")
        # A user-triggered listing is one upstream read.  Returning a transport
        # failure directly keeps one press from silently issuing more GETs.
        status: int | None = None
        body = b""
        attempts = 1
        try:
            # Keep credential-bearing requests isolated from ambient proxies
            # and reject redirects before an Authorization header can travel.
            with isolated_http_opener().open(request, timeout=self._MODEL_LIST_TIMEOUT_SECONDS) as response:
                status = getattr(response, "status", None)
                if status is None:
                    status = response.getcode()
                body = response.read(self._MAX_MODEL_LIST_BYTES + 1)
        except urllib.error.HTTPError as exc:
            if "X-Card-Key" in headers and is_missing_task(exc.code, exc.read(4096)):
                return {
                    **summary, "available": True, "attempts": attempts,
                    "detail": "Card task API recognized; enter task names manually",
                    "models": [], "model_count": 0,
                }
            return {
                **summary,
                "available": False,
                "attempts": attempts,
                "detail": "The provider model endpoint rejected the request",
                "models": [],
                "model_count": 0,
            }
        except Exception:
            return {
                **summary,
                "available": False,
                "attempts": attempts,
                "detail": "The provider model endpoint is unavailable",
                "models": [],
                "model_count": 0,
            }

        if not isinstance(status, int) or status < 200 or status >= 300 or len(body) > self._MAX_MODEL_LIST_BYTES:
            return {
                **summary,
                "available": False,
                "attempts": attempts,
                "detail": "The provider model endpoint returned an invalid response",
                "models": [],
                "model_count": 0,
            }
        task_api = tasks_url(endpoint)
        if task_api and documentation_url(task_api):
            modes = documented_task_models(body, task_api)
            if not modes:
                return {
                    **summary, "available": False, "attempts": attempts,
                    "detail": "The public task API reference did not contain a recognized model table",
                    "models": [], "model_count": 0,
                }
            return {
                **summary,
                "available": True,
                "attempts": attempts,
                "detail": "Public asynchronous task models discovered",
                "models": list(modes),
                "model_count": len(modes),
                "video_models": [name for name, mode in modes.items() if mode == "video_generation"],
                "image_models": [name for name, mode in modes.items() if mode == "image_generation"],
            }
        try:
            catalog = self._model_catalog(json.loads(body.decode("utf-8")))
        except (UnicodeDecodeError, json.JSONDecodeError):
            catalog = None
        if catalog is None:
            return {
                **summary,
                "available": False,
                "attempts": attempts,
                "detail": "The provider model endpoint returned an invalid model list",
                "models": [],
                "model_count": 0,
            }
        candidates, model_capabilities, model_windows, video_models = catalog
        public_image_metadata = self._public_image_metadata(candidates)
        for candidate in candidates:
            public_metadata = public_image_metadata.get(candidate)
            if not public_metadata:
                continue
            existing = model_capabilities.setdefault(candidate, {})
            existing.setdefault("image_model_metadata", public_metadata)
        result = {
            **summary,
            "available": True,
            "attempts": attempts,
            "detail": "Provider model list fetched",
            "models": candidates,
            "model_count": len(candidates),
        }
        if model_capabilities:
            result["model_capabilities"] = model_capabilities
        if video_models:
            result["video_models"] = video_models
        # A listing that states each model's window is a second place an
        # upstream publishes one, and it arrives with the same answer that
        # names the models.  Remembering it here lets the route report the
        # number its own upstream stated instead of an inferred one.
        if model_windows:
            result["model_windows"] = model_windows
        return result

    def _fetch_models(self, data: Mapping[str, Any]) -> dict[str, Any]:
        pending = data.get("pending_provider")
        if isinstance(pending, Mapping):
            self._last_operation = self._fetch_pending_provider_models(pending)
            return self._last_operation
        index = self._provider_index(data)
        provider = self._draft["providers"][index]
        if not isinstance(provider, Mapping):
            raise DomainError("The selected provider is unavailable")
        auth_kind = str(self._provider_auth_state(provider).get("kind", ""))
        if auth_kind in managed_adapters.catalog_auth_kinds():
            # A service that mints its own slot owns its roster the same way it
            # owns the models an account import brings: the adapter publishes the
            # catalog, and a ``/v1/models`` read against a reference this Core
            # holds is a read of the wrong address (it resolves only while this
            # process has published the worker's port).  So this is that same
            # catalog read, under the operation name the pane reads it by.
            catalog_provider = managed_adapters.catalog_provider_id(auth_kind)
            if catalog_provider:
                self._service_catalog_operation(
                    str(data.get("provider", "")) or catalog_provider, refresh=True
                )
                return self._last_operation
        account_ref = str(data.get("account_ref", "") or "").strip()
        if account_ref:
            # 获取模型 on a signed-in account asks that account, not the
            # provider's address: the roster it can serve is the one its own
            # login grants, and no API key speaks for it.
            provider_id = self._safe_provider(provider, index)["id"]
            editor_id = self._editor_id(provider)
            with self._io_gate():
                summary = self._fetch_account_models(provider, provider_id, account_ref)
            current = self._draft["providers"][self._provider_index({"provider_id": editor_id})]
            if account_ref not in {entry["ref"] for entry in self._provider_accounts(current)}:
                raise DomainError("The selected account is no longer available")
            self._last_operation = summary
            return summary
        api_key_name = self._api_key_name(data["api_key_name"]) if "api_key_name" in data else None
        editor_id = self._editor_id(provider)
        endpoint = self._provider_api_base(provider)
        credential = self._provider_credential(provider, api_key_name)
        summary = self._fetch_provider_models(
            provider,
            self._safe_provider(provider, index)["id"],
            api_key_name,
        )
        current = self._draft["providers"][self._provider_index({"provider_id": editor_id})]
        if (self._provider_api_base(current) != endpoint
                or self._provider_credential(current, api_key_name) != credential
                or self._provider_auth_state(current) != self._provider_auth_state(provider)):
            raise DomainError("The provider connection changed while its model list was loading")
        if summary.get("model_windows"):
            self._remember_listing_windows(editor_id, summary["model_windows"])
        self._last_operation = summary
        return summary

    _CHATGPT_MODELS_ENDPOINT = "https://chatgpt.com/backend-api/codex/models"
    # The roster answers only a caller that names the client it is, and it reads
    # that claim as a *gate*: a version older than the client itself lists
    # silently answers `{"models": []}`, which is indistinguishable from an
    # account that serves nothing.  The claim is therefore the installed
    # client's own version (see `native_codex_client_version`), and a machine
    # that ships no client keeps the floor the endpoint accepts at all.
    _CHATGPT_CLIENT_VERSION_FLOOR = "0.100.0"

    @classmethod
    def _chatgpt_client_version(cls) -> str:
        """The version the roster is asked under.

        The installed Codex client states it; a host with no client, and a
        client older than the roster endpoint serves at all, keep the floor.
        """

        from ..native_codex_catalog import native_codex_client_version

        installed = native_codex_client_version()
        if not installed:
            return cls._CHATGPT_CLIENT_VERSION_FLOOR
        try:
            older = tuple(int(part) for part in installed.split("-", 1)[0].split(".")) < tuple(
                int(part) for part in cls._CHATGPT_CLIENT_VERSION_FLOOR.split(".")
            )
        except ValueError:
            return cls._CHATGPT_CLIENT_VERSION_FLOOR
        return cls._CHATGPT_CLIENT_VERSION_FLOOR if older else installed

    def _fetch_account_models(
        self,
        provider: Mapping[str, Any],
        provider_id: str,
        account_ref: str,
    ) -> dict[str, Any]:
        """List the models one signed-in ChatGPT account may serve.

        A ChatGPT login does not answer ``/v1/models`` with an API key; it
        answers its own roster endpoint as that account.
        """

        summary: dict[str, Any] = {
            "operation": "fetch_models",
            "provider_id": provider_id,
            "account_ref": account_ref,
            "protocols": [self._MODEL_LIST_PROTOCOL],
        }
        credential = self._auth_manager().chatgpt_request_credential(account_ref)
        token = credential.get("access_token", "")
        if not token:
            return {
                **summary,
                "available": False,
                "detail": "The OpenAI account is not signed in",
                "models": [],
                "model_count": 0,
            }
        headers = browser_request_headers()
        headers["Authorization"] = f"Bearer {token}"
        account_id = credential.get("account_id", "")
        if account_id:
            headers["chatgpt-account-id"] = account_id
        endpoint = f"{self._CHATGPT_MODELS_ENDPOINT}?client_version={self._chatgpt_client_version()}"
        request = urllib.request.Request(endpoint, headers=headers, method="GET")
        def read_account_catalog() -> tuple[int | None, bytes]:
            with isolated_http_opener().open(request, timeout=self._MODEL_LIST_TIMEOUT_SECONDS) as response:
                status = getattr(response, "status", None)
                if status is None:
                    status = response.getcode()
                body = response.read(self._MAX_MODEL_LIST_BYTES + 1)
            return status, body

        try:
            status, body = run_bounded_remote_read(
                read_account_catalog,
                timeout=self._MODEL_LIST_WALL_TIMEOUT_SECONDS,
            )
        except RemoteReadDeadlineExceeded:
            return {
                **summary,
                "available": False,
                "timed_out": True,
                "detail": "The account model endpoint exceeded the 15-second listing deadline",
                "models": [],
                "model_count": 0,
            }
        except RemoteReadCapacityExceeded:
            return {
                **summary,
                "available": False,
                "detail": "The account model endpoint is busy with other catalog reads",
                "models": [],
                "model_count": 0,
            }
        except urllib.error.HTTPError as exc:
            return {
                **summary,
                "available": False,
                "detail": f"The account answered {exc.code}",
                "models": [],
                "model_count": 0,
            }
        except Exception:
            return {
                **summary,
                "available": False,
                "detail": "The OpenAI account is unreachable",
                "models": [],
                "model_count": 0,
            }
        if status != 200:
            return {
                **summary,
                "available": False,
                "detail": f"The account answered {status}",
                "models": [],
                "model_count": 0,
            }
        if len(body) > self._MAX_MODEL_LIST_BYTES:
            return {
                **summary,
                "available": False,
                "detail": "The account model endpoint returned an invalid response",
                "models": [],
                "model_count": 0,
            }
        try:
            payload = json.loads(body.decode("utf-8", "replace"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return {
                **summary,
                "available": False,
                "detail": "The account model list could not be read",
                "models": [],
                "model_count": 0,
            }
        entries = payload.get("models") if isinstance(payload, Mapping) else None
        names: list[str] = []
        capabilities: dict[str, dict[str, Any]] = {}
        for entry in entries if isinstance(entries, list) else []:
            if not isinstance(entry, Mapping):
                continue
            for field in ("slug", "id", "model"):
                value = entry.get(field)
                if isinstance(value, str) and value.strip():
                    name = value.strip()
                    if name not in names:
                        names.append(name)
                    if declared := codex_persistent_declaration(entry, codex_roster=True):
                        capabilities.setdefault(name, declared)
                    break
        return {
            **summary,
            "available": True,
            "detail": "Account model list fetched" if names else "This account lists no models",
            "models": names,
            "model_count": len(names),
            **({"model_capabilities": capabilities} if capabilities else {}),
        }

    def _fetch_pending_provider_models(self, pending: Mapping[str, Any]) -> dict[str, Any]:
        """List one not-yet-created provider's models from its staged key.

        The wizard discovers models before it creates the provider: the
        address and key arrive as one throwaway provider description, and the
        credential is the key staged under the wizard's own token.  Nothing
        of it reaches the draft, so a listing that fails leaves no record.
        """

        token = str(pending.get("pending_api_key", "")).strip()
        api_base = str(pending.get("api_base", "")).strip()
        if not token or not api_base:
            raise DomainError("The staged provider is unavailable")
        key_name = self._api_key_name(pending.get("api_key_name"))
        credential = self._pending_provider_credential(token, key_name)
        if credential is None:
            raise DomainError("The staged API key has no value")
        transient = {
            "name": str(pending.get("name", "")).strip() or key_name,
            "api_base": api_base,
            "api_keys": [{"name": key_name, "value": credential}],
        }
        return self._fetch_provider_models(transient, token, key_name)

    def prepare_relay_model_list(self, data: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        """Stage the linked slot and capture the request target together."""

        raw_source = data.get("source")
        if not isinstance(raw_source, Mapping):
            raise DomainError("Relay API key is unavailable")
        credential = raw_source.get("api_key")
        if not isinstance(credential, str) or not credential.strip():
            raise DomainError("Relay API key is unavailable")
        provider_index = self._provider_index(data)
        provider = self._draft["providers"][provider_index]
        if not isinstance(provider, Mapping):
            raise DomainError("The selected provider is unavailable")
        provider_root = service_root(self._provider_api_base(provider))
        relay_root = service_root(raw_source.get("api_base"))
        if not provider_root or provider_root != relay_root:
            raise DomainError("Relay API key does not match the provider Base URL")

        imported = self._stage_provider_relay_key_import(
            {
                "provider_id": data.get("provider_id"),
                "source": raw_source,
                "api_key_name": raw_source.get("api_key_name", raw_source.get("name")),
            }
        )
        staged_provider = self._draft["providers"][provider_index]
        if not isinstance(staged_provider, Mapping):
            raise DomainError("The selected provider is unavailable")
        slot = next(key for key in self._provider_api_keys(staged_provider) if key["id"] == imported["slot_id"])
        return imported, {
            "provider_editor_id": self._editor_id(staged_provider),
            "api_base": self._provider_api_base(staged_provider),
            "slot": slot,
            "api_keys": [{"name": slot["name"], "value": credential.strip()}],
        }

    def read_relay_model_list(
        self,
        imported: Mapping[str, Any],
        target: Mapping[str, Any],
        *,
        account_headers: Mapping[str, str],
    ) -> dict[str, Any]:
        summary = self._fetch_provider_models(
            target, imported["provider_id"], imported["api_key_name"], account_headers=account_headers,
        )
        editor_id = target["provider_editor_id"]
        provider = self._draft["providers"][self._provider_index({"provider_id": editor_id})]
        slot = next((key for key in self._provider_api_keys(provider) if key["id"] == imported["slot_id"]), None)
        if (self._provider_api_base(provider) != target["api_base"] or slot is None
                or not self._same_relay_source(slot["source"], target["slot"]["source"])
                or slot["value"] not in {target["slot"]["value"], target["api_keys"][0]["value"]}):
            raise DomainError("The provider connection changed while its model list was loading")
        if summary.get("model_windows"):
            self._remember_listing_windows(editor_id, summary["model_windows"])
        summary["slot_id"] = imported["slot_id"]
        summary["imported"] = imported["imported"]
        summary["reused"] = imported["reused"]
        # The source the roster was read for, in the same secret-free shape the
        # slots carry.  A fetch that lands after the pane moved its key picker
        # would otherwise be indistinguishable from the key now on screen, and
        # the chooser showed one group's models under another group's name.
        summary["source"] = copy.deepcopy(imported["source"])
        self._last_operation = summary
        return summary

    @staticmethod
    def _wire_model_name(model: Mapping[str, Any]) -> str:
        value = str(model.get("litellm_model", "")).strip()
        if "/" in value:
            value = value.split("/", 1)[1]
        return value

    @classmethod
    def _model_api_base(
        cls,
        provider: Mapping[str, Any],
        model: Mapping[str, Any],
    ) -> str:
        # A model carries its service's base URL, often as the same
        # ``os.environ/`` reference the provider does: resolve it here, or the
        # probe would read the reference itself as an address.
        value = model.get("api_base")
        if isinstance(value, str) and value.strip():
            return _environment_text(value)
        return cls._provider_api_base(provider)

    @classmethod
    def _model_credential(
        cls,
        provider: Mapping[str, Any],
        model: Mapping[str, Any],
    ) -> tuple[str, str]:
        # The slot is the key this route answers with.  A name decides only when
        # the route states no slot, so a route bound by id is probed with its own
        # key's credential (and a stale name cannot make the probe measure
        # another key's material).
        key_id = str(model.get("provider_key_id", "")).strip()
        if key_id:
            for item in cls._provider_api_keys(provider):
                if str(item.get("id", "")).strip() == key_id:
                    return cls._provider_credential(provider, item["name"])
            raise DomainError("The selected provider key is unavailable")
        key_name = str(model.get("api_key_name", "")).strip()
        if key_name:
            return cls._provider_credential(provider, key_name)
        return cls._provider_credential(provider)

    @classmethod
    def _surface_probe(
        cls,
        *,
        surface: str,
        api_base: str,
        credential: str,
        model_name: str,
        timeout: float,
        account_id: str = "",
        image_via_chat: bool = False,
    ) -> dict[str, Any]:
        """Ask one surface whether this route answers there.

        ``account_id`` marks a probe sent as a signed-in ChatGPT account: that
        door speaks the Responses wire only, refuses a non-streaming request,
        and names the turn's account in its own header.  Everything else about
        the probe — request shape, status vocabulary, original request — is the
        same, so one implementation still answers for every route.
        """

        task_root = tasks_url(api_base)
        if task_root:
            endpoint = task_root + "/ping-connectivity-check"
            original_request = {
                "method": "GET",
                "url": endpoint,
                "headers": {"X-Card-Key": "[configured API key]"},
                "body": None,
            }
            result = {
                "surface": surface,
                "available": False,
                "status": "invalid_config" if not credential else "http_error",
                "original_request": original_request,
            }
            if not credential:
                return result
            request = urllib.request.Request(
                endpoint,
                headers={**browser_request_headers(), "X-Card-Key": credential},
                method="GET",
            )
            try:
                with isolated_http_opener().open(request, timeout=timeout) as response:
                    status = getattr(response, "status", None) or response.getcode()
                    body = response.read(4096)
            except urllib.error.HTTPError as exc:
                status, body = exc.code, exc.read(4096)
            except Exception as exc:
                return {**result, "status": cls._probe_failure_status(exc)}
            recognized = is_missing_task(status, body)
            return {
                **result,
                "available": recognized,
                "status": "ok" if recognized else cls._probe_status_for_http_error(
                    urllib.error.HTTPError(endpoint, status, "task probe", None, None)
                ),
            }

        root = service_root(api_base)
        account_backed = bool(account_id) and surface == "openai/responses"
        headers = browser_request_headers()
        headers["Content-Type"] = "application/json"
        if surface == "anthropic":
            # Ask the address the route is actually served at.  The Messages
            # base is not always the OpenAI base with another endpoint
            # appended — DeepSeek documents its Messages wire under
            # `/anthropic` — so this reads the same resolver the request
            # adapter uses instead of building a second URL here.
            endpoint = (
                api_base_for_surface(api_base, surface)
                if isinstance(root, str) and root
                else ""
            )
            headers["x-api-key"] = credential
            headers["anthropic-version"] = "2023-06-01"
            payload: dict[str, Any] = {
                "model": model_name,
                "max_tokens": 8,
                "messages": [{"role": "user", "content": "Reply with OK."}],
            }
        elif surface == "openai/chat":
            # Resolve the wire the same way the request adapter does.  A service
            # that publishes its two wires on sibling roots (MiniMax's
            # `/anthropic` base) does not answer Chat under the Messages root,
            # and the OpenAI base is the only address the service documents.
            chat_root = (
                api_base_for_surface(root, surface) if isinstance(root, str) and root else ""
            )
            endpoint = f"{chat_root}/chat/completions" if chat_root else ""
            headers["Authorization"] = f"Bearer {credential}"
            payload = {
                "model": model_name,
                "max_tokens": 8,
                "stream": False,
                "messages": [{"role": "user", "content": "Reply with OK."}],
            }
        elif surface == cls._IMAGE_PROBE_SURFACE:
            # The Images wire has no dry run: the cheapest honest question is
            # one small picture.  A route that answers it is a route whose
            # name, key, address and channel all work, which is exactly what
            # the three chat questions were failing to establish.
            endpoint = f"{root}/v1/images/generations" if isinstance(root, str) and root else ""
            headers["Authorization"] = f"Bearer {credential}"
            payload = {
                "model": model_name,
                "prompt": "A grey square on a white background.",
                "n": 1,
                "size": "1024x1024",
            }
        elif surface == cls._VIDEO_PROBE_SURFACE:
            # The Videos wire has no dry run either: the cheapest honest
            # question is one short clip.  A route that queues it is a route
            # whose name, key, address and channel all work.  The endpoint is
            # `/v1/videos` (the OpenAI Videos API LiteLLM mounts).  The first
            # question states only the prompt: stations disagree on resolution
            # tiers, durations, and which families demand a reference asset, so
            # each model's own defaults are the widest accepted body.  A family
            # that refuses it names the missing parameter and the retry adds
            # exactly that field.
            endpoint = f"{root}/v1/videos" if isinstance(root, str) and root else ""
            headers["Authorization"] = f"Bearer {credential}"
            payload = {
                "model": model_name,
                "prompt": "A grey square on a white background.",
            }
        else:
            responses_root = (
                api_base_for_surface(root, surface) if isinstance(root, str) and root else ""
            )
            endpoint = (
                # The account door has no `/v1` segment: its base already ends
                # at the resource root the adapter appends `responses` to.
                f"{root}/responses"
                if account_backed and isinstance(root, str) and root
                else f"{responses_root}/responses" if responses_root else ""
            )
            headers["Authorization"] = f"Bearer {credential}"
            payload = (
                # The account door states the turn as a list of items, keeps no
                # stored turn (`store: false`), and answers only a stream; it
                # also refuses any budget below 16.
                {
                    "model": model_name,
                    "input": [
                        {
                            "type": "message",
                            "role": "user",
                            "content": [{"type": "input_text", "text": "Reply with OK."}],
                        }
                    ],
                    "max_output_tokens": cls._CHATGPT_MODEL_PROBE_MAX_OUTPUT_TOKENS,
                    "store": False,
                    "stream": True,
                    "instructions": "Reply with OK.",
                }
                if account_backed
                else {
                    "model": model_name,
                    "max_output_tokens": 8,
                    "stream": False,
                    "input": "Reply with OK.",
                }
            )
            if account_backed:
                headers["chatgpt-account-id"] = account_id
                headers["Accept"] = "text/event-stream"

        original_request = {
            "method": "POST",
            "url": endpoint,
            "headers": {
                "Accept": "text/event-stream" if account_backed else "application/json",
                "Content-Type": "application/json",
                **({"anthropic-version": "2023-06-01"} if surface == "anthropic" else {}),
            },
            "body": copy.deepcopy(payload),
        }

        def result(available: bool, status: str) -> dict[str, Any]:
            return {
                "surface": surface,
                "available": available,
                "status": status,
                "original_request": original_request,
            }

        if not endpoint or not credential or not model_name:
            return result(False, "invalid_config")

        request = urllib.request.Request(
            endpoint,
            data=json.dumps(payload, separators=(",", ":")).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        # The Images wire is the one answer whose size is the answer: a
        # 1024x1024 PNG is megabytes of base64, so reading it under the chat
        # probe's ceiling would call a working generator's picture an oversized
        # invalid response.  Only the first chunk is read, and only for the
        # status and the envelope -- the picture itself is never held, so an
        # answer longer than that chunk is expected here rather than an error.
        image_surface = surface == cls._IMAGE_PROBE_SURFACE
        video_surface = surface == cls._VIDEO_PROBE_SURFACE
        image_via_chat = bool(image_via_chat) and surface == "openai/chat"
        body_limit = (
            cls._IMAGE_PROBE_READ_BYTES + 1
            if image_surface
            else cls._VIDEO_PROBE_READ_BYTES + 1
            if video_surface
            else cls._IMAGE_CHAT_PROBE_READ_BYTES + 1
            if image_via_chat
            else cls._MAX_MODEL_PROBE_BYTES + 1
        )
        status: int | None = None
        body = b""
        video_retries = 0
        attempt = 0
        while attempt < cls._MODEL_PROBE_ATTEMPTS:
            try:
                with isolated_http_opener().open(
                    request,
                    timeout=timeout,
                ) as response:
                    status = getattr(response, "status", None)
                    if status is None:
                        status = response.getcode()
                    body = response.read(body_limit)
                break
            except urllib.error.HTTPError as exc:
                # Video families name the parameter their defaults will not
                # supply: wan's per-second billing wants a duration, vidu wants
                # a reference image and aspect ratio, omni-v2v a reference
                # video.  Add exactly the field the refusal names and ask once
                # more; every other family answered the plain prompt.
                retry_fields = (
                    cls._video_probe_retry_fields(exc)
                    if video_surface and video_retries < 2
                    else None
                )
                if retry_fields:
                    additions = {
                        key: value
                        for key, value in retry_fields.items()
                        if key not in payload
                    }
                    if additions:
                        video_retries += 1
                        payload = {**payload, **additions}
                        original_request["body"] = copy.deepcopy(payload)
                        request = urllib.request.Request(
                            endpoint,
                            data=json.dumps(payload, separators=(",", ":")).encode("utf-8"),
                            headers=headers,
                            method="POST",
                        )
                        continue
                return result(False, cls._probe_status_for_http_error(exc, account_backed=account_backed))
            except Exception as exc:
                failure = cls._probe_failure_status(exc)
                attempt += 1
                if attempt >= cls._MODEL_PROBE_ATTEMPTS or not cls._probe_transport_retryable(exc):
                    return result(False, failure)
                time.sleep(cls._MODEL_PROBE_RETRY_DELAY_SECONDS)
        oversized = len(body) > body_limit - 1 and not image_surface and not video_surface and not image_via_chat
        if not isinstance(status, int) or not 200 <= status < 300 or oversized:
            return result(False, "http_error")
        if account_backed:
            # A streamed answer: any `response.created` is the route accepting
            # the turn, and a stream that opens with an error event is not.
            text = body.decode("utf-8", "replace")
            if "event: response.created" in text or '"type":"response.created"' in text.replace(" ", ""):
                return result(True, "ok")
            return result(False, "invalid_response")
        if surface == cls._IMAGE_PROBE_SURFACE:
            # An Images answer is mostly the picture itself, and this read
            # stops well before it ends.  The envelope is what the probe asks
            # about -- the created image list every implementation starts
            # with -- so the answer is judged on that marker rather than on a
            # JSON document this read deliberately cut in half.
            head = body.decode("utf-8", "replace")
            if '"error"' in head[:512]:
                return result(False, "invalid_response")
            usable = '"data"' in head or '"b64_json"' in head or '"url"' in head
            return result(usable, "ok" if usable else "invalid_response")
        if surface == cls._VIDEO_PROBE_SURFACE:
            # A Videos answer is a queued task envelope: an id, a status, and
            # the model that accepted it.  A relay that refuses the model
            # answers an error envelope or a non-2xx status and is reported as
            # such; a task envelope is the route accepting the job.
            head = body.decode("utf-8", "replace")
            if '"error"' in head[:512]:
                return result(False, "invalid_response")
            try:
                decoded = json.loads(head)
            except json.JSONDecodeError:
                decoded = None
            if isinstance(decoded, Mapping):
                usable = bool(decoded.get("id") or decoded.get("task_id")) and (
                    str(decoded.get("object", "")).strip() == "video"
                    or "status" in decoded
                    or "task_id" in decoded
                )
                return result(usable, "ok" if usable else "invalid_response")
            usable = '"id"' in head or '"task_id"' in head
            return result(usable, "ok" if usable else "invalid_response")
        if image_via_chat:
            # The picture itself is the payload; the envelope every chat
            # implementation starts with is what this question asks about.
            head = body.decode("utf-8", "replace")
            if '"error"' in head[:512]:
                return result(False, "invalid_response")
            usable = '"choices"' in head
            return result(usable, "ok" if usable else "invalid_response")
        try:
            decoded = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            decoded = None
        if not isinstance(decoded, Mapping) or isinstance(decoded.get("error"), Mapping):
            return result(False, "invalid_response")
        if surface == "openai/chat":
            usable = isinstance(decoded.get("choices"), list)
        elif surface == "anthropic":
            usable = isinstance(decoded.get("content"), list)
        else:
            usable = any(key in decoded for key in ("id", "output", "output_text"))
        return result(usable, "ok" if usable else "invalid_response")

    #: The speed probe asks one question with a fixed answer budget.  Long
    #: enough that the measurement is about sustained generation rather than
    #: the first token, short enough that the whole probe is a few seconds.
    _SPEED_PROBE_MAX_TOKENS = 128
    _SPEED_PROBE_PROMPT = "Count from 1 to 60, separated by single spaces."
    _SPEED_PROBE_ATTEMPTS = 2

    def _model_probe_timeout_seconds(self) -> float:
        """The first-event budget this deployment gives a real request."""

        raw = os.environ.get(self._MODEL_PROBE_TIMEOUT_ENV, "").strip()
        if raw:
            try:
                return max(1.0, float(raw))
            except ValueError:
                pass
        configured = runtime_setting_text(
            self._MODEL_PROBE_TIMEOUT_SETTING_KEY, path=self.runtime_settings_path
        )
        return max(1.0, float(configured)) if configured else self._MODEL_PROBE_TIMEOUT_SECONDS

    # ------------------------------------------------------------------
    # Token throughput
    #
    # 测速 is a question any route can be asked: how fast does this one emit
    # output.  It is its own row in the menu, so nothing here decides by the
    # model's name that a press means a rate - the press states it.
    #
    # The measurement speaks exactly one protocol - the route's own
    # recommendation, read from the two fields the pane shows rather than
    # invented beside them - and the availability question that protocol would
    # otherwise be asked is not asked again: the speed run *is* evidence that
    # the surface answers, so a second round of requests would add time to the
    # press and nothing to the answer.  A surface this app cannot write a
    # request for keeps the ordinary probe; inventing one would measure this
    # code instead of the route.
    # ------------------------------------------------------------------

    @classmethod
    def _speed_test_protocol(cls, model: Mapping[str, Any]) -> str:
        """The one protocol a speed press is measured on.

        The protocol the route's own mode names, read from the field the pane
        draws: 指定协议 (``fixed``) shows the interface protocol the route is
        pinned to, and 自动适配 (``fallback``) shows the backup it answers with
        when the client's own wire is refused - both are the same field, so both
        are one protocol.  One press is one protocol: two numbers under one
        button would be two answers to a question asked once.

        A surface this app's probe matrix does not carry - a managed worker's
        own wire, the Images endpoint - returns the empty string, and the
        caller keeps the ordinary availability probe for that route.
        """

        declared = str(model.get("upstream_url_surface", "")).strip()
        inferred = infer_upstream_fallback_surface(model.get("litellm_model"))
        # The first surface of the probe's own priority list, and deliberately
        # the same rule stated twice: ``fixed`` answers on the wire the pane's
        # interface protocol names, while ``fallback`` answers on the wire its
        # family serves first and keeps the declared one as the backup.  Reading
        # the same two fields the matrix ranks is what keeps this reading and
        # the availability finding describing one route instead of disagreeing
        # about which protocol is "the" protocol.
        # A declared surface this app cannot write a chat request for - the
        # Images wire - is final: the route answers there, and the name's family
        # says nothing about a generator.  Falling through to the family here
        # would measure a chat wire the route refuses by design.
        if declared and declared not in cls._PROBE_SURFACES:
            return ""
        # The declared surface *is* what the mode names: the pane draws it under
        # 指定协议 when the mode is fixed and under 备用协议 when it follows the
        # client, so it is the one protocol this press is about in either mode.
        # A route whose field was never written is served by its name's family,
        # and taking that answer keeps the reading on a protocol instead of
        # falling back to the three-surface availability probe.
        surface = declared or inferred
        return surface if surface in cls._PROBE_SURFACES else ""

    @classmethod
    def _speed_test_window_seconds(cls) -> float:
        """The measurement window this host runs, clamped to the stated band."""

        raw = os.environ.get(cls._SPEED_TEST_WINDOW_ENV, "").strip()
        window = cls._SPEED_TEST_WINDOW_SECONDS
        if raw:
            try:
                window = float(raw)
            except ValueError:
                window = cls._SPEED_TEST_WINDOW_SECONDS
        return min(
            max(window, cls._SPEED_TEST_MIN_WINDOW_SECONDS),
            cls._SPEED_TEST_MAX_WINDOW_SECONDS,
        )

    def _speed_test_run(
        self,
        *,
        protocol: str,
        api_base: str,
        credential: str,
        model_name: str,
        account_id: str = "",
    ) -> dict[str, Any]:
        """Stream output on one protocol and report the token rate it arrives at.

        The rate is output tokens divided by the seconds spent emitting them,
        and three choices make that number mean what it says.

        The clock starts on the first content event, never on the request: a
        route's first tokens arrive after the prompt has been read, and a rate
        averaged across that wait reports how busy the queue was rather than how
        fast the model is.

        The run keeps asking for another turn until the window closes.  A model
        that finishes a paragraph in two seconds has emitted one answer, not
        been measured for two seconds, and a rate taken across that answer
        reports its length rather than the route's speed.  Each round is one
        streamed request, and the reading sums what the rounds emitted over the
        time they spent emitting - the prefill between rounds is not generation
        and does not enter the denominator.

        Both ends are bounded, by two different clocks.  The wait for the first
        token is bounded by the probe's own first-event budget: a reasoning
        route prefills for tens of seconds before it says anything, and that
        wait is the reading's ``first_token_seconds``, not a timeout.  Once
        output starts, the generation window opens and the reading stops at its
        close, reporting what the route had emitted; a route that emits nothing
        before the *wait* budget closes is silence, which is the timeout the
        availability probe also reports.

        The token count is the one the upstream states for its own output.  Chat
        and Messages both offer it on the final event, which is why the request
        asks for it; a stream that states none is counted here instead, and the
        result says which of the two the number came from, because an estimate
        and a stated count are not the same claim.
        """

        checked_at = (
            datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        )
        window = self._speed_test_window_seconds()
        result: dict[str, Any] = {
            "status": "unavailable",
            "protocol": protocol,
            "surface": protocol,
            "target": model_name or None,
            "output_token_count_per_second": None,
            "output_token_count": 0,
            "first_token_seconds": None,
            "counted_by": "",
            "seconds": 0.0,
            "window_seconds": round(window, 1),
            "rounds": 0,
            "sample": "",
            "detail": "",
            "checked_at": checked_at,
        }
        root = service_root(api_base)
        if (
            protocol not in self._PROBE_SURFACES
            or not isinstance(root, str)
            or not root
            or not credential
            or not model_name
        ):
            # Nothing to ask, which is the finding the availability probe
            # reports for an incomplete route.  It must keep that name, or the
            # pane would report the route as slow when it is not configured.
            result["status"] = "invalid_config"
            result["detail"] = (
                "This route has no chat wire a speed reading can measure"
                if not protocol
                else "The route names no protocol this run can measure"
            )
            return result
        request = self._speed_test_request(
            protocol=protocol,
            root=root,
            credential=credential,
            model_name=model_name,
            account_id=account_id,
        )
        result["original_request"] = {
            "method": request["method"],
            "url": request["url"],
            "headers": copy.deepcopy(request["display_headers"]),
            "body": copy.deepcopy(request["body"]),
        }
        payload = json.dumps(request["body"], separators=(",", ":")).encode("utf-8")
        started = time.monotonic()
        # Two clocks, not one.  The *wait* for the first output is bounded by
        # the probe's own first-event budget, because a reasoning route prefills
        # for 15-25 s before it says anything and a window pinned to the request
        # closed before the first token: every run on such a route read as a
        # timeout, and the button never produced a number.  The *window* is the
        # generation window the copy promises - six seconds of output speed - so
        # it starts on the first content token.  Both ends stay bounded: the
        # wait cannot outlast the same budget the availability probe gives a
        # first event, and generation cannot outlast the window.
        wait_budget = self._model_probe_timeout_seconds()
        deadline: float | None = None
        window_shared = False
        # Each round contributes one count, and a round's own count is its
        # upstream state when it made one and this side's tally when it did
        # not.  The two are never added together: a statement of the round's
        # output already includes every token that arrived in it.
        arrived = 0
        tokens_counted = 0
        counted_by_upstream = True
        seconds_emitting = 0.0
        burst_detected = False
        text: list[str] = []
        rounds = 0
        retries = 0
        ended_by_itself = False
        ttft_seconds: float | None = None
        failure_status = ""
        failure_detail = ""

        def record_round(
            round_arrived: int, round_stated: int, round_span: float | None
        ) -> None:
            """Add one round's count and flag a buffered flush.

            A route that waits for the complete answer and then replays its
            saved deltas over the drain states thousands of tokens while the
            first-to-last delta span is about a second.  No real model turns
            out that many tokens a second; the rate is the buffer emptying, so
            the reading is kept as a burst with no generation speed.  A round
            that contributed no tokens (an empty timed-out round) leaves the
            source label alone: what did arrive came from whichever count
            stated it.
            """

            nonlocal arrived, tokens_counted, counted_by_upstream
            nonlocal seconds_emitting, burst_detected
            arrived += round_arrived
            round_count = round_stated or round_arrived
            if not round_count:
                return
            tokens_counted += round_count
            counted_by_upstream = counted_by_upstream and bool(round_stated)
            if round_span is None:
                return
            seconds_emitting += max(round_span, 0.0)
            if (
                round_span <= 0.0
                or round_count / round_span > self._SPEED_TEST_MAX_STREAM_RATE
            ):
                burst_detected = True

        while rounds < self._SPEED_TEST_MAX_ROUNDS:
            now = time.monotonic()
            # Before the first token the press is waiting, not measuring: the
            # budget is the probe's first-event one.  Afterwards it is the
            # window, which is the promise the reading was asked for.
            remaining = (
                wait_budget - (now - started)
                if deadline is None
                else deadline - now
            )
            if remaining <= 0:
                break
            rounds += 1
            http_request = urllib.request.Request(
                request["url"],
                data=payload,
                headers=request["headers"],
                method="POST",
            )
            round_first: float | None = None
            round_last: float | None = None
            round_text: list[str] = []
            round_stated = 0
            round_ended = False
            try:
                # The socket budget is whatever clock is running: the wait
                # budget before the first token, the generation window after
                # it.  A stall must be measured as silence inside the clock
                # that is running, or a route that answers nothing would hold
                # the button for minutes to prove what the clock already
                # proved.
                with isolated_http_opener().open(
                    http_request, timeout=max(1.0, remaining)
                ) as response:
                    for piece, usage, reasoning in self._speed_test_events(response):
                        now = time.monotonic()
                        round_stated = max(round_stated, usage)
                        if ttft_seconds is None and rounds == 1 and (reasoning or piece.strip()):
                            ttft_seconds = max(now - started, 0.0)
                        if piece:
                            round_text.append(piece)
                            text.append(piece)
                            if round_first is None:
                                round_first = now
                                if not window_shared:
                                    # First output of the run: the wait is
                                    # over, so the generation window opens
                                    # here and gives this route the full
                                    # measurement the reading promises.
                                    window_shared = True
                                    deadline = now + window
                            round_last = now
                        # The window is the stop condition, not the model's own
                        # end of turn: reading past it would report a rate the
                        # press did not promise to wait for.  ``deadline`` is
                        # set by the first token, so this test only fires once
                        # generation has actually started.
                        if deadline is not None and now >= deadline:
                            break
                    else:
                        # The stream ended without the window cutting it: the
                        # answer is complete, and whether it carried output is a
                        # fact about the route rather than about silence.  A
                        # ``for`` that ran to completion takes this branch; one
                        # left by ``break`` does not.
                        round_ended = True
            except urllib.error.HTTPError as exc:
                record_round(self._count_tokens("".join(round_text)), round_stated, None)
                failure_status = self._probe_status_for_http_error(
                    exc, account_backed=bool(account_id)
                )
                failure_detail = (
                    f"The upstream answered HTTP {exc.code} to the speed test"
                )
                break
            except Exception as exc:
                round_span = (
                    max(round_last - round_first, 0.0)
                    if round_first is not None and round_last is not None
                    else None
                )
                record_round(
                    self._count_tokens("".join(round_text)), round_stated, round_span
                )
                first_failure = self._probe_failure_status(exc)
                # A dropped TLS handshake is this edge's habit, not a verdict
                # about the route, and nothing was measured by it: asking again
                # reports the number the round would have.  Every other failure
                # ends the reading, and one that happened after tokens arrived
                # keeps them.
                if (
                    round_first is None
                    and retries + 1 < self._MODEL_PROBE_ATTEMPTS
                    and self._probe_transport_retryable(exc)
                ):
                    retries += 1
                    rounds -= 1
                    time.sleep(self._MODEL_PROBE_RETRY_DELAY_SECONDS)
                    continue
                failure_status = first_failure
                failure_detail = (
                    "The route stopped answering during the measurement"
                    if arrived
                    else "The route did not answer the speed test"
                    if first_failure != "refused"
                    else "The connection was refused before the first token"
                )
                break
            # One round's text is counted as one string, not one delta at a
            # time: a tokenizer asked about each fragment separately starts a
            # new encoding every time, and the sum of those is not the count of
            # the text they make.
            round_span = (
                max(round_last - round_first, 0.0)
                if round_first is not None and round_last is not None
                else None
            )
            record_round(
                self._count_tokens("".join(round_text)), round_stated, round_span
            )
            ended_by_itself = ended_by_itself or round_ended
            if burst_detected or (
                deadline is not None and time.monotonic() >= deadline
            ):
                break
        finished = time.monotonic()
        result["rounds"] = rounds
        result["sample"] = "".join(text)[:160]
        result["first_token_seconds"] = (
            round(ttft_seconds, 3) if ttft_seconds is not None else None
        )
        if not arrived:
            # No token arrived at all.  A failure keeps its own name; a stream
            # that ended by itself carried an empty answer, while one the window
            # had to cut was silent.  None of the three is a speed, so no rate is
            # reported for any of them.
            result["status"] = failure_status or (
                "invalid_response" if ended_by_itself else "timeout"
            )
            result["detail"] = failure_detail or (
                "The answer ended without any output to measure"
                if ended_by_itself
                else "No output arrived before the first-token budget closed"
            )
            result["seconds"] = round(finished - started, 3)
            return result
        tokens = tokens_counted
        result["counted_by"] = "upstream" if counted_by_upstream else "estimate"
        # The denominator is the time the rounds spent emitting, not the wall
        # clock: the prefill between rounds is not generation, and including it
        # would report a number that depends on how many rounds happened to fit.
        if burst_detected or seconds_emitting <= 0.0:
            # Output arrived, but all at once: there is no generation window to
            # divide by, and a rate taken over a millisecond floor is a number
            # about this side's clock rather than the route's speed.  The wait
            # and the count are still real, so they are what gets reported.
            result["status"] = "ok"
            result["first_token_seconds"] = (
                round(ttft_seconds, 3) if ttft_seconds is not None else None
            )
            result["output_token_count"] = tokens
            result["counted_by"] = "upstream" if counted_by_upstream else "estimate"
            result["seconds"] = round(seconds_emitting, 3)
            result["detail"] = (
                f"Measured {tokens} output tokens; they arrived in one burst, "
                "so no generation rate can be read from them"
            )
            if failure_status:
                result["detail"] += f"; the stream ended early ({failure_status})"
            return result
        seconds = seconds_emitting
        result["status"] = "ok"
        result["output_token_count"] = tokens
        result["seconds"] = round(seconds, 3)
        result["output_token_count_per_second"] = round(tokens / seconds, 1)
        result["detail"] = f"Measured {tokens} output tokens in {seconds:.1f}s on {protocol}"
        if failure_status:
            result["detail"] += f"; the stream ended early ({failure_status})"
        return result

    @classmethod
    def _speed_test_request(
        cls,
        *,
        protocol: str,
        root: str,
        credential: str,
        model_name: str,
        account_id: str = "",
    ) -> dict[str, Any]:
        """The one streamed request that asks for output to measure.

        Every surface is asked the same question in its own shape, and every
        shape states ``stream: true``: a non-streamed answer arrives as one blob
        whose arrival time is the whole answer's latency, not the rate it was
        produced at.  The budget is a ceiling rather than a target - the window
        is what ends the run - so it only has to outlast a fast route's window.
        """

        account_backed = bool(account_id) and protocol == "openai/responses"
        headers = browser_request_headers()
        headers["Content-Type"] = "application/json"
        headers["Accept"] = "text/event-stream"
        if protocol == "anthropic":
            endpoint = api_base_for_surface(root, protocol)
            headers["x-api-key"] = credential
            headers["anthropic-version"] = "2023-06-01"
            payload: dict[str, Any] = {
                "model": model_name,
                "max_tokens": cls._SPEED_TEST_MAX_OUTPUT_TOKENS,
                "stream": True,
                "messages": [{"role": "user", "content": cls._SPEED_TEST_PROMPT}],
            }
        elif protocol == "openai/chat":
            endpoint = f"{api_base_for_surface(root, protocol)}/chat/completions"
            headers["Authorization"] = f"Bearer {credential}"
            payload = {
                "model": model_name,
                "max_tokens": cls._SPEED_TEST_MAX_OUTPUT_TOKENS,
                "stream": True,
                # The upstream's own count is the authority on how many tokens
                # it produced; without this the count is this side's estimate.
                "stream_options": {"include_usage": True},
                "messages": [{"role": "user", "content": cls._SPEED_TEST_PROMPT}],
            }
        else:
            # The account door has no ``/v1`` segment: its base already ends at
            # the resource root the adapter appends ``responses`` to.
            responses_root = api_base_for_surface(root, protocol)
            endpoint = (
                f"{root}/responses" if account_backed else f"{responses_root}/responses"
            )
            headers["Authorization"] = f"Bearer {credential}"
            # Every Responses route carries ``instructions``.  A bare string
            # ``input`` with no instructions let hanbao's sub2api path sit
            # silent for ~100 s and then flush the whole saved answer in one
            # burst, so the speed press could only ever read the drain as
            # thousands of tokens a second (live, 2026-12-22).  Stating the
            # task keeps that route on its ordinary token-by-token stream; the
            # non-account branch keeps the bare-string input it has always sent
            # so a relay that only implements that form is untouched.
            payload = (
                {
                    "model": model_name,
                    "input": [
                        {
                            "type": "message",
                            "role": "user",
                            "content": [
                                {"type": "input_text", "text": cls._SPEED_TEST_PROMPT}
                            ],
                        }
                    ],
                    "max_output_tokens": max(16, cls._SPEED_TEST_MAX_OUTPUT_TOKENS),
                    "store": False,
                    "stream": True,
                    "instructions": cls._SPEED_TEST_INSTRUCTIONS,
                }
                if account_backed
                else {
                    "model": model_name,
                    "max_output_tokens": cls._SPEED_TEST_MAX_OUTPUT_TOKENS,
                    "stream": True,
                    "instructions": cls._SPEED_TEST_INSTRUCTIONS,
                    "input": cls._SPEED_TEST_PROMPT,
                }
            )
            if account_backed:
                headers["chatgpt-account-id"] = account_id
        return {
            "method": "POST",
            "url": endpoint,
            # What is actually sent, credential included: this is the one the
            # run hands to the opener.
            "headers": dict(headers),
            # What the pane draws, which is the same request without the
            # credential.  The two are separate keys because they were one, and
            # the sanitized copy being the only one made every speed test go out
            # unauthenticated and read as "the upstream answered 401".
            "display_headers": {
                "Accept": "text/event-stream",
                "Content-Type": "application/json",
                **({"anthropic-version": "2023-06-01"} if protocol == "anthropic" else {}),
            },
            "body": payload,
        }

    @classmethod
    def _speed_test_events(cls, response: Any) -> Any:
        """Yield ``(text, reported_total)`` for each event that carries either.

        One reader covers all three wires because all three answer server-sent
        events: an OpenAI Chat stream names its deltas under ``choices``, a
        Messages stream under ``delta``, and a Responses stream under ``delta``
        beside a typed event name.  ``reported_total`` is the upstream's own
        count of the output it has produced so far, which is preferred over the
        count made here because the model's tokenizer is the authority on how
        many tokens it emitted; a stream that states none leaves the count to
        this side.  An event shape nothing here recognizes contributes nothing
        and ends nothing, so an unfamiliar envelope costs the reading rather
        than the press.
        """

        while True:
            raw = response.readline()
            if not raw:
                return
            line = raw.decode("utf-8", "replace").strip()
            if not line:
                continue
            if not line.startswith("data:"):
                # ``event:``, ``id:``, ``retry:`` and the blank line between
                # events carry no tokens; the ``data:`` line is the payload.
                continue
            data = line[len("data:"):].strip()
            if not data:
                continue
            if data == "[DONE]":
                return
            try:
                event = json.loads(data)
            except json.JSONDecodeError:
                continue
            if not isinstance(event, Mapping):
                continue
            if isinstance(event.get("error"), Mapping):
                return
            usage = cls._speed_test_reported_tokens(event)
            piece = cls._speed_test_delta_text(event)
            reasoning = cls._speed_test_delta_text(event, reasoning=True)
            if piece or usage or reasoning:
                yield piece, usage, bool(reasoning.strip())
            if str(event.get("type", "")).strip() in {
                "response.completed",
                "response.failed",
                "response.incomplete",
                "message_stop",
            }:
                return

    @staticmethod
    def _speed_test_reported_tokens(event: Mapping[str, Any]) -> int:
        """The answer-token count the upstream states in one event, if any.

        ``output_tokens`` and ``completion_tokens`` include the model's hidden
        reasoning tokens.  The reading is of the answer text, so the reasoning
        part the OpenAI shapes break out in their details block is subtracted;
        a count with no breakdown is kept whole.
        """

        candidates: list[Any] = [event.get("usage")]
        response = event.get("response")
        if isinstance(response, Mapping):
            candidates.append(response.get("usage"))
        message = event.get("message")
        if isinstance(message, Mapping):
            candidates.append(message.get("usage"))
        delta = event.get("delta")
        if isinstance(delta, Mapping):
            candidates.append(delta.get("usage"))
        for usage in candidates:
            if not isinstance(usage, Mapping):
                continue
            for key, details_key in (
                ("output_tokens", "output_tokens_details"),
                ("completion_tokens", "completion_tokens_details"),
            ):
                value = usage.get(key)
                if isinstance(value, int) and not isinstance(value, bool) and value > 0:
                    reasoning = 0
                    details = usage.get(details_key)
                    if isinstance(details, Mapping):
                        raw = details.get("reasoning_tokens")
                        if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
                            reasoning = raw
                    return max(value - reasoning, 0)
        return 0

    @staticmethod
    def _speed_test_delta_text(event: Mapping[str, Any], *, reasoning: bool = False) -> str:
        """The text one streamed event contributes, across the three wires."""

        kind = str(event.get("type", "")).strip()
        responses_types = (
            {"response.reasoning_summary_text.delta", "response.reasoning_text.delta"}
            if reasoning else {"response.output_text.delta"}
        )
        if kind in responses_types or kind == "content_block_delta":
            value = event.get("delta")
            if isinstance(value, str):
                return value if kind in responses_types else ""
            if isinstance(value, Mapping):
                text = value.get("thinking" if reasoning else "text")
                if isinstance(text, str):
                    return text
            return ""
        blocks = event.get("choices")
        if isinstance(blocks, Sequence) and not isinstance(blocks, (str, bytes, bytearray)):
            parts: list[str] = []
            for block in blocks:
                if not isinstance(block, Mapping):
                    continue
                delta = block.get("delta")
                if not isinstance(delta, Mapping):
                    continue
                keys = ("reasoning_content", "reasoning") if reasoning else ("content",)
                for key in keys:
                    content = delta.get(key)
                    if isinstance(content, str):
                        parts.append(content)
            if parts:
                return "".join(parts)
        return ""

    @staticmethod
    def _count_tokens(text: str) -> int:
        """The output-token count of a piece of streamed text.

        The upstream's own usage is the authority and is preferred wherever a
        stream states one; this is the fallback for the streams that state none
        - relaying a token count is optional in both the Chat and the Messages
        shapes, and a route that omits it would otherwise report no rate at all.
        ``tiktoken`` is the estimate every other counting seam in this app uses,
        and a build that cannot load it falls back to the four-characters rule
        rather than failing the measurement: the number is a reading, and one of
        the right order of magnitude still answers the question.
        """

        global _SPEED_TEST_ENCODER
        if not text:
            return 0
        try:
            import tiktoken

            if _SPEED_TEST_ENCODER is None:
                _SPEED_TEST_ENCODER = tiktoken.get_encoding("o200k_base")
            return max(1, len(_SPEED_TEST_ENCODER.encode(text, disallowed_special=())))
        except Exception:
            return max(1, round(len(text) / 4))

    @staticmethod
    def _probe_failure_status(error: BaseException) -> str:
        """Name a failed probe request for what it was.

        A closed, reset or refused connection means the peer rejected the
        request - the pane must say "rejected", never "no response". Only a
        request that was accepted and then stayed silent is a timeout. Anything
        unclassifiable keeps the umbrella status.
        """

        def timed_out(value: object) -> bool:
            return isinstance(value, (TimeoutError, socket.timeout))

        def rejected(value: object) -> bool:
            return isinstance(
                value,
                (
                    ConnectionError,
                    http.client.RemoteDisconnected,
                    ssl.SSLError,
                    ssl.SSLEOFError,
                    socket.gaierror,
                ),
            )

        if timed_out(error):
            return "timeout"
        if isinstance(error, urllib.error.URLError):
            reason = getattr(error, "reason", None)
            if timed_out(reason):
                return "timeout"
            return "refused" if rejected(reason) else "network_error"
        return "refused" if rejected(error) else "network_error"

    @classmethod
    def _probe_transport_retryable(cls, error: BaseException) -> bool:
        """A rejected connection is transient; a silent one is the answer.

        Relay edges reset a fresh diagnostic client's first connection, and the
        next attempt answers immediately - that is worth one retry. A request
        that was accepted and then went silent is a slow or stalled route, and
        retrying it only doubles the wait before the same verdict.
        """

        return cls._probe_failure_status(error) == "refused"

    @classmethod
    def _probe_status_for_http_error(
        cls, error: urllib.error.HTTPError, *, account_backed: bool = False
    ) -> str:
        """Name one rejected probe for what the upstream actually refused.

        A 403 is only a refused credential when it says so.  A free lane whose
        upstream blocks the egress answers 403 with a permission body that
        names no key (``LANE_LOCKED``: "this isn't related to your account"),
        and reporting that as ``auth_error`` told the pane to look at a key
        that was never the problem.  A credential failure the upstream spells
        out still keeps its own name, so a real rejection is not softened.

        An account-backed route has one more refusal to state: the account
        answered, but not with that model.  A signed-in ChatGPT account serves
        its own roster, and a route naming anything else is a route this
        account does not offer — a fact about the route, not about the wire,
        the key, or the address.
        """

        code = error.code
        if code == 400 and account_backed and cls._probe_body_names_missing_model(error):
            return "model_unavailable"
        if code in {401, 403}:
            return (
                "egress_blocked"
                if cls._probe_body_names_no_credential_fault(error)
                else "auth_error"
            )
        return (
            "unsupported"
            if code in {404, 405}
            else "rate_limited"
            if code == 429
            else "http_error"
        )

    @staticmethod
    def _video_probe_retry_fields(error: urllib.error.HTTPError) -> dict[str, Any] | None:
        """The fields a rejected video probe's refusal asks the request to add.

        Stations validate the body before queuing: wan's per-second billing
        answers ``video_tariff_unavailable`` with "duration is required", while
        vidu and omni-v2v answer ``video_reference_required`` and name the
        missing reference parameter.  Only those explicit refusals earn a
        retry; a generic 400 is reported as it stands.
        """

        if error.code not in {400, 422}:
            return None
        try:
            body = error.read(ProvidersModelsDomain._MAX_MODEL_PROBE_BYTES + 1)
        except Exception:
            return None
        if not body:
            return None
        try:
            decoded = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return None
        if not isinstance(decoded, Mapping):
            return None
        candidates = [decoded]
        nested = decoded.get("error")
        if isinstance(nested, Mapping):
            candidates.append(nested)
        for candidate in candidates:
            code = str(candidate.get("code", "")).strip()
            error_type = str(candidate.get("type", "")).strip()
            param = str(candidate.get("param", "")).strip()
            message = str(candidate.get("message", "")).strip().casefold()
            tokens = {code, error_type}
            if "video_reference_required" in tokens or param in {
                "reference_image_urls",
                "reference_videos",
            }:
                if param == "reference_videos" or "参考视频" in message or "reference video" in message:
                    return {
                        "aspect_ratio": ProvidersModelsDomain._VIDEO_PROBE_ASPECT_RATIO,
                        "reference_videos": [
                            ProvidersModelsDomain._VIDEO_PROBE_REFERENCE_VIDEO_URL
                        ],
                    }
                return {
                    "aspect_ratio": ProvidersModelsDomain._VIDEO_PROBE_ASPECT_RATIO,
                    "reference_image_urls": [
                        ProvidersModelsDomain._VIDEO_PROBE_REFERENCE_URL
                    ],
                }
            if "duration is required" in message or "video_tariff_unavailable" in tokens:
                return {
                    "duration": ProvidersModelsDomain._VIDEO_PROBE_DURATION_SECONDS
                }
        return None

    @staticmethod
    def _probe_body_names_missing_model(error: urllib.error.HTTPError) -> bool:
        """Whether a rejected probe said the model is not served here."""

        try:
            body = error.read(ProvidersModelsDomain._MAX_MODEL_PROBE_BYTES + 1)
        except Exception:
            return False
        if not body:
            return False
        try:
            decoded = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return False
        payload = decoded.get("error") if isinstance(decoded, Mapping) else None
        return isinstance(payload, Mapping) and str(payload.get("code", "")).strip() == "model_not_found"

    @staticmethod
    def _probe_body_names_no_credential_fault(error: urllib.error.HTTPError) -> bool:
        """Whether a 403 body describes access rather than the credential.

        Read from the error's own body without letting it decide what the probe
        reports when it cannot be read: an undecodable body keeps the historical
        ``auth_error``, because a rejection this side could not read has not
        earned a specific name.
        """

        try:
            body = error.read(ProvidersModelsDomain._MAX_MODEL_PROBE_BYTES + 1)
        except Exception:
            return False
        if not body:
            return False
        try:
            decoded = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return False
        payload = decoded.get("error") if isinstance(decoded, Mapping) else None
        if not isinstance(payload, Mapping):
            return False
        # The upstream's permission vocabulary: a lane the egress cannot enter,
        # a region that is refused, or an explicit denial.  A wrong or expired
        # key answers with an authentication type instead and keeps auth_error.
        return str(payload.get("type", "")).strip() == "permission_error"

    @classmethod
    def _degradation_timeout_seconds(cls) -> float:
        raw = os.environ.get(cls._DEGRADATION_PROBE_TIMEOUT_ENV, "").strip()
        if raw:
            try:
                return max(1.0, float(raw))
            except ValueError:
                pass
        return cls._DEGRADATION_PROBE_TIMEOUT_SECONDS

    @classmethod
    def _context_probe_timeout_seconds(cls) -> float:
        raw = os.environ.get(cls._CONTEXT_PROBE_TIMEOUT_ENV, "").strip()
        if raw:
            try:
                return max(1.0, float(raw))
            except ValueError:
                pass
        return cls._CONTEXT_PROBE_TIMEOUT_SECONDS

    def _context_probe_window(
        self,
        provider: Mapping[str, Any],
        model: Mapping[str, Any],
    ) -> int | None:
        """The input size one press should ask first: the window it claims.

        Two numbers are claims about this route: the public model's declared
        window (the group's smallest declaration, the number the pane shows)
        and the window this route's own upstream catalog published.  Asking the
        claim first turns "does the route really take what it says?" into a
        single request; only a refusal falls back to the rungs below it.  The
        registry's fallback is deliberately not used here -- it is this app's
        own policy, not a claim by the route -- so a route that claims nothing
        is walked bottom-up.  The declaration is read from the group, not from
        this route's ``max_input_tokens``: the group writes it on one route and
        the pane still promises it for every route.
        """

        public_name = str(model.get("model_name", "")).strip()
        if public_name:
            try:
                declared = self._context_registry().declared_window_for(public_name)
            except Exception:
                declared = None
            if isinstance(declared, int) and not isinstance(declared, bool) and declared > 0:
                return declared
        return _positive_int(self._published_window(provider, model))

    def _context_probe_run(
        self,
        *,
        provider: Mapping[str, Any],
        model: Mapping[str, Any],
        api_base: str,
        credential: str,
        model_name: str,
        account_backed: bool = False,
    ) -> dict[str, Any]:
        """Measure the largest input this route accepts, in ladder rungs.

        The press is its own question: one ladder on one wire, not the
        availability matrix plus a ladder.  It reports the number the endpoint
        actually took rather than the window a catalog advertises, and a wire
        that refused the request keeps its own cause on the reading.  A route
        that only generates images holds no conversation to size, and a
        signed-in account speaks the Responses wire, which this ladder cannot.
        """

        checked_at = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        wire_name = self._wire_model_name(model)
        public_name = str(model.get("model_name", "")).strip()
        protocol = modelprint_adapter.protocol_for(wire_name or public_name, public_name)
        surface = self._degradation_requirements(protocol) if protocol else ""
        result: dict[str, Any] = {
            "status": "unavailable",
            "protocol": protocol,
            "surface": surface,
            "target": model_name or None,
            "accepted": None,
            "rejected": None,
            "ladder_top": None,
            "top": False,
            "value": "",
            "calls": 0,
            "cause": "",
            "detail": "",
            "checked_at": checked_at,
        }
        if self._serves_images(model):
            result["status"] = "skipped"
            result["detail"] = "An image route holds no conversation to size"
            return result
        if self._serves_video(model):
            result["status"] = "skipped"
            result["detail"] = "A video route holds no conversation to size"
            return result
        if not wire_name:
            result["status"] = "invalid_config"
            result["detail"] = "This route names no upstream model to measure"
            return result
        if protocol not in modelprint_adapter.PROTOCOLS:
            result["status"] = "skipped"
            result["detail"] = "This route's protocol has no context ladder"
            return result
        if account_backed:
            # The account door speaks the Responses wire only; there is no
            # chat/Messages address behind it for this ladder to ask.
            result["status"] = "skipped"
            result["detail"] = (
                "A signed-in account speaks the Responses wire, which has no context ladder"
            )
            return result
        root = service_root(api_base)
        if not isinstance(root, str) or not root:
            result["status"] = "invalid_config"
            result["detail"] = "The route address cannot be resolved for a context probe"
            return result
        if not credential or not model_name:
            result["status"] = "invalid_config"
            result["detail"] = "The route has no credential or upstream name to ask"
            return result
        # The ladder speaks the wire its protocol names: the chat endpoint for
        # an OpenAI-shaped route, the Messages endpoint (with the documented
        # sibling path for services like DeepSeek and MiniMax) for an Anthropic
        # one.  The resolver is the same one the request adapter and the matrix
        # use, so the press and the traffic it measures agree on the address.
        endpoint = (
            api_base_for_surface(api_base, "anthropic")
            if surface == "anthropic"
            else f"{api_base_for_surface(api_base, 'openai/chat')}/chat/completions"
        )
        if not endpoint:
            result["status"] = "invalid_config"
            result["detail"] = "The route's ladder wire has no address to ask"
            return result
        try:
            reading = modelprint_adapter.context_ceiling(
                api_base=root,
                api_key=credential,
                model=model_name,
                protocol=protocol,
                endpoint=endpoint,
                declared=self._context_probe_window(provider, model),
                timeout_seconds=self._context_probe_timeout_seconds(),
            )
        except (RuntimeError, ValueError) as exc:
            result["status"] = "error"
            result["detail"] = safe_exception_message(exc)
            return result
        for field in (
            "value",
            "accepted",
            "rejected",
            "ladder_top",
            "top",
            "cause",
            "detail",
            "calls",
        ):
            if field in reading:
                result[field] = reading[field]
        result["protocol"] = str(reading.get("protocol") or protocol)
        result["surface"] = surface
        cause = str(reading.get("cause") or "")
        if str(reading.get("status")) == "measured":
            result["status"] = "measured"
        elif cause in {"rate_limited", "network_error", "http_error"}:
            # The ladder stopped because the provider could not answer, not
            # because the input crossed a limit: saying "measured" with the
            # last rung would turn its load into a property of the model.
            result["status"] = cause
        else:
            result["status"] = "unavailable"
        return result

    def _reference_fingerprint(self, model: Mapping[str, Any]) -> Mapping[str, Any] | None:
        """The fingerprint one route recorded from an endpoint it trusts.

        modelprint is a black-box comparison: a route is named by whichever
        recorded fingerprint its token values match.  The staged tracker
        carries that for the models it follows, but it pins each of them to one
        provider -- a reseller's serving template is not the vendor's -- so a
        caller who verified the vendor's own endpoint once can record that
        fingerprint here and a route is compared against it instead.  The
        record is stored on the route it was captured for, which is what makes
        it survive a restart without this app inventing a global table.
        """

        value = model.get("reference_fingerprint")
        if not isinstance(value, Mapping):
            return None
        recorded = value.get("values")
        model_name = value.get("model")
        if not isinstance(recorded, Mapping) or not recorded:
            return None
        if not isinstance(model_name, str) or not model_name.strip():
            return None
        return {
            "model": model_name.strip(),
            "values": {str(key): item for key, item in recorded.items()},
        }

    def _precision_reference(self, model: Mapping[str, Any]) -> Mapping[str, Any] | None:
        """The single-token fingerprint one route recorded for the precision probe.

        A separate record from :meth:`_reference_fingerprint`: that one is the
        identity table's token-count vector, this one is a battery of one-token
        answer distributions.  Both are captured from an endpoint the caller
        trusts, and neither can stand in for the other, so they are stored under
        their own key and a route may carry one, both, or neither.
        """

        value = model.get("precision_reference")
        if not isinstance(value, Mapping):
            return None
        fingerprint = value.get("fingerprint")
        if not isinstance(fingerprint, Mapping):
            return None
        cells = fingerprint.get("cells")
        if not isinstance(cells, Mapping) or not cells:
            return None
        return {
            "model": str(value.get("model") or "").strip(),
            "fingerprint": dict(fingerprint),
        }

    def _degradation_requirements(self, protocol: str) -> str:
        """The surface a route must answer on for one protocol's probe.

        The probe table speaks one protocol per run, so a route that serves
        only another surface has nothing for it to measure.  The Gemini family
        has no surface in this app's probe matrix, so it carries no
        precondition; a protocol the table cannot speak has no plan at all.
        """

        return {"anthropic": "anthropic", "openai": "openai/chat"}.get(protocol, "")

    def _deep_probe_plan(
        self, model: Mapping[str, Any], surfaces: Sequence[str] | None = None
    ) -> dict[str, Any]:
        """Describe what the model detail pane's deep test will actually run.

        The plan answers two questions before anything is sent: which wire the
        probe will speak, and whether there is anything to compare the answer
        against.  The staged candidates can identify a known substitute even
        for a new advertised name.  When none fits, the scan reports that its
        evidence cannot identify the model.
        """

        wire_name = self._wire_model_name(model)
        public_name = str(model.get("model_name", "")).strip()
        # The probe table measures token counts and validation prose from a
        # chat completion, so a route that answers only the Images wire has
        # nothing for it to read.  Read through ``_serves_images`` so a name
        # newer than the bundled cost map -- known only from a past probe --
        # answers here too.
        if self._serves_images(model):
            return {
                "includes_degradation": False,
                "target": None,
                "protocol": "",
                "surface": "",
                "reason": "images",
            }
        if self._serves_video(model):
            return {
                "includes_degradation": False,
                "target": None,
                "protocol": "",
                "surface": "",
                "reason": "videos",
            }
        protocol = modelprint_adapter.protocol_for(wire_name, public_name)
        surface = self._degradation_requirements(protocol)
        # A Claude route is measured by the behavioural battery, not by the
        # fingerprint table: the table names a route from a staged baseline for
        # that exact model, and no staged table carries a Claude name newer
        # than its last revision -- the press would promise a verdict and then
        # report a skip on the routes a caller most wants measured.  The
        # battery compares the answers against their own exact values, so it
        # needs no baseline to stage and no reference to record first.
        if claude_bench_adapter.applies(wire_name) or claude_bench_adapter.applies(
            public_name
        ):
            bench = claude_bench_adapter.plan(model=wire_name or public_name)
            reachable = surfaces is None or not surface or surface in surfaces
            includes = bool(wire_name) and bench["includes_degradation"] and reachable
            return {
                "includes_degradation": includes,
                "target": bench["target"] if includes else None,
                "protocol": bench["protocol"] if includes else "",
                "surface": bench["surface"] if includes else "",
                "probes": list(bench["probes"]) if includes else [],
                "reason": "" if includes else (bench["reason"] or "protocol"),
                "engine": claude_bench_adapter.engine(),
                "precision_reference": self._precision_reference(model),
            }
        # The plan describes the deep test and nothing else.  It used to drop
        # itself when the route's name said "flash", because that route's press
        # was a speed measurement on this same wire and the scan would have been
        # the same requests asked twice.  Speed is now its own row that any route
        # can be asked for, and a speed press never runs the fingerprint layers,
        # so the two measurements are never one press: a "full" press is the one
        # that asks for both, and it means everything it says.  Reading the
        # route's name here would also have made the deep test a property of a
        # name instead of a property of the route's protocol.
        reachable = surfaces is None or not surface or surface in surfaces
        target = modelprint_adapter.plan_target(wire_name or public_name)
        reference = self._reference_fingerprint(model)
        plan = modelprint_adapter.plan(
            model=wire_name or public_name,
            api_base=None,
            reference_configured=reference is not None,
        )
        # A route with no upstream name has nothing to scan, whatever its
        # public alias resolves to.
        includes = bool(wire_name) and plan["includes_degradation"] and reachable
        return {
            "includes_degradation": includes,
            "target": target or None,
            "protocol": plan["protocol"] if includes else "",
            "surface": surface if includes else "",
            "probes": list(plan["probes"]) if includes else [],
            "reason": "" if includes else (plan["reason"] or "protocol"),
            # The engine the press will run is named before it runs, so a pane
            # states which measurement it is about to spend the user's requests
            # on instead of only naming it after the finding exists.
            "engine": modelprint_adapter.engine(),
            # A fingerprint recorded for the precision probe travels with the
            # plan so the probe does not have to re-read the model document, and
            # so a pane can say whether that second measurement is available.
            "precision_reference": self._precision_reference(model),
        }

    @staticmethod
    def _probe_not_run(plan: Mapping[str, Any], layer: str) -> dict[str, Any]:
        """The record for a measurement this press did not ask for.

        It is a distinct status rather than an empty one: a pane that showed
        "no fingerprint" for a check that was never requested would be
        reporting its own absence as a finding about the route.
        """

        return {
            "status": "not_run",
            "layer": layer,
            "target": plan.get("target"),
            "protocol": plan.get("protocol", ""),
            "label": None,
            "verdict": "",
            "score": None,
            "cause": "",
            "detail": "",
            # No engine was consulted, so no engine is named.  The IPC contract
            # types ``engine`` as an object that carries its name, and an empty
            # object is not one: the key is omitted instead of sent blank.
            "detectors": [],
            "brands": [],
            "candidates": [],
        }

    def _capture_precision_reference(
        self, *, api_base: str, credential: str, model_name: str
    ) -> dict[str, Any]:
        """Take the single-token distribution baseline this route is judged against.

        Kept apart from the comparison on purpose: a reference taken from the
        route under test would compare the route with itself and always agree,
        which is the one answer a dilution check must never give.  This records
        what the endpoint says *now* and labels it as such, so a caller decides
        whether that baseline is one it trusts — an official address is, a
        reseller's is the thing being questioned.
        """

        if not api_base or not credential or not model_name:
            return {"status": "unavailable", "detail": "This route has no address, key or upstream name"}
        try:
            reading = fingerprint_adapter.capture_reference(
                api_base=api_base,
                api_key=credential,
                model=model_name,
            )
        except fingerprint_adapter.ProbeOverBudget as exc:
            return {"status": "over_budget", "detail": safe_exception_message(exc)}
        except (fingerprint_adapter.FingerprintUnavailable, RuntimeError, ValueError) as exc:
            return {"status": "unavailable", "detail": safe_exception_message(exc)}
        fingerprint = reading.get("fingerprint")
        if not isinstance(fingerprint, Mapping):
            return {"status": "unavailable", "detail": "The probe returned no fingerprint"}
        return {
            "status": "captured",
            "fingerprint": fingerprint,
            "split_half_jsd": reading.get("split_half_jsd"),
            "self_consistent": reading.get("self_consistent"),
            "model": model_name,
            "captured_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        }

    def _degradation_probe(
        self,
        *,
        plan: Mapping[str, Any],
        api_base: str,
        credential: str,
        model_name: str,
        reference: Mapping[str, Any] | None = None,
        layers: Sequence[str] = ("identity",),
    ) -> dict[str, Any]:
        """Run the staged probe table once against this route and report it.

        ``layers`` names which of the two fingerprint measurements this press
        asked for.  They are separate because they answer different questions
        and cost different amounts: the identity table says which model
        answers, the precision battery says whether its weights are served at
        the precision the name implies.
        """

        checked_at = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        planned_target = plan.get("target")
        target = planned_target if isinstance(planned_target, str) and planned_target else None
        planned_protocol = plan.get("protocol")
        protocol = planned_protocol if isinstance(planned_protocol, str) else ""
        # The engine that will answer is the plan's, not a global default: a
        # Claude route is measured by the behavioural battery, and a pane that
        # printed "claude-bench" beside a modelprint finding (or the reverse)
        # would misname every route but one.
        planned_engine = plan.get("engine")
        engine = (
            dict(planned_engine)
            if isinstance(planned_engine, Mapping) and planned_engine.get("name")
            else modelprint_adapter.engine()
        )
        # The plan already named the engine that will answer, so which battery
        # runs is read from it rather than derived again from the route's name:
        # a second derivation is a second producer of one verdict, and the two
        # disagree for every plan written before a route was renamed -- or
        # built by hand, as a caller may.
        bench_applies = str(engine.get("name") or "") == "claude-bench"
        result: dict[str, Any] = {
            "status": "skipped",
            "target": target,
            "protocol": protocol,
            "label": None,
            "verdict": "",
            "score": None,
            "cause": "",
            "detail": "This route has no fingerprint to compare its answers against",
            "checked_at": checked_at,
            "engine": engine,
            "detectors": [],
            "brands": [],
            "candidates": [],
        }
        # A precision-only press does not need the identity plan: it compares
        # this endpoint against a baseline of its own, so a route the identity
        # table cannot name (or a build where the tables were never staged) can
        # still be checked for quantization.
        if not plan.get("includes_degradation") and "precision" not in layers:
            return result
        # The identity layer needs the staged tables; the precision layer does
        # not — it compares this endpoint against a baseline of its own, so it
        # can run in a build where the tables were never staged. Gating both on
        # the same condition made the precision probe silently unavailable for
        # a reason that had nothing to do with it.
        # A Claude route is measured by the battery, which carries its own
        # questions rather than reading a staged table: the "tables are not
        # staged" gate belongs to modelprint alone, and letting it stand here
        # would refuse the one engine that can measure a Claude name no table
        # carries.
        needs_tables = "identity" in layers and not bench_applies
        if needs_tables and not engine.get("available"):
            result["status"] = "unavailable"
            result["detail"] = "The probe tables are not staged in this build"
            return result
        root = service_root(api_base)
        if not isinstance(root, str) or not root:
            result["status"] = "error"
            result["detail"] = "The route address cannot be resolved for a scan"
            return result
        # The precision probe is a second, independent measurement: the
        # identity table says which model answers, this one asks whether the
        # weights behind it are served at the precision the name implies.  It
        # needs a fingerprint to compare against, so it runs only when one was
        # recorded for this route.
        precision_reference = plan.get("precision_reference")
        if (
            "precision" in layers
            and not (isinstance(precision_reference, Mapping) and precision_reference.get("fingerprint"))
        ):
            # Nothing to compare against.  A precision probe is a comparison, and
            # comparing a route with itself always agrees - the one answer a
            # dilution check must never give.  So this press records a baseline
            # and says so, and the comparison waits for a reference taken from an
            # address the caller trusts.  Capturing here (as an earlier version
            # did) made a first press compare the route to itself and report
            # "agree", which is worse than reporting nothing.
            captured = self._capture_precision_reference(
                api_base=root, credential=credential, model_name=model_name
            )
            result["precision_capture"] = captured
            result["precision"] = {
                "status": "captured" if captured.get("status") == "captured" else "unavailable",
                "detail": (
                    "Baseline recorded from this route; its next precision check compares against it"
                    if captured.get("status") == "captured"
                    else str(captured.get("detail") or "")
                ),
                "captured_at": captured.get("captured_at"),
            }
            if "identity" not in layers:
                return result
        if "precision" in layers and isinstance(precision_reference, Mapping) and precision_reference.get("fingerprint"):
            try:
                precision = fingerprint_adapter.verify(
                    api_base=root,
                    api_key=credential,
                    model=model_name,
                    reference=precision_reference["fingerprint"],
                    timeout_seconds=self._degradation_timeout_seconds(),
                )
            except fingerprint_adapter.ProbeOverBudget as exc:
                # The endpoint could not answer the probe set inside its budget.
                # That is a fact about the endpoint, not a failed check, so it
                # keeps its own status instead of reading as an error.
                precision = {"status": "over_budget", "detail": safe_exception_message(exc)}
            except (fingerprint_adapter.FingerprintUnavailable, RuntimeError, ValueError) as exc:
                precision = {"status": "unavailable", "detail": safe_exception_message(exc)}
            result["precision"] = precision
        if "identity" not in layers:
            # The precision answer stands on its own; the identity table was
            # not asked for, so this record says so instead of carrying an
            # empty verdict that would read as "no fingerprint found".
            result["status"] = "skipped"
            result["detail"] = "This press asked for the precision check only"
            return result
        if bench_applies:
            # The behavioural battery answers the question a Claude route is
            # asked: is this the full model?  Its verdict comes from locally
            # graded answers, so a relay that rewrites ``usage`` or returns a
            # cheerful summary cannot move it.  It replaces the identity table
            # rather than joining it -- the two would be one press billed twice
            # for one reading.
            return self._claude_bench_finding(
                result=result,
                api_base=root,
                credential=credential,
                model_name=model_name,
            )
        try:
            decision = modelprint_adapter.run(
                api_base=api_base,
                api_key=credential,
                model=model_name,
                protocol=protocol,
                reference=reference,
                timeout_seconds=self._degradation_timeout_seconds(),
            )
        except modelprint_adapter.ModelPrintUnavailable as exc:
            # The program is missing, which is a fact about this build rather
            # than about the route.  It keeps "unavailable" so a pane never
            # reads its own missing dependency as a verdict on the model.
            result["status"] = "unavailable"
            result["detail"] = safe_exception_message(exc)
            return result
        except (RuntimeError, ValueError) as exc:
            result["detail"] = safe_exception_message(exc)
            result["status"] = "error"
            return result
        result["verdict"] = str(decision.get("verdict") or "")
        result["score"] = decision.get("score")
        run_error = str(decision.get("run_error") or "").strip()
        if run_error:
            # The table ran but nothing was measured. The finding says the
            # check could not be made instead of naming the model diluted.
            result["verdict"] = ""
            result["score"] = None
            result["status"] = "unavailable"
            result["cause"] = "run_error"
            result["detail"] = run_error
            return result
        probes = decision.get("probes")
        result["detectors"] = [
            {
                "name": str(item.get("name", "")),
                "status": (
                    "skip"
                    if str(item.get("name", "")) in set(decision.get("skipped") or ())
                    else "fail"
                    if str(item.get("name", "")) in set(decision.get("failed") or ())
                    else "pass"
                ),
                "score": None,
                "value": str(item.get("value", "")),
            }
            for item in probes
            if isinstance(item, Mapping)
        ][:24] if isinstance(probes, Sequence) and not isinstance(probes, (str, bytes)) else []
        candidates = decision.get("candidates")
        result["candidates"] = [
            {
                "model": str(item.get("model", "")),
                "baseline": str(item.get("baseline", "")),
                "share": item.get("share"),
                "hits": item.get("hits"),
                "total": item.get("total"),
                "tokenizer_match_count": item.get("tokenizer_hits"),
            }
            for item in candidates
            if isinstance(item, Mapping)
        ][:4] if isinstance(candidates, Sequence) and not isinstance(candidates, (str, bytes)) else []
        brands = decision.get("brands")
        result["brands"] = [str(brand) for brand in brands][:8] if isinstance(brands, Sequence) and not isinstance(brands, (str, bytes)) else []
        label = decision.get("label")
        result["label"] = str(label).strip() if isinstance(label, str) and label.strip() else None
        result["label_source"] = str(decision.get("label_source") or "")
        result["label_confidence"] = decision.get("label_confidence")
        verdict = result["verdict"]
        if verdict == "passed":
            result["status"] = "matched"
        elif verdict == "failed":
            result["status"] = "mismatch"
        else:
            result["status"] = "unknown"
        measured = decision.get("measured")
        measured_count = len(measured) if isinstance(measured, Sequence) and not isinstance(measured, (str, bytes)) else 0
        summary = str(decision.get("summary") or "").strip()
        result["detail"] = (
            f"The probe table measured {measured_count} rows and {summary}"
            if summary
            else f"The probe table measured {measured_count} rows"
        )
        if isinstance(decision.get("calls"), int):
            result["detail"] += f" ({decision['calls']} requests)"
        return result

    def _claude_bench_finding(
        self,
        *,
        result: dict[str, Any],
        api_base: str,
        credential: str,
        model_name: str,
    ) -> dict[str, Any]:
        """Run the Claude battery and write its answer into the finding.

        The battery replaces the fingerprint table for a Claude route because
        it answers the question that route is asked -- is this the full model?
        -- from locally graded answers.  A harness is not a verdict: a route
        behind an agent bundle serves the same model with a prompt in front of
        it, so what it names itself by is reported and does not decide.  Only
        the answers do.
        """

        try:
            decision = claude_bench_adapter.run(
                api_base=api_base,
                api_key=credential,
                model=model_name,
                timeout_seconds=self._degradation_timeout_seconds(),
            )
        except claude_bench_adapter.ClaudeBenchUnavailable as exc:
            result["status"] = "unavailable"
            result["detail"] = safe_exception_message(exc)
            return result
        except (RuntimeError, ValueError) as exc:
            result["status"] = "error"
            result["detail"] = safe_exception_message(exc)
            return result
        probes = decision.get("probes")
        skipped = set(decision.get("skipped") or ())
        failed = set(decision.get("failed") or ())
        result["detectors"] = [
            {
                "name": str(item.get("name", "")),
                "status": (
                    "skip"
                    if str(item.get("name", "")) in skipped
                    else "fail"
                    if str(item.get("name", "")) in failed
                    else "pass"
                ),
                "score": None,
                "value": str(item.get("value", "")),
            }
            for item in probes
            if isinstance(item, Mapping)
        ][:24] if isinstance(probes, Sequence) and not isinstance(probes, (str, bytes)) else []
        measured = decision.get("measured")
        result["numbers"] = (
            len(measured) if isinstance(measured, Sequence) and not isinstance(measured, (str, bytes)) else 0
        )
        result["engine"] = decision.get("engine") or claude_bench_adapter.engine()
        label = decision.get("label")
        result["label"] = str(label).strip() if isinstance(label, str) and label.strip() else None
        result["label_source"] = str(decision.get("label_source") or "")
        result["label_confidence"] = decision.get("label_confidence")
        result["verdict"] = str(decision.get("verdict") or "")
        result["score"] = decision.get("score")
        run_error = str(decision.get("run_error") or "").strip()
        if run_error:
            # Nothing was read, so there is no verdict about the model.  The
            # refusal or the transport failure keeps its own word instead of
            # being reported as a weak model.
            result["verdict"] = ""
            result["score"] = None
            result["status"] = "unavailable"
            result["cause"] = "run_error"
            result["detail"] = run_error
            return result
        verdict = result["verdict"]
        result["status"] = (
            "matched" if verdict == "passed" else "degraded" if verdict == "failed" else "unknown"
        )
        measurements = decision.get("measurements")
        measurements = measurements if isinstance(measurements, Mapping) else {}
        result["detail"] = str(decision.get("summary") or "").strip()
        if measurements:
            result["measurements"] = dict(measurements)
        return result

    _PROBE_SURFACES: tuple[str, ...] = ("openai/responses", "openai/chat", "anthropic")
    #: The OpenAI Images wire.  It is not one of ``_PROBE_SURFACES`` and never
    #: becomes one: a protocol choice there is a choice between chat wires, and
    #: a generator answers none of them.  It exists here so a route that serves
    #: only images is measured on the endpoint it actually serves instead of
    #: being reported as unreachable on three endpoints it refuses by design.
    _IMAGE_PROBE_SURFACE = "openai/images"
    #: The OpenAI Videos wire.  It is the sibling of the Images surface above:
    #: a route that generates video answers its Videos endpoint and refuses the
    #: chat wires, so a probe must ask it at ``/v1/videos`` instead of reporting
    #: three failed protocols on a route that works.  Like Images it is never a
    #: protocol choice, so it is not one of ``_PROBE_SURFACES``.
    _VIDEO_PROBE_SURFACE = "openai/videos"
    #: How much of a Videos answer is read.  A queued task is a small JSON
    #: envelope; the ceiling still bounds an answer that streams a whole video.
    _VIDEO_PROBE_READ_BYTES = 16 * 1024
    #: The smallest duration every video family accepts in a text-to-video
    #: probe.  One second is refused by families whose minimum is four or five.
    _VIDEO_PROBE_DURATION_SECONDS = 5
    #: A family that requires a reference asset states the aspect ratio too;
    #: the probe's retry supplies both only after the upstream asks for them.
    _VIDEO_PROBE_ASPECT_RATIO = "16:9"
    _VIDEO_PROBE_REFERENCE_URL = "https://example.com/probe.png"
    _VIDEO_PROBE_REFERENCE_VIDEO_URL = "https://example.com/probe.mp4"
    #: How much of an Images answer is read.  Enough for the envelope every
    #: implementation sends first (``"data":[{"b64_json":"...`` or a URL),
    #: and far short of the picture beside it.
    _IMAGE_PROBE_READ_BYTES = 2 * 1024
    #: How much of a generator's *chat* answer is read.  A relay that sells the
    #: model on its conversation wire puts the picture in the message content as
    #: a data URL -- hundreds of kilobytes for one small image -- so the envelope
    #: is judged from its head and the document is never required whole.
    _IMAGE_CHAT_PROBE_READ_BYTES = 64 * 1024
    #: The address LiteLLM's own ChatGPT adapter sends a turn to.  An
    #: account-backed route has no base in the document; the adapter owns it,
    #: and the probe must ask the same door the route is served through.
    _CHATGPT_API_BASE = "https://chatgpt.com/backend-api/codex"
    #: The smallest output budget that endpoint accepts for a ChatGPT account.
    _CHATGPT_MODEL_PROBE_MAX_OUTPUT_TOKENS = 16

    @classmethod
    def _managed_base_references(cls) -> frozenset[str]:
        """The ``os.environ/`` addresses of workers this deployment runs itself."""

        return managed_adapters.managed_base_references()

    @classmethod
    def _is_managed_service(
        cls,
        api_base: str,
        model: Mapping[str, Any],
        provider: Mapping[str, Any] | None,
    ) -> bool:
        """Whether an address belongs to a service this deployment runs itself.

        The registry of bundled workers owns the answer, so adding an
        integration that serves a model endpoint does not require teaching this
        rule its name.  A loopback address the *user* runs is deliberately not
        covered: only a reference Core itself published, or an address that
        resolves to one of them in this process, counts.
        """

        references = cls._managed_base_references()
        if not references:
            return False
        for source in (model, provider):
            if not isinstance(source, Mapping):
                continue
            value = source.get("api_base")
            if isinstance(value, str) and value.strip() in references:
                return True
        root = service_root(api_base)
        if not isinstance(root, str) or not root:
            return False
        for candidate in managed_adapters.managed_base_urls():
            if service_root(candidate) == root:
                return True
        return False

    @classmethod
    def _account_probe_mode(cls, provider: Mapping[str, Any]) -> bool:
        """Whether this row is served by a signed-in account's own adapter."""

        try:
            return cls._provider_auth_state(provider)["kind"] == "openai_login"
        except DomainError:
            return False

    @classmethod
    def _account_ref_for_probe(
        cls, provider: Mapping[str, Any], model: Mapping[str, Any]
    ) -> str:
        """The account a route answers with, or ``""`` when a key serves it.

        The same reading the pane uses to file a route under its credential, so
        the probe and the row can never disagree about which credential the
        finding describes.
        """

        if not cls._account_probe_mode(provider):
            return ""
        if str(model.get("provider_key_id", "")).strip() or str(
            model.get("api_key_name", "")
        ).strip():
            return ""
        named = str(model.get("account_ref", "")).strip()
        accounts = cls._provider_accounts(provider)
        refs = {entry["ref"] for entry in accounts}
        if named:
            return named if named in refs else ""
        return accounts[0]["ref"] if accounts else ""

    def _account_probe_credential(
        self,
        provider: Mapping[str, Any],
        account_ref: str,
        model: Mapping[str, Any],
    ) -> tuple[str, str, str, str]:
        """``(key name, credential, api_base, account id)`` for one account's route.

        An account-backed row stores no address of its own, and the account's
        credential is not one of the row's keys: it is a session Core holds.
        The probe therefore reads it here, exactly as the adapter will, and
        keeps it out of every projection.
        """

        manager = self._auth_manager()
        credential = manager.chatgpt_request_credential(account_ref)
        return (
            str(model.get("api_key_name", "")).strip(),
            str(credential.get("access_token", "")),
            self._CHATGPT_API_BASE,
            str(credential.get("account_id", "")),
        )

    @classmethod
    def _plain_credential_api_base(cls, provider: Mapping[str, Any]) -> str:
        """The address a row's *custom keys* speak at.

        An account-backed row carries no base of its own: it is the account's
        adapter that owns one.  The keys the same row also holds are plain
        OpenAI credentials, and the service's public address is where they
        answer - the writer already states it for them, so the probe reads the
        same table instead of probing an empty address.
        """

        try:
            auth_kind = cls._provider_auth_state(provider)["kind"]
        except DomainError:
            auth_kind = "api_key"
        from ...config.schema import SERVICE_LOGIN_BASE_URLS

        return SERVICE_LOGIN_BASE_URLS.get(auth_kind, "")

    @classmethod
    def _probe_surfaces(
        cls,
        api_base: str,
        model: Mapping[str, Any],
        provider: Mapping[str, Any] | None = None,
        *,
        serves_images: bool | None = None,
        serves_video: bool | None = None,
    ) -> list[str]:
        """Choose the surfaces a probe may test.

        A route served by a service this deployment runs itself exposes exactly
        the surface that service mounts: asking its loopback worker for the
        other two protocols would measure this app's own plumbing and could
        recommend a surface the worker never serves, so such a route is
        verified on its configured surface alone.  Every other address is the
        user's own upstream - a loopback server the user runs included - and
        the probe asks it about every protocol it might speak, which is how a
        local server that only serves Chat Completions is discovered.

        A signed-in account is the same rule for a different reason: its
        adapter owns both the address and the wire, so the other two surfaces
        are not protocols this route *could* answer - they are requests to an
        address the row does not have.
        """

        if provider is not None and cls._account_ref_for_probe(provider, model):
            configured = str(model.get("upstream_url_surface", "")).strip()
            if configured in cls._PROBE_SURFACES:
                return [configured]
            return ["openai/responses"]
        if cls._is_managed_service(api_base, model, provider):
            configured = str(model.get("upstream_url_surface", "")).strip()
            if configured in cls._PROBE_SURFACES:
                return [configured]
            return ["openai/chat"]
        # A route that serves only images answers the Images wire and refuses
        # every chat wire.  Asking it the chat questions reads as three
        # failures of a route that is working, and the pane's only offer --
        # switch protocol -- is a choice the route cannot honour.  The modality
        # is what decides this, so it is read, not guessed from the name; the
        # caller passes the registry-aware answer when it has one, because a
        # name newer than the bundled cost map is only known from a past probe.
        if serves_images is None:
            serves_images = cls._route_generates_images(model)
        if serves_images:
            return [cls._IMAGE_PROBE_SURFACE]
        if serves_video is None:
            serves_video = cls._route_generates_video(model)
        if serves_video:
            return [cls._VIDEO_PROBE_SURFACE]
        return list(cls._PROBE_SURFACES)

    def _serves_images(self, model: Mapping[str, Any]) -> bool:
        """Whether this route generates images and answers no text turn.

        The classmethod's cost-map answer first, then the registry's -- which
        also carries a past probe result and a catalog's image contract, the
        readings available for a deployment id.  A relay may spell that id as
        the family's short name (``nano-banana-2.1``) while the public route
        carries the canonical one, and the deployment id then states nothing at
        all; the route's own answer from ``model_catalog`` is the last reading,
        so the pane and the probe ask the question every client-facing list
        already asks instead of a second, narrower one.
        """

        if self._route_generates_images(model):
            return True
        wire_name = self._wire_model_name(model)
        public_name = str(model.get("model_name", "")).strip()
        try:
            registry = self._context_registry()
            if wire_name and registry.states_image_generation([wire_name]):
                return True
            if not public_name:
                return False
            from ..model_catalog import route_serves_only_images

            return route_serves_only_images(public_name, registry=registry)
        except Exception:
            return False

    def _serves_video(self, model: Mapping[str, Any]) -> bool:
        """Whether this route generates video and answers no text turn.

        The sibling of ``_serves_images``: a video generator refuses the chat
        wires the same way an image generator does, so its probe asks the
        Videos wire instead.  A route that generates *both* images and video
        is classified as image (the first answer above), matching the pane's
        single ``serves_images`` flag.  The classmethod's cost-map answer is
        tried first, then the registry's stated modality and a remembered
        probe finding.
        """

        if self._route_generates_video(model):
            return True
        wire_name = self._wire_model_name(model)
        public_name = str(model.get("model_name", "")).strip()
        try:
            registry = self._context_registry()
            if wire_name and registry.states_video_generation([wire_name]):
                return True
            if not public_name:
                return False
            route_ids = registry.route_model_ids(public_name) or [public_name]
            return registry.states_video_generation(route_ids)
        except Exception:
            return False

    @classmethod
    def _route_generates_video(cls, model: Mapping[str, Any]) -> bool:
        """Whether this route's model generates video and answers no text turn.

        Read from LiteLLM's cost map exactly as ``_route_generates_images``:
        ``grok-imagine-video-1.5`` is ``video_generation`` there, and a next
        version of a listed family resolves through the same family fold.
        """

        wire_name = cls._wire_model_name(model)
        if not wire_name:
            return False
        task_base = str(model.get("api_base") or "")
        if (
            tasks_url(task_base)
            and DOCUMENTED_TASK_MODES.get(wire_name.removeprefix("openai/"))
            == "video_generation"
        ):
            return True
        try:
            from ...core.model_contexts import (
                _name_states_video_generation,
                litellm_mode,
            )

            return (
                litellm_mode(wire_name) == "video_generation"
                or _name_states_video_generation(wire_name)
            )
        except Exception:
            return False

    @classmethod
    def _image_route_conversation_surface(cls, model: Mapping[str, Any]) -> str:
        """The conversation wire a generator's relay sells it on, if any.

        A relay can answer the Images endpoint with a capability refusal while
        serving the same model's pictures on its chat (or Responses) wire --
        the exact shape ``proxy/images_wire_bridge.py`` bridges at request
        time.  The route's own declaration comes first for a pinned route and
        stays the backup for one that follows the client, which is the same
        order the pane draws under 指定协议 and 备用协议.
        """

        declared = str(model.get("upstream_url_surface", "")).strip()
        inferred = infer_upstream_fallback_surface(model.get("litellm_model"))
        mode = str(model.get("upstream_protocol_mode", "fallback")).strip().lower()
        candidates = (declared, inferred) if mode == "fixed" else (inferred, declared)
        for surface in candidates:
            if surface in cls._PROBE_SURFACES:
                return surface
        return "openai/chat"

    @classmethod
    def _route_generates_images(cls, model: Mapping[str, Any]) -> bool:
        """Whether this route's model generates images and answers no text turn.

        Read from LiteLLM's cost map, the one modality table refreshed with
        every install: ``gpt-image-2.6-flare`` is ``image_generation`` there
        while no public catalog has listed that spelling yet.  A name the table
        states under no row is read through its family -- ``gemini-nano-banana-3``
        beside the map's ``gemini-nano-banana-2.1`` -- because a released
        version is not a new modality.  A family the table does not state at
        all is ``False`` -- an unknown name is not evidence of an image route,
        and ``_PROBE_SURFACES`` stays the answer for every route this app
        cannot classify.

        The public catalog's modality is deliberately not consulted.  It names
        models such as ``gemini-3.1-flash-image`` that generate *and* converse,
        and those answer a chat turn normally; the cost map's
        ``image_generation`` mode is narrower, and a route whose only wired
        endpoint is Images is the one whose probe needs a different question.
        """

        wire_name = cls._wire_model_name(model)
        if not wire_name:
            return False
        task_base = str(model.get("api_base") or "")
        if (
            tasks_url(task_base)
            and DOCUMENTED_TASK_MODES.get(wire_name.removeprefix("openai/"))
            == "image_generation"
        ):
            return True
        try:
            from ...core.model_contexts import litellm_mode

            return litellm_mode(wire_name) == "image_generation"
        except Exception:
            return False

    @staticmethod
    def _probe_superseded(stop_check: object) -> bool:
        """Whether a newer press for this route has replaced this run.

        Checked between the probe's phases, not inside them: each phase is one
        bounded read of its own, and the point of the check is to stop before
        the expensive ones rather than to interrupt a request mid-flight.

        The check is passed in rather than read from the instance: two probes
        for different routes run on the job pool at the same time, and one
        attribute shared by both is one press clearing another's.
        """

        return bool(stop_check()) if callable(stop_check) else False

    @classmethod
    def _cancelled_probe(self) -> dict[str, Any]:
        """The record a superseded run leaves behind.

        ``cancelled`` is its own status: not a failure of the route, and not a
        finding either, because the press that asked for it was replaced.
        """

        return {
            "status": "cancelled",
            "detail": "A newer press replaced this check before it finished",
        }

    @classmethod
    def _probe_kind(cls, data: Mapping[str, Any]) -> str:
        """Which question one press asked, and therefore how much it costs.

        The default is ``identity``: it is what this button has always meant,
        and a caller that does not name a kind keeps the behaviour it had.
        """

        # The pane sends the press's own options under ``values``, which is how
        # every other per-press choice travels; reading only the top level made
        # every menu row fall back to the default, so choosing 测速 or 量化 ran
        # the identity check instead.
        options = data.get("values")
        nested = options if isinstance(options, Mapping) else {}
        raw = str(
            data.get("kind")
            or data.get("probe_kind")
            or nested.get("kind")
            or nested.get("probe_kind")
            or ""
        ).strip().lower()
        return raw if raw in cls._PROBE_KINDS else "identity"

    def _probe_model(
        self,
        provider: Mapping[str, Any],
        model: Mapping[str, Any],
        *,
        provider_id: str,
        model_id: str,
        kind: str = "identity",
        stop_check: object = None,
    ) -> dict[str, Any]:
        layers = self._PROBE_KIND_LAYERS.get(kind, self._PROBE_KIND_LAYERS["identity"])
        provider_name = str(provider.get("name", "")).strip()
        probe_key = model_id
        api_base = self._model_api_base(provider, model)
        # Which credential a route answers with decides which *address* it is
        # asked at.  A signed-in account stores no base of its own: its adapter
        # owns the address, and the row's custom key speaks the plain wire at
        # the service's public address.  Reading only the key here is what made
        # every account-backed route probe an empty base with a placeholder key
        # and report "incomplete config" for a route that answered fine.
        account_ref = self._account_ref_for_probe(provider, model)
        account_id = ""
        if account_ref:
            _key_name, credential, api_base, account_id = self._account_probe_credential(
                provider, account_ref, model
            )
        else:
            _key_name, credential = self._model_credential(provider, model)
            api_base = api_base or self._plain_credential_api_base(provider)
        model_name = self._wire_model_name(model)
        task_api = tasks_url(api_base)
        serves_images = self._serves_images(model)
        serves_video = not serves_images and (bool(task_api) or self._serves_video(model))
        surfaces = self._probe_surfaces(
            api_base,
            model,
            provider,
            serves_images=serves_images,
            serves_video=serves_video,
        )
        # The speed check runs when the press asked for it, and only then.  It
        # used to run for a route whose name said "flash", which made the rate a
        # property of the name rather than a question anyone could ask; the menu
        # offers that reading as its own row, so a press states it.  Running it
        # under 「连通性」 would spend the press's whole window measuring
        # something the user did not ask for, and the row beside it would say
        # nothing.
        #
        # Its generation request also reports whether this wire answered.
        # No protocol matrix is needed for a speed reading.
        speed_requested = "speed" in layers
        speed_protocol = (
            self._speed_test_protocol(model)
            if speed_requested
            and self._IMAGE_PROBE_SURFACE not in surfaces
            and self._VIDEO_PROBE_SURFACE not in surfaces
            else ""
        )
        speed_test: dict[str, Any] | None = None
        def run_surfaces(
            targets: Sequence[str], *, image_via_chat: bool = False
        ) -> dict[str, dict[str, Any]]:
            timeout = self._model_probe_timeout_seconds()
            with ThreadPoolExecutor(max_workers=max(1, len(targets))) as executor:
                futures = {
                    surface: executor.submit(
                        self._surface_probe,
                        surface=surface,
                        api_base=api_base,
                        credential=credential,
                        model_name=model_name,
                        timeout=timeout,
                        account_id=account_id,
                        image_via_chat=image_via_chat and surface == "openai/chat",
                    )
                    for surface in targets
                }
                return {surface: future.result() for surface, future in futures.items()}

        # The matrix answers a question its own row asks; a context press is
        # one ladder, not three wire probes plus a ladder.  Running it here and
        # printing "2/3 可用" beside the reading spends the user's requests on
        # a question nobody pressed.
        matrix_requested = "reachability" in layers
        # A generator is normally asked only on the Images endpoint.  Remember
        # that plan: a relay that refuses the endpoint may still sell the model
        # on its conversation wire, and that is the one case where a second
        # question is worth spending.
        planned_images_only = surfaces == [self._IMAGE_PROBE_SURFACE]
        planned_video_only = surfaces == [self._VIDEO_PROBE_SURFACE]
        surface_results = run_surfaces(surfaces) if matrix_requested else {}
        if self._probe_superseded(stop_check):
            # Another press owns this route now.  Stop before the layers that
            # cost the most, and say so rather than reporting the half of the
            # matrix this run happened to finish.
            return {
                **self._cancelled_probe(),
                "ok": False,
                "protocols": [],
                "provider_id": provider_id,
                "model_id": model_id,
                "kind": kind,
            }
        if speed_requested:
            # The generation records its own wire response and speed.  A route
            # with no generation wire receives the measurement's own failure.
            speed_test = self._speed_test_run(
                protocol=speed_protocol,
                api_base=api_base,
                credential=credential,
                model_name=model_name,
                account_id=account_id,
            )
            if speed_protocol:
                surface_results[speed_protocol] = {
                    "surface": speed_protocol,
                    "available": speed_test.get("status") == "ok",
                    "status": str(speed_test.get("status", "unavailable")),
                    "original_request": copy.deepcopy(
                        speed_test.get("original_request", {})
                    ),
                }
        # The modality is not always readable before the first request: LiteLLM's
        # cost map is fixed to the copy bundled with this install, and a provider
        # that ships a model ahead of it (``gpt-image-2.6-flare`` is absent from
        # 1.108.1's map) leaves ``_route_generates_images`` with nothing to read.
        # The answer is then behavioural, and it costs nothing when the route is
        # a chat model: only a route that refused *every* chat wire is asked the
        # Images question, and only its own declaration-free "not supported on
        # this endpoint" silence is what sends it there.
        # A relay may sell a generator on its conversation wire while answering
        # the Images endpoint with a capability refusal ("Images API is not
        # supported for this platform").  The data plane already bridges such a
        # call onto the declared wire (``proxy/images_wire_bridge.py``); asking
        # only the endpoint the relay refuses reported a working route as "no
        # such protocol".  The same refusal that buys the bridge buys this
        # second question, and nothing else does.
        conversation_probed = False
        if (
            matrix_requested
            and planned_images_only
            and not task_api
            and self._IMAGE_PROBE_SURFACE in surface_results
            and surface_results[self._IMAGE_PROBE_SURFACE].get("available") is not True
            and str(surface_results[self._IMAGE_PROBE_SURFACE].get("status", ""))
            in {"http_error", "unsupported", "invalid_response", "egress_blocked"}
        ):
            conversation_probed = True
            conversation_surface = self._image_route_conversation_surface(model)
            conversation_result = run_surfaces(
                [conversation_surface], image_via_chat=True
            )
            if conversation_result[conversation_surface].get("available") is True:
                surface_results = conversation_result
                surfaces = [conversation_surface]
            else:
                surface_results = {**surface_results, **conversation_result}
                surfaces = [*surfaces, conversation_surface]
        answered_images: bool | None = None
        answered_video: bool | None = None
        if self._VIDEO_PROBE_SURFACE in surface_results:
            answered_video = (
                surface_results[self._VIDEO_PROBE_SURFACE].get("available") is True
            )
        if (
            matrix_requested
            and self._IMAGE_PROBE_SURFACE not in surface_results
            and self._VIDEO_PROBE_SURFACE not in surface_results
            and surfaces
            and all(
                str(result.get("status", "")) != "ok"
                and result.get("available") is not True
                for result in surface_results.values()
            )
            # A surface that refused the request answered: the route was
            # reached and the model was not served there.  Transport failures
            # keep their own meaning and never send the probe to another wire,
            # and neither does a 429 (the upstream read the request and refused
            # the pace).  ``egress_blocked`` belongs here too: a relay answers
            # the Messages wire for a model it only serves as an image with a
            # permission body, which is still a refusal of that model, not of
            # the route.
            and all(
                str(result.get("status", ""))
                in {"http_error", "unsupported", "invalid_response", "egress_blocked"}
                for result in surface_results.values()
            )
        ):
            image_result = run_surfaces([self._IMAGE_PROBE_SURFACE])
            if image_result[self._IMAGE_PROBE_SURFACE].get("available") is True:
                surface_results = image_result
                surfaces = [self._IMAGE_PROBE_SURFACE]
                answered_images = True
            elif str(
                image_result[self._IMAGE_PROBE_SURFACE].get("status", "")
            ) in {"http_error", "unsupported", "invalid_response", "egress_blocked"}:
                # The Images endpoint answered and refused this model, which is
                # the one statement that settles the other direction: a chat
                # route that also refuses the Images wire.
                answered_images = False
                # The Videos wire is the sibling generator surface.  Asking it
                # here keeps a video model that no table knows yet from being
                # reported as a route with no usable surface.
                video_result = run_surfaces([self._VIDEO_PROBE_SURFACE])
                surface_results = {**image_result, **video_result}
                if video_result[self._VIDEO_PROBE_SURFACE].get("available") is True:
                    surfaces = [self._VIDEO_PROBE_SURFACE]
                    answered_video = True
                elif str(
                    video_result[self._VIDEO_PROBE_SURFACE].get("status", "")
                ) in {"http_error", "unsupported", "invalid_response", "egress_blocked"}:
                    answered_video = False
        elif self._IMAGE_PROBE_SURFACE in surface_results and not conversation_probed:
            answered_images = (
                surface_results[self._IMAGE_PROBE_SURFACE].get("available") is True
            )
        if answered_images is not None:
            # The probe is the only surface that ever asks this question, and
            # the pane and the managed catalog are written by domains that
            # never do.  Recording it is what makes the context window and the
            # client pickers agree with what was just measured, for a name no
            # bundled table carries yet.
            try:
                self._context_registry().remember_image_generator(
                    [model_name], generator=answered_images
                )
            except Exception:
                pass
        if answered_video is not None:
            try:
                self._context_registry().remember_video_generator(
                    [model_name], generator=answered_video
                )
            except Exception:
                pass

        configured_fallback = str(model.get("upstream_url_surface", "")).strip()
        inferred_fallback = infer_upstream_fallback_surface(model_name)
        protocol_mode = str(
            model.get("upstream_protocol_mode", "fallback")
        ).strip().lower()
        preferred_surfaces = (
            (configured_fallback, inferred_fallback)
            if protocol_mode == "fixed"
            else (inferred_fallback, configured_fallback)
        )
        # A route measured on the Images wire has no fallback to rank: the
        # chat surfaces its declaration names are wires it does not serve, and
        # a "preferred" one of them would make the priority list empty and the
        # finding read as no surface at all.
        image_surfaces = [
            surface for surface in surfaces if surface == self._IMAGE_PROBE_SURFACE
        ]
        video_surfaces = [
            surface for surface in surfaces if surface == self._VIDEO_PROBE_SURFACE
        ]
        if image_surfaces:
            priority = image_surfaces
        elif video_surfaces:
            priority = video_surfaces
        else:
            priority = [
                surface
                for surface in (*preferred_surfaces, *surfaces)
                if surface in surfaces
            ]
            priority = list(dict.fromkeys(priority))
        available_surfaces = [
            surface
            for surface in priority
            if surface_results.get(surface, {}).get("available") is True
        ]
        # Only the surfaces this press actually asked carry a status.  A
        # context press asks none, and inventing "unavailable" rows for three
        # wires would report a scan that never ran.
        statuses = {
            surface: str(value.get("status", "unavailable"))
            for surface, value in surface_results.items()
        }
        # A transport failure on the route's own preferred surface is not a
        # verdict about that surface: relay edges reset diagnostic connections
        # while the route keeps serving traffic. Recommending another protocol
        # then would silently re-point a working route, so the recommendation
        # waits until the preferred surface answered.
        preferred_surface = priority[0] if priority else ""
        recommendation_blocked = statuses.get(preferred_surface) in {
            "refused",
            "timeout",
            "network_error",
        }
        # The Images wire is not one of the protocols the pane offers, so a
        # route measured on it never produces a protocol recommendation: there
        # is no other surface to move it to, and reporting one would make the
        # pane offer a write that changes nothing.
        image_only_route = (
            planned_images_only
            or planned_video_only
            or priority == [self._IMAGE_PROBE_SURFACE]
            or priority == [self._VIDEO_PROBE_SURFACE]
        )
        recommended = (
            None
            if not matrix_requested or image_only_route or recommendation_blocked
            else (available_surfaces[0] if available_surfaces else None)
        )
        unavailable_surfaces = [surface for surface in statuses if surface not in available_surfaces]
        # A transport failure is not a verdict about the route. Relay edges drop
        # or stall diagnostic connections while the same route serves ordinary
        # traffic, so the pane must say "could not reach" instead of claiming the
        # model is unavailable.
        transport_statuses = {
            statuses[surface]
            for surface in priority
            if statuses.get(surface) in {"refused", "timeout", "network_error"}
        }
        unreachable_surfaces = [surface for surface in priority if surface in {
            candidate for candidate in priority
            if statuses.get(candidate) in {"refused", "timeout", "network_error"}
        }]
        transport = (
            "refused"
            if transport_statuses == {"refused"}
            else "timeout"
            if transport_statuses == {"timeout"}
            else "mixed"
            if transport_statuses
            else ""
        )
        summary = {
            "available_surfaces": available_surfaces,
            "unavailable_surfaces": unavailable_surfaces,
            "unreachable_surfaces": unreachable_surfaces,
            "transport": transport,
            "statuses": statuses,
        }
        checked_at = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        deep_probe = self._deep_probe_plan(model, surfaces)
        if self._probe_superseded(stop_check):
            return {
                **self._cancelled_probe(),
                "ok": False,
                "protocols": [],
                "provider_id": provider_id,
                "model_id": model_id,
                "kind": kind,
            }
        context_probe: dict[str, Any] | None = None
        if "context" in layers:
            context_probe = self._context_probe_run(
                provider=provider,
                model=model,
                api_base=api_base,
                credential=credential,
                model_name=model_name,
                account_backed=bool(account_id),
            )
        degradation = (
            self._degradation_probe(
                plan=deep_probe,
                api_base=api_base,
                credential=credential,
                model_name=model_name,
                reference=self._reference_fingerprint(model),
                layers=layers,
            )
            if "identity" in layers or "precision" in layers
            else self._probe_not_run(deep_probe, "identity" if "identity" not in layers else "precision")
        )

        context_measured = (
            isinstance(context_probe, Mapping)
            and str(context_probe.get("status", "")) == "measured"
        )
        answered = (
            (bool(available_surfaces) if image_only_route else recommended is not None)
            if matrix_requested
            else context_measured
            or degradation.get("status") in {"matched", "mismatch", "degraded", "unknown"}
            or (degradation.get("precision") or {}).get("status") in {"measured", "captured"}
            or (speed_test or {}).get("status") == "ok"
        )
        probe_overlay = {
            # An image route has no protocol to recommend and is still serving:
            # the verdict is that the endpoint it really uses answered.
            "available": answered,
            "unreachable": bool(unreachable_surfaces) and len(unreachable_surfaces) == len(priority),
            "recommended_surface": recommended,
            "summary": summary,
            "checked_at": checked_at,
            "degradation": copy.deepcopy(degradation),
            "precise": copy.deepcopy((degradation or {}).get("precision")),
            "kind": kind,
            "surfaces": {
                surface: {
                    "available": result.get("available") is True,
                    "status": str(result.get("status", "unavailable")),
                    "original_request": copy.deepcopy(result.get("original_request", {})),
                }
                for surface, result in surface_results.items()
            },
        }
        if speed_test is not None:
            # The press that measured this route also stored how fast it was:
            # one finding, kept beside the surfaces it was measured with, so a
            # window that reopens reads the number the last press measured
            # instead of a blank where the row states it.
            probe_overlay["speed_test"] = copy.deepcopy(speed_test)
        if context_probe is not None:
            probe_overlay["context"] = copy.deepcopy(context_probe)
        # A 429 is the upstream answering on the surface it was asked about: it
        # read the request and refused the pace, not the protocol.  Naming it
        # here keeps the pane from reporting a rate limit as "no usable surface"
        # and from offering a protocol switch that would change nothing.
        rate_limited_surfaces = [
            surface for surface in priority if statuses.get(surface) == "rate_limited"
        ]
        return {
            "ok": answered,
            "available": answered,
            # Every surface failed at the transport layer: the probe has no
            # verdict, which the UI reports separately from "unavailable".
            "unreachable": matrix_requested
            and bool(unreachable_surfaces)
            and len(unreachable_surfaces) == len(priority),
            "protocols": [
                surface
                for surface in surfaces
                if surface_results.get(surface, {}).get("available") is True
            ],
            "recommended_surface": recommended if matrix_requested else None,
            "summary": summary,
            "degradation": copy.deepcopy(degradation),
            "kind": kind,
            # Each reading is omitted, not nulled, when this press did not ask
            # for it: the contract types one as an object, and an absent key is
            # already how a window reads "this press did not run that layer".
            **(
                {"precise": copy.deepcopy(degradation["precision"])}
                if isinstance(degradation.get("precision"), Mapping)
                else {}
            ),
            # The reading this press produced.  It is also stored beside the
            # surfaces for the next window; a press that showed nothing until
            # the pane re-read the route answered a question and then hid it.
            **(
                {"speed_test": copy.deepcopy(speed_test)}
                if speed_test is not None
                else {}
            ),
            # Omitted rather than null when this press did not walk the ladder:
            # the contract types a reading as an object, and an absent key
            # already reads as "this press did not ask".
            **(
                {"context": copy.deepcopy(context_probe)}
                if context_probe is not None
                else {}
            ),
            "detail": str(degradation.get("detail") or "Fingerprint probe completed")
            if "identity" in layers or "precision" in layers
            else str((speed_test or {}).get("detail") or "Speed probe completed")
            if speed_requested
            else (
                "Context probe completed"
                if context_measured
                else "The context probe did not produce a reading"
            )
            if not matrix_requested
            else "Model probe completed"
            if answered
            else "The configured surface could not be reached; no protocol change is recommended"
            if recommendation_blocked
            else "The model endpoint could not be reached"
            if unreachable_surfaces and len(unreachable_surfaces) == len(priority)
            else "The upstream rate-limited the probe (HTTP 429 on "
            + "; ".join(rate_limited_surfaces)
            + "); no protocol change is recommended"
            if rate_limited_surfaces
            else "No usable model API surface was found",
            "provider_id": provider_id,
            "model_id": model_id,
            "surfaces": [
                {"surface": surface, **value}
                for surface, value in probe_overlay["surfaces"].items()
            ],
            "_overlay": {
                "provider_name": provider_name,
                "probe_key": probe_key,
                "probe": probe_overlay,
                # A baseline captured during this press is written onto the
                # model document, so the next press compares against it instead
                # of capturing the same route again.
                "precision_reference": (
                    {
                        "fingerprint": (degradation.get("precision_capture") or {}).get("fingerprint"),
                        "model": model_name,
                        "captured_at": (degradation.get("precision_capture") or {}).get("captured_at"),
                    }
                    if isinstance(degradation.get("precision_capture"), Mapping)
                    and (degradation.get("precision_capture") or {}).get("status") == "captured"
                    else None
                ),
            },
        }

    def _provider_index(self, data: Mapping[str, Any]) -> int:
        providers = self._draft["providers"]
        direct = _selected_identifier(data, "provider_id", "provider", "name", "id", "index")
        if type(direct) is int:
            return _index(direct, len(providers), "provider")
        if isinstance(direct, Mapping):
            direct = direct.get("id", direct.get("name"))
        if isinstance(direct, str):
            for index, provider in enumerate(providers):
                if isinstance(provider, Mapping) and direct in {
                    str(provider.get("name", "")),
                    self._editor_id(provider),
                }:
                    return index
        raise DomainError("The selected provider is unavailable")

    @staticmethod
    def _provider_index_by_name(
        providers: list[Any], name: object, *, exclude_index: int | None = None
    ) -> int | None:
        normalized = str(name or "").strip().casefold()
        if not normalized:
            return None
        return next((
            index for index, candidate in enumerate(providers)
            if index != exclude_index
            and isinstance(candidate, Mapping)
            and str(candidate.get("name", "")).strip().casefold() == normalized
        ), None)

    @classmethod
    def _provider_name_exists(
        cls, providers: list[Any], name: object, *, exclude_index: int | None = None
    ) -> bool:
        return cls._provider_index_by_name(providers, name, exclude_index=exclude_index) is not None

    @staticmethod
    def _changes(data: Mapping[str, Any], key: str) -> dict[str, Any]:
        value = data.get("changes", data.get("patch"))
        if value is None:
            candidate = data.get(key)
            value = candidate if isinstance(candidate, Mapping) else {}
        return _copy_mapping(value, "changes")

    def _model_index(self, provider: Mapping[str, Any], data: Mapping[str, Any]) -> int:
        models = provider.get("models", [])
        if not isinstance(models, list):
            raise DomainError("The selected model is unavailable")
        direct = _selected_identifier(data, "model_id", "deployment_id", "model_name", "model", "index")
        if type(direct) is int:
            return _index(direct, len(models), "model")
        if isinstance(direct, Mapping):
            direct = direct.get("deployment_id", direct.get("model_name", direct.get("id")))
        if isinstance(direct, str):
            direct = direct.strip()
            if direct:
                # The identities a document persists decide their own row; a
                # public name is the weaker identity and answers only while
                # exactly one route carries it.  A group is by design several
                # routes under one name, so "the first one" was never an answer
                # the caller could have meant.
                matched_id = next(
                    (
                        index
                        for index, model in enumerate(models)
                        if isinstance(model, Mapping)
                        and direct in {
                            str(model.get("deployment_id", "")),
                            self._editor_id(model, model=True),
                        }
                    ),
                    None,
                )
                if matched_id is not None:
                    return matched_id
                matched_name = [
                    index
                    for index, model in enumerate(models)
                    if isinstance(model, Mapping)
                    and public_name_key(model.get("model_name", "")) == public_name_key(direct)
                ]
                if len(matched_name) > 1:
                    raise DomainError(
                        "Several routes serve this public model; select one by its route id"
                    )
                if matched_name:
                    return matched_name[0]
        raise DomainError("The selected model is unavailable")

    @classmethod
    def _api_key_name(cls, value: object) -> str:
        name = str(value).strip() if isinstance(value, str) else ""
        if (
            not name
            or len(name.encode("utf-8")) > 128
            or cls._API_KEY_TARGET_SEPARATOR in name
            or any(char in name for char in "\x00\r\n")
        ):
            raise DomainError("An API key name is required")
        return name

    @staticmethod
    def _provider_key_source(value: object) -> dict[str, str]:
        try:
            return _relay_source(value)
        except ValueError:
            raise DomainError("Provider API key source is invalid") from None

    @staticmethod
    def _key_slot_is_managed(value: object) -> bool:
        """Whether one key slot's value is a reference this Core owns.

        Such a slot belongs to the transport, not to the user: the auth
        configuration minted it, the value is an ``os.environ/`` reference to a
        bearer this process holds, and nothing in this app may edit it or hand
        it out.  Ownership is read from the *value*, because that is what the
        bundled worker declared — the stored source kind only says whether the
        user's own key came from a relay.
        """

        if not isinstance(value, str):
            return False
        references = managed_adapters.managed_key_references()
        return bool(references) and value.strip() in references

    @staticmethod
    def _provider_source_state(provider: Mapping[str, Any]) -> dict[str, str]:
        """Read the explicit URL/name source; legacy providers are custom."""

        extra = provider.get("extra")
        raw = extra.get(MENU_PROVIDER_SOURCE_KEY) if isinstance(extra, Mapping) else None
        provider_type = provider.get("provider_type")
        station_id = provider.get("relay_station_id")
        if provider_type is not None or station_id is not None:
            raw = {
                "kind": str(provider_type or "custom"),
                **({"station_id": str(station_id)} if station_id else {}),
            }
        try:
            return _provider_source(raw)
        except ValueError:
            raise DomainError("Provider source is invalid") from None

    @staticmethod
    def _provider_channel_state(provider: Mapping[str, Any]) -> str:
        """Read which channel of its integration this provider row is.

        A stored identity rather than a label: the provider's name is the user's
        to change, so deriving the channel from it would move a renamed row to
        another channel — onto a wire it does not serve.  A draft field answers
        first so an edit in progress is honoured, and the saved key answers
        otherwise.
        """

        draft = provider.get("channel")
        raw = draft if draft is not None else (
            provider.get("extra", {}).get(MENU_PROVIDER_CHANNEL_KEY)
            if isinstance(provider.get("extra"), Mapping)
            else None
        )
        try:
            return _provider_channel(raw)
        except ValueError:
            raise DomainError("Provider channel is invalid") from None

    @staticmethod
    def _set_provider_channel(provider: dict[str, Any], value: object) -> str:
        """Record this row's channel, or clear it for a provider that has none."""

        try:
            channel = _provider_channel(value)
        except ValueError:
            raise DomainError("Provider channel is invalid") from None
        extra = dict(provider.get("extra", {})) if isinstance(provider.get("extra"), Mapping) else {}
        if channel:
            provider["channel"] = channel
            extra[MENU_PROVIDER_CHANNEL_KEY] = channel
        else:
            provider.pop("channel", None)
            extra.pop(MENU_PROVIDER_CHANNEL_KEY, None)
        provider["extra"] = extra
        return channel

    @staticmethod
    def _provider_takes_user_keys(provider: Mapping[str, Any]) -> bool:
        """Whether the user's own keys are a credential of this provider.

        An account-backed row is a *service*, not one account: the OpenAI row
        owns its signed-in accounts and the custom keys beside them, and the
        config writer already writes one route per credential (see
        ``_credential_scopes``).  So the slots those keys live in are the
        user's to name, fill, and delete here, while a row whose transport
        mints its own slot keeps that slot out of reach wherever the auth kind
        is not enough on its own (a managed slot is refused by its value, see
        ``_key_slot_is_managed``).
        """

        return ProvidersModelsDomain._provider_auth_state(provider)["kind"] in {
            "api_key",
            "openai_login",
        }

    @staticmethod
    def _provider_auth_state(provider: Mapping[str, Any]) -> dict[str, str]:
        """Read secret-free authentication metadata independently of endpoint source."""

        extra = provider.get("extra")
        raw = extra.get(MENU_PROVIDER_AUTH_KEY) if isinstance(extra, Mapping) else None
        kind = provider.get("auth_kind")
        credential_ref = provider.get("auth_credential_ref")
        if kind is not None or credential_ref is not None:
            raw = {
                "kind": str(kind or "api_key"),
                **({"credential_ref": str(credential_ref)} if credential_ref else {}),
            }
        try:
            return _provider_auth(raw)
        except ValueError:
            raise DomainError("Provider authentication is invalid") from None

    def _managed_catalog_models(
        self,
        auth_kind: str,
        *,
        selected: Sequence[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Import one managed account's live roster as this account's models.

        The integration owns its credential and its catalog, so a roster arrives
        as the upstream states it -- not as a list this build happened to ship
        with.  This is what a caller that omits ``models`` from the create gets.

        A caller that names entries instead -- the wizard's model step, whose
        list is painted by this same catalog -- passes those selectors.  They
        are resolved here, by the adapter's own entry: the catalog's ``id`` is
        the upstream key and its ``publicName`` is the label people read, so a
        caller that rebuilt that mapping itself would be a second source for a
        fact only the adapter owns.  A picked roster is read once more without
        forcing a refresh: the picker was just painted by the same document.
        """

        module = self._managed_account_module({"kind": auth_kind})
        if module is None:
            return []
        provider_id = module.AUTH_KIND_TO_PROVIDER[auth_kind]
        display = module.DISPLAY_NAMES[provider_id]
        try:
            # The roster is an external worker read.  Keep the local draft
            # lane available while that read starts or refreshes the worker.
            with self._io_gate():
                document = self._managed_account_runtime(module).models(
                    provider_id, refresh=selected is None
                )
        except Exception:
            raise DomainError(f"The {display} model list is unavailable") from None
        # Adding the account just answered the account question, so the state
        # the worker reported becomes what later projections project.
        self._managed_account_remember({"providers": {provider_id: document.get("status")}})
        if document.get("available") is not True:
            # An unstaged package is a different problem from a signed-out
            # account: the first asks for a build, the second for a sign-in.
            if str(document.get("detail", "")) == "integration_unstaged":
                raise DomainError(f"The {display} integration is unavailable")
            raise DomainError(f"Sign in to {display} before adding this account")
        # The import just read the account's own catalog, so the windows it
        # states are known before the provider exists.  Without this the row
        # stayed empty until some later pane read happened to refill it, and
        # the account's 国际版 models reported nothing at all right after the
        # one read that had the numbers in hand.
        self._remember_published_windows(provider_id, document.get("models"))
        self._remember_published_reasoning(provider_id, document.get("models"))
        entries = [
            entry
            for entry in document.get("models") or []
            if isinstance(entry, Mapping) and str(entry.get("id", "")).strip()
        ]
        if selected is not None:
            by_id = {str(entry.get("id", "")).strip(): entry for entry in entries}
            wanted: set[str] = set()
            for selector in selected:
                entry = ProvidersModelsDomain._catalog_entry_for_selector(
                    by_id, str(selector).strip()
                )
                if entry is None:
                    raise DomainError(
                        "The service catalog no longer lists a selected model"
                    )
                wanted.add(str(entry.get("id", "")).strip())
            # The pick list is the catalog's order, not the order a picker
            # happened to report its ticks in: one roster files one way.
            entries = [
                entry for entry in entries if str(entry.get("id", "")).strip() in wanted
            ]
        models: list[dict[str, Any]] = []
        taken_names: set[str] = set()
        for entry in entries:
            model_id = str(entry.get("id", "")).strip()
            # Two entries stating one public name would be two routes a client
            # cannot tell apart, so the second is disambiguated exactly as a
            # pick from the chooser is (the ``(2)`` suffix of ``_unique_lane_name``).
            name = ProvidersModelsDomain._unique_lane_name(
                model_id,
                {},
                taken_names,
                preferred=str(entry.get("publicName") or ""),
            )
            taken_names.add(public_name_key(name))
            model: dict[str, Any] = {
                # The catalog's own public name when it states one that differs
                # from the id it is called by, filed under the import spelling.
                # A roster can state a wire key apart from the label the
                # catalog shows, so the row takes the label and the upstream
                # keeps its own key; a client types the one spelling every
                # route of the model shares.
                "name": name,
                "upstream_model": model_id,
                "enabled": True,
                # An imported roster is a set of peers, not a ranked list: every
                # route starts on the same order, so the picker's order is the
                # user's to set rather than an accident of the catalog's order.
                "order": IMPORTED_MODEL_ORDER,
            }
            models.append(model)
        if not models and selected is None:
            raise DomainError(f"The {display} account reported no models")
        return models

    def _our_free_model_catalog_models(
        self,
        auth_kind: str,
        provider_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Import one channel of the staged adapter's live roster as its models.

        The upstream owns which free models it serves, which channel serves
        each, and which surface that channel answers on, so all three are read
        from the adapter rather than guessed here.

        One provider per channel is why this filters: the roster arrives whole,
        because one worker serves every channel, but a provider row only lists
        the rows its own channel serves.  Importing the whole roster into each
        row would list every model once per provider and route each of them over
        a wire the other rows do not have.
        """

        provider_id = provider_id or our_free_model_module.AUTH_KIND_TO_PROVIDER[auth_kind]
        try:
            # Importing the live catalog must not occupy the provider writer
            # lane while the worker or its upstream is slow.
            with self._io_gate():
                document = self._our_free_model_runtime().models(provider_id, refresh=True)
        except our_free_model_module.OurFreeModelCatalogUnavailable:
            self._our_free_model_runtime().ensure_configured()
            return []
        except Exception:
            raise DomainError("The Our Free Model catalog is unavailable") from None
        if document.get("available") is not True:
            raise DomainError(
                "The Our Free Model integration could not be reached from this machine"
            )
        # The import just read the lane's catalog, so the windows it states are
        # known before the provider exists: a route added from this roster
        # reports its upstream's number without paying for a second read.
        self._remember_published_windows(provider_id, document.get("models"))
        self._remember_published_reasoning(provider_id, document.get("models"))
        # The picker split this roster came with.  Recorded beside the windows
        # for the same reason: a saved route reports the group its own catalog
        # put it in, and a projection may not guess one.
        self._remember_lane_routes(provider_id, document.get("routes"))
        self._remember_lane_channels(provider_id, document.get("channels"))
        self._remember_lane_wires(provider_id, document.get("wires"))
        channels = document.get("channels") or {}
        wires = document.get("wires") or {}
        models: list[dict[str, Any]] = []
        for entry in document.get("models") or []:
            if not isinstance(entry, Mapping):
                continue
            model_id = str(entry.get("id", "")).strip()
            if not model_id:
                continue
            # Which channel serves this row is the upstream's answer, and it is
            # what decides whether this provider lists it at all.
            if our_free_model_module.provider_for_channel(
                channels.get(model_id) if isinstance(channels, Mapping) else ""
            ) != provider_id:
                continue
            model: dict[str, Any] = {
                "name": _public_name_for_lane_id(model_id),
                "upstream_model": model_id,
                "enabled": True,
                "order": IMPORTED_MODEL_ORDER,
            }
            # The surface this row answers on, as the upstream routes it.  Pinned
            # because no other surface exists for it: the package picks one per
            # id, and a fallback that "tried" the other would report a protocol
            # the row never offered.
            wire = wires.get(model_id) if isinstance(wires, Mapping) else None
            if wire == "responses":
                model["upstream_url_surface"] = "openai/responses"
                model["upstream_protocol_mode"] = "fixed"
            elif wire == "chat":
                model["upstream_url_surface"] = "openai/chat"
                model["upstream_protocol_mode"] = "fixed"

            models.append(model)
        if not models:
            raise DomainError("The Our Free Model catalog reported no models")
        return models

    def _workbuddy_operation(self, action: str, data: Mapping[str, Any]) -> None:
        """Answer the wizard's account and catalog questions.

        Both actions are reads: they never edit the draft, and the caller sees
        the result as this domain's ``operation_summary``.
        """

        try:
            provider_id = workbuddy_module.validated_provider(
                data.get("provider", workbuddy_module.WORKBUDDY_PROVIDER)
            )
        except ValueError:
            raise DomainError("The requested WorkBuddy provider is unavailable") from None
        runtime = self._workbuddy()
        try:
            if action == "workbuddy_login":
                # Opening the desktop app is how this account signs in: the
                # app owns the credential, so the pane can only hand the user
                # to it and then re-read what it wrote.
                with self._io_gate():
                    document = runtime.open_desktop_app(provider_id)
                self._last_operation = {
                    "operation": action,
                    "provider": provider_id,
                    "app_name": str(document.get("app_name", "")),
                    "app_path": str(document.get("app_path", "")),
                    "opened": document.get("opened") is True,
                }
                return
            if action == "workbuddy_status":
                # Opening the provider re-reads the account on every entry, and
                # each read may start a worker, read the desktop credential and
                # ask upstream for the credit.  A window that already covers
                # this account answers from the observation instead -- see
                # ``_workbuddy_recheck_seconds``.  The section's own 刷新 button
                # passes ``refresh``, which always reads for real.
                refresh = bool(data.get("refresh"))
                if not refresh:
                    remembered = self._workbuddy_recent_status(provider_id)
                    if remembered is not None:
                        # Nothing new was learned, so the observation is left
                        # exactly as it is: re-recording it would restamp the
                        # clock the window measures and the window would never
                        # expire under repeated entries.
                        self._last_operation = {
                            "operation": action,
                            "available": True,
                            "detail": "",
                            "providers": dict(remembered["providers"]),
                            "remembered": True,
                        }
                        return
                with self._io_gate():
                    document = runtime.status(refresh=refresh)
                providers = document.get("providers")
                # The pane asked the account question directly, so what came
                # back becomes the state every later projection reports.
                self._managed_account_remember(document)
                self._last_operation = {
                    "operation": action,
                    "available": document.get("available") is True,
                    "detail": str(document.get("detail", "")),
                    "providers": dict(providers) if isinstance(providers, Mapping) else {},
                }
                return
            # The catalog behind the pane's 倍率 column is the same document for
            # every route on this account, so a read that did not ask to refresh
            # is served from the worker client's remembered answer.  The pane's
            # 刷新 button and the account import pass ``refresh``, which reaches
            # upstream; anything else would fetch the whole desktop catalog again
            # on every model switch.
            with self._io_gate():
                document = runtime.models(provider_id, refresh=bool(data.get("refresh", False)))
        except Exception:
            raise DomainError("The WorkBuddy integration is unavailable") from None
        # A catalog read answers the account question too, and the worker's own
        # status rides that response.
        self._managed_account_remember({"providers": {provider_id: document.get("status")}})
        self._remember_published_rates(provider_id, document.get("models"))
        self._remember_published_windows(provider_id, document.get("models"))
        self._remember_published_reasoning(provider_id, document.get("models"))
        self._last_operation = {
            "operation": action,
            "provider": provider_id,
            "display_name": workbuddy_module.WORKBUDDY_DISPLAY_NAMES[provider_id],
            **document,
        }

    def _service_catalog_operation(self, requested_provider: str, *, refresh: bool) -> None:
        """Read one managed service's own catalog and answer under its own name.

        Both bundled workers publish a catalog their account's routes follow,
        and each one answers under the operation name its own adapter uses.
        A surface that asks which catalog belongs to which service gets this
        one dispatcher rather than naming a product, so a service that later
        publishes a catalog is answered here too.
        """

        provider_id = requested_provider.strip()
        if not provider_id:
            raise DomainError("The requested service provider is unavailable")
        module = self._managed_account_module_for_provider(provider_id)
        if module is not None:
            try:
                runtime = self._managed_account_runtime(module)
                with self._io_gate():
                    document = runtime.models(module.validated_provider(provider_id), refresh=refresh)
            except ValueError:
                raise DomainError("The requested service provider is unavailable") from None
            except Exception:
                raise DomainError(
                    f"The {module.DISPLAY_NAMES[provider_id]} integration is unavailable"
                ) from None
            self._managed_account_remember({"providers": {provider_id: document.get("status")}})
            self._remember_published_rates(provider_id, document.get("models"))
            self._remember_published_windows(provider_id, document.get("models"))
            self._remember_published_reasoning(provider_id, document.get("models"))
            self._last_operation = {
                "operation": module.MODELS_OPERATION,
                "provider": provider_id,
                "display_name": module.DISPLAY_NAMES[provider_id],
                **document,
            }
            return
        try:
            provider_id = our_free_model_module.validated_provider(provider_id)
        except ValueError:
            raise DomainError("The requested Our Free Model provider is unavailable") from None
        try:
            runtime = self._our_free_model_runtime()
            with self._io_gate():
                document = runtime.models(provider_id, refresh=refresh)
        except Exception:
            raise DomainError("The Our Free Model integration is unavailable") from None
        self._remember_published_windows(provider_id, document.get("models"))
        self._remember_published_reasoning(provider_id, document.get("models"))
        self._last_operation = {
            "operation": "our_free_model_models",
            "provider": provider_id,
            "display_name": our_free_model_module.OUR_FREE_MODEL_DISPLAY_NAMES.get(
                provider_id, our_free_model_module.OUR_FREE_MODEL_DISPLAY_NAME
            ),
            **document,
        }

    def _our_free_model_operation(self, action: str, data: Mapping[str, Any]) -> None:
        """Answer the wizard's catalog and status questions.

        This lane has no account to report and no sign-in this app can start or
        end, so both actions are catalog reads: the caller sees the result as
        this domain's ``operation_summary``, and a snapshot never pays for one.
        """

        try:
            provider_id = our_free_model_module.validated_provider(
                data.get("provider", our_free_model_module.OUR_FREE_MODEL_PROVIDER)
            )
        except ValueError:
            raise DomainError("The requested Our Free Model provider is unavailable") from None
        runtime = self._our_free_model_runtime()
        try:
            if action == "our_free_model_status":
                with self._io_gate():
                    document = runtime.status(refresh=bool(data.get("refresh", False)))
                providers = document.get("providers")
                self._last_operation = {
                    "operation": action,
                    "available": document.get("available") is True,
                    "detail": str(document.get("detail", "")),
                    "providers": dict(providers) if isinstance(providers, Mapping) else {},
                }
                return
            # The catalog is the same document for every route on this lane, so
            # a read that did not ask to refresh is served from the worker
            # client's remembered answer.  The pane's 刷新 button and the lane
            # import pass ``refresh``, which reaches upstream; anything else
            # would fetch the whole Zen directory again on every model switch.
            with self._io_gate():
                document = runtime.models(provider_id, refresh=bool(data.get("refresh", False)))
        except Exception:
            raise DomainError("The Our Free Model integration is unavailable") from None
        # The lane's catalog is where its own window per free model is read, so
        # the same answer that lists the roster also becomes what a projection
        # reports for a route on it.
        self._remember_published_windows(provider_id, document.get("models"))
        self._remember_published_reasoning(provider_id, document.get("models"))
        self._remember_lane_channels(provider_id, document.get("channels"))
        self._last_operation = {
            "operation": action,
            "provider": provider_id,
            "display_name": our_free_model_module.OUR_FREE_MODEL_DISPLAY_NAMES.get(
                provider_id, our_free_model_module.OUR_FREE_MODEL_DISPLAY_NAME
            ),
            **document,
        }

    # One service account read answers later reads of the same account for this
    # long.  Selecting a WorkBuddy provider reads its desktop-app account and
    # catalog, and every entry into the pane repeats that read, so without a
    # window each visit starts the worker and re-reads the credential and the
    # credit upstream.  The pane applies the window before it asks, and Core
    # applies the same number to its own answer below, so a read that arrives
    # anyway still cannot rewrite a fresh observation.
    DEFAULT_SERVICE_ACCOUNT_RECHECK_SECONDS = 60.0
    SERVICE_ACCOUNT_RECHECK_KEY = "YOUNG_ROUTER_SERVICE_ACCOUNT_RECHECK_SECONDS"

    def _workbuddy_recheck_seconds(self) -> float:
        """The configured window, read from the runtime settings file.

        Read per check rather than cached so a change applies on the next
        entry, and a settings file that cannot be read leaves the default in
        place instead of failing an account read.
        """

        raw = runtime_setting_text(self.SERVICE_ACCOUNT_RECHECK_KEY, path=self.runtime_settings_path)
        return float(raw) if raw else self.DEFAULT_SERVICE_ACCOUNT_RECHECK_SECONDS

    def _workbuddy_recent_status(self, provider_id: str) -> dict[str, Any] | None:
        """The account answer this provider's observation still covers.

        A read inside the window is not a question to ask again: the account
        and its credit were just established, and re-reading them costs a
        worker round trip that can only repeat the answer already on screen.
        ``None`` is the one answer that says "ask for real" -- no observation
        yet, an observation outside the window, or a window of 0, which is how
        the runtime setting asks for a read on every entry.
        """

        window = self._workbuddy_recheck_seconds()
        if window <= 0:
            return None
        observed = self._managed_accounts_observed.get(provider_id)
        if not isinstance(observed, Mapping) or not str(observed.get("state", "")):
            return None
        stamped = observed.get("observed_at")
        if not isinstance(stamped, (int, float)) or isinstance(stamped, bool):
            return None
        if time.time() - float(stamped) >= window:
            return None
        return {
            "available": True,
            "providers": {provider_id: dict(observed)},
        }

    def _refresh_published_rates(self, provider: Mapping[str, Any]) -> bool:
        """Learn the rates this provider's own account publishes, once.

        Called only from an explicit edit that asks a route to follow a rate.
        A snapshot, a load, and a projection must never reach this: it may
        start a worker and read the account's catalog, so it belongs to a
        user's own action, never to rendering one.

        Answers whether this account's rates are known afterwards.  A kind that
        publishes no rate at all is not a failure to learn one -- its routes
        follow a station's multiplier instead, which the coordinator resolves
        -- so it answers ``True``.  Only an account that should have stated its
        rates and did not is ``False``.
        """

        auth_kind = self._provider_auth_state(provider)["kind"]
        if auth_kind not in managed_adapters.rate_publishing_auth_kinds():
            return True
        module = self._managed_account_module({"kind": auth_kind})
        if module is None:
            return True
        provider_id = managed_adapters.rate_provider_id(auth_kind)
        if not provider_id:
            return True
        if isinstance(self._published_rates.get(provider_id), Mapping):
            # The rates are already known; do not spend a read to learn them
            # again.  A wrong rate is corrected by reading the catalog (刷新),
            # which is the same place the 倍率 column comes from.
            return True
        try:
            worker = self._managed_account_runtime(module)
            with self._io_gate():
                document = worker.models(provider_id, refresh=False)
        except Exception:
            return False
        self._remember_published_rates(provider_id, document.get("models"))
        self._remember_published_windows(provider_id, document.get("models"))
        self._remember_published_reasoning(provider_id, document.get("models"))
        return isinstance(self._published_rates.get(provider_id), Mapping)

    def _remember_published_rates(self, provider_id: str, models: object) -> None:
        """Remember the rate one account's catalog states for each model.

        A route set to follow its rate needs the number at Apply time, when no
        live read may be spent: a catalog read is where the account states
        what each model bills at, so it is recorded here as it arrives.
        """

        rates: dict[str, float] = {}
        if isinstance(models, Sequence) and not isinstance(models, (str, bytes, bytearray)):
            for entry in models:
                if not isinstance(entry, Mapping):
                    continue
                model_id = str(entry.get("id", "")).strip()
                rate = managed_adapters.model_rate(entry)
                if not model_id or rate is None:
                    continue
                rates[model_id] = float(rate)
        if rates:
            self._published_rates[provider_id] = rates
            self._publish_published_rates(provider_id, rates)

    def _publish_published_rates(self, provider_id: str, rates: Mapping[str, float]) -> None:
        """Keep the proxy's credit gate on the rates this account last published.

        A zero credit only excludes priced routes, and this map is where the
        account says which of its models cost nothing.  Publishing it beside
        the credit keeps the two statements from disagreeing: an unpriced
        route is not read as free, and a stated zero rate is not read as
        absent.
        """

        try:
            account_credits.observe_rates(self.config_path, provider_id=provider_id, rates=rates)
        except Exception:
            note("managed account rate observation could not be published")

    def _remember_published_windows(self, provider_id: str, models: object) -> None:
        """Remember the context window one account's catalog states per model.

        The window a route will actually read is the upstream's own number, and
        two variants of one public name state different ones.  Recording them
        together lets each route report the number its own upstream stated
        instead of one inferred for the public name they share.
        """

        windows: dict[str, int] = {}
        if isinstance(models, Sequence) and not isinstance(models, (str, bytes, bytearray)):
            for entry in models:
                if not isinstance(entry, Mapping):
                    continue
                model_id = str(entry.get("id", "")).strip()
                if not model_id:
                    continue
                # The upstream states two numbers and the larger one is the
                # window its requests actually get.  ``defaultContextWindow``
                # is the budget it asks for by default, ``maxInputTokens``
                # and ``supportedContextWindows`` are what it accepts, and a
                # measured 1,048,301-token request is answered by the same
                # endpoint that publishes the smaller default -- so reading
                # only the default reported a third of the real window and
                # made a route look full at a third of its capacity.  The
                # accepted set is the larger number whenever the upstream
                # states one at all.
                #
                # The spellings cover both vocabularies an integration uses.
                # WorkBuddy's catalog states camelCase (``contextWindow``),
                # while the free-model gateway states the snake_case ones a
                # public OpenAI record uses (``context_window``,
                # ``context_length``).  Reading only the camelCase keys left
                # every Our Free Model route with no recorded window at
                # all, so the pane fell back to the registry's default for the
                # public name and reported a number its own upstream never
                # stated.
                stated = [
                    number
                    for number in (
                        _positive_int(entry.get("maxInputTokens")),
                        _largest(entry.get("supportedContextWindows")),
                        _positive_int(entry.get("contextWindow")),
                        _positive_int(entry.get("context_window")),
                        _positive_int(entry.get("context_length")),
                        _positive_int(entry.get("defaultContextWindow")),
                        _positive_int(entry.get("max_input_tokens")),
                    )
                    if number is not None
                ]
                window = max(stated) if stated else None
                if window is None:
                    continue
                windows[model_id] = window
        if windows:
            self._catalog_windows[provider_id] = windows
            self._store_stated_windows(windows)

    def _remember_published_reasoning(self, provider_id: str, models: object) -> None:
        """Remember the reasoning ladder one account's catalog states per model.

        The route's own upstream is the authority for the tiers it accepts, and
        its catalog states them beside the window and the rate.  Recorded in the
        shared model-context cache so every reader -- the proxy's listing, the
        managed Codex catalog and the Antigravity bridge -- publishes that one
        ladder instead of a consensus inferred from public copies of the name.
        """

        readings: dict[str, dict[str, object]] = {}
        if isinstance(models, Sequence) and not isinstance(models, (str, bytes, bytearray)):
            for entry in models:
                if not isinstance(entry, Mapping):
                    continue
                model_id = str(entry.get("id", "")).strip()
                fact = self._published_reasoning(entry)
                if fact is not None and provider_id in workbuddy_module.WORKBUDDY_PROVIDERS:
                    fact = self._expand_workbuddy_reasoning(fact)
                if model_id and fact is not None:
                    readings[model_id] = fact
        if not readings:
            return
        self._catalog_reasoning[provider_id] = readings
        self._store_stated_reasoning(readings)

    @staticmethod
    def _expand_workbuddy_reasoning(fact: Mapping[str, object]) -> dict[str, object]:
        """Read a WorkBuddy entry's single named effort as its default.

        The staged library states the gateway's effort vocabulary as the live
        union ``low/medium/high/xhigh/max`` and treats a singular ``effort`` as
        a default rather than the model's only level.  The Hy4 entries use the
        plural form with one name (``["high"]``), but the CN gateway answers
        every level in that vocabulary on ``hy4flash`` with its own thinking
        budget; publishing only the named level left a thinking model with a
        one-notch picker.  A list that names two or more levels is a real
        restriction and is kept as stated.
        """

        levels = fact.get("supported_reasoning_levels")
        if not isinstance(levels, Sequence) or isinstance(levels, (str, bytes, bytearray)):
            return dict(fact)
        named = [level for level in levels if isinstance(level, str) and level != "none"]
        if len(named) != 1:
            return dict(fact)
        expanded: list[str] = list(workbuddy_module.THINKING_LEVELS)
        if "none" in levels:
            expanded.insert(0, "none")
        return {**fact, "supported_reasoning_levels": expanded}

    @staticmethod
    def _published_reasoning(entry: object) -> dict[str, object] | None:
        """The reasoning ladder one catalog entry states for its route.

        The worker's parsed catalog carries the upstream's ``reasoning`` object:
        ``supportedEfforts`` (the tiers it accepts), ``defaultEffort`` and
        ``canDisableThinking``.  The staged library folds the older singular
        ``effort`` spelling into that shape, so this reads one shape.  An entry
        that names no tier is not a statement that the route has none, so it is
        left to the public profiles.
        """

        if not isinstance(entry, Mapping):
            return None
        raw = entry.get("reasoning")
        if not isinstance(raw, Mapping):
            return None
        efforts = raw.get("supportedEfforts")
        if efforts is None:
            efforts = raw.get("supported_efforts")
        if efforts is None:
            efforts = raw.get("supportedReasoningLevels")
        if not isinstance(efforts, Sequence) or isinstance(efforts, (str, bytes, bytearray)):
            return None
        from ..model_contexts import REASONING_LEVELS

        levels: list[str] = []
        for value in efforts:
            if not isinstance(value, str):
                continue
            spelling = value.strip().casefold()
            if spelling == "off":
                spelling = "none"
            if spelling in REASONING_LEVELS and spelling not in levels:
                levels.append(spelling)
        levels = [level for level in REASONING_LEVELS if level in levels]
        can_disable = raw.get("canDisableThinking")
        if can_disable is None:
            can_disable = raw.get("can_disable_thinking")
        if can_disable is False:
            levels = [level for level in levels if level != "none"]
        elif can_disable is True and "none" not in levels:
            levels.insert(0, "none")
        if not levels:
            return None
        fact: dict[str, object] = {
            "reasoning": True,
            "supported_reasoning_levels": levels,
        }
        raw_default = raw.get("defaultEffort")
        if raw_default is None:
            raw_default = raw.get("default_effort")
        if isinstance(raw_default, str):
            default = raw_default.strip().casefold()
            if default == "off":
                default = "none"
            if default in levels:
                fact["default_reasoning_level"] = default
        return fact

    def _store_stated_reasoning(self, readings: Mapping[str, Mapping[str, object]]) -> None:
        """Write these readings where the proxy and the managed catalog read them."""

        try:
            self._context_registry().remember_stated_reasoning(readings)
        except Exception:
            # A pane read is not the place to fail over a cache write: the row
            # still reports this read from memory, and the next one retries.
            pass

    def _store_stated_windows(self, windows: Mapping[str, int]) -> None:
        """Write these readings where the managed catalog's writer can read them.

        The pane and the managed catalog are two domains with two registries,
        and only this one performs a catalog read.  Without a shared copy the
        catalog -- the file Codex actually compacts against -- resolved a model
        no profile knows to the unknown-model placeholder while the pane one
        pane away showed the window the upstream stated.
        """

        try:
            self._context_registry().remember_stated_windows(windows)
        except Exception:
            # A pane read is not the place to fail over a cache write: the row
            # still reports this read from memory, and the next one retries.
            pass

    def _remember_lane_routes(self, provider_id: str, routes: object) -> None:
        """Remember which picker group the upstream put each model in.

        The lane publishes two groups — everything this egress can use, and the
        models its regional gate refuses — and the membership is the upstream's
        own answer, not something this side can derive from an id.  Kept beside
        the published windows for the same reason: the pane reports it, and a
        projection may not start a worker to ask again.
        """

        membership: dict[str, str] = {}
        if isinstance(routes, Mapping):
            for route, ids in routes.items():
                name = str(route or "").strip()
                if not name or not isinstance(ids, Sequence) or isinstance(ids, (str, bytes, bytearray)):
                    continue
                for model_id in ids:
                    if isinstance(model_id, str) and model_id.strip():
                        membership[model_id] = name
        if membership:
            self._lane_routes[provider_id] = membership

    def _remember_lane_channels(self, provider_id: str, channels: object) -> None:
        """Remember which producer serves each row, as the catalog stated it.

        A row's id does not identify its producer, so this is the only record of
        it.  The anonymous lane names no producer and is stored as the empty
        string: an import that disambiguates a name still has to know that this
        row belongs to the lane that states nothing, rather than to whatever
        producer sorted first.
        """

        if not isinstance(channels, Mapping):
            return
        stored: dict[str, str] = {}
        for model_id, channel in channels.items():
            name = str(model_id or "").strip()
            if name:
                stored[name] = str(channel or "").strip()
        if stored:
            self._lane_channels_by_id[provider_id] = stored

    def _remember_lane_wires(self, provider_id: str, wires: object) -> None:
        """Remember which surface the upstream serves each row on.

        A provider-level default cannot state this: the package routes per id,
        and one channel's rows do not share one surface.  Kept beside the
        channels for the same reason -- the pane reports it, and a projection
        may not start a worker to ask again.
        """

        if not isinstance(wires, Mapping):
            return
        stored: dict[str, str] = {}
        for model_id, wire in wires.items():
            name = str(model_id or "").strip()
            surface = str(wire or "").strip()
            if name and surface in {"responses", "chat"}:
                stored[name] = surface
        if stored:
            self._lane_wires_by_id[provider_id] = stored

    def _remember_listing_windows(self, provider_id: str, windows: Mapping[str, int]) -> None:
        """Remember the windows one provider's own ``/v1/models`` listing stated.

        A listing answers for this provider alone, so it is remembered under
        the provider's own editor id rather than under an integration's catalog
        variant, which several providers can share.
        """

        if windows:
            self._listing_windows[provider_id] = dict(windows)

    def _published_window(
        self,
        provider: Mapping[str, Any],
        model: Mapping[str, Any],
    ) -> int | None:
        """The window this route's own upstream states for it, if it states one.

        Read from the numbers a live catalog read recorded, never from a read
        of its own: the pane reports this beside the route it belongs to, and a
        projection may not start a worker or reach the network.
        """

        model_id = self._wire_model_name(model)
        if not model_id:
            return None
        # A listing belongs to one provider, and a provider answers to both the
        # name a fetch addresses it with and the editor id a nameless one falls
        # back to.  Either identity finds the read that recorded the number.
        for identity in {str(provider.get("name", "")).strip(), self._editor_id(provider)}:
            listing = self._listing_windows.get(identity)
            if isinstance(listing, Mapping) and model_id in listing:
                return listing[model_id]
        auth_kind = self._provider_auth_state(provider)["kind"]
        if auth_kind not in managed_adapters.catalog_auth_kinds():
            return None
        if auth_kind in our_free_model_module.OUR_FREE_MODEL_AUTH_KINDS:
            # One login reaches both channels, so the auth kind alone names the
            # anonymous provider; the row's stored channel is the lane whose
            # catalog readings were recorded under this provider id.
            provider_id = our_free_model_module.CHANNEL_TO_PROVIDER.get(
                self._provider_channel_state(provider),
                our_free_model_module.OUR_FREE_MODEL_PROVIDER,
            )
        else:
            provider_id = managed_adapters.catalog_provider_id(auth_kind)
        if not provider_id:
            return None
        stored = self._catalog_windows.get(provider_id)
        return stored.get(model_id) if isinstance(stored, Mapping) else None

    def _lane_source(
        self,
        provider: Mapping[str, Any],
        model: Mapping[str, Any],
    ) -> str | None:
        """The picker group this lane serves one route from, or ``None``.

        Read from the membership the upstream published with its roster, never
        re-derived here: the upstream decides which models this egress can use
        and which its regional gate refuses, and the saved document keeps no
        such key.  Read only for a provider that authenticates as this lane, so
        a custom provider addressing the same host by hand is not labelled with
        a group it was never imported from.
        """

        if self._provider_auth_state(provider)["kind"] not in our_free_model_module.OUR_FREE_MODEL_AUTH_KINDS:
            return None
        model_id = self._wire_model_name(model)
        if not model_id:
            return None
        provider_id = our_free_model_module.CHANNEL_TO_PROVIDER.get(
            self._provider_channel_state(provider),
            our_free_model_module.OUR_FREE_MODEL_PROVIDER,
        )
        stored = self._lane_routes.get(provider_id)
        return stored.get(model_id) if isinstance(stored, Mapping) else None

    def _published_rate(
        self,
        provider: Mapping[str, Any],
        model: Mapping[str, Any],
    ) -> float | None:
        """The rate this route's own account publishes for it, if any."""
        auth_kind = self._provider_auth_state(provider)["kind"]
        if auth_kind not in managed_adapters.rate_publishing_auth_kinds():
            return None
        provider_id = managed_adapters.rate_provider_id(auth_kind)
        if not provider_id:
            return None
        model_id = self._wire_model_name(model)
        if not model_id:
            return None
        stored = self._published_rates.get(provider_id)
        return stored.get(model_id) if isinstance(stored, Mapping) else None

    def _published_rate_cached_only(
        self,
        provider: Mapping[str, Any],
        model: Mapping[str, Any],
    ) -> float | None:
        """The rate this route's own account publishes for it, using only cached data.
        
        This is a fast, non-blocking version of _published_rate that never triggers
        external calls (WorkBuddy, network requests, etc.). It only checks the
        _published_rates cache that was populated by previous explicit catalog reads.
        
        Use this during model addition and other operations where we want to use
        cached rates if available, but should not block on fetching them.
        """
        # Simply delegate to _published_rate, which already only checks the cache.
        # The actual fetching happens in _refresh_published_rates, which is only
        # called when explicitly requested (e.g., user clicks refresh or changes
        # to relay_multiplier mode).
        return self._published_rate(provider, model)

    def _managed_account_login_status(self, auth: Mapping[str, Any]) -> dict[str, Any]:
        """The worker's account record for one managed account provider.

        This is a live read: it may start the worker, resolve the credential
        and ask the upstream for the account's credit.  A snapshot must never
        pay for it — see :meth:`_managed_projection_status` for the value a
        projection projects instead.
        """

        module = self._managed_account_module(auth)
        if module is None:
            return {}
        try:
            provider = module.AUTH_KIND_TO_PROVIDER[str(auth.get("kind", ""))]
        except KeyError:
            return {}
        try:
            with self._io_gate():
                entry = self._managed_account_runtime(module).provider_status(provider)
        except Exception:
            return {}
        return dict(entry) if isinstance(entry, Mapping) else {}

    def _managed_projection_status(
        self, auth: Mapping[str, Any], *, allow_live: bool
    ) -> tuple[str, bool]:
        """Resolve ``(auth_status, configured)`` for a managed account login.

        ``allow_live`` is true only for an action that actually answered the
        account question — the explicit status read, a sign-in, or a create.
        Every other caller is a *projection*: the provider table,
        ``provider.patch``, a validation, a draft compare.  Those run on the
        path that serves ``CoreStore.snapshot()``, and the store holds its
        lock for the whole call, so one cold worker (a 45 s start, an upstream
        catalog and credit read) froze every window, and that window's own
        writes queued behind it and could not even report the wait that was
        holding it.  A projection therefore reports the last observed state
        instead of reaching for the worker, so one pane's account read can
        never disable the rest of the app.
        """

        module = self._managed_account_module(auth)
        if module is None:
            return "", False
        if allow_live:
            entry = self._managed_account_login_status(auth)
            self._managed_account_observe(auth, entry)
            return self._managed_account_auth_status(str(entry.get("state", ""))), str(entry.get("state", "")) == "signed-in"
        provider_id = module.AUTH_KIND_TO_PROVIDER.get(str(auth.get("kind", "")))
        if provider_id is None:
            return "", False
        observed = self._managed_accounts_observed.get(provider_id, {})
        state = str(observed.get("state", ""))
        return self._managed_account_auth_status(state), state == "signed-in"

    @staticmethod
    def _managed_account_auth_status(state: str) -> str:
        """The worker's own vocabulary, mapped onto the auth status set.

        A worker reports ``signed-in``/``signed-out``; the IPC contract reports
        ``signed_in``/``signed_out``.  The mapping is this domain's alone so
        both spellings resolve to one value everywhere it is read.
        """

        normalized = state.replace("-", "_").strip()
        if normalized in {"signed_in", "signed_out", "authorizing", "expired", "error", "unsupported"}:
            return normalized
        return ""

    def _managed_observed_account(self, auth: Mapping[str, Any]) -> dict[str, Any]:
        """The secret-free account facts a live read last observed."""

        module = self._managed_account_module(auth)
        if module is None:
            return {}
        provider_id = module.AUTH_KIND_TO_PROVIDER.get(str(auth.get("kind", "")))
        if provider_id is None:
            return {}
        observed = self._managed_accounts_observed.get(provider_id)
        return copy.deepcopy(observed) if isinstance(observed, Mapping) else {}

    def _managed_observation_facts(
        self, auth: Mapping[str, Any], *, observed: object = None
    ) -> dict[str, Any]:
        """The managed account facts a projection draws, narrowed for comparison.

        One producer for the two sides of ``auth_observation()``: a projection
        passes the record it just drew (``observed``), while a read compares the
        record it just wrote.  Both are the facts a pane paints, so a change here
        is exactly a change a window would show.  Only the read's own timestamp
        is left out: it moves on every answer without the account changing (see
        ``_MANAGED_OBSERVED_STAMP``).
        """

        record = observed if observed is not None else self._managed_observed_account(auth)
        if not isinstance(record, Mapping) or not record:
            return {}
        return {
            key: copy.deepcopy(value)
            for key, value in record.items()
            if key != _MANAGED_OBSERVED_STAMP
        }

    #: How often a headless Core refreshes a managed account's credit and
    #: catalog.  A status refresh is not free: the worker re-reads both regions'
    #: catalogs before it answers.  Four minutes keeps the gate's default
    #: five-minute freshness window armed with one read to spare, while the
    #: pane's own 60-second recheck window still governs a second entry.
    MANAGED_ACCOUNT_CREDIT_INTERVAL_SECONDS = 240.0

    def managed_account_credit_refresh_interval_seconds(self) -> float:
        """How often a headless Core re-reads its managed accounts.

        The pane's recheck window is a different statement: it says how long a
        *second entry* may reuse the observation.  This loop is the only reader
        on a host with no pane, and its read is the expensive one, so it runs
        slower than the pane's window and inside the proxy gate's freshness
        interval.
        """

        return self.MANAGED_ACCOUNT_CREDIT_INTERVAL_SECONDS

    def refresh_managed_account_credits(self, *, io_gate: Any = None) -> bool:
        """Publish what every configured managed account currently states.

        The proxy's balance gate reads ``account-credits.json``; Core is the
        only process that owns the worker that can answer the credit question.
        Nothing on a gateway opens the provider pane, so without this read the
        document never existed and a zero-balance account stayed eligible for
        every priced route.  The read is a background act, never a projection:
        snapshots still answer from the last observation.

        Returns whether a fact changed.  A fresh timestamp alone is not a
        change: emitting for it redrew every window once per interval for a
        number that had not moved.
        """

        module = None
        for provider in self._draft.get("providers", []):
            if not isinstance(provider, Mapping) or provider.get("enabled") is False:
                continue
            kind = str(self._provider_auth_state(provider).get("kind", ""))
            if not kind:
                continue
            candidate = self._managed_account_module({"kind": kind})
            if candidate is not None:
                module = candidate
                break
        if module is None:
            return False
        gate = io_gate if callable(io_gate) else nullcontext
        runtime = self._managed_account_runtime(module)
        before = self._managed_observation_facts_signature()
        rates_needed = {
            provider_id
            for provider_id in module.AUTH_KIND_TO_PROVIDER.values()
            if not isinstance(self._published_rates.get(provider_id), Mapping)
        }
        try:
            with gate():
                # ``refresh`` is what re-reads the credit.  The worker's plain
                # status answer is its last observation, so a non-refreshing
                # loop would publish the same number forever.
                document = runtime.status(refresh=True)
        except Exception:
            return False
        if not isinstance(document, Mapping) or document.get("available") is not True:
            return False
        self._managed_account_remember(document)
        providers = document.get("providers")
        for provider_id, entry in providers.items() if isinstance(providers, Mapping) else ():
            if not isinstance(entry, Mapping) or str(entry.get("state", "")) != "signed-in":
                continue
            if provider_id not in rates_needed:
                # The catalog is what says which routes are free, not what the
                # credit is.  A process that already holds it (a pane read or
                # an earlier pass) does not pay for a second upstream read on
                # every credit interval.
                continue
            try:
                with gate():
                    catalog = runtime.models(provider_id, refresh=False)
            except Exception:
                continue
            if isinstance(catalog, Mapping):
                self._remember_published_rates(provider_id, catalog.get("models"))
        return self._managed_observation_facts_signature() != before

    def _managed_observation_facts_signature(self) -> dict[str, tuple[Any, ...]]:
        """The account facts a background read can change, without its clock."""

        signature: dict[str, tuple[Any, ...]] = {}
        for provider_id, row in self._managed_accounts_observed.items():
            if not isinstance(row, Mapping):
                continue
            credits = row.get("credits")
            signature[provider_id] = (
                str(row.get("state", "")),
                json.dumps(credits, sort_keys=True, default=str) if isinstance(credits, Mapping) else "",
                str(row.get("nickname", "")),
                str(row.get("domain", "")),
            )
        return signature

    def _managed_account_observe(self, auth: Mapping[str, Any], entry: Mapping[str, Any]) -> None:
        """Remember what a live managed-account read just reported."""

        module = self._managed_account_module(auth)
        if module is None or not isinstance(entry, Mapping):
            return
        provider_id = module.AUTH_KIND_TO_PROVIDER.get(str(auth.get("kind", "")))
        if provider_id is None:
            return
        state = str(entry.get("state", ""))
        if not state:
            return
        previous = self._managed_accounts_observed.get(provider_id)
        previous = previous if isinstance(previous, Mapping) else {}
        stated_credits = entry.get("credits")
        # A catalog read answers the account question too, but not every worker
        # states the credit there, and a failed usage read reports the absence
        # without a ``total``.  An unstated credit is not a zero: keep the
        # number the last read that did state one observed, or the pane would
        # blank the balance every time its model list refreshed.
        credits_are_stated = isinstance(stated_credits, Mapping) and (
            "total" in stated_credits or stated_credits.get("unlimited") is True
        )
        credits = (
            dict(stated_credits)
            if credits_are_stated
            else dict(previous.get("credits", {}))
            if isinstance(previous.get("credits"), Mapping)
            else {}
        )
        self._managed_accounts_observed[provider_id] = {
            "state": state,
            "nickname": str(entry.get("nickname", "")),
            "domain": str(entry.get("domain", "")),
            # Where the credential came from is a fact a pane states: "the
            # desktop app is signed in" and "a token was pasted here" differ in
            # who keeps it current, and a remembered read must not lose which
            # one it saw.
            "signInSource": str(entry.get("signInSource", "")),
            "appProfile": str(entry.get("appProfile", "")),
            "credits": credits,
            "observed_at": time.time(),
        }
        self._publish_account_credits(provider_id, auth, state, stated_credits)

    def _publish_account_credits(
        self,
        provider_id: str,
        auth: Mapping[str, Any],
        state: str,
        credits: object,
    ) -> None:
        """Keep the proxy's credit gate on the last number a read stated.

        The proxy serves the routes and Core owns the worker that can answer
        the account's remaining credit, so the observation is published where
        both processes can read it.  Only the number and its stamp travel; a
        signed-out account publishes no spendable credit.
        """

        try:
            account_credits.observe_credits(
                self.config_path,
                provider_id=provider_id,
                auth_kind=str(auth.get("kind", "")),
                state=state,
                credits=credits,
            )
        except Exception:
            note("managed account credit observation could not be published")

    def _managed_observed_age_seconds(self, auth: Mapping[str, Any]) -> float | None:
        """How long ago one provider's account was last read, or ``None``.

        The pane reads this to apply Core's own account window before it asks,
        exactly as the relay account pane applies ``session_recheck_seconds``:
        one number, published by Core, so neither side decides alone whether a
        re-entry needs a worker round trip.
        """

        module = self._managed_account_module(auth)
        if module is None:
            return None
        provider_id = module.AUTH_KIND_TO_PROVIDER.get(str(auth.get("kind", "")))
        if provider_id is None:
            return None
        observed = self._managed_accounts_observed.get(provider_id)
        if not isinstance(observed, Mapping):
            return None
        stamped = observed.get("observed_at")
        if not isinstance(stamped, (int, float)) or isinstance(stamped, bool):
            return None
        return max(0.0, time.time() - float(stamped))

    def _provider_auth_configured(
        self, provider: Mapping[str, Any], auth: Mapping[str, Any], *, allow_live: bool = False
    ) -> bool:
        if auth.get("kind") in workbuddy_module.WORKBUDDY_AUTH_KINDS:
            return self._managed_projection_status(auth, allow_live=allow_live)[1]
        if auth.get("kind") in our_free_model_module.OUR_FREE_MODEL_AUTH_KINDS:
            # This lane authenticates itself: there is no credential of the
            # user's to be configured, so the lane is ready exactly when its
            # worker owner is present -- the same owner every read goes through,
            # which a bare domain supplies and a staged package backs.
            return self.our_free_model is not None or our_free_model_module.available()
        if auth.get("kind") == "openai_login":
            # The OpenAI status is a local file read plus a token-expiry check,
            # so a projection may take it.
            credential_ref = str(auth.get("credential_ref", "")).strip()
            if not credential_ref:
                return False
            try:
                return bool(
                    self._auth_manager().status("openai_login", credential_ref).get("configured")
                )
            except Exception:
                return False
        _name, value = self._provider_credential(provider)
        return bool(value)

    def _provider_auth_status(
        self, provider: Mapping[str, Any], auth: Mapping[str, Any], *, allow_live: bool = False
    ) -> str:
        kind = str(auth.get("kind", "api_key"))
        module = self._managed_account_module(auth)
        if module is not None:
            # The credential belongs to the integration's own worker: there is
            # no provider-auth manager session this app can start or end, only
            # the state its last read observed.
            return self._managed_projection_status(auth, allow_live=allow_live)[0] or (
                "signed_out" if module.available() else "unsupported"
            )
        if kind in our_free_model_module.OUR_FREE_MODEL_AUTH_KINDS:
            # No sign-in exists for this lane, so there is no login this app can
            # start or end: the state reports the integration, not an account.
            return "signed_in" if self.our_free_model is not None or our_free_model_module.available() else "unsupported"
        if kind == "openai_login":
            credential_ref = str(auth.get("credential_ref", "")).strip()
            if not credential_ref:
                return "signed_out"
            # The row answers for the service, so its state is the best one
            # any of its accounts is in: one signed-in account means the
            # service serves, and an account still authorizing means the
            # pane has a sign-in to follow even when another account is the
            # first one listed.
            #
            # An account waiting on a device code outranks a sibling whose old
            # credential merely aged out: 重新登录 on that sibling is the action
            # that produced the wait, and reporting the row as expired hid it,
            # so the pane never followed the sign-in it had just started.
            states: list[str] = []
            authorizing = False
            for entry in self._provider_accounts(provider):
                try:
                    state = str(
                        self._auth_manager()
                        .status(kind, entry["ref"])
                        .get("status", "signed_out")
                    )
                except Exception:
                    state = "error"
                if state == "authorizing":
                    authorizing = True
                states.append(state)
            if authorizing:
                return "authorizing"
            for candidate in ("signed_in", "expired", "error"):
                if candidate in states:
                    return candidate
            return "signed_out"
        return "signed_in" if self._provider_auth_configured(provider, auth) else "signed_out"

    def _provider_account_states(
        self, provider: Mapping[str, Any], auth: Mapping[str, Any]
    ) -> list[dict[str, Any]]:
        """Every account of this provider, with its own state and identity."""

        if auth.get("kind") != "openai_login":
            return []
        manager = None
        states: list[dict[str, Any]] = []
        for entry in self._provider_accounts(provider):
            ref = entry["ref"]
            status: dict[str, Any] = {}
            try:
                manager = manager or self._auth_manager()
                status = manager.status("openai_login", ref)
            except Exception:
                status = {}
            states.append(
                {
                    "ref": ref,
                    "label": entry.get("label", ""),
                    "serving": entry.get(self._ACCOUNT_SERVING_KEY) is not False,
                    "account": str(status.get("account", "") or ""),
                    "status": str(status.get("status", "signed_out") or "signed_out"),
                    "configured": bool(status.get("configured")),
                    "expires_at": status.get("expires_at"),
                    "active": bool(status.get("active")),
                }
            )
        return states

    def _provider_auth_account(self, auth: Mapping[str, Any]) -> str:
        """The account identity a credential states, or nothing.

        Read from the same live status the row's own state comes from, so the
        pane never has to open a credential file itself.
        """

        if auth.get("kind") != "openai_login":
            return ""
        ref = str(auth.get("credential_ref", "")).strip()
        if not ref:
            return ""
        try:
            account = self._auth_manager().status("openai_login", ref).get("account")
        except Exception:
            return ""
        return account if isinstance(account, str) and account else ""

    def _provider_auth_active(self, auth: Mapping[str, Any]) -> bool:
        if auth.get("kind") != "openai_login":
            return False
        ref = str(auth.get("credential_ref", "")).strip()
        if not ref:
            return False
        try:
            return bool(self._auth_manager().status("openai_login", ref).get("active"))
        except Exception:
            return False

    @staticmethod
    def _set_provider_source(provider: dict[str, Any], value: object) -> dict[str, str]:
        try:
            source = _provider_source(value, required=True)
        except ValueError:
            raise DomainError("Provider source is invalid") from None
        provider["provider_type"] = source["kind"]
        provider["relay_station_id"] = source.get("station_id", "")
        extra = dict(provider.get("extra", {})) if isinstance(provider.get("extra"), Mapping) else {}
        extra[MENU_PROVIDER_SOURCE_KEY] = copy.deepcopy(source)
        provider["extra"] = extra
        return source

    @staticmethod
    def _set_provider_auth(provider: dict[str, Any], value: object) -> dict[str, str]:
        try:
            auth = _provider_auth(value, required=True)
        except ValueError:
            raise DomainError("Provider authentication is invalid") from None
        provider["auth_kind"] = auth["kind"]
        provider["auth_credential_ref"] = auth.get("credential_ref", "")
        extra = dict(provider.get("extra", {})) if isinstance(provider.get("extra"), Mapping) else {}
        if auth["kind"] == "api_key":
            extra.pop(MENU_PROVIDER_AUTH_KEY, None)
            provider.pop("auth_credential_ref", None)
        else:
            extra[MENU_PROVIDER_AUTH_KEY] = copy.deepcopy(auth)
        provider["extra"] = extra
        return auth

    @staticmethod
    def _new_provider_auth_ref() -> str:
        return f"provider-auth-{uuid.uuid4().hex}"

    # ------------------------------------------------------------------
    # Accounts of one login-backed provider
    #
    # A ChatGPT provider is a *service*, not an account: one OpenAI row owns the
    # accounts signed in to it, exactly as one relay station owns its relay
    # accounts.  Signing in again must therefore add an account to the row, not
    # a second row with a second name, and every account states its own
    # credential reference because every account is served by its own
    # deployment.
    # ------------------------------------------------------------------

    _ACCOUNT_SERVING_KEY = "enabled"

    @classmethod
    def _provider_accounts(cls, provider: Mapping[str, Any]) -> list[dict[str, Any]]:
        """The accounts of one login-backed provider, oldest first.

        A provider written by an older build carries one credential reference
        and no list; it reads as a provider with exactly that one account, so
        every existing installation keeps serving without a migration step.
        """

        raw = provider.get("auth_accounts")
        accounts: list[dict[str, Any]] = []
        if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes, bytearray)):
            for entry in raw:
                if not isinstance(entry, Mapping):
                    continue
                ref = str(entry.get("ref", "")).strip()
                if not ref:
                    continue
                accounts.append(
                    {
                        "ref": ref,
                        "label": str(entry.get("label", "")).strip()[:320],
                        cls._ACCOUNT_SERVING_KEY: entry.get(cls._ACCOUNT_SERVING_KEY) is not False,
                    }
                )
        if not accounts:
            legacy = provider.get("auth_credential_ref")
            if isinstance(legacy, str) and legacy.strip():
                accounts.append(
                    {"ref": legacy.strip(), "label": "", cls._ACCOUNT_SERVING_KEY: True}
                )
        return accounts

    @classmethod
    def _set_provider_accounts(
        cls, provider: dict[str, Any], accounts: Sequence[Mapping[str, Any]]
    ) -> list[dict[str, Any]]:
        """Store the list, and keep the legacy single reference in step.

        The first account is mirrored into ``auth_credential_ref`` because the
        config writer, the proxy patch's older shape, and earlier builds all
        read that one field.  Nothing else in this module reads it for routing.
        """

        normalized = [
            {
                "ref": str(entry.get("ref", "")).strip(),
                "label": str(entry.get("label", "")).strip()[:320],
                cls._ACCOUNT_SERVING_KEY: entry.get(cls._ACCOUNT_SERVING_KEY) is not False,
            }
            for entry in accounts
            if isinstance(entry, Mapping) and str(entry.get("ref", "")).strip()
        ]
        if normalized:
            provider["auth_accounts"] = normalized
            provider["auth_credential_ref"] = normalized[0]["ref"]
        else:
            provider.pop("auth_accounts", None)
            provider.pop("auth_credential_ref", None)
        return normalized

    @classmethod
    def _configure_provider_auth(
        cls,
        provider: dict[str, Any],
        kind: object,
        *,
        existing_refs: set[str] | None = None,
    ) -> dict[str, str]:
        auth_kind = str(kind or "api_key").strip() or "api_key"
        try:
            current = cls._provider_auth_state(provider)
        except DomainError:
            current = {"kind": "api_key"}
        credential_ref = (
            current.get("credential_ref", "")
            if current.get("kind") == auth_kind
            else ""
        )
        if auth_kind != "api_key" and not credential_ref:
            credential_ref = cls._new_provider_auth_ref()
            if existing_refs:
                base_ref = credential_ref
                suffix = 2
                while credential_ref in existing_refs:
                    credential_ref = f"{base_ref}-{suffix}"
                    suffix += 1
        auth = cls._set_provider_auth(
            provider,
            {
                "kind": auth_kind,
                **({"credential_ref": credential_ref} if credential_ref else {}),
            },
        )
        if auth_kind == "openai_login":
            provider["api_base"] = ""
            cls._sync_primary_api_key(provider, [])
            # One created provider owns one account until more sign in.  Written
            # as a list from the first write, so every later read has a single
            # shape to project instead of a special case.
            if credential_ref:
                cls._set_provider_accounts(
                    provider,
                    cls._provider_accounts(provider)
                    or [{"ref": credential_ref, "label": ""}],
                )
        elif auth_kind in workbuddy_module.WORKBUDDY_AUTH_KINDS:
            # The provider points at this Core's own loopback worker, never at
            # the product's upstream: the worker owns the credential, the
            # request fingerprint, and every wire quirk.  Both the base URL and
            # the key stay environment references, so the worker port and its
            # bearer never enter config.yaml.
            module = workbuddy_module
            provider_id = module.AUTH_KIND_TO_PROVIDER[auth_kind]
            provider["api_base"] = module.api_base_reference(provider_id)
            cls._sync_primary_api_key(
                provider,
                [
                    {
                        "id": cls._new_provider_key_id(),
                        "name": module.API_KEY_NAME,
                        "value": module.api_key_reference(provider_id),
                        "source": {"kind": "independent"},
                    }
                ],
            )
        elif auth_kind in our_free_model_module.OUR_FREE_MODEL_AUTH_KINDS:
            # The provider points at this Core's own loopback worker, never at
            # the Zen upstream: the worker owns the request fingerprint and
            # every wire quirk.  Both the base URL and the key stay environment
            # references, so the worker port and its bearer never enter
            # config.yaml.
            provider_id = our_free_model_module.AUTH_KIND_TO_PROVIDER[auth_kind]
            provider["api_base"] = our_free_model_module.api_base_reference(provider_id)
            cls._sync_primary_api_key(
                provider,
                [
                    {
                        "id": cls._new_provider_key_id(),
                        "name": our_free_model_module.API_KEY_NAME,
                        "value": our_free_model_module.api_key_reference(provider_id),
                        "source": {"kind": "independent"},
                    }
                ],
            )
        return auth

    @classmethod
    def _apply_auth_to_models(cls, provider: dict[str, Any], auth_kind: str) -> None:
        models = provider.get("models")
        if not isinstance(models, list):
            return
        keys = cls._provider_api_keys(provider)
        selected_key = (
            keys[0]
            if auth_kind in {
                *workbuddy_module.WORKBUDDY_AUTH_KINDS,
                *our_free_model_module.OUR_FREE_MODEL_AUTH_KINDS,
            } and keys
            else None
        )
        default_surface, default_mode = cls._account_route_defaults(provider)
        provider_base_surface = infer_api_surface(cls._provider_api_base(provider))
        for model in models:
            if not isinstance(model, dict):
                continue
            # A route the user has already decided keeps its decision.  The
            # pane offers 协议方式 and the backup protocol on every route, and
            # this function runs on *every* model of the provider whenever one
            # model is added, so assigning here unconditionally would rewrite
            # the whole group's protocol each time the roster grows — including
            # a surface the user picked against the account's own default.
            if default_surface and not str(model.get("upstream_url_surface", "")).strip():
                model["upstream_url_surface"] = default_surface
            if not str(model.get("upstream_url_surface", "")).strip():
                model["upstream_url_surface"] = (
                    infer_api_surface(str(model.get("api_base", "")).strip())
                    or provider_base_surface
                    or infer_upstream_fallback_surface(model.get("litellm_model"))
                )
            if not str(model.get("upstream_protocol_mode", "")).strip():
                # A provider that owns its transport states one mode for all of
                # its routes.  A plain key states none, so the mode follows the
                # route's own surface: an Anthropic-wire route starts pinned to
                # the wire it serves, and every other route keeps following the
                # client.
                model["upstream_protocol_mode"] = (
                    default_mode if default_surface else default_upstream_protocol_mode(
                        model.get("upstream_url_surface"),
                        model.get("litellm_model"),
                    )
                )
            model["litellm_model"] = cls._canonical_upstream_model(
                model.get("litellm_model"), model, provider
            )
            # A row whose transport owns its only slot restates that slot on
            # every route, because there is exactly one credential to state.
            # An account-backed row is the opposite: it holds several credentials
            # (accounts and custom keys), and every route answers with the one it
            # names — so clearing the key here is what left each model listed
            # under the row's accounts and never under the key that served it.
            if selected_key is not None:
                model["provider_key_id"] = selected_key["id"]
                model["api_key_name"] = selected_key["name"]

    @staticmethod
    def _sync_provider_identity_to_models(provider: dict[str, Any]) -> None:
        """Keep every staged model on its provider's name.

        The provider's base URL is deliberately *not* copied onto its routes.
        A route inherits its provider's address (``config.dump`` emits the
        provider's anchor for a route that states none), so the copy carried
        no information the document did not already have — and it went stale
        the moment the provider moved.  A station binding stamps the base it
        read *before* the same Apply's materialization rewrites the provider's
        base from the station, so the copied literal outlived the address it
        was copied from and the dumper then kept it as a per-route override.
        One provider, one base URL: the provider holds it, its routes inherit
        it.
        """

        name = str(provider.get("name", "")).strip()
        models = provider.get("models")
        if not isinstance(models, list):
            return
        for model in models:
            if not isinstance(model, dict):
                continue
            model["provider"] = name

    @staticmethod
    def _order_value(value: object, *, label: str = "Route order") -> int | float:
        try:
            return _menu_order(value, label)
        except ValueError:
            raise DomainError(f"{label} is invalid") from None

    @staticmethod
    def _new_provider_key_id() -> str:
        return f"provider-slot-{uuid.uuid4().hex}"

    @classmethod
    def _provider_api_keys(cls, provider: Mapping[str, Any]) -> list[dict[str, Any]]:
        raw_keys = provider.get("api_keys", [])
        if raw_keys is None:
            return []
        if not isinstance(raw_keys, list):
            raise DomainError("Provider API keys are invalid")
        keys: list[dict[str, Any]] = []
        provider_name = str(provider.get("name", "")).strip()
        seen_ids: set[str] = set()
        for item in raw_keys:
            if not isinstance(item, Mapping):
                raise DomainError("Provider API keys are invalid")
            copied = copy.deepcopy(dict(item))
            key_name = cls._api_key_name(copied.get("name"))
            try:
                provider_key_id = _provider_key_id(copied.get("id"))
            except ValueError:
                raise DomainError("Provider API key ID is invalid") from None
            provider_key_id = provider_key_id or _stable_provider_key_id(
                provider_name, key_name
            )
            if provider_key_id in seen_ids:
                raise DomainError("Provider API key IDs must be unique")
            seen_ids.add(provider_key_id)
            copied["id"] = provider_key_id
            copied["name"] = key_name
            copied["source"] = cls._provider_key_source(copied.get("source"))
            keys.append(copied)
        return keys

    @classmethod
    def _sync_primary_api_key(cls, provider: dict[str, Any], keys: list[dict[str, Any]]) -> None:
        normalized = cls._provider_api_keys({**provider, "api_keys": keys})
        extra = dict(provider.get("extra", {})) if isinstance(provider.get("extra"), Mapping) else {}
        extra[MENU_RELAY_KEYS_KEY] = {
            "version": MENU_RELAY_KEYS_VERSION,
            "slots": [
                {
                    "id": item["id"],
                    "api_key_name": item["name"],
                    "source": copy.deepcopy(item["source"]),
                }
                for item in normalized
            ],
        }
        provider["extra"] = extra
        provider["api_keys"] = normalized
        first_value = normalized[0].get("value", "") if normalized else ""
        provider["api_key"] = first_value if isinstance(first_value, str) else ""

    @classmethod
    def _api_key_index(cls, keys: Sequence[Mapping[str, Any]], name: str) -> int:
        for index, item in enumerate(keys):
            if str(item.get("name", "")).strip() == name:
                return index
        raise DomainError("The selected API key is unavailable")

    @staticmethod
    def _provider_key_index(keys: Sequence[Mapping[str, Any]], provider_key_id: str) -> int:
        for index, item in enumerate(keys):
            if str(item.get("id", "")).strip() == provider_key_id:
                return index
        raise DomainError("The selected provider key is unavailable")

    def _provider_key_location(self, provider_key_id: object) -> tuple[int, int]:
        try:
            target = _provider_key_id(provider_key_id, required=True)
        except ValueError:
            raise DomainError("The selected provider key is unavailable") from None
        for provider_index, provider in enumerate(self._draft.get("providers", [])):
            if not isinstance(provider, Mapping):
                continue
            keys = self._provider_api_keys(provider)
            for key_index, item in enumerate(keys):
                if item["id"] == target:
                    return provider_index, key_index
        raise DomainError("The selected provider key is unavailable")

    def _model_provider_key(
        self,
        provider: Mapping[str, Any],
        model: Mapping[str, Any],
    ) -> dict[str, Any] | None:
        keys = self._provider_api_keys(provider)
        provider_key_id = str(model.get("provider_key_id", "")).strip()
        key_name = str(model.get("api_key_name", "")).strip()
        if provider_key_id:
            # A slot id can move without the user changing anything in the pane
            # (a renamed key re-derives it when the document is read back), while
            # the model keeps the key name.  Fall through to the name so the
            # binding heals instead of dropping to "no key" and leaving the list
            # out of step with the editor.
            for item in keys:
                if item["id"] == provider_key_id:
                    return item
        if key_name:
            for item in keys:
                if item["name"] == key_name:
                    return item
            return None
        if provider_key_id:
            # A slot the provider no longer carries is not the provider's first
            # key: resolving it here would rewrite the route's binding onto a
            # credential its user never chose (and persist that rewrite on the
            # next save).  It stays unresolved, and the pane marks the row.
            return None
        return keys[0] if keys else None

    def _restate_route_as_manual(self, model: dict[str, Any]) -> None:
        """Keep a route the material in hand cannot finish as a writable row.

        The document states such a route as following its group's multiplier,
        but that resolution carries no number — the station states none, or the
        group is not the catalogue that serves this upstream.  The dumper needs
        one order on every enabled route, so the row keeps the number it was
        following as its own manual order — the proxy's sort order is what the
        reader already sees, and taking the older number instead would move the
        row without anyone editing it.  A row that never got a number falls back
        to the manual order it carries.

        Only a row this Apply did not change reaches here; the edit that asked
        for the rate is refused where it is asked.
        """

        stated = model.get("effective_order")
        manual_order = self._order_value(
            stated
            if stated is not None and str(stated).strip()
            else model.get("manual_order", model.get("order", 0)),
            label="Manual route order",
        )
        model["order_mode"] = "manual"
        model["manual_order"] = manual_order
        model["effective_order"] = manual_order
        model["order"] = manual_order
        model["binding_health"] = {"status": "linked"}

    @staticmethod
    def _route_awaits_multiplier(model: Mapping[str, Any]) -> bool:
        """Whether this route's order is a number only the relay can state.

        One predicate, two readers: the validator names such a row as
        unfinished, and the coordinator asks which keys have to be resolved
        before the document can be written.  A row in this state carries no
        order of its own -- the station's group is the number -- so it cannot
        reach the dumper until the resolution that owns the key answers.
        """

        return (
            str(model.get("order_mode", "manual")).strip() == "relay_multiplier"
            and model.get("effective_order") in (None, "")
        )

    def relay_resolution_targets(self) -> list[dict[str, str]]:
        """The keys of the routes whose order waits on the station's number.

        A route following its group's multiplier states no order until the
        coordinator resolves the key it is bound to.  The binding projection the
        Apply compares cannot see that missing number -- it names the binding,
        not the derived value -- so a row whose number was cleared while its
        binding stayed put (a switch toggled off and on again inside one edit
        batch) read as "nothing relay-bound changed": the Apply took the local
        path, skipped the resolution, and the strict validator then refused the
        write for a group that states the number.  Naming those keys here is
        what makes every Apply resolve them, whether or not the edit moved the
        row it is about.

        A route whose key is not linked to a station is not this list's: no
        resolution can supply a number for it, and its own edit is refused where
        it is asked for (see ``_normalize_model_binding``).  A disabled route is
        still dumped into the companion file, so it is still asked for here.
        """

        targets: list[dict[str, str]] = []
        providers = self._draft.get("providers", [])
        if not isinstance(providers, list):
            return targets
        for provider in providers:
            if not isinstance(provider, Mapping):
                continue
            models = provider.get("models", [])
            if not isinstance(models, list) or not any(
                isinstance(model, Mapping) and self._route_awaits_multiplier(model)
                for model in models
            ):
                continue
            provider_name = str(provider.get("name", "")).strip() or self._editor_id(provider)
            try:
                keys = self._provider_api_keys(provider)
            except DomainError:
                # An unreadable key list is the validator's to name, not this
                # question's: no route on this row can be resolved until it is
                # fixed, and raising here would replace that sentence with an
                # outcome of the Apply nobody asked about.
                continue
            for model in models:
                if not isinstance(model, Mapping) or not self._route_awaits_multiplier(model):
                    continue
                key = _key_for_model(keys, model)
                if key is None:
                    continue
                source = key.get("source")
                if not isinstance(source, Mapping) or source.get("kind") != "relay":
                    continue
                targets.append(
                    {
                        "provider": provider_name,
                        "provider_key_id": str(key.get("id", "")).strip(),
                        "api_key_name": str(key.get("name", "")).strip(),
                    }
                )
        return targets

    @staticmethod
    def _route_has_rate_authority(
        provider: Mapping[str, Any],
        key: Mapping[str, Any] | None,
    ) -> bool:
        """Whether something outside this document states this route's rate.

        Two authorities can: a relay key, whose station states the group's
        multiplier, and a managed account whose own catalog states what each
        model bills at.  Both are the same relation — the route's order follows
        a number this app does not decide — so the mode has one gate that asks
        this question instead of naming either one.
        """

        if key is not None and isinstance(key.get("source"), Mapping):
            if key["source"].get("kind") == "relay":
                return True
        auth_kind = ProvidersModelsDomain._provider_auth_state(provider)["kind"]
        return auth_kind in managed_adapters.rate_publishing_auth_kinds()

    def _normalize_model_account(
        self,
        provider: Mapping[str, Any],
        model: dict[str, Any],
        *,
        staged: bool = True,
    ) -> None:
        """Keep one route's account and its key slot from disagreeing.

        An account-backed row serves its routes on one credential each: an
        account through the adapter, or a custom key at the service address.
        A route therefore states at most one of the two, and a route that names
        an account the row no longer owns is refused here rather than written as
        a deployment nothing can authenticate.  A document being read may not
        refuse, so its stale reference is dropped instead and the route falls
        back to the row's own default.

        A route that names neither follows the row's own default, and that
        default is not stored: it is the first account the row owns, which is
        what a document written before a route could name an account means.
        """

        try:
            auth_kind = self._provider_auth_state(provider)["kind"]
        except DomainError:
            auth_kind = "api_key"
        if auth_kind != "openai_login":
            model.pop("account_ref", None)
            return
        named_key_id = str(model.get("provider_key_id", "")).strip()
        named_key_name = str(model.get("api_key_name", "")).strip()
        named_account = str(model.get("account_ref", "")).strip()
        if named_key_id or named_key_name:
            # A key-backed route answers with that key.  An account reference
            # beside it would be a second credential for one deployment, and the
            # two would disagree the moment either changed.
            model.pop("account_ref", None)
            return
        if not named_account:
            return
        accounts = self._provider_accounts(provider)
        if not any(entry["ref"] == named_account for entry in accounts):
            if not staged:
                model.pop("account_ref", None)
                return
            raise DomainError("The selected provider account is unavailable")
        model["account_ref"] = named_account

    def _normalize_model_binding(
        self,
        provider: Mapping[str, Any],
        model: dict[str, Any],
        *,
        staged: bool = True,
    ) -> None:
        """Derive one route's binding state from its ProviderKey.

        ``staged`` distinguishes the two callers.  An edit (``staged``) may
        refuse: it is the user's own action, and a mode nothing can finish is
        better refused there than turned into a draft that blocks the whole
        provider.  A document being read may not — its rows are already saved,
        and a refusal here would make the pane unable to open the very document
        it has to repair — so the stored state is restated instead.
        """
        order_mode = str(model.get("order_mode", "manual")).strip() or "manual"
        if order_mode not in MODEL_ORDER_MODES:
            raise DomainError("Order mode must be manual or relay_multiplier")
        self._normalize_model_account(provider, model, staged=staged)
        explicit_key_id = str(model.get("provider_key_id", "")).strip()
        explicit_key_name = str(model.get("api_key_name", "")).strip()
        key = self._model_provider_key(provider, model)
        if key is not None and (explicit_key_id or explicit_key_name):
            # Only a binding the editor chose is stored.  A model without one
            # follows the provider's default key when the configuration is
            # materialized, so a newly added model never claims a key the user
            # did not select.
            model["provider_key_id"] = key["id"]
            model["api_key_name"] = key["name"]
        relay_selected = (
            key is not None
            and isinstance(key.get("source"), Mapping)
            and key["source"].get("kind") == "relay"
        )
        if order_mode == "relay_multiplier" and not self._route_has_rate_authority(provider, key):
            raise DomainError("Following a rate requires a provider key that publishes one")
        if order_mode == "relay_multiplier" and not relay_selected:
            # The authority here is the account's own catalog, and only that
            # catalog states the number.  A route staged to follow it with no
            # number in hand is a draft nothing can finish: the Apply never
            # starts (the dumper refuses a route with no order) and validation
            # reads *every* route of the provider, so the next edit of any row
            # here reported 更改未生效 with this one still marked. An explicit
            # edit reads rates before copying the draft; normalization only
            # uses the result already in hand.
            published = self._published_rate(provider, model)
            if published is None:
                if staged:
                    raise DomainError(
                        "Following a rate needs one this account has not published",
                        code="follow_rate_unavailable",
                    )
                # A saved row cannot be refused: it is already in the document
                # this pane has to be able to open.  It keeps the order it
                # states and reads as manual, so the next edit of any other row
            # is not blocked by a number nothing here can supply.
                order_mode = "manual"
        # ProviderKey.source is the single relation source of truth.  These
        # editor fields remain derived for old documents/UI readers, but they
        # are never accepted as an independent model-level binding contract.
        model["catalog_mode"] = "relay_linked" if relay_selected else "independent"
        # Legacy documents persist this compatibility field.  Derive it from
        # the model's ordinary upstream selection instead of accepting a
        # second, independently editable relay-model identity.
        model["source_model_id"] = self._wire_model_name(model) if relay_selected else ""
        model["order_mode"] = order_mode
        raw_manual_order = model.get("manual_order", model.get("order", 0))
        manual_order = self._order_value(raw_manual_order, label="Manual route order")
        model["manual_order"] = manual_order
        if order_mode == "manual":
            model["effective_order"] = manual_order
            model["order"] = manual_order
        else:
            effective = model.get("effective_order")
            if effective is None or str(effective).strip() == "":
                # Before Apply a relay multiplier has not been fetched yet, so
                # the placeholder below keeps the staged draft valid; the
                # coordinator is still the strict gate that writes the real
                # one.  A rate the account *has* published is already known,
                # so it materializes here instead of waiting for a fetch that
                # only a station read could satisfy.
                published = self._published_rate_cached_only(provider, model)
                model["effective_order"] = (
                    None if published is None else self._order_value(published, label="Model rate")
                )
                if published is not None:
                    model["order"] = model["effective_order"]
            else:
                model["effective_order"] = self._order_value(effective)
                model["order"] = model["effective_order"]
        model["binding_health"] = {
            "status": "linked" if relay_selected else "independent"
        }

    def _normalize_provider_model_bindings(
        self,
        providers: object,
    ) -> None:
        """Derive model relation state from ProviderKeys after loading.

        Legacy documents can carry model-level relay fields.  Reading them
        remains supported, but the selected ProviderKey wins immediately so
        stale metadata cannot survive in the staged editor state.

        A route whose order mode has no number yet is restated as manual here,
        where a stored document is read: a write cannot be refused for a row the
        user already saved, and a mode this app cannot finish would otherwise
        refuse every later edit of the provider.  The edit that asks for the
        mode is what learns (or refuses) the number; see
        ``_normalize_model_binding``.
        """

        if not isinstance(providers, list):
            return
        for provider in providers:
            if not isinstance(provider, dict):
                continue
            models = provider.get("models", [])
            if not isinstance(models, list):
                continue
            for model in models:
                if not isinstance(model, dict):
                    continue
                key = self._model_provider_key(provider, model)
                if str(model.get("order_mode", "manual")).strip() == "relay_multiplier":
                    # Two ways a stored mode has no number: it lost its
                    # authority entirely, or it keeps one (a relay key) that
                    # only the coordinator can resolve, and it was saved
                    # before that resolution ran.  The first is a mode the
                    # document may not state; the second is a draft waiting for
                    # its read, which the coordinator still completes.  Only
                    # the first is restated here.
                    if not self._route_has_rate_authority(provider, key):
                        manual_order = self._order_value(
                            model.get("manual_order", model.get("order", 0)),
                            label="Manual route order",
                        )
                        model.update(
                            {
                                "order_mode": "manual",
                                "manual_order": manual_order,
                                "effective_order": manual_order,
                                "order": manual_order,
                            }
                        )
                self._normalize_model_binding(provider, model, staged=False)

    def _dispatch_provider_key(self, action: str, data: Mapping[str, Any], *, credential: str = "") -> None:
        providers = self._draft["providers"]
        provider_index = self._provider_index(data)
        provider = self._copy_provider_for_edit(providers[provider_index])
        if not self._provider_takes_user_keys(provider):
            raise DomainError("Provider keys are unavailable for account login")
        keys = self._provider_api_keys(provider)

        if action == "provider_key_add":
            name = self._api_key_name(data.get("name"))
            if any(str(item.get("name", "")).strip() == name for item in keys):
                raise DomainError("The API key name is already in use")
            # Only a value already staged through the secret capability can
            # accompany the new slot.
            keys.append(
                {
                    "id": self._new_provider_key_id(),
                    "name": name,
                    "value": credential,
                    "source": {"kind": "independent"},
                }
            )
        elif action == "provider_key_patch":
            old_name = self._api_key_name(data.get("old_name"))
            name = self._api_key_name(data.get("name"))
            key_index = self._api_key_index(keys, old_name)
            if self._provider_key_source(keys[key_index].get("source"))["kind"] == "relay":
                raise DomainError("Relay provider key is managed by its source")
            if name != old_name and any(
                str(item.get("name", "")).strip() == name for item in keys
            ):
                raise DomainError("The API key name is already in use")
            provider_key_id = str(keys[key_index].get("id", "")).strip()
            keys[key_index]["name"] = name
            models = provider.get("models", [])
            if isinstance(models, list):
                for model in models:
                    if isinstance(model, dict) and (
                        str(model.get("provider_key_id", "")).strip() == provider_key_id
                        or str(model.get("api_key_name", "")).strip() == old_name
                    ):
                        model["provider_key_id"] = provider_key_id
                        model["api_key_name"] = name
        elif action == "provider_key_delete":
            name = self._api_key_name(data.get("name"))
            key_index = self._api_key_index(keys, name)
            provider_key_id = str(keys[key_index].get("id", "")).strip()
            keys.pop(key_index)
            models = provider.get("models", [])
            if isinstance(models, list):
                provider_name = str(provider.get("name", "")).strip()
                remaining_models: list[Any] = []
                for model in models:
                    if isinstance(model, Mapping) and (
                        str(model.get("provider_key_id", "")).strip() == provider_key_id
                        or str(model.get("api_key_name", "")).strip() == name
                    ):
                        self._probe_overlay.get(provider_name, {}).pop(self._probe_model_key(model), None)
                    else:
                        remaining_models.append(model)
                provider["models"] = remaining_models
        else:
            raise DomainError("The requested provider action is unavailable")

        self._sync_primary_api_key(provider, keys)
        providers[provider_index] = provider

    def _secret_target(self, target: str) -> tuple[int, str | None]:
        # Two separators distinguish a stable slot ID from any legal key name.
        if target.count(self._API_KEY_TARGET_SEPARATOR) == 2:
            provider_id, marker, slot_id = target.split(self._API_KEY_TARGET_SEPARATOR)
            if marker != "id" or not provider_id or not slot_id:
                raise DomainError("The requested secret field is unavailable")
            index = self._provider_index({"provider_id": provider_id})
            keys = self._provider_api_keys(self._draft["providers"][index])
            return index, keys[self._provider_key_index(keys, slot_id)]["name"]
        if self._API_KEY_TARGET_SEPARATOR not in target:
            return self._provider_index({"provider_id": target}), None
        provider_id, key_name = target.split(self._API_KEY_TARGET_SEPARATOR, 1)
        if not provider_id or not key_name:
            raise DomainError("The requested secret field is unavailable")
        index = self._provider_index({"provider_id": provider_id})
        return index, self._api_key_name(key_name)

    def _pending_secret_target(self, target: str) -> tuple[str, str | None] | None:
        """Resolve a wizard's own token instead of an existing provider.

        The (token, key name) pair is returned only for a target that carries
        the wizard prefix; every other target stays a provider target, so a
        typo cannot silently file a credential under a name nothing adopts.
        """

        provider_id, separator, key_name = target.partition(self._API_KEY_TARGET_SEPARATOR)
        if not provider_id.startswith(self._WIZARD_KEY_TARGET_PREFIX):
            return None
        token = provider_id[len(self._WIZARD_KEY_TARGET_PREFIX):].strip()
        if not token or len(token) > 128:
            raise DomainError("The requested secret field is unavailable")
        return token, (self._api_key_name(key_name) if separator and key_name else None)

    def _stage_pending_provider_key(self, token: str, key_name: str | None, value: str) -> None:
        """File one wizard-staged key until the provider it belongs to exists."""

        staged = self._pending_provider_keys.setdefault(token, {})
        staged[key_name or ""] = value
        while len(self._pending_provider_keys) > self._MAX_PENDING_PROVIDER_KEYS:
            self._pending_provider_keys.pop(next(iter(self._pending_provider_keys)), None)

    def _take_pending_provider_keys(self, token: str) -> dict[str, str]:
        """Adopt, and forget, every key one wizard token staged."""

        if not token:
            return {}
        return self._pending_provider_keys.pop(token, {})

    def _pending_provider_credential(self, token: str, key_name: str | None) -> str | None:
        staged = self._pending_provider_keys.get(token, {})
        value = staged.get(key_name) if key_name is not None else None
        if value is None:
            # The wizard names its key in its own field: the one value this
            # token filed belongs to whatever placeholder name it used.
            value = next((item for item in staged.values() if item.strip()), None)
        return value if isinstance(value, str) and value.strip() else None

    def _stage_provider_secret(self, provider_index: int, key_name: str | None, value: str) -> None:
        providers = self._draft["providers"]
        provider = self._copy_provider_for_edit(providers[provider_index])
        if not self._provider_takes_user_keys(provider):
            raise DomainError("Provider keys are unavailable for account login")
        keys = self._provider_api_keys(provider)
        if key_name is None:
            if keys:
                key_index = 0
            elif value:
                keys = [{"name": "default", "value": ""}]
                key_index = 0
            else:
                self._sync_primary_api_key(provider, [])
                providers[provider_index] = provider
                return
        else:
            key_index = self._api_key_index(keys, key_name)
        if self._provider_key_source(keys[key_index].get("source"))["kind"] == "relay":
            raise DomainError("Relay provider key is managed by its source")
        # The provenance rule, beside the relay one because it is the same kind
        # of fact: a slot holding a reference this Core published belongs to the
        # transport that publishes it.  The auth-kind check above answers for
        # the kinds whose slots are never the user's, but it can only name the
        # kinds that exist today; this refuses by what the value *is*, so a
        # service that later mints a slot cannot be writable just because
        # nobody added its name to a predicate.
        if self._key_slot_is_managed(keys[key_index].get("value")):
            raise DomainError("Provider key is owned by this deployment")
        if value != keys[key_index]["value"]:
            self._forget_provider_codex_persistent(provider, key_id=keys[key_index].get("id", ""))
        keys[key_index]["value"] = value
        self._forget_key_probe_results(provider, keys[key_index])
        self._sync_primary_api_key(provider, keys)
        providers[provider_index] = provider

    def _select_provider_relay_station(self, data: Mapping[str, Any]) -> None:
        """Atomically bind a provider's URL and name to one relay station.

        A provider whose name and base URL already target the station is
        rebound without changing its API surface: an existing ``/v1`` path is
        kept while the host adopts the station's canonical spelling, and
        a binding that changes only the hidden source metadata is flagged as
        cosmetic so Core keeps the draft clean.  A window closing after such
        a binding must not ask the user to discard changes that never altered
        anything visible.
        """

        raw_source = data.get("source")
        self._cosmetic_binding = False
        if not isinstance(raw_source, Mapping):
            raise DomainError("Relay station is unavailable")
        station_id = str(raw_source.get("station_id", "")).strip()
        station_name = str(raw_source.get("name", "")).strip()
        station_origin = str(raw_source.get("api_base", raw_source.get("origin", ""))).strip()
        if not station_id or not station_name or not station_origin:
            raise DomainError("Relay station is unavailable")
        providers = self._draft["providers"]
        provider_index = self._provider_index(data)
        provider = self._copy_provider_for_edit(providers[provider_index])
        if self._provider_name_exists(
            providers, station_name, exclude_index=provider_index
        ):
            raise DomainError("A provider with this name already exists", code="provider_name_duplicate")
        original = providers[provider_index]
        current_source = self._provider_source_state(provider)
        current_name = str(original.get("name", "")).strip()
        current_base = str(
            original.get("api_base", "") or original.get("endpoint", "")
        ).strip()
        current_site = _relay_site_key(current_base)
        same_site = bool(
            current_site is not None and current_site == _relay_site_key(station_origin)
        )
        current_path = urlsplit(
            current_base if "://" in current_base else f"https://{current_base}"
        ).path.rstrip("/").lower()
        next_base = station_origin.rstrip("/")
        if same_site and current_path.endswith("/v1"):
            next_base = f"{next_base}/v1"
        if (
            current_source.get("kind") == "relay"
            and current_source.get("station_id") == station_id
            and same_site
            and current_name.casefold() == station_name.casefold()
            and current_base == next_base
        ):
            # Already bound to this station with the same name and site:
            # nothing changes, so do not dirty the draft.
            return
        provider["name"] = station_name
        # Station origins omit a trailing /v1 API path. Preserve that API
        # surface while replacing an old www spelling with the station value.
        provider["api_base"] = next_base
        if next_base != current_base or current_source.get("station_id") != station_id:
            self._forget_provider_codex_persistent(provider)
        self._cosmetic_binding = (
            str(provider["name"]) == current_name
            and str(provider["api_base"]) == current_base
        )
        self._configure_provider_auth(provider, "api_key")
        self._set_provider_source(provider, {"kind": "relay", "station_id": station_id})
        self._sync_provider_identity_to_models(provider)
        providers[provider_index] = provider

    def sync_relay_station_origin(
        self, station_id: object, station_origin: object, *, target_station_id: object | None = None,
        station_name: object = "",
    ) -> None:
        """Project one station URL onto providers bound to that station.

        The relay station owns the URL. A provider keeps an API-base projection
        only because the LiteLLM config needs one, so a station edit must update
        that projection in the same Core transaction and preserve its /v1
        surface when it had one.
        """

        source_id = str(station_id or "").strip()
        target_id = str(target_station_id or source_id).strip()
        origin = str(station_origin or "").strip().rstrip("/")
        if not source_id or not target_id or not origin:
            raise DomainError("Relay station is unavailable")
        target_name = str(station_name or "").strip()
        providers = self._draft.get("providers")
        if not isinstance(providers, list):
            return
        for index, raw_provider in enumerate(providers):
            if not isinstance(raw_provider, Mapping):
                continue
            source = self._provider_source_state(raw_provider)
            if source.get("kind") != "relay" or source.get("station_id") != source_id:
                continue
            provider = self._copy_provider_for_edit(raw_provider)
            current_base = str(provider.get("api_base", "") or provider.get("endpoint", "")).strip()
            parsed = urlsplit(current_base if "://" in current_base else f"https://{current_base}")
            has_v1 = parsed.path.rstrip("/").lower().endswith("/v1")
            provider["api_base"] = f"{origin}/v1" if has_v1 else origin
            if provider["api_base"] != current_base or target_id != source_id:
                self._forget_provider_codex_persistent(provider)
            if target_name:
                provider["name"] = target_name
            self._set_provider_source(provider, {"kind": "relay", "station_id": target_id})
            self._sync_provider_identity_to_models(provider)
            providers[index] = provider

    # Login-backed providers are deliberately created and managed through the
    # Service Provider Management surface. The normal Providers & Models
    # editor remains API-key-only, while the persisted provider shape stays
    # compatible with the LiteLLM config writer and older installations that
    # already contain login metadata.
    _SERVICE_PROVIDER_KINDS = frozenset(
        {
            "openai_login",
            *workbuddy_module.WORKBUDDY_AUTH_KINDS,
            *our_free_model_module.OUR_FREE_MODEL_AUTH_KINDS,
        }
    )
    _SERVICE_PROVIDER_DEFAULTS: dict[str, dict[str, str]] = {
        # The OpenAI row carries no default model.  What an account may call is
        # a fact only its own roster knows, and the pane's 获取模型 reads it as
        # that account — so a model invented at create time is a route the
        # user never asked for, on a name this build happened to ship with,
        # sitting in the list until they noticed and deleted it.
        "openai_login": {
            "name": "OpenAI",
        },
        # WorkBuddy carries no default model: the desktop app's own catalog is
        # the roster, so a newly added account imports exactly what the account
        # can call today.
        workbuddy_module.WORKBUDDY_AUTH_KIND: {
            "name": workbuddy_module.WORKBUDDY_DISPLAY_NAMES[workbuddy_module.WORKBUDDY_PROVIDER],
        },
        workbuddy_module.WORKBUDDY_GLOBAL_AUTH_KIND: {
            "name": workbuddy_module.WORKBUDDY_DISPLAY_NAMES[workbuddy_module.WORKBUDDY_GLOBAL_PROVIDER],
        },
        # Our Free Model carries no default model: the staged adapter's own
        # catalog is the roster, so a newly added lane imports exactly what the
        # lane can call today.
        our_free_model_module.OUR_FREE_MODEL_AUTH_KIND: {
            # The lane's own channel states which channel it is, like the two
            # beside it: the name is what Core reads back to know the channel, so
            # a bare product name would leave the anonymous entry ambiguous.
            "name": our_free_model_module.OUR_FREE_MODEL_DISPLAY_NAMES[
                our_free_model_module.OUR_FREE_MODEL_PROVIDER
            ],
        },
    }

    @classmethod
    def _service_provider_kind(cls, value: object) -> str:
        kind = str(value or "").strip().lower()
        if kind not in cls._SERVICE_PROVIDER_KINDS:
            raise DomainError("Service provider login type is unavailable")
        return kind

    def _service_provider_index(self, data: Mapping[str, Any]) -> int:
        index = self._provider_index(data)
        provider = self._draft["providers"][index]
        if not isinstance(provider, Mapping):
            raise DomainError("The selected service provider is unavailable")
        if self._provider_auth_state(provider)["kind"] not in self._SERVICE_PROVIDER_KINDS:
            raise DomainError("The selected provider is managed in Providers & Models")
        return index



    def _dispatch_service_provider_add(self, data: Mapping[str, Any]) -> None:
        value = data.get("provider", data.get("value", data))
        supplied = _copy_mapping(value, "service provider")
        unsupported = set(supplied).difference(
            {"kind", "auth_kind", "name", "enabled", "models", "model", "channel"}
        )
        if unsupported:
            raise DomainError(
                "Service provider login accepts only a name and model selection"
            )
        kind = self._service_provider_kind(
            supplied.get("auth_kind", supplied.get("kind"))
        )
        # Which channel of a multi-channel integration this add creates.  Stated
        # by the caller as a tag; the lane's own channel is the empty tag.  Read
        # here, before anything writes it, so the import, the stored key and the
        # roster all describe the same channel.
        lane_channel = ""
        if kind in our_free_model_module.OUR_FREE_MODEL_AUTH_KINDS:
            try:
                lane_channel = _provider_channel(supplied.get("channel"))
                if lane_channel:
                    our_free_model_module.provider_for_channel_tag(lane_channel)
            except ValueError:
                raise DomainError("The requested Our Free Model channel is unavailable") from None
        defaults = self._SERVICE_PROVIDER_DEFAULTS[kind]
        name = str(supplied.get("name", "")).strip() or defaults["name"]
        if self._provider_name_exists(self._draft["providers"], name):
            raise DomainError("A provider with this name already exists")

        provider: dict[str, Any] = copy.deepcopy(supplied)
        # kind is an action convenience alias, never persisted as provider
        # config. Never accept a credential or endpoint from this action.
        provider.pop("kind", None)
        provider.pop("auth_kind", None)
        provider.pop("auth_credential_ref", None)
        provider.pop("api_key", None)
        provider.pop("api_keys", None)
        provider.pop("provider_type", None)
        provider.pop("relay_station_id", None)
        provider["name"] = name
        provider["enabled"] = provider.get("enabled") is not False
        # Every ChatGPT account is its own deployment (the route states its
        # credential reference), so signed-in accounts do not compete for one
        # runtime slot: a new one is enabled like an API-key provider, and two
        # accounts answer as two routes of the same model group.
        provider["api_base"] = ""
        provider["models"] = []
        self._set_provider_source(provider, {"kind": "custom"})
        if kind in our_free_model_module.OUR_FREE_MODEL_AUTH_KINDS:
            # Stored identity, written once at creation.  The name beside it is
            # the user's to change; this key is what keeps the row on its channel
            # when they do.
            self._set_provider_channel(provider, lane_channel)
        existing_refs = {
            str(self._provider_auth_state(candidate).get("credential_ref", "")).strip()
            for candidate in self._draft.get("providers", [])
            if isinstance(candidate, Mapping)
            and self._provider_auth_state(candidate).get("kind") in self._SERVICE_PROVIDER_KINDS
        }
        self._configure_provider_auth(provider, kind, existing_refs=existing_refs)

        # A newly added account gets one useful default model unless the caller
        # explicitly supplied a model list. The model list remains editable by
        # the service-management surface, but no raw secret crosses IPC.  A
        # service that states no default (OpenAI: only the account's own roster
        # knows what it may call) is created empty, and its first models arrive
        # through 获取模型, which asks that account.
        raw_models = supplied.get("models")
        # The wizard's model step lists the account's own catalog, so its 完成
        # names the entries the picker showed rather than rows it built itself.
        # A selector is not a row: the adapter that published the catalog owns
        # each entry's upstream id and the public name it is filed under, and
        # the step lists those public names in the spelling the row will carry.
        # Strings therefore mean "these entries of your catalog"; a mapping is
        # still a row the caller stated, as the lane's create states its ids.
        catalog_picks: list[str] | None = None
        if isinstance(raw_models, Sequence) and not isinstance(
            raw_models, (str, bytes, bytearray)
        ):
            if raw_models and all(isinstance(item, str) for item in raw_models):
                catalog_picks = [str(item).strip() for item in raw_models]
                catalog_picks = [item for item in catalog_picks if item]
                raw_models = None
            elif any(isinstance(item, str) for item in raw_models):
                raise DomainError("Service provider models must be objects")
        if catalog_picks is not None and not (
            kind in workbuddy_module.WORKBUDDY_AUTH_KINDS
        ):
            raise DomainError("The selected provider publishes no catalog of its own")
        if kind in workbuddy_module.WORKBUDDY_AUTH_KINDS:
            if raw_models is None and catalog_picks != []:
                # The roster read also supplies the account observation.
                raw_models = self._managed_catalog_models(kind, selected=catalog_picks)
            else:
                # Explicit rows (including an empty selection) need no roster.
                # Observe the account once before publishing the new row.
                if catalog_picks == []:
                    raw_models = []
                auth = self._provider_auth_state(provider)
                self._managed_projection_status(auth, allow_live=True)
        if raw_models is None and kind in our_free_model_module.OUR_FREE_MODEL_AUTH_KINDS:
            # The lane serves two channels behind one login, and each is a
            # provider of its own.  Which one this add creates is the caller's,
            # stated as a channel tag: adding a provider adds exactly that
            # provider, so a user who wants only Kilo gets only Kilo.  The tag is
            # read rather than the name, so renaming a provider is a rename.
            lane_provider = (
                our_free_model_module.provider_for_channel_tag(lane_channel)
                if lane_channel
                else our_free_model_module.OUR_FREE_MODEL_PROVIDER
            )
            raw_models = self._our_free_model_catalog_models(kind, lane_provider)
        if raw_models is None:
            raw_model = supplied.get("model")
            if isinstance(raw_model, Mapping):
                raw_models = [raw_model]
            elif defaults.get("model_name") and defaults.get("upstream_model"):
                raw_models = [
                    {
                        "name": defaults["model_name"],
                        "upstream_model": defaults["upstream_model"],
                        "enabled": True,
                        "order": IMPORTED_MODEL_ORDER,
                    }
                ]
            else:
                raw_models = []
        if not isinstance(raw_models, Sequence) or isinstance(raw_models, (str, bytes, bytearray)):
            raise DomainError("Service provider models must be a list")
        # Another create could claim the name during the catalog read.
        if self._provider_name_exists(self._draft["providers"], name):
            raise DomainError("A provider with this name already exists")
        used_deployment_ids = {
            str(model.get("deployment_id", "")).strip().lower()
            for candidate in self._draft.get("providers", [])
            if isinstance(candidate, Mapping)
            for model in candidate.get("models", [])
            if isinstance(model, Mapping) and str(model.get("deployment_id", "")).strip()
        }
        models = provider["models"]
        for raw_model in raw_models:
            if not isinstance(raw_model, Mapping):
                raise DomainError("Service provider models must be objects")
            if set(raw_model).intersection(
                {"api_key", "api_keys", "token", "access_token", "credential", "credential_ref"}
            ):
                raise DomainError("Service provider model credentials must use native secure input")
            self._append_model_row(provider, models, self._new_model(provider, raw_model, used_deployment_ids))
        # The upstream stated a window for this route, so the public model
        # declares it.  Without this the group resolved no declaration and fell
        # through to the registry, which knows no free-lane id: the pane then
        # reported the unknown-model fallback (272,000) for a row whose own
        # catalog entry stated 1,048,576.
        self._apply_auth_to_models(provider, kind)
        self._register_new_provider(provider)
        self._draft["providers"].append(provider)
        added = self._safe_provider(provider, len(self._draft["providers"]) - 1)
        self._last_operation = {
            "operation": "service_provider_add",
            "provider_id": added["id"],
            # The row's identity, distinct from the name a user may change:
            # the wizard selects and focuses the provider it just made by this
            # id, and the pane's selection compares editor ids.  Without it the
            # create answered with a display name the selection could not match.
            "editor_id": added["editor_id"],
            "auth_kind": kind,
            "auth_status": added["auth_status"],
        }

    def _dispatch_service_provider_patch(self, data: Mapping[str, Any]) -> None:
        index = self._service_provider_index(data)
        providers = self._draft["providers"]
        provider = self._copy_provider_for_edit(providers[index])
        changes = self._changes(data, "provider")
        current_auth = self._provider_auth_state(provider)
        requested_kind = changes.pop("auth_kind", changes.pop("kind", None))
        if requested_kind is not None:
            # A provider's type is what it *is*, not a field it adopts: the
            # contract a provider was created under owns its address, its key
            # slot, and every route's protocol surface, and the pane states it
            # read-only.  A patch that asks for a different one is refused here
            # instead of half-applying a document, so a caller that still
            # believes a type can be retargeted is told what actually happened.
            next_kind = self._requested_provider_auth_kind(requested_kind)
            if next_kind != current_auth["kind"]:
                raise DomainError(
                    "A provider's type is fixed; create a provider of the new type"
                )
        changes.pop("auth_credential_ref", None)
        for forbidden in ("api_key", "api_keys", "api_base", "endpoint", "provider_type", "relay_station_id"):
            if forbidden in changes:
                raise DomainError("Login provider endpoint and API keys are managed separately")
        unsupported = set(changes).difference({"name", "enabled"})
        if unsupported:
            raise DomainError("Only the service provider name and enabled state are editable here")
        if "name" in changes:
            next_name = str(changes["name"]).strip()
            if not next_name:
                raise DomainError("A service provider name is required")
            if any(
                candidate_index != index
                and isinstance(candidate, Mapping)
                and str(candidate.get("name", "")).strip().casefold() == next_name.casefold()
                for candidate_index, candidate in enumerate(providers)
            ):
                raise DomainError("A provider with this name already exists")
            changes["name"] = next_name
        provider.update(changes)
        self._sync_provider_identity_to_models(provider)
        providers[index] = provider
        self._last_operation = {
            "operation": "service_provider_patch",
            "provider_id": self._safe_provider(provider, index)["id"],
            "auth_kind": current_auth["kind"],
        }

    @classmethod
    def _requested_provider_auth_kind(cls, value: object) -> str:
        """Read the type one patch names for a provider.

        ``api_key`` is a type like any other here: it is the one every provider
        starts on, and the one an account-backed provider deliberately is not.
        A name outside the contract is refused rather than read as a key
        provider, so a misspelling cannot be mistaken for a real type.
        """

        kind = str(value or "api_key").strip().lower() or "api_key"
        if kind not in {"api_key", *cls._SERVICE_PROVIDER_KINDS}:
            raise DomainError("Service provider login type is unavailable")
        return kind

    def _dispatch_service_provider(self, action: str, data: Mapping[str, Any]) -> None:
        if action in {"service_provider_add", "service_add_provider"}:
            self._dispatch_service_provider_add(data)
            return
        if action in {"service_provider_patch", "service_patch_provider"}:
            self._dispatch_service_provider_patch(data)
            return
        if action in {"service_provider_activate", "service_activate_provider", "service_provider_auth_activate"}:
            index = self._service_provider_index(data)
            provider = self._draft["providers"][index]
            auth = self._provider_auth_state(provider)
            if auth["kind"] != "openai_login":
                raise DomainError("Only OpenAI login accounts have an active runtime slot")
            try:
                result = self._auth_manager().activate(auth["kind"], auth["credential_ref"])
            except Exception:
                raise DomainError("The OpenAI service provider could not be activated") from None
            self._last_operation = {
                "operation": action,
                "provider_id": self._safe_provider(provider, index)["id"],
                "auth_kind": auth["kind"],
                "auth_status": str(result.get("status", "signed_in")),
                "auth_active": True,
            }
            # Selecting an account is a UI preference (which row the pane opens
            # on, and the marker older builds read); it no longer gates routing,
            # because each account is its own deployment.
            return
        if action in {
            "service_provider_auth_start",
            "service_provider_auth_cancel",
            "service_provider_auth_logout",
            "service_provider_auth_status",
        }:
            self._service_provider_index(data)
            provider_action = action.removeprefix("service_")
            self._provider_auth_operation(provider_action, data)
            # Signing an account out ends that account, not the service: the row
            # is what the user added once, and its account list is what changes.
            if isinstance(getattr(self, "_last_operation", None), dict):
                self._last_operation["operation"] = action
            return
        raise DomainError("The requested service provider action is unavailable")

    def stage_provider_delete(self, payload: object, *, service_provider: bool) -> tuple[dict[str, str], tuple[str, ...]]:
        """Stage the removal and return its private credential cleanup work."""

        data = _mapping(payload or {})
        index = self._service_provider_index(data) if service_provider else self._provider_index(data)
        provider = self._draft["providers"][index]
        auth = self._provider_auth_state(provider)
        if not service_provider and auth["kind"] != "api_key":
            raise DomainError("Login providers are managed in Service Provider Management")
        provider_id = self._editor_id(provider)
        self._draft["providers"].pop(index)
        self._probe_overlay.pop(str(provider.get("name", "")).strip(), None)
        self._last_operation = {
            "operation": "service_provider_delete" if service_provider else "provider_delete",
            "provider_id": provider_id,
            "auth_kind": auth["kind"],
        }
        self.revision += 1
        refs = tuple(entry["ref"] for entry in self._provider_accounts(provider)) if service_provider else ()
        return self._last_operation, refs

    def cleanup_deleted_provider_auth(self, kind: str, refs: tuple[str, ...]) -> None:
        """Forget a deleted provider's credentials after the commit succeeds."""

        for ref in refs:
            try:
                self._auth_manager().logout(kind, ref)
            except Exception:
                pass

    def _dispatch_provider(self, action: str, data: Mapping[str, Any]) -> None:
        providers = self._draft["providers"]
        if action in {"provider_key_add", "provider_key_patch", "provider_key_delete"}:
            self._dispatch_provider_key(action, data)
            return
        if action == "provider_select_relay_station":
            provider_index = self._provider_index(data)
            if self._provider_auth_state(providers[provider_index])["kind"] != "api_key":
                raise DomainError(
                    "Login providers are managed in Service Provider Management"
                )
            self._select_provider_relay_station(data)
            return
        if action == "provider_discard_pending_key":
            # A wizard that closed without finishing reserves nothing: the
            # credential it staged is dropped with the token that filed it.
            self._pending_provider_keys.pop(str(data.get("pending_api_key", "")).strip(), None)
            return
        if action in {"provider_add", "add_provider"}:
            value = data.get("provider", data.get("value", data))
            provider = _copy_mapping(value, "provider")
            create_default_api_key = provider.pop("create_default_api_key", False) is True
            initial_api_key_name = str(provider.pop("initial_api_key_name", "")).strip()
            # The wizard stages its key before its provider exists, so the
            # create hands the provider the value its own token filed: this is
            # the only action that can mint that provider, and a create whose
            # staged key never arrived must not leave a valueless key behind.
            pending_token = str(
                provider.pop("pending_api_key", data.get("pending_api_key", "")) or ""
            ).strip()
            # The staged value is read, not consumed: taking it is destructive,
            # and a create Core refuses (a duplicate name, a non-custom source,
            # a malformed key slot) must leave the wizard's token usable for the
            # retry that follows the fix.  The token is popped once the provider
            # is actually appended.
            pending_keys = self._pending_provider_keys.get(pending_token, {}) if pending_token else {}
            if pending_token and not pending_keys:
                raise DomainError("The staged API key is unavailable")
            # UI-created providers may request a safe key slot before their
            # first native-secret edit. The intent marker is consumed here;
            # React never constructs or transports a credential value.  The
            # slot name defaults to a caller-supplied word so the UI can
            # pre-fill an editable key name that is never the bare "default".
            requested_auth_kind = str(provider.get("auth_kind", "api_key")).strip() or "api_key"
            if "auth_kind" not in provider and requested_auth_kind == "api_key":
                try:
                    requested_auth_kind = self._provider_auth_state(provider)["kind"]
                except DomainError:
                    requested_auth_kind = "api_key"
            if requested_auth_kind != "api_key":
                raise DomainError(
                    "Account login is managed in Service Provider Management"
                )
            if create_default_api_key and requested_auth_kind == "api_key" and "api_keys" not in provider:
                provider["api_keys"] = [{"name": initial_api_key_name or "default", "value": ""}]
            if pending_keys and requested_auth_kind == "api_key":
                # The staged key carries the wizard's own placeholder name;
                # its value belongs to the slot this create just made, which
                # the wizard's key step named for the user.
                keys = self._provider_api_keys(provider) if "api_keys" in provider else []
                if not keys:
                    keys = [{"name": initial_api_key_name or "default", "value": ""}]
                keys[0] = {**keys[0], "value": next(iter(pending_keys.values()))}
                provider["api_keys"] = keys
            if "api_keys" in provider and requested_auth_kind == "api_key":
                self._sync_primary_api_key(provider, self._provider_api_keys(provider))
            source = self._provider_source_state(provider)
            if source["kind"] != "custom":
                raise DomainError("Select a relay station to create a relay provider")
            self._set_provider_source(provider, {"kind": "custom"})
            duplicate_index = self._provider_index_by_name(providers, provider.get("name"))
            if duplicate_index is not None:
                duplicate = providers[duplicate_index]
                endpoint = self._model_endpoint(self._provider_api_base(provider))
                # A matching provider may appear while its wizard is in the
                # key or model step. Adopt the staged key on the matched row
                # without changing its connection, keys, or models.
                if (data.get("reuse_same_provider") is not True or endpoint is None
                        or self._model_endpoint(self._provider_api_base(duplicate)) != endpoint
                        or self._provider_auth_state(duplicate)["kind"] != "api_key"):
                    raise DomainError("A provider with this name already exists", code="provider_name_duplicate")
                provider = duplicate
                if pending_keys:
                    self._dispatch_provider_key(
                        "provider_key_add", {"provider_id": self._editor_id(provider), "name": initial_api_key_name or "default"},
                        credential=next(iter(pending_keys.values())),
                    )
            else:
                auth = self._configure_provider_auth(provider, requested_auth_kind)
                self._apply_auth_to_models(provider, auth["kind"])
                providers.append(provider)
                self._register_new_provider(provider)
            self._last_operation = {"operation": "provider_add", "provider_id": self._editor_id(provider)}
            # The token is one-time: the value it filed belongs to the create
            # that just landed, and to nothing else.
            if pending_token:
                self._take_pending_provider_keys(pending_token)
            return
        if action in {"provider_patch", "patch_provider"}:
            index = self._provider_index(data)
            provider = self._copy_provider_for_edit(providers[index])
            previous_name = str(provider.get("name", "")).strip()
            current_source = self._provider_source_state(provider)
            current_auth = self._provider_auth_state(provider)
            # A login provider is managed through the service surface, and this
            # editor never edits one: an account-backed provider's name, address,
            # and key all belong to that surface, so every patch from here is
            # refused.  Its type is not a control either — nothing in this app
            # retargets a provider, and a type that can be read on both sides has
            # exactly one place it is decided (the create).
            if current_auth["kind"] != "api_key":
                raise DomainError(
                    "Login providers are managed in Service Provider Management"
                )
            changes = self._changes(data, "provider")
            if "endpoint" in changes:
                changes["api_base"] = changes.pop("endpoint")
            auth_requested = "auth_kind" in changes
            requested_auth_kind = changes.pop("auth_kind", None)
            changes.pop("auth_credential_ref", None)
            if auth_requested:
                # A provider's type is fixed for its lifetime.  It owns the
                # account contract, the address, the key slot, and every route's
                # protocol surface, so adopting another type is a different
                # provider rather than an edit of this one — the patch is refused
                # whole and no other field of it lands.
                requested_auth_kind = self._requested_provider_auth_kind(requested_auth_kind)
                if requested_auth_kind != current_auth["kind"]:
                    raise DomainError(
                        "A provider's type is fixed; create a provider of the new type"
                    )
            source_requested = "provider_type" in changes or "relay_station_id" in changes
            next_source = current_source
            if source_requested:
                next_type = str(changes.pop("provider_type", current_source["kind"])).strip() or "custom"
                if next_type == "relay":
                    raise DomainError("Select a relay station to set a relay provider")
                next_station_id = str(changes.pop("relay_station_id", "")).strip()
                next_source = self._set_provider_source(
                    provider,
                    {
                        "kind": next_type,
                        **({"station_id": next_station_id} if next_station_id else {}),
                    },
                )
            elif current_source["kind"] == "relay" and any(key in changes for key in ("name", "api_base")):
                raise DomainError("Relay provider URL and name are set by its station")
            if next_source["kind"] == "relay" and any(key in changes for key in ("name", "api_base")):
                raise DomainError("Relay provider URL and name are set by its station")
            if "api_key" in changes:
                api_key = changes.pop("api_key")
                keys = list(provider.get("api_keys", [])) if isinstance(provider.get("api_keys"), list) else []
                if api_key:
                    if keys and isinstance(keys[0], Mapping):
                        first = dict(keys[0])
                        first["value"] = api_key
                        keys[0] = first
                    else:
                        keys = [{"name": "default", "value": api_key}]
                else:
                    keys = []
                provider["api_keys"] = keys
                provider["api_key"] = api_key
                if keys and isinstance(keys[0], Mapping):
                    # The credential the probed routes answered with is gone.
                    self._forget_key_probe_results(provider, keys[0])
                    self._forget_provider_codex_persistent(provider, key_id=str(keys[0].get("id", "")))
                else:
                    self._forget_provider_probe_results(provider)
                    self._forget_provider_codex_persistent(provider)
            if "name" in changes and self._provider_name_exists(
                providers, changes["name"], exclude_index=index
            ):
                raise DomainError("A provider with this name already exists")
            provider.update(changes)
            # The type never changes here, so an auth patch can only restate the
            # contract the provider already holds; no account is left behind and
            # no key slot is cleared by a patch that names the type it already is
            # (``_dispatch_service_provider_patch`` does the same).
            auth = (
                self._configure_provider_auth(provider, requested_auth_kind)
                if auth_requested
                else self._provider_auth_state(provider)
            )
            if auth_requested:
                self._apply_auth_to_models(provider, auth["kind"])
            if {"name", "api_base"}.intersection(changes):
                self._sync_provider_identity_to_models(provider)
            # ``extra`` is user-editable metadata.  Always write the
            # authoritative source state last so a single patch cannot leave
            # its top-level source fields and persisted metadata disagreeing.
            self._set_provider_source(provider, next_source)
            self._set_provider_auth(provider, auth)
            current_name = str(provider.get("name", "")).strip()
            if current_name != previous_name:
                provider_id = self._editor_id(providers[index])
                if previous_name:
                    self._provider_editor_keys.pop(previous_name, None)
                if current_name:
                    self._provider_editor_keys[current_name] = provider_id
                self._provider_editor_ids[id(provider)] = provider_id
                if previous_name in self._probe_overlay:
                    self._probe_overlay[current_name] = self._probe_overlay.pop(previous_name)
            if "api_base" in changes:
                # Every route of this provider was probed against the old
                # address; a moved URL is a different route.
                self._forget_provider_probe_results(provider)
                if self._provider_api_base(provider) != self._provider_api_base(providers[index]):
                    self._forget_provider_codex_persistent(provider)
            if "api_keys" in changes:
                normalized_keys = self._provider_api_keys(provider)
                self._sync_primary_api_key(provider, normalized_keys)
                keys_by_name = {item["name"]: item for item in normalized_keys}
                models = provider.get("models", [])
                if isinstance(models, list):
                    for model in models:
                        if not isinstance(model, dict):
                            continue
                        previous_key = self._model_provider_key(providers[index], model)
                        key = keys_by_name.get(str(model.get("api_key_name", "")).strip())
                        if key is not None:
                            model["provider_key_id"] = key["id"]
                        next_key = self._model_provider_key(provider, model)
                        if previous_key != next_key:
                            self._forget_codex_persistent(model)
            providers[index] = provider
            return
        if action in {"provider_clear_key", "clear_provider_key"}:
            index = self._provider_index(data)
            provider = self._copy_provider_for_edit(providers[index])
            if not self._provider_takes_user_keys(provider):
                raise DomainError("Provider keys are unavailable for account login")
            self._sync_primary_api_key(provider, [])
            self._forget_provider_probe_results(provider)
            self._forget_provider_codex_persistent(provider)
            providers[index] = provider
            return
        if action in {"provider_move", "move_provider"}:
            source = data.get("from", data.get("source"))
            if type(source) is not int:
                source = self._provider_index(data)
            if self._provider_auth_state(providers[_index(source, len(providers), "provider")])["kind"] != "api_key":
                raise DomainError(
                    "Login providers are managed in Service Provider Management"
                )
            _move(providers, source, _direction_destination(source, len(providers), data), "provider")
            return
        raise DomainError("The requested provider action is unavailable")

    def _provider_account_target(
        self, provider: dict[str, Any], data: Mapping[str, Any], *, create: bool
    ) -> str:
        """The account of this provider one action is about.

        ``create`` is the "add an account" case: the row itself is the service,
        so signing in again appends an account to it instead of adding a second
        provider with a second name.  Any other action names the account it
        acts on, and a reference this provider does not own is refused rather
        than applied to whichever account happens to be first.
        """

        requested = data.get("account_ref", data.get("credential_ref"))
        ref = str(requested).strip() if isinstance(requested, str) else ""
        accounts = self._provider_accounts(provider)
        known = {entry["ref"] for entry in accounts}
        if ref:
            if ref not in known:
                raise DomainError("The account is not part of this provider")
            return ref
        if create:
            ref = self._new_provider_auth_ref()
            self._set_provider_accounts(
                provider, [*accounts, {"ref": ref, "label": "", self._ACCOUNT_SERVING_KEY: False}]
            )
            return ref
        return accounts[0]["ref"] if accounts else ""

    def _provider_auth_operation(self, action: str, data: Mapping[str, Any]) -> dict[str, Any]:
        provider_index = self._provider_index(data)
        provider = self._draft["providers"][provider_index]
        if not isinstance(provider, Mapping):
            raise DomainError("The selected provider is unavailable")
        auth = self._provider_auth_state(provider)
        kind = auth["kind"]
        if kind == "api_key":
            raise DomainError("Account login is unavailable for this provider")
        editable = self._draft["providers"][provider_index]
        if not isinstance(editable, dict):
            raise DomainError("The selected provider is unavailable")
        manager = self._auth_manager()
        credential_ref = ""
        try:
            if action == "provider_auth_logout" and not str(
                data.get("account_ref", data.get("credential_ref", "")) or ""
            ).strip():
                # No account named: end every account this provider owns, which
                # is what deleting the provider and the older single-account
                # pane both mean.
                accounts = self._provider_accounts(editable)
                for entry in accounts:
                    try:
                        manager.logout(kind, entry["ref"])
                    except Exception:
                        pass
                self._set_provider_accounts(editable, [])
                # Every route that named one of those accounts must stop naming
                # it: with no account left, it has no credential to answer with.
                for entry in accounts:
                    self._detach_removed_account(editable, entry["ref"])
                result = {"status": "signed_out", "configured": False}
            else:
                credential_ref = self._provider_account_target(
                    editable, data, create=action == "provider_auth_start"
                )
                if not credential_ref:
                    # A service with no account yet answers the state question
                    # with the state it is in — nothing is signed in — instead of
                    # refusing to answer at all: the pane polls this while the
                    # row exists and before its first sign-in.
                    if action != "provider_auth_status":
                        raise DomainError("Account login is unavailable for this provider")
                    result = {"status": "signed_out", "configured": False}
                elif action == "provider_auth_start":
                    result = self.trusted_provider_auth_start(
                        self._safe_provider(provider, provider_index)["id"], credential_ref,
                    )
                elif action == "provider_auth_cancel":
                    result = manager.cancel(credential_ref)
                elif action == "provider_auth_logout":
                    result = manager.logout(kind, credential_ref)
                elif action == "provider_auth_status":
                    result = manager.status(kind, credential_ref)
                else:
                    raise DomainError("The requested provider login action is unavailable")
        except DomainError:
            raise
        except Exception:
            raise DomainError("Provider login could not be completed") from None
        status = "error"
        if isinstance(result, Mapping):
            # trusted_provider_auth_start returns the public auth_status key;
            # manager operations use status. Keep the IPC summary consistent.
            status = str(result.get("status", result.get("auth_status", "error")))
        summary = {
            "operation": action,
            "provider_id": self._safe_provider(provider, provider_index)["id"],
            "auth_kind": kind,
            "auth_status": status,
            "configured": bool(result.get("configured")) if isinstance(result, Mapping) else False,
            **({"account_ref": credential_ref} if credential_ref else {}),
        }
        if isinstance(result, Mapping):
            for key in ("verification_uri", "user_code", "redirect_uri"):
                value = result.get(key)
                if isinstance(value, str) and value:
                    summary[key] = value
        if kind == "openai_login" and action == "provider_auth_logout" and credential_ref:
            # Signing one account out removes that account: a row left behind
            # with no credential would be an account the pane cannot act on.
            remaining = [
                entry
                for entry in self._provider_accounts(editable)
                if entry["ref"] != credential_ref
            ]
            self._set_provider_accounts(editable, remaining)
            self._detach_removed_account(editable, credential_ref)
        elif (
            kind == "openai_login"
            and action == "provider_auth_status"
            and isinstance(result, Mapping)
            and credential_ref
        ):
            # Each account serves on its own: a completed sign-in marks *this*
            # account as serving, a signed-out one parks it, and no sibling is
            # touched.  The provider itself stays enabled while any account can
            # serve, which is what the row's own switch then means.
            accounts = self._provider_accounts(editable)
            for entry in accounts:
                if entry["ref"] == credential_ref:
                    entry[self._ACCOUNT_SERVING_KEY] = result.get("status") == "signed_in"
            self._set_provider_accounts(editable, accounts)
        self._last_operation = summary
        return summary

    def _detach_removed_account(
        self, provider: dict[str, Any], credential_ref: str
    ) -> None:
        """Keep every route of a row answering after one account goes away.

        A route names the account it answers with, so removing that account
        would leave the route naming a credential the row no longer owns — and
        a login-backed row writes no route it cannot authenticate.  The routes
        move to the row's own default (the first account it still owns), which
        is the same choice a route that names nothing already means; a row with
        no account and no key left serves nothing, and its routes stay staged
        for whoever signs in next.
        """

        models = provider.get("models")
        if not isinstance(models, list):
            return
        accounts = self._provider_accounts(provider)
        fallback = accounts[0]["ref"] if accounts else ""
        for model in models:
            if not isinstance(model, dict):
                continue
            if str(model.get("account_ref", "")).strip() != credential_ref:
                continue
            self._forget_codex_persistent(model)
            if fallback:
                model["account_ref"] = fallback
            else:
                model.pop("account_ref", None)

    def trusted_provider_auth_start(
        self, provider_id: object, credential_ref: object = None
    ) -> dict[str, Any]:
        """Start login for the native host and return only the short-lived challenge."""

        index = self._provider_index({"provider_id": provider_id})
        provider = self._draft["providers"][index]
        if not isinstance(provider, Mapping):
            raise DomainError("The selected provider is unavailable")
        auth = self._provider_auth_state(provider)
        ref = str(credential_ref or auth.get("credential_ref", "")).strip()
        if auth["kind"] == "api_key" or not ref:
            raise DomainError("Account login is unavailable for this provider")
        manager = self._auth_manager()
        # The host polls for the device challenge. Keep code issuance in the
        # auth worker so the provider draft can be edited while it waits.
        result = manager.start(auth["kind"], ref)
        return {
            "provider_id": self._safe_provider(provider, index)["id"],
            "auth_kind": auth["kind"],
            "account_ref": ref,
            "auth_status": str(result.get("status", "error")),
            **({"verification_uri": str(result["verification_uri"])} if result.get("verification_uri") else {}),
            **({"user_code": str(result["user_code"])} if result.get("user_code") else {}),
            **({"redirect_uri": str(result["redirect_uri"])} if result.get("redirect_uri") else {}),
        }

    def _import_service_catalog_models(self, data: Mapping[str, Any]) -> None:
        """Add picked models from one managed service's own catalog.

        A service that publishes a catalog owns its routes' upstream names, its
        public names (the catalog's ``publicName``, else its id), and the
        credential each route answers with — the slot Core minted for the
        account.  A pane that rebuilt those three from a listing it read would
        drift from the adapter that owns them, so the pick arrives here and the
        catalog is read once more, by the adapter, and every row is built from
        its own entry.

        A pick is named by whatever the chooser showed: the catalog id, or the
        display label the same entry states.  Both resolve to that one entry
        here, so a surface that lists readable names cannot add a second route
        for a model it already has.  The label is for people: the row it
        creates states the import spelling (``public_names.imported_public_name``)
        and keeps the catalog's own id as the upstream.  ``public_name_case`` is
        one answer for the whole pick — the case question is asked once per
        import, not once per row.
        """

        provider_index = self._provider_index(data)
        provider = self._draft["providers"][provider_index]
        if not isinstance(provider, Mapping):
            raise DomainError("The selected provider is unavailable")
        auth_kind = str(self._provider_auth_state(provider).get("kind", ""))
        if auth_kind not in managed_adapters.catalog_auth_kinds():
            raise DomainError("The selected provider publishes no catalog of its own")
        picked = data.get("models")
        if not isinstance(picked, Sequence) or isinstance(picked, (str, bytes, bytearray)):
            raise DomainError("Models must be a list")
        selectors = [str(item).strip() for item in picked]
        if not any(selectors):
            self._last_operation = {
                "operation": "model_import_service_catalog",
                "provider_id": self._safe_provider(provider, provider_index)["id"],
                "imported": 0,
                "added_rows": [],
            }
            return
        provider_id = managed_adapters.catalog_provider_id(auth_kind)
        if not provider_id:
            raise DomainError("The selected provider publishes no catalog of its own")
        # The picker the user just chose from was painted by this same catalog,
        # so re-reading it from upstream here would buy nothing and cost a full
        # remote directory read before a single row could appear.  The remembered
        # answer is the authority the pick was made against, and the worker
        # answers a non-refresh read only once its own first refresh has
        # finished, so this is never an empty roster.
        editor_id = self._editor_id(provider)
        self._service_catalog_operation(provider_id, refresh=False)
        provider_index = self._provider_index({"provider_id": editor_id})
        provider = self._draft["providers"][provider_index]
        if self._provider_auth_state(provider).get("kind") != auth_kind:
            raise DomainError("The provider changed while its catalog was loading")
        catalog = self._last_operation.get("models")
        entries = {
            str(entry.get("id", "")).strip(): entry
            for entry in (catalog if isinstance(catalog, Sequence) and not isinstance(catalog, (str, bytes, bytearray)) else [])
            if isinstance(entry, Mapping) and str(entry.get("id", "")).strip()
        }
        resolved = []
        for index, selector in enumerate(selectors):
            if not selector:
                continue
            entry = self._catalog_entry_for_selector(entries, selector)
            if entry is None:
                raise DomainError("The service catalog no longer lists a selected model")
            resolved.append((index, entry))
        # A route the provider already carries is not added twice: a refresh
        # that lists what is already there changes nothing and says so.  The
        # document names an upstream with its adapter prefix, so the identity a
        # row is compared by is the same one every other read here uses.
        existing = {
            self._wire_model_name(model)
            for model in provider.get("models", [])
            if isinstance(model, Mapping)
        }
        edited = self._copy_provider_for_edit(self._draft["providers"][provider_index])
        models = edited.get("models")
        if not isinstance(models, list):
            models = []
            edited["models"] = models
        used_deployment_ids = {
            str(model.get("deployment_id", "")).strip().lower()
            for candidate in self._draft["providers"]
            if isinstance(candidate, Mapping)
            for model in candidate.get("models", [])
            if isinstance(model, Mapping) and str(model.get("deployment_id", "")).strip()
        }
        # Two producers can serve the same model under different ids —
        # ``nemotron-3.5-super-vl-free`` on the anonymous lane and
        # ``nvidia/nemotron-3.5-super-vl:free`` on Kilo.  The ids differ, so the
        # import adds both, but the public names collide, and two routes with one
        # public name is a group a client cannot tell apart.  A colliding row
        # states its producer in the public name instead, which keeps both
        # reachable while naming where each one comes from.
        taken_names = {
            public_name_key(model.get("model_name", ""))
            for model in models
            if isinstance(model, Mapping) and str(model.get("model_name", "")).strip()
        }
        channels = self._lane_channels(edited)
        # One spelling decision for the whole pick: the pane asks once when the
        # labels it is about to import contain upper case, and the answer is
        # stated here rather than derived from each label.
        name_case = import_name_case(data.get("public_name_case"))
        added_rows = []
        for index, entry in resolved:
            model_id = str(entry["id"]).strip()
            if model_id in existing:
                continue
            row = self._new_model(
                edited,
                {
                    "name": self._unique_lane_name(
                        model_id,
                        channels,
                        taken_names,
                        preferred=str(entry.get("publicName") or ""),
                        name_case=name_case,
                    ),
                    "upstream_model": model_id,
                    "enabled": True,
                    "order": IMPORTED_MODEL_ORDER,
                },
                used_deployment_ids,
            )
            taken_names.add(public_name_key(row.get("model_name", "")))
            self._append_model_row(edited, models, row)
            existing.add(model_id)
            added_rows.append({"index": index, "id": self._editor_id(row, model=True)})
        self._apply_auth_to_models(edited, auth_kind)
        self._draft["providers"][provider_index] = edited
        self._last_operation = {
            "operation": "model_import_service_catalog",
            "provider_id": self._safe_provider(edited, provider_index)["id"],
            "auth_kind": str(self._provider_auth_state(edited).get("kind", "")),
            "imported": len(added_rows),
            "added_rows": added_rows,
        }

    @staticmethod
    def _catalog_entry_for_selector(
        entries: Mapping[str, Mapping[str, Any]], selector: str
    ) -> Mapping[str, Any] | None:
        """The one catalog entry a pick named, by id or by its display label.

        A chooser shows readable names, so the pick that comes back is the label
        the same catalog stated.  Resolution is exact and unique: an id always
        wins, a label answers only when exactly one entry states it, and the
        ``Name (id)`` form the pane builds for a colliding label resolves to
        that id.  An ambiguous label is therefore a refusal, not a guess — two
        rows sharing a name is a group a client cannot tell apart.
        """

        entry = entries.get(selector)
        if entry is not None:
            return entry
        matches = [
            candidate
            for candidate in entries.values()
            if str(candidate.get("publicName") or "").strip() == selector
        ]
        if len(matches) == 1:
            return matches[0]
        suffix = " ("
        if selector.endswith(")") and suffix in selector:
            label, _, model_id = selector.rpartition(suffix)
            candidate = entries.get(model_id[:-1].strip())
            if (
                candidate is not None
                and str(candidate.get("publicName") or "").strip() == label.strip()
            ):
                return candidate
        return None

    def _lane_channels(self, provider: Mapping[str, Any]) -> dict[str, str]:
        """The producer the lane's catalog stated for each model id, if any."""

        provider_id = our_free_model_module.AUTH_KIND_TO_PROVIDER.get(
            self._provider_auth_state(provider)["kind"]
        )
        stored = self._lane_channels_by_id.get(provider_id or "")
        return dict(stored) if isinstance(stored, Mapping) else {}

    @staticmethod
    def _unique_lane_name(
        model_id: str,
        channels: Mapping[str, str],
        taken: set[str],
        preferred: str = "",
        name_case: object = "lower",
    ) -> str:
        """The public name a new row starts on: the catalog's own, as an import files it.

        Renaming on import is the user's decision, so a name that does not
        collide is the one the catalog states — its `publicName` when it has
        one, otherwise its id — filed under the import spelling
        (``public_names.imported_public_name``): the label is for people, and
        ``name_case`` is the answer the pane got when it asked whether to keep
        the catalog's own case or use lower case.  A name that *would* collide is
        disambiguated by the producer's own tag, because a second route sharing
        a public name is not something the user can fix from the picker — the
        pane showed two identical rows and no way to tell them apart.
        """

        name = imported_public_name(preferred or _public_name_for_lane_id(model_id), name_case=name_case)
        if name not in taken:
            return name
        channel = str(channels.get(model_id, "") or "").strip()
        if channel:
            candidate = imported_public_name(f"{name} ({channel})", name_case=name_case)
            if candidate not in taken:
                return candidate
        # No producer tag to borrow, or that tag is taken too.  Returning the id
        # is not a fallback here: when the name collided because two rows share
        # an id, the id is exactly what was taken.  The suffix is what makes the
        # second row distinguishable at all.  A name collides when it is the
        # same name, so two imports of one id are one row.
        suffix = 2
        while imported_public_name(f"{name} ({suffix})", name_case=name_case) in taken:
            suffix += 1
        return imported_public_name(f"{name} ({suffix})", name_case=name_case)

    def _append_model_row(
        self,
        provider: Mapping[str, Any],
        models: list[Any],
        model: Mapping[str, Any],
    ) -> None:
        """Append a model row where the document's read-back will keep it.

        The dumper writes one provider's live models to ``model_list`` and its
        parked ones to the disabled companion, and the read side puts every live
        entry before every parked one.  A live row appended after parked rows
        therefore jumped on the next Apply; the staged draft states the written
        order from the start.
        """

        if not _model_is_live(provider, model):
            models.append(model)
            return
        insert_at = next(
            (
                index
                for index, item in enumerate(models)
                if isinstance(item, Mapping) and not _model_is_live(provider, item)
            ),
            len(models),
        )
        models.insert(insert_at, model)

    def _new_model(
        self,
        provider: Mapping[str, Any],
        value: object,
        used_deployment_ids: set[str],
    ) -> dict[str, Any]:
        model = _copy_mapping(value, "model")
        # A new route arrives with the public model's own fields only: the Codex
        # window is the group's declaration, and a copy that carried one per
        # route would make the group's window depend on which route answered.
        model.pop(PUBLIC_MODEL_CONTEXT_KEY, None)
        # Model catalogs may return explicit web-search capability flags. Keep
        # those flags in the canonical model_info_extra bucket used by the
        # config dumper instead of leaving them as transient top-level draft
        # fields that would disappear on Apply.
        web_search_capabilities = self._model_web_search_capabilities(model)
        if web_search_capabilities:
            model_info_extra = model.get("model_info_extra")
            normalized_extra = (
                copy.deepcopy(dict(model_info_extra))
                if isinstance(model_info_extra, Mapping)
                else {}
            )
            for capability_key in self._WEB_SEARCH_CAPABILITY_ALIASES:
                normalized_extra.pop(capability_key, None)
            normalized_extra.update(web_search_capabilities)
            model["model_info_extra"] = normalized_extra
            for capability_key in self._WEB_SEARCH_CAPABILITY_ALIASES:
                model.pop(capability_key, None)
        # The same normalization applies to the explicit per-model remote
        # Responses compaction opt-in, whose canonical key the Codex Settings
        # selection reads from the runtime ``model_info`` table.
        responses_compaction_capabilities = (
            self._model_responses_compaction_capabilities(model)
        )
        if responses_compaction_capabilities:
            model_info_extra = model.get("model_info_extra")
            normalized_extra = (
                copy.deepcopy(dict(model_info_extra))
                if isinstance(model_info_extra, Mapping)
                else {}
            )
            for capability_key in self._RESPONSES_COMPACTION_CAPABILITY_ALIASES:
                normalized_extra.pop(capability_key, None)
            normalized_extra.update(responses_compaction_capabilities)
            model["model_info_extra"] = normalized_extra
            for capability_key in self._RESPONSES_COMPACTION_CAPABILITY_ALIASES:
                model.pop(capability_key, None)
        if "name" in model and "model_name" not in model:
            model["model_name"] = model.pop("name")
        if explicit_bool(model.pop("imported", None)):
            # A row picked from a catalog listing states the name the picker
            # showed, which is a label until the import files it.  The import
            # spelling is lower case unless the pane asked and the user kept the
            # catalog's own case (``public_names.imported_public_name``), and the
            # upstream keeps the id it is called by, so one model is one name a
            # client can type.  Both flags are the row's source, not its state:
            # neither reaches the document, and a rename afterwards is the user's
            # and keeps whatever case they wrote.
            model["model_name"] = imported_public_name(
                model.get("model_name", ""),
                name_case=model.pop("imported_name_case", "lower"),
            )
        if "upstream_model" in model:
            # ``upstream_model`` is the public IPC alias for LiteLLM's
            # canonical ``litellm_model`` field.  Resolve it even when a
            # caller supplied an empty canonical field, otherwise the empty
            # value would hide a valid alias.
            upstream_model = model.pop("upstream_model")
            if not str(model.get("litellm_model", "")).strip():
                model["litellm_model"] = upstream_model
        if (
            str(model.get("model_name") or "").strip()
            and not str(model.get("litellm_model") or "").strip()
        ):
            # A newly added model is commonly entered by its public name
            # alone.  Use that name as the upstream route until the user
            # explicitly chooses a different upstream model.
            model["litellm_model"] = model["model_name"]
        if "model_enabled" in model:
            model["enabled"] = model["model_enabled"]
        elif "enabled" in model:
            model["model_enabled"] = model["enabled"]
        if "order" not in model:
            model["order"] = IMPORTED_MODEL_ORDER
        if "catalog_mode" not in model:
            model["catalog_mode"] = "independent"
        if "order_mode" not in model:
            model["order_mode"] = "manual"
        # A listing's Codex declaration belongs to the deployment the user is
        # importing, not to every model with the same name.
        persistent = codex_persistent_declaration(model)
        if persistent:
            extra = _copy_mapping(model.get("model_info_extra", {}), "model info")
            extra.pop(CODEX_PERSISTENT_TURN_BUDGET, None)
            extra.update(persistent)
            model["model_info_extra"] = extra
        for key in (SUPPORTS_CODEX_PERSISTENT_MODE, CODEX_PERSISTENT_TURN_BUDGET):
            model.pop(key, None)
        has_persistent_responses = persistent.get(SUPPORTS_CODEX_PERSISTENT_MODE) is True
        if not str(model.get("upstream_url_surface", "")).strip():
            model["upstream_url_surface"] = self._default_upstream_surface(
                provider, model, codex_persistent=has_persistent_responses,
            )
        if not str(model.get("upstream_protocol_mode", "")).strip():
            # The mode follows the route's own surface when its provider states
            # none: an Anthropic-wire route starts pinned to the wire it serves,
            # because a relay channel that mounts Messages refuses the Responses
            # shape and the fallback only pays that refused round trip first.
            account_surface, account_mode = self._account_route_defaults(provider)
            model["upstream_protocol_mode"] = (
                account_mode if account_surface
                else "fixed" if has_persistent_responses and model["upstream_url_surface"] == "openai/responses"
                else default_upstream_protocol_mode(
                    model.get("upstream_url_surface"),
                    model.get("litellm_model"),
                )
            )
        if "litellm_model" in model:
            model["litellm_model"] = self._canonical_upstream_model(
                model["litellm_model"], model, provider
            )
        self._normalize_model_binding(provider, model)
        deployment_id = str(model.get("deployment_id", "")).strip().lower()
        if not deployment_id:
            deployment_id = uuid.uuid4().hex[:8]
            while deployment_id in used_deployment_ids:
                deployment_id = uuid.uuid4().hex[:8]
            model["deployment_id"] = deployment_id
        used_deployment_ids.add(deployment_id)
        self._editor_id(model, model=True)
        return model

    @staticmethod
    def _unique_provider_key_name(keys: Sequence[Mapping[str, Any]], preferred: str) -> str:
        base = preferred.strip() or "independent"
        used = {str(item.get("name", "")).strip() for item in keys}
        if base not in used:
            return base
        suffix = 2
        while f"{base}-{suffix}" in used:
            suffix += 1
        return f"{base}-{suffix}"

    def _stage_provider_relay_key_import(
        self,
        data: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Create or reuse one relay-sourced ProviderKey in a target provider.

        The staged slot intentionally has no credential or API base.  Core
        resolves both from the stable relay source during coordinated Apply.
        """

        providers = self._draft["providers"]
        provider_index = self._provider_index(data)
        provider = self._copy_provider_for_edit(providers[provider_index])
        relay_source = self._relay_source_filter(data)
        keys = self._provider_api_keys(provider)
        existing = next(
            (
                key
                for key in keys
                if key["source"].get("kind") == "relay"
                and self._same_relay_source(key["source"], relay_source)
            ),
            None,
        )
        imported = existing is None
        if existing is None:
            preferred_name = self._api_key_name(data.get("api_key_name"))
            existing = {
                "id": self._new_provider_key_id(),
                "name": self._unique_provider_key_name(keys, preferred_name),
                "value": "",
                "source": relay_source,
            }
            keys.append(existing)
            self._sync_primary_api_key(provider, keys)
            providers[provider_index] = provider
        provider_id = str(provider.get("name", "")).strip() or self._editor_id(provider)
        return {
            "operation": "provider_relay_key_import",
            "provider_id": provider_id,
            "slot_id": existing["id"],
            "api_key_name": existing["name"],
            "imported": imported,
            "reused": not imported,
            "source": copy.deepcopy(relay_source),
        }

    def _select_model_relay_resource(self, data: Mapping[str, Any]) -> dict[str, Any]:
        """Select a relay key discovered automatically from the provider Base URL."""

        raw_source = data.get("source")
        if not isinstance(raw_source, Mapping):
            raise DomainError("Relay API key is unavailable")
        provider_index = self._provider_index(data)
        provider = self._draft["providers"][provider_index]
        if not isinstance(provider, Mapping):
            raise DomainError("The selected provider is unavailable")
        provider_root = service_root(self._provider_api_base(provider))
        relay_root = service_root(raw_source.get("api_base"))
        if not provider_root or provider_root != relay_root:
            raise DomainError("Relay API key does not match the provider Base URL")

        imported = self._stage_provider_relay_key_import(
            {
                "provider_id": data.get("provider_id"),
                "source": raw_source,
                "api_key_name": raw_source.get("api_key_name", raw_source.get("name")),
            }
        )
        self._dispatch_model(
            "model_patch",
            {
                "provider_id": data.get("provider_id"),
                "model_id": data.get("model_id"),
                "changes": {
                    "provider_key_id": imported["slot_id"],
                    "api_key_name": imported["api_key_name"],
                },
            },
        )
        return {
            **imported,
            "operation": "model_relay_key_selected",
            "model_id": str(data.get("model_id", "")),
        }

    def _link_or_rebind_model(self, data: Mapping[str, Any]) -> None:
        """Legacy relay action alias for selecting a local relay ProviderKey.

        A model no longer owns a relay source.  It stays in its provider and
        selects one of that provider's stable key slots; the slot owns the
        relay triple and is materialized during Apply.
        """

        providers = self._draft["providers"]
        provider_index = self._provider_index(data)
        provider = self._copy_provider_for_edit(providers[provider_index])
        models = provider.get("models", [])
        if not isinstance(models, list):
            raise DomainError("The selected model is unavailable")
        model_index = self._model_index(provider, data)
        model = self._copy_model_for_edit(models[model_index])
        keys = self._provider_api_keys(provider)
        try:
            target_key_id = _provider_key_id(
                data.get("provider_key_id"), required=True
            )
        except ValueError:
            raise DomainError("The selected provider key is unavailable") from None
        target_key = keys[self._provider_key_index(keys, target_key_id)]
        if target_key["source"].get("kind") != "relay":
            raise DomainError("The selected provider key is not linked to a relay")
        if self._model_provider_key(provider, model) != target_key:
            self._forget_codex_persistent(model)
        model.update(
            {
                "api_key_name": target_key["name"],
                "provider_key_id": target_key["id"],
            }
        )
        self._forget_probe_result(provider, model)
        self._normalize_model_binding(provider, model)
        models[model_index] = model
        providers[provider_index] = provider

    def _detach_model_from_relay(self, data: Mapping[str, Any]) -> None:
        providers = self._draft["providers"]
        provider_index = self._provider_index(data)
        provider = self._copy_provider_for_edit(providers[provider_index])
        models = provider.get("models", [])
        if not isinstance(models, list):
            raise DomainError("The selected model is unavailable")
        model_index = self._model_index(provider, data)
        model = self._copy_model_for_edit(models[model_index])
        key = self._model_provider_key(provider, model)
        if key is None:
            raise DomainError("The linked provider key is unavailable")
        keys = self._provider_api_keys(provider)
        if key["source"].get("kind") == "relay":
            key_value = key.get("value")
            if not isinstance(key_value, str) or not key_value.strip():
                raise DomainError(
                    "The linked provider key has no materialized credential"
                )
            preferred_name = (
                str(data.get("api_key_name", "")).strip()
                or f"{key['name']}-independent"
            )
            detached_key = {
                "id": self._new_provider_key_id(),
                "name": self._unique_provider_key_name(keys, preferred_name),
                "value": key_value,
                "source": {"kind": "independent"},
            }
            keys.append(detached_key)
            self._sync_primary_api_key(provider, keys)
        else:
            detached_key = key
        manual_order = self._order_value(
            model.get("effective_order", model.get("order", 0)),
            label="Manual route order",
        )
        model.update(
            {
                "api_key_name": detached_key["name"],
                "provider_key_id": detached_key["id"],
                "catalog_mode": "independent",
                "source_model_id": "",
                "order_mode": "manual",
                "manual_order": manual_order,
                "effective_order": manual_order,
                "order": manual_order,
                "binding_health": {"status": "independent"},
            }
        )
        self._forget_probe_result(provider, model)
        models[model_index] = model
        providers[provider_index] = provider

    @staticmethod
    def _relay_import_models(source: Mapping[str, Any]) -> list[str]:
        raw_models = source.get("source_models", source.get("models", []))
        if not isinstance(raw_models, Sequence) or isinstance(
            raw_models, (str, bytes, bytearray)
        ):
            raise DomainError("Relay model catalog is invalid")
        models: list[str] = []
        seen: set[str] = set()
        for raw_model in raw_models:
            value = (
                raw_model.get("id", raw_model.get("name", raw_model.get("model")))
                if isinstance(raw_model, Mapping)
                else raw_model
            )
            model = str(value).strip() if isinstance(value, str) else ""
            if (
                not model
                or len(model.encode("utf-8")) > 256
                or any(char in model for char in "\x00\r\n")
            ):
                raise DomainError("Relay model catalog is invalid")
            if model not in seen:
                seen.add(model)
                models.append(model)
        return models

    def _stage_relay_import(
        self,
        sources: object,
        *,
        import_mode: object = "linked",
    ) -> dict[str, Any]:
        mode = str(import_mode).strip().lower()
        if mode not in {"linked", "independent"}:
            raise DomainError("Relay import mode is invalid")
        if not isinstance(sources, Sequence) or isinstance(
            sources, (str, bytes, bytearray)
        ) or not sources:
            raise DomainError("Select at least one relay API resource")
        providers = self._draft.get("providers")
        if not isinstance(providers, list):
            raise DomainError("Provider/model configuration is invalid")
        imported_models = 0
        imported_keys = 0
        updated_models = 0
        used_deployment_ids = {
            str(candidate.get("deployment_id", "")).strip()
            for candidate_provider in providers
            if isinstance(candidate_provider, Mapping)
            for candidate in candidate_provider.get("models", [])
            if isinstance(candidate, Mapping)
            and str(candidate.get("deployment_id", "")).strip()
        }
        for raw_source in sources:
            if not isinstance(raw_source, Mapping):
                raise DomainError("Relay import source is invalid")
            relay_source = self._relay_source_filter(raw_source)
            provider_name = str(raw_source.get("provider_name", "")).strip()
            # A station is served by the provider bound to it: the wizard names
            # that provider after the station, while a coordinator's descriptor
            # carries the neutral `relay-<station_id>` placeholder.  Importing
            # with the placeholder must join the station's own provider instead
            # of minting a second one that splits the station's keys and its
            # routes across two rows.
            station_id = relay_source["station_id"]
            station_provider = next(
                (
                    str(provider.get("name", "")).strip()
                    for provider in providers
                    if isinstance(provider, Mapping)
                    and str(provider.get("relay_station_id", "")).strip() == station_id
                ),
                "",
            )
            named_provider_exists = any(
                isinstance(provider, Mapping)
                and str(provider.get("name", "")).strip() == provider_name
                for provider in providers
            )
            # The coordinator's own placeholder is not a name the user chose:
            # `relay-<station_id>` is what an import mints when no provider is
            # bound yet.  Once the user binds one, that provider is where the
            # station's keys and routes belong -- a placeholder left over from
            # an earlier import would otherwise split one station across two
            # rows, and every later import would keep feeding the stale one.
            placeholder_name = f"relay-{station_id}"
            joins_station_provider = False
            if station_provider and (
                not provider_name
                or not named_provider_exists
                or provider_name == placeholder_name
            ):
                provider_name = station_provider
                joins_station_provider = True
            elif not provider_name:
                provider_name = placeholder_name
            # The slug rule guards a name this import would create.  The name of
            # the provider already bound to the station is the document's own
            # (station labels carry spaces and non-ASCII), so it is never
            # re-validated here.
            if not joins_station_provider and (
                not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,159}", provider_name)
                or any(char in provider_name for char in "\x00\r\n")
            ):
                raise DomainError("Relay provider name is invalid")
            provider_index = next(
                (
                    index
                    for index, provider in enumerate(providers)
                    if isinstance(provider, Mapping)
                    and str(provider.get("name", "")).strip() == provider_name
                ),
                None,
            )
            if provider_index is None:
                provider: dict[str, Any] = {
                    "name": provider_name,
                    "enabled": True,
                    "api_base": str(raw_source.get("api_base", "")).strip(),
                    "api_key": "",
                    "api_keys": [],
                    "models": [],
                    "extra": {},
                }
                providers.append(provider)
                provider_index = len(providers) - 1
                self._register_new_provider(provider)
            else:
                provider = self._copy_provider_for_edit(providers[provider_index])
            api_base = str(raw_source.get("api_base", "")).strip()
            if api_base:
                provider["api_base"] = api_base
            keys = self._provider_api_keys(provider)
            key = next(
                (
                    item
                    for item in keys
                    if item["source"].get("kind") == "relay"
                    and self._same_relay_source(item["source"], relay_source)
                ),
                None,
            ) if mode == "linked" else None
            preferred_name = str(
                raw_source.get("api_key_name", raw_source.get("name", "relay-key"))
            ).strip() or "relay-key"
            if key is None:
                key_name = self._unique_provider_key_name(keys, preferred_name)
                key = {
                    "id": self._new_provider_key_id(),
                    "name": key_name,
                    "value": str(raw_source.get("api_key", "")),
                    "source": relay_source
                    if mode == "linked"
                    else {"kind": "independent"},
                }
                keys.append(key)
                imported_keys += 1
            elif isinstance(raw_source.get("api_key"), str) and str(
                raw_source.get("api_key", "")
            ):
                key["value"] = str(raw_source["api_key"])
            self._sync_primary_api_key(provider, keys)

            models = provider.get("models")
            if not isinstance(models, list):
                models = []
                provider["models"] = models
            order_mode = str(raw_source.get("order_mode", "manual")).strip() or "manual"
            if order_mode not in MODEL_ORDER_MODES:
                raise DomainError("Order mode must be manual or relay_multiplier")
            manual_order = self._order_value(
                raw_source.get("manual_order", 0), label="Manual route order"
            )
            if order_mode == "relay_multiplier":
                multiplier = raw_source.get("multiplier")
                effective_order = (
                    self._order_value(multiplier)
                    if multiplier is not None and str(multiplier).strip()
                    else None
                )
            else:
                effective_order = manual_order
            for source_model in self._relay_import_models(raw_source):
                # The station's id is what its own wire answers; the row's public
                # name is the import spelling of it, so the list a station spells
                # in title case does not become a group a client has to match
                # that case for.  A row the user renamed is a different public
                # model on purpose, so re-importing leaves it alone.
                public_model = imported_public_name(source_model)
                existing = next(
                    (
                        model
                        for model in models
                        if isinstance(model, Mapping)
                        and str(model.get("provider_key_id", "")).strip() == key["id"]
                        and self._wire_model_name(model) == source_model
                        and public_name_key(model.get("model_name", "")) == public_model
                    ),
                    None,
                )
                if existing is None:
                    model = self._new_model(
                        provider,
                        {
                            "model_name": public_model,
                            "litellm_model": f"openai/{source_model}",
                            "provider": provider_name,
                            "api_base": "",
                            "api_key": "",
                            "api_key_name": key["name"],
                            "provider_key_id": key["id"],
                            "order_mode": order_mode if mode == "linked" else "manual",
                            "manual_order": manual_order,
                            "effective_order": effective_order,
                            "order": effective_order
                            if effective_order is not None
                            else manual_order,
                            "enabled": True,
                            "model_enabled": True,
                            "upstream_url_surface": "openai/responses",
                        },
                        used_deployment_ids,
                    )
                    self._append_model_row(provider, models, model)
                    imported_models += 1
                else:
                    existing.update(
                        {
                            "api_key_name": key["name"],
                            "provider_key_id": key["id"],
                            "order_mode": order_mode,
                            "manual_order": manual_order,
                            "effective_order": effective_order,
                            "order": effective_order
                            if effective_order is not None
                            else existing.get("order", manual_order),
                        }
                    )
                    self._normalize_model_binding(provider, existing)
                    updated_models += 1
            providers[provider_index] = provider
        return {
            "operation": "relay_import",
            "import_mode": mode,
            "resource_count": len(sources),
            "provider_key_count": imported_keys,
            "model_count": imported_models,
            "updated_model_count": updated_models,
        }

    def stage_relay_import(
        self,
        sources: object,
        *,
        import_mode: object = "linked",
    ) -> dict[str, Any]:
        summary = self._stage_relay_import(sources, import_mode=import_mode)
        self._last_operation = summary
        self.revision += 1
        result = self.snapshot()
        result["operation_summary"] = copy.deepcopy(summary)
        return result

    @staticmethod
    def _safe_relay_material_issue(value: object) -> dict[str, str] | None:
        if not isinstance(value, Mapping):
            return None
        result: dict[str, str] = {}
        for key in ("code", "station_id", "account_id", "resource_id"):
            candidate = value.get(key)
            if isinstance(candidate, str) and candidate.strip():
                result[key] = candidate.strip()
        return result if result.get("code") else None

    def _relay_materials(self, relay: object) -> dict[str, Any]:
        if isinstance(relay, Mapping):
            return dict(relay)
        resolver = getattr(relay, "binding_materials", None)
        if not callable(resolver):
            resolver = getattr(relay, "resolve_bindings", None)
        if not callable(resolver):
            raise DomainError("Relay binding material is unavailable")
        try:
            resolved = resolver()
        except Exception:
            raise DomainError("Relay binding material is unavailable") from None
        if not isinstance(resolved, Mapping):
            raise DomainError("Relay binding material is unavailable")
        return dict(resolved)

    @classmethod
    def _relay_binding_scope(cls, scope: object | None) -> set[tuple[str, ...]] | None:
        """The binding-projection rows one Apply is allowed to refuse.

        ``None`` means “everything”: a relay's own Apply judges every route it
        materializes, because the station's answer is the edit.  A dependency
        only Apply — the one a model edit rides — passes the rows it changed, so
        a stale route on the same key keeps the state it already has instead of
        refusing a different row's write.
        """

        if scope is None:
            return None
        if not isinstance(scope, Sequence) or isinstance(scope, (str, bytes, bytearray)):
            return None
        rows: set[tuple[str, ...]] = set()
        for row in scope:
            if not isinstance(row, Sequence) or isinstance(row, (str, bytes, bytearray)):
                continue
            rows.add(tuple(str(value) for value in row))
        return rows

    def _relay_binding_model_row(
        self,
        provider_name: str,
        model: Mapping[str, Any],
    ) -> tuple[str, ...]:
        """One model's row of ``young_router.core.service._relay_binding_projection``.

        The projection lives in Core because the baseline does, so the two
        spellings have to agree: a route is changed when the tuple it forms from
        its own draft fields is absent from the rows that Apply named.
        """

        return (
            "model",
            provider_name,
            str(model.get("model_name", model.get("name", ""))),
            str(model.get("provider_key_id", "")),
            str(model.get("api_key_name", "")),
            str(model.get("order_mode", "manual")).strip() or "manual",
        )

    def _relay_binding_in_scope(
        self,
        scope_rows: set[tuple[str, ...]] | None,
        provider_name: str,
        key_name: str,
        model: Mapping[str, Any] | None = None,
    ) -> bool:
        """Whether this Apply may report an issue about one key or route."""

        if scope_rows is None:
            return True
        if model is not None:
            return self._relay_binding_model_row(provider_name, model) in scope_rows
        # A key is in scope when its own binding moved, and also when any route
        # this Apply changed hangs off it: a route's problem is about the key
        # that serves it.
        if ("key", provider_name, key_name) in {
            row[:3] for row in scope_rows if row[0] == "key"
        }:
            return True
        return any(
            row[0] == "model" and row[1] == provider_name and row[4] == key_name
            for row in scope_rows
        )

    def materialize_relay_bindings(self, relay: object, *, scope: object | None = None) -> dict[str, Any]:
        """Resolve private relay materials into the staged LiteLLM document.

        The input is intentionally Core-only and may contain API key values.
        This method never returns those values; it only updates the private
        provider draft and reports stable source/model identifiers.

        ``scope`` names the ``_relay_binding_projection`` rows this Apply is
        actually changing, and is passed by a dependency-only Apply (a model
        edit).  A key the station answers about judges *every* route bound to
        it, so one stale row — a group that dropped an upstream model — used to
        refuse an edit about a different route on the same key: the pane said
        the new row was not applied and marked nothing the user had touched.
        With a scope, only the rows this edit changes can refuse the write;
        every other route keeps exactly the state it already had.
        """

        payload = self._relay_materials(relay)
        scope_rows = self._relay_binding_scope(scope)
        raw_resources = payload.get("resources", [])
        if not isinstance(raw_resources, Sequence) or isinstance(
            raw_resources, (str, bytes, bytearray)
        ):
            raise DomainError("Relay binding material is invalid")
        materials: dict[tuple[str, str, str], dict[str, Any]] = {}
        issues: list[dict[str, Any]] = []
        for raw_resource in raw_resources:
            if not isinstance(raw_resource, Mapping):
                raise DomainError("Relay binding material is invalid")
            source = self._relay_source_filter(raw_resource)
            resource_key = (
                source["station_id"],
                source["account_id"],
                source["resource_id"],
            )
            if resource_key in materials:
                issues.append(
                    {"code": "duplicate_resource", "source": source}
                )
                continue
            materials[resource_key] = dict(raw_resource)
        # A station read the relay could not make is only a *problem* for a
        # binding that still needs it: a slot that carries its own persisted
        # credential resolves regardless, and reporting the station's refusal
        # beside it would mark a row that is fine.
        deferred_issues: dict[tuple[str, str], dict[str, str]] = {}
        # One exception, and it is the whole reason this set exists: a key the
        # station answered *about* and does not list.  The slot's stored value
        # is then the residue of a key that no longer exists upstream, so riding
        # it materializes a route onto a credential nothing can revoke — the
        # route keeps its name and its order in the pane and reports success
        # while every request fails upstream.
        #
        # Such a source refuses only the routes that actually depend on it.  An
        # unused slot is a stale row the user can see and delete, not a reason
        # to refuse every unrelated edit in the app: the coordinator fails the
        # whole Apply on any issue this method reports, so reporting one here
        # for a key nothing routes through would break every save everywhere.
        # A slot with no bound model is therefore left alone and reported as
        # nothing at all.
        absent_sources: dict[tuple[str, str], dict[str, str]] = {}
        for raw_issue in payload.get("issues", []):
            safe_issue = self._safe_relay_material_issue(raw_issue)
            if safe_issue is None:
                continue
            absent = _relay_absent_source(safe_issue)
            if absent is not None:
                absent_sources[absent] = safe_issue
                continue
            deferred_issues[(safe_issue.get("account_id", ""), safe_issue.get("resource_id", ""))] = safe_issue

        materialized_keys = 0
        materialized_models = 0
        resolved_sources: set[tuple[str, str, str]] = set()
        providers = self._draft.get("providers", [])
        if not isinstance(providers, list):
            raise DomainError("Provider/model configuration is invalid")
        for provider_index, raw_provider in enumerate(providers):
            if not isinstance(raw_provider, Mapping):
                continue
            provider = self._copy_provider_for_edit(raw_provider)
            keys = self._provider_api_keys(provider)
            models = provider.get("models")
            if not isinstance(models, list):
                models = []
                provider["models"] = models
            provider_base: str | None = None
            # The provider's own name, as the binding projection spells it: the
            # scope rows an Apply hands in are built from that projection, so
            # this is the identity a route is matched by.
            provider_name = str(provider.get("name", "")).strip() or self._editor_id(provider)
            # One issue per provider, not one per key: a key the station no
            # longer lists is one row the pane marks, and a station that lost
            # several keys at once is one sentence about the account rather
            # than the same sentence repeated down the list.
            absence_reported = False
            for key in keys:
                source = key["source"]
                if source.get("kind") != "relay":
                    continue
                # Whether this Apply may report a problem about this key's own
                # material.  A dependency-only Apply names the rows it changed;
                # every other key keeps the state it already has, so an
                # unrelated stale route cannot refuse this edit.
                key_in_scope = self._relay_binding_in_scope(
                    scope_rows, provider_name, key["name"]
                )
                resource_key = (
                    source["station_id"],
                    source["account_id"],
                    source["resource_id"],
                )
                resource = materials.get(resource_key)
                absence = absent_sources.get(
                    (str(source.get("account_id", "")).strip(), str(source.get("resource_id", "")).strip())
                )
                if resource is None and absence is not None:
                    # The station's own answer, applied to a key still bound to
                    # it.  The slot's leftover value is *not* used here: a
                    # credential the station cannot be asked about is not a
                    # reason to keep a dead route looking linked.
                    linked = [
                        model
                        for model in models
                        if isinstance(model, dict)
                        and str(model.get("provider_key_id", "")).strip() == key["id"]
                    ]
                    if not linked:
                        # Nothing routes through this slot, so nothing is
                        # refused: the stale row is the user's to delete.
                        continue
                    if not key_in_scope:
                        # The station no longer lists this key, but no row this
                        # Apply changes hangs off it: the stale route keeps its
                        # mark from the read that found it, and this edit is
                        # not refused for it.
                        continue
                    if not absence_reported:
                        issues.append(copy.deepcopy(absence))
                        absence_reported = True
                    for model in linked:
                        model["binding_health"] = {
                            "status": "resource_missing",
                            "detail": "The linked relay API key is no longer on the station",
                        }
                    continue
                linked_models = [
                    model
                    for model in models
                    if isinstance(model, dict)
                    and str(model.get("provider_key_id", "")).strip() == key["id"]
                ]
                if resource is None:
                    # A relay key slot that already carries its materialized
                    # value needs nothing from the station: the credential is
                    # this document's own persisted data, and using it keeps a
                    # local model edit independent of relay sign-in.  Only a
                    # slot with no value at all has an unresolved binding to
                    # report.
                    stored_credential = key.get("value")
                    if not isinstance(stored_credential, str) or not stored_credential.strip():
                        if not key_in_scope:
                            continue
                        issue = {
                            "code": "resource_missing",
                            "provider_key_id": key["id"],
                            "source": copy.deepcopy(source),
                        }
                        issues.append(issue)
                        for model in linked_models:
                            model["binding_health"] = {
                                "status": "resource_missing",
                                "detail": "The linked relay API key is unavailable",
                            }
                        continue
                    key["value"] = stored_credential.strip()
                    materialized_keys += 1
                    resolved_sources.add(resource_key)
                    # The station could not be read, so this route keeps the
                    # credential it already had and is not re-judged against a
                    # catalog nobody could fetch; 探测 and the relay's own
                    # errors still state what the upstream answers.
                    for model in linked_models:
                        model["api_key_name"] = key["name"]
                        model["api_key"] = ""
                        model["provider_key_id"] = key["id"]
                        model["catalog_mode"] = "relay_linked"
                        model["source_model_id"] = self._wire_model_name(model)
                        model["binding_health"] = {"status": "linked"}
                        materialized_models += 1
                    continue
                if resource.get("enabled") is not True:
                    if key_in_scope:
                        issues.append(
                            {
                                "code": "resource_disabled",
                                "provider_key_id": key["id"],
                                "source": copy.deepcopy(source),
                            }
                        )
                        for model in linked_models:
                            model["binding_health"] = {
                                "status": "resource_disabled",
                                "detail": "The linked relay API key is disabled",
                            }
                    continue
                credential = resource.get("api_key")
                if not isinstance(credential, str) or not credential.strip():
                    if key_in_scope:
                        issues.append(
                            {
                                "code": "credential_missing",
                                "provider_key_id": key["id"],
                                "source": copy.deepcopy(source),
                            }
                        )
                    continue
                api_base = resource.get("api_base")
                if not isinstance(api_base, str) or not api_base.strip():
                    if key_in_scope:
                        issues.append(
                            {
                                "code": "api_base_missing",
                                "provider_key_id": key["id"],
                                "source": copy.deepcopy(source),
                            }
                        )
                    continue
                api_base = api_base.strip()
                if provider_base is not None and provider_base != api_base:
                    if key_in_scope:
                        issues.append(
                            {
                                "code": "provider_api_base_conflict",
                                "provider_key_id": key["id"],
                                "source": copy.deepcopy(source),
                            }
                        )
                    continue
                provider_base = api_base
                key["value"] = credential
                materialized_keys += 1
                resolved_sources.add(resource_key)
                catalog = set(self._relay_import_models(resource))
                multiplier_raw = resource.get("multiplier")
                multiplier: int | float | None
                try:
                    multiplier = (
                        self._order_value(multiplier_raw, label="Relay multiplier")
                        if multiplier_raw is not None and str(multiplier_raw).strip()
                        else None
                    )
                except DomainError:
                    multiplier = None
                for model in linked_models:
                    model["api_key_name"] = key["name"]
                    model["api_key"] = ""
                    model["provider_key_id"] = key["id"]
                    model["catalog_mode"] = "relay_linked"
                    model_id = str(model.get("deployment_id", "")).strip() or self._editor_id(
                        model, model=True
                    )
                    # A route this Apply did not change is not this edit's to
                    # judge: the station answers about the whole key, and one
                    # row the group no longer serves used to refuse the row the
                    # user was actually adding.  Its state stays exactly as the
                    # read that last resolved it left it — except for the order,
                    # which the dumper needs on every enabled route: a row left
                    # following a rate a resolution cannot supply is a document
                    # nothing can write, so no edit of any other row would land.
                    # Its own number is filled here when the group states one,
                    # and the row is otherwise restated off the mode it cannot
                    # finish (the row's own edit is still the one that refuses).
                    model_in_scope = self._relay_binding_in_scope(
                        scope_rows, provider_name, key["name"], model
                    )
                    source_model_id = self._wire_model_name(model)
                    model["source_model_id"] = source_model_id
                    if source_model_id not in catalog and not model_in_scope:
                        if self._route_awaits_multiplier(model):
                            if multiplier is None:
                                self._restate_route_as_manual(model)
                            else:
                                model["effective_order"] = multiplier
                                model["order"] = multiplier
                        continue
                    if source_model_id not in catalog:
                        # An absent model is evidence only where the station was
                        # actually consulted about this key.  A dependency-only
                        # Apply resolves from the credential the document already
                        # persists and reads no catalog at all
                        # (``catalog_authoritative`` false), so it learned nothing
                        # and cannot refuse the write: judging it there refused
                        # the automatic Apply that the shell fires the instant a
                        # model is added, which is what left every later edit in
                        # the window failing with 中转密钥无法解析.  A resolution
                        # that did read the station still names the real cause —
                        # a linked route whose upstream the group does not serve.
                        #
                        # Only an explicit false suppresses the refusal: a mapping
                        # handed straight to this method carries no claim about how
                        # its ``models`` list was obtained, so that list is the
                        # evidence it states.
                        if resource.get("catalog_authoritative") is False:
                            model["binding_health"] = {"status": "linked"}
                        else:
                            issues.append(
                                {
                                    "code": "catalog_model_missing",
                                    "provider_key_id": key["id"],
                                    "model_id": model_id,
                                    "source": copy.deepcopy(source),
                                }
                            )
                            model["binding_health"] = {
                                "status": "catalog_model_missing",
                                "detail": "The selected source model is absent from the relay catalog",
                            }
                            continue
                    # The order is resolved whether or not the catalog was
                    # consulted.  The catalog decides what the route may
                    # *call*; the order is the group's own number, which a
                    # resolution that carried it knows even when it read no
                    # catalog at all.  Deciding the order only after a catalog
                    # hit let the non-authoritative branch above skip it, so a
                    # route following the multiplier reached the dumper with no
                    # effective order and the whole save was refused — with the
                    # multiplier sitting unused in the material being applied.
                    order_mode = str(model.get("order_mode", "manual")).strip() or "manual"
                    if order_mode == "relay_multiplier":
                        if multiplier is None:
                            if model_in_scope:
                                issues.append(
                                    {
                                        "code": "multiplier_missing",
                                        "provider_key_id": key["id"],
                                        "model_id": model_id,
                                        "source": copy.deepcopy(source),
                                    }
                                )
                                model["binding_health"] = {
                                    "status": "multiplier_missing",
                                    "detail": "The linked relay group has no usable multiplier",
                                }
                                continue
                            # A row this Apply did not change is not this edit's
                            # to refuse, and the group states no number to follow.
                            # Leaving it in the mode it cannot finish made the
                            # *next* edit of any row fail document-wide with
                            # "the selected relay group has no usable
                            # multiplier" — a sentence about a row nobody
                            # touched.  The row is restated as a manual order, so
                            # the document is writable; the pane offers 跟随倍率
                            # again as soon as the group states one.
                            self._restate_route_as_manual(model)
                            materialized_models += 1
                            continue
                        model["effective_order"] = multiplier
                        model["order"] = multiplier
                    else:
                        manual_order = self._order_value(
                            model.get("manual_order", model.get("order", 0)),
                            label="Manual route order",
                        )
                        model["manual_order"] = manual_order
                        model["effective_order"] = manual_order
                        model["order"] = manual_order
                    model["binding_health"] = {"status": "linked"}
                    materialized_models += 1
            if provider_base is not None:
                provider["api_base"] = provider_base
            # A slot's name is the station key's name, and a station rename is a
            # rename of the key the slot binds.  The relay domain resolves the
            # name from the station's own answer, so a slot still carrying the
            # name a rename replaced is a link that no longer points at the key
            # it names — the pane reads it as a dangling key while the routes
            # bound to that slot keep working.  The slot therefore follows the
            # station, and the routes that name it follow the slot.  A rename
            # this Core has staged and not yet written is not the station's
            # answer, so it never moves the slot; that write rewrites it after
            # the station accepted it.
            for key in keys:
                if key["source"].get("kind") != "relay":
                    continue
                resource = materials.get(
                    (
                        key["source"]["station_id"],
                        key["source"]["account_id"],
                        key["source"]["resource_id"],
                    )
                )
                if not isinstance(resource, Mapping):
                    continue
                station_name = str(resource.get("api_key_name", "")).strip()
                if not station_name:
                    continue
                try:
                    station_name = self._api_key_name(station_name)
                except DomainError:
                    continue
                # The first slot is the default credential. Rename in place
                # even when two accounts report the same display name.
                unique_station_name = self._unique_provider_key_name(
                    [other for other in keys if other is not key], station_name
                )
                if unique_station_name == key["name"]:
                    continue
                key["name"] = unique_station_name
                for model in models:
                    if not isinstance(model, dict):
                        continue
                    if str(model.get("provider_key_id", "")).strip() == key["id"]:
                        model["api_key_name"] = unique_station_name
            self._sync_primary_api_key(provider, keys)
            providers[provider_index] = provider
        # Report the station read only where it left a binding unresolved.  An
        # account-level failure names no resource, so it stays a row of its own
        # and marks that account's keys whole — but only while none of them
        # resolved from a credential this document already held.
        for (account_id, resource_id), issue in deferred_issues.items():
            if resource_id:
                if any(
                    resolved_account == account_id and resolved_resource == resource_id
                    for _, resolved_account, resolved_resource in resolved_sources
                ):
                    continue
            elif any(
                resolved_account == account_id for _, resolved_account, _ in resolved_sources
            ):
                continue
            issues.append(issue)
        return {
            "materialized": materialized_models,
            "materialized_provider_keys": materialized_keys,
            "issues": issues,
        }

    def record_binding_issues(self, issues: object) -> None:
        """Keep the last relay-materialization issues as markable rows.

        A linked key the relay could not resolve is one row's problem, and the
        pane can only say which row when Core tells it: these rows carry the
        issue code beside the provider key and the route it affects, so the
        strip's sentence and the marked row name the same thing.  Nothing here
        is secret or user-authored text — codes and stable ids only.
        """

        projection = self._binding_issue_rows(issues)
        if projection == self._binding_issues:
            return
        self._binding_issues = projection
        self.revision += 1

    def _binding_issue_rows(self, issues: object) -> list[dict[str, str]]:
        """Resolve issue targets to the ids this pane selects rows by."""

        if not isinstance(issues, Sequence) or isinstance(issues, (str, bytes, bytearray)):
            return []
        provider_of_key: dict[str, str] = {}
        keys_by_source: dict[tuple[str, str], str] = {}
        keys_by_account: dict[str, list[str]] = {}
        models_by_key: dict[str, list[str]] = {}
        models_by_ref: dict[str, str] = {}
        providers = self._draft.get("providers", [])
        if isinstance(providers, list):
            for provider in providers:
                if not isinstance(provider, Mapping):
                    continue
                provider_id = self._editor_id(provider)
                for key in self._provider_api_keys(provider):
                    key_id = str(key.get("id", "")).strip()
                    if not key_id:
                        continue
                    provider_of_key[key_id] = provider_id
                    source = key.get("source") if isinstance(key.get("source"), Mapping) else {}
                    if source.get("kind") == "relay":
                        account_id = str(source.get("account_id", ""))
                        keys_by_source[(account_id, str(source.get("resource_id", "")))] = key_id
                        keys_by_account.setdefault(account_id, []).append(key_id)
                models = provider.get("models", [])
                if not isinstance(models, list):
                    continue
                for model in models:
                    if not isinstance(model, Mapping):
                        continue
                    editor_id = self._editor_id(model, model=True)
                    models_by_ref[editor_id] = editor_id
                    deployment_id = str(model.get("deployment_id", "")).strip()
                    if deployment_id:
                        models_by_ref[deployment_id] = editor_id
                    key_id = str(model.get("provider_key_id", "")).strip()
                    if key_id:
                        models_by_key.setdefault(key_id, []).append(editor_id)
        rows: list[dict[str, str]] = []
        seen: set[tuple[str, str, str]] = set()
        for item in issues:
            if not isinstance(item, Mapping):
                continue
            code = str(item.get("code", "")).strip()
            if not code:
                continue
            key_id = str(item.get("provider_key_id", "")).strip()
            account_id = ""
            if not key_id:
                source = item.get("source") if isinstance(item.get("source"), Mapping) else {}
                account_id = str(item.get("account_id", source.get("account_id", ""))).strip()
                resource_id = str(item.get("resource_id", source.get("resource_id", ""))).strip()
                key_id = keys_by_source.get((account_id, resource_id), "")
            model_id = models_by_ref.get(str(item.get("model_id", "")).strip(), "")
            account_keys = keys_by_account.get(account_id, []) if account_id else []
            if not key_id and not model_id and not account_keys:
                continue
            # An issue that named one route marks that route; a key-level issue
            # (a station that could not be read) marks every route on its keys.
            if model_id:
                targets = [(key_id, model_id)]
            elif key_id:
                targets = [(key_id, target) for target in (models_by_key.get(key_id) or [""])]
            else:
                targets = [
                    (account_key, target)
                    for account_key in account_keys
                    for target in (models_by_key.get(account_key) or [""])
                ]
            for target_key, target in targets:
                signature = (code, target_key, target)
                if signature in seen:
                    continue
                seen.add(signature)
                row = {"code": code, "provider_key_id": target_key, "model_id": target}
                provider_id = provider_of_key.get(target_key)
                if provider_id:
                    row["provider"] = provider_id
                rows.append(row)
        return rows

    @staticmethod
    def _relay_source_filter(value: object) -> dict[str, str]:
        if isinstance(value, Mapping) and isinstance(value.get("source"), Mapping):
            value = value["source"]
        if not isinstance(value, Mapping):
            raise DomainError("Relay dependency source is invalid")
        candidate = {
            "kind": value.get("kind", "relay"),
            "station_id": value.get("station_id"),
            "account_id": value.get("account_id"),
            "resource_id": value.get("resource_id"),
        }
        try:
            source = _relay_source(candidate, required=True)
        except ValueError:
            raise DomainError("Relay dependency source is invalid") from None
        if source["kind"] != "relay":
            raise DomainError("Relay dependency source is invalid")
        return source

    @staticmethod
    def _same_relay_source(left: Mapping[str, Any], right: Mapping[str, str]) -> bool:
        return all(
            str(left.get(key, "")).strip() == right[key]
            for key in ("station_id", "account_id", "resource_id")
        )

    def relay_reachable_stations(self, stations: object = ()) -> list[str]:
        """The relay stations this draft's providers still reach.

        Three things reach a station: a provider bound to it
        (``relay_station_id``), a key slot sourcing one of its resources, and a
        provider whose address *is* that station's site — the address rule the
        bind itself uses (``_relay_site_key``).  The last one is why a provider
        whose binding never landed still owns the station's accounts: the pane
        lists them under it, so deleting that row has to take them with it.

        The coordinator reads this set before and after a delete: a station that
        leaves it was that provider's last owner, and the relay domain removes
        it and its accounts.  A station another row still reaches stays put.
        """

        reached: set[str] = set()
        site_to_station: dict[tuple[str, str, int | None], str] = {}
        if isinstance(stations, Sequence) and not isinstance(stations, (str, bytes, bytearray)):
            for station in stations:
                if not isinstance(station, Mapping):
                    continue
                station_id = str(station.get("id", "")).strip()
                site = _relay_site_key(station.get("origin", station.get("base_url")))
                if station_id and site is not None:
                    site_to_station[site] = station_id
        providers = self._draft.get("providers")
        if not isinstance(providers, list):
            return []
        for provider in providers:
            if not isinstance(provider, Mapping):
                continue
            bound = str(provider.get("relay_station_id", "")).strip()
            if bound:
                reached.add(bound)
            try:
                keys = self._provider_api_keys(provider)
            except DomainError:
                keys = []
            for key in keys:
                source = key.get("source") if isinstance(key, Mapping) else None
                if not isinstance(source, Mapping) or source.get("kind") != "relay":
                    continue
                station_id = str(source.get("station_id", "")).strip()
                if station_id:
                    reached.add(station_id)
            site = _relay_site_key(provider.get("api_base", provider.get("endpoint")))
            if site is not None and site in site_to_station:
                reached.add(site_to_station[site])
        return sorted(reached)

    def relay_slot_credentials(self) -> dict[tuple[str, str], str]:
        """The relay credentials this document already persists on its slots.

        A linked key's value is written onto the provider key slot when it is
        materialized, so it survives a restart.  The relay domain's own
        in-process cache does not, which is why a fresh Core needs this map:
        it is what lets a model edit resolve an already-linked key while the
        station is unreachable.  Values stay inside Core and are never part of
        a snapshot.
        """

        credentials: dict[tuple[str, str], str] = {}
        providers = self._draft.get("providers", [])
        if not isinstance(providers, list):
            return credentials
        for provider in providers:
            if not isinstance(provider, Mapping):
                continue
            try:
                keys = self._provider_api_keys(provider)
            except DomainError:
                continue
            for raw_key in keys:
                slot_source = raw_key.get("source")
                if not isinstance(slot_source, Mapping):
                    continue
                if str(slot_source.get("kind", "")) != "relay":
                    continue
                value = raw_key.get("value")
                if not isinstance(value, str) or not value:
                    continue
                account_id = str(slot_source.get("account_id", "")).strip()
                resource_id = str(slot_source.get("resource_id", "")).strip()
                if account_id and resource_id:
                    credentials[(account_id, resource_id)] = value
        return credentials

    def dependency_summary(self, source: object | None = None) -> dict[str, Any]:
        """Describe relay-bound dependencies without returning credentials."""

        source_filter: dict[str, str] | None = None
        provider_key_filter = ""
        if source is not None:
            if isinstance(source, str):
                provider_key_filter = source.strip()
            elif isinstance(source, Mapping) and source.get("provider_key_id"):
                provider_key_filter = str(source.get("provider_key_id", "")).strip()
            else:
                source_filter = self._relay_source_filter(source)

        providers = self._draft.get("providers", [])
        matched_keys: list[dict[str, Any]] = []
        matched_ids: set[str] = set()
        for provider_index, provider in enumerate(providers):
            if not isinstance(provider, Mapping):
                continue
            provider_id = str(provider.get("name", "")).strip() or self._editor_id(provider)
            for key in self._provider_api_keys(provider):
                key_source = key["source"]
                if key_source.get("kind") != "relay":
                    continue
                if provider_key_filter and key["id"] != provider_key_filter:
                    continue
                if source_filter is not None and not self._same_relay_source(
                    key_source, source_filter
                ):
                    continue
                matched_ids.add(key["id"])
                matched_keys.append(
                    {
                        "provider_id": provider_id,
                        "provider_key_id": key["id"],
                        "api_key_name": key["name"],
                        "source": copy.deepcopy(key_source),
                        "model_count": 0,
                    }
                )

        models: list[dict[str, Any]] = []
        key_summary = {item["provider_key_id"]: item for item in matched_keys}
        for provider in providers:
            if not isinstance(provider, Mapping):
                continue
            provider_id = str(provider.get("name", "")).strip() or self._editor_id(provider)
            raw_models = provider.get("models", [])
            if not isinstance(raw_models, list):
                continue
            for model in raw_models:
                if not isinstance(model, Mapping):
                    continue
                provider_key_id = str(model.get("provider_key_id", "")).strip()
                if provider_key_id not in matched_ids:
                    continue
                key_summary[provider_key_id]["model_count"] += 1
                models.append(
                    {
                        "provider_id": provider_id,
                        "model_id": str(model.get("deployment_id", "")).strip()
                        or self._editor_id(model, model=True),
                        "model_name": str(model.get("model_name", "")),
                        "provider_key_id": provider_key_id,
                        "catalog_mode": "relay_linked",
                        "order_mode": str(model.get("order_mode", "manual")),
                    }
                )
        return {
            "provider_key_count": len(matched_keys),
            "model_count": len(models),
            "provider_keys": matched_keys,
            "models": models,
        }

    def _policy_target_key_ids(self, resources: object) -> set[str]:
        if isinstance(resources, Mapping):
            values = resources.get("resources", [resources])
        else:
            values = resources
        if not isinstance(values, Sequence) or isinstance(values, (str, bytes, bytearray)):
            raise DomainError("Relay dependency resources are invalid")
        source_filters = [self._relay_source_filter(value) for value in values]
        matched: set[str] = set()
        for provider in self._draft.get("providers", []):
            if not isinstance(provider, Mapping):
                continue
            for key in self._provider_api_keys(provider):
                if key["source"].get("kind") != "relay":
                    continue
                if any(
                    self._same_relay_source(key["source"], source)
                    for source in source_filters
                ):
                    matched.add(key["id"])
        return matched

    @staticmethod
    def _policy_bound_key(
        model: Mapping[str, Any],
        keys: Sequence[Mapping[str, Any]],
        target_ids: set[str],
    ) -> str:
        """The retired key one route is bound to, or ``""`` when it is not one.

        A row's slot id is its binding whenever this provider still carries that
        slot.  A row whose id names no slot here is the document the pane heals
        by name — a rename re-derives every unnamed slot id, and a row keeps the
        id it was written with — so the name decides then, and only then.  A row
        that names no key at all follows the provider's default key, and is
        therefore not retired together with one particular key: it follows
        whichever key the provider keeps.  Reading only the slot id here is what
        left such a row behind when its group's key was retired, so the pane
        listed a route the station no longer served under a key it no longer had.
        """

        model_key_id = str(model.get("provider_key_id", "")).strip()
        if model_key_id:
            if model_key_id in target_ids:
                return model_key_id
            if any(item["id"] == model_key_id for item in keys):
                return ""
        model_key_name = str(model.get("api_key_name", "")).strip()
        if not model_key_name:
            return ""
        for item in keys:
            if item["name"] == model_key_name:
                return item["id"] if item["id"] in target_ids else ""
        return ""

    @staticmethod
    def _rebind_target_id(
        rebind: object,
        old_key: Mapping[str, Any],
    ) -> str:
        if isinstance(rebind, str):
            return rebind.strip()
        if not isinstance(rebind, Mapping):
            return ""
        direct = rebind.get(old_key["id"])
        if direct is None:
            direct = rebind.get(str(old_key["source"].get("resource_id", "")))
        if direct is None:
            direct = rebind.get("provider_key_id")
        return str(direct).strip() if isinstance(direct, str) else ""

    def _apply_relay_dependency_policy(
        self,
        resources: object,
        policy: object,
        rebind: object = None,
    ) -> dict[str, Any]:
        policy_name = str(policy).strip().lower()
        if policy_name not in {"delete", "detach", "detach_disabled", "rebind"}:
            raise DomainError("Relay dependency policy is invalid")
        target_ids = self._policy_target_key_ids(resources)
        before = self.dependency_summary()
        target_key_summaries = [
            item for item in before["provider_keys"] if item["provider_key_id"] in target_ids
        ]
        affected_models = [
            item for item in before["models"] if item["provider_key_id"] in target_ids
        ]
        result: dict[str, Any] = {
            "policy": policy_name,
            "provider_key_count": len(target_key_summaries),
            "affected_models": affected_models,
            "deleted_models": 0,
            "detached_models": 0,
            "disabled_detached_models": 0,
            "rebound_models": 0,
            "issues": [],
        }
        if not target_ids:
            return result

        original = self._draft.get("providers", [])
        if not isinstance(original, list):
            raise DomainError("Provider/model configuration is invalid")
        working = copy.deepcopy(original)
        key_locations: dict[str, tuple[int, dict[str, Any]]] = {}
        for provider_index, provider in enumerate(working):
            if not isinstance(provider, Mapping):
                continue
            for key in self._provider_api_keys(provider):
                if key["id"] in target_ids:
                    key_locations[key["id"]] = (provider_index, key)

        if policy_name == "detach":
            for key_id, (_provider_index, key) in key_locations.items():
                value = key.get("value")
                if not isinstance(value, str) or not value.strip():
                    result["issues"].append(
                        {
                            "code": "missing_materialized_key",
                            "provider_key_id": key_id,
                            "source": copy.deepcopy(key["source"]),
                        }
                    )
        target_rebinds: dict[str, tuple[int, dict[str, Any]]] = {}
        if policy_name == "rebind":
            for key_id, (_provider_index, key) in key_locations.items():
                target_id = self._rebind_target_id(rebind, key)
                if not target_id or target_id in target_ids:
                    result["issues"].append(
                        {
                            "code": "missing_rebind_target",
                            "provider_key_id": key_id,
                            "source": copy.deepcopy(key["source"]),
                        }
                    )
                    continue
                try:
                    target_provider_index, target_key_index = self._provider_key_location(
                        target_id
                    )
                    target_provider = working[target_provider_index]
                    target_key = self._provider_api_keys(target_provider)[target_key_index]
                except DomainError:
                    result["issues"].append(
                        {
                            "code": "missing_rebind_target",
                            "provider_key_id": key_id,
                            "source": copy.deepcopy(key["source"]),
                        }
                    )
                    continue
                if target_key["source"].get("kind") != "relay" or not str(
                    target_key.get("value", "")
                ).strip():
                    result["issues"].append(
                        {
                            "code": "invalid_rebind_target",
                            "provider_key_id": key_id,
                            "source": copy.deepcopy(key["source"]),
                        }
                    )
                    continue
                target_rebinds[key_id] = (target_provider_index, target_key)
        if result["issues"]:
            return result

        if policy_name == "delete":
            dropped_rows: list[Mapping[str, Any]] = []
            for provider in working:
                if not isinstance(provider, dict) or not isinstance(provider.get("models"), list):
                    continue
                keys = self._provider_api_keys(provider)
                before_count = len(provider["models"])
                provider["models"] = [
                    model
                    for model in provider["models"]
                    if not isinstance(model, Mapping)
                    or not self._policy_bound_key(model, keys, target_ids)
                    or dropped_rows.append(model)
                ]
                result["deleted_models"] += before_count - len(provider["models"])
            if dropped_rows:
                # The document's own copy of these routes goes with them: it is
                # what the config writer merges, and a route left there names a
                # key the providers no longer carry.
                self._forget_document_routes(dropped_rows)
        elif policy_name == "detach":
            for key_id, (provider_index, key) in key_locations.items():
                provider = working[provider_index]
                if not isinstance(provider, dict):
                    continue
                keys = self._provider_api_keys(provider)
                detached_key = {
                    "id": self._new_provider_key_id(),
                    "name": self._unique_provider_key_name(
                        keys, f"{key['name']}-independent"
                    ),
                    "value": key["value"],
                    "source": {"kind": "independent"},
                }
                keys.append(detached_key)
                self._sync_primary_api_key(provider, keys)
                models = provider.get("models", [])
                if not isinstance(models, list):
                    continue
                for model in models:
                    if not isinstance(model, dict) or self._policy_bound_key(
                        model, keys, target_ids
                    ) != key_id:
                        continue
                    order = self._order_value(
                        model.get("effective_order", model.get("order", 0)),
                        label="Manual route order",
                    )
                    model.update(
                        {
                            "api_key_name": detached_key["name"],
                            "provider_key_id": detached_key["id"],
                            "catalog_mode": "independent",
                            "source_model_id": "",
                            "order_mode": "manual",
                            "manual_order": order,
                            "effective_order": order,
                            "order": order,
                            "binding_health": {"status": "independent"},
                        }
                    )
                    result["detached_models"] += 1
        elif policy_name == "detach_disabled":
            for provider in working:
                if not isinstance(provider, dict):
                    continue
                models = provider.get("models", [])
                if not isinstance(models, list):
                    continue
                keys = self._provider_api_keys(provider)
                for model in models:
                    if not isinstance(model, dict) or not self._policy_bound_key(
                        model, keys, target_ids
                    ):
                        continue
                    order = self._order_value(
                        model.get("effective_order", model.get("order", 0)),
                        label="Manual route order",
                    )
                    model.update(
                        {
                            "api_key": "",
                            "api_key_name": "",
                            "provider_key_id": "",
                            "catalog_mode": "independent",
                            "source_model_id": "",
                            "order_mode": "manual",
                            "manual_order": order,
                            "effective_order": order,
                            "order": order,
                            "enabled": False,
                            "model_enabled": False,
                            "binding_health": {
                                "status": "credential_required",
                                "detail": "A replacement API key is required before this model can be enabled",
                            },
                        }
                    )
                    result["disabled_detached_models"] += 1
        else:
            moves: list[tuple[int, dict[str, Any], int, dict[str, Any]]] = []
            for provider_index, provider in enumerate(working):
                if not isinstance(provider, Mapping):
                    continue
                models = provider.get("models", [])
                if not isinstance(models, list):
                    continue
                keys = self._provider_api_keys(provider)
                for model in models:
                    if not isinstance(model, Mapping):
                        continue
                    old_key_id = self._policy_bound_key(model, keys, target_ids)
                    target = target_rebinds.get(old_key_id) if old_key_id else None
                    if target is not None:
                        moves.append((provider_index, dict(model), target[0], target[1]))
            for provider in working:
                if isinstance(provider, dict) and isinstance(provider.get("models"), list):
                    keys = self._provider_api_keys(provider)
                    provider["models"] = [
                        model
                        for model in provider["models"]
                        if not isinstance(model, Mapping)
                        or not self._policy_bound_key(model, keys, target_ids)
                    ]
            for _source_index, model, target_provider_index, target_key in moves:
                target_provider = working[target_provider_index]
                if not isinstance(target_provider, dict):
                    continue
                models = target_provider.get("models")
                if not isinstance(models, list):
                    models = []
                    target_provider["models"] = models
                self._forget_codex_persistent(model)
                order_mode = str(model.get("order_mode", "manual")).strip() or "manual"
                if order_mode == "relay_multiplier":
                    # A rebind keeps the mode but requires the coordinator to
                    # materialize the target multiplier before Apply.
                    model["effective_order"] = None
                model.update(
                    {
                        "provider": str(target_provider.get("name", "")).strip(),
                        "api_base": "",
                        "api_key": "",
                        "api_key_name": target_key["name"],
                        "provider_key_id": target_key["id"],
                        "catalog_mode": "relay_linked",
                        "binding_health": {"status": "linked"},
                    }
                )
                self._append_model_row(target_provider, models, model)
                result["rebound_models"] += 1

        for provider in working:
            if not isinstance(provider, dict):
                continue
            keys = [
                key
                for key in self._provider_api_keys(provider)
                if key["id"] not in target_ids
            ]
            self._sync_primary_api_key(provider, keys)
        # A row emptied by the policy stays.  Retiring keys and routes is what
        # an account delete is for; the provider row is the person's own -- a
        # name, an address, and whatever keys they added themselves -- and none
        # of that belonged to the account.  Pruning emptied rows here deleted
        # the whole provider on an account delete, which took with it the thing
        # the person was going to re-sign-in.
        provider_bindings, model_bindings = self._editor_id_bindings()
        self._draft["providers"] = working
        self._restore_editor_id_bindings(provider_bindings, model_bindings)
        self._probe_overlay.clear()
        return result

    @staticmethod
    def _relay_binding_is_gone(provider: Mapping[str, Any], keys: object, known_stations: set[str]) -> bool:
        """Whether a provider names a station nothing local can answer for.

        One question, asked in two places: a row whose slot was just removed and
        a row whose slots were already gone.  Both mean the station this row was
        made from no longer exists here, so the binding has to go with it or the
        next Apply refuses the document.
        """

        bound = str(provider.get("relay_station_id", "")).strip()
        if not bound or bound in known_stations:
            return False
        return not any(
            isinstance(key, Mapping) and (key.get("source") or {}).get("kind") == "relay"
            for key in (keys or [])
        )

    def _clear_provider_relay_binding(self, provider: dict[str, Any]) -> None:
        """Stop a provider naming a station this Core no longer has.

        Two fields state one fact: ``provider_type``/``relay_station_id`` and the
        ``extra`` source.  Dropping only the id leaves ``provider_type: relay``
        with no station, which is not a shape the source reader accepts -- it
        raised "Provider source is invalid" and the Apply that followed a delete
        refused with "Relay station ID is invalid".  The pair moves through the
        one setter that knows both halves, so the setter is the only place that
        writes either of them: restating ``provider_type`` here read like a
        second rule, and the next edit to one of the copies would have made a
        station-bound row into one the source reader refuses.

        The id is dropped rather than emptied: a cleared row carries no station
        key at all, which is the shape ``config.yaml`` itself writes.  The empty
        string spelling belongs to the legacy conversion path, not to this one.
        """

        self._set_provider_source(provider, {"kind": "custom"})
        provider.pop("relay_station_id", None)

    def _forget_document_routes(self, rows: object) -> int:
        """Drop removed routes from the draft's own ``model_list``.

        The providers' routes and the document's are two copies of one list: the
        document is what the config writer merges, and a route left in it names
        a key the providers no longer carry -- which the next validate reads as
        "Model … has no api_key" and refuses the Apply that removed the key.  A
        delete that only edited ``providers`` therefore reported 操作失败 on the
        apply that followed it.
        """

        if not isinstance(rows, Sequence) or isinstance(rows, (str, bytes, bytearray)):
            return 0
        wanted = {
            (str(row.get("provider", "")).strip(), str(row.get("model_name", "")).strip())
            for row in rows
            if isinstance(row, Mapping)
        }
        wanted.discard(("", ""))
        if not wanted:
            return 0
        document = self._draft.get("document")
        if not isinstance(document, dict):
            return 0
        model_list = document.get("model_list")
        if not isinstance(model_list, list):
            return 0
        kept = [
            entry
            for entry in model_list
            if not isinstance(entry, Mapping)
            or (str(entry.get("provider", "")).strip(), str(entry.get("model_name", "")).strip()) not in wanted
        ]
        removed = len(model_list) - len(kept)
        if removed:
            document["model_list"] = kept
        return removed

    def drop_missing_relay_resources(
        self,
        accounts: object = None,
    ) -> dict[str, Any]:
        """Delete provider slots whose station key the account no longer lists.

        ``accounts`` maps a relay account id to its station id and the resource
        ids a successful read just reported.  Only those accounts are consulted:
        a station that could not be read is not evidence that any of its keys
        disappeared.  A slot whose source resource is absent from a listed
        account is a credential the station no longer offers, so its routes and
        the slot itself leave the document with the ``delete_models`` policy
        instead of lingering as a hidden key whose model keeps calling a dead
        credential.
        """

        if not isinstance(accounts, Mapping) or not accounts:
            return {
                "operation": "relay_missing_resources_dropped",
                "removed_keys": 0,
                "removed_models": 0,
                "issues": [],
            }
        resources: list[dict[str, str]] = []
        seen: set[tuple[str, str, str]] = set()
        for raw_provider in self._draft.get("providers", []):
            if not isinstance(raw_provider, Mapping):
                continue
            try:
                keys = self._provider_api_keys(raw_provider)
            except DomainError:
                continue
            for key in keys:
                source = key.get("source")
                if not isinstance(source, Mapping) or source.get("kind") != "relay":
                    continue
                account_id = str(source.get("account_id", "")).strip()
                info = accounts.get(account_id)
                if not isinstance(info, Mapping):
                    continue
                station_id = str(source.get("station_id", "")).strip()
                expected_station = str(info.get("station_id", "")).strip()
                if expected_station and station_id and station_id != expected_station:
                    continue
                resource_id = str(source.get("resource_id", "")).strip()
                if not resource_id:
                    continue
                known = {
                    str(item)
                    for item in info.get("resource_ids", [])
                    if str(item)
                } if isinstance(info.get("resource_ids"), Sequence) and not isinstance(info.get("resource_ids"), (str, bytes, bytearray)) else set()
                if resource_id in known:
                    continue
                identity = (station_id, account_id, resource_id)
                if identity in seen:
                    continue
                seen.add(identity)
                resources.append(
                    {
                        "station_id": station_id,
                        "account_id": account_id,
                        "resource_id": resource_id,
                    }
                )
        if not resources:
            return {
                "operation": "relay_missing_resources_dropped",
                "removed_keys": 0,
                "removed_models": 0,
                "issues": [],
            }
        result = self._apply_relay_dependency_policy(resources, "delete")
        summary = {
            "operation": "relay_missing_resources_dropped",
            "removed_keys": int(result.get("provider_key_count", 0)),
            "removed_models": int(result.get("deleted_models", 0)),
            "issues": list(result.get("issues", [])),
        }
        if not summary["issues"]:
            self._last_operation = {
                key: value for key, value in summary.items() if key != "issues"
            }
        return summary

    def drop_unreachable_relay_sources(
        self,
        accounts: object = (),
        stations: object = (),
    ) -> dict[str, Any]:
        """Delete the provider keys a removed relay account left behind.

        A relay key slot is a *local* pointer at one station key: the station
        owns the credential, the slot owns the copy this app materializes.  When
        the account (or its station) is deleted here, every slot that pointed at
        it is a row nothing can ever resolve again -- and the pane draws exactly
        that: a key with no account name, a 中转站关联 section with no rows, and
        a note saying the key "does not exist on the station", which is not a
        state a person can act on.

        ``stations`` is the set a relay source can still be bound to: the
        stations that hold at least one account.  A station whose last account
        was deleted is not one, even while its own row is still there -- an
        account delete removes the empty station later in the same run, and a
        provider left naming it then fails the Apply that follows.

        So the slot and the routes on it go with the account.  The station is
        never told: deleting an account is a local act, and the keys on the site
        are the site's own (the pane's own words: 删除它不会影响中转站).  A slot
        sourced from another account or another station -- or an imported
        (independent) key -- is untouched.
        """

        def _ids(value: object) -> set[str]:
            if not isinstance(value, Sequence) or isinstance(value, (str, bytes, bytearray)):
                return set()
            return {str(item).strip() for item in value if str(item).strip()}

        known_accounts = _ids(accounts)
        known_stations = _ids(stations)
        providers = self._draft.get("providers")
        if not isinstance(providers, list):
            return {"removed_keys": 0, "removed_models": 0}
        removed_keys = 0
        removed_models = 0
        changed = False
        kept: list[object] = []
        for raw_provider in providers:
            if not isinstance(raw_provider, Mapping):
                kept.append(raw_provider)
                continue
            provider = copy.deepcopy(dict(raw_provider))
            try:
                keys = self._provider_api_keys(provider)
            except DomainError:
                kept.append(raw_provider)
                continue
            doomed = {
                key["id"]
                for key in keys
                if key["source"].get("kind") == "relay"
                and (
                    str(key["source"].get("account_id", "")).strip() not in known_accounts
                    or str(key["source"].get("station_id", "")).strip() not in known_stations
                )
            }
            if not doomed:
                # A stale station binding with nothing behind it is the same
                # finding one level up: the pane would draw the station's own
                # section for a station that is not there.
                if self._relay_binding_is_gone(provider, keys, known_stations):
                    self._clear_provider_relay_binding(provider)
                    changed = True
                    # The row stays.  Deleting an account takes that account's
                    # keys and models; it does not take the provider the person
                    # made, whose name, address and custom keys are theirs.  A
                    # row left with nothing is visible and deletable on its own.
                    kept.append(provider)
                else:
                    kept.append(raw_provider)
                continue
            survivors = [key for key in keys if key["id"] not in doomed]
            models = provider.get("models")
            if isinstance(models, list):
                remaining_models = []
                dropped_rows: list[Mapping[str, Any]] = []
                for model in models:
                    if not isinstance(model, Mapping):
                        remaining_models.append(model)
                        continue
                    bound_ids = {
                        str(model.get("provider_key_id", "")).strip(),
                    }
                    if bound_ids & doomed:
                        removed_models += 1
                        dropped_rows.append(model)
                        continue
                    remaining_models.append(model)
                provider["models"] = remaining_models
                if dropped_rows:
                    self._forget_document_routes(dropped_rows)
            removed_keys += len(doomed)
            self._sync_primary_api_key(provider, survivors)
            if self._relay_binding_is_gone(provider, survivors, known_stations):
                self._clear_provider_relay_binding(provider)
            changed = True
            kept.append(provider)
        if changed:
            self._draft["providers"] = kept
            self.revision += 1
            self._last_operation = {
                "operation": "relay_sources_dropped",
                "removed_keys": removed_keys,
                "removed_models": removed_models,
            }
        return {"removed_keys": removed_keys, "removed_models": removed_models}

    def apply_relay_dependency_policy(
        self,
        resources: object,
        policy: object,
        rebind: object = None,
    ) -> dict[str, Any]:
        result = self._apply_relay_dependency_policy(resources, policy, rebind)
        if not result["issues"]:
            self.revision += 1
        return result

    def _dispatch_model(self, action: str, data: Mapping[str, Any]) -> None:
        if action in {"model_link_relay_key", "model_rebind_relay_key"}:
            self._link_or_rebind_model(data)
            return
        if action == "model_detach_relay_key":
            self._detach_model_from_relay(data)
            return
        if action in {"model_import_service_catalog", "model_import_catalog"}:
            self._import_service_catalog_models(data)
            return
        providers = self._draft["providers"]
        provider_index = self._provider_index(data)
        original = providers[provider_index]
        rate_edits: Sequence[object] = ()
        if action in {"model_patch", "patch_model"}:
            rate_edits = (self._changes(data, "model"),)
        elif action in {"model_add_many", "add_models"} and isinstance(data.get("models"), list):
            rate_edits = data["models"]
        elif action in {"model_add", "add_model"}:
            rate_edits = (data.get("model", data),)
        if any(isinstance(edit, Mapping) and edit.get("order_mode") == "relay_multiplier" for edit in rate_edits):
            if action in {"model_patch", "patch_model"}:
                self._model_index(original, data)
            self._refresh_published_rates(original)
            providers = self._draft["providers"]
            provider_index = self._provider_index(data)
            if providers[provider_index] is not original:
                raise DomainError("The provider changed while reading its published rates")
        provider = self._copy_provider_for_edit(providers[provider_index])
        models = provider.get("models")
        if not isinstance(models, list):
            models = []
            provider["models"] = models
        if action == "model_move_provider":
            destination_id = data.get("destination_provider_id")
            destination_index = self._provider_index({"provider_id": destination_id})
            if destination_index == provider_index:
                return
            model_index = self._model_index(provider, data)
            model = self._copy_model_for_edit(models.pop(model_index))
            self._forget_codex_persistent(model)
            source_provider_name = str(provider.get("name", "")).strip()
            probe_key = self._probe_model_key(model)
            destination_provider = self._copy_provider_for_edit(providers[destination_index])
            destination_models = destination_provider.get("models")
            if not isinstance(destination_models, list):
                destination_models = []
                destination_provider["models"] = destination_models
            destination_keys = self._provider_api_keys(destination_provider)
            destination_key_name = ""
            destination_provider_key_id = ""
            if isinstance(destination_keys, Sequence) and not isinstance(
                destination_keys, (str, bytes, bytearray)
            ):
                usable_keys = [item for item in destination_keys if isinstance(item, Mapping)]
                source_key_name = str(model.get("api_key_name", "")).strip()
                # A moved model keeps its route identity when the destination
                # already offers a ProviderKey with the same name: providers on
                # the same relay station commonly reuse key names (r-pro,
                # x-image, ...), and silently re-pointing the model at another
                # key would change which credential and multiplier it uses.
                chosen = next(
                    (
                        item
                        for item in usable_keys
                        if str(item.get("name", "")).strip() == source_key_name
                    ),
                    None,
                ) if source_key_name else None
                if chosen is None:
                    chosen = next(
                        (
                            item
                            for item in usable_keys
                            if str(item.get("name", "")).strip()
                        ),
                        None,
                    )
                if chosen is not None:
                    destination_key_name = str(chosen.get("name", "")).strip()
                    destination_provider_key_id = str(chosen.get("id", "")).strip()
            model.update(
                {
                    "provider": str(destination_provider.get("name", "")).strip(),
                    "api_base": "",
                    "api_key": "",
                    "api_key_name": destination_key_name,
                    "provider_key_id": destination_provider_key_id,
                    "catalog_mode": "independent",
                    "source_model_id": "",
                    "order_mode": "manual",
                    "manual_order": model.get("effective_order", model.get("order", 0)),
                }
            )
            self._normalize_model_binding(destination_provider, model)
            self._append_model_row(destination_provider, destination_models, model)
            destination_provider_name = str(destination_provider.get("name", "")).strip()
            source_probe = self._probe_overlay.get(source_provider_name, {}).pop(probe_key, None)
            if source_probe is not None:
                self._probe_overlay.setdefault(destination_provider_name, {})[probe_key] = source_probe
            providers[provider_index] = provider
            providers[destination_index] = destination_provider
            return
        if action == "model_duplicate":
            model_index = self._model_index(provider, data)
            model = self._copy_model_for_edit(models[model_index])
            used_ids: set[str] = set()
            for candidate in providers:
                if not isinstance(candidate, Mapping):
                    continue
                candidate_models = candidate.get("models", [])
                if not isinstance(candidate_models, list):
                    continue
                for item in candidate_models:
                    if isinstance(item, Mapping):
                        used_ids.add(str(item.get("deployment_id", "")).strip().lower())
            deployment_id = uuid.uuid4().hex[:8]
            while deployment_id in used_ids:
                deployment_id = uuid.uuid4().hex[:8]
            model["deployment_id"] = deployment_id
            models.insert(model_index + 1, model)
            self._model_editor_ids[id(model)] = "model-" + uuid.uuid4().hex
            providers[provider_index] = provider
            return
        if action in {"model_add", "add_model", "model_add_many", "add_models"}:
            values: list[object]
            if action in {"model_add_many", "add_models"}:
                supplied = data.get("models")
                if not isinstance(supplied, Sequence) or isinstance(supplied, (str, bytes, bytearray)):
                    raise DomainError("Models must be a list")
                values = list(supplied)
            else:
                values = [data.get("model", data.get("value", {}))]
            used_deployment_ids = {
                str(candidate.get("deployment_id", "")).strip().lower()
                for candidate_provider in providers
                if isinstance(candidate_provider, Mapping)
                for candidate in candidate_provider.get("models", [])
                if isinstance(candidate, Mapping)
                and str(candidate.get("deployment_id", "")).strip()
            }
            # One route is one (public name, upstream, credential) on its provider. The
            # picker a fetch opens lists the *catalog*, not the rows the provider
            # already carries, so picking a model that is already there appended
            # a second, identical deployment: two rows in the pane, two orders for
            # one route, and the station's multiplier applied twice.  An
            # identical entry is the row the user was looking at, not a new one,
            # so it is skipped.  Two routes that differ in any of those three
            # fields are still separate routes (the same upstream on two keys, or
            # an alias for it).
            def identity_of(candidate: Mapping[str, Any]) -> tuple[str, str, str, str]:
                return (
                    str(candidate.get("model_name", candidate.get("name", ""))).strip(),
                    str(candidate.get("litellm_model", "")).strip(),
                    str(candidate.get("provider_key_id", "")).strip(),
                    self._model_account_ref(provider, candidate),
                )

            existing_identities = {
                identity_of(item) for item in models if isinstance(item, Mapping)
            }
            added_rows = []
            for index, value in enumerate(values):
                candidate = self._new_model(provider, value, used_deployment_ids)
                identity = identity_of(candidate)
                if identity in existing_identities:
                    continue
                existing_identities.add(identity)
                self._append_model_row(provider, models, candidate)
                added_rows.append({"index": index, "id": self._editor_id(candidate, model=True)})
            auth_kind = self._provider_auth_state(provider)["kind"]
            if auth_kind != "api_key":
                # A model added to an account-backed provider inherits the
                # provider's surface, protocol, and credential slot; the
                # service-provider path does the same when it adds models.
                self._apply_auth_to_models(provider, auth_kind)
            if action in {"model_add_many", "add_models"}:
                self._last_operation = {
                    "operation": "model_add_many",
                    "added_rows": added_rows,
                }
        elif action in {"model_patch", "patch_model"}:
            index = self._model_index(provider, data)
            original_model = models[index]
            model = self._copy_model_for_edit(original_model)
            previous_upstream_model = model.get("litellm_model")
            previous_fallback_surface = str(
                model.get("upstream_url_surface", "")
            ).strip()
            changes = self._changes(data, "model")
            if {"catalog_mode", "source_model_id"}.intersection(changes):
                raise DomainError("Relay association is selected through a provider key")
            provider_key_changed = "provider_key_id" in changes
            api_key_name_changed = "api_key_name" in changes
            public_name_changed = "name" in changes or "model_name" in changes
            explicit_upstream_change = "upstream_model" in changes or "litellm_model" in changes
            if "name" in changes:
                changes["model_name"] = changes.pop("name")
            if "upstream_model" in changes:
                changes["litellm_model"] = changes.pop("upstream_model")
            if (
                public_name_changed
                and not explicit_upstream_change
                and str(changes.get("model_name") or "").strip()
                and not str(model.get("litellm_model") or "").strip()
            ):
                # Keep the draft usable when the UI commits only the public
                # name of a just-created (initially blank) model.  An
                # explicit upstream change always wins, including clearing it.
                changes["litellm_model"] = changes["model_name"]
            current_order_mode = str(model.get("order_mode", "manual")).strip() or "manual"
            next_order_mode = str(changes.get("order_mode", current_order_mode)).strip() or "manual"
            if "order" in changes and "manual_order" not in changes and next_order_mode == "manual":
                changes["manual_order"] = changes["order"]
            if next_order_mode == "relay_multiplier" and current_order_mode != "relay_multiplier":
                if "effective_order" not in changes:
                    changes["effective_order"] = None
            if "model_enabled" in changes:
                changes["enabled"] = changes["model_enabled"]
            elif "enabled" in changes:
                changes["model_enabled"] = changes["enabled"]
            if "supported_upstream_url_surfaces" in changes:
                raise DomainError(
                    "Protocol lists are unavailable; choose a protocol mode and backup protocol"
                )
            if "upstream_protocol_mode" in changes:
                mode = str(changes["upstream_protocol_mode"] or "").strip().lower()
                if mode not in {"fallback", "fixed"}:
                    raise DomainError("Protocol mode must be fallback or fixed")
                changes["upstream_protocol_mode"] = mode
            effective_mode = str(
                changes.get(
                    "upstream_protocol_mode",
                    model.get("upstream_protocol_mode", "fallback"),
                )
            ).strip().lower()
            if (
                "litellm_model" in changes
                and "upstream_url_surface" not in changes
                and effective_mode == "fallback"
                and previous_fallback_surface
                == infer_upstream_fallback_surface(previous_upstream_model)
            ):
                changes["upstream_url_surface"] = infer_upstream_fallback_surface(
                    changes["litellm_model"]
                )
            if isinstance(changes.get("litellm_extra"), Mapping):
                merged_extra = dict(model.get("litellm_extra", {})) if isinstance(model.get("litellm_extra"), Mapping) else {}
                merged_extra.update(changes["litellm_extra"])
                changes["litellm_extra"] = merged_extra
            if MODEL_CONCURRENCY_KEY in changes:
                # A route's own cap, not the public model's: the proxy counts
                # in-flight attempts per deployment.  An empty value clears the
                # declaration so the route follows the runtime's global limit
                # again, which is the only way to "inherit" once a number was
                # written.
                changes[MODEL_CONCURRENCY_KEY] = self._route_concurrency_limit(
                    changes[MODEL_CONCURRENCY_KEY]
                )
                if changes[MODEL_CONCURRENCY_KEY] is None:
                    model.pop(MODEL_CONCURRENCY_KEY, None)
                    changes.pop(MODEL_CONCURRENCY_KEY, None)
            if "note" in changes:
                # The note is the user's text, so the write normalizes nothing
                # but its shape: a string is kept byte for byte (leading and
                # trailing whitespace included, because the field is the only
                # copy of what they wrote), and an emptied one clears the key
                # instead of storing a blank line on every route.  The draft
                # carries the text under ``note`` (the name the pane and the
                # read-back both use); the dumper is what files it under the
                # stored ``model_info`` key.
                changes["note"] = self._route_note(changes["note"])
                if not changes["note"]:
                    model.pop("note", None)
                    changes.pop("note", None)
            # A route declares no Codex window of its own.  The number is the
            # public model's, written once for the whole group by
            # ``public.model_patch``, so a per-route write is refused instead of
            # quietly making one route of a group disagree with the others.
            if PUBLIC_MODEL_CONTEXT_KEY in changes:
                raise DomainError(
                    "The Codex context window is set on the public model, not on one route"
                )
            model.update(changes)
            if api_key_name_changed and not provider_key_changed:
                selected_name = str(changes.get("api_key_name", "")).strip()
                matching_key = next(
                    (
                        item
                        for item in self._provider_api_keys(provider)
                        if item["name"] == selected_name
                    ),
                    None,
                )
                # A typed key label can be staged before its credential slot
                # is created/configured.  It is intentionally independent:
                # only a verified stable provider_key_id can select a relay
                # source.
                model["provider_key_id"] = matching_key["id"] if matching_key else ""
            if provider_key_changed:
                selected_id = str(changes.get("provider_key_id", "")).strip()
                matching_key = next(
                    (
                        item
                        for item in self._provider_api_keys(provider)
                        if item["id"] == selected_id
                    ),
                    None,
                )
                if selected_id and matching_key is None:
                    raise DomainError("The selected provider key is unavailable")
                model["api_key_name"] = matching_key["name"] if matching_key is not None else ""
            selected_key = self._model_provider_key(provider, model)
            selected_relay_key = (
                selected_key is not None
                and isinstance(selected_key.get("source"), Mapping)
                and selected_key["source"].get("kind") == "relay"
            )
            if (provider_key_changed or api_key_name_changed) and not selected_relay_key:
                # Moving off a relay ProviderKey must leave no model-local
                # relay state behind.  Preserve the user's manual order.
                if str(model.get("order_mode", "manual")).strip() == "relay_multiplier":
                    manual_order = self._order_value(
                        model.get("manual_order", model.get("order", 0)),
                        label="Manual route order",
                    )
                    model.update(
                        {
                            "order_mode": "manual",
                            "manual_order": manual_order,
                            "effective_order": manual_order,
                            "order": manual_order,
                        }
                    )
                model["source_model_id"] = ""
            if "litellm_model" in changes:
                model["litellm_model"] = self._canonical_upstream_model(
                    model["litellm_model"], model, provider
                )
            if "upstream_url_surface" in changes:
                model["litellm_model"] = self._canonical_upstream_model(
                    model.get("litellm_model"), model, provider
                )
            route_edited = bool(self._PROBE_INPUT_KEYS.intersection(changes))
            if route_edited:
                # A result measured on the old address, model, protocol, or key
                # is not evidence for the route the user just made.
                self._forget_probe_result(provider, model)
            self._normalize_model_binding(provider, model)
            if route_edited and "model_info_extra" not in changes and (
                display_upstream_model(previous_upstream_model) != display_upstream_model(model.get("litellm_model"))
                or self._model_api_base(provider, original_model) != self._model_api_base(provider, model)
                or self._model_provider_key(provider, original_model) != self._model_provider_key(provider, model)
                or self._model_account_ref(provider, original_model) != self._model_account_ref(provider, model)
                or original_model.get("api_key") != model.get("api_key")
            ):
                self._forget_codex_persistent(model)
            models[index] = model
        elif action in {
            "model_delete",
            "delete_model",
            "model_delete_many",
            "delete_models",
            "model_discard_added",
        }:
            if action == "model_discard_added":
                selected = data.get("model_ids")
                if not isinstance(selected, list) or any(not isinstance(value, str) for value in selected):
                    raise DomainError("Models must be a list")
                model_ids = set(selected)
                # Another window may already have applied these rows.
                saved = {
                    str(model.get("deployment_id", "")).strip().lower()
                    for entry in self._raw["providers"]
                    if isinstance(entry, Mapping)
                    for model in entry.get("models", [])
                    if isinstance(model, Mapping)
                }
                indices = [
                    index for index, model in enumerate(models)
                    if isinstance(model, Mapping)
                    and self._editor_id(model, model=True) in model_ids
                    and str(model.get("deployment_id", "")).strip().lower() not in saved
                ]
            elif action in {"model_delete_many", "delete_models"}:
                selected = data.get("model_ids")
                if (
                    not isinstance(selected, Sequence)
                    or isinstance(selected, (str, bytes, bytearray))
                    or not selected
                    or any(not isinstance(value, str) or not value.strip() for value in selected)
                ):
                    raise DomainError("Models must be a list")
                selected_ids = [value.strip() for value in selected]
                indices = []
                for model_id in selected_ids:
                    index = self._model_index(provider, {"model_id": model_id})
                    if index not in indices:
                        indices.append(index)
                self._last_operation = {
                    "operation": "model_delete_many",
                    "deleted_models": len(indices),
                }
            else:
                indices = [self._model_index(provider, data)]
            for index in sorted(indices, reverse=True):
                removed = models.pop(index)
                if not isinstance(removed, Mapping):
                    continue
                provider_name = str(provider.get("name", "")).strip()
                self._probe_overlay.get(provider_name, {}).pop(self._probe_model_key(removed), None)
        elif action in {"model_move", "move_model"}:
            source = data.get("from", data.get("source"))
            if type(source) is not int:
                source = self._model_index(provider, data)
            _move(models, source, _direction_destination(source, len(models), data), "model")
        else:
            raise DomainError("The requested model action is unavailable")
        providers[provider_index] = provider

    @staticmethod
    def _route_move_orders(orders: list[int | float], follows: list[bool], index: int) -> dict[int, int | float]:
        """Insert between fixed neighbours. Split ties on the cheaper side only."""
        size = len(orders)
        others = orders[:index] + orders[index + 1:]
        if any(a > b for a, b in zip(others, others[1:])):
            raise DomainError("The route order changed; refresh and try again")
        candidates = []
        for direction in (-1, 1):
            start = end = index
            while True:
                count = end - start + 1
                low = Decimal(str(orders[start - 1])) if start else None
                high = Decimal(str(orders[end + 1])) if end + 1 < size else None
                if low is None:
                    high = high if high is not None else Decimal(count)
                    low = Decimal(0) if high > 0 else high - count - 1
                if high is None:
                    high = low + count + 1
                values = [float(low + (high - low) * i / (count + 1)) for i in range(1, count + 1)]
                bounds = [float(low), *values, float(high)]
                if all(a < b for a, b in zip(bounds, bounds[1:])):
                    if count == 1:
                        return {index: values[0]}
                    candidates.append((sum(follows[start:end + 1]), count, start, values))
                    break
                if direction < 0 and start:
                    start -= 1
                elif direction > 0 and end + 1 < size:
                    end += 1
                else:
                    break
        if not candidates:
            raise DomainError("The route order is invalid")
        _, _, first, values = min(candidates)
        return dict(enumerate(values, first))

    def _reorder_route_group(self, data: Mapping[str, Any]) -> None:
        """Rewrite one public-model route group's orders across providers."""

        public_model = str(data.get("public_model", "")).strip()
        route_ids = data.get("route_ids")
        moved = data.get("moved_id")
        renumber = data.get("renumber") is True
        detach = data.get("detach_multipliers") is True
        if not public_model or not isinstance(route_ids, list) or not route_ids:
            raise DomainError("The route order is invalid")
        requested = [str(value).strip() for value in route_ids]
        if any(not value for value in requested) or len(set(requested)) != len(requested):
            raise DomainError("The route order is invalid")
        matched: dict[str, tuple[int, int]] = {}
        members: dict[tuple[int, int], Mapping[str, Any]] = {}
        for provider_index, provider in enumerate(self._draft["providers"]):
            if not isinstance(provider, Mapping):
                continue
            models = provider.get("models", [])
            if not isinstance(models, list):
                continue
            for model_index, model in enumerate(models):
                if not isinstance(model, Mapping):
                    continue
                model_name = str(model.get("model_name", "")).strip()
                # A route answers to both identities the pane can hold: the
                # deployment id the file persists and the editor id the snapshot
                # carries (the routes table sends the editor id).  One route is
                # one row either way, so both names map to the same position.
                identities = [
                    value
                    for value in (
                        str(model.get("deployment_id", "")).strip(),
                        self._editor_id(model, model=True),
                    )
                    if value
                ]
                # The group is the name itself: an import stated the one
                # spelling its routes carry, and a route that states another
                # case serves another group.
                if not identities or public_name_key(model_name) != public_name_key(public_model):
                    continue
                members[provider_index, model_index] = model
                for route_id in identities:
                    matched[route_id] = (provider_index, model_index)
        # The request must name this group's routes exactly once each: a row the
        # pane added, removed, or renamed since its snapshot is a stale order.
        if (
            len(requested) != len(members)
            or any(route_id not in matched for route_id in requested)
            or len({matched[route_id] for route_id in requested}) != len(members)
        ):
            raise DomainError("The route order changed; refresh and try again")
        rows = [members[matched[key]] for key in requested]
        follows = [row.get("order_mode") == "relay_multiplier" for row in rows]
        if moved is not None:
            if moved not in requested or renumber or detach:
                raise DomainError("The route order is invalid")
            orders = [self._order_value(row.get("effective_order") if row.get("effective_order") is not None else row.get("order", 0)) for row in rows]
            updates = self._route_move_orders(orders, follows, requested.index(moved))
        elif any(follows) and not (renumber and detach):
            raise DomainError("Routes that follow a relay multiplier cannot be manually reordered")
        elif renumber:
            updates = {i: IMPORTED_MODEL_ORDER + i for i in range(len(rows))}
        else:
            updates = dict(enumerate(sorted(self._order_value(row.get("manual_order", row.get("order", 0))) for row in rows)))
        changed_providers: dict[int, dict[str, Any]] = {}
        for index, value in updates.items():
            order = self._order_value(value)
            provider_index, model_index = matched[requested[index]]
            provider = changed_providers.get(provider_index)
            if provider is None:
                provider = self._copy_provider_for_edit(self._draft["providers"][provider_index])
                changed_providers[provider_index] = provider
            models = provider.get("models", [])
            if not isinstance(models, list):
                raise DomainError("The selected model is unavailable")
            model = self._copy_model_for_edit(models[model_index])
            model["order_mode"] = "manual"
            model["order"] = order
            model["manual_order"] = order
            model["effective_order"] = order
            models[model_index] = model
        for provider_index, provider in changed_providers.items():
            self._draft["providers"][provider_index] = provider

    @staticmethod
    def _route_note(value: object) -> str:
        """One route's user note, as text, with its own words kept.

        The field is the only copy of what the user wrote, so nothing here
        trims, wraps or rewrites it: an empty answer clears the key, and a
        non-text answer is refused rather than stringified, because a note that
        came back reworded would be this writer editing the user's writing.  The
        ceiling is refused instead of truncated for the same reason.
        """

        if value is None:
            return ""
        if not isinstance(value, str):
            raise DomainError("Route note must be text")
        if not value.strip():
            return ""
        if len(value) > MODEL_NOTE_MAX_CHARS:
            raise DomainError(
                f"Route note must be at most {MODEL_NOTE_MAX_CHARS} characters"
            )
        return value

    @staticmethod
    def _route_concurrency_limit(value: object) -> int | None:
        """One route's concurrency cap, with ``None`` meaning "inherit".

        ``0`` is deliberately a value: it states that this route is not capped,
        which is a different choice from following a global default the user may
        later set.  The upper bound exists so a typo cannot write a number no
        pool could ever reach.
        """

        if value is None or isinstance(value, bool):
            return None
        text = str(value).strip()
        if text in {"", "inherit"}:
            return None
        parsed = _int_or_none(text)
        if parsed is None or parsed < 0 or parsed > MODEL_CONCURRENCY_MAX:
            raise DomainError(
                f"Route concurrency must be a whole number from 0 to {MODEL_CONCURRENCY_MAX}"
            )
        return parsed

    @staticmethod
    def _public_model_limit(value: object, *, label: str) -> int | None:
        """Normalize one public-model limit; None (or empty/zero) clears it."""

        if value is None or value is False:
            return None
        if value is True:
            raise DomainError(f"{label} must be a positive integer")
        if str(value).strip() in {"", "0"}:
            return None
        limit = _positive_int(value)
        if limit is None:
            raise DomainError(f"{label} must be a positive integer")
        return limit

    def _delete_public_model(self, data: Mapping[str, Any]) -> None:
        """Remove every route serving one public model, as one staged action.

        A public model is a group of routes, so deleting the name means deleting
        the routes that serve it wherever they live — across providers, and
        including the parked ones in the companion file.  One action keeps that
        atomic: the pane applies once, and a name that no longer has any route
        stops being served (the dumper drops it from ``public_model_groups``).
        Remote station keys are never touched here: the app removes what it owns.
        """

        public_model = str(data.get("public_model", data.get("name", ""))).strip()
        if not public_model:
            raise DomainError("The selected public model is unavailable")
        providers = self._draft.get("providers")
        if not isinstance(providers, list):
            raise DomainError("Provider/model configuration is invalid")
        deleted = 0
        for provider_index, provider in enumerate(providers):
            if not isinstance(provider, Mapping):
                continue
            models = provider.get("models")
            if not isinstance(models, list):
                continue
            if not any(
                isinstance(model, Mapping)
                and public_name_key(model.get("model_name", "")) == public_name_key(public_model)
                for model in models
            ):
                continue
            provider_copy = self._copy_provider_for_edit(provider)
            copied_models = provider_copy.get("models")
            if not isinstance(copied_models, list):
                continue
            kept: list[Any] = []
            provider_name = str(provider_copy.get("name", "")).strip()
            for model in copied_models:
                if isinstance(model, Mapping) and public_name_key(
                    model.get("model_name", "")
                ) == public_name_key(public_model):
                    # A result measured on a route that no longer exists is not
                    # evidence for anything, so its probe result goes with it.
                    self._probe_overlay.get(provider_name, {}).pop(
                        self._probe_model_key(model), None
                    )
                    deleted += 1
                    continue
                kept.append(model)
            provider_copy["models"] = kept
            providers[provider_index] = provider_copy
        if deleted == 0:
            raise DomainError("The selected public model is unavailable")
        self._last_operation = {
            "operation": "public_model_delete",
            "public_model": public_model,
            "deleted_models": deleted,
        }

    def _patch_public_model(self, data: Mapping[str, Any]) -> None:
        """Rename one public model or set the limits every route shares.

        A public model is the client-facing name several routes share, not a
        record of its own: a rename writes the new ``model_name`` on every
        route, and the context window is written to each route's ``model_info``
        so the managed catalog and the proxy's model metadata read the same
        number.  One staged action keeps the group consistent
        instead of leaving the pane to patch its routes one by one.

        Stating a name the document already serves **merges** the two groups:
        the renamed routes join the group that name already had, which is what
        the pane shows after the write.  Refusing it left a route that an
        import filed under its channel spelling (``name (cursor)``) unable to
        join its own public model at all, and the only other way to do it —
        deleting and re-creating the routes — costs every route its order,
        credentials, and probe history.  A name is the group, so the merged
        table names it once; the fallback tables restate both spellings to it,
        and their target lists are joined rather than one list replacing the
        other.
        """

        public_model = str(
            data.get("public_model", data.get("model_name", data.get("name", "")))
        ).strip()
        if not public_model:
            raise DomainError("A public model is required")
        changes = self._changes(data, "public_model")
        if "name" in changes and "model_name" not in changes:
            changes["model_name"] = changes.pop("name")
        unsupported = set(changes).difference(
            {"model_name", PUBLIC_MODEL_CONTEXT_KEY}
        )
        if unsupported:
            raise DomainError("The public model change is unavailable")
        next_name = public_model
        if "model_name" in changes:
            next_name = str(changes["model_name"]).strip()
            if not next_name:
                raise DomainError("The public model needs a name")
        limits: dict[str, int | None] = {}
        for limit_key, limit_label in (
            (PUBLIC_MODEL_CONTEXT_KEY, "Context window"),
        ):
            if limit_key in changes:
                limits[limit_key] = self._public_model_limit(
                    changes[limit_key], label=limit_label
                )

        matched: list[tuple[int, int]] = []
        for provider_index, provider in enumerate(self._draft["providers"]):
            if not isinstance(provider, Mapping):
                continue
            models = provider.get("models", [])
            if not isinstance(models, list):
                continue
            for model_index, model in enumerate(models):
                if isinstance(model, Mapping) and public_name_key(
                    model.get("model_name", "")
                ) == public_name_key(public_model):
                    matched.append((provider_index, model_index))
        if not matched:
            raise DomainError("The selected public model is unavailable")
        # A name the document already serves is where these routes belong, not
        # a name another group owns: the write merges them into that group and
        # the pane draws one public model afterwards.  The one rule that stays
        # is spelling: the name is the identity, so a differently-cased name is
        # another group unless the user states that case deliberately.

        changed_providers: dict[int, dict[str, Any]] = {}
        for provider_index, model_index in matched:
            provider = changed_providers.get(provider_index)
            if provider is None:
                provider = self._copy_provider_for_edit(
                    self._draft["providers"][provider_index]
                )
                changed_providers[provider_index] = provider
            models = provider.get("models", [])
            if not isinstance(models, list) or model_index >= len(models):
                raise DomainError("The selected public model is unavailable")
            model = self._copy_model_for_edit(models[model_index])
            model["model_name"] = next_name
            if next_name != public_model:
                # The route key is the route's own name in the trace and in the
                # log's route column; a rename that left it behind labelled the
                # row with a group nothing serves any more.
                route_key = str(model.get("route_key", "")).strip()
                if route_key:
                    model["route_key"] = _route_key_renamed(route_key, next_name)
            for limit_key, limit in limits.items():
                if limit is None:
                    model.pop(limit_key, None)
                else:
                    model[limit_key] = limit
            models[model_index] = model
        for provider_index, provider in changed_providers.items():
            self._draft["providers"][provider_index] = provider

    def dispatch(self, action: str, payload: object | None = None) -> dict[str, Any]:
        name = _action_name(action)
        data = _mapping(payload or {})
        if name in {"provider_delete", "delete_provider", "service_provider_delete", "service_delete_provider"}:
            summary, _ = self.stage_provider_delete(data, service_provider=name in {"service_provider_delete", "service_delete_provider"})
            return {**self.snapshot(), "operation_summary": dict(summary)}
        auth_status_draft_before = (
            copy.deepcopy(self._draft)
            if name in {"provider_auth_status", "service_provider_auth_status"}
            else None
        )
        # What a window is shown right now, captured before the action runs.
        # A login action records the state it leaves behind, and comparing that
        # against a baseline the action had itself refreshed made a poll that
        # changed nothing look like news and a fresh sign-in look like nothing.
        auth_drawn_before = copy.deepcopy(self._auth_observation)
        if name in {"set_raw", "setraw"}:
            self._set_raw(data)
        elif name in {"providers_import_selected", "provider_import_selected", "import_selected"}:
            self._import_selected(data)
        elif name in {"providers_import_codex_current", "provider_import_codex_current", "import_codex_current"}:
            self._import_codex_current()
        elif name in {"providers_import_claude_current", "provider_import_claude_current", "import_claude_current"}:
            self._import_claude_current()
        elif name in {"providers_fetch_models", "provider_fetch_models", "fetch_models"}:
            self._fetch_models(data)
        elif name in {"relay_import", "providers_relay_import"}:
            self._last_operation = self._stage_relay_import(
                data.get("sources"),
                import_mode=data.get("import_mode", "linked"),
            )
        elif name == "provider_import_relay_key":
            self._last_operation = self._stage_provider_relay_key_import(data)
        elif name == "model_select_relay_resource":
            self._last_operation = self._select_model_relay_resource(data)
        elif name in {"set", "replace"}:
            if "document" in data or any(key in data for key in ("config", "config_text", "raw_yaml", "text")):
                self._set_raw(data)
            else:
                self._replace_draft(data.get("providers", data), data.get("document"))
        elif name in {"reset", "cancel", "reload", "restore_defaults"}:
            provider_bindings, model_bindings = self._editor_id_bindings()
            self._draft = copy.deepcopy(self._raw)
            self._validation_cache = None
            self._render_snapshot = None
            self._restore_editor_id_bindings(provider_bindings, model_bindings)
            self._probe_overlay.clear()
            # A discarded draft takes the wizard keys staged for it: nothing
            # is reserved for a provider that will never be created.
            self._pending_provider_keys.clear()
            # ...and it takes the relay-binding marks that described it.  Those
            # marks name the key or route a failed write refused, and a
            # discarded draft has no such write left to explain: keeping them
            # painted rows brown for a refusal the user had already abandoned,
            # with no message anywhere saying why.
            self._binding_issues = []
        elif name in {"routes_reorder_group", "route_reorder_group"}:
            self._reorder_route_group(data)
        elif name in {"public_model_patch", "public_models_patch"}:
            self._patch_public_model(data)
        elif name in {"public_model_delete", "public_models_delete", "delete_public_model"}:
            self._delete_public_model(data)
        elif name in {"workbuddy_status", "workbuddy_models", "workbuddy_login"}:
            self._workbuddy_operation(name, data)
        elif name in {"our_free_model_status", "our_free_model_models"}:
            self._our_free_model_operation(name, data)
        elif name in {"provider_auth_start", "provider_auth_cancel", "provider_auth_logout", "provider_auth_status"}:
            self._provider_auth_operation(name, data)
        elif name.startswith("service_provider_") or name in {
            "service_add_provider",
            "service_patch_provider",
            "service_activate_provider",
        }:
            self._dispatch_service_provider(name, data)
        elif name in {"relay_dependency_policy", "relay_apply_dependency_policy"}:
            self._last_operation = self._apply_relay_dependency_policy(
                data.get("resources", data.get("source", data)),
                data.get("policy"),
                data.get("rebind"),
            )
            if self._last_operation["issues"]:
                raise DomainError("Relay dependency policy could not be applied")
        elif name.startswith("provider_") or name in {"add_provider", "patch_provider", "move_provider", "clear_provider_key"}:
            self._dispatch_provider(name, data)
        elif name.startswith("model_") or name in {"add_model", "patch_model", "delete_model", "move_model"}:
            self._dispatch_model(name, data)
        else:
            raise DomainError("The requested provider/model action is unavailable")
        if auth_status_draft_before is None or self._draft != auth_status_draft_before:
            self.revision += 1
        if name in _ACCOUNT_OBSERVATION_ACTIONS:
            # Every action that answers the account question can move a row, not
            # only the OpenAI status poll: 重新登录 itself is what turns 登录已过期
            # into 正在等待登录, and a WorkBuddy read is the only thing that
            # ever learns whether the desktop app is signed in.  The marker
            # starts from this action's own answer, so a mark left by an earlier
            # one can never make an unchanged read look like news.
            self._auth_observation_changed = False
            self._record_auth_observation(data, drawn=auth_drawn_before)
        result = self.snapshot()
        if hasattr(self, "_last_operation"):
            result["operation_summary"] = copy.deepcopy(self._last_operation)
        return result

    def auth_observation(self) -> dict[str, Any]:
        """What the last credential read observed, as one comparable value.

        A login observation stages nothing: the account a person signs into,
        the state it reports, and the device code it is waiting on all live
        outside the settings draft.  The memoized projection that carries them
        is a function of the shared revision, so Core asks this instead to
        learn whether a read *moved something a window draws* — and advances
        the revision only when it did.  Without it the projection froze at
        whatever an earlier read had observed: 重新登录 issued a device code,
        Core's own status answered ``authorizing``, and the pane kept reading
        the aged-out row, so it never followed the sign-in it had started.

        The value is secret-free by construction: it holds the account rows a
        snapshot already publishes.
        """

        return copy.deepcopy(self._current_auth_observation())

    def _current_auth_observation(self) -> dict[str, Any]:
        """The account rows as a window draws them, keyed by provider.

        Only the facts a snapshot uses to draw the row -- its state, each
        account's state, and the account facts a managed lane's read last
        observed -- because that is what this value is compared against.
        Reading the whole account record here made every read look like a
        change: the baseline recorded by ``snapshot`` keeps just these, and
        comparing a narrow record to a wide one marked every poll as news.

        A managed lane (WorkBuddy) belongs here for the same reason
        OpenAI's accounts do: its row's ``auth_status`` is the only thing the
        model pane reads before it offers 获取模型, and the read that learns it
        stages no draft.  Leaving it out meant the projection memoized on the
        shared revision kept answering the state from before the read forever --
        the pane showed the account and its credit from the read's own reply
        while 获取模型 stayed hidden, until an unrelated edit moved the revision.
        """

        observed: dict[str, Any] = {}
        providers = self._draft.get("providers")
        if not isinstance(providers, list):
            return observed
        for provider in providers:
            if not isinstance(provider, Mapping):
                continue
            auth = self._provider_auth_state(provider)
            if auth.get("kind") == "openai_login":
                observed[self._editor_id(provider)] = {
                    "status": self._provider_auth_status(provider, auth),
                    "accounts": [
                        {"ref": account["ref"], "status": account["status"]}
                        for account in self._provider_account_states(provider, auth)
                    ],
                }
                continue
            if self._managed_account_module(auth) is None:
                continue
            observed[self._editor_id(provider)] = {
                "status": self._provider_auth_status(provider, auth),
                "observed": self._managed_observation_facts(auth),
            }
        return observed

    def _record_auth_observation(
        self, data: Mapping[str, Any], *, drawn: Mapping[str, Any] | None = None
    ) -> None:
        """Remember the login rows a status read just answered for.

        A read that observes the same rows Core already published is not a
        change: the pane's own poll runs once a second, and advancing the
        shared revision for every tick would re-announce the whole projection
        to every window and make the pane's debounced Apply see edits it never
        made.
        """

        # Compared against what the projection last drew, which is the only
        # thing a window is shown.  A read that agrees with it has nothing to
        # publish -- the pane asks once a second, and a poll that keeps
        # answering the same 登录已过期 is not news -- while a read that disagrees
        # with it does, even the first time it runs: 重新登录 is exactly that
        # case, and skipping it left the window showing a device-code wait the
        # pane could never see.
        current = self._current_auth_observation()
        self._auth_last_observed = current
        baseline = self._auth_observation if drawn is None else drawn
        if current == baseline:
            return
        self._auth_observation = current
        self._auth_observation_changed = True

    def take_auth_observation_change(self) -> bool:
        """Consume whether the last read changed a row a window draws."""

        changed = getattr(self, "_auth_observation_changed", False)
        self._auth_observation_changed = False
        return bool(changed)

    def secret_present(self, field: str, target: str | None = None) -> bool:
        if field == "import_link" and target is None:
            return False
        if field != "api_key" or not isinstance(target, str):
            raise DomainError("The requested secret field is unavailable")
        pending = self._pending_secret_target(target)
        if pending is not None:
            return self._pending_provider_credential(pending[0], pending[1]) is not None
        index, key_name = self._secret_target(target)
        provider = self._draft["providers"][index]
        if not isinstance(provider, Mapping):
            return False
        keys = self._provider_api_keys(provider)
        if key_name is None:
            if keys:
                value = keys[0].get("value", "")
                return isinstance(value, str) and bool(value.strip())
            direct = provider.get("api_key", "")
            return isinstance(direct, str) and bool(direct.strip())
        key = keys[self._api_key_index(keys, key_name)]
        value = key.get("value", "")
        return isinstance(value, str) and bool(value.strip())

    def trusted_secret_value(self, field: str, target: str | None = None) -> str:
        """Return the selected staged provider key for the native read lease.

        This method has no public caller: snapshots and regular provider
        actions continue to expose only configured/presence metadata.
        """

        if field != "api_key" or not isinstance(target, str):
            raise DomainError("The requested secret field is unavailable")
        pending = self._pending_secret_target(target)
        if pending is not None:
            return self._pending_provider_credential(pending[0], pending[1]) or ""
        index, key_name = self._secret_target(target)
        provider = self._draft["providers"][index]
        if not isinstance(provider, Mapping):
            raise DomainError("The selected provider is unavailable")
        keys = self._provider_api_keys(provider)
        if key_name is None:
            value = keys[0].get("value", "") if keys else provider.get("api_key", "")
        else:
            value = keys[self._api_key_index(keys, key_name)].get("value", "")
        if not isinstance(value, str):
            raise DomainError("The requested secret field is unavailable")
        return value

    def stage_secret(self, field: str, target: str | None, value: str) -> None:
        if field == "import_link" and target is None:
            if not value:
                raise DomainError("The provider import link is unavailable")
            self._import_link(value)
            self.revision += 1
            return
        if field != "api_key" or not isinstance(target, str):
            raise DomainError("The requested secret field is unavailable")
        pending = self._pending_secret_target(target)
        if pending is not None:
            self._stage_pending_provider_key(pending[0], pending[1], value)
            self.revision += 1
            return
        index, key_name = self._secret_target(target)
        self._stage_provider_secret(index, key_name, value)
        self.revision += 1

    def _validate(
        self,
        *,
        allow_unmaterialized_relay_keys: bool = False,
    ) -> dict[str, Any]:
        """Validate the staged draft, reusing the answer for the same draft.

        Validation serializes the complete draft to YAML and parses it back, so
        one committed toggle used to pay for it twice: Core validates every
        domain before any Apply writes, and the provider domain validates again
        inside its own ``apply``.  The draft is the whole input, so the answer is
        memoized on a digest of both inputs and dropped whenever the draft object
        is replaced (stage, reload, restore, cancel) -- a stale answer can never
        describe a document the domain no longer holds.
        """

        cache = getattr(self, "_validation_cache", None)
        # The flag is part of the question: a draft with unmaterialized relay
        # keys is valid under the preflight contract and invalid under the
        # strict one, so one answer may never stand for both.
        key = f"{int(allow_unmaterialized_relay_keys)}:{self._draft_digest()}"
        if cache is not None and cache[0] == key:
            return copy.deepcopy(cache[1])
        result = self._validate_uncached(allow_unmaterialized_relay_keys=allow_unmaterialized_relay_keys)
        self._validation_cache = (key, copy.deepcopy(result))
        return result

    def _draft_digest(self) -> str:
        """An identity for the staged draft, cheap enough for every read.

        The digest is only compared, never published, so a plain content hash of
        the JSON form is exactly right: the draft holds nothing that cannot be
        encoded, and two drafts that encode identically validate identically.
        """

        try:
            encoded = json.dumps(
                self._draft,
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
                default=str,
            )
        except (TypeError, ValueError):
            # An unencodable draft is not a cacheable one; a unique key makes
            # this read recompute instead of answering from another draft.
            return f"unhashable:{id(self._draft)}"
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()

    def _validate_uncached(
        self,
        *,
        allow_unmaterialized_relay_keys: bool = False,
    ) -> dict[str, Any]:
        from ...config import api as config_api

        document = self._draft.get("document")
        providers = self._draft.get("providers")
        if isinstance(providers, list):
            key_issues: list[dict[str, Any]] = []
            for provider in providers:
                if not isinstance(provider, Mapping):
                    continue
                try:
                    keys = self._provider_api_keys(provider)
                except DomainError:
                    return {"valid": False, "errors": ["Provider API keys are invalid"]}
                models = provider.get("models", [])
                required_key_ids: set[str] = set()
                # Unbound routes do not start requiring a credential merely
                # because the user pressed + to start editing their first key.
                if isinstance(models, list):
                    for model in models:
                        if not isinstance(model, Mapping) or not _model_is_live(provider, model):
                            continue
                        if not (model.get("provider_key_id") or model.get("api_key_name")):
                            continue
                        key = _key_for_model(keys, model)
                        if key is not None:
                            required_key_ids.add(key["id"])
                for index, key in enumerate(keys):
                    key_id = str(key.get("id", "")).strip()
                    # Always skip relay keys - they get their values dynamically from the
                    # relay station during Apply/materialization, not from static config.
                    if (
                        isinstance(key.get("source"), Mapping)
                        and key["source"].get("kind") == "relay"
                    ):
                        continue
                    if key_id not in required_key_ids:
                        continue
                    name = key.get("name")
                    if not isinstance(name, str) or not name.strip():
                        continue
                    if isinstance(key.get("value"), str) and key["value"].strip():
                        continue
                    key_issues.append(
                        {
                            "path": "providers_models.{}.api_keys[{}]".format(
                                _provider_issue_label(provider), index + 1
                            ),
                            "code": "api_key_value_required",
                            "message": "Every API key needs a value",
                            "severity": "error",
                        }
                    )
            if key_issues:
                return {"valid": False, "issues": key_issues}
        candidate_providers = copy.deepcopy(providers)
        if allow_unmaterialized_relay_keys and isinstance(candidate_providers, list):
            for provider in candidate_providers:
                if not isinstance(provider, dict):
                    continue
                keys = self._provider_api_keys(provider)
                changed = False
                for key in keys:
                    if (
                        key["source"].get("kind") == "relay"
                        and not str(key.get("value", "")).strip()
                    ):
                        key["value"] = "os.environ/YOUNG_ROUTER_RELAY_PREFLIGHT_PLACEHOLDER"
                        changed = True
                if changed:
                    self._sync_primary_api_key(provider, keys)
                relay_key_ids = {
                    key["id"]
                    for key in self._provider_api_keys(provider)
                    if key["source"].get("kind") == "relay"
                }
                models = provider.get("models", [])
                if isinstance(models, list):
                    for model in models:
                        if not isinstance(model, dict):
                            continue
                        if (
                            str(model.get("provider_key_id", "")).strip()
                            not in relay_key_ids
                            or str(model.get("order_mode", "manual")).strip()
                            != "relay_multiplier"
                            or model.get("effective_order") not in (None, "")
                        ):
                            continue
                        # Before Apply the multiplier has not been fetched
                        # yet. Validate the rest of this staged draft using a
                        # local candidate only; materialization remains the
                        # strict gate that writes the real effective order.
                        model["effective_order"] = self._order_value(
                            model.get("manual_order", 0),
                            label="Manual route order",
                        )
                        model["order"] = model["effective_order"]
        entry_issues = self._entry_issues(candidate_providers)
        if entry_issues:
            return {"valid": False, "issues": entry_issues}
        try:
            source = _mapping(document, "document")
            if not isinstance(source.get("config"), str):
                raise DomainError("Provider/model configuration is invalid")
            # ``probe`` renders and validates the whole candidate in memory.
            # This used to write the current document into a scratch directory
            # and save the candidate over it, only to throw both away: the
            # scratch files were never read, and the Apply that followed
            # rendered the identical text a second time.
            self._render_snapshot = config_api.save_config(
                candidate_providers,
                self.config_path,
                document=source,
                probe=True,
            ).get("document")
        except DomainError:
            raise
        except ValueError as error:
            # ``young_router.config.dump`` names the first unusable entry
            # ("Model #3 is enabled but has no model_name").  Keep that detail
            # instead of replacing it with an opaque failure.
            detail = safe_error_message(str(error)) or "Provider/model configuration is invalid"
            return {"valid": False, "issues": [{"path": "", "code": "invalid_settings", "message": detail, "severity": "error"}]}
        except Exception:
            return {"valid": False, "errors": ["Provider/model configuration is invalid"]}
        return {"valid": True, "errors": []}

    def _entry_issues(self, providers: object) -> list[dict[str, Any]]:
        """Report every staged model that cannot produce a route entry.

        The config dumper reports the first unusable entry by its position inside
        its provider ("Model #3 is enabled but has no model_name"), which does not
        tell the pane which provider row to open.  Report each offending model with
        its provider label and position so the shared pane can point at the row
        instead of only reporting that the draft is invalid.
        """

        issues: list[dict[str, Any]] = []
        if not isinstance(providers, list):
            return issues
        for provider in providers:
            if not isinstance(provider, Mapping):
                continue
            models = provider.get("models")
            if not isinstance(models, list):
                continue
            provider_enabled = bool(provider.get("enabled", True))
            try:
                provider_keys = self._provider_api_keys(provider)
            except DomainError:
                provider_keys = []
            for index, model in enumerate(models):
                if not isinstance(model, Mapping):
                    continue
                model_enabled = bool(
                    model.get("model_enabled", model.get("enabled", True))
                )
                if not (provider_enabled and model_enabled):
                    continue
                location = "providers_models.{}.models[{}]".format(
                    _provider_issue_label(provider),
                    index + 1,
                )
                if not str(model.get("model_name") or model.get("name") or "").strip():
                    issues.append(
                        {
                            "path": location,
                            "code": "model_name_required",
                            "message": "Model needs a public model name",
                            "severity": "error",
                        }
                    )
                elif not str(
                    model.get("litellm_model") or model.get("upstream_model") or ""
                ).strip():
                    issues.append(
                        {
                            "path": location,
                            "code": "model_upstream_required",
                            "message": "Model needs an upstream model",
                            "severity": "error",
                        }
                    )
                elif (
                    str(model.get("provider_key_id", "")).strip()
                    or str(model.get("api_key_name", "")).strip()
                ) and _key_for_model(provider_keys, model) is None:
                    # The route names a key this provider does not carry (a key
                    # deleted in another window, a slot a stale fetch named).
                    # The write refuses it rather than answering with another
                    # slot's credential, so the row states which key is missing
                    # instead of the pane failing as a whole.
                    #
                    # The name and id travel with the issue: a sentence that
                    # says only "the selected key is unavailable" beside a
                    # position inside the provider leaves the reader with nothing
                    # to compare against the routes it can see.
                    issues.append(
                        {
                            "path": location,
                            "code": "model_provider_key_missing",
                            "message": "The selected provider key is unavailable",
                            "key": str(model.get("api_key_name", "")).strip()
                            or str(model.get("provider_key_id", "")).strip(),
                            "model": str(
                                model.get("model_name") or model.get("name") or ""
                            ).strip(),
                            "severity": "error",
                        }
                    )
                elif self._account_backed_model_without_credential(provider, model):
                    # An account-backed row serves each route on one credential,
                    # and a route that names neither an account nor a key is a
                    # deployment with nothing to answer as: no account is signed
                    # in, so Core writes no route for it.  Staging it as valid
                    # let Apply silently drop a model the pane still lists.
                    issues.append(
                        {
                            "path": location,
                            "code": "model_credential_required",
                            "message": "Sign in to an account or select a key for this model",
                            "severity": "error",
                        }
                    )
                elif self._route_awaits_multiplier(model):
                    # A route following the multiplier is written with the
                    # group's own number, so one that has not been materialized
                    # cannot be dumped at all.  The dumper reports that by
                    # position inside its provider and with no location at all,
                    # which is what left the pane marking *every* row the moment
                    # one route asked for a multiplier it did not have.  Name
                    # the route here, where its position is still known, so the
                    # mark lands on the row that is actually unfinished.
                    issues.append(
                        {
                            "path": location,
                            "code": "model_multiplier_missing",
                            "message": "The linked relay group has no usable multiplier",
                            "severity": "error",
                        }
                    )
        return issues

    def validate_relay_preflight(self, payload: object | None = None) -> dict[str, Any]:
        """Validate a linked draft before Core fetches its private key material."""

        if payload is not None:
            before = copy.deepcopy(self._draft)
            provider_editor_ids = dict(self._provider_editor_ids)
            model_editor_ids = dict(self._model_editor_ids)
            try:
                data = _mapping(payload)
                if "providers" in data or "document" in data:
                    self._replace_draft(
                        data.get("providers", self._draft.get("providers", [])),
                        data.get("document"),
                    )
                return self._validate(allow_unmaterialized_relay_keys=True)
            finally:
                self._draft = before
                self._provider_editor_ids = provider_editor_ids
                self._model_editor_ids = model_editor_ids
        return self._validate(allow_unmaterialized_relay_keys=True)

    def validate(self, payload: object | None = None) -> dict[str, Any]:
        # Explicit candidate payloads are accepted by staging through the same
        # parser rather than inventing a second validation implementation.
        if payload is not None:
            before = copy.deepcopy(self._draft)
            provider_editor_ids = dict(self._provider_editor_ids)
            model_editor_ids = dict(self._model_editor_ids)
            try:
                data = _mapping(payload)
                if "providers" in data or "document" in data:
                    self._replace_draft(data.get("providers", self._draft.get("providers", [])), data.get("document"))
                result = self._validate()
            finally:
                self._draft = before
                self._provider_editor_ids = provider_editor_ids
                self._model_editor_ids = model_editor_ids
            return result
        return self._validate()

    def apply(self, payload: object | None = None) -> dict[str, Any]:
        from ...config import api as config_api

        if payload is not None:
            data = _mapping(payload)
            if "providers" in data or "document" in data:
                self._replace_draft(data.get("providers", self._draft.get("providers", [])), data.get("document"))
        validation = self._validate()
        if not validation["valid"]:
            raise DomainError("Provider/model configuration is invalid")
        try:
            # The validation above already rendered this exact document (its
            # probe answers with the bytes it would write), so the commit hands
            # those back rather than serialising the whole providers/model_list/
            # router_settings tree a second time and re-parsing it.
            config_api.save_config(
                copy.deepcopy(self._draft["providers"]),
                self.config_path,
                self._disk_revision,
                copy.deepcopy(self._draft["document"]),
                rendered=self._render_snapshot,
            )
        except Exception as exc:
            message = str(exc)
            if "changed on disk" in message:
                raise DomainError("Provider/model configuration changed on disk; reload and try again") from None
            raise _safe_problem(exc, "Provider/model configuration could not be saved") from None
        self._reload_document()
        # The answer is deliberately ``applied`` alone.  ``CoreStore.apply``
        # projects every domain once, for the window's own read, after this
        # commit -- so returning this domain's projection here built it a second
        # time for an answer nothing read.
        return {"applied": True}

    def _current_disk_revision(self) -> object:
        from ...config.schema import _config_revision

        try:
            return copy.deepcopy(_config_revision(self.config_path))
        except Exception as exc:
            raise _safe_problem(exc, "Provider/model configuration could not be inspected") from None

    def external_disk_state(self) -> dict[str, bool]:
        """Compare config and disabled-model companion files with their baseline."""

        current = self._current_disk_revision()
        # ``_exists`` describes the last successfully loaded document.  The
        # disk watcher must instead describe the files that exist *now*, so a
        # deletion is treated as a real external change rather than a stale
        # in-memory state.
        exists = isinstance(current, Mapping) and bool(
            _mapping(current.get("config", {}), "config revision").get("exists")
        )
        return {"changed": current != self._disk_revision, "exists": exists}

    def external_disk_identity(self) -> str:
        """Expose a hash of the private parser revision only to Core, never RN."""

        current = self._current_disk_revision()
        try:
            encoded = json.dumps(current, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
        except (TypeError, ValueError):
            raise DomainError("Provider/model configuration could not be inspected") from None
        return hashlib.sha256(encoded).hexdigest()

    def rebase_external_disk(self) -> dict[str, Any]:
        """Accept the on-disk revision while retaining the staged provider draft."""

        self._disk_revision = self._current_disk_revision()
        self.revision += 1
        return self.snapshot()

    def reload(self) -> dict[str, Any]:
        self._reload_document()
        return self.snapshot()

    def _reload_document(self) -> None:
        """Re-read the document into this domain's draft, without projecting it.

        ``reload`` answers a caller with the projection; a commit does not need
        it, because ``CoreStore.apply`` builds the window's projection once
        after every domain has committed.  Composing the projection here as well
        made one click build it three times.
        """

        provider_bindings, model_bindings = self._editor_id_bindings()
        loaded = self._load()
        self._normalize_provider_model_bindings(loaded["providers"])
        self._raw = {"providers": copy.deepcopy(loaded["providers"]), "document": copy.deepcopy(loaded["document"])}
        self._draft = copy.deepcopy(self._raw)
        self._validation_cache = None
        self._render_snapshot = None
        self._disk_revision = copy.deepcopy(loaded["disk_revision"])
        self._exists = bool(loaded["exists"])
        self._restore_editor_id_bindings(provider_bindings, model_bindings)
        self._probe_overlay.clear()
        # A reload replaces the draft the relay-binding marks described, so they
        # go with it: they name the key or route a refused write pointed at, and
        # the document this reload just read has no such write behind it.
        self._binding_issues = []
        self.revision += 1

    def export(self, *, include_sensitive: bool = False) -> dict[str, Any]:
        if include_sensitive:
            return {"domain": self.name, "providers": copy.deepcopy(self._draft["providers"]), "document": copy.deepcopy(self._draft["document"])}
        return self.snapshot()

    def import_package(self, payload: object) -> None:
        data = _mapping(payload, "provider/model package")
        self._replace_draft(data.get("providers", []), data.get("document"))
        self.revision += 1

    def prepare_probe(self, _payload: Mapping[str, Any] | None = None) -> dict[str, Any]:
        protocols: list[str] = []
        for provider in self._draft.get("providers", []):
            if not isinstance(provider, Mapping):
                continue
            for model in provider.get("models", []):
                if isinstance(model, Mapping):
                    protocol = model.get("upstream_url_surface")
                    if isinstance(protocol, str) and protocol not in protocols:
                        protocols.append(protocol)
        data = dict(_payload or {})
        selected = _selected_identifier(data, "provider_id", "provider", "name", "id", "index")
        providers = self._draft.get("providers", [])
        model_selected = _selected_identifier(
            data,
            "model_id",
            "deployment_id",
            "model_name",
            "model",
        )
        if model_selected is not None:
            provider_index = self._provider_index(data)
            provider = providers[provider_index]
            if not isinstance(provider, Mapping):
                raise DomainError("The selected provider is unavailable")
            models = provider.get("models", [])
            if not isinstance(models, list):
                raise DomainError("The selected model is unavailable")
            model_index = self._model_index(provider, data)
            model = models[model_index]
            if not isinstance(model, Mapping):
                raise DomainError("The selected model is unavailable")
            return {
                "kind": "model",
                "provider": copy.deepcopy(dict(provider)),
                "model": copy.deepcopy(dict(model)),
                "provider_id": self._editor_id(provider),
                "model_id": self._editor_id(model, model=True),
                "kind_probe": self._probe_kind(data),
            }
        if selected is not None:
            indices = [self._provider_index(data)]
        else:
            indices = [
                index
                for index, provider in enumerate(providers)
                if isinstance(provider, Mapping) and self._provider_api_base(provider)
            ]
        if not indices:
            return {"kind": "none", "protocols": protocols}
        return {
            "kind": "providers",
            "protocols": protocols,
            "providers": [
                {
                    "provider": copy.deepcopy(dict(providers[index])),
                    "provider_id": self._editor_id(providers[index]),
                }
                for index in indices
                if isinstance(providers[index], Mapping)
            ],
        }

    def perform_probe(self, prepared: Mapping[str, Any]) -> dict[str, Any]:
        kind = prepared.get("kind")
        if kind == "model":
            return self._probe_model(
                _mapping(prepared.get("provider"), "provider"),
                _mapping(prepared.get("model"), "model"),
                provider_id=str(prepared.get("provider_id", "")),
                model_id=str(prepared.get("model_id", "")),
                kind=str(prepared.get("kind_probe") or "identity"),
                stop_check=prepared.get("probe_stop"),
            )
        protocols = [item for item in prepared.get("protocols", []) if isinstance(item, str)]
        if kind == "none":
            return {
                "ok": False,
                "protocols": protocols + [self._MODEL_LIST_PROTOCOL],
                "detail": "No provider model endpoint is configured",
                "models": [],
                "model_count": 0,
            }
        targets = prepared.get("providers", [])
        if not isinstance(targets, list):
            raise DomainError("The selected provider is unavailable")
        probes: list[dict[str, Any]] = []
        all_models: list[str] = []
        seen_models: set[str] = set()
        for target in targets:
            if not isinstance(target, Mapping):
                continue
            provider = target.get("provider")
            if not isinstance(provider, Mapping):
                continue
            fetched = self._fetch_provider_models(provider, str(target.get("provider_id", "")))
            probes.append(fetched)
            for model in fetched["models"]:
                if model not in seen_models:
                    seen_models.add(model)
                    all_models.append(model)
        return {
            "ok": bool(probes) and all(probe["available"] for probe in probes),
            "protocols": protocols + ([self._MODEL_LIST_PROTOCOL] if self._MODEL_LIST_PROTOCOL not in protocols else []),
            "detail": "Provider model endpoint probe succeeded"
            if probes and all(probe["available"] for probe in probes)
            else "Provider model endpoint probe failed",
            "providers": [
                {"id": probe["provider_id"], "available": probe["available"], "model_count": probe["model_count"]}
                for probe in probes
            ],
            "models": all_models[: self._MAX_MODEL_CANDIDATES],
            "model_count": len(all_models),
        }

    def commit_probe(
        self,
        prepared: Mapping[str, Any],
        value: Mapping[str, Any],
    ) -> tuple[dict[str, Any], bool]:
        result = dict(value)
        overlay = result.pop("_overlay", None)
        if self._probe_superseded(prepared.get("probe_stop")):
            return {**self._cancelled_probe(), "ok": False, "protocols": []}, False
        if prepared.get("kind") != "model" or not isinstance(overlay, Mapping):
            return result, False

        def stale() -> tuple[dict[str, Any], bool]:
            return {
                "ok": False, "protocols": [], "status": "cancelled",
                "detail": "The route changed while this check was running",
            }, False

        try:
            provider = self._draft["providers"][self._provider_index({"provider_id": prepared["provider_id"]})]
            model = provider["models"][self._model_index(provider, {"model_id": prepared["model_id"]})]
            original_provider, original_model = prepared["provider"], prepared["model"]
            account = self._account_ref_for_probe(provider, model)
            original_account = self._account_ref_for_probe(original_provider, original_model)
            credential_matches = account == original_account and (
                account or self._model_credential(provider, model) == self._model_credential(original_provider, original_model)
            )
        except DomainError:
            return stale()
        # A finding belongs to the model and credential that answered it.
        # Edits to sibling routes do not affect that answer.
        if (
            self._provider_auth_state(provider) != self._provider_auth_state(original_provider)
            or self._model_api_base(provider, model) != self._model_api_base(original_provider, original_model)
            or not credential_matches
            or any(model.get(field) != original_model.get(field) for field in (
                "litellm_model", "provider_key_id", "api_key_name", "upstream_url_surface", "upstream_protocol_mode",
                "precision_reference",
            ))
        ):
            return stale()
        provider_name = str(provider.get("name", "")).strip()
        probe_key = self._probe_model_key(model)
        probe = overlay.get("probe")
        if not isinstance(probe, Mapping):
            raise DomainError("The model probe returned invalid state")
        self._probe_overlay.setdefault(provider_name, {})[probe_key] = copy.deepcopy(dict(probe))
        # Record the baseline this press captured, so the next one measures
        # against it.  Written only when a capture succeeded: a failure leaves
        # whatever baseline the route already had untouched.
        baseline = overlay.get("precision_reference")
        if isinstance(baseline, Mapping) and baseline.get("fingerprint"):
            model["precision_reference"] = copy.deepcopy(dict(baseline))
        self.revision += 1
        return result, True

    def probe(self, _payload: Mapping[str, Any] | None = None) -> dict[str, Any]:
        prepared = self.prepare_probe(_payload)
        result, _changed = self.commit_probe(prepared, self.perform_probe(prepared))
        return result


__all__ = ["ProvidersModelsDomain"]
