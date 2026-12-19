#!/usr/bin/env python3
"""Read, validate, and atomically edit Codex's user configuration.

The editor protocol deliberately keeps the source text as the source of truth:
the native UI may render supported settings on the left, but the editable TOML
and JSON on the right always round-trip.  ``sync`` never writes to CODEX_HOME;
``apply-editor`` is the only command that changes either file.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import math
import os
import pathlib
import re
import stat
import sys
import threading
import time
import tomllib
from typing import Any
import urllib.error
import urllib.request

from .. import atomic_io as _atomic_io
from ..api_base import _NoRedirect
from ..browser_identity import browser_request_headers

# The parse seam: tests patch ``codex_config.yaml.safe_load`` to prove a read
# path parses nothing, so the module keeps the name.
import yaml


DEFAULT_PORT = "12390"
#: The local proxy answers ``/v1/models`` in tens of milliseconds (measured
#: 19-41 ms on a live installation).  The listing is an observation, not a
#: request whose failure the caller must wait out: while the proxy replaces its
#: workers the port is bound but silent, and a one-second ceiling spent inside
#: the Core lock let every polling window fall behind by the same second.  A
#: miss keeps the last verified names and the next pass asks again.
LOCAL_MODEL_LIST_TIMEOUT_SECONDS = 0.25
LOCAL_MODEL_LIST_MAX_BYTES = 512 * 1024
#: One observation is read by the Codex editor and both generated client
#: lists, often inside the same background refresh.  Reuse it for a moment so a
#: proxy that is replacing its workers charges one endpoint timeout to that
#: refresh instead of one per reader; the next pass still observes afresh.
LOCAL_MODEL_LIST_CACHE_SECONDS = 0.5
LITELLM_CODEX_PROVIDER_ID = "young-router"
LITELLM_CODEX_PROVIDER_NAME = "Young Router"
# Codex 0.153.x decides whether compaction requests are remote/encrypted from
# the provider display name: only the exact ``OpenAI`` (or an Azure) name uses
# encrypted remote Responses compaction, every other name uses the local
# checkpoint summary. A LiteLLM selection therefore only advertises the exact
# OpenAI name when the chosen model explicitly opts in through model metadata;
# every other selection keeps the neutral name so new tasks compact locally.
CODEX_REMOTE_COMPACTION_PROVIDER_NAME = "OpenAI"
# Canonical per-model metadata key that opts an upstream model into encrypted
# remote Responses compaction when routed through a LiteLLM selection. The
# value must come from explicit model metadata (``model_info``), never from a
# provider name, model name, or gpt-version inference.
SUPPORTS_RESPONSES_COMPACTION_KEY = "supports_responses_compaction"
# One unified alias for the canonical key. It maps onto the canonical field
# everywhere it is consumed; conflicting values prefer the canonical key.
_SUPPORTS_RESPONSES_COMPACTION_ALIASES = ("supports_compaction",)


# These are the simple, stable fields the native editor renders directly.  Raw
# TOML remains available for every other Codex setting and is never discarded.
CORE_SCALAR_KEYS = (
    "model",
    "model_catalog_json",
    "review_model",
    "model_provider",
    "openai_base_url",
    "cli_auth_credentials_store",
    "forced_login_method",
    "profile",
    "model_reasoning_effort",
    "plan_mode_reasoning_effort",
    "model_reasoning_summary",
    "model_verbosity",
    "service_tier",
    "personality",
    "oss_provider",
    "web_search",
    "model_context_window",
    "model_auto_compact_token_limit",
    "model_auto_compact_token_limit_scope",
    "tool_output_token_limit",
    "file_opener",
    "include_apps_instructions",
    "include_collaboration_mode_instructions",
    "include_environment_context",
    "include_permissions_instructions",
)

# Current Codex exposes more flags than fit comfortably in the first version
# of the UI.  This curated list covers the user-facing switches while still
# surfacing already-present unknown boolean flags below it.
SUPPORTED_FEATURE_KEYS = (
    "fast_mode",
    "goals",
    "apps",
    "plugins",
    "plugin_sharing",
    "hooks",
    "collab",
    "collaboration_modes",
    "computer_use",
    "browser_use",
    "in_app_browser",
    "image_generation",
    "multi_agent",
    "multi_agent_mode",
    "connectors",
    "memories",
    "request_permissions",
    "web_search",
    "network_proxy",
    "prevent_idle_sleep",
    "remote_models",
        "remote_plugin",
        "code_mode",
        "js_repl",
        "experimental_use_unified_exec_tool",
        "shell_snapshot",
    "shell_tool",
    "skill_mcp_dependency_install",
    "personality",
)


_INSTALLED_SURFACE_CACHE_LOCK = threading.Lock()
_INSTALLED_SURFACE_CACHE: dict[str, tuple[float, tuple[str, ...]]] = {}
#: A plugin install is the only thing that changes these names, so an editor
#: refresh can reuse the walk and parse for a moment instead of repeating them.
_INSTALLED_SURFACE_CACHE_SECONDS = 5.0


def _installed_surface_feature_keys() -> tuple[str, ...]:
    """Return feature names declared by the installed Desktop CUA runtime."""

    home = codex_home()
    cache_key = str(home)
    now = time.monotonic()
    with _INSTALLED_SURFACE_CACHE_LOCK:
        cached = _INSTALLED_SURFACE_CACHE.get(cache_key)
        if cached is not None and now - cached[0] < _INSTALLED_SURFACE_CACHE_SECONDS:
            return cached[1]

    cache_root = home / "plugins" / "cache" / "openai-bundled"
    paths = sorted(cache_root.glob("*/*/.mcp.json"))
    resources = next(
        (
            root
            for root in (
                pathlib.Path("/Applications/ChatGPT.app/Contents/Resources"),
                pathlib.Path("/Applications/Codex.app/Contents/Resources"),
                pathlib.Path.home() / "Applications" / "ChatGPT.app" / "Contents" / "Resources",
                pathlib.Path.home() / "Applications" / "Codex.app" / "Contents" / "Resources",
            )
            if (
                root / "plugins" / "openai-bundled" / ".agents" / "plugins"
                / "marketplace.json"
            ).is_file()
        ),
        None,
    )
    if resources is not None:
        marketplace = (
            resources / "plugins" / "openai-bundled" / ".agents" / "plugins"
            / "marketplace.json"
        )
        try:
            payload = json.loads(marketplace.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            payload = {}
        for item in payload.get("plugins", []) if isinstance(payload, dict) else []:
            source = item.get("source") if isinstance(item, dict) else None
            relative = source.get("path") if isinstance(source, dict) else None
            if isinstance(relative, str):
                paths.append(
                    resources / "plugins" / "openai-bundled" / relative / ".mcp.json"
                )

    for path in paths:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        servers = payload.get("mcpServers") if isinstance(payload, dict) else None
        server = servers.get("cua_repl") if isinstance(servers, dict) else None
        env = server.get("env") if isinstance(server, dict) else None
        surfaces = env.get("CUA_REPL_ENABLED_SURFACES") if isinstance(env, dict) else None
        if isinstance(surfaces, str):
            keys = tuple(
                sorted(
                    f"{surface}_use"
                    for surface in (
                        part.strip() for part in surfaces.split(",")
                    )
                    if surface
                )
            )
            with _INSTALLED_SURFACE_CACHE_LOCK:
                _INSTALLED_SURFACE_CACHE[cache_key] = (time.monotonic(), keys)
            return keys
    keys = ()
    with _INSTALLED_SURFACE_CACHE_LOCK:
        _INSTALLED_SURFACE_CACHE[cache_key] = (time.monotonic(), keys)
    return keys


# Codex's built-in provider IDs cannot be overridden through
# ``model_providers``.  The built-ins this editor knows about are called out
# explicitly in the configuration schema/product UI; rejecting only these
# avoids guessing at an ever-changing complete built-in catalog.
RESERVED_PROVIDER_IDS = frozenset({"openai", "amazon-bedrock", "ollama", "lmstudio"})


class EditorError(ValueError):
    """An error safe to show in the native editor."""


def default_config_path() -> pathlib.Path:
    from ..config_paths import provider_config_path

    return provider_config_path()


def codex_home() -> pathlib.Path:
    return pathlib.Path(os.environ.get("CODEX_HOME", "~/.codex")).expanduser()


LEGACY_TOKEN_BUDGET_MARKER_PREFIX = ".codex-legacy-token-budget-migrated-"


def legacy_token_budget_marker_path(runtime_config_path: pathlib.Path) -> pathlib.Path:
    """Return the per-CODEX_HOME marker for the legacy token-budget cleanup."""

    digest = hashlib.sha256(str(codex_home().resolve()).encode("utf-8")).hexdigest()[:16]
    return (
        runtime_config_path.expanduser().resolve().parent
        / (LEGACY_TOKEN_BUDGET_MARKER_PREFIX + digest)
    )


def _remove_legacy_forced_token_budget(
    config_text: str, runtime_config_path: pathlib.Path
) -> str:
    """Strip the legacy forced ``features.token_budget`` opt-in once per home.

    Older releases force-wrote ``features.token_budget = true`` on every
    LiteLLM model selection. Codex then skipped summarizing compaction and
    silently cleared the conversation window ("Understood. I'll follow these
    workspace and project-scope instructions.") instead of carrying a
    summary forward. The forced value is indistinguishable from a
    hand-authored one after the fact, so the cleanup runs exactly once per
    CODEX_HOME (tracked by a marker beside the runtime config); a later
    explicit ``token_budget`` setting is preserved untouched.
    """

    try:
        marker = legacy_token_budget_marker_path(runtime_config_path)
        if marker.exists():
            return config_text
    except OSError:
        return config_text

    def mark_migrated() -> None:
        try:
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text("", encoding="utf-8")
        except OSError:
            pass

    features = parse_toml_text(config_text).get("features")
    if not (isinstance(features, dict) and features.get("token_budget") is True):
        # A pass that finds nothing still counts as the one cleanup this home
        # gets; a value added afterwards belongs to the user and must survive.
        mark_migrated()
        return config_text
    updated = remove_table_value(config_text, ("features",), "token_budget")
    if updated == config_text:
        # ``features`` is an inline table, which cannot be edited in place;
        # leave the home unmarked so this value is not mistaken for migrated.
        return config_text
    mark_migrated()
    return updated


MANAGED_OWNER_FILENAME = "litellm.owner"
MANAGED_PORT_FILENAME = "litellm.port"


def _pid_is_running(pid: int) -> bool:
    """Whether a recorded pid still exists.

    The answer decides which address a client document is written with, so an
    unknown pid reads as "gone": a stale record may not outvote the preference.
    """

    if pid <= 0:
        return False
    if os.name == "nt":
        # The Core already owns the one portable Windows probe.
        try:
            from .operations import CoreServiceController

            return CoreServiceController._process_alive(pid)
        except Exception:
            return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _recorded_service_port(config_path: pathlib.Path | None = None) -> str | None:
    """The port the managed proxy actually bound, while that proxy runs.

    ``LITELLM_PORT`` is a *preference*: a host states its port from its own
    environment, and a proxy started by an older build may have bound one the
    preference does not name, so the port it bound is recorded beside the owner
    record (``RuntimePaths.port``).  Writing a client document from the
    preference then names an address nothing listens on, and the client waits
    out a turn that never reaches the proxy -- observed live 2026-11-04, a
    leftover benchmark proxy held 12390 while this installation's proxy ran on
    12391, so Codex streamed no thinking and no answer at all; a start now
    refuses an occupied port rather than moving to one.  The recorded port wins
    only while the pid that recorded it is alive, so a crashed service cannot
    pin the next start to its port.
    """

    if config_path is None and not (
        os.environ.get("LITELLM_RUNTIME_ROOT", "").strip()
        or os.environ.get("YOUNG_ROUTER_HOME", "").strip()
    ):
        # Nothing names the installation this process belongs to, so a record
        # under the default root is somebody else's (a test's fixture root, a
        # second install): the preference is the only local answer here.
        return None
    try:
        from ..config_paths import RUNTIME_DIRECTORY, runtime_root

        # The records sit beside the staged document the proxy loads, so a
        # caller that names its own document reads its own installation's
        # records rather than the ones under the default root.
        runtime = (
            pathlib.Path(config_path).expanduser().resolve().parent
            if config_path is not None
            else runtime_root() / RUNTIME_DIRECTORY
        )
        owner = json.loads(
            (runtime / MANAGED_OWNER_FILENAME).read_text(encoding="utf-8")
        )
        port = (runtime / MANAGED_PORT_FILENAME).read_text(encoding="utf-8").strip()
    except Exception:
        return None
    pid = owner.get("pid") if isinstance(owner, dict) else None
    if not isinstance(pid, int) or not _pid_is_running(pid):
        return None
    return port if port.isdigit() and 0 < int(port) < 65536 else None


def local_port(config_path: pathlib.Path | None = None) -> str:
    recorded = _recorded_service_port(config_path)
    if recorded is not None:
        return recorded
    value = os.environ.get("LITELLM_PORT", DEFAULT_PORT).strip()
    return value if value.isdigit() and 0 < int(value) < 65536 else DEFAULT_PORT


def local_base_url(config_path: pathlib.Path | None = None) -> str:
    return f"http://127.0.0.1:{local_port(config_path)}/v1"


def load_yaml(path: pathlib.Path) -> dict[str, Any]:
    """Parse one provider document, reusing the parse of unchanged bytes.

    The answer is the caller's own copy.  The cached document is shared by
    every reader in this process, and the provider editor's own path hands the
    parse to writers; one that mutated a shared tree would silently change what
    the next reader believes the file says.  A deep copy of a parse that has
    already happened costs ~0.3 ms, against ~25 ms for the parse itself.
    """

    return copy.deepcopy(_load_yaml_text(_read_yaml_text(path)))


def _read_yaml_text(path: pathlib.Path) -> tuple[str, None]:
    """Read one document and report its text beside the cache key it has none of.

    The key is deliberately unused: ``config.schema`` keys its parse cache on the
    text itself, so this module does not need a second identity for the same
    bytes.  The pair is kept because a caller that already holds the text (a
    staged draft, a document being rewritten) hands it on unchanged.
    """

    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        raise EditorError("Could not read the LiteLLM config") from None
    return text, None


def _load_yaml_text(read: tuple[str, str | None]) -> dict[str, Any]:
    """Parse one provider document, reusing the last parse of the same bytes.

    The parse is ``config.schema``'s: it caches by the document's own text and
    already answers the settings editor, the dumper, and the loader.  This module
    used to keep a second cache beside it, keyed on the same bytes, so a commit
    that validated the candidate and then read the key it wrote parsed one
    document twice -- once per cache.  One cache means one parse for every reader
    in the process.
    """

    text, _key = read
    from ..config.schema import safe_load_yaml_text

    try:
        loaded = safe_load_yaml_text(text, "LiteLLM config")
    except ValueError as exc:
        # ``safe_load_yaml_text`` reports the reason without the source line;
        # pass its own sentence on rather than the parser's, which can carry a
        # credential from the document it refused.
        message = str(exc)
        if "must be a YAML mapping" in message:
            raise EditorError("LiteLLM config must be a YAML mapping") from None
        raise EditorError("LiteLLM config is not valid YAML") from None
    if not isinstance(loaded, dict):
        raise EditorError("LiteLLM config must be a YAML mapping")
    return loaded


def master_key_document(text: str) -> dict[str, Any] | None:
    """One already-parsed document for ``text``, or None when it cannot be.

    The runtime domain reads the master key straight out of ``config.yaml``,
    which is the same document the Codex editor parses moments earlier in the
    same request.  This answers that shared parse; a caller whose text is not a
    mapping (a malformed document, a staging failure) gets None and keeps its
    own fallback.
    """

    try:
        return _load_yaml_text((text, None))
    except Exception:
        return None


def local_api_key(config: dict[str, Any]) -> str:
    """The key this machine's clients must present to its own proxy.

    A key that is not the proxy's master key is looked up as a virtual key,
    needs the database, and is refused with ``No connected db.`` -- a sentence
    that says nothing about the key.  So this never guesses: a config whose
    ``master_key`` cannot be read raises instead of returning the built-in
    placeholder, because a placeholder silently written into the client's
    ``OPENAI_API_KEY`` produces exactly that error and sends the reader looking
    for a database.
    """

    settings = config.get("general_settings")
    value = settings.get("master_key") if isinstance(settings, dict) else None
    if isinstance(value, str) and value.startswith("os.environ/"):
        variable = value.removeprefix("os.environ/").strip()
        value = os.environ.get(variable) if variable else None
    value = str(value or os.environ.get("LITELLM_MASTER_KEY") or "").strip()
    # On a host that states its own key, the document's copy is another
    # machine's value: the staged document the proxy loads carries the host's.
    # See ``host_profile.effective_master_key``.
    from .host_profile import effective_master_key

    value = effective_master_key(value)
    if not value or "\n" in value or "\r" in value:
        raise EditorError(
            "LiteLLM master key is unavailable or malformed: the proxy would "
            "refuse a client that presented a placeholder key."
        )
    return value


def key_fingerprint(carrier: str, key: str) -> str:
    """A short, non-reversible name for one connection's credential.

    The Edit API dialog prefills its key row from the live connection and never
    receives the value, so this digest is how a clean form notices that the
    credential -- not only the address beside it -- changed while the window was
    open.  The carrier is part of it: the same key in ``auth.json`` and in a
    provider row are two different connections, and the form has to follow a
    move between them.  ``carrier`` is the row's auth mode (``openai_auth`` for
    ``auth.json``, ``bearer`` for the raw token, ...), ``key`` the credential
    itself.  Both of this app's clients name a connection this way.
    """

    value = key.strip() if isinstance(key, str) else ""
    if not value:
        return ""
    return hashlib.sha256(f"{carrier}\x1f{value}".encode("utf-8")).hexdigest()[:16]


#: A listing entry's own modality, as LiteLLM resolves it from the upstream
#: model name (``create_model_info_response`` reads ``mode`` off the model
#: metadata).  It is the one statement in the listing that says a route answers
#: images or video rather than text, so it is what keeps a generator out of a
#: client's model picker without touching ``/v1/models`` itself for every other
#: client -- the router keeps publishing the route, and only the pickers this
#: app writes skip it.
def _listing_entry_is_generation_model(item: Any) -> bool:
    """Whether one ``/v1/models`` entry states that it generates media."""

    if not isinstance(item, dict):
        return False
    from .model_catalog import listing_mode_serves_generation

    return listing_mode_serves_generation(item.get("mode"))


def _public_catalog_is_generation_model(name: str) -> bool:
    """Whether the public catalogs say this route serves only media generation.

    The listing's own ``mode`` is LiteLLM's inference, and it is absent for a
    route whose upstream name no installed cost map knows.  The public catalogs
    (pi.dev, models.dev) and LiteLLM's cost map state the modality
    independently, and ``model_catalog.route_serves_only_generation`` already
    reads them for the Codex catalog entry, so the same answer narrows this list
    too.  A registry that cannot be built is not evidence of a text model: the
    answer is ``False`` and the listing's own ``mode`` remains the only filter
    on this path.
    """

    try:
        from . import model_catalog as _model_catalog

        return _model_catalog.route_serves_only_generation(name)
    except Exception:
        return False


_LISTING_CACHE_LOCK = threading.Lock()
_LISTING_CACHE: dict[tuple[str, str], tuple[float, list[Any] | None]] = {}


def _cached_listing(key: tuple[str, str]) -> tuple[bool, list[Any] | None]:
    now = time.monotonic()
    with _LISTING_CACHE_LOCK:
        cached = _LISTING_CACHE.get(key)
        if cached is None or now - cached[0] >= LOCAL_MODEL_LIST_CACHE_SECONDS:
            _LISTING_CACHE.pop(key, None)
            return False, None
        return True, copy.deepcopy(cached[1])


def _remember_listing(key: tuple[str, str], data: list[Any] | None) -> list[Any] | None:
    with _LISTING_CACHE_LOCK:
        _LISTING_CACHE[key] = (time.monotonic(), copy.deepcopy(data))
    return data


def clear_local_model_listing_cache() -> None:
    """Forget the short-lived listing memo (tests that substitute the transport)."""

    with _LISTING_CACHE_LOCK:
        _LISTING_CACHE.clear()


def _local_model_listing(
    api_key: str, config_path: pathlib.Path | None = None
) -> list[Any] | None:
    """The ``data`` list from this machine's authenticated ``/models`` answer.

    A transport, authentication, response-shape, or size failure answers
    ``None``; the callers turn that into "no observation" rather than an empty
    model list, because an empty list is a real answer a picker may write.
    """

    if not isinstance(api_key, str) or not api_key.strip():
        return None
    url = f"{local_base_url(config_path).rstrip('/')}/models"
    key = (url, hashlib.sha256(api_key.encode("utf-8")).hexdigest())
    hit, cached = _cached_listing(key)
    if hit:
        return cached
    request = urllib.request.Request(
        url,
        headers={
            **browser_request_headers(),
            "Authorization": f"Bearer {api_key}",
        },
        method="GET",
    )
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        _NoRedirect(),
    )
    try:
        with opener.open(request, timeout=LOCAL_MODEL_LIST_TIMEOUT_SECONDS) as response:
            status = getattr(response, "status", None)
            if status is None:
                status = response.getcode()
            body = response.read(LOCAL_MODEL_LIST_MAX_BYTES + 1)
    except (OSError, urllib.error.URLError, urllib.error.HTTPError):
        return _remember_listing(key, None)
    except Exception:
        return _remember_listing(key, None)

    if not isinstance(status, int) or status < 200 or status >= 300:
        return _remember_listing(key, None)
    if len(body) > LOCAL_MODEL_LIST_MAX_BYTES:
        return _remember_listing(key, None)
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return _remember_listing(key, None)
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        return _remember_listing(key, None)
    return _remember_listing(key, payload["data"])


def _usable_listing_name(item: object) -> str | None:
    """One listing row's public name, or ``None`` for a row a picker must skip.

    Image and video generators are dropped here, and only here: ``/v1/models``
    keeps publishing them to clients outside Claude, while every picker this app
    writes is built from what these functions answer.  A generator cannot be
    selected into a conversation (it is reached through the client's own media
    tool, not by naming it as the model), so listing it offered a choice that
    could only fail; the request log for ``gpt-image-2.5-sunburst`` showed the
    client sending a full coding-agent tool set to a route that answers
    ``{"size":"1024x1024"...}`` instead.
    """

    value = item.get("id") if isinstance(item, dict) else item
    if not isinstance(value, str):
        return None
    name = value.strip()
    if not name or len(name) > 256 or any(ord(char) < 32 for char in name):
        return None
    if _listing_entry_is_generation_model(item) or _public_catalog_is_generation_model(name):
        return None
    return name


def local_conversational_model_listing(
    api_key: str, config_path: pathlib.Path | None = None
) -> dict[str, Any] | None:
    """Read the conversational models LiteLLM exposes, keyed by public ID.

    The configured ``model_list`` is intentionally not a catalog source.  A
    model becomes selectable in Codex only after the running Young Router
    answers the authenticated ``/v1/models`` request.  Any transport,
    authentication, response-shape, or size failure therefore produces no
    exposed models.

    A media generation route is dropped here, and only here: ``/v1/models``
    keeps publishing it for clients outside Claude, while every picker this app
    writes -- the managed Codex catalog and both Claude lists -- is built from
    what this function answers.  A generator cannot be selected into a
    conversation (it is reached through the client's own image or video tool,
    not by naming it as the model), so listing it offered a choice that could
    only fail; the request log for ``gpt-image-2.5-sunburst`` showed the client
    sending a full coding-agent tool set to a route that answers
    ``{"size":"1024x1024"...}`` instead.

    The answer is ordered by public name, case-insensitively.  Both Claude
    lists read this order; the managed Codex catalog re-orders the same names
    through ``catalog_names_from_editor`` (GPT-family first, then A-Z) before
    publishing its picker.  ``/v1/models`` itself is untouched and keeps the
    order its ``model_list`` declares.
    """

    data = _local_model_listing(api_key, config_path)
    if data is None:
        return None

    models: dict[str, Any] = {}
    for item in data:
        name = _usable_listing_name(item)
        if name is not None:
            models.setdefault(name, item)
    return {name: models[name] for name in sorted(models, key=str.casefold)}


def local_exposed_models(
    api_key: str, config_path: pathlib.Path | None = None
) -> tuple[list[str], bool]:
    rows = local_conversational_model_listing(api_key, config_path)
    return list(rows or ()), rows is not None


def configured_exposed_models(config: object) -> list[str]:
    """The public names a picker may offer, read from the routes document.

    The listing path (``local_exposed_models``) asks the running proxy, which is
    the right question for a client whose catalog must match what that proxy
    serves.  A *generated* client list is a different question: it has to follow
    the configuration the app itself wrote, and it is refreshed by a background
    pass that must not depend on an HTTP round trip to its own process -- a
    proxy that is starting, reloading, or not running at all would otherwise
    read as "no models" and the list would be left stale or erased.

    The filters are the same ones: an enabled route, one row per public name,
    image and video generators out (a generator is reached through the client's
    own media tool, never by naming it as the model), ordered by name.  The
    Codex catalog then applies its GPT-family-first order through
    ``catalog_names_from_editor``.
    """

    providers = _get_mapping(config.get("providers")) if isinstance(config, dict) else {}
    entries = config.get("model_list") if isinstance(config, dict) else None
    names: list[str] = []
    seen: set[str] = set()
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, dict):
            continue
        info = _get_mapping(entry.get("model_info"))
        provider = _get_mapping(providers.get(str(info.get("provider") or "").strip()))
        enabled = info.get("x-young-router-model-enabled")
        if not isinstance(enabled, bool):
            enabled = provider.get("enabled") is not False
        if not enabled:
            continue
        name = _usable_listing_name(
            {"id": str(entry.get("model_name") or ""), "mode": str(info.get("mode") or "")}
        )
        if name is None or name in seen:
            continue
        seen.add(name)
        names.append(name)
    names.sort(key=str.casefold)
    return names


def local_exposed_model_rows(api_key: str) -> tuple[list[dict[str, object]], bool]:
    """The same listing, with each route's own context hint.

    Claude Code's ``modelPicker`` names a row by its public id and learns a
    context window only through ``behavesAs``; the hint is the route's
    ``max_input_tokens``.  Omitting it would make every non-Claude id look like
    a 200k model to the client, which is the wrong number for a 1M route.
    """

    models = local_conversational_model_listing(api_key)
    if models is None:
        return [], False

    rows: list[dict[str, object]] = []
    for name, item in models.items():
        max_input = item.get("max_input_tokens") if isinstance(item, dict) else None
        if not isinstance(max_input, int) or isinstance(max_input, bool) or max_input <= 0:
            max_input = None
        rows.append({"id": name, "max_input_tokens": max_input})
    return rows, True


def _safe_file_state(path: pathlib.Path, label: str) -> tuple[bool, int]:
    """Return whether a regular file exists, rejecting symbolic-link targets."""

    try:
        details = path.lstat()
    except FileNotFoundError:
        return False, 0o600
    except OSError:
        raise EditorError(f"Could not inspect {label}") from None
    if stat.S_ISLNK(details.st_mode):
        raise EditorError(f"{label} must not be a symbolic link")
    if not stat.S_ISREG(details.st_mode):
        raise EditorError(f"{label} must be a regular file")
    return True, stat.S_IMODE(details.st_mode)


def _safe_read_text(path: pathlib.Path, label: str) -> tuple[str, bool, int]:
    exists, mode = _safe_file_state(path, label)
    if not exists:
        return "", False, mode
    try:
        return path.read_text(encoding="utf-8"), True, mode
    except (OSError, UnicodeError):
        raise EditorError(f"Could not read {label}") from None


def _toml_error(error: tomllib.TOMLDecodeError) -> EditorError:
    # tomllib's diagnostic is safe in current CPython, but avoid relying on it
    # because several parser implementations include source excerpts.
    match = re.search(r"line\s+(\d+)(?:,\s*column\s+(\d+))?", str(error), re.I)
    if match:
        where = f" (line {match.group(1)}"
        if match.group(2):
            where += f", column {match.group(2)}"
        where += ")"
    else:
        where = ""
    return EditorError(f"config.toml is not valid TOML{where}")


def parse_toml_text(text: str) -> dict[str, Any]:
    if not isinstance(text, str):
        raise EditorError("config_text must be a string")
    try:
        loaded = tomllib.loads(text) if text.strip() else {}
    except tomllib.TOMLDecodeError as exc:
        raise _toml_error(exc) from None
    if not isinstance(loaded, dict):  # Defensive: tomllib always returns dict.
        raise EditorError("config.toml must be a TOML mapping")
    return loaded


def _json_error(error: json.JSONDecodeError) -> EditorError:
    return EditorError(f"auth.json is not valid JSON (line {error.lineno}, column {error.colno})")


def parse_auth_text(text: str) -> dict[str, Any]:
    if not isinstance(text, str):
        raise EditorError("auth_text must be a string")
    try:
        loaded = json.loads(text)
    except json.JSONDecodeError as exc:
        raise _json_error(exc) from None
    if not isinstance(loaded, dict):
        raise EditorError("auth.json must be a JSON object")
    return loaded


def _toml_key(value: str) -> str:
    return value if re.fullmatch(r"[A-Za-z0-9_-]+", value) else json.dumps(value, ensure_ascii=False)


def toml_value(value: object) -> str:
    """Render the TOML values the structured editor may safely set."""

    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise EditorError("The editor does not support non-finite TOML numbers")
        return repr(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(toml_value(item) for item in value) + "]"
    if isinstance(value, dict):
        pairs: list[str] = []
        for key, item in value.items():
            if not isinstance(key, str):
                raise EditorError("TOML object keys must be strings")
            pairs.append(f"{_toml_key(key)} = {toml_value(item)}")
        return "{ " + ", ".join(pairs) + " }"
    raise EditorError("The editor received an unsupported TOML value")


def _toml_statement_spans(text: str) -> list[tuple[int, int]]:
    """Return lexical TOML statement spans without interpreting their values."""

    spans: list[tuple[int, int]] = []
    statement_start: int | None = None
    square_depth = 0
    curly_depth = 0
    string_kind = ""
    escaped = False
    comment = False
    index = 0

    while index < len(text):
        character = text[index]
        if comment:
            if character in "\r\n":
                comment = False
            else:
                index += 1
                continue

        if string_kind:
            if string_kind == '"':
                if escaped:
                    escaped = False
                elif character == "\\":
                    escaped = True
                elif character == '"':
                    string_kind = ""
            elif string_kind == "'":
                if character == "'":
                    string_kind = ""
            elif string_kind == '\"\"\"':
                if escaped:
                    escaped = False
                elif character == "\\":
                    escaped = True
                elif text.startswith('\"\"\"', index):
                    string_kind = ""
                    index += 2
            elif string_kind == "'''" and text.startswith("'''", index):
                string_kind = ""
                index += 2
            index += 1
            continue

        if character == "#":
            comment = True
            index += 1
            continue
        if character in " \t\r\n" and statement_start is None:
            index += 1
            continue
        if statement_start is None:
            statement_start = index

        if text.startswith('\"\"\"', index):
            string_kind = '\"\"\"'
            index += 3
            continue
        if text.startswith("'''", index):
            string_kind = "'''"
            index += 3
            continue
        if character in {'"', "'"}:
            string_kind = character
        elif character == "[":
            square_depth += 1
        elif character == "]":
            square_depth = max(0, square_depth - 1)
        elif character == "{":
            curly_depth += 1
        elif character == "}":
            curly_depth = max(0, curly_depth - 1)
        elif character in "\r\n" and square_depth == 0 and curly_depth == 0:
            end = index + 1
            if character == "\r" and end < len(text) and text[end] == "\n":
                end += 1
                index += 1
            spans.append((statement_start, end))
            statement_start = None
        index += 1

    if statement_start is not None:
        spans.append((statement_start, len(text)))
    return spans


def _simple_assignment_key(statement: str) -> str | None:
    match = re.match(
        r'''\s*((?:[A-Za-z0-9_-]+)|(?:"(?:\\.|[^"\\])*")|(?:'[^']*'))\s*=''',
        statement,
    )
    if match is None:
        return None
    encoded_key = match.group(1)
    try:
        parsed = tomllib.loads(f"{encoded_key} = 0")
    except tomllib.TOMLDecodeError:
        return None
    if len(parsed) != 1:
        return None
    key, parsed_value = next(iter(parsed.items()))
    return key if parsed_value == 0 and isinstance(key, str) else None


def _header_path(statement: str) -> tuple[str, ...] | None:
    """Decode a regular table header into a tuple without hand-parsing keys."""

    source = statement.lstrip()
    if not source.startswith("[") or source.startswith("[["):
        return None
    in_string = ""
    escaped = False
    end = None
    for index, character in enumerate(source[1:], 1):
        if in_string:
            if in_string == '"':
                if escaped:
                    escaped = False
                elif character == "\\":
                    escaped = True
                elif character == '"':
                    in_string = ""
            elif character == "'":
                in_string = ""
            continue
        if character in {'"', "'"}:
            in_string = character
        elif character == "]":
            end = index
            break
    if end is None:
        return None
    try:
        parsed = tomllib.loads(source[: end + 1] + "\n__codex_editor_probe__ = 0\n")
    except tomllib.TOMLDecodeError:
        return None

    def find_probe(value: object, path: tuple[str, ...] = ()) -> tuple[str, ...] | None:
        if not isinstance(value, dict):
            return None
        if value.get("__codex_editor_probe__") == 0:
            return path
        for key, child in value.items():
            if isinstance(key, str):
                found = find_probe(child, path + (key,))
                if found is not None:
                    return found
        return None

    return find_probe(parsed)


def _is_any_table_header(statement: str) -> bool:
    return statement.lstrip().startswith("[")


def _table_sections(text: str) -> list[tuple[tuple[str, ...], int, int, int]]:
    """Return (path, header_start, body_start, body_end) table sections."""

    spans = _toml_statement_spans(text)
    headers: list[tuple[tuple[str, ...] | None, int, int]] = []
    for start, end in spans:
        statement = text[start:end]
        if _is_any_table_header(statement):
            headers.append((_header_path(statement), start, end))
    sections: list[tuple[tuple[str, ...], int, int, int]] = []
    for index, (path, start, end) in enumerate(headers):
        if path is None:
            continue
        # A child table begins a new TOML table too: parent assignments must
        # be inserted before it, not appended into the child's scope.
        body_end = headers[index + 1][1] if index + 1 < len(headers) else len(text)
        sections.append((path, start, end, body_end))
    return sections


def _find_table_section(
    text: str, path: tuple[str, ...]
) -> tuple[tuple[str, ...], int, int, int] | None:
    return next((section for section in _table_sections(text) if section[0] == path), None)


def _replace_ranges(text: str, replacements: list[tuple[int, int, str]]) -> str:
    result = text
    for start, end, replacement in sorted(replacements, reverse=True):
        result = result[:start] + replacement + result[end:]
    return result


def _newline_for(statement: str) -> str:
    return "\r\n" if statement.endswith("\r\n") else "\n"


def _first_table_start(text: str) -> int:
    for start, end in _toml_statement_spans(text):
        if _is_any_table_header(text[start:end]):
            return start
    return len(text)


def set_top_level_value(text: str, key: str, value: object) -> str:
    limit = _first_table_start(text)
    for start, end in _toml_statement_spans(text):
        if start >= limit:
            break
        statement = text[start:end]
        if _simple_assignment_key(statement) == key:
            return _replace_ranges(
                text,
                [(start, end, f"{_toml_key(key)} = {toml_value(value)}{_newline_for(statement)}")],
            )

    insertion = f"{_toml_key(key)} = {toml_value(value)}\n"
    if limit < len(text):
        if limit > 0 and not text[:limit].endswith(("\n", "\r")):
            insertion = "\n" + insertion
        insertion += "\n"
    elif text and not text.endswith(("\n", "\r")):
        insertion = "\n" + insertion
    return text[:limit] + insertion + text[limit:]


def remove_top_level_value(text: str, key: str) -> str:
    limit = _first_table_start(text)
    replacements: list[tuple[int, int, str]] = []
    for start, end in _toml_statement_spans(text):
        if start >= limit:
            break
        if _simple_assignment_key(text[start:end]) == key:
            replacements.append((start, end, ""))
    return _replace_ranges(text, replacements)


def _table_header(path: tuple[str, ...]) -> str:
    return "[" + ".".join(_toml_key(part) for part in path) + "]"


def _top_level_assignment_exists(text: str, key: str) -> bool:
    limit = _first_table_start(text)
    return any(
        start < limit and _simple_assignment_key(text[start:end]) == key
        for start, end in _toml_statement_spans(text)
    )


def set_table_value(text: str, path: tuple[str, ...], key: str, value: object) -> str:
    section = _find_table_section(text, path)
    if section is None:
        # A parent represented as an inline table cannot safely grow a child
        # table while preserving the user's source text.
        if path and _top_level_assignment_exists(text, path[0]):
            raise EditorError(
                f"Cannot edit {'.'.join(path)} while its parent uses inline TOML; edit the raw TOML instead"
            )
        prefix = ""
        if text and not text.endswith(("\n", "\r")):
            prefix = "\n"
        if text.strip():
            prefix += "\n"
        return text + prefix + f"{_table_header(path)}\n{_toml_key(key)} = {toml_value(value)}\n"

    _, _, body_start, body_end = section
    for start, end in _toml_statement_spans(text):
        if start < body_start or start >= body_end:
            continue
        statement = text[start:end]
        if _simple_assignment_key(statement) == key:
            return _replace_ranges(
                text,
                [(start, end, f"{_toml_key(key)} = {toml_value(value)}{_newline_for(statement)}")],
            )

    prefix = "" if body_end == 0 or text[:body_end].endswith(("\n", "\r")) else "\n"
    return text[:body_end] + prefix + f"{_toml_key(key)} = {toml_value(value)}\n" + text[body_end:]


def remove_table_value(text: str, path: tuple[str, ...], key: str) -> str:
    section = _find_table_section(text, path)
    if section is None:
        return text
    _, _, body_start, body_end = section
    replacements: list[tuple[int, int, str]] = []
    for start, end in _toml_statement_spans(text):
        if body_start <= start < body_end and _simple_assignment_key(text[start:end]) == key:
            replacements.append((start, end, ""))
    return _replace_ranges(text, replacements)


def remove_table(text: str, path: tuple[str, ...]) -> str:
    """Remove a managed table and its nested managed tables, if present."""

    spans = _toml_statement_spans(text)
    headers: list[tuple[tuple[str, ...] | None, int, int]] = []
    for start, end in spans:
        if _is_any_table_header(text[start:end]):
            headers.append((_header_path(text[start:end]), start, end))
    matching = [
        index for index, (header_path, _, _) in enumerate(headers) if header_path == path
    ]
    if not matching:
        return text
    # Duplicate TOML tables are invalid, but source recovery should still not
    # delete an unrelated sibling after the first matching range.
    start_index = matching[0]
    start = headers[start_index][1]
    end = len(text)
    for header_path, header_start, _ in headers[start_index + 1 :]:
        if header_path is None or header_path[: len(path)] != path:
            end = header_start
            break
    return text[:start] + text[end:]


def _set_top_level_values(text: str, values: dict[str, object]) -> str:
    """Update multiple top-level values while preserving unrelated TOML."""

    parse_toml_text(text)
    result = text
    for key, value in values.items():
        result = set_top_level_value(result, key, value)
    parsed = parse_toml_text(result)
    for key, value in values.items():
        if parsed.get(key) != value:
            raise EditorError(f"Codex config update could not set {key}")
    return result if not result or result.endswith("\n") else result + "\n"


def _get_mapping(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _get_text(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _field_or_none(mapping: dict[str, Any], key: str) -> Any:
    value = mapping.get(key)
    return value if isinstance(value, (str, int, float, bool)) or value is None else None


def _structured_scalar(mapping: dict[str, Any], key: str) -> Any:
    value = _field_or_none(mapping, key)
    # The native text fields decode numbers as strings; retaining that shape
    # lets a raw TOML edit such as ``tool_output_token_limit = 2048`` populate
    # the corresponding control without a Codable type mismatch.
    if key in {
        "model_context_window",
        "model_auto_compact_token_limit",
        "tool_output_token_limit",
    } and isinstance(value, int):
        return str(value)
    return value


def _supports_responses_compaction(model_info: dict[str, Any]) -> bool | None:
    """Read the explicit per-model compaction opt-in from ``model_info``.

    Only an explicit boolean in the model metadata counts. The provider name,
    model name, and gpt version are never consulted.
    """

    for key in (
        SUPPORTS_RESPONSES_COMPACTION_KEY,
        *_SUPPORTS_RESPONSES_COMPACTION_ALIASES,
    ):
        value = model_info.get(key)
        if isinstance(value, bool):
            return value
    return None


def configured_models(config: dict[str, Any]) -> list[dict[str, Any]]:
    providers = _get_mapping(config.get("providers"))
    result: list[dict[str, Any]] = []
    model_list = config.get("model_list")
    if not isinstance(model_list, list):
        return result
    for entry in model_list:
        if not isinstance(entry, dict):
            continue
        params = _get_mapping(entry.get("litellm_params"))
        info = _get_mapping(entry.get("model_info"))
        provider_name = str(info.get("provider") or "").strip()
        provider = _get_mapping(providers.get(provider_name))
        model = str(entry.get("model_name") or "").strip()
        if not model:
            continue
        model_enabled = info.get("x-young-router-model-enabled")
        if not isinstance(model_enabled, bool):
            model_enabled = provider.get("enabled") is not False
        result.append(
            {
                "model": model,
                "provider": provider_name,
                "deployment_id": str(info.get("id") or "").strip(),
                # The key label and the route order are what tells two routes of
                # one public model apart where a surface lists saved routes
                # (the designate menu); neither is credential material.
                "api_key_name": str(info.get("api_key_name") or "").strip(),
                "order": params.get("order"),
                "upstream_model": str(params.get("model") or "").strip(),
                "api_base": str(params.get("api_base") or provider.get("api_base") or "").strip(),
                "upstream_url_surface": str(info.get("upstream_url_surface") or "").strip().lower(),
                "mode": str(info.get("mode") or "").strip().lower(),
                "model_enabled": model_enabled,
                "supports_responses_compaction": _supports_responses_compaction(info),
            }
        )
    return result


def _permission_mode(config: dict[str, Any]) -> str:
    uses_sandbox = "sandbox_mode" in config or "sandbox_workspace_write" in config
    uses_profile = "default_permissions" in config
    if uses_sandbox and uses_profile:
        return "mixed"
    if uses_profile:
        return "profile"
    if uses_sandbox:
        return "legacy"
    return "unset"


def semantic_validation(config: dict[str, Any], auth: dict[str, Any]) -> list[str]:
    """Return user-safe errors for combinations TOML syntax cannot express."""

    errors: list[str] = []
    if "default_permissions" in config and (
        "sandbox_mode" in config or "sandbox_workspace_write" in config
    ):
        errors.append(
            "Permissions conflict: this config contains both Legacy sandbox and Permission profile. Select one in Settings; Apply removes the other."
        )

    sandbox_mode = config.get("sandbox_mode")
    if sandbox_mode is not None and sandbox_mode not in {
        "read-only",
        "workspace-write",
        "danger-full-access",
    }:
        errors.append("sandbox_mode must be read-only, workspace-write, or danger-full-access")
    if "sandbox_workspace_write" in config and not isinstance(
        config.get("sandbox_workspace_write"), dict
    ):
        errors.append("sandbox_workspace_write must be a TOML table or inline object")

    features = config.get("features")
    if features is not None and not isinstance(features, dict):
        errors.append("features must be a TOML table")
    elif isinstance(features, dict):
        for key in SUPPORTED_FEATURE_KEYS:
            if key in features and not isinstance(features[key], bool):
                errors.append(f"features.{key} must be true or false")

    providers = config.get("model_providers")
    if providers is not None and not isinstance(providers, dict):
        errors.append("model_providers must be a TOML table")
    elif isinstance(providers, dict):
        for provider_id, provider in providers.items():
            label = str(provider_id)
            if label.lower() in RESERVED_PROVIDER_IDS:
                errors.append("A custom provider uses a reserved built-in provider id")
            if not isinstance(provider, dict):
                errors.append("Each custom provider must be a TOML table")
                continue
            wire_api = provider.get("wire_api")
            if wire_api is not None and wire_api != "responses":
                errors.append("A custom provider wire_api must be responses")
            has_command_auth = "auth" in provider
            has_env_key = bool(provider.get("env_key"))
            has_bearer = bool(provider.get("experimental_bearer_token"))
            requires_openai_auth = provider.get("requires_openai_auth") is True
            if has_command_auth and (has_env_key or has_bearer or requires_openai_auth):
                errors.append(
                    "A custom provider command auth cannot be combined with env_key, bearer token, or requires_openai_auth"
                )
            if requires_openai_auth and (has_env_key or has_bearer):
                errors.append(
                    "A custom provider requires_openai_auth cannot be combined with env_key or bearer token"
                )
            if has_env_key and has_bearer:
                errors.append(
                    "A custom provider cannot define both env_key and a bearer token"
                )

    servers = config.get("mcp_servers")
    if servers is not None and not isinstance(servers, dict):
        errors.append("mcp_servers must be a TOML table")
    elif isinstance(servers, dict):
        for _, server in servers.items():
            if not isinstance(server, dict):
                errors.append("Each MCP server must be a TOML table")
                continue
            if server.get("command") and server.get("url"):
                errors.append("An MCP server cannot define both command and url")

    if not isinstance(auth, dict):  # parse_auth_text makes this unreachable.
        errors.append("auth.json must be a JSON object")
    return errors


def _provider_auth_mode(provider: dict[str, Any]) -> str:
    if "auth" in provider:
        return "command"
    if provider.get("requires_openai_auth") is True:
        return "openai_auth"
    if provider.get("experimental_bearer_token"):
        return "bearer"
    if provider.get("env_key"):
        return "env_key"
    return "none"


def structured_config(config: dict[str, Any], auth: dict[str, Any]) -> dict[str, Any]:
    structured: dict[str, Any] = {key: _structured_scalar(config, key) for key in CORE_SCALAR_KEYS}
    structured["api_key"] = auth.get("OPENAI_API_KEY") if isinstance(auth.get("OPENAI_API_KEY"), str) else ""

    raw_features = _get_mapping(config.get("features"))
    structured["features"] = {
        key: raw_features.get(key) if isinstance(raw_features.get(key), bool) else None
        for key in SUPPORTED_FEATURE_KEYS
    }
    for key, value in raw_features.items():
        if isinstance(key, str) and key.endswith("_use"):
            structured["features"][key] = value if isinstance(value, bool) else None
    for key in _installed_surface_feature_keys():
        structured["features"].setdefault(key, None)

    sandbox = _get_mapping(config.get("sandbox_workspace_write"))
    structured["permissions"] = {
        "mode": _permission_mode(config),
        "sandbox_mode": _get_text(config.get("sandbox_mode")),
        "approval_policy": config.get("approval_policy"),
        "approvals_reviewer": _get_text(config.get("approvals_reviewer")),
        "default_permissions": _get_text(config.get("default_permissions")),
        "network_access": sandbox.get("network_access") if isinstance(sandbox.get("network_access"), bool) else None,
        "writable_roots": list(sandbox.get("writable_roots"))
        if isinstance(sandbox.get("writable_roots"), list)
        and all(isinstance(item, str) for item in sandbox.get("writable_roots"))
        else None,
    }
    providers: list[dict[str, Any]] = []
    for provider_id, provider in sorted(_get_mapping(config.get("model_providers")).items()):
        if not isinstance(provider, dict):
            continue
        if str(provider_id).lower() in RESERVED_PROVIDER_IDS:
            # A built-in row cannot be saved or deleted through this list, so
            # showing it would leave the form holding a row it cannot round-trip.
            continue
        providers.append(
            {
                "id": str(provider_id),
                "name": _get_text(provider.get("name")) or "",
                "base_url": _get_text(provider.get("base_url")) or "",
                "model_catalog_url": _get_text(provider.get("model_catalog_url")) or "",
                "wire_api": _get_text(provider.get("wire_api")) or "responses",
                "env_key": _get_text(provider.get("env_key")) or "",
                "requires_openai_auth": provider.get("requires_openai_auth")
                if isinstance(provider.get("requires_openai_auth"), bool)
                else False,
                # Tri-state, and absence has to stay absence: this row is what
                # the editor sends back, so collapsing a missing opt-in to
                # ``false`` makes one unrelated provider edit write
                # ``supports_standalone_web_search = false`` and retire Codex's
                # only web tool on a Responses Lite route.  ``null`` removes the
                # key, which for a file that never had it is no change.
                "supports_standalone_web_search": provider.get(
                    "supports_standalone_web_search"
                )
                if isinstance(provider.get("supports_standalone_web_search"), bool)
                else None,
                "auth_mode": _provider_auth_mode(provider),
                # ``null`` distinguishes no command field from an explicitly
                # configured empty string.  It lets a structured list update
                # retain raw-only bearer credentials instead of accidentally
                # interpreting their hidden command field as a request to
                # clear authentication.
                "auth_command": _get_text(_get_mapping(provider.get("auth")).get("command")),
            }
        )
    structured["providers"] = providers

    mcp_servers: list[dict[str, Any]] = []
    for server_id, server in sorted(_get_mapping(config.get("mcp_servers")).items()):
        if not isinstance(server, dict):
            continue
        if server.get("command") and server.get("url"):
            transport = "invalid"
        elif server.get("command"):
            transport = "stdio"
        elif server.get("url"):
            transport = "http"
        else:
            transport = "unknown"
        mcp_servers.append(
            {
                "id": str(server_id),
                "enabled": server.get("enabled") if isinstance(server.get("enabled"), bool) else None,
                "required": server.get("required") if isinstance(server.get("required"), bool) else None,
                "transport": transport,
                "command": _get_text(server.get("command")) or "",
                "url": _get_text(server.get("url")) or "",
                "args": [
                    argument
                    for argument in server.get("args", [])
                    if isinstance(argument, str)
                ]
                if isinstance(server.get("args"), list)
                else [],
                "env": {
                    str(name): str(value)
                    for name, value in (server.get("env") or {}).items()
                    if isinstance(name, str) and isinstance(value, str)
                }
                if isinstance(server.get("env"), dict)
                else {},
            }
        )
    structured["mcp_servers"] = mcp_servers

    def enabled_entries(table_name: str) -> list[dict[str, Any]]:
        entries: list[dict[str, Any]] = []
        for entry_id, entry in sorted(_get_mapping(config.get(table_name)).items()):
            if not isinstance(entry, dict):
                continue
            entries.append(
                {
                    "id": str(entry_id),
                    "enabled": entry.get("enabled") if isinstance(entry.get("enabled"), bool) else None,
                }
            )
        return entries

    structured["plugins"] = enabled_entries("plugins")
    structured["apps"] = enabled_entries("apps")
    structured["agents"] = _get_mapping(config.get("agents"))
    structured["skills"] = sorted(str(key) for key in _get_mapping(config.get("skills")))
    shell_policy = _get_mapping(config.get("shell_environment_policy"))
    history = _get_mapping(config.get("history"))
    agents = _get_mapping(config.get("agents"))
    structured["advanced"] = {
        "shell_environment_inherit": _get_text(shell_policy.get("inherit")),
        "history_persistence": _get_text(history.get("persistence")),
        "agents_max_threads": str(agents["max_threads"])
        if isinstance(agents.get("max_threads"), int)
        else None,
        "agents_max_depth": str(agents["max_depth"])
        if isinstance(agents.get("max_depth"), int)
        else None,
        # file_opener is a core scalar; listing it here too would give the
        # form two controls.  The advanced apply path still accepts it for
        # payloads that already carry it there.
        "mcp_oauth_credentials_store": _get_text(config.get("mcp_oauth_credentials_store")),
    }
    return structured


def _runtime_context(
    config_path: pathlib.Path,
) -> tuple[list[dict[str, Any]], list[str], bool, str, list[str]]:
    warnings: list[str] = []
    try:
        runtime_config = load_yaml(config_path)
        models = configured_models(runtime_config)
        key = local_api_key(runtime_config)
        exposed_models, menu_enabled = local_exposed_models(key, config_path)
    except EditorError as exc:
        # The Codex editor must remain usable to repair an existing Codex file
        # even if the LiteLLM source is temporarily invalid/unavailable.
        models = []
        exposed_models = []
        menu_enabled = False
        key = ""
        warnings.append(str(exc))
    return models, exposed_models, menu_enabled, key, warnings


def editor_payload(
    config: dict[str, Any],
    auth: dict[str, Any],
    *,
    config_text: str | None = None,
    auth_text: str | None = None,
    config_exists: bool | None = None,
    auth_exists: bool | None = None,
    runtime_config_path: pathlib.Path | None = None,
    validation_errors: list[str] | None = None,
    warnings: list[str] | None = None,
) -> dict[str, Any]:
    runtime_path = runtime_config_path or default_config_path()
    models, exposed_models, menu_enabled, local_key, runtime_warnings = _runtime_context(
        runtime_path
    )
    all_warnings = list(warnings or []) + runtime_warnings
    errors = list(validation_errors or [])
    result: dict[str, Any] = {
        "structured": structured_config(config, auth),
        "models": models,
        # ``exposed_models`` is the only source used by the managed Codex
        # catalog.  It is deliberately empty when Young Router is stopped or
        # its authenticated model endpoint is unavailable.
        "exposed_models": exposed_models,
        "young_router_enabled": menu_enabled,
        "local_base_url": local_base_url(runtime_path),
        "local_api_key": local_key,
        "validation_errors": errors,
        "validation_error": errors[0] if errors else None,
        "warnings": all_warnings,
    }
    if config_text is not None:
        result["config_text"] = config_text
    if auth_text is not None:
        result["auth_text"] = auth_text
    if config_exists is not None:
        result["config_exists"] = config_exists
    if auth_exists is not None:
        result["auth_exists"] = auth_exists
    return result


def load_editor(runtime_config_path: pathlib.Path | None = None) -> dict[str, Any]:
    home = codex_home()
    config_path = home / "config.toml"
    auth_path = home / "auth.json"
    config_text, config_exists, _ = _safe_read_text(config_path, "Codex config file")
    auth_text, auth_exists, _ = _safe_read_text(auth_path, "Codex auth file")
    # A missing auth file is presented as an editable empty object rather than
    # an empty string, because auth_text must always be valid JSON on Apply.
    visible_auth_text = auth_text if auth_exists else "{}\n"
    errors: list[str] = []
    try:
        config = parse_toml_text(config_text)
    except EditorError as exc:
        config = {}
        errors.append(str(exc))
    try:
        auth = parse_auth_text(visible_auth_text)
    except EditorError as exc:
        auth = {}
        errors.append(str(exc))
    if not errors:
        errors.extend(semantic_validation(config, auth))
    return editor_payload(
        config,
        auth,
        config_text=config_text,
        auth_text=visible_auth_text,
        config_exists=config_exists,
        auth_exists=auth_exists,
        runtime_config_path=runtime_config_path,
        validation_errors=errors,
    )


def _require_string(payload: dict[str, Any], key: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str):
        raise EditorError(f"{key} must be a string")
    return value


def _require_mapping(value: object, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise EditorError(f"{label} must be an object")
    return value


def _require_list(value: object, label: str) -> list[Any]:
    if not isinstance(value, list):
        raise EditorError(f"{label} must be an array")
    return value


def _patch_optional_string(text: str, path: tuple[str, ...] | None, key: str, value: object) -> str:
    if value is not None and not isinstance(value, str):
        raise EditorError(f"{key} must be a string or null")
    if isinstance(value, str) and ("\n" in value or "\r" in value):
        raise EditorError(f"{key} cannot contain a line break")
    if path is None:
        return remove_top_level_value(text, key) if value is None else set_top_level_value(text, key, value)
    return remove_table_value(text, path, key) if value is None else set_table_value(text, path, key, value)


def _patch_optional_bool(text: str, path: tuple[str, ...] | None, key: str, value: object) -> str:
    if value is not None and not isinstance(value, bool):
        raise EditorError(f"{key} must be true, false, or null")
    if path is None:
        return remove_top_level_value(text, key) if value is None else set_top_level_value(text, key, value)
    return remove_table_value(text, path, key) if value is None else set_table_value(text, path, key, value)


def _remove_provider_auth(text: str, path: tuple[str, ...]) -> str:
    return remove_table(text=remove_table_value(text, path, "auth"), path=path + ("auth",))


def _provider_mapping(text: str, provider_id: str) -> dict[str, Any]:
    return _get_mapping(_get_mapping(parse_toml_text(text).get("model_providers")).get(provider_id))


def _apply_provider_auth_mode(
    text: str, path: tuple[str, ...], provider_id: str, mode: object, item: dict[str, Any]
) -> str:
    if not isinstance(mode, str) or mode not in {
        "none",
        "env_key",
        "openai_auth",
        "command",
        "bearer",
    }:
        raise EditorError("provider auth_mode must be none, env_key, openai_auth, command, or bearer")
    if "auth_command" in item:
        auth_command = item["auth_command"]
        if auth_command is None:
            text = _remove_provider_auth(text, path)
        elif isinstance(auth_command, str):
            text = _apply_provider_auth_command(text, path, provider_id, auth_command)
        else:
            command_data = _require_mapping(auth_command, "provider auth_command")
            if not isinstance(command_data.get("command"), str) or not command_data["command"].strip():
                raise EditorError("provider auth_command.command must be a non-empty string")
            text = set_table_value(text, path, "auth", command_data)
    if mode == "none":
        text = _remove_provider_auth(text, path)
        text = remove_table_value(text, path, "env_key")
        text = remove_table_value(text, path, "experimental_bearer_token")
        return remove_table_value(text, path, "requires_openai_auth")
    if mode == "env_key":
        text = _remove_provider_auth(text, path)
        text = remove_table_value(text, path, "experimental_bearer_token")
        return remove_table_value(text, path, "requires_openai_auth")
    if mode == "openai_auth":
        text = _remove_provider_auth(text, path)
        text = remove_table_value(text, path, "env_key")
        text = remove_table_value(text, path, "experimental_bearer_token")
        return set_table_value(text, path, "requires_openai_auth", True)
    if mode == "command":
        text = remove_table_value(text, path, "env_key")
        text = remove_table_value(text, path, "experimental_bearer_token")
        text = remove_table_value(text, path, "requires_openai_auth")
        if "auth" not in _provider_mapping(text, provider_id):
            raise EditorError("provider command auth needs auth_command")
        return text
    # The bearer value intentionally stays raw-TOML-only.  The user can select
    # this existing mode in the UI, but a new secret is never echoed by the
    # structured response.
    text = _remove_provider_auth(text, path)
    text = remove_table_value(text, path, "env_key")
    text = remove_table_value(text, path, "requires_openai_auth")
    if not _provider_mapping(text, provider_id).get("experimental_bearer_token"):
        raise EditorError("provider bearer auth must be entered in raw TOML")
    return text


def _apply_provider_auth_command(
    text: str, path: tuple[str, ...], provider_id: str, value: object
) -> str:
    """Apply the UI's simple command string without exposing token values."""

    if value is None or value == "":
        return _remove_provider_auth(text, path)
    if not isinstance(value, str) or not value.strip() or "\n" in value or "\r" in value:
        raise EditorError("provider auth_command must be a non-empty single-line string or null")
    text = _remove_provider_auth(text, path)
    text = remove_table_value(text, path, "env_key")
    text = remove_table_value(text, path, "experimental_bearer_token")
    text = remove_table_value(text, path, "requires_openai_auth")
    return set_table_value(text, path, "auth", {"command": value.strip()})


