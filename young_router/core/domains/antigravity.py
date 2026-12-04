"""Antigravity App and CLI settings staged as an external client.

Antigravity reads its Enterprise Gateway from ``~/.gemini/config/config.json``.
This domain writes that file's gateway block and keeps every other key exactly
as the client left it.

The gateway itself is this app's proxy, in the ``openai`` wire protocol:
Antigravity then calls ``/v1/chat/completions`` for turns and
``/v1/models?format=antigravity`` for its picker.  The picker's windows and
reasoning variants come from the same routing document as every other client;
this domain only starts the client on an id the proxy's catalog publishes,
preferring the model's middle reasoning level.
"""

from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
import stat
from collections.abc import Mapping
from typing import Any

from ... import antigravity_catalog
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
_DOCUMENTS = (PRIMARY_DOCUMENT,)
_JSON_DOCUMENT_NAMES = {
    PRIMARY_DOCUMENT: ("config", "config.json", "primary"),
}
_FILE_LABELS = {
    PRIMARY_DOCUMENT: "Antigravity settings",
}


def _home() -> Path:
    return Path.home()


def default_settings_path() -> Path:
    """The file Antigravity reads on every platform's home directory."""

    return _home() / ".gemini" / "config" / "config.json"


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


def _staged_text(value: object) -> str:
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
    """Staged ``gateway``/``models`` settings for the Antigravity App and CLI."""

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
        self.revision = 0
        self._stash: dict[str, Any] = {}
        self._raw: dict[str, Any] = {}
        self._draft: dict[str, Any] = {}
        self._baseline_bytes: dict[str, bytes | None] = {}
        self.reload()

    # -- paths and reading -------------------------------------------------

    def _path(self, document: str) -> Path:
        if document != PRIMARY_DOCUMENT:
            raise DomainError("The requested Antigravity document is unavailable")
        return self.settings_path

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

    def _load(self) -> dict[str, Any]:
        config_text, config_bytes, config_exists = self._read_document(PRIMARY_DOCUMENT)
        self._baseline_bytes = {PRIMARY_DOCUMENT: config_bytes}
        self._raw = {
            "config_text": config_text,
            "config_exists": config_exists,
            "config_delete": False,
        }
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
        return copy.deepcopy(self._raw)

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

    def uses_local_api(self) -> bool:
        payload = self._draft
        gateway, _models = self._gateway_and_models(payload, PRIMARY_DOCUMENT)
        origin, _key = self._effective_local_endpoint()
        return bool(origin) and gateway.get("enabled") is True and _same_url(
            gateway.get("url"), origin
        )

    def uses_yrapi_api(self) -> bool:
        """Whether both gateway identity halves are the ones this app writes."""

        payload = self._draft
        origin, key = self._effective_local_endpoint()
        if not origin or not key:
            return False
        expected_list = antigravity_catalog.catalog_url(origin)
        for document in _DOCUMENTS:
            value = _json_document(_text(payload.get(f"{document}_text")))
            if value is None:
                return False
            gateway = value.get("gateway")
            models = value.get("models")
            if not isinstance(gateway, Mapping) or not isinstance(models, Mapping):
                return False
            if (
                gateway.get("enabled") is not True
                or not _same_url(gateway.get("url"), origin)
                or gateway.get("wireProtocol") != antigravity_catalog.GATEWAY_WIRE_PROTOCOL
                or gateway.get("apiKey") != key
                or not _same_url(models.get("listSource"), expected_list)
            ):
                return False
        return True

    def _validation_errors(self, payload: Mapping[str, Any] | None = None) -> list[str]:
        source = self._draft if payload is None else payload
        errors: list[str] = []
        for document in _DOCUMENTS:
            if source.get(f"{document}_delete") is True:
                continue
            text = _text(source.get(f"{document}_text"))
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

    def snapshot(self) -> dict[str, Any]:
        payload = self._draft
        gateway, models = self._gateway_and_models(payload, PRIMARY_DOCUMENT)
        origin, _key = self._effective_local_endpoint()
        errors = self._validation_errors()
        warnings: list[str] = []
        if not errors and gateway.get("enabled") is True and not gateway.get("url"):
            warnings.append("Antigravity gateway is enabled but has no URL")
        return {
            "domain": DOMAIN_NAME,
            "revision": self.revision,
            "config_exists": bool(payload.get("config_exists")),
            "uses_local_api": self.uses_local_api(),
            "uses_yrapi_api": self.uses_yrapi_api(),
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
            "config_text": _text(self._draft.get("config_text")),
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

    def _catalog_default_model(self, preferred: object = None) -> str:
        names = self._configured_names()
        if not names:
            raise DomainError("Young Router exposes no models for Antigravity")
        entries = antigravity_catalog.catalog_entries(names, registry=self._registry())
        if not entries:
            raise DomainError("Young Router exposes no models for Antigravity")
        if isinstance(preferred, str) and preferred.strip():
            wanted = preferred.strip()
            for entry in entries:
                if entry.get("modelId") == wanted:
                    return wanted
            raise DomainError("The selected model is not in Antigravity's catalog")
        return antigravity_catalog.default_model_id(names, registry=self._registry())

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

    def _stage_local_api(self, preferred: object = None) -> None:
        origin, key = self._effective_local_endpoint()
        if not origin or not key:
            raise DomainError("The local proxy's address and key could not be read")
        default_model = self._catalog_default_model(preferred)
        list_source = antigravity_catalog.catalog_url(origin)
        for document in _DOCUMENTS:
            text = _text(self._draft.get(f"{document}_text"))
            value = _json_document(text)
            if value is None:
                raise DomainError(f"{_FILE_LABELS[document]} is not a JSON object")
            self._remember_block(
                document,
                value,
                existed=bool(self._draft.get(f"{document}_exists")),
            )
            previous_gateway = value.get("gateway")
            previous_models = value.get("models")
            ours = (
                isinstance(previous_gateway, Mapping)
                and _same_url(previous_gateway.get("url"), origin)
                and previous_gateway.get("apiKey") == key
            )
            gateway = copy.deepcopy(previous_gateway) if ours and isinstance(previous_gateway, Mapping) else {}
            gateway.update(
                {
                    "enabled": True,
                    "url": origin,
                    "apiKey": key,
                    "wireProtocol": antigravity_catalog.GATEWAY_WIRE_PROTOCOL,
                }
            )
            models = copy.deepcopy(previous_models) if ours and isinstance(previous_models, Mapping) else {}
            models.pop("list", None)
            models["defaultModelId"] = default_model
            models["listSource"] = list_source
            value["gateway"] = gateway
            value["models"] = models
            self._draft[f"{document}_text"] = _rendered(value)
            self._draft[f"{document}_exists"] = True
            self._draft[f"{document}_delete"] = False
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
        for document in _DOCUMENTS:
            text = _text(self._draft.get(f"{document}_text"))
            value = _json_document(text)
            if value is None:
                raise DomainError(f"{_FILE_LABELS[document]} is not a JSON object")
            stashed = self._stashed(document)
            delete = False
            if stashed is not None:
                value, delete = self._restore_block(document, value)
            else:
                # No remembered gateway: this app's block is the only one it
                # may remove.  A foreign gateway is the user's own and stays.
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
            self._draft[f"{document}_text"] = _rendered(value)
            self._draft[f"{document}_delete"] = delete
        self.revision += 1

    def _set_default_model(self, value: object) -> None:
        model = value.strip() if isinstance(value, str) else ""
        if not model:
            raise DomainError("A model is required")
        names = self._configured_names()
        entries = antigravity_catalog.catalog_entries(names, registry=self._registry()) if names else []
        if entries and model not in {str(entry.get("modelId")) for entry in entries}:
            raise DomainError("The selected model is not in Antigravity's catalog")
        for document in _DOCUMENTS:
            text = _text(self._draft.get(f"{document}_text"))
            value_map = _json_document(text)
            if value_map is None:
                raise DomainError(f"{_FILE_LABELS[document]} is not a JSON object")
            models = value_map.get("models")
            models = dict(models) if isinstance(models, Mapping) else {}
            models["defaultModelId"] = model
            value_map["models"] = models
            self._draft[f"{document}_text"] = _rendered(value_map)
        self.revision += 1

    def dispatch(self, action: str, payload: object | None = None) -> dict[str, Any]:
        name = _action_name(action)
        data = _mapping(payload or {})
        if name in {"set_raw", "setraw"}:
            document = self._document_for_name(data.get("document"))
            text = data.get("text", data.get("raw_json", ""))
            self._draft[f"{document}_text"] = _staged_text(text)
            self._draft[f"{document}_delete"] = False
        elif name in {"use_local_api", "uselocalapi"}:
            self._stage_local_api(data.get("model"))
        elif name in {"leave_local_api", "leavelocalapi"}:
            self._stage_leave_local_api()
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
            if "config_text" in data:
                self._draft["config_text"] = _staged_text(data["config_text"])
        validation = self.validate()
        if not validation["valid"]:
            raise DomainError(validation["issues"][0]["message"])
        for document in _DOCUMENTS:
            if self._disk_bytes(document) != self._baseline_bytes.get(document):
                raise DomainError("Antigravity settings changed on disk; reload and try again")
        written: list[str] = []
        for document in _DOCUMENTS:
            path = self._path(document)
            if self._draft.get(f"{document}_delete") is True:
                try:
                    path.unlink()
                except FileNotFoundError:
                    pass
                except OSError:
                    raise DomainError(f"{_FILE_LABELS[document]} could not be removed") from None
                written.append(document)
                continue
            text = _text(self._draft.get(f"{document}_text"))
            # An untouched document is not rewritten.  Without this, editing
            # one file would create the other one as an empty JSON document
            # the client then starts reading as its whole settings.
            if text == _text(self._raw.get(f"{document}_text")):
                continue
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                atomic_write_text(path, text)
            except OSError:
                raise DomainError(f"{_FILE_LABELS[document]} could not be written") from None
            written.append(document)
        # A remembered gateway is only discarded when this write no longer
        # leaves this app's gateway in the document.  Editing an unrelated key
        # while connected must keep the stash that the switch's off position
        # returns to.
        origin, key = self._effective_local_endpoint()
        still_ours = False
        for document in _DOCUMENTS:
            value = _json_document(_text(self._draft.get(f"{document}_text")))
            gateway = value.get("gateway") if isinstance(value, dict) else None
            if (
                isinstance(gateway, Mapping)
                and origin
                and _same_url(gateway.get("url"), origin)
                and gateway.get("apiKey") == key
            ):
                still_ours = True
                break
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
        self._load()
        self._draft = copy.deepcopy(self._raw)
        self.revision += 1
        return {"applied": True, **self.snapshot(), "written": written}

    # -- external files ----------------------------------------------------

    def client_files(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for document, file_name in ((PRIMARY_DOCUMENT, "config.json"),):
            path = self._path(document)
            try:
                details = path.lstat()
                exists = stat.S_ISREG(details.st_mode)
            except OSError:
                exists = False
            rows.append(
                {
                    "id": f"{DOMAIN_NAME}.{document}",
                    "client": DOMAIN_NAME,
                    "domain": DOMAIN_NAME,
                    "document": document,
                    "name": file_name,
                    "path": str(path),
                    "language": "json",
                    "exists": exists,
                }
            )
        return rows

    def persistence_paths(self) -> tuple[Path, ...]:
        return (self.settings_path, self.state_path)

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
