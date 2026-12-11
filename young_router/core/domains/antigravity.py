"""Antigravity App and CLI settings exposed as an external client.

Antigravity reads its Enterprise Gateway from ``~/.gemini/config/config.json``.
This domain writes that file's gateway block and keeps every other key exactly
as the client left it.

The gateway itself is this app's proxy, in the ``openai`` wire protocol:
Antigravity then calls ``/v1/chat/completions`` for turns and
``/v1/models?format=antigravity`` for its picker.  The picker's windows and
reasoning variants come from the same routing document as every other client;
this domain only starts the client on an id the proxy's catalog publishes,
preferring the model's middle reasoning level.

The gateway keeps at most 32 catalog entries, so a roster above that uses the
native-catalog bridge instead.  The bridge starts a standalone loopback proxy
and points Antigravity's login shell at it with ``CLOUD_CODE_URL``; it does not
patch or re-sign ``app.asar``, but that native path keeps Google sign-in.  The
two integrations are mutually exclusive: the bridge replaces the client's
inference endpoint, and the gateway mode is removed before it is installed.
"""

from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
import stat
from collections.abc import Mapping, Sequence
from typing import Any, Literal

from ... import antigravity_addon, antigravity_catalog
from ..model_contexts import ModelContextRegistry, default_context_cache_path
from ..persistence import (
    PersistenceError,
    atomic_write_json,
    atomic_write_text,
    read_bytes,
    read_json,
)
from ._shared import (
    DomainError,
    _action_name,
    _app_state_root,
    _default_provider_config_path,
    _mapping,
)
from ._shared_api import local_proxy_endpoint


DOMAIN_NAME = "antigravity"
STATE_FILE_NAME = "antigravity-gateway.json"
PRIMARY_DOCUMENT = "config"
NATIVE_MODELS_DOCUMENT = "custom_models"
_DOCUMENTS = (PRIMARY_DOCUMENT, NATIVE_MODELS_DOCUMENT)
_JSON_DOCUMENT_NAMES = {
    PRIMARY_DOCUMENT: ("config", "config.json", "primary"),
    NATIVE_MODELS_DOCUMENT: (NATIVE_MODELS_DOCUMENT, antigravity_addon.CONFIG_FILE),
}
_FILE_LABELS = {
    PRIMARY_DOCUMENT: "Antigravity settings",
    NATIVE_MODELS_DOCUMENT: antigravity_addon.CONFIG_FILE,
}

#: How the native bridge's own loopback service is observed.  Only the native
#: catalog depends on it: the gateway is the App's own HTTP client.  The value
#: is an observation from the addon's own status, never derived from a pid or a
#: port this domain guessed.
BRIDGE_SERVICE_UNKNOWN = "unknown"
BRIDGE_SERVICE_RUNNING = "running"
BRIDGE_SERVICE_STOPPED = "stopped"


def _home() -> Path:
    return Path.home()


def default_settings_path() -> Path:
    """The file Antigravity reads on every platform's home directory."""

    return _home() / ".gemini" / "config" / "config.json"


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


def _editor_text(value: object) -> str:
    if not isinstance(value, str):
        raise DomainError("Antigravity editor text must be text")
    return value


def _json_document(text: str) -> dict[str, Any] | None:
    try:
        value = json.loads(text) if text.strip() else {}
    except (json.JSONDecodeError, UnicodeError):
        return None
    return value if isinstance(value, dict) else None


def _rendered(value: Mapping[str, Any]) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2, sort_keys=False) + "\n"


def _same_url(left: object, right: str) -> bool:
    return isinstance(left, str) and left.strip().rstrip("/") == right.strip().rstrip("/")