def _apply_provider_patch(text: str, value: object) -> str:
    for index, raw_item in enumerate(_require_list(value, "providers")):
        item = _require_mapping(raw_item, f"providers[{index}]")
        provider_id = item.get("id")
        if not isinstance(provider_id, str) or not provider_id.strip() or "\n" in provider_id or "\r" in provider_id:
            raise EditorError(f"providers[{index}].id must be a non-empty single-line string")
        provider_id = provider_id.strip()
        if provider_id.lower() in RESERVED_PROVIDER_IDS:
            raise EditorError(f"providers[{index}].id is a reserved built-in provider id")
        path = ("model_providers", provider_id)
        if item.get("delete") is True:
            text = remove_table(text, path)
            continue
        existing = _provider_mapping(text, provider_id)
        fields = (
            "name",
            "base_url",
            "wire_api",
            # The catalog address this app serves lives on the provider row, so
            # a patch that rebuilds the row from the projection must carry it;
            # dropping it here left the client on the file pointer after any
            # unrelated edit and made the served address invisible to the form.
            "model_catalog_url",
            "env_key",
            "requires_openai_auth",
            "supports_standalone_web_search",
        )
        for key in fields:
            if key not in item:
                continue
            patch_value = item[key]
            if key in {"requires_openai_auth", "supports_standalone_web_search"}:
                text = _patch_optional_bool(text, path, key, patch_value)
            else:
                text = _patch_optional_string(text, path, key, patch_value)
        # A raw-only bearer provider has no visible command.  Its null is a
        # sentinel meaning “retain the raw token”, whereas a command/other
        # mode may intentionally clear a visible command field.
        retain_bearer = item.get("auth_mode") == "bearer" and item.get("auth_command") is None
        # The native UI uses a plain auth_command string rather than a nested
        # provider auth object.  It is mutually exclusive with the visible
        # env/OpenAI fields, so resolve it after those fields.
        if "auth_command" in item and not retain_bearer:
            text = _apply_provider_auth_command(text, path, provider_id, item["auth_command"])
        elif retain_bearer:
            # Bearer tokens are intentionally raw-TOML-only.  A round-tripped
            # row contains no token and must therefore leave the existing raw
            # value untouched when another visible provider field is edited.
            if not existing.get("experimental_bearer_token"):
                raise EditorError("provider bearer auth must be entered in raw TOML")
        # Apply the selector last.  A full UI row naturally contains the
        # currently rendered ``env_key``/``requires_openai_auth`` fields; the
        # selector must win so changing modes cannot accidentally recreate an
        # invalid combination after its cleanup pass.
        if "auth_mode" in item and not retain_bearer:
            mode_item = dict(item)
            # A string command has already been normalized above.
            if isinstance(mode_item.get("auth_command"), str):
                mode_item.pop("auth_command", None)
            text = _apply_provider_auth_mode(text, path, provider_id, item["auth_mode"], mode_item)
    return text


