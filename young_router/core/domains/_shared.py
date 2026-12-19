"""Private helpers shared by the staged Core settings domains."""

from __future__ import annotations

import copy
import os
from pathlib import Path
from collections.abc import Callable, Mapping
from queue import Empty, Queue
import threading
from typing import Any

from ... import config_paths
from ..persistence import PersistenceError, read_bytes
from ..security import safe_exception_message


class RemoteReadDeadlineExceeded(TimeoutError):
    """A remote read outlived its wall-clock allowance."""


class RemoteReadCapacityExceeded(TimeoutError):
    """All bounded remote-read workers are still serving earlier calls."""


_REMOTE_READ_WORKERS = threading.BoundedSemaphore(8)


def run_bounded_remote_read(operation: Callable[[], Any], *, timeout: float) -> Any:
    """Run one safe-to-abandon remote read without pinning its caller forever.

    urllib's socket timeout limits silence between reads, not total wall time;
    an upstream that keeps a response alive with occasional bytes can otherwise
    hold an IPC request for minutes. A daemon worker lets the Core answer at the
    stated deadline. Timed-out workers stay counted until they really exit, so
    repeated stalled calls cannot create an unbounded thread/socket backlog.
    The operation must be read-only and must not mutate domain state.
    """

    if not _REMOTE_READ_WORKERS.acquire(blocking=False):
        raise RemoteReadCapacityExceeded("Remote read capacity is exhausted")
    answer: Queue[tuple[bool, Any]] = Queue(maxsize=1)

    def work() -> None:
        try:
            answer.put((True, operation()))
        except BaseException as exc:
            answer.put((False, exc))
        finally:
            _REMOTE_READ_WORKERS.release()

    try:
        threading.Thread(target=work, name="core-remote-read", daemon=True).start()
    except Exception:
        _REMOTE_READ_WORKERS.release()
        raise
    try:
        succeeded, value = answer.get(timeout=max(0.0, timeout))
    except Empty:
        raise RemoteReadDeadlineExceeded("Remote read exceeded its wall-clock deadline") from None
    if succeeded:
        return value
    raise value


class DomainError(ValueError):
    """A deliberately source-safe error from a staged Core domain.

    ``code`` names a cause the window can act on.  A domain that states one is
    saying "this refusal is not the generic validation failure": Core forwards
    it as the IPC error code, so the pane's own message table decides what the
    user reads instead of showing the English sentence to everybody.
    """

    def __init__(self, message: str, *, code: str = "") -> None:
        super().__init__(message)
        self.code = code


def _mapping(value: object, label: str = "payload") -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise DomainError(f"{label} must be an object")
    return dict(value)


def _copy_mapping(value: object, label: str = "payload") -> dict[str, Any]:
    return copy.deepcopy(_mapping(value, label))