class AntigravitySettingsDomain:
    """Draft ``gateway``/``models`` settings for the Antigravity App and CLI."""

    name = DOMAIN_NAME
    documents = frozenset(_DOCUMENTS)

    def __init__(
        self,
        runtime_config_path: Path | str | None = None,
        *,
        settings_path: Path | str | None = None,
        runtime_settings_path: Path | str | None = None,
        runtime_root: Path | str | None = None,
    ) -> None:
        self.runtime_config_path = (
            Path(runtime_config_path).expanduser()
            if runtime_config_path is not None
            else _default_provider_config_path()
        )
        self.settings_path = (
            Path(settings_path).expanduser() if settings_path is not None else default_settings_path()
        )
        self.runtime_settings_path = (
            Path(runtime_settings_path).expanduser() if runtime_settings_path is not None else None
        )
        self.app_state_root = _app_state_root(
            runtime_root, runtime_settings_path, runtime_config_path
        )
        self.state_path = self.app_state_root / STATE_FILE_NAME
        self.native_data_dir = antigravity_addon.DEFAULT_DATA_DIR
        self._gateway_catalog_overflow = 0
        self._bridge_service = BRIDGE_SERVICE_UNKNOWN
        self.revision = 0
        self._stash: dict[str, Any] = {}
        self._raw: dict[str, Any] = {}
        self._draft: dict[str, Any] = {}
        self._baseline_bytes: dict[str, bytes | None] = {}
        self.reload()

    # -- paths and reading -------------------------------------------------

    def _path(self, document: str) -> Path:
        if document == PRIMARY_DOCUMENT:
            return self.settings_path
        if document == NATIVE_MODELS_DOCUMENT:
            return self.native_data_dir / antigravity_addon.CONFIG_FILE
        raise DomainError("The requested Antigravity document is unavailable")

    def _document_for_name(self, value: object) -> str:
        if not isinstance(value, str) or not value.strip():
            raise DomainError("An Antigravity document is required")
        name = value.strip()
        for document, spellings in _JSON_DOCUMENT_NAMES.items():
            if name in spellings:
                return document
        raise DomainError("The requested Antigravity document is unavailable")

    def _read_document(self, document: str) -> tuple[str, bytes | None, bool]:
        path = self._path(document)
        try:
            data = read_bytes(path)
        except PersistenceError:
            raise DomainError("The Antigravity settings could not be read") from None
        if data is None:
            return "", None, False
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            raise DomainError("The Antigravity settings must be UTF-8") from None
        return text, data, True

    def _load_document(self, document: str) -> dict[str, Any]:
        text, data, exists = self._read_document(document)
        self._baseline_bytes[document] = data
        state = {
            f"{document}_text": text,
            f"{document}_exists": exists,
            f"{document}_delete": False,
        }
        self._raw.update(state)
        return state

    def _load(self) -> None:
        for document in _DOCUMENTS:
            self._load_document(document)
        try:
            loaded = read_json(self.state_path, default={})
        except PersistenceError:
            loaded = {}
        remembered = loaded.get(PRIMARY_DOCUMENT) if isinstance(loaded, dict) else None
        self._stash = (
            {PRIMARY_DOCUMENT: dict(remembered)}
            if isinstance(remembered, Mapping)
            else {}
        )

    def reload(self) -> dict[str, Any]:
        self._load()
        self._draft = copy.deepcopy(self._raw)
        self.revision += 1
        return self.snapshot()

    def raw_text(
        self,
        document: object = PRIMARY_DOCUMENT,
        *,
        include_sensitive: bool = True,
    ) -> str:
        selected = self._document_for_name(document)
        if selected == NATIVE_MODELS_DOCUMENT and not self._raw.get("custom_models_exists"):
            raise DomainError("The Antigravity model file does not exist")
        return _text(self._draft.get(f"{selected}_text"))

    def baseline_text(self, document: object = PRIMARY_DOCUMENT) -> str:
        selected = self._document_for_name(document)
        return _text(self._raw.get(f"{selected}_text"))

    # -- projection --------------------------------------------------------

    def _effective_local_endpoint(self) -> tuple[str, str]:
        try:
            base, key = local_proxy_endpoint(self.runtime_config_path)
        except Exception:
            return "", ""
        return antigravity_catalog.gateway_origin(base), key

    def _gateway_and_models(self, payload: Mapping[str, Any], document: str) -> tuple[dict[str, Any], dict[str, Any]]:
        value = _json_document(_text(payload.get(f"{document}_text")))
        if not isinstance(value, dict):
            return {}, {}
        gateway = value.get("gateway")
        models = value.get("models")
        return (
            dict(gateway) if isinstance(gateway, Mapping) else {},
            dict(models) if isinstance(models, Mapping) else {},
        )

    def _has_local_gateway(self) -> bool:
        payload = self._draft
        gateway, _models = self._gateway_and_models(payload, PRIMARY_DOCUMENT)
        origin, _key = self._effective_local_endpoint()
        return bool(origin) and gateway.get("enabled") is True and _same_url(
            gateway.get("url"), origin
        )

    def _uses_managed_gateway(self) -> bool:
        """Whether both gateway identity halves are the ones this app writes."""

        origin, key = self._effective_local_endpoint()
        if not origin or not key:
            return False
        gateway, models = self._gateway_and_models(self._raw, PRIMARY_DOCUMENT)
        return (
            gateway.get("enabled") is True
            and _same_url(gateway.get("url"), origin)
            and gateway.get("wireProtocol") == antigravity_catalog.GATEWAY_WIRE_PROTOCOL
            and gateway.get("apiKey") == key
            and _same_url(models.get("listSource"), antigravity_catalog.catalog_url(origin))
        )

    def _validation_errors(self, payload: Mapping[str, Any] | None = None) -> list[str]:
        source = self._draft if payload is None else payload
        errors: list[str] = []
        for document in _DOCUMENTS:
            if source.get(f"{document}_delete") is True:
                continue
            text = _text(source.get(f"{document}_text"))
            if document == NATIVE_MODELS_DOCUMENT:
                if text != self._raw.get(f"{document}_text"):
                    try:
                        antigravity_addon.parse_model_document(text)
                    except antigravity_addon.AddonError as exc:
                        errors.append(str(exc))
                continue
            value = _json_document(text)
            if value is None:
                errors.append(f"{_FILE_LABELS[document]} is not a JSON object")
                continue
            gateway = value.get("gateway")
            if gateway is not None and not isinstance(gateway, Mapping):
                errors.append(f"{_FILE_LABELS[document]}.gateway must be an object")
            elif isinstance(gateway, Mapping):
                if "enabled" in gateway and not isinstance(gateway.get("enabled"), bool):
                    errors.append(f"{_FILE_LABELS[document]}.gateway.enabled must be true or false")
                if "url" in gateway and not isinstance(gateway.get("url"), str):
                    errors.append(f"{_FILE_LABELS[document]}.gateway.url must be text")
                if "apiKey" in gateway and not isinstance(gateway.get("apiKey"), str):
                    errors.append(f"{_FILE_LABELS[document]}.gateway.apiKey must be text")
                if "wireProtocol" in gateway and not isinstance(gateway.get("wireProtocol"), str):
                    errors.append(f"{_FILE_LABELS[document]}.gateway.wireProtocol must be text")
            models = value.get("models")
            if models is not None and not isinstance(models, Mapping):
                errors.append(f"{_FILE_LABELS[document]}.models must be an object")
            elif isinstance(models, Mapping):
                if "defaultModelId" in models and not isinstance(models.get("defaultModelId"), str):
                    errors.append(f"{_FILE_LABELS[document]}.models.defaultModelId must be text")
                if "listSource" in models and not isinstance(models.get("listSource"), str):
                    errors.append(f"{_FILE_LABELS[document]}.models.listSource must be text")
                if "list" in models and not isinstance(models.get("list"), list):
                    errors.append(f"{_FILE_LABELS[document]}.models.list must be an array")
        return errors

    # -- native-catalog bridge --------------------------------------------

    def _api_mode(self) -> str:
        if self._uses_managed_gateway():
            return "gateway"
        if antigravity_addon.env_installed(self.native_data_dir):
            return "native"
        return "off"

    def _require_clean_draft(self) -> None:
        if self._draft != self._raw:
            raise DomainError("Apply or discard the Antigravity settings before switching the API")

    def _install_bridge(self, entries: Sequence[Mapping[str, object]]) -> None:
        root = antigravity_addon.bridge_root()
        if root is None or not antigravity_addon.available(root):
            raise DomainError("The Antigravity bridge is not bundled with this build")
        source = antigravity_addon.official_app()
        if source is None:
            raise DomainError("Antigravity is not installed")
        # The gateway and the environment route replace the same client
        # setting. A save made by the gateway mode is taken back before the
        # environment block is written.
        if self._has_local_gateway():
            self._commit_gateway()
        antigravity_addon.install_env(root, source, self.native_data_dir, entries)
        self._draft.update(self._load_document(NATIVE_MODELS_DOCUMENT))

    def _remove_bridge(self) -> None:
        data = self.native_data_dir
        if not antigravity_addon.env_present(data):
            return
        root = antigravity_addon.bridge_root()
        if root is None or not antigravity_addon.available(root):
            raise DomainError("The Antigravity bridge is not bundled with this build")
        antigravity_addon.remove_env(root, data)
        self._draft.update(self._load_document(NATIVE_MODELS_DOCUMENT))

    def _commit_gateway(self, *, default_model: str | None = None) -> None:
        stash = copy.deepcopy(self._stash)
        try:
            if default_model is not None:
                self._stage_local_api(default_model)
                self._remove_bridge()
            else:
                self._stage_leave_local_api()
            self.apply()
        except Exception:
            self._draft = copy.deepcopy(self._raw)
            self._stash = stash
            raise

    def _set_api(self, enabled: bool) -> None:
        self._require_clean_draft()
        try:
            if enabled:
                catalog = antigravity_addon.read_router_catalog(self.runtime_config_path)
                assert catalog is not None  # Explicit enable also accepts the configured routes.
                registry = self._registry()
                entries = catalog.native_models(registry)
                if not entries:
                    raise DomainError(
                        "Young Router exposes no models for Antigravity",
                        code="antigravity_catalog_unavailable",
                    )
                if len(entries) > antigravity_catalog.MAX_CATALOG_ENTRIES:
                    self._install_bridge(entries)
                else:
                    model = antigravity_catalog.default_model_id(catalog.names, registry=registry, facts=catalog.facts)
                    self._commit_gateway(default_model=model)
            else:
                self._remove_bridge()
                if self._has_local_gateway():
                    self._commit_gateway()
            self._gateway_catalog_overflow = 0
            self._bridge_service = (
                BRIDGE_SERVICE_RUNNING if self._api_mode() == "native" else BRIDGE_SERVICE_UNKNOWN
            )
        except antigravity_addon.AddonError as exc:
            raise DomainError(str(exc), code=exc.code) from None

    def refresh_model_list(self) -> Literal["unchanged", "projected", "written"]:
        """Reconcile our files with an answered listing without switching modes.

        A native bridge whose service went away while the session stayed up is
        reconciled here too: the login agent that starts it is a one-shot, so
        nothing else revives it, and the App would silently fall back to
        Google's own rows on its next launch.  The observation is the service's
        own status command; a start is attempted only when it reports that
        nothing answers.
        """

        mode = self._api_mode()
        if mode == "off" or self._draft != self._raw:
            return "unchanged"
        bridge_changed = False
        if mode == "native":
            bridge_changed = self._note_bridge_service(self._observe_bridge_service())
        catalog = antigravity_addon.read_router_catalog(self.runtime_config_path, live_only=True)
        if catalog is None:
            # A proxy that hasn't answered is different from an empty catalog.
            return "projected" if bridge_changed else "unchanged"
        registry = self._registry()
        entries = catalog.native_models(registry)
        if mode == "native":
            previous = self._baseline_bytes[NATIVE_MODELS_DOCUMENT]
            antigravity_addon.write_models(self._path(NATIVE_MODELS_DOCUMENT), entries)
            self._draft.update(self._load_document(NATIVE_MODELS_DOCUMENT))
            if self._baseline_bytes[NATIVE_MODELS_DOCUMENT] == previous:
                return "projected" if bridge_changed else "unchanged"
            self.revision += 1
            return "written"

        _gateway, models = self._gateway_and_models(self._raw, PRIMARY_DOCUMENT)
        current = _text(models.get("defaultModelId"))
        default = antigravity_catalog.default_model_id(
            catalog.names, registry=registry, facts=catalog.facts, current=current,
        )
        if default != current:
            try:
                self._stage_default_model(default)
                self.apply()
            except Exception:
                self._draft = copy.deepcopy(self._raw)
                raise
        count = len(entries)
        overflow = count if count > antigravity_catalog.MAX_CATALOG_ENTRIES else 0
        observation_changed = self._gateway_catalog_overflow != overflow
        if observation_changed:
            self._gateway_catalog_overflow = overflow
            self.revision += 1
        if default != current:
            return "written"
        return "projected" if observation_changed or bridge_changed else "unchanged"

    def _observe_bridge_service(self) -> str:
        """Ask the addon whether its service answers, starting it when it does not."""

        if antigravity_addon.official_app() is None:
            # The App that reads the catalog is gone; the pane already reports
            # that, and starting a proxy nothing can use would only hide it.
            return BRIDGE_SERVICE_UNKNOWN
        root = antigravity_addon.bridge_root()
        if root is None or not antigravity_addon.available(root):
            return BRIDGE_SERVICE_STOPPED
        try:
            antigravity_addon.ensure_service(root, self.native_data_dir)
        except antigravity_addon.AddonError:
            return BRIDGE_SERVICE_STOPPED
        return BRIDGE_SERVICE_RUNNING

    def _note_bridge_service(self, value: str) -> bool:
        if value == self._bridge_service:
            return False
        self._bridge_service = value
        self.revision += 1
        return True

    def snapshot(self) -> dict[str, Any]:
        payload = self._draft
        gateway, models = self._gateway_and_models(payload, PRIMARY_DOCUMENT)
        origin, _key = self._effective_local_endpoint()
        errors = self._validation_errors()
        warnings: list[str] = []
        if not errors and gateway.get("enabled") is True and not gateway.get("url"):
            warnings.append("Antigravity gateway is enabled but has no URL")
        api_mode = self._api_mode()
        return {
            "domain": DOMAIN_NAME,
            "revision": self.revision,
            "config_exists": bool(payload.get("config_exists")),
            "custom_models_exists": bool(self._raw.get("custom_models_exists")),
            "api_mode": api_mode,
            "bridge_service": self._bridge_service if api_mode == "native" else BRIDGE_SERVICE_UNKNOWN,
            "gateway_catalog_overflow": self._gateway_catalog_overflow if api_mode == "gateway" else 0,
            "client_available": antigravity_addon.official_app() is not None,
            "gateway_enabled": gateway.get("enabled") is True,
            "gateway_url": origin if _same_url(gateway.get("url"), origin) else "",
            "default_model": models.get("defaultModelId") if isinstance(models.get("defaultModelId"), str) else "",
            "list_source": models.get("listSource") if isinstance(models.get("listSource"), str) else "",
            "raw_editor_available": True,
            "validation_errors": errors,
            "warnings": warnings,
        }

    def draft_state(self) -> object:
        return {
            **{f"{document}_text": _text(self._draft.get(f"{document}_text")) for document in _DOCUMENTS},
            "config_delete": bool(self._draft.get("config_delete")),
        }

    # -- catalog and local API --------------------------------------------

    def _registry(self) -> ModelContextRegistry:
        return ModelContextRegistry(
            runtime_config_path=self.runtime_config_path,
            runtime_settings_path=self.runtime_settings_path,
            cache_path=default_context_cache_path(self.app_state_root),
            refresh_enabled=False,
        )

    def _configured_names(self) -> list[str]:
        """The model names Antigravity may choose, live first.

        The live authenticated listing is the same visibility the catalog view
        will serve, so a route that exists in the document but is not currently
        exposed cannot become a default id the App cannot resolve.  A stopped
        proxy falls back to the document, exactly as the Codex catalog does
        when its own endpoint is unavailable.
        """

        try:
            from .. import codex_config

            document = codex_config.load_yaml(self.runtime_config_path)
            key = codex_config.local_api_key(document)
            names, available = codex_config.local_exposed_models(key, self.runtime_config_path)
            if available and names:
                return names
            return codex_config.configured_exposed_models(document)
        except Exception:
            return []

    def _stashed(self, document: str) -> dict[str, Any] | None:
        value = self._stash.get(document)
        return dict(value) if isinstance(value, Mapping) else None

    def _remember_block(self, document: str, value: Mapping[str, Any], *, existed: bool) -> None:
        if self._stashed(document) is not None:
            return
        gateway = value.get("gateway")
        models = value.get("models")
        self._stash[document] = {
            "existed": existed,
            "gateway": copy.deepcopy(gateway) if isinstance(gateway, Mapping) else None,
            "models": copy.deepcopy(models) if isinstance(models, Mapping) else None,
        }

    def _draft_config(self) -> dict[str, Any]:
        value = _json_document(_text(self._draft.get("config_text")))
        if value is None:
            raise DomainError("Antigravity settings are not a JSON object")
        return value

    def _stage_local_api(self, default_model: str) -> None:
        origin, key = self._effective_local_endpoint()
        if not origin or not key:
            raise DomainError("The local proxy's address and key could not be read")
        list_source = antigravity_catalog.catalog_url(origin)
        value = self._draft_config()
        previous_gateway = value.get("gateway")
        previous_models = value.get("models")
        ours = (
            isinstance(previous_gateway, Mapping)
            and _same_url(previous_gateway.get("url"), origin)
            and previous_gateway.get("apiKey") == key
        )
        if not ours:
            self._remember_block(PRIMARY_DOCUMENT, value, existed=bool(self._draft.get("config_exists")))
        gateway = dict(previous_gateway) if ours else {}
        gateway.update(
            enabled=True, url=origin, apiKey=key, wireProtocol=antigravity_catalog.GATEWAY_WIRE_PROTOCOL,
        )
        models = dict(previous_models) if ours and isinstance(previous_models, Mapping) else {}
        models.pop("list", None)
        models["defaultModelId"] = default_model
        models["listSource"] = list_source
        value.update(gateway=gateway, models=models)
        self._draft.update(config_text=_rendered(value), config_exists=True, config_delete=False)
        self.revision += 1

    def _restore_block(self, document: str, value: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        stashed = self._stashed(document)
        if stashed is None:
            return value, False
        for key in ("gateway", "models"):
            if stashed.get(key) is None:
                value.pop(key, None)
            else:
                value[key] = copy.deepcopy(stashed[key])
        return value, bool(stashed.get("existed") is False and not value)

    def _stage_leave_local_api(self) -> None:
        value = self._draft_config()
        if self._stashed(PRIMARY_DOCUMENT) is not None:
            value, delete = self._restore_block(PRIMARY_DOCUMENT, value)
        else:
            # Only the local gateway can be removed without a saved original.
            delete = False
            gateway = value.get("gateway")
            origin, key = self._effective_local_endpoint()
            if (
                isinstance(gateway, Mapping)
                and origin
                and _same_url(gateway.get("url"), origin)
                and gateway.get("apiKey") == key
            ):
                value.pop("gateway", None)
                value.pop("models", None)
        self._draft.update(config_text=_rendered(value), config_delete=delete)
        self.revision += 1

    def _set_default_model(self, value: object) -> None:
        model = value.strip() if isinstance(value, str) else ""
        if not model:
            raise DomainError("A model is required")
        names = self._configured_names()
        entries = antigravity_catalog.gateway_entries(names, registry=self._registry()) if names else []
        if entries and model not in {str(entry.get("modelId")) for entry in entries}:
            raise DomainError("The selected model is not in Antigravity's catalog")
        self._stage_default_model(model)
        self.revision += 1

    def _stage_default_model(self, model: str) -> None:
        value = self._draft_config()
        existing = value.get("models")
        models = dict(existing) if isinstance(existing, Mapping) else {}
        if model:
            models["defaultModelId"] = model
        else:
            models.pop("defaultModelId", None)
        value["models"] = models
        self._draft["config_text"] = _rendered(value)

    def dispatch(self, action: str, payload: object | None = None) -> dict[str, Any]:
        name = _action_name(action)
        data = _mapping(payload or {})
        if name in {"set_raw", "setraw"}:
            document = self._document_for_name(data.get("document"))
            text = data.get("text", data.get("raw_json", ""))
            self._draft[f"{document}_text"] = _editor_text(text)
            self._draft[f"{document}_delete"] = False
        elif name == "antigravity_api_set":
            enabled = data.get("enabled")
            if not isinstance(enabled, bool):
                raise DomainError("The Antigravity API switch requires an on or off value")
            self._set_api(enabled)
            self.revision += 1
            return {"applied": True, **self.snapshot()}
        elif name in {"set_default_model", "setdefaultmodel"}:
            self._set_default_model(data.get("model"))
        elif name in {"reset", "cancel", "reload", "restore_defaults"}:
            self._draft = copy.deepcopy(self._raw)
        else:
            raise DomainError("The requested Antigravity action is unavailable")
        self.revision += 1
        return self.snapshot()

    def validate(self, payload: object | None = None) -> dict[str, Any]:
        data = _mapping(payload) if payload is not None else self._draft
        errors = self._validation_errors(data)
        return {
            "valid": not errors,
            "issues": [
                {"path": DOMAIN_NAME, "code": "invalid_json", "message": message, "severity": "error"}
                for message in errors
            ],
        }

    def _disk_bytes(self, document: str) -> bytes | None:
        try:
            return read_bytes(self._path(document))
        except PersistenceError:
            raise DomainError("The Antigravity settings could not be read") from None

    def apply(self, payload: object | None = None) -> dict[str, Any]:
        if payload is not None:
            data = _mapping(payload)
            for document in _DOCUMENTS:
                field = f"{document}_text"
                if field in data:
                    self._draft[field] = _editor_text(data[field])
        validation = self.validate()
        if not validation["valid"]:
            raise DomainError(validation["issues"][0]["message"])
        changed = [
            document for document in _DOCUMENTS
            if self._draft.get(f"{document}_delete") is True
            or self._draft.get(f"{document}_text") != self._raw.get(f"{document}_text")
        ]
        for document in changed:
            if self._disk_bytes(document) != self._baseline_bytes.get(document):
                raise DomainError("Antigravity settings changed on disk; reload and try again")
        written: list[str] = []
        for document in changed:
            path = self._path(document)
            if self._draft.get(f"{document}_delete") is True:
                try:
                    path.unlink()
                except FileNotFoundError:
                    pass
                except OSError:
                    raise DomainError(
                        f"{_FILE_LABELS[document]} could not be removed",
                        code="antigravity_settings_save_failed",
                    ) from None
                written.append(document)
                continue
            text = _text(self._draft.get(f"{document}_text"))
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                atomic_write_text(path, text)
            except (OSError, PersistenceError) as exc:
                raise DomainError(
                    str(exc) if isinstance(exc, PersistenceError) else f"{_FILE_LABELS[document]} could not be written",
                    code="antigravity_settings_save_failed",
                ) from None
            written.append(document)
        if PRIMARY_DOCUMENT in written:
            self._persist_gateway_restore_data()
        self._load()
        self._draft = copy.deepcopy(self._raw)
        self.revision += 1
        return {"applied": True, **self.snapshot(), "written": written}

    def _persist_gateway_restore_data(self) -> None:
        origin, key = self._effective_local_endpoint()
        gateway, _models = self._gateway_and_models(self._draft, PRIMARY_DOCUMENT)
        still_ours = bool(origin) and _same_url(gateway.get("url"), origin) and gateway.get("apiKey") == key
        if still_ours and self._stash:
            try:
                self.state_path.parent.mkdir(parents=True, exist_ok=True)
                atomic_write_json(self.state_path, self._stash)
            except OSError:
                # The gateway itself is written; only the memory of what to
                # restore is unavailable.  Leaving is still possible from the
                # block this app recognises by its own address and key.
                pass
        elif not still_ours:
            try:
                self.state_path.unlink()
            except FileNotFoundError:
                pass
            except OSError:
                pass
            self._stash = {}

    # -- external files ----------------------------------------------------

    def client_files(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for document in _DOCUMENTS:
            path = self._path(document)
            try:
                details = path.lstat()
                exists = stat.S_ISREG(details.st_mode)
            except OSError:
                exists = False
            if document == NATIVE_MODELS_DOCUMENT and not exists:
                continue
            rows.append(
                {
                    "id": f"{DOMAIN_NAME}.{document}",
                    "client": DOMAIN_NAME,
                    "domain": DOMAIN_NAME,
                    "document": document,
                    "name": path.name,
                    "path": str(path),
                    "language": "json",
                    "exists": exists,
                }
            )
        return rows

    def persistence_paths(self) -> tuple[Path, ...]:
        return (*[self._path(document) for document in _DOCUMENTS], self.state_path)

    def external_disk_state(self) -> dict[str, bool]:
        changed = False
        for document in _DOCUMENTS:
            try:
                current = self._disk_bytes(document)
            except DomainError:
                return {"changed": True}
            if current != self._baseline_bytes.get(document):
                changed = True
        return {"changed": changed}

    def external_disk_identity(self) -> str:
        digest = hashlib.sha256()
        for document in _DOCUMENTS:
            data = self._disk_bytes(document)
            digest.update(document.encode("utf-8"))
            digest.update(b"\0" if data is None else data)
        return digest.hexdigest()

    def rebase_external_disk(self) -> dict[str, Any]:
        return self.reload()


__all__ = [
    "AntigravitySettingsDomain",
    "DOMAIN_NAME",
    "default_settings_path",
]