def _mcp_mapping(text: str, server_id: str) -> dict[str, Any]:
    return _get_mapping(_get_mapping(parse_toml_text(text).get("mcp_servers")).get(server_id))


def _apply_mcp_patch(text: str, value: object) -> str:
    for index, raw_item in enumerate(_require_list(value, "mcp_servers")):
        item = _require_mapping(raw_item, f"mcp_servers[{index}]")
        server_id = item.get("id")
        if not isinstance(server_id, str) or not server_id.strip() or "\n" in server_id or "\r" in server_id:
            raise EditorError(f"mcp_servers[{index}].id must be a non-empty single-line string")
        server_id = server_id.strip()
        path = ("mcp_servers", server_id)
        if item.get("delete") is True:
            text = remove_table(text, path)
            continue
        for key in ("enabled", "required"):
            if key in item:
                text = _patch_optional_bool(text, path, key, item[key])
        for key in ("command", "url", "bearer_token_env_var"):
            if key in item:
                text = _patch_optional_string(text, path, key, item[key])
        if "env" in item:
            env = item["env"]
            if env is None:
                text = remove_table_value(text, path, "env")
            elif isinstance(env, dict) and all(
                isinstance(name, str) and isinstance(value, str)
                for name, value in env.items()
            ):
                text = set_table_value(text, path, "env", env)
            else:
                raise EditorError("mcp server env must be a table of strings or null")
        if "args" in item:
            args = item["args"]
            if args is None:
                text = remove_table_value(text, path, "args")
            elif isinstance(args, list) and all(isinstance(argument, str) for argument in args):
                text = set_table_value(text, path, "args", args)
            else:
                raise EditorError("mcp server args must be an array of strings or null")
        if "transport" not in item:
            continue
        transport = item["transport"]
        if transport not in {"stdio", "http"}:
            raise EditorError("mcp server transport must be stdio or http")
        server = _mcp_mapping(text, server_id)
        if transport == "stdio":
            if not isinstance(server.get("command"), str) or not server["command"].strip():
                raise EditorError("stdio MCP server requires command")
            text = remove_table_value(text, path, "url")
        else:
            if not isinstance(server.get("url"), str) or not server["url"].strip():
                raise EditorError("HTTP MCP server requires url")
            text = remove_table_value(text, path, "command")
            text = remove_table_value(text, path, "args")
    return text


