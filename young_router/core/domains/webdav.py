"""WebDAV staged settings domain."""

from __future__ import annotations

import copy
import hashlib
from pathlib import Path
import stat
from contextlib import AbstractContextManager, nullcontext
from collections.abc import Mapping
from typing import Any, Callable

from ..persistence import PersistenceError, atomic_write_json, atomic_write_text
from ..security import REDACTED, safe_exception_message
from ._shared import (
    DomainError,
    _action_name,
    _default_provider_config_path,
    _default_webdav_enabled_path,
    _default_webdav_status_path,
    _file_bytes,
    _mapping,
    _safe_problem,
    _same_file,
)

_SETTINGS_FIELDS = (
    "url",
    "username",
    "password",
    "sync_interval_minutes",
    "timeout_seconds",
)
_SETTINGS_ALIASES = {
    "sync_interval": "sync_interval_minutes",
    "timeout": "timeout_seconds",
}
#: Fields a form or a package from an earlier version names but this version
#: does not store.  They are dropped instead of refused: an imported package
#: from that version must not fail over a field nothing reads.  ``remote_name``
#: is one of them: the remote file has one name, produced by the WebDAV core,
#: so a stored or staged choice is read as that name rather than written back.
_SETTINGS_RETIRED = ("sync_direction", "direction", "remote_name")
_RETAINED_PASSWORD = "__YOUNG_ROUTER_RETAIN_EXISTING__"

#: The documents a stopped sync can offer for comparison, one per synced file.
#: The pane names a document id, never a path; Core maps it back to the file its
#: own sync targets already own.
REVIEW_DOCUMENTS = {
    "config": "config.yaml",
    "disabled_models": "config.disabled-models.yaml",
    "relay_accounts": "relay-accounts.json",
}


def _settings_updates(data: Mapping[str, Any]) -> dict[str, Any]:
    """One settings payload, under the names this domain stores.

    Shared by the stage path and the probe candidate so the form's field names
    and the probe's names cannot drift.
    """

    source = data.get("settings", data.get("values", data))
    updates = _mapping(source, "WebDAV settings")
    updates = {_SETTINGS_ALIASES.get(key, key): value for key, value in updates.items()}
    for key in _SETTINGS_RETIRED:
        updates.pop(key, None)
    unknown = set(updates).difference(set(_SETTINGS_FIELDS) | {"enabled", "clear_password"})
    if unknown:
        raise DomainError("WebDAV settings contain an unsupported field")
    return updates