def _action_name(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise DomainError("A settings action is required")
    return value.strip().replace("-", "_").replace("/", "_").replace(".", "_").lower()


def _safe_problem(_: BaseException, fallback: str) -> DomainError:
    """Never pass source parser output (which can contain credentials) on."""

    return DomainError(fallback)


def _file_bytes(path: Path) -> bytes | None:
    try:
        return read_bytes(path)
    except PersistenceError as exc:
        raise DomainError(safe_exception_message(exc)) from None


def _same_file(path: Path, expected: bytes | None) -> bool:
    return _file_bytes(path) == expected


def _default_runtime_root() -> Path:
    return config_paths.runtime_root()


def _default_provider_config_path() -> Path:
    # One resolver, not this module's own: the usage-log reader, the Codex
    # editor, the WebDAV bundle and the JSON config API must all name the
    # document the provider editor writes, or an installation holds two.
    return config_paths.provider_config_path()


def runtime_settings_path_for(root: Path | str | None = None) -> Path:
    """The runtime thresholds this installation reads, under its own root.

    ``YOUNG_ROUTER_RUNTIME_SETTINGS_FILE`` names one file outright, exactly as
    ``LITELLM_CONFIG_FILE`` does for the provider document.  Without it the
    answer follows ``root`` -- a Core started with ``--runtime-root`` must not
    resolve the host's file.  It used to: the default was read from the home
    directory only, so a second Core started for verification wrote another
    installation's ``runtime-settings.env`` and had its proxy replaced with
    thresholds nobody typed (2026-11-11, found by an isolated probe instance).
    """
    configured = os.environ.get("YOUNG_ROUTER_RUNTIME_SETTINGS_FILE", "").strip()
    if configured:
        return Path(configured).expanduser()
    resolved_root = Path(root).expanduser() if root is not None else _default_runtime_root()
    return resolved_root / "runtime-settings.env"


def _default_runtime_settings_path() -> Path:
    return runtime_settings_path_for(None)


def runtime_setting_text(key: str, *, path: Path) -> str:
    """One effective Runtime Settings value, or ``""`` when it cannot be read.

    Read through the same schema the proxy is handed, so a pane that states an
    inherited number states the number the next worker will actually use -- not
    a copy of the default kept somewhere in the UI, which is how a pane starts
    explaining a limit the proxy no longer has.
    """

    try:
        from ..runtime_settings_io import load_specs, read_settings_file

        values = read_settings_file(path, load_specs())
    except Exception:
        return ""
    value = values.get(key)
    return value.strip() if isinstance(value, str) else ""


def _app_state_root(
    runtime_root: Path | str | None,
    runtime_settings_path: Path | str | None,
    runtime_config_path: Path | str | None,
) -> Path:
    """The app-state directory a domain reads its own bookkeeping from.

    Production passes the host's runtime root explicitly.  A directly
    constructed domain falls back to the directory holding the runtime documents
    it was given, so tests and portable callers never read or write the user's
    real app directory.
    """

    if runtime_root is not None:
        return Path(runtime_root).expanduser()
    if runtime_settings_path is not None:
        return Path(runtime_settings_path).expanduser().parent
    if runtime_config_path is not None:
        return Path(runtime_config_path).expanduser().parent
    return _default_runtime_root()


def _runtime_root_for_config(config_path: Path) -> Path:
    """The installation root a configuration document belongs to.

    Everything an installation shares lives beside its configuration, not
    beside the directory that document happens to sit in: the runtime directory
    is one level down from the root, and ``LITELLM_CONFIG_FILE`` may name a
    path that is nowhere near it.  A reader that owns no cache of its own -- a
    pane snapshot resolving metadata the Codex domain refreshes -- must find
    the one file by this root, or it reads a second cache nobody writes.
    """

    parent = Path(config_path).expanduser().parent
    return parent.parent if parent.name == config_paths.RUNTIME_DIRECTORY else parent


def _default_webdav_enabled_path(settings_path: Path) -> Path:
    configured = os.environ.get("LITELLM_WEBDAV_SYNC_ENABLED_FILE", "").strip()
    return Path(configured).expanduser() if configured else settings_path.parent / ".litellm-runtime" / "webdav-sync.enabled"


def _default_webdav_status_path(settings_path: Path) -> Path:
    configured = os.environ.get("LITELLM_WEBDAV_SYNC_STATUS_FILE", "").strip()
    return Path(configured).expanduser() if configured else settings_path.parent / ".litellm-runtime" / "webdav-sync-status.json"


def _selected_identifier(data: Mapping[str, Any], *keys: str) -> object:
    for key in keys:
        if key in data:
            return data[key]
    target = data.get("target")
    if isinstance(target, Mapping):
        for key in keys:
            if key in target:
                return target[key]
    return None


def _index(value: object, length: int, label: str) -> int:
    if type(value) is not int or value < 0 or value >= length:
        raise DomainError(f"The selected {label} is unavailable")
    return value


def _move(values: list[Any], source: object, destination: object, label: str) -> None:
    source_index = _index(source, len(values), label)
    if type(destination) is not int or destination < 0 or destination >= len(values):
        raise DomainError(f"The selected {label} destination is unavailable")
    item = values.pop(source_index)
    values.insert(destination, item)


def _direction_destination(source: int, length: int, data: Mapping[str, Any]) -> int:
    destination = data.get("to", data.get("destination"))
    if type(destination) is int:
        return destination
    direction = data.get("direction")
    if direction == "up":
        return max(0, source - 1)
    if direction == "down":
        return min(length - 1, source + 1)
    raise DomainError("A move destination is required")

def local_proxy_endpoint(
    config_path: Path | None = None,
) -> tuple[str, str]:
    """The managed local proxy URL (with ``/v1``) and its master key.

    Shared by the Codex and Claude "use local API" actions so both adopt the
    exact port the proxy is listening on and the configured LiteLLM master key
    (falling back to the built-in one).
    """

    from .. import codex_config

    # The port the proxy is *bound* to, which is the preference only while that
    # port was free: a stepped start records the port it took, and a client
    # written from the preference instead would be handed a closed address and
    # wait out every turn (live 2026-11-04: a leftover benchmark proxy held
    # 12390 while this installation served 12391).
    port = codex_config.local_port(config_path)
    key = ""
    # The document this caller is editing answers first: a domain is handed the
    # runtime config it manages, so its master key is in *that* file, and only a
    # caller with none (a bare status read) falls back to where an installation
    # keeps it.  Reading the default path first made every one of these actions
    # depend on ambient machine state -- a checkout with no installed config
    # could not adopt the local API at all, which is what the CI run reported as
    # "the local proxy's master key could not be read".
    candidates: tuple[Path | None, ...] = (
        config_path,
        codex_config.default_config_path(),
        _default_runtime_root() / ".litellm_runtime" / "config.yaml",
        _default_runtime_root() / ".litellm-runtime" / "config.yaml",
    )
    for candidate in candidates:
        if candidate is None:
            continue
        try:
            key = codex_config.local_api_key(codex_config.load_yaml(candidate))
            break
        except Exception:
            continue
    if not key:
        # Returning the built-in placeholder here is what makes this failure
        # misleading: the client is handed a key the proxy will refuse with
        # "No connected db.", which names a database instead of the key.
        raise DomainError(
            "The local proxy's master key could not be read from its config; "
            "the client was not switched to it."
        )
    return f"http://127.0.0.1:{port}/v1", key


def local_catalog_url(config_path: Path | None = None) -> str:
    """The catalog address this app serves, or ``""``.

    Codex fetches a provider's ``model_catalog_url`` itself, with that
    provider's credentials, so the address names the port the proxy is bound to
    -- the same one ``local_proxy_endpoint`` reports, because a stepped start
    moves it and a client written from the preference waits out a turn on a
    closed address.  The path is Core's own, forwarded through that port exactly
    as ``/ui`` is; it is not under ``/v1``, which belongs to LiteLLM.
    """

    from .. import codex_config
    from ..model_catalog import SERVED_CATALOG_ROUTE

    try:
        port = codex_config.local_port(config_path)
    except Exception:
        return ""
    # ``local_port`` answers with the text a client document would carry, which
    # is the form both the recorded port file and ``LITELLM_PORT`` hold.
    try:
        number = int(port)
    except (TypeError, ValueError):
        return ""
    if not 1 <= number <= 65535:
        return ""
    return f"http://127.0.0.1:{number}{SERVED_CATALOG_ROUTE}"