def _apply_enabled_entries_patch(text: str, table: str, value: object) -> str:
    for index, raw_item in enumerate(_require_list(value, table)):
        item = _require_mapping(raw_item, f"{table}[{index}]")
        item_id = item.get("id")
        if not isinstance(item_id, str) or not item_id.strip() or "\n" in item_id or "\r" in item_id:
            raise EditorError(f"{table}[{index}].id must be a non-empty single-line string")
        path = (table, item_id.strip())
        if item.get("delete") is True:
            text = remove_table(text, path)
        elif "enabled" in item:
            text = _patch_optional_bool(text, path, "enabled", item["enabled"])
    return text


def _remove_sandbox_workspace_write(text: str) -> str:
    return remove_table(remove_top_level_value(text, "sandbox_workspace_write"), ("sandbox_workspace_write",))


def _set_sandbox_workspace_value(text: str, key: str, value: object) -> str:
    config = parse_toml_text(text)
    sandbox = config.get("sandbox_workspace_write")
    section = _find_table_section(text, ("sandbox_workspace_write",))
    if section is not None:
        if value is None:
            return remove_table_value(text, ("sandbox_workspace_write",), key)
        return set_table_value(text, ("sandbox_workspace_write",), key, value)
    if sandbox is not None:
        # Re-serializing an inline table would retain its parsed fields but
        # lose comments/formatting.  Keep raw text authoritative for that
        # uncommon form instead of silently altering it.
        raise EditorError(
            "sandbox_workspace_write uses inline TOML; edit the raw TOML instead"
        )
    if value is None:
        return text
    return set_table_value(text, ("sandbox_workspace_write",), key, value)