class WebDAVSettingsDomain:
    """Staged WebDAV settings using the existing WebDAV core client."""

    name = "webdav"
    # Core lends this domain's single writer lane only around the remote
    # collection probes.  The probe's result and status file remain serialized
    # with WebDAV edits after the network call returns.
    _io_gate: Callable[[], AbstractContextManager[None]] = staticmethod(nullcontext)
    #: The documents this domain can show for a side-by-side comparison.
    review_documents = tuple(REVIEW_DOCUMENTS)

    def __init__(
        self,
        settings_path: Path | str | None = None,
        *,
        enabled_path: Path | str | None = None,
        status_path: Path | str | None = None,
        config_path: Path | str | None = None,
        state_path: Path | str | None = None,
        conflict_path: Path | str | None = None,
    ):
        from ...webdav import core as webdav_core

        self.settings_path = Path(settings_path).expanduser() if settings_path else webdav_core.default_settings_file()
        self.enabled_path = Path(enabled_path).expanduser() if enabled_path else _default_webdav_enabled_path(self.settings_path)
        self.status_path = Path(status_path).expanduser() if status_path else _default_webdav_status_path(self.settings_path)
        self.config_path = Path(config_path).expanduser() if config_path else _default_provider_config_path()
        self.state_path = Path(state_path).expanduser() if state_path else webdav_core.default_state_file()
        self.conflict_path = Path(conflict_path).expanduser() if conflict_path else webdav_core.default_conflict_file()
        self._raw_settings: dict[str, Any] = {}
        self._draft_settings: dict[str, Any] = {}
        self._raw_enabled = False
        self._draft_enabled = False
        self._baseline_settings: bytes | None = None
        self._baseline_enabled: bool = False
        self._last_probe = "unknown"
        self._conflict_cache: dict[str, Any] | None = None
        self._conflict_cache_identity: object = object()
        self._status_cache: dict[str, Any] | None = None
        self._status_cache_identity: object = object()
        self._sync_state_cache: dict[str, str] | None = None
        self._sync_state_cache_identity: object = object()
        self.revision = 0
        self.reload()

    def bind_io_gate(self, gate: Callable[[], AbstractContextManager[None]]) -> None:
        self._io_gate = gate

    @staticmethod
    def _settings_raw(settings: object) -> dict[str, Any]:
        return {
            "url": str(getattr(settings, "url", "")),
            "username": str(getattr(settings, "username", "")),
            "password": str(getattr(settings, "password", "")),
            "sync_interval_minutes": getattr(settings, "sync_interval_minutes", 30),
            "timeout_seconds": getattr(settings, "timeout_seconds", 30),
        }

    def _enabled(self) -> bool:
        try:
            details = self.enabled_path.lstat()
        except FileNotFoundError:
            return False
        except OSError:
            raise DomainError("WebDAV enablement state is unavailable") from None
        if stat.S_ISLNK(details.st_mode) or not stat.S_ISREG(details.st_mode):
            raise DomainError("WebDAV enablement state is unavailable")
        return True

    def _load(self) -> tuple[dict[str, Any], bool, bytes | None]:
        from ...webdav import core as webdav_core

        try:
            baseline = _file_bytes(self.settings_path)
            settings = webdav_core.load_settings(self.settings_path)
            enabled = self._enabled()
        except DomainError:
            raise
        except Exception as exc:
            raise _safe_problem(exc, "WebDAV settings could not be loaded") from None
        return self._settings_raw(settings), enabled, baseline

    def _settings(self, raw: Mapping[str, Any] | None = None) -> Any:
        from ...webdav import core as webdav_core

        try:
            return webdav_core._settings_from_raw(dict(raw or self._draft_settings))
        except Exception as exc:
            raise _safe_problem(exc, "WebDAV settings are invalid") from None

    def sync_settings(self, *, committed: bool = False) -> Any:
        """Return private settings; the timer uses the saved connection."""

        raw = self._load()[0] if committed else None
        settings = self._settings(raw)
        if not settings.configured:
            raise DomainError("WebDAV is not configured")
        return settings

    def login_coordination_settings(self) -> Any:
        """Return the committed connection used for shared relay recovery.

        The enable marker can outlive a cleared WebDAV form (for example after
        an older install or a partial settings cleanup). An empty URL means
        WebDAV is not in use, so local relay recovery must remain independent of
        it. A configured connection still goes through the normal error path so
        an enabled but unreachable sync service cannot authorize a competing
        automatic password login.
        """
        raw, enabled, _baseline = self._load()
        if not enabled:
            return None
        settings = self._settings(raw)
        return settings if settings.configured else None

    def snapshot(self) -> dict[str, Any]:
        settings = self._settings()
        sanitized = settings.sanitized()
        password_present = bool(self._draft_settings.get("password"))
        return {
            "domain": self.name,
            "revision": self.revision,
            "enabled": self._draft_enabled,
            "configured": bool(settings.configured),
            # This snapshot backs the local settings editor, so the URL must
            # round-trip exactly instead of using the log-safe redacted form.
            # Password remains presence-only below.
            "url": str(self._draft_settings.get("url", "")),
            "username": sanitized["username"],
            "remote_name": sanitized["remote_name"],
            "sync_interval_minutes": sanitized["sync_interval_minutes"],
            "sync_interval": sanitized["sync_interval_minutes"],
            "timeout_seconds": sanitized["timeout_seconds"],
            "timeout": sanitized["timeout_seconds"],
            # The Core projection redacts this field again; its only purpose
            # is to give the summary a presence bit without carrying a value.
            "password": REDACTED if password_present else "",
            "password_configured": password_present,
            "last_probe": self._last_probe,
            # When the last sync (push, pull, or smart sync) finished, so the
            # pane can state it next to the button that runs one.  The sync
            # state file stays Core's: only its stamp and action travel here.
            "last_sync": self._last_sync(),
            # The outcome recorded for the most recent run, automatic or not.
            # A window that opens after a failed automatic sync has no result
            # of its own, so the pane reads this to say why the stamp stopped.
            "last_result": self._last_result(),
            # The remote side of a sync that stopped because both ends changed.
            # The pane offers the comparison from this, and reads the two texts
            # through the versioned editor channel -- never through a snapshot.
            "conflict": self.conflict_summary(),
        }

    def conflict_summary(self) -> dict[str, Any] | None:
        """What is waiting to be compared and chosen, or ``None``.

        Only metadata travels here: which file differs, whether each side has
        it at all, and when the remote side was recorded.  The texts stay
        behind the editor lease.

        A snapshot is read many times a second, so the answer is computed once
        per change on disk: the record's identity plus every synced file's,
        never on the poll itself.  Reading three documents per poll would put
        the configuration's own size on the window's refresh path.
        """

        from ...webdav import core as webdav_core

        targets = webdav_core.sync_targets(self.config_path)
        identity = (
            self._disk_identity_of(self.conflict_path),
            tuple(self._disk_identity_of(path) for _name, path, _required, _required_key in targets),
        )
        if self._conflict_cache_identity == identity:
            return self._conflict_cache
        record = webdav_core.read_conflict_record(self.conflict_path)
        summary: dict[str, Any] | None = None
        if record is not None:
            local_paths = {name: path for name, path, _required, _required_key in targets}
            files: list[dict[str, Any]] = []
            for document, name in REVIEW_DOCUMENTS.items():
                local_bytes = _file_bytes(local_paths[name]) if name in local_paths else None
                remote_text = record["files"].get(name)
                remote_bytes = remote_text.encode("utf-8") if isinstance(remote_text, str) else None
                files.append(
                    {
                        "name": document,
                        "changed": local_bytes != remote_bytes,
                        "local_present": local_bytes is not None,
                        "remote_present": remote_bytes is not None,
                    }
                )
            summary = {
                "at": record["recorded_at"],
                "remote_at": record["remote_created_at"],
                # A record written without texts (a bundle too large to keep)
                # still names the choice, but there is nothing to draw: the
                # pane states that instead of a diff against an empty side.
                "comparable": bool(record["files"]),
                "files": files,
            }
        self._conflict_cache_identity = identity
        self._conflict_cache = summary
        return summary

    @staticmethod
    def _disk_identity_of(path: Path) -> tuple[int, int] | None:
        """A file's cheap identity: enough to notice a change, never a read."""

        try:
            details = path.stat()
        except OSError:
            return None
        return (details.st_mtime_ns, details.st_size)

    def _conflict_files(self) -> dict[str, str]:
        from ...webdav import core as webdav_core

        record = webdav_core.read_conflict_record(self.conflict_path)
        if record is None:
            raise DomainError("There is no stopped sync to compare")
        return record["files"]

    def review_document(self, document: str) -> str:
        """This Mac's copy of one synced file, for the conflict comparison."""

        from ...webdav import core as webdav_core

        name = REVIEW_DOCUMENTS.get(document)
        if name is None:
            raise DomainError("The requested document is unavailable")
        for archive_name, path, _required, _required_key in webdav_core.sync_targets(self.config_path):
            if archive_name != name:
                continue
            try:
                return path.read_text(encoding="utf-8") if path.exists() else ""
            except OSError:
                raise DomainError("The requested document is unavailable") from None
        raise DomainError("The requested document is unavailable")

    def review_baseline(self, document: str) -> str:
        """The remote copy of the same file, kept aside when the sync stopped."""

        name = REVIEW_DOCUMENTS.get(document)
        if name is None:
            raise DomainError("The requested document is unavailable")
        return self._conflict_files().get(name, "")

    def _last_result(self) -> dict[str, Any] | None:
        """The status file's last run: action, outcome, and when it checked."""

        from ...webdav import core as webdav_core

        # A snapshot is read many times a second and the status file changes
        # only when a run finishes, so the parsed answer is kept until the file
        # does: re-reading it per poll would put that cost on the window's
        # refresh path.
        identity = self._disk_identity_of(self.status_path)
        if self._status_cache_identity == identity:
            return self._status_cache
        result: dict[str, Any] | None = None
        try:
            status = webdav_core.read_status_file(self.status_path)
        except Exception:
            status = {}
        checked_at = status.get("checked_at")
        if isinstance(checked_at, str) and checked_at.strip():
            action = status.get("action")
            code = status.get("code")
            result = {
                "action": action if isinstance(action, str) else "",
                "ok": status.get("ok") is True,
                # Why a failed run stopped: the pane states the cause and the step
                # that clears it, so "failed" alone never reaches the reader.
                "code": code if isinstance(code, str) else "",
                "at": checked_at,
            }
        self._status_cache_identity = identity
        self._status_cache = result
        return result

    def _last_sync(self) -> dict[str, str] | None:
        from ...webdav import core as webdav_core

        # Kept by file identity for the same reason as the status file above:
        # the sync state is rewritten only when a run records a new baseline.
        identity = self._disk_identity_of(self.state_path)
        if self._sync_state_cache_identity == identity:
            return self._sync_state_cache
        result: dict[str, str] | None = None
        try:
            state = webdav_core.load_sync_state(self.state_path)
        except Exception:
            state = {}
        updated_at = state.get("updated_at")
        action = state.get("action")
        if isinstance(updated_at, str) and updated_at.strip():
            result = {"at": updated_at, "action": action if isinstance(action, str) else ""}
        self._sync_state_cache_identity = identity
        self._sync_state_cache = result
        return result

    def draft_state(self) -> object:
        return {
            "enabled": self._draft_enabled,
            "settings": copy.deepcopy(self._draft_settings),
        }

    def _probe_candidate(self, values: object) -> dict[str, Any]:
        """What a settings-form probe should test: the form over what is saved.

        The form never carries the password — the native secure field stages it
        through Core — so the candidate keeps whatever password the domain
        currently holds.  The candidate is built, probed, and dropped: a test
        must not save the values it tests.
        """

        updates = _settings_updates({"values": values})
        candidate = copy.deepcopy(self._draft_settings)
        for key in _SETTINGS_FIELDS:
            if key in updates and key != "password":
                candidate[key] = updates[key]
        return candidate

    def _patch(self, data: Mapping[str, Any]) -> None:
        updates = _settings_updates(data)
        draft = copy.deepcopy(self._draft_settings)
        for key in _SETTINGS_FIELDS:
            if key not in updates:
                continue
            value = updates[key]
            if key == "password" and value == _RETAINED_PASSWORD:
                continue
            draft[key] = value
        if updates.get("clear_password") is True:
            draft["password"] = ""
        if "enabled" in updates:
            self._draft_enabled = bool(updates["enabled"])
        self._settings(draft)
        self._draft_settings = draft

    def dispatch(self, action: str, payload: object | None = None) -> dict[str, Any]:
        name = _action_name(action)
        data = _mapping(payload or {})
        if name in {"set", "patch", "replace", "set_raw", "setraw"}:
            self._patch(data)
        elif name in {"clear_password", "clearpassword"}:
            self._draft_settings["password"] = ""
        elif name in {"enable", "webdav_enable"}:
            self._draft_enabled = True
        elif name in {"disable", "webdav_disable"}:
            self._draft_enabled = False
        elif name in {"restore_defaults", "defaults"}:
            self._draft_settings = {
                "url": "",
                "username": "",
                "password": "",
                "sync_interval_minutes": 30,
                "timeout_seconds": 30,
            }
            self._draft_enabled = False
        elif name in {"reset", "cancel", "reload"}:
            self._draft_settings = copy.deepcopy(self._raw_settings)
            self._draft_enabled = self._raw_enabled
        else:
            raise DomainError("The requested WebDAV action is unavailable")
        self.revision += 1
        return self.snapshot()

    def secret_present(self, field: str, target: str | None = None) -> bool:
        if field != "password" or target is not None:
            raise DomainError("The requested secret field is unavailable")
        return bool(self._draft_settings.get("password"))

    def stage_secret(self, field: str, target: str | None, value: str) -> None:
        if field != "password" or target is not None:
            raise DomainError("The requested secret field is unavailable")
        draft = copy.deepcopy(self._draft_settings)
        draft["password"] = value
        self._settings(draft)
        self._draft_settings = draft
        self.revision += 1

    def validate(self, payload: object | None = None) -> dict[str, Any]:
        try:
            raw = self._draft_settings
            enabled = self._draft_enabled
            if payload is not None:
                data = _mapping(payload)
                raw = copy.deepcopy(raw)
                updates = _mapping(data.get("settings", data.get("values", data)), "WebDAV settings")
                raw.update({key: value for key, value in updates.items() if key in raw})
                enabled = bool(updates.get("enabled", enabled))
            settings = self._settings(raw)
            if enabled and not settings.configured:
                raise DomainError("WebDAV URL is required before enabling sync")
        except DomainError:
            return {"valid": False, "errors": ["WebDAV settings are invalid"]}
        return {"valid": True, "errors": []}

    def _write_enabled(self, enabled: bool) -> None:
        if enabled:
            try:
                atomic_write_text(self.enabled_path, "1\n")
            except PersistenceError as exc:
                raise DomainError(safe_exception_message(exc)) from None
            return
        try:
            details = self.enabled_path.lstat()
        except FileNotFoundError:
            return
        except OSError:
            raise DomainError("WebDAV enablement state could not be saved") from None
        if stat.S_ISLNK(details.st_mode) or not stat.S_ISREG(details.st_mode):
            raise DomainError("WebDAV enablement state could not be saved")
        try:
            self.enabled_path.unlink()
        except OSError:
            raise DomainError("WebDAV enablement state could not be saved") from None

    def apply(self, payload: object | None = None) -> dict[str, Any]:
        from ...webdav import core as webdav_core

        if payload is not None:
            data = _mapping(payload)
            if data:
                self._patch(data)
        validation = self.validate()
        if not validation["valid"]:
            raise DomainError("WebDAV settings are invalid")
        if not _same_file(self.settings_path, self._baseline_settings) or self._enabled() != self._baseline_enabled:
            raise DomainError("WebDAV settings changed on disk; reload and try again")
        settings = self._settings()
        try:
            # Save through the owning module so URL normalization and the
            # established on-disk format stay centralized.
            webdav_core.save_settings(self.settings_path, settings)
            self._write_enabled(self._draft_enabled)
        except DomainError:
            raise
        except Exception as exc:
            raise _safe_problem(exc, "WebDAV settings could not be saved") from None
        self.reload()
        return {"applied": True, **self.snapshot()}

    def _disk_baseline(self) -> tuple[bytes | None, bool]:
        return _file_bytes(self.settings_path), self._enabled()

    @staticmethod
    def _disk_identity(settings: bytes | None, enabled: bool) -> str:
        digest = hashlib.sha256()
        digest.update(b"present\\0" if settings is not None else b"missing\\0")
        if settings is not None:
            digest.update(settings)
        digest.update(b"enabled\\1" if enabled else b"enabled\\0")
        return digest.hexdigest()

    def external_disk_state(self) -> dict[str, bool]:
        """Compare both settings and enablement files with their baseline."""

        settings, enabled = self._disk_baseline()
        return {
            "changed": settings != self._baseline_settings or enabled != self._baseline_enabled,
            "exists": settings is not None,
        }

    def external_disk_identity(self) -> str:
        settings, enabled = self._disk_baseline()
        return self._disk_identity(settings, enabled)

    def rebase_external_disk(self) -> dict[str, Any]:
        """Accept external files as the Apply baseline while retaining the draft."""

        self._baseline_settings, self._baseline_enabled = self._disk_baseline()
        self.revision += 1
        return self.snapshot()

    def reload(self) -> dict[str, Any]:
        settings, enabled, baseline = self._load()
        self._raw_settings = copy.deepcopy(settings)
        self._draft_settings = copy.deepcopy(settings)
        self._raw_enabled = enabled
        self._draft_enabled = enabled
        self._baseline_settings = baseline
        self._baseline_enabled = enabled
        self.revision += 1
        return self.snapshot()

    def export(self, *, include_sensitive: bool = False) -> dict[str, Any]:
        if include_sensitive:
            return {"domain": self.name, "settings": copy.deepcopy(self._draft_settings), "enabled": self._draft_enabled}
        return self.snapshot()

    def import_package(self, payload: object) -> None:
        data = _mapping(payload, "WebDAV package")
        self._patch(data)
        if "enabled" in data:
            self._draft_enabled = bool(data["enabled"])
        self.revision += 1

    def probe(self, payload: Mapping[str, Any] | None = None) -> dict[str, Any]:
        from ...webdav import core as webdav_core

        data = _mapping(payload or {}, "WebDAV probe")
        # A test from the settings form names the values it tests, so the probe
        # must neither stage them nor record a status the saved configuration
        # did not produce: the strip under the form states this one result.
        transient = data.get("values") is not None
        try:
            settings = self._settings(self._probe_candidate(data["values"]) if transient else None)
            if not settings.configured:
                raise DomainError("WebDAV is not configured")
            client = webdav_core.WebDAVClient(settings)
            # A test must leave nothing behind: creating the collection here is
            # what left a folder on the server after every probe, and at a
            # read-only mount point that folder cannot even be deleted again.
            try:
                with self._io_gate():
                    access = client.collection_access()
            except webdav_core.WebDAVHTTPError as exc:
                if exc.code not in {403, 405, 501}:
                    raise
                access = "unknown"
            try:
                with self._io_gate():
                    client.head(webdav_core.bundle_url(settings))
            except webdav_core.WebDAVHTTPError as exc:
                if exc.code not in webdav_core.BUNDLE_MISSING_STATUS:
                    raise
            # Connected, but a read-only collection cannot receive the bundle:
            # saying only "connection OK" here is what made a URL that can never
            # sync look like a working one.
            writable = access != "read_only"
            detail = "WebDAV probe succeeded" if writable else "WebDAV collection is read-only"
            if access == "missing":
                detail = "WebDAV collection does not exist yet"
            if transient:
                return {"ok": True, "writable": writable, "protocols": ["webdav"], "detail": detail}
            self._last_probe = "ok"
            atomic_write_json(self.status_path, {"action": "probe", "checked_at": webdav_core._utc_now(), "ok": True})
            return {"ok": True, "writable": writable, "protocols": ["webdav"], "detail": detail}
        except Exception:
            if not transient:
                self._last_probe = "failed"
                try:
                    atomic_write_json(self.status_path, {"action": "probe", "checked_at": webdav_core._utc_now(), "ok": False})
                except PersistenceError:
                    pass
            return {"ok": False, "protocols": ["webdav"], "detail": "WebDAV probe failed"}

__all__ = ["WebDAVSettingsDomain"]