def _apply_permissions_patch(text: str, value: object) -> str:
    patch = _require_mapping(value, "permissions")
    mode = patch.get("mode")
    if mode is not None and mode not in {"legacy", "profile", "unset"}:
        raise EditorError("permissions.mode must be legacy, profile, or unset")
    if mode == "profile":
        text = remove_top_level_value(text, "sandbox_mode")
        text = _remove_sandbox_workspace_write(text)
        # Switching the mode is itself a complete structured edit.  Do not
        # leave the config in ``unset`` merely because the caller did not also
        # edit the profile name; the segmented mode control sends only this
        # selector.  ``:workspace`` is Codex's built-in profile and is the
        # only safe default when no profile is configured yet.
        if "default_permissions" not in patch:
            current = parse_toml_text(text).get("default_permissions")
            profile = current if isinstance(current, str) and current.strip() else ":workspace"
            text = set_top_level_value(text, "default_permissions", profile)
    elif mode in {"legacy", "unset"}:
        text = remove_top_level_value(text, "default_permissions")
        if mode == "legacy" and "sandbox_mode" not in patch:
            current = parse_toml_text(text).get("sandbox_mode")
            sandbox_mode = current if isinstance(current, str) and current.strip() else "workspace-write"
            text = set_top_level_value(text, "sandbox_mode", sandbox_mode)
    if mode == "unset":
        text = remove_top_level_value(text, "sandbox_mode")
        text = _remove_sandbox_workspace_write(text)

    # Shared approval values work in either mode.
    if "approval_policy" in patch:
        policy = patch["approval_policy"]
        if policy is not None and not isinstance(policy, (str, dict)):
            raise EditorError("approval_policy must be a string, object, or null")
        text = remove_top_level_value(text, "approval_policy") if policy is None else set_top_level_value(text, "approval_policy", policy)
    if "approvals_reviewer" in patch:
        text = _patch_optional_string(text, None, "approvals_reviewer", patch["approvals_reviewer"])
    if "default_permissions" in patch and mode not in {"legacy", "unset"}:
        text = _patch_optional_string(text, None, "default_permissions", patch["default_permissions"])
    if "sandbox_mode" in patch and mode not in {"profile", "unset"}:
        sandbox_mode = patch["sandbox_mode"]
        if sandbox_mode is not None and sandbox_mode not in {
            "read-only",
            "workspace-write",
            "danger-full-access",
        }:
            raise EditorError("sandbox_mode must be read-only, workspace-write, danger-full-access, or null")
        text = remove_top_level_value(text, "sandbox_mode") if sandbox_mode is None else set_top_level_value(text, "sandbox_mode", sandbox_mode)
    if "network_access" in patch and mode not in {"profile", "unset"}:
        network_access = patch["network_access"]
        if network_access is not None and not isinstance(network_access, bool):
            raise EditorError("network_access must be true, false, or null")
        text = _set_sandbox_workspace_value(text, "network_access", network_access)
    if "writable_roots" in patch and mode not in {"profile", "unset"}:
        writable_roots = patch["writable_roots"]
        if writable_roots is not None and (
            not isinstance(writable_roots, list)
            or not all(isinstance(root, str) and root for root in writable_roots)
        ):
            raise EditorError("writable_roots must be an array of non-empty strings or null")
        text = _set_sandbox_workspace_value(text, "writable_roots", writable_roots)
    return text


def _apply_features_patch(text: str, value: object) -> str:
    features = _require_mapping(value, "features")
    for key, flag in features.items():
        if key not in SUPPORTED_FEATURE_KEYS and not (
            isinstance(key, str) and key.endswith("_use")
        ):
            raise EditorError(f"features.{key} is not editable in the structured UI")
        if flag is None:
            text = remove_table_value(text, ("features",), key)
        elif isinstance(flag, bool):
            text = set_table_value(text, ("features",), key, flag)
        else:
            raise EditorError(f"features.{key} must be true, false, or null")
    return text


def _apply_agents_patch(text: str, value: object) -> str:
    agents = _require_mapping(value, "agents")
    allowed = {"max_threads", "max_depth", "job_max_runtime_seconds", "interrupt_message"}
    for key, item in agents.items():
        if key not in allowed:
            raise EditorError(f"agents.{key} is not editable in the structured UI")
        if item is None:
            text = remove_table_value(text, ("agents",), key)
        elif key == "interrupt_message" and isinstance(item, bool):
            text = set_table_value(text, ("agents",), key, item)
        elif key != "interrupt_message" and not isinstance(item, bool) and isinstance(item, int) and item > 0:
            text = set_table_value(text, ("agents",), key, item)
        else:
            raise EditorError(f"agents.{key} has an invalid value")
    return text


def _optional_integer_string(value: object, label: str) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise EditorError(f"{label} must be a positive whole number or null")
    if isinstance(value, int):
        result = value
    elif isinstance(value, str) and re.fullmatch(r"[0-9]+", value.strip()):
        result = int(value.strip())
    else:
        raise EditorError(f"{label} must be a positive whole number or null")
    if result <= 0:
        raise EditorError(f"{label} must be a positive whole number or null")
    return result


def _apply_advanced_patch(text: str, value: object) -> str:
    patch = _require_mapping(value, "advanced")
    allowed = {
        "shell_environment_inherit",
        "history_persistence",
        "agents_max_threads",
        "agents_max_depth",
        "file_opener",
        "mcp_oauth_credentials_store",
    }
    unknown = set(patch).difference(allowed)
    if unknown:
        raise EditorError(f"advanced.{sorted(unknown)[0]} is not editable in the structured UI")
    if "shell_environment_inherit" in patch:
        inherit = patch["shell_environment_inherit"]
        if inherit is not None and inherit not in {"all", "core", "none"}:
            raise EditorError("shell_environment_inherit must be all, core, none, or null")
        text = (
            remove_table_value(text, ("shell_environment_policy",), "inherit")
            if inherit is None
            else set_table_value(text, ("shell_environment_policy",), "inherit", inherit)
        )
    if "history_persistence" in patch:
        persistence = patch["history_persistence"]
        if persistence is not None and persistence not in {"save-all", "none"}:
            raise EditorError("history_persistence must be save-all, none, or null")
        text = (
            remove_table_value(text, ("history",), "persistence")
            if persistence is None
            else set_table_value(text, ("history",), "persistence", persistence)
        )
    for source, target in (("agents_max_threads", "max_threads"), ("agents_max_depth", "max_depth")):
        if source not in patch:
            continue
        integer = _optional_integer_string(patch[source], source)
        text = (
            remove_table_value(text, ("agents",), target)
            if integer is None
            else set_table_value(text, ("agents",), target, integer)
        )
    if "file_opener" in patch:
        file_opener = patch["file_opener"]
        if file_opener is not None and file_opener not in {
            "vscode",
            "vscode-insiders",
            "windsurf",
            "cursor",
            "none",
        }:
            raise EditorError("file_opener has an unsupported value")
        text = (
            remove_top_level_value(text, "file_opener")
            if file_opener is None
            else set_top_level_value(text, "file_opener", file_opener)
        )
    if "mcp_oauth_credentials_store" in patch:
        credentials_store = patch["mcp_oauth_credentials_store"]
        if credentials_store is not None and credentials_store not in {"auto", "file", "keyring"}:
            raise EditorError("mcp_oauth_credentials_store must be auto, file, keyring, or null")
        text = (
            remove_top_level_value(text, "mcp_oauth_credentials_store")
            if credentials_store is None
            else set_top_level_value(text, "mcp_oauth_credentials_store", credentials_store)
        )
    return text


def _selected_litellm_model(
    selection: object, runtime_config_path: pathlib.Path
) -> dict[str, Any]:
    selected = _require_mapping(selection, "litellm_model")
    model = selected.get("model")
    provider = selected.get("provider", "")
    deployment_id = selected.get("deployment_id", "")
    if not isinstance(model, str) or not model.strip():
        raise EditorError("litellm_model.model must be a non-empty string")
    if not isinstance(provider, str) or not isinstance(deployment_id, str):
        raise EditorError("litellm_model provider and deployment_id must be strings")
    candidates = [item for item in configured_models(load_yaml(runtime_config_path)) if item["model"] == model.strip()]
    if provider.strip():
        candidates = [item for item in candidates if item["provider"] == provider.strip()]
    if deployment_id.strip():
        candidates = [item for item in candidates if item["deployment_id"] == deployment_id.strip()]
    if len(candidates) != 1:
        raise EditorError("Select one current LiteLLM provider and model")
    return candidates[0]


def _set_auth_api_key(auth: dict[str, Any], value: object) -> tuple[dict[str, Any], bool]:
    if value is not None and not isinstance(value, str):
        raise EditorError("api_key must be a string or null")
    updated = dict(auth)
    if value is None or value == "":
        changed = "OPENAI_API_KEY" in updated
        updated.pop("OPENAI_API_KEY", None)
        return updated, changed
    if "\n" in value or "\r" in value:
        raise EditorError("api_key cannot contain a line break")
    changed = updated.get("OPENAI_API_KEY") != value
    updated["OPENAI_API_KEY"] = value
    return updated, changed


def _apply_direct_connection_patch(text: str, value: object) -> str:
    """Update the endpoint used by the currently selected direct provider.

    ``openai_base_url`` is intentionally only for Codex's built-in OpenAI
    provider.  A custom provider owns its endpoint below
    ``[model_providers.<id>]``.  Keeping this distinction in the editor
    protocol prevents a UI edit from being valid TOML that Codex never uses.
    """

    connection = _require_mapping(value, "direct_connection")
    unknown = set(connection).difference({"provider", "base_url"})
    if unknown:
        raise EditorError(
            f"direct_connection.{sorted(unknown)[0]} is not editable in the structured UI"
        )
    provider_id = connection.get("provider")
    if not isinstance(provider_id, str) or not provider_id.strip():
        raise EditorError("direct_connection.provider must be a non-empty string")
    if "base_url" not in connection:
        raise EditorError("direct_connection.base_url is required")

    provider_id = provider_id.strip()
    base_url = connection["base_url"]
    if provider_id == "openai":
        return _patch_optional_string(text, None, "openai_base_url", base_url)

    if provider_id in RESERVED_PROVIDER_IDS:
        raise EditorError(
            "The selected built-in provider does not use an editable endpoint URL"
        )

    path = ("model_providers", provider_id)
    if _find_table_section(text, path) is None:
        raise EditorError(
            "Selected custom provider must be defined before changing its endpoint URL"
        )
    return _patch_optional_string(text, path, "base_url", base_url)


def apply_structured_patch(
    config_text: str,
    auth_text: str,
    patch: object,
    runtime_config_path: pathlib.Path,
) -> tuple[str, str, dict[str, Any], dict[str, Any]]:
    """Patch known fields while preserving unrelated TOML and JSON fields."""

    parse_toml_text(config_text)
    auth = parse_auth_text(auth_text)
    patch_data = _require_mapping(patch, "patch")
    result = config_text
    updated_auth = dict(auth)
    auth_changed = False

    selection = patch_data.get("litellm_model")
    if selection is not None:
        selected = _selected_litellm_model(selection, runtime_config_path)
        runtime_config = load_yaml(runtime_config_path)
        current_config = parse_toml_text(result)
        configured_provider = current_config.get("model_provider")
        provider_id = configured_provider.strip() if isinstance(configured_provider, str) else ""
        if (
            not provider_id
            or provider_id == "openai"
            or _find_table_section(result, ("model_providers", provider_id)) is None
        ):
            provider_id = LITELLM_CODEX_PROVIDER_ID
        result = _set_top_level_values(
            result,
            {
                "model_provider": provider_id,
                "model": selected["model"],
                "cli_auth_credentials_store": "file",
            },
        )
        # A LiteLLM selection always uses a custom provider row whose local
        # endpoint is this gateway. Codex 0.153.x derives remote Responses
        # compaction support from the provider display name, so the row name
        # selects the compaction protocol used by NEW tasks:
        #
        # - Default (capability false or unknown): the neutral ``Young Router``
        #   name, so Codex picks its local context-checkpoint summary and the
        #   gateway never receives encrypted signed history on an unverified
        #   route.
        # - Explicit per-model opt-in (``supports_responses_compaction: true``
        #   in the model's ``model_info``): the exact ``OpenAI`` name, which
        #   makes Codex send encrypted remote compaction through the local
        #   gateway; the proxy still capability-probes the actual route before
        #   forwarding signed history (official OpenAI hosts skip the probe).
        #
        # Keep OpenAI auth for the local API key in both cases. This decision
        # is made when the task is created: an already-running task cached its
        # compaction capability and cannot be switched mid-protocol, so old
        # tasks keep their previous provider identity until they are resumed
        # as a new task.
        provider_path = ("model_providers", provider_id)
        result = _patch_optional_string(
            result,
            provider_path,
            "name",
            (
                CODEX_REMOTE_COMPACTION_PROVIDER_NAME
                if selected.get("supports_responses_compaction") is True
                else LITELLM_CODEX_PROVIDER_NAME
            ),
        )
        result = _patch_optional_string(
            result,
            provider_path,
            "base_url",
            local_base_url(),
        )
        result = _patch_optional_string(
            result,
            provider_path,
            "wire_api",
            "responses",
        )
        result = _apply_provider_auth_mode(
            result,
            provider_path,
            provider_id,
            "openai_auth",
            {},
        )
        # This provider is routed through Young Router, whose models inherit
        # Codex's Responses Lite catalog metadata.  That lane never declares
        # the hosted ``web_search`` tool -- its own contract admits only
        # function, custom and client-executed tools -- so clearing this opt-in
        # (which this patch used to do, to prefer hosted search) left every
        # model without any web tool and the agent searching by curling search
        # engines from the shell.  ``supports_standalone_web_search`` is the
        # lane's substitute: it registers Codex's own ``web.run`` executor,
        # which searches without asking the routed station to run a hosted
        # tool.  Keep it on for every LiteLLM selection.
        result = set_table_value(
            result,
            provider_path,
            "supports_standalone_web_search",
            True,
        )
        # The standalone executor inherits Codex's default mode, ``cached``,
        # which registers it with external web access off -- a search tool that
        # cannot reach the live web.  The mode is the only switch that decides
        # this, so the route that opts into the tool also asks for live search.
        result = set_top_level_value(result, "web_search", "live")
        # Older releases force-wrote features.token_budget = true on every
        # LiteLLM selection, which made Codex clear the context window
        # instead of summarizing it. Clean that legacy value up once per
        # CODEX_HOME; explicit later re-enabling is preserved.
        result = _remove_legacy_forced_token_budget(result, runtime_config_path)
        updated_auth, auth_changed = _set_auth_api_key(updated_auth, local_api_key(runtime_config))

    # Provider rows must exist before an atomic provider switch/rename updates
    # the selected direct endpoint. The structured UI can therefore keep the
    # provider table and model_provider reference consistent in one patch.
    if "providers" in patch_data:
        result = _apply_provider_patch(result, patch_data["providers"])
    if "direct_connection" in patch_data:
        result = _apply_direct_connection_patch(result, patch_data["direct_connection"])

    core_patch: dict[str, Any] = {}
    for key in CORE_SCALAR_KEYS:
        if key in patch_data:
            core_patch[key] = patch_data[key]
    for key, value in core_patch.items():
        if value is None:
            result = remove_top_level_value(result, key)
        elif key in {
            "model_context_window",
            "model_auto_compact_token_limit",
            "tool_output_token_limit",
        }:
            numeric_value = _optional_integer_string(value, key)
            result = (
                remove_top_level_value(result, key)
                if numeric_value is None
                else set_top_level_value(result, key, numeric_value)
            )
        elif isinstance(value, (str, int, float, bool)):
            if isinstance(value, str) and ("\n" in value or "\r" in value):
                raise EditorError(f"{key} cannot contain a line break")
            result = set_top_level_value(result, key, value)
        else:
            raise EditorError(f"{key} has an invalid value")
    if "api_key" in patch_data:
        updated_auth, changed = _set_auth_api_key(updated_auth, patch_data["api_key"])
        auth_changed = auth_changed or changed

    if "features" in patch_data:
        result = _apply_features_patch(result, patch_data["features"])
    if "permissions" in patch_data:
        result = _apply_permissions_patch(result, patch_data["permissions"])
    if "mcp_servers" in patch_data:
        result = _apply_mcp_patch(result, patch_data["mcp_servers"])

    if "plugins" in patch_data:
        result = _apply_enabled_entries_patch(result, "plugins", patch_data["plugins"])
    if "apps" in patch_data:
        result = _apply_enabled_entries_patch(result, "apps", patch_data["apps"])
    if "agents" in patch_data:
        result = _apply_agents_patch(result, patch_data["agents"])
    if "advanced" in patch_data:
        advanced_patch = patch_data["advanced"]
        if (
            "file_opener" in patch_data
            and isinstance(advanced_patch, dict)
            and "file_opener" in advanced_patch
        ):
            # file_opener is a core scalar; an older payload that also carries
            # it under advanced must not overwrite the core edit.
            advanced_patch = {
                key: value
                for key, value in advanced_patch.items()
                if key != "file_opener"
            }
        result = _apply_advanced_patch(result, advanced_patch)

    # A structured form represents the complete state of each visible list.
    # Remove only managed entries absent from that form, preserving unknown
    # TOML tables/fields outside the UI rather than replacing whole files.
    if "providers" in patch_data:
        desired_providers = {
            item["id"].strip()
            for item in _require_list(patch_data["providers"], "providers")
            if isinstance(item, dict)
            and isinstance(item.get("id"), str)
            and item.get("delete") is not True
        }
        for provider_id in list(_get_mapping(parse_toml_text(result).get("model_providers"))):
            # Reserved built-in tables are never editable rows, so a full-form
            # save must preserve them rather than treat them as deleted.
            if (
                provider_id not in desired_providers
                and str(provider_id).lower() not in RESERVED_PROVIDER_IDS
            ):
                result = remove_table(result, ("model_providers", str(provider_id)))
    if "mcp_servers" in patch_data:
        desired_servers = {
            item["id"].strip()
            for item in _require_list(patch_data["mcp_servers"], "mcp_servers")
            if isinstance(item, dict)
            and isinstance(item.get("id"), str)
            and item.get("delete") is not True
        }
        for server_id in list(_get_mapping(parse_toml_text(result).get("mcp_servers"))):
            if server_id not in desired_servers:
                result = remove_table(result, ("mcp_servers", str(server_id)))

    if "plugins" in patch_data:
        desired_plugins = {
            item["id"].strip()
            for item in _require_list(patch_data["plugins"], "plugins")
            if isinstance(item, dict)
            and isinstance(item.get("id"), str)
            and item.get("delete") is not True
        }
        for plugin_id in list(_get_mapping(parse_toml_text(result).get("plugins"))):
            if plugin_id not in desired_plugins:
                result = remove_table(result, ("plugins", str(plugin_id)))

    parsed = parse_toml_text(result)
    errors = semantic_validation(parsed, updated_auth)
    if errors:
        raise EditorError("; ".join(errors))
    next_auth_text = (
        json.dumps(updated_auth, ensure_ascii=False, indent=2) + "\n" if auth_changed else auth_text
    )
    # Re-parse the serialized JSON as a final guard against accidental changes
    # to the expected auth-object shape.
    parsed_auth = parse_auth_text(next_auth_text)
    return result, next_auth_text, parsed, parsed_auth


def sync_editor(payload: dict[str, Any], runtime_config_path: pathlib.Path) -> dict[str, Any]:
    config_text = _require_string(payload, "config_text")
    auth_text = _require_string(payload, "auth_text")
    try:
        if "patch" in payload and payload["patch"] is not None:
            config_text, auth_text, config, auth = apply_structured_patch(
                config_text, auth_text, payload["patch"], runtime_config_path
            )
        else:
            config = parse_toml_text(config_text)
            auth = parse_auth_text(auth_text)
            errors = semantic_validation(config, auth)
            if errors:
                raise EditorError("; ".join(errors))
    except EditorError as exc:
        # Text-area edits are intentionally non-fatal: the UI needs the raw
        # draft back so it can preserve the user's work and show a precise,
        # source-safe validation message while Apply stays disabled.  Nothing
        # in this branch reads or writes CODEX_HOME.
        return editor_payload(
            {},
            {},
            config_text=config_text,
            auth_text=auth_text,
            runtime_config_path=runtime_config_path,
            validation_errors=[str(exc)],
        )
    return editor_payload(
        config,
        auth,
        config_text=config_text,
        auth_text=auth_text,
        runtime_config_path=runtime_config_path,
    )


def atomic_write(path: pathlib.Path, data: str, mode: int = 0o600) -> None:
    """Atomically replace one regular file without following a final symlink."""

    label = path.name

    def _error(reason: str) -> Exception:
        if reason == _atomic_io.REASON_SYMLINK:
            return EditorError(f"{label} must not be a symbolic link")
        if reason == _atomic_io.REASON_NOT_REGULAR:
            return EditorError(f"{label} must be a regular file")
        if reason == _atomic_io.REASON_INSPECT:
            return EditorError(f"Could not inspect {label}")
        if reason == _atomic_io.REASON_PARENT:
            return EditorError(f"Could not prepare {label} for writing")
        return EditorError(f"Could not write {label}")

    _atomic_io.atomic_write_text(path, data, mode=mode, error=_error)


def _restore_file(path: pathlib.Path, original: tuple[bool, str, int]) -> None:
    existed, text, mode = original
    if existed:
        atomic_write(path, text, mode)
        return
    _safe_file_state(path, path.name)
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    except OSError:
        raise EditorError(f"Could not restore {path.name}") from None


def atomic_write_editor_files(config_text: str, auth_text: str) -> tuple[pathlib.Path, pathlib.Path]:
    """Commit config/auth together with rollback if either replace fails."""

    home = codex_home()
    config_path = home / "config.toml"
    auth_path = home / "auth.json"
    old_config_text, config_existed, config_mode = _safe_read_text(
        config_path, "Codex config file"
    )
    old_auth_text, auth_existed, auth_mode = _safe_read_text(auth_path, "Codex auth file")
    old_config = (config_existed, old_config_text, config_mode)
    old_auth = (auth_existed, old_auth_text, auth_mode)
    try:
        # Auth first means a brief reader sees a usable credential for either
        # the old or new config, never a new config with stale credentials.
        atomic_write(auth_path, auth_text, 0o600)
        atomic_write(config_path, config_text, 0o600)
    except Exception:
        # Best effort restoration is intentionally performed for both paths:
        # an OS error can occur after os.replace but before the caller sees a
        # successful return.  Preserve the original modes on rollback, and
        # undo in the reverse of the write order.
        restoration_error: Exception | None = None
        for target, original in (
            (config_path, old_config),
            (auth_path, old_auth),
        ):
            try:
                _restore_file(target, original)
            except Exception as exc:  # pragma: no cover - catastrophic FS path
                restoration_error = exc
        if restoration_error is not None:
            raise EditorError("Could not apply Codex configuration or restore its previous files") from None
        raise
    return config_path, auth_path


def apply_editor(payload: dict[str, Any], runtime_config_path: pathlib.Path) -> dict[str, Any]:
    config_text = _require_string(payload, "config_text")
    auth_text = _require_string(payload, "auth_text")
    config = parse_toml_text(config_text)
    auth = parse_auth_text(auth_text)
    errors = semantic_validation(config, auth)
    if errors:
        raise EditorError("; ".join(errors))
    config_path, auth_path = atomic_write_editor_files(config_text, auth_text)
    result = editor_payload(
        config,
        auth,
        config_text=config_text,
        auth_text=auth_text,
        runtime_config_path=runtime_config_path,
    )
    # This IPC response goes directly to the password-bearing editor, which
    # needs both exact texts to establish its post-Apply disk baseline.  The
    # command is intentionally called with logCommand:false; status/errors
    # never include raw auth data.
    result.update(
        {
            "applied": True,
            "config_path": str(config_path),
            "auth_path": str(auth_path),
        }
    )
    return result


def _read_json_stdin() -> dict[str, Any]:
    try:
        payload = json.loads(sys.stdin.read())
    except json.JSONDecodeError as exc:
        raise EditorError(f"Editor request is not valid JSON (line {exc.lineno}, column {exc.colno})") from None
    if not isinstance(payload, dict):
        raise EditorError("Editor request must be a JSON object")
    return payload


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Configure Codex through Young Router.")
    parser.add_argument("command", choices=("load", "sync", "apply-editor"))
    parser.add_argument("--config", default=str(default_config_path()))
    args = parser.parse_args(argv)
    runtime_config_path = pathlib.Path(args.config).expanduser()
    try:
        if args.command == "load":
            print(json.dumps(load_editor(runtime_config_path), ensure_ascii=False))
            return 0
        if args.command == "sync":
            print(json.dumps(sync_editor(_read_json_stdin(), runtime_config_path), ensure_ascii=False))
            return 0
        print(json.dumps(apply_editor(_read_json_stdin(), runtime_config_path), ensure_ascii=False))
        return 0
    except EditorError as exc:
        print(f"Codex config editor failed: {exc}", file=sys.stderr)
        return 1
    except Exception:
        # Do not stringify an arbitrary exception: parser/OS libraries may
        # include a source fragment or a value from auth.json.
        print("Codex config editor failed: could not update configuration", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
