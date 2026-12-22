"""Production-only local operations used by the Python Core.

The native hosts never execute shell commands or read user configuration. This
module owns the small OS boundary needed by the Core: lifecycle control is
performed directly from Python, status is read from bounded private files, and
the existing configuration-package and usage readers remain the authoritative
format/parsing implementations.
"""

from __future__ import annotations

from dataclasses import dataclass
import ctypes
import copy
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import signal
import socket
import subprocess
import sys
import time
import tempfile
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from ..browser_identity import browser_request_headers
from .. import config_paths
from .. import runtime_store
from ..dsh_config_keys import (
    DSH_VISION_ROUTER_CONFIG_KEY as _DSH_VISION_ROUTER_CONFIG_KEY,
    DSH_VISION_ROUTER_LOCAL_QUICK_KEYS as _DSH_VISION_ROUTER_LOCAL_QUICK_KEYS,
    DSH_VISION_ROUTER_QUICK_KEYS as _DSH_VISION_ROUTER_QUICK_KEYS,
)
from .oplog import note as _note
from .persistence import (
    PersistenceError,
    atomic_write_bytes,
    atomic_write_json,
    atomic_write_text,
    read_json,
    read_text,
)
from .runtime_settings_schema import (
    ALTERNATING_TOOL_LOOP_HINT_KEY,
    IMAGE_GENERATION_GUIDANCE_ENABLED_KEY,
    IMAGE_CONTEXT_SWITCHES,
    RELAY_NEGATIVE_BALANCE_INTERVAL_KEY,
    VIDEO_GENERATION_TOOL_ENABLED_KEY,
    AGENT_MODEL_LIST_HIDE_GENERATION_KEY,
)
from .security import REDACT_TEXT
from .domains.logs import active_cooldown_states, active_recovery_states


# How long one page read may take.  A page is what the pane waits for, so this
# is the bound on the wait indicator rather than on the history.
USAGE_PAGE_TIMEOUT_SECONDS = 90.0
SERVICE_STATES = frozenset({"starting", "running", "unhealthy", "stopped", "unknown"})
OWNER_RECORD_VERSION = 2
# Local proxy port used when no valid preference is configured.
DEFAULT_LOCAL_PORT = 12390
OWNER_TOKEN_ENV = "YOUNG_ROUTER_SERVICE_OWNER_TOKEN"
CORE_PID_ENV = "YOUNG_ROUTER_CORE_PID"
OWNER_TOKEN_BYTES = 32
MACOS_DEFAULT_WORKERS = "16"
SERVICE_STATUS_CACHE_SECONDS = 10.0
#: How long one liveness probe may hold a caller.  A probe crosses a loopback
#: socket to a process that may be mid-import, so an unanswered one used to cost
#: the full 0.5 s wait -- and *every* window's snapshot paid it, once per read,
#: because a negative answer is deliberately not cached.  A proxy that answers
#: does so in about a millisecond, so this bound is two orders of magnitude above
#: the healthy case while keeping one stalled probe inside a window's budget.
SERVICE_HEALTH_PROBE_TIMEOUT_SECONDS = 0.15
#: A hung probe is not evidence about the proxy, so it is remembered for a
#: moment instead of being re-paid at once: a boot that holds the port before it
#: can answer would otherwise cost every window a probe per poll.  A *positive*
#: answer keeps its own, much longer memo (``SERVICE_STATUS_CACHE_SECONDS``).
SERVICE_HEALTH_MISS_CACHE_SECONDS = 1.0
# Upper bound for the configurable start/restart health wait. The Runtime
# Settings schema documents the same 1..600 second range; a larger host
# environment value must not hold a failed start open indefinitely.
MAX_SERVICE_HEALTH_WAIT_SECONDS = 600.0
#: How long a stop waits for the group it just killed to disappear.  This is not
#: a drain: the processes were signalled with SIGKILL, so the wait is the kernel
#: tearing them down and the Core collecting its own child.
_STOP_SETTLE_SECONDS = 5.0
#: How long reclaiming the port waits for the process it ended to release it.
#: ``SIGTERM`` gets this long to be honoured, then ``SIGKILL`` gets it again: the
#: holder is somebody else's process, so the wait is the kernel tearing it down.
_PORT_RELEASE_SECONDS = 3.0
#: How long a rolling reload waits for its replaced workers to answer again.
_RELOAD_READY_WAIT_SECONDS = 30.0
# How long start/restart waits for the liveness endpoint when no runtime
# setting says otherwise.  The proxy master prints nothing until its whole
# runtime is imported, and that import alone measured 51 s on a warm disk here
# with another ~5 s for the sixteen workers; a 60 s default left a successful
# boot one slow disk away from being torn down and retried forever.
DEFAULT_SERVICE_HEALTH_WAIT_SECONDS = 180.0
# A recorded child younger than this is *booting*, not wedged.  LiteLLM's own
# import is what fills most of the window, so a status read in that gap must be
# "starting": calling it 不健康 is what put a 重启服务 button in front of a boot
# that was already on its way up.  It is deliberately wider than the default
# health wait, so a start that is still waiting is never described as failed.
SERVICE_STARTUP_GRACE_SECONDS = 240.0
_RUNTIME_SETTINGS_PROCESS_AUTHORITATIVE_KEYS = frozenset(
    {
        RELAY_NEGATIVE_BALANCE_INTERVAL_KEY,
        ALTERNATING_TOOL_LOOP_HINT_KEY,
        IMAGE_GENERATION_GUIDANCE_ENABLED_KEY,
        VIDEO_GENERATION_TOOL_ENABLED_KEY,
        AGENT_MODEL_LIST_HIDE_GENERATION_KEY,
        "YOUNG_ROUTER_CODEX_DESCENDANT_CLEANUP",
        "YOUNG_ROUTER_DSH_VISION_ROUTER_CONFIG_JSON",
        # The image-context pass is the one request rewrite whose *switch* the
        # operator changes while a task is running; a missing value must read
        # as the schema default instead of as "the host environment
        # forgot to unset an old one".
        *IMAGE_CONTEXT_SWITCHES.values(),
        "YOUNG_ROUTER_CODEX_IMAGE_CONTEXT_MODE",
        "YOUNG_ROUTER_CODEX_IMAGE_CONTEXT_INSIDE_TURN",
        "YOUNG_ROUTER_CODEX_IMAGE_CONTEXT_KEEP_RECENT",
        "YOUNG_ROUTER_CODEX_IMAGE_CONTEXT_MIN_BYTES",
        "YOUNG_ROUTER_CODEX_IMAGE_CONTEXT_DATA_DIR",
        "YOUNG_ROUTER_CODEX_IMAGE_CONTEXT_FETCH",
    }
)


class PortUnavailable(RuntimeError):
    """The port this installation serves on is held by another process.

    Not a generic start failure: the port is the address every client was
    handed, so an occupied one is a fact about the machine that a person can
    act on (end the holder).  Core answers it under its own error code so the
    pane can say what to do in the window's own language instead of printing
    an English sentence at a reader of the Chinese UI.
    """

    def __init__(self, port: int) -> None:
        self.port = int(port)
        super().__init__("The local port is occupied: %d" % self.port)


@dataclass(frozen=True)
class ServiceOwnerRecord:
    """Private identity evidence for one Core-owned LiteLLM child."""

    pid: int
    identity: str
    token: str
    core_pid: int
    core_identity: str


def _runtime_root(value: Path | str | None = None) -> Path:
    if value is not None:
        return Path(value).expanduser()
    configured = os.environ.get("LITELLM_RUNTIME_ROOT", "").strip() or os.environ.get(
        "YOUNG_ROUTER_HOME", ""
    ).strip()
    return Path(configured).expanduser() if configured else Path.home() / ".young-router"


def _provider_config_source(paths: "RuntimePaths") -> Path:
    """The document the provider editor writes, which is the one to stage.

    There is exactly one answer, and it comes from the same resolver the editor
    itself uses.  This function used to reconstruct a preference order over two
    paths — the editor's and the older root-level default — which made a stale
    root-level file a *candidate* for what the proxy should load.  The order is
    gone: a retired document is reported by ``stale_document`` and never
    read, because a file that nothing writes must not be able to steer the
    document everything reads.
    """

    return config_paths.provider_config_path(paths.root)


def _bounded_text(value: object, *, limit: int = 240) -> str:
    return REDACT_TEXT(str(value))[:limit]


# LiteLLM's Router takes a per-exception retry count only inside
# ``router_settings.retry_policy``. A count written beside it is a key the
# Router does not accept: every worker drops it with its own warning on every
# start (sixteen warnings per key per start in the managed proxy), and the
# configured retry never takes effect.
ROUTER_RETRY_POLICY_KEYS = frozenset(
    {
        "AuthenticationErrorRetries",
        "BadRequestErrorRetries",
        "TimeoutErrorRetries",
        "RateLimitErrorRetries",
        "ContentPolicyViolationErrorRetries",
        "InternalServerErrorRetries",
        "ServiceUnavailableErrorRetries",
        "DefaultRetries",
    }
)


def _router_settings_with_retry_counts(document: object) -> object | None:
    """Move retry counts the Router reads only in ``retry_policy`` there.

    Returns the staged document when it needs adapting, and ``None`` when the
    source configuration can be staged as it is.
    """

    if not isinstance(document, Mapping):
        return None
    settings = document.get("router_settings")
    if not isinstance(settings, Mapping):
        return None
    misplaced = {
        key: value for key, value in settings.items() if key in ROUTER_RETRY_POLICY_KEYS
    }
    if not misplaced:
        return None
    policy = settings.get("retry_policy")
    retry_policy: dict[Any, Any] = dict(policy) if isinstance(policy, Mapping) else {}
    for key, value in misplaced.items():
        retry_policy.setdefault(key, value)
    staged = dict(document)
    staged["router_settings"] = {
        **{key: value for key, value in settings.items() if key not in ROUTER_RETRY_POLICY_KEYS},
        "retry_policy": retry_policy,
    }
    return staged


def _retired_references_rewritten(document: object) -> object | None:
    """Restate every retired ``os.environ/`` reference as the name that exists.

    The staging step copies the source document verbatim, so a document written
    before the WorkBuddy rename hands the proxy a reference this build no longer
    publishes.  The child then resolves that base to nothing and every route on
    the provider answers into an empty address -- while the pane, which reads
    through the loader, shows the provider as fine.  Rewriting here is what keeps
    what the pane shows and what the proxy dials the same name.

    The source file is left alone: this adapts the staged copy, exactly as the
    retry-count move beside it does.  The next save from the pane writes the
    current spelling into the document itself.

    Returns the staged document when a reference needed restating, and ``None``
    when the source configuration can be staged as it is.
    """

    from ..config.schema import current_managed_reference

    if not isinstance(document, Mapping):
        return None
    changed = False

    def restate(value: object) -> object:
        nonlocal changed
        if not isinstance(value, str):
            return value
        current = current_managed_reference(value)
        if current != value:
            changed = True
        return current

    staged = dict(document)
    providers = document.get("providers")
    if isinstance(providers, Mapping):
        restated_providers: dict[Any, Any] = {}
        for name, provider in providers.items():
            if not isinstance(provider, Mapping):
                restated_providers[name] = provider
                continue
            block = dict(provider)
            if "api_base" in block:
                block["api_base"] = restate(block["api_base"])
            keys = block.get("api_keys")
            if isinstance(keys, list):
                restated_keys = []
                for item in keys:
                    if isinstance(item, Mapping) and "value" in item:
                        entry = dict(item)
                        entry["value"] = restate(entry["value"])
                        restated_keys.append(entry)
                    else:
                        restated_keys.append(item)
                block["api_keys"] = restated_keys
            restated_providers[name] = block
        if changed:
            staged["providers"] = restated_providers
    models = document.get("model_list")
    if isinstance(models, list):
        restated_models = []
        for item in models:
            if not isinstance(item, Mapping):
                restated_models.append(item)
                continue
            entry = dict(item)
            params = entry.get("litellm_params")
            if isinstance(params, Mapping):
                updated = dict(params)
                for field in ("api_base", "api_key"):
                    if field in updated:
                        updated[field] = restate(updated[field])
                if updated != params:
                    entry["litellm_params"] = updated
            restated_models.append(entry)
        if changed:
            staged["model_list"] = restated_models
    return staged if changed else None


@dataclass(frozen=True)
class RuntimePaths:
    root: Path
    config: Path
    runtime_config: Path
    settings: Path
    pid: Path
    owner: Path
    port: Path
    autostart: Path
    launch_background: Path
    auto_update_disabled: Path
    webdav_enabled: Path
    webdav_status: Path
    webdav_sync_state: Path
    recovery: Path
    cooldowns: Path
    concurrency: Path
    affinity: Path

    @classmethod
    def from_root(cls, root: Path | str | None = None) -> "RuntimePaths":
        base = _runtime_root(root)
        runtime = base / ".litellm-runtime"
        # ``config`` names the document the JSON config API and the WebDAV
        # bundle read; ``runtime_config`` is the staged copy the proxy loads.
        # Both derive from one resolver, so an installation is one document and
        # its staged copy rather than two documents that can disagree.
        return cls(
            root=base,
            config=config_paths.provider_config_path(base),
            runtime_config=Path(os.environ.get("LITELLM_RUNTIME_CONFIG", runtime / "config.yaml")).expanduser(),
            settings=Path(os.environ.get("YOUNG_ROUTER_RUNTIME_SETTINGS_FILE", base / "runtime-settings.env")).expanduser(),
            pid=Path(os.environ.get("LITELLM_NATIVE_PID_FILE", runtime / "litellm.pid")).expanduser(),
            owner=Path(os.environ.get("LITELLM_NATIVE_OWNER_FILE", runtime / "litellm.owner")).expanduser(),
            port=Path(os.environ.get("YOUNG_ROUTER_PORT_FILE", runtime / "litellm.port")).expanduser(),
            autostart=Path(os.environ.get("LITELLM_AUTOSTART_STATE_FILE", runtime / "autostart.enabled")).expanduser(),
            launch_background=Path(
                os.environ.get(
                    "YOUNG_ROUTER_LAUNCH_BACKGROUND_STATE_FILE",
                    runtime / "launch-background.enabled",
                )
            ).expanduser(),
            auto_update_disabled=runtime / "auto-update.disabled",
            webdav_enabled=Path(os.environ.get("LITELLM_WEBDAV_SYNC_ENABLED_FILE", runtime / "webdav-sync.enabled")).expanduser(),
            webdav_status=Path(os.environ.get("LITELLM_WEBDAV_SYNC_STATUS_FILE", runtime / "webdav-sync-status.json")).expanduser(),
            webdav_sync_state=Path(os.environ.get("LITELLM_WEBDAV_SYNC_STATE", runtime / "webdav-sync-state.json")).expanduser(),
            recovery=Path(os.environ.get("YOUNG_ROUTER_ROUTE_RECOVERY_STATE_FILE", runtime / "route-recovery-state.json")).expanduser(),
            cooldowns=Path(os.environ.get("YOUNG_ROUTER_DEPLOYMENT_COOLDOWN_FILE", runtime / "deployment-cooldowns.json")).expanduser(),
            # The in-flight concurrency leases every worker shares.  Its own
            # file, because a claim writes on every request while the cooldown
            # document also carries state that is not rewritten at that rate.
            concurrency=Path(os.environ.get("YOUNG_ROUTER_DEPLOYMENT_CONCURRENCY_FILE", runtime / "deployment-concurrency.json")).expanduser(),
            affinity=Path(os.environ.get("YOUNG_ROUTER_SESSION_DEPLOYMENT_AFFINITY_FILE", runtime / "session-deployment-affinity.json")).expanduser(),
        )


class CoreServiceController:
    """Own the managed LiteLLM child process without a shell UI backend."""

    def __init__(
        self,
        root: Path | str | None = None,
        *,
        python: str | None = None,
        litellm_bin: str | None = None,
        environment: Mapping[str, str] | None = None,
    ) -> None:
        self.paths = RuntimePaths.from_root(root)
        self.python = python or os.environ.get("LITELLM_NATIVE_PYTHON") or sys.executable
        configured_bin = litellm_bin or os.environ.get("LITELLM_BIN", "").strip()
        if not configured_bin:
            executable_name = "litellm.exe" if os.name == "nt" else "litellm"
            venv_bin = "Scripts" if os.name == "nt" else "bin"
            candidates = (
                self.paths.root / ".venv" / venv_bin / executable_name,
                Path(sys.executable).parent / executable_name,
            )
            configured_bin = next((str(path) for path in candidates if path.is_file()), executable_name)
        self.litellm_bin = configured_bin
        self._environment = dict(environment or {})
        self._status_cache: tuple[float, dict[str, Any]] | None = None
        # A retry is not a recovery: every status read until an owned proxy
        # answers (or the user stops it) still describes the last failed boot.
        self._startup_failure: str | None = None
        # The last positive liveness answer: (port, when, healthy).  Reset with
        # the status cache so an operation's own probe starts clean.
        self._health_cache: tuple[int, float, bool] | None = None
        # A stopped snapshot asks for the configured port on every poll, and
        # resolving it rebuilds the whole proxy environment; keep the integer
        # until an operation changes the document it came from.
        self._configured_port_cache: int | None = None
        # Set by ``attach_workbuddy`` when Core owns a WorkBuddy worker; a
        # bare controller (tests, CLI probes) simply has none.
        self._workbuddy: object | None = None
        # Set by ``attach_our_free_model`` when Core owns the Our Free Model
        # worker; a bare controller (tests, CLI probes) simply has none.
        self._our_free_model: object | None = None
        # Core's own IPC listener, written down by whoever started it.  The
        # managed proxy forwards `/ui` and `/ipc` here so the page and its API
        # share the one port a person types; empty means this Core was started
        # without a listener of its own (a controller built by a probe).
        self._web_endpoint = ""

    def attach_workbuddy(self, runtime: object | None) -> None:
        """Share the Core-owned WorkBuddy worker with this controller."""

        self._workbuddy = runtime

    def set_web_endpoint(self, address: str, port: int) -> None:
        """State where the page and its API are answered.

        The proxy is this app's child, so it cannot discover Core's ephemeral
        listener on its own; Core hands it over here and ``_runtime_env``
        publishes it to the next child it starts.  An IPv6 literal is bracketed
        because the value is one ``host:port`` pair.
        """

        host = f"[{address}]" if ":" in address and not address.startswith("[") else address
        self._web_endpoint = f"{host}:{port}" if address and port > 0 else ""

    def attach_our_free_model(self, runtime: object | None) -> None:
        """Share the Core-owned Our Free Model worker with this controller."""

        self._our_free_model = runtime

    def _runtime_config_references(self, module: object) -> bool:
        """Whether the staged config routes anything through one worker.

        The dumper writes a managed route's base URL as the ``os.environ/``
        reference Core publishes for its worker, so the reference itself — not
        the product — is what a config is asked about.  Asking for *one*
        module's references is what keeps a WorkBuddy-only config from starting
        another worker (and handing the proxy a port nothing routes to).
        """

        names = getattr(module, "API_BASE_ENV", None)
        if not isinstance(names, Mapping):
            return False
        references = {
            f"os.environ/{name}"
            for name in names.values()
            if isinstance(name, str) and name.strip()
        }
        if not references:
            return False
        try:
            text = self.paths.runtime_config.read_text(encoding="utf-8")
        except OSError:
            return False
        return any(reference in text for reference in references)

    def _workbuddy_environment(self, *, autostart: bool) -> dict[str, str]:
        """The loopback base URLs and bearer the proxy child resolves.

        ``autostart`` is only for the proxy launch: a status poll or a preview
        must never spawn a Node worker on its own, and a config that routes
        nothing through WorkBuddy never starts one either.
        """

        runtime = self._workbuddy
        if runtime is None:
            return {}
        try:
            if autostart:
                from ..adapters import workbuddy as workbuddy_module

                if self._runtime_config_references(workbuddy_module):
                    return runtime.environment(autostart=True)
                # Removing every WorkBuddy route releases the worker instead of
                # leaving a credential-holding process behind an unused port.
                runtime.stop()
                return {}
            return runtime.environment_values()
        except Exception:
            # A missing Node runtime or an unstaged package leaves the
            # WorkBuddy routes unusable; every other provider must still start.
            return {}

    def _our_free_model_environment(self, *, autostart: bool) -> dict[str, str]:
        """The Our Free Model worker's loopback base URL and bearer."""

        runtime = self._our_free_model
        if runtime is None:
            return {}
        try:
            if autostart:
                # The worker starts only when the saved config names the base
                # reference it publishes.
                from ..adapters import our_free_model as our_free_model_module

                reference = f"os.environ/{next(iter(our_free_model_module.API_BASE_ENV.values()))}"
                if reference in self.paths.runtime_config.read_text(encoding="utf-8"):
                    return runtime.environment(autostart=True)
                runtime.stop()
                return {}
            return runtime.environment_values()
        except Exception:
            # Other routes remain startable when the upstream package is absent.
            return {}

    def _managed_worker_environment(self, *, autostart: bool) -> dict[str, str]:
        """Every managed worker's environment fragment, merged.

        Both workers publish their own loopback address under distinct variable
        names, so the fragments never collide and the proxy child can resolve
        whichever route's ``os.environ/`` reference a config names.

        Under ``autostart`` each fragment has to wait for its own worker to
        report readiness before it can answer, and those two waits are
        independent -- a different worker, a different lock, different
        variables.  Asking for them one after the other put their *sum* on the
        proxy's start, which is the longest serial stretch this side adds to
        it.  They are asked together instead, so the start pays the slower
        worker rather than both.
        """

        workers = (
            self._workbuddy_environment,
            self._our_free_model_environment,
        )
        if not autostart:
            # Nothing waits on this path: each fragment is a recorded value or
            # empty, so the threads would only add overhead to a status read.
            environment = self._workbuddy_environment(autostart=False)
            environment.update(self._our_free_model_environment(autostart=False))
            return environment

        # Each fragment reports its own failure by answering empty, so there is
        # nothing to re-raise here: a worker that cannot start costs its own
        # routes and never the other lane's.  The results are merged in the
        # submitted order, the same one the sequential form used.
        with ThreadPoolExecutor(
            max_workers=len(workers), thread_name_prefix="managed-worker"
        ) as pool:
            futures = [pool.submit(worker, autostart=True) for worker in workers]
        environment: dict[str, str] = {}
        for future in futures:
            environment.update(future.result())
        return environment

    def _invalidate_status_cache(self) -> None:
        self._status_cache = None
        self._health_cache = None
        self._configured_port_cache = None

    @staticmethod
    def _process_alive(pid: int) -> bool:
        if pid <= 0:
            return False
        if os.name == "nt":
            process_query_limited_information = 0x1000
            still_active = 259
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
            kernel32.OpenProcess.restype = ctypes.c_void_p
            kernel32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
            kernel32.GetExitCodeProcess.restype = ctypes.c_int
            kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
            kernel32.CloseHandle.restype = ctypes.c_int
            handle = kernel32.OpenProcess(process_query_limited_information, False, pid)
            if not handle:
                return False
            try:
                exit_code = ctypes.c_ulong()
                return bool(kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))) and exit_code.value == still_active
            finally:
                kernel32.CloseHandle(handle)
        try:
            environment = os.environ.copy()
            environment["LC_ALL"] = "C"
            result = subprocess.run(
                ["ps", "-o", "stat=", "-p", str(pid)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=1.0,
                check=False,
                env=environment,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        state = result.stdout.strip()
        return result.returncode == 0 and bool(state) and not state.startswith("Z")

    @staticmethod
    def _windows_process_identity(pid: int) -> str | None:
        if os.name != "nt":
            return None
        process_query_limited_information = 0x1000
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.GetProcessTimes.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_ulonglong),
            ctypes.POINTER(ctypes.c_ulonglong),
            ctypes.POINTER(ctypes.c_ulonglong),
            ctypes.POINTER(ctypes.c_ulonglong),
        ]
        kernel32.GetProcessTimes.restype = ctypes.c_int
        kernel32.QueryFullProcessImageNameW.argtypes = [
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.c_wchar_p,
            ctypes.POINTER(ctypes.c_ulong),
        ]
        kernel32.QueryFullProcessImageNameW.restype = ctypes.c_int
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.restype = ctypes.c_int
        handle = kernel32.OpenProcess(process_query_limited_information, False, pid)
        if not handle:
            return None
        try:
            creation = ctypes.c_ulonglong()
            exit_time = ctypes.c_ulonglong()
            kernel = ctypes.c_ulonglong()
            user = ctypes.c_ulonglong()
            if not kernel32.GetProcessTimes(
                handle,
                ctypes.byref(creation),
                ctypes.byref(exit_time),
                ctypes.byref(kernel),
                ctypes.byref(user),
            ):
                return None
            image = ctypes.create_unicode_buffer(32768)
            image_size = ctypes.c_ulong(len(image))
            if not kernel32.QueryFullProcessImageNameW(handle, 0, image, ctypes.byref(image_size)):
                return None
            image_digest = hashlib.sha256(os.path.normcase(image.value).encode("utf-8")).hexdigest()
            return f"windows:{creation.value}:{image_digest}"
        finally:
            kernel32.CloseHandle(handle)

    @staticmethod
    def _posix_process_identity(pid: int) -> str | None:
        if os.name == "nt":
            return None
        try:
            environment = os.environ.copy()
            environment["LC_ALL"] = "C"
            # ``stat`` and ``lstart`` come from the same read.  Asking for
            # them together is what lets `_process_identity` answer "is it
            # alive" and "is it the same process" with one spawned ``ps``
            # instead of two, on a call the service row makes several times per
            # snapshot.
            result = subprocess.run(
                ["ps", "-o", "stat=", "-o", "lstart=", "-p", str(pid)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=1.0,
                check=False,
                env=environment,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        fields = result.stdout.split()
        if result.returncode != 0 or not fields:
            return None
        state = fields[0]
        if not state or state.startswith("Z"):
            # A zombie is not a process this installation owns any more.
            return None
        started = " ".join(fields[1:])
        if not started:
            return None
        # Store only a fixed-size process identity, not a user path or command.
        digest = hashlib.sha256(started.encode("utf-8")).hexdigest()
        return f"posix-lstart-sha256:{digest}"

    @classmethod
    def _process_identity(cls, pid: int) -> str | None:
        # A single read of the service row asks for the same process identity up
        # to a dozen times: the recorded pid, the recorded core, and this Core's
        # own identity all resolve through here, and each answer costs two
        # spawned ``ps`` processes.  Every open window polls that read, so the
        # spawns dominated a snapshot.  The lstart/stat answer for one pid can
        # only change when the pid does, so remembering it for a moment is
        # exactly safe; a process that exited and was replaced is a different
        # pid, and one that exits inside the window was alive when asked.
        memo = cls._process_identity_memo
        now = time.monotonic()
        cached = memo.get(pid)
        if cached is not None:
            # This Core's own start time can never change while it runs, so its
            # identity never expires.  Every service read resolves it, and a
            # TTL on it only bought the same spawned ``ps`` again.
            if pid == os.getpid() or now - cached[0] < cls._PROCESS_IDENTITY_TTL_SECONDS:
                return cached[1]
        identity = None
        if os.name == "nt":
            # Windows answers liveness and identity through two handle-free
            # kernel calls; the POSIX branch answers both from one read.
            if cls._process_alive(pid):
                identity = cls._windows_process_identity(pid)
        else:
            identity = cls._posix_process_identity(pid)
        if len(memo) > 64:
            memo.clear()
        memo[pid] = (now, identity)
        return identity

    #: How long one pid's start-time identity is reused.  Short enough that a
    #: stale answer cannot outlive the click that replaces the proxy, long
    #: enough to cover the reads one service row performs.
    _PROCESS_IDENTITY_TTL_SECONDS = 1.0
    _process_identity_memo: "dict[int, tuple[float, str | None]]" = {}

    #: How long a token check answers for.  Reading one costs a `ps` spawn --
    #: 10 to 20 ms, and up to its own second when the process table is wedged --
    #: and every snapshot of every window asks while the proxy is stopped,
    #: starting, or unhealthy.  The identity beside it is already memoized for
    #: the same second; the spawn was the one part that was not.
    _PROCESS_TOKEN_TTL_SECONDS = 1.0
    _process_token_memo: "dict[tuple[int, str], tuple[float, bool]]" = {}

    @classmethod
    def _posix_process_has_token(cls, pid: int, token: str) -> bool:
        if os.name == "nt":
            return True
        key = (pid, token)
        now = time.monotonic()
        memo = cls._process_token_memo
        cached = memo.get(key)
        if cached is not None and now - cached[0] < cls._PROCESS_TOKEN_TTL_SECONDS:
            return cached[1]
        answer = cls._read_process_token(pid, token)
        if len(memo) > 64:
            memo.clear()
        memo[key] = (now, answer)
        return answer

    @classmethod
    def _read_process_token(cls, pid: int, token: str) -> bool:
        try:
            result = subprocess.run(
                ["ps", "eww", "-o", "command=", "-p", str(pid)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=1.0,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        marker = f"{OWNER_TOKEN_ENV}={token}"
        return result.returncode == 0 and marker in result.stdout.split()

    def _read_owner_record(self) -> ServiceOwnerRecord | None:
        try:
            payload = read_json(self.paths.owner)
        except PersistenceError:
            return None
        if set(payload) != {"version", "pid", "identity", "token", "core_pid", "core_identity"}:
            return None
        pid = payload.get("pid")
        identity = payload.get("identity")
        token = payload.get("token")
        core_pid = payload.get("core_pid")
        core_identity = payload.get("core_identity")
        if (
            payload.get("version") != OWNER_RECORD_VERSION
            or type(pid) is not int
            or pid <= 0
            or not isinstance(identity, str)
            or not identity
            or len(identity.encode("utf-8")) > 160
            or not isinstance(token, str)
            or len(token) < 32
            or len(token.encode("utf-8")) > 256
            or type(core_pid) is not int
            or core_pid <= 0
            or not isinstance(core_identity, str)
            or not core_identity
            or len(core_identity.encode("utf-8")) > 160
        ):
            return None
        return ServiceOwnerRecord(
            pid=pid,
            identity=identity,
            token=token,
            core_pid=core_pid,
            core_identity=core_identity,
        )

    def _core_identity(self) -> tuple[int, str] | None:
        core_pid = os.getpid()
        identity = self._process_identity(core_pid)
        if identity is None:
            return None
        return core_pid, identity

    def _write_owner_record(self, process: subprocess.Popen[bytes] | subprocess.Popen[str], token: str) -> None:
        # Popen has returned, but the child may need a few scheduler turns
        # before process metadata becomes visible. Never publish an owner record
        # without an exact identity that a replacement Core can verify.
        identity: str | None = None
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and process.poll() is None:
            identity = self._process_identity(process.pid)
            if identity is not None and (os.name == "nt" or self._posix_process_has_token(process.pid, token)):
                break
            identity = None
            time.sleep(0.02)
        if identity is None:
            raise PersistenceError("LiteLLM service identity could not be recorded")
        core = self._core_identity()
        if core is None:
            raise PersistenceError("Core process identity could not be recorded")
        core_pid, core_identity = core
        atomic_write_json(
            self.paths.owner,
            {
                "version": OWNER_RECORD_VERSION,
                "pid": process.pid,
                "identity": identity,
                "token": token,
                "core_pid": core_pid,
                "core_identity": core_identity,
            },
        )

    def _remove_owner_files(self) -> None:
        for path in (self.paths.pid, self.paths.owner, self.paths.port):
            try:
                path.unlink()
            except FileNotFoundError:
                pass
            except OSError:
                pass

    def _configured_runtime_values(self, *, strict: bool) -> dict[str, str]:
        """Read schema-validated values owned by Runtime Settings."""

        try:
            source = read_text(self.paths.settings)
            from .runtime_settings_io import (
                load_specs,
                normalize_payload_value,
                read_configured_settings_file,
            )

            specs = load_specs()
            configured: dict[str, str] = {}
            if source is not None:
                with tempfile.TemporaryDirectory(prefix="litellm-core-runtime-env-") as directory:
                    candidate = Path(directory) / "runtime-settings.env"
                    atomic_write_text(candidate, source)
                    # The authoritative parser validates every line and all
                    # cross-field constraints before any values enter a process.
                    configured = read_configured_settings_file(candidate, specs)
            for key in _RUNTIME_SETTINGS_PROCESS_AUTHORITATIVE_KEYS:
                spec = specs.get(key)
                if spec is None:
                    raise RuntimeError("Runtime settings schema is unavailable")
                configured.setdefault(key, normalize_payload_value(spec, spec.default))
            return configured
        except Exception:
            if strict:
                raise RuntimeError("Runtime settings are invalid") from None
            return {}

    def _runtime_env(self, *, strict: bool = True) -> dict[str, str]:
        env = os.environ.copy()
        env.update(self._environment)
        # Subscription-login credentials remain in the Core-owned private
        # vault. Only the managed proxy child receives the resolved values;
        # config.yaml contains opaque environment references.
        from .provider_auth import ProviderAuthManager

        env.update(ProviderAuthManager(self.paths.root).environment())
        # Each ``chatgpt/`` deployment states the account it answers with (see
        # ``config/dump.py``); the proxy's own patch resolves it under this root
        # instead of the adapter's process-global token directory, so one proxy
        # serves every signed-in account.
        env["YOUNG_ROUTER_PROVIDER_AUTH_ROOT"] = str(ProviderAuthManager(self.paths.root).root)
        # The old vision-bridge settings were replaced by the single
        # dsh-vision-router JSON document. Do not let retired host variables
        # leak into the proxy process.
        for key in (
            "YOUNG_ROUTER_VISION_BRIDGE_BACKEND",
            "YOUNG_ROUTER_VISION_BRIDGE_API_BASE",
            "YOUNG_ROUTER_VISION_BRIDGE_API_KEY",
            "YOUNG_ROUTER_VISION_BRIDGE_MODEL",
            "YOUNG_ROUTER_VISION_BRIDGE_TIMEOUT_SECONDS",
            "YOUNG_ROUTER_VISION_BRIDGE_PROMPT",
            "YOUNG_ROUTER_VISION_BRIDGE_LOCAL_FORMAT",
        ):
            env.pop(key, None)
        # dsh-vision-router settings are file-owned as well.  A stale host
        # environment value must not activate or reconfigure the fallback
        # when Runtime Settings has no persisted value for this key.
        for key in (
            "YOUNG_ROUTER_DSH_VISION_ROUTER_CONFIG_JSON",
            "YOUNG_ROUTER_VISION_ROUTER_CONFIG_JSON",
            "YOUNG_ROUTER_DSH_VISION_ROUTER_ENABLED",
            "YOUNG_ROUTER_DSH_VISION_ROUTER_BACKEND",
            "YOUNG_ROUTER_DSH_VISION_ROUTER_FREE_FALLBACK",
            "YOUNG_ROUTER_DSH_VISION_ROUTER_TIMEOUT_SECONDS",
            "YOUNG_ROUTER_DSH_VISION_ROUTER_MAX_TOKENS",
            "YOUNG_ROUTER_DSH_VISION_ROUTER_LOCAL_OLLAMA_ENABLED",
            "YOUNG_ROUTER_DSH_VISION_ROUTER_LOCAL_LM_STUDIO_ENABLED",
        ):
            env.pop(key, None)
        configured = self._configured_runtime_values(strict=strict)
        dsh_quick_values: dict[str, str] = {}
        for key in (*_DSH_VISION_ROUTER_QUICK_KEYS, *_DSH_VISION_ROUTER_LOCAL_QUICK_KEYS):
            raw = configured.pop(key, None)
            if raw not in {None, "", "inherit"}:
                dsh_quick_values[key] = raw
        if dsh_quick_values:
            try:
                dsh_payload = json.loads(configured.get(_DSH_VISION_ROUTER_CONFIG_KEY, "{}"))
            except (TypeError, ValueError):
                if strict:
                    raise RuntimeError("Runtime settings are invalid") from None
                dsh_payload = {}
            if not isinstance(dsh_payload, dict):
                if strict:
                    raise RuntimeError("Runtime settings are invalid")
                dsh_payload = {}
            for key, json_key in _DSH_VISION_ROUTER_QUICK_KEYS.items():
                if key not in dsh_quick_values:
                    continue
                raw = dsh_quick_values[key]
                if json_key in {"enabled", "freeFallback"}:
                    dsh_payload[json_key] = raw == "on"
                elif json_key in {"timeoutSeconds", "maxTokens"}:
                    dsh_payload[json_key] = int(raw)
                else:
                    dsh_payload[json_key] = raw
            for key, json_key in _DSH_VISION_ROUTER_LOCAL_QUICK_KEYS.items():
                if key not in dsh_quick_values:
                    continue
                local = dsh_payload.get(json_key)
                if not isinstance(local, dict):
                    local = {}
                local["enabled"] = dsh_quick_values[key] == "on"
                dsh_payload[json_key] = local
            configured[_DSH_VISION_ROUTER_CONFIG_KEY] = json.dumps(
                dsh_payload,
                ensure_ascii=False,
                separators=(",", ":"),
                allow_nan=False,
            )
        env["PI_CODING_AGENT_DIR"] = str(self.paths.root)
        # The native preview port is a host-owned isolation boundary. A
        # persisted user setting must not redirect an isolated preview back
        # onto production's 4000 listener.
        forced_port = self._environment.get("LITELLM_PORT")
        env.update(configured)
        if forced_port is not None:
            env["LITELLM_PORT"] = forced_port
        # The last writer is the host itself.  A value that arrived in the
        # document, or one the setting pane stores, must not move the listener
        # the reverse proxy and the health probe already name -- the same
        # reasoning as the key above.  A desktop states no port (see
        # host_profile.stated_port), so there the setting stays the only one.
        from . import host_profile

        stated_port = host_profile.stated_port()
        if stated_port is not None:
            env["LITELLM_PORT"] = str(stated_port)
        env["LITELLM_RUNTIME_ROOT"] = str(self.paths.root)
        # CPython reads these before ``sitecustomize`` can run. The wrapper keeps
        # its own imports out of the signed bundle; imports made after this
        # module is loaded are redirected with the explicit writable cache.
        env["LITELLM_CONFIG_FILE"] = str(self.paths.config)
        env["LITELLM_RUNTIME_CONFIG"] = str(self.paths.runtime_config)
        # LiteLLM reads ``LITELLM_MASTER_KEY`` before it loads any document and
        # falls back to it only when the document states no ``master_key``.
        # Handing the child the document's own key as well leaves no instant in
        # which a worker serves with no key at all: without it, a worker that
        # came up between the environment read and the config load knew no key,
        # so every client's key looked like an unknown virtual key and the
        # proxy answered "No connected db." until that worker was replaced.
        master_key = self._configured_master_key()
        if master_key:
            env["LITELLM_MASTER_KEY"] = master_key
        env["YOUNG_ROUTER_RUNTIME_SETTINGS_FILE"] = str(self.paths.settings)
        env["LITELLM_NATIVE_PID_FILE"] = str(self.paths.pid)
        env["YOUNG_ROUTER_ROUTE_RECOVERY_STATE_FILE"] = str(self.paths.recovery)
        env["YOUNG_ROUTER_DEPLOYMENT_COOLDOWN_FILE"] = str(self.paths.cooldowns)
        env["YOUNG_ROUTER_DEPLOYMENT_CONCURRENCY_FILE"] = str(self.paths.concurrency)
        env["YOUNG_ROUTER_SESSION_DEPLOYMENT_AFFINITY_FILE"] = str(self.paths.affinity)
        # Keep request summaries beside the managed configuration for both
        # Finder-launched and terminal-launched Core processes.  The native
        # preview path sets this explicitly too; production must not rely on
        # an inherited shell environment.
        env["LITELLM_RECENT_REQUESTS_LOG"] = str(self.paths.root / "recent-requests.jsonl")
        # LiteLLM resolves dotted callbacks relative to the staged config
        # before falling back to imports.  ``sitecustomize`` owns that safe,
        # allowlisted fallback for ``young_router.*``; make it available to
        # the proxy process together with the bundled package root.
        core_root = Path(__file__).resolve().parents[2]
        python_path = [str(core_root)]
        inherited_python_path = env.get("PYTHONPATH", "")
        if inherited_python_path:
            python_path.extend(
                item for item in inherited_python_path.split(os.pathsep) if item
            )
        env["PYTHONPATH"] = os.pathsep.join(dict.fromkeys(python_path))
        env["LITELLM_TEMPLATE_ROOT"] = str(core_root)
        env["YOUNG_ROUTER_PROXY_PROCESS"] = "1"
        env["YOUNG_ROUTER_TIMESTAMP_OUTPUT"] = "1"
        env["YOUNG_ROUTER_SERVICE_LOG"] = str(self.paths.root / "server.log")
        # The packaged LiteLLM already ships its model catalog.  Never make
        # each of the sixteen macOS worker starts wait on a best-effort
        # GitHub refresh before serving the local proxy.
        env["LITELLM_LOCAL_MODEL_COST_MAP"] = "true"
        env[CORE_PID_ENV] = str(os.getpid())
        if self._web_endpoint:
            # The page lives on this proxy's port and is answered by the Core
            # that wrote this down; the forwarder reads it from its own
            # environment rather than guessing a port number.
            env["YOUNG_ROUTER_CORE_IPC_ENDPOINT"] = self._web_endpoint
        # WorkBuddy routes resolve their loopback base URL and bearer from the
        # proxy's own environment; an already-running worker supplies them and
        # a configured route starts one at proxy launch (see ``start``).
        env.update(self._managed_worker_environment(autostart=False))
        return env

    def _configured_master_key(self) -> str:
        """The key the staged document states, for the child's environment."""

        from . import host_profile
        from .domains.runtime import master_key_from_document

        source = _provider_config_source(self.paths)
        try:
            text = source.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            # A host that states its own key hands *that* to the child even when
            # the editor document cannot be read: it is the key the staged
            # document carries, and reading the editor document here would state
            # a key the proxy does not accept.
            return host_profile.effective_master_key("")
        try:
            document_key = master_key_from_document(text)
        except Exception:
            document_key = ""
        return host_profile.effective_master_key(document_key)

    def _configured_port(self, env: Mapping[str, str] | None = None) -> int:
        if env is None:
            if self._configured_port_cache is not None:
                return self._configured_port_cache
            source = self._runtime_env(strict=False)
        else:
            source = env
        value = source.get("LITELLM_PORT", DEFAULT_LOCAL_PORT)
        try:
            port = int(value)
        except ValueError:
            port = DEFAULT_LOCAL_PORT
        if not 1 <= port <= 65535:
            port = DEFAULT_LOCAL_PORT
        if env is None:
            self._configured_port_cache = port
        return port

    def _recorded_port(self) -> int | None:
        """The port the managed service actually bound, if recorded."""

        try:
            raw = read_text(self.paths.port)
        except PersistenceError:
            return None
        if raw is None:
            return None
        try:
            port = int(raw.strip())
        except ValueError:
            return None
        return port if 1 <= port <= 65535 else None

    def _effective_port(self) -> int:
        """Prefer the bound port of the managed service over the preference.

        A host states its port in a reverse proxy and in a health probe, and a
        proxy started by an older build may have recorded one that is not the
        preference; health checks and the reported status must follow the port
        the owned process actually bound.
        """

        if self._read_owner_record() is not None:
            recorded = self._recorded_port()
            if recorded is not None:
                return recorded
        return self._configured_port()

    @staticmethod
    def _inherited_gateway_socket() -> int | None:
        """The listening socket systemd handed this process, if it did.

        A host publishes one port, and the proxy that answers on it takes ~18 s
        to boot with eight workers.  A restart therefore closed the listener for
        that long, and nginx -- which only holds a request when the connection is
        established -- answered every client with its own 502 in the meantime
        (measured 2026-11-20: 316 of them across one restart, and Codex spent
        its whole reconnect budget in seconds).

        With a socket unit the listener belongs to systemd, so it is never
        closed: connections wait in the backlog while the new proxy boots and are
        served as soon as it binds.  systemd passes the descriptor as fd 3 with
        ``LISTEN_FDS``/``LISTEN_PID``; this returns the number to hand to the
        child, or ``None`` when the app was started without socket activation.
        """

        if os.name == "nt":
            return None
        try:
            listen_pid = int(os.environ.get("LISTEN_PID") or 0)
            listen_fds = int(os.environ.get("LISTEN_FDS") or 0)
        except ValueError:
            return None
        if listen_pid != os.getpid() or listen_fds < 1:
            return None
        # The descriptors systemd passes are 3..3+listen_fds-1; the gateway is
        # the first (and, on this host, the only) one.
        return 3

    @staticmethod
    def _inherited_gateway_port(fd: int) -> int | None:
        """The port the inherited descriptor is bound to, when it says."""

        try:
            family = socket.AF_INET6 if socket.has_ipv6 else socket.AF_INET
            with socket.socket(fileno=os.dup(fd)) as probe:
                address = probe.getsockname()
        except OSError:
            return None
        if isinstance(address, tuple) and len(address) >= 2:
            port = address[1]
            if isinstance(port, int) and 1 <= port <= 65535:
                return port
        return None

    @staticmethod
    def _port_available(port: int, address: str) -> bool:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                probe.bind((address, port))
            except OSError:
                return False
        return True

    @staticmethod
    def _listening_pids(port: int) -> list[int] | None:
        """The pids listening on ``port``, or ``None`` when this host cannot say.

        ``None`` and ``[]`` are different answers here: an empty list is the
        tools stating that nothing listens, while ``None`` is a host whose tools
        are missing or refused the question -- which is why the caller words
        those two apart instead of reporting "nothing holds the port" for a port
        it just failed to bind.

        Nothing new is required: ``lsof`` is what macOS ships and what the
        gateway image carries, ``ss`` is the Linux fallback for an image that
        trimmed lsof, and ``netstat`` is the Windows answer.
        """

        environment = os.environ.copy()
        environment["LC_ALL"] = "C"
        if os.name == "nt":
            return CoreServiceController._windows_listening_pids(port, environment)
        attempts = (
            (["lsof", "-nP", "-iTCP:%d" % port, "-sTCP:LISTEN", "-t"], CoreServiceController._parse_lsof_pids),
            (["ss", "-H", "-ltnp", "sport = :%d" % port], CoreServiceController._parse_ss_pids),
        )
        answered = False
        found: list[int] = []
        for command, parse in attempts:
            try:
                result = subprocess.run(
                    command,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    text=True,
                    timeout=2.0,
                    check=False,
                    env=environment,
                )
            except (OSError, subprocess.SubprocessError):
                continue
            # A tool that ran is the answer even when it matched nothing:
            # lsof exits 1 for "no open files", which is not a failure here.
            answered = True
            found.extend(parse(result.stdout))
            if found:
                break
        if not answered:
            return None
        return list(dict.fromkeys(pid for pid in found if pid > 0))

    @staticmethod
    def _parse_lsof_pids(output: str) -> list[int]:
        pids: list[int] = []
        for line in output.splitlines():
            try:
                pids.append(int(line.strip()))
            except ValueError:
                continue
        return pids

    @staticmethod
    def _parse_ss_pids(output: str) -> list[int]:
        pids: list[int] = []
        for line in output.splitlines():
            for match in re.finditer(r"pid=(\d+)", line):
                pids.append(int(match.group(1)))
        return pids

    @staticmethod
    def _windows_listening_pids(port: int, environment: Mapping[str, str]) -> list[int] | None:
        try:
            result = subprocess.run(
                ["netstat", "-ano", "-p", "TCP"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=5.0,
                check=False,
                env=dict(environment),
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if result.returncode != 0:
            return None
        pids: list[int] = []
        for line in result.stdout.splitlines():
            fields = line.split()
            # proto, local address, foreign address, state, pid
            if len(fields) < 5 or fields[0].upper() != "TCP" or fields[3].upper() != "LISTENING":
                continue
            if fields[1].rsplit(":", 1)[-1] != str(port):
                continue
            try:
                pids.append(int(fields[4]))
            except ValueError:
                continue
        return list(dict.fromkeys(pid for pid in pids if pid > 0))

    def _recorded_pid(self) -> int | None:
        try:
            raw = read_text(self.paths.pid)
            if raw is None:
                return None
            raw = raw.strip()
            pid = int(raw)
        except (PersistenceError, ValueError):
            return None
        record = self._read_owner_record()
        if record is None or pid <= 0 or record.pid != pid:
            return None
        identity = self._process_identity(pid)
        if identity is None or not secrets.compare_digest(identity, record.identity):
            return None
        if not self._posix_process_has_token(pid, record.token):
            return None
        return pid

    def _pid(self) -> int | None:
        """Return the proxy only when this exact Core owns it."""

        pid = self._recorded_pid()
        record = self._read_owner_record()
        core = self._core_identity()
        if pid is None or record is None or core is None:
            return None
        core_pid, core_identity = core
        if record.core_pid != core_pid or not secrets.compare_digest(record.core_identity, core_identity):
            return None
        return pid

    @staticmethod
    def _process_group_members(pgid: int) -> list[int]:
        """Every live pid whose process group is ``pgid``, read off the table."""

        if os.name == "nt" or not hasattr(os, "killpg"):
            return []
        try:
            result = subprocess.run(
                ["ps", "-Ao", "pid=,pgid="],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=2.0,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return []
        if result.returncode != 0:
            return []
        members: list[int] = []
        for line in result.stdout.splitlines():
            fields = line.split()
            if len(fields) != 2:
                continue
            try:
                member, group = int(fields[0]), int(fields[1])
            except ValueError:
                continue
            if group == pgid:
                members.append(member)
        return members

    def _recorded_proxy_group_is_ours(self) -> bool:
        """Whether a surviving process group is the child this Core recorded.

        The launch opens a new session, so the group id *is* the recorded pid.
        A master can die while the forkservers and workers it created keep the
        listening socket they inherited: the port still answers, the pid the
        record names is gone, and every ownership check that starts from that
        pid therefore finds nothing.  The tree is still this installation's,
        and the evidence is two-sided: a process is still in the recorded
        group, and it still carries the owner token minted into that child's
        environment.
        """

        record = self._read_owner_record()
        if record is None or os.name == "nt":
            return False
        members = [pid for pid in self._process_group_members(record.pid) if pid != os.getpid()]
        return any(self._posix_process_has_token(pid, record.token) for pid in members)

    def _recorded_proxy_is_orphaned(self) -> int | None:
        """Return only a verified proxy whose recorded Core has exited."""

        pid = self._recorded_pid()
        record = self._read_owner_record()
        if record is None:
            return None
        if pid is None:
            # The master died before its tree did.  Projecting this as stopped
            # is what makes a normal start end the survivors first: without it
            # the port answers, no pid is owned, and the service row said
            # "unknown" with no control at all -- a state only a relaunch could
            # leave, over a proxy this installation had started itself.
            return record.pid if self._recorded_proxy_group_is_ours() else None
        current_core = self._core_identity()
        if current_core is not None:
            current_pid, current_identity = current_core
            if record.core_pid == current_pid and secrets.compare_digest(record.core_identity, current_identity):
                return None
        recorded_core_identity = self._process_identity(record.core_pid)
        if recorded_core_identity is not None and secrets.compare_digest(recorded_core_identity, record.core_identity):
            return None
        return pid

    def _recorded_proxy_within_startup_grace(self) -> bool:
        """Whether the owned child was launched inside its own boot window.

        The pid file is written the instant the child is spawned, so its mtime
        is this installation's launch record.  A child inside the window has
        not answered a probe yet because it cannot: the interpreter is still
        importing the runtime the proxy loads.  Every window that polled in
        that gap used to be told 不健康 and shown one recovery control for a
        proxy that was already starting correctly.
        """

        try:
            launched = self.paths.pid.stat().st_mtime
        except OSError:
            return False
        return time.time() - launched < SERVICE_STARTUP_GRACE_SECONDS

    def _health(self, port: int | None = None) -> bool:
        """Whether the managed proxy answers its own liveness endpoint.

        Every snapshot asks this, and on a stopped proxy the answer is a
        connection refusal that costs a full TCP setup per window per poll.
        A *positive* answer is reused for a moment because a proxy that just
        answered cannot have stopped without this process knowing -- an
        operation here, or the death its own next liveness check reports.

        A negative answer is what notices a proxy which started while no window
        was waiting on the start itself, so it cannot be reused for long.  It is
        still reused for ``SERVICE_HEALTH_MISS_CACHE_SECONDS``: a probe against a
        port a booting master has bound but cannot yet answer is a *timeout*, and
        charging that to every open window's poll made the whole settings shell
        unresponsive for as long as the boot lasted.  The probe itself is bounded
        by ``SERVICE_HEALTH_PROBE_TIMEOUT_SECONDS`` for the same reason.
        """

        target_port = self._effective_port() if port is None else port
        memo = self._health_cache
        now = time.monotonic()
        if memo is not None and memo[0] == target_port:
            if memo[2] and now - memo[1] < SERVICE_STATUS_CACHE_SECONDS:
                return True
            # A refusal or a timeout is not a settled answer about a proxy that
            # is still booting.  It is still reused for one short moment, so a
            # port held by a master that has not finished importing is not
            # charged to every open window's poll at once.
            if not memo[2] and now - memo[1] < SERVICE_HEALTH_MISS_CACHE_SECONDS:
                return False
        request = urllib.request.Request(
            f"http://127.0.0.1:{target_port}/health/liveliness",
            headers=browser_request_headers(),
            method="GET",
        )
        try:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(request, timeout=SERVICE_HEALTH_PROBE_TIMEOUT_SECONDS) as response:
                status = getattr(response, "status", None)
                if status is None:
                    status = response.getcode()
                healthy = isinstance(status, int) and 200 <= status < 300
        except Exception:
            healthy = False
        self._health_cache = (target_port, now, healthy)
        return healthy

    def _health_refused(self, port: int | None = None) -> bool:
        """Whether the health listener is gone (connections are refused).

        A recorded proxy whose master process is still alive but whose
        uvicorn workers have all exited refuses new connections while the
        master lingers in interpreter finalization.  This distinguishes a
        dead-but-recorded zombie from a live service that is merely slow
        (whose health probe times out instead of refusing).
        """

        target_port = self._effective_port() if port is None else port
        request = urllib.request.Request(
            f"http://127.0.0.1:{target_port}/health/liveliness",
            headers=browser_request_headers(),
            method="GET",
        )
        try:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(request, timeout=0.5):
                return False
        except urllib.error.URLError as exc:
            return isinstance(exc.reason, ConnectionRefusedError)
        except Exception:
            return False

    def _stage_runtime_config(self) -> None:
        # Stage the one document this installation has.  ``config`` and the
        # editor's own default both come from ``config_paths``, so there is no
        # longer a second candidate whose older contents could be copied back
        # over the document the proxy has to read.
        source = _provider_config_source(self.paths)
        if not source.exists():
            raise RuntimeError(self._missing_configuration_problem())
        from ..config.schema import _load_yaml

        try:
            document = _load_yaml(source)
            staged = _router_settings_with_retry_counts(document)
            retired = _retired_references_rewritten(staged if staged is not None else document)
            if retired is not None:
                staged = retired
            # A host serves a projection of this document, not the document:
            # see ``host_profile``.  Applied here, at staging, so every path
            # that reaches the proxy -- a pull, an Apply, a start -- loads the
            # same answer and the editor document keeps everything.  A desktop
            # stages the bytes it was given, comments and all, which is why this
            # reads ``staged or document``: ``None`` above means "nothing to
            # rewrite", not "no document".
            from . import host_profile

            if host_profile.active():
                source_document = staged if staged is not None else document
                if isinstance(source_document, dict):
                    staged = host_profile.document(source_document, host_profile.stated_key())
            if staged is None:
                payload = source.read_bytes()
            else:
                import yaml

                payload = yaml.safe_dump(
                    staged,
                    allow_unicode=True,
                    default_flow_style=False,
                    sort_keys=False,
                    width=1000,
                ).encode("utf-8")
            # The staged document is also the document the provider editor
            # writes, so an unchanged restage used to replace it with the same
            # bytes and move its timestamp.  The client-model watcher reads that
            # timestamp as "somebody else edited the roster", queues a reload,
            # and that reload's own restage moved it again: the proxy replaced
            # its workers back to back while every window stayed on 启动中.  A
            # restage that would write what is already there is a no-op.
            if self._runtime_document_holds(payload):
                return
            atomic_write_bytes(self.paths.runtime_config, payload)
        except PersistenceError:
            raise
        except Exception as exc:
            # The caller is a service start, whose failure has one generic
            # sentence because a window shows it.  Whoever reads the host's log
            # afterwards needs the real reason: this is the path that fails
            # after the previous proxy has already been stopped.
            _note("staging the document before the proxy starts failed", trace=exc)
            raise RuntimeError("Provider/model configuration is invalid") from None

    def _runtime_document_holds(self, payload: bytes) -> bool:
        """Whether the staged document already has exactly these bytes."""

        try:
            return self.paths.runtime_config.read_bytes() == payload
        except OSError:
            return False

    def _missing_configuration_problem(self) -> str:
        """Why staging had nothing to read, named so the old copy is findable.

        A root-level ``config.yaml`` beside the live document is the fingerprint
        of the two-path layout this installation no longer has.  Saying only
        "unavailable" left the user with a stale file nothing writes and no way
        to know the configuration they had been editing was in it.
        """

        retired = config_paths.stale_document(self.paths.root)
        if retired is not None:
            return (
                f"Provider/model configuration is unavailable: the live document is "
                f"{self.paths.config}, and {retired} is a retired copy this app no "
                f"longer reads (move it into place or remove it)"
            )
        return "Provider/model configuration is unavailable"

    def stage_runtime_config(self, _operation: object = None) -> dict[str, Any]:
        """Restage the runtime document and answer what the proxy would read.

        The answer compares the served settings after staging. The desktop can
        use the same file for both the editor and the proxy, so a parked row can
        change its bytes without changing any of the proxy's deployments.

        ``_operation`` is accepted because every service handler is invoked with
        its own name; this one stages a document and never touches the child.
        """

        from ..adapters import managed_base_references

        managed_references = managed_base_references()

        def required_workers() -> set[str]:
            config = read_text(self.paths.runtime_config) or ""
            return {ref for ref in managed_references if ref in config}

        previous_workers = required_workers()
        self._stage_runtime_config()
        # The master that forks rolling replacements retains its launch
        # environment. Capture changes before staging overwrites the old file.
        return {
            "fingerprint": self.runtime_fingerprint(),
            "requires_restart": previous_workers != required_workers(),
        }

    def runtime_fingerprint(self) -> str | None:
        """Compare served settings without counting providers that serve no route."""

        import yaml

        from ..config.dump import _YAML_DUMPER
        from ..config.schema import _load_yaml

        try:
            document = _load_yaml(self.paths.runtime_config)
        except (OSError, ValueError):
            return None
        # model_list contains the deployed routes with their YAML aliases
        # resolved. Keep those providers' settings and every other section.
        # If a deployment has no explicit owner, keep the full provider map.
        owners = [entry["model_info"].get("provider") for entry in document["model_list"]]
        if all(isinstance(owner, str) and owner for owner in owners):
            served = set(owners)
            providers = document.pop("providers", {})
            active = {name: provider for name, provider in providers.items() if name in served}
            if active:
                document["providers"] = active
        payload = yaml.dump(document, Dumper=_YAML_DUMPER, sort_keys=False)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def reset_transient_routing_state(self) -> None:
        """Remove recovery/cooldown data before a new app/proxy run.

        Session deployment affinity is kept because it ties a prompt-cache
        namespace to the deployment that warmed it. Deleting it on every worker
        reload made the next Pi turn cold-start on another account and lose
        encrypted reasoning continuity; stale entries are bounded and ignored
        when their deployment is no longer configured.
        """

        for path in (self.paths.recovery, self.paths.cooldowns):
            try:
                runtime_store.delete_document(path)
            except OSError as exc:
                raise RuntimeError("Transient routing state could not be reset") from exc

    def status(self, *, force: bool = True) -> dict[str, Any]:
        # Snapshot requests can arrive from every open native window. Keep
        # that read-only projection cheap; explicit health/lifecycle actions
        # pass force=True and retain real-time ownership checks.
        now = time.monotonic()
        cached = self._status_cache
        # A settled answer is shared by every open window for a moment.  A
        # transitional one is not reused: serving "starting" again from this
        # cache is exactly what leaves a window stating it for up to the cache's
        # whole lifetime after the service has already come up.
        if (
            not force
            and cached is not None
            and cached[1].get("state") == "running"
            and now - cached[0] < SERVICE_STATUS_CACHE_SECONDS
        ):
            return copy.deepcopy(cached[1])
        pid = self._pid()
        port = self._effective_port()
        healthy = self._health(port)
        if healthy and pid is not None:
            state = "running"
        elif pid is not None:
            state = "starting" if self._recorded_proxy_within_startup_grace() else "unhealthy"
        elif force and self._recorded_proxy_is_orphaned() is not None:
            # A verified child of a dead Core is recoverable by normal start;
            # it is not an unrelated listener occupying the configured port.
            # A window's poll (``force=False``) must not run the process-table
            # scan that verifies it: during a replacement that scan waits on
            # ``ps``, and every window's one-second poll queued behind it.  A
            # start or stop reads the real ownership; a projection answers
            # "stopped" until that action repairs it.
            state = "stopped"
        elif healthy:
            # A listener without this Core process's private ownership record
            # must never be stopped or adopted implicitly.
            state = "unknown"
        else:
            state = "stopped"
        result: dict[str, Any] = {
            "state": state,
            "auto_start_state": self.autostart_status(),
            "launch_background_state": self.launch_background_status(),
            "auto_update_enabled": not self.paths.auto_update_disabled.exists(),
        }
        if pid is not None:
            result["pid"] = pid
        if state == "running":
            self._startup_failure = None
            result["port"] = port
        else:
            # A port this machine will not let this installation bind is the
            # fact behind a start that refuses to run, and the one state a
            # person remedies by ending the process holding it.  It is asked
            # only while no proxy of this installation is alive: a live proxy
            # holds its own port, which is not a conflict, and a port it does
            # not hold is not the port the next start would use.
            conflict = self._port_conflict() if pid is None else None
            if conflict is not None:
                result["port_conflict"] = conflict
            elif self._startup_failure:
                result["detail"] = self._startup_failure
        result["route_recovery"] = self._recovery_summary()
        result["webdav"] = self._webdav_summary()
        self._status_cache = (now, copy.deepcopy(result))
        return result

    def _port_conflict(self) -> dict[str, Any] | None:
        """The port this installation serves on, when it cannot bind it.

        A host that inherits its listener from systemd already owns the port, so
        nothing can hold it away from the proxy; that case is never a conflict.
        Which process holds it is deliberately not in this projection: naming
        one costs a spawned ``lsof`` on every window's poll, and a name read a
        moment ago is exactly the kind of stale fact a destructive confirmation
        must not carry.  The action that ends the holder resolves it itself, at
        the moment it acts.
        """

        if self._inherited_gateway_socket() is not None:
            return None
        from . import host_profile

        port = self._configured_port()
        if self._port_available(port, host_profile.proxy_bind()):
            return None
        return {"port": port}

    def dispatch(self, operation: str) -> dict[str, Any]:
        """Execute one supported lifecycle/menu operation and return status."""

        normalized = operation.strip().replace("-", "_")
        methods = {
            "start": self.start,
            "start_async": self.start,
            "stop": self.stop,
            "restart": self.restart,
            "reclaim_port": self.reclaim_port,
            "reload": self.reload,
            "health": lambda: self.status(force=True),
            "status": lambda: self.status(force=False),
            "autostart_enable": self.autostart_enable,
            "autostart_disable": self.autostart_disable,
            "autostart_status": lambda: {"auto_start_state": self.autostart_status(), **self.status(force=True)},
            "launch_background_enable": self.launch_background_enable,
            "launch_background_disable": self.launch_background_disable,
            "launch_background_status": lambda: {
                "launch_background_state": self.launch_background_status(),
                **self.status(force=True),
            },
            "auto_update_enable": lambda: self.set_auto_update(True),
            "auto_update_disable": lambda: self.set_auto_update(False),
        }
        method = methods.get(normalized)
        if method is None:
            raise RuntimeError("The requested service operation is unavailable")
        result = method()
        if not isinstance(result, Mapping):
            raise RuntimeError("LiteLLM service returned invalid status")
        return dict(result)

    def start(self) -> dict[str, Any]:
        current = self.status(force=True)
        if current["state"] == "running":
            return current
        # A start that is still inside the child's own boot window already has
        # a proxy on the way up.  Launching a second one would bind the next
        # free port and leave the first unreachable, so the honest answer is
        # the state that launch is in.
        if current["state"] == "starting" and self._pid() is not None:
            return current
        # A recorded proxy whose master is still alive but whose listener is
        # gone is a zombie: workers exited while the uvicorn supervisor
        # lingered in interpreter finalization, so the pid file still points
        # at a process that refuses new connections.  Tear it down here so
        # start/restart recovers without waiting for the master to exit on
        # its own or for a human to intervene.  A live service that is
        # merely slow times out on the health probe instead of refusing it,
        # and is never killed by this path.
        zombie_pid = self._recorded_pid()
        if zombie_pid is not None and self._health_refused():
            self._stop_process_group(zombie_pid)
            self._remove_owner_files()
            self._invalidate_status_cache()
            current = self.status(force=True)
        orphaned_pid = self._recorded_proxy_is_orphaned()
        if orphaned_pid is not None:
            self._stop_process_group(orphaned_pid)
            self._remove_owner_files()
            current = self.status(force=True)
        if current["state"] == "unhealthy":
            raise RuntimeError("A managed LiteLLM service is already active")
        from . import host_profile

        proxy_bind = host_profile.proxy_bind()
        self._stage_runtime_config()
        self.reset_transient_routing_state()
        self.paths.runtime_config.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        # A supervised start has no window to show its progress, and the step it
        # stops at is the whole diagnosis: staging, the managed workers, or the
        # launch itself.  Three lines per start, on the host's own log.
        _note("staged the document; starting the proxy")
        environment = self._runtime_env()
        # The proxy resolves the WorkBuddy base URLs and the loopback bearer
        # from its own environment, so the worker has to be listening before
        # the child launches and its port must never enter config.yaml.
        environment.update(self._managed_worker_environment(autostart=True))
        _note("managed workers answered; launching the proxy")
        owner_token = secrets.token_urlsafe(OWNER_TOKEN_BYTES)
        environment[OWNER_TOKEN_ENV] = owner_token
        # The port is the address every client was handed, so an occupied one
        # is stated before the child is spawned rather than answered by a proxy
        # on some other port: stepping forward leaves every status line reading
        # "running" while every client is pointed at a port nothing serves
        # (measured 2026-11-04: a leftover proxy on 12390 while the install had
        # silently moved to 12391).  Ending the process that holds it is a
        # person's decision, offered in the General pane (``reclaim_port``).
        configured_port = self._configured_port(environment)
        stated_port = host_profile.stated_port()
        listen_fd = self._inherited_gateway_socket()
        if listen_fd is not None:
            # The descriptor names the port; health checks must probe the port
            # the inherited listener actually answers on, not the preference
            # (measured: it recorded 4402 and served 4401).
            inherited_port = self._inherited_gateway_port(listen_fd)
            if inherited_port is not None:
                stated_port = inherited_port
        if listen_fd is not None:
            # Already bound by this host: this is the port, and nothing here can
            # be occupied -- the listener is what this process serves with.
            port = stated_port if stated_port is not None else configured_port
        else:
            port = stated_port if stated_port is not None else configured_port
            if not self._port_available(port, proxy_bind):
                raise PortUnavailable(port)
        environment["LITELLM_PORT"] = str(port)
        if listen_fd is not None:
            # The child serves the descriptor systemd owns instead of binding a
            # new one, so the port keeps accepting while it boots.  The systemd
            # bookkeeping variables are cleared: the proxy gets an explicit
            # number and must not try to read them for itself.
            environment["YOUNG_ROUTER_PROXY_LISTEN_FD"] = str(listen_fd)
        for inherited_key in ("LISTEN_FDS", "LISTEN_PID", "LISTEN_FDNAMES"):
            environment.pop(inherited_key, None)
        workers = environment.get("LITELLM_NUM_WORKERS", MACOS_DEFAULT_WORKERS if sys.platform == "darwin" else "16")
        launcher = [self.litellm_bin]
        if os.name == "nt" and Path(self.litellm_bin).suffix.lower() in {".cmd", ".bat"}:
            # Packaged Windows installs expose a small command shim for users,
            # but CreateProcess cannot execute batch files with shell=False.
            # Start LiteLLM through the bundled interpreter instead.
            launcher = [
                self.python,
                "-c",
                "from litellm import run_server; run_server()",
            ]
        if os.name != "nt":
            # Every POSIX host starts the app this repository publishes, not
            # LiteLLM's module: the gateway object is LiteLLM's app plus the
            # page and its API on ``/ui`` and ``/ipc``, the provider-side search
            # route, the image-context endpoint and the managed workers.  Naming
            # ``litellm.proxy.proxy_server`` answered ``/v1`` correctly while
            # every one of those returned 404, so a host started from here was
            # the only one running without the app on it -- the gateway's own
            # launcher already names this module.
            # The forkserver launcher is POSIX, not macOS; Windows has neither
            # forkserver nor SIGHUP and keeps LiteLLM's own CLI below.
            command = [
                self.python,
                "-m",
                "young_router.proxy.macos_proxy",
                "--config",
                str(self.paths.runtime_config),
                "--host",
                proxy_bind,
                "--port",
                str(port),
                "--workers",
                str(workers),
            ]
        else:
            command = [
                *launcher,
                "--config",
                str(self.paths.runtime_config),
                "--host",
                proxy_bind,
                "--port",
                str(port),
                "--num_workers",
                str(workers),
                "--telemetry",
                "False",
            ]
        server_log = self.paths.root / "server.log"
        server_log.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        process = None
        launch_error = None
        try:
            with server_log.open("a", encoding="utf-8") as server_log_handle:
                # Byte boundary on the actual descriptor inherited by the child,
                # before even a process that exits during owner registration runs.
                offset = os.fstat(server_log_handle.fileno()).st_size
                process = subprocess.Popen(
                    command,
                    cwd=self.paths.root,
                    env=environment,
                    stdin=subprocess.DEVNULL,
                    stdout=server_log_handle,
                    stderr=subprocess.STDOUT,
                    start_new_session=os.name != "nt",
                    close_fds=True,
                    pass_fds=(listen_fd,) if listen_fd is not None else (),
                )
            _note("proxy launched: pid %d on port %d" % (process.pid, port))
            self._write_owner_record(process, owner_token)
            atomic_write_text(self.paths.pid, f"{process.pid}\n")
            atomic_write_text(self.paths.port, f"{port}\n")
            self._invalidate_status_cache()
        except (OSError, PersistenceError) as exc:
            # _write_owner_record polls the child itself. A fast import error
            # can therefore look like an ownership write failure.
            launch_error = exc
        else:
            deadline = time.monotonic() + min(
                max(float(environment.get("LITELLM_HEALTH_WAIT_SECONDS", DEFAULT_SERVICE_HEALTH_WAIT_SECONDS)), 1),
                MAX_SERVICE_HEALTH_WAIT_SECONDS,
            )
            while time.monotonic() < deadline:
                if self._health():
                    return self.status(force=True)
                if process.poll() is not None:
                    break
                time.sleep(0.1)
        # Poll before teardown can turn a timeout (None) into a signal. A
        # spawn or persistence error without a child exit is not a timeout.
        returncode = process.poll() if process is not None else None
        if process is not None:
            self._stop_process_group(process.pid)
        self._remove_owner_files()
        self._invalidate_status_cache()
        if launch_error is not None and returncode is None:
            raise RuntimeError("LiteLLM service could not start") from launch_error
        from ..startup_diagnostics import startup_failure

        self._startup_failure = startup_failure(server_log, offset, returncode)
        raise RuntimeError(f"LiteLLM service did not become healthy: {self._startup_failure}")

    @staticmethod
    def _rolling_restart(pid: int) -> bool:
        """Replace every proxy worker without ever closing the listener.

        ``SIGTERM`` is the wrong signal for a *restart*: this process group is
        torn down as a group, so the uvicorn workers stop accepting in the same
        instant as the proxy that feeds them, the listening socket closes, and
        the port refuses connections until a whole new interpreter has imported
        LiteLLM again -- measured here as 38 s of ``ECONNREFUSED`` on the real
        sixteen-worker proxy, which is what turned every settings apply into
        the broken answers the user was seeing.

        ``SIGHUP`` is the rolling restart uvicorn's supervisor already owns: it
        keeps ``self.sockets`` (so the port stays bound and keeps accepting),
        starts each replacement worker, waits for it to report ready, and only
        then retires the worker it replaces.  A turn already streaming finishes
        on the worker that owns it, and a request that arrives mid-roll is
        served by whichever generation is up.  Measured with the same harness:
        no refusal in 258 consecutive probes across a 29 s roll, the new
        document served 1.1 s in, and the in-flight stream still ended with
        ``[DONE]``.

        The role this plays is narrower than it looks: this is the *same*
        process, so it is how a committed document reaches the workers, not a
        way to replace a wedged proxy.  A stop that must actually end the
        service (``stop``, a failed health check, a replacement Core) still
        uses the ordered drain below.
        """

        # SIGHUP is a POSIX signal, and this rolling path is the macOS managed
        # proxy's.  Windows has neither the signal nor the supervisor, so the
        # caller falls back to the replace-the-process path there.
        sighup = getattr(signal, "SIGHUP", None)
        if os.name == "nt" or sighup is None:
            return False
        try:
            os.kill(pid, sighup)
        except OSError:
            return False
        return True

    @staticmethod
    def _process_group_alive(pgid: int) -> bool:
        """Whether any running process is left in ``pgid``.

        ``killpg(.., 0)`` is the cheap probe.  macOS answers ``EPERM`` while the
        group's only remaining member is a zombie this process cannot reap yet;
        a zombie holds no listener and is not a process a stop has to wait for,
        so that answer counts as gone.
        """

        if not hasattr(os, "killpg"):
            return False
        try:
            os.killpg(pgid, 0)
        except OSError:
            return False
        return True

    @staticmethod
    def _group_alive(pid: int) -> bool:
        if hasattr(os, "killpg"):
            return CoreServiceController._process_group_alive(pid)
        return CoreServiceController._process_alive(pid)

    @staticmethod
    def _reap_own_child(pid: int) -> None:
        """Collect the exit of a child this process started, if it has one.

        A stopped proxy is this Core's own child.  Nobody collected it, so it
        stayed a zombie in its own process group -- and a group whose only
        member is a zombie still answers ``killpg(.., 0)`` with success.  The
        drain wait below therefore never saw the group go away, and burned its
        whole budget (four hours, before this was found) with nothing serving.
        """

        try:
            os.waitpid(pid, os.WNOHANG)
        except (ChildProcessError, OSError):
            # Not this process's child, or already collected by whoever owns it.
            pass

    @classmethod
    def _stop_process_group(cls, pid: int) -> None:
        """Kill the proxy's process group, and collect it.

        A stop is a kill, not a drain.  A graceful bound only decides how long
        a replacement waits before it does this anyway, and every request
        arriving in that window is refused either way -- so the wait buys
        nothing and costs the port.  It cost three minutes of 502 on a host once,
        waiting out a bound that was four hours long.

        What is left is the part that is not optional: the killed leader is this
        process's own child, and an uncollected child stays a member of its
        group.  A group whose only member is a zombie still answers
        ``killpg(.., 0)``, so anything that waits on this group afterwards waits
        forever unless the zombie is collected here.
        """

        try:
            if hasattr(os, "killpg"):
                os.killpg(pid, signal.SIGKILL)
            else:
                os.kill(pid, signal.SIGKILL)
        except OSError:
            return
        settle = time.monotonic() + _STOP_SETTLE_SECONDS
        while time.monotonic() < settle:
            cls._reap_own_child(pid)
            if not cls._group_alive(pid):
                return
            time.sleep(0.05)

    def stop(self) -> dict[str, Any]:
        self._startup_failure = None
        return self._stop_proxy()

    def _stop_proxy(self) -> dict[str, Any]:
        pid = self._pid() or self._recorded_proxy_is_orphaned()
        if pid is None:
            # Do not erase an active replacement Core's ownership evidence.
            return self.status()
        self._stop_process_group(pid)
        self._remove_owner_files()
        self._invalidate_status_cache()
        return self.status()

    def restart(self) -> dict[str, Any]:
        # Kill, then start.  A replacement has nothing to serve with while it
        # waits for the old tree to finish what it accepted, and a client that
        # is mid-turn retries either way.
        self._stop_proxy()
        return self.start()

    def reclaim_port(self) -> dict[str, Any]:
        """End whatever holds this installation's port, then serve on it again.

        The port is the address every client was handed, so an occupied one is
        not something this app may route around by starting elsewhere: it used
        to step forward, which left every window stating 运行中 on a port
        nothing answered.  The remedy is the person's own -- the General pane
        offers it beside the port -- and it is exactly this: end the process
        listening there and start the proxy on that same number.

        Nothing here guesses.  A port that is already free runs the ordinary
        start; a proxy of this installation that already owns it is left alone;
        and a listener that cannot be named is an error rather than a restart
        into the same refusal.
        """

        if self._pid() is not None:
            # This installation's own proxy owns the port; there is nothing
            # behind it to end, and the row already offers 重启服务.
            return self.status(force=True)
        from . import host_profile

        if self._inherited_gateway_socket() is not None:
            raise RuntimeError("The proxy serves the socket this host passes to it")
        port = self._configured_port()
        bind = host_profile.proxy_bind()
        if not self._port_available(port, bind):
            pids = self._listening_pids(port)
            if not pids:
                # Nothing was named for a port this process just failed to
                # bind: restarting here would only repeat the same refusal.
                raise RuntimeError(
                    "The process listening on port %d could not be identified" % port
                )
            # A listener of this installation is not a foreign occupant: a
            # proxy left behind by an earlier Core is cleaned up by the start
            # below, which is the same repair 启动服务 performs, and its own
            # teardown order is the one that owns it.
            owned = {pid for pid in (self._recorded_pid(), self._recorded_proxy_is_orphaned()) if pid is not None}
            targets = [
                pid for pid in pids
                if pid > 1 and pid != os.getpid() and pid not in owned
            ]
            if targets:
                _note("ending pid(s) %s holding port %d" % (", ".join(str(pid) for pid in targets), port))
                self._end_port_holder(targets, port, bind)
        return self.start()

    def _end_port_holder(self, pids: Sequence[int], port: int, bind: str) -> None:
        """Stop the processes listening on ``port`` and wait for the port back.

        ``SIGTERM`` first, because a program that can close its listener should
        be allowed to; ``SIGKILL`` after it, because the port this app must serve
        on is not negotiable.  The holder is not this process's child, so there
        is nothing to collect -- only the port to wait for.
        """

        def released() -> bool:
            return self._port_available(port, bind)

        def signal_all(number: int) -> None:
            for pid in pids:
                try:
                    os.kill(pid, number)
                except OSError:
                    # Gone already, or owned by somebody who will refuse the
                    # signal; the wait below is what reports the difference.
                    continue

        signal_all(signal.SIGTERM)
        if self._await_port_release(released, pids):
            return
        signal_all(signal.SIGKILL)
        if self._await_port_release(released, pids):
            return
        raise RuntimeError("Port %d is still in use" % port)

    def _await_port_release(self, released: Callable[[], bool], pids: Sequence[int]) -> bool:
        """Wait out one signal, then report whether the port came back."""

        deadline = time.monotonic() + _PORT_RELEASE_SECONDS
        while time.monotonic() < deadline:
            if released():
                return True
            # Every holder is gone but the port is not: something this pass
            # cannot reach owns it now (or the kernel has not let go), so
            # waiting out the second signal would only delay the same answer.
            if not any(self._pid_exists(pid) for pid in pids):
                return released()
            time.sleep(0.05)
        return released()

    @staticmethod
    def _pid_exists(pid: int) -> bool:
        """Whether ``pid`` is a live process, without spawning ``ps`` per poll.

        ``os.kill(pid, 0)`` is the POSIX answer and costs a syscall; Windows has
        no such probe, so only there does a wait fall back to the handle check.
        """

        if os.name == "nt":
            return CoreServiceController._process_alive(pid)
        if pid <= 0:
            return False
        try:
            os.kill(pid, 0)
        except OSError:
            return False
        return True

    def reload(self) -> dict[str, Any]:
        """Reload the served document without a moment of refused service.

        A reload is a *configuration* change, not a teardown: the proxy that is
        running is exactly the one that should keep answering while its workers
        take the new document.  Falling back to stop/start is the previous
        behaviour and stays available for a proxy that cannot be signalled --
        it is simply the slower, service-interrupting path instead of the one
        every settings apply takes.

        What the workers read is the *staged* runtime document, so the same
        two pre-flight steps the replacing path performed are still owed here:
        the committed ``config.yaml`` is restaged into the document the proxy
        loads, and transient routing state is dropped for the run that is about
        to begin.  Rolling without restaging would replace every worker with
        one holding the document the proxy already had -- a reload that reports
        success and changes nothing.
        """

        pid = self._pid()
        if pid is None:
            raise RuntimeError("No managed LiteLLM service is running")
        # Stage before signalling.  The workers load the staged document as they
        # come up, so a roll started before the new bytes are in place would
        # bring up replacements carrying the document the proxy already had.
        staged = self.stage_runtime_config()
        self.reset_transient_routing_state()
        if staged["requires_restart"]:
            return self.restart()
        if self._rolling_restart(pid):
            # A positive answer is memoized, so drop the pre-roll one before
            # probing; otherwise the wait can finish on an answer recorded
            # before the reload was even signalled.
            self._invalidate_status_cache()
            # Not the drain bound: a reload that cannot answer liveness within
            # this window is a reload that failed, and four hours is not a
            # bound a settings apply can hold a window open for.
            deadline = time.monotonic() + _RELOAD_READY_WAIT_SECONDS
            while time.monotonic() < deadline:
                if self._health():
                    # Keep the fresh post-roll probe while projecting ownership
                    # and port; a second request races the next worker swap.
                    return self.status(force=True)
                if not self._process_alive(pid):
                    break
                time.sleep(0.1)
            self._invalidate_status_cache()
            return self.status(force=True)
        return self.restart()

    def autostart_enable(self) -> dict[str, Any]:
        # Platform native hosts own the actual login-item registration. Core
        # persists only its protected preference and reports its real state.
        atomic_write_text(self.paths.autostart, "1\n")
        # The preference reaches every window through ``status``, so a cached
        # read must not keep answering the value from before this write.
        self._invalidate_status_cache()
        return {"auto_start_state": self.autostart_status()}

    def autostart_disable(self) -> dict[str, Any]:
        try:
            self.paths.autostart.unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            raise RuntimeError("Auto start preference could not be updated") from exc
        self._invalidate_status_cache()
        return {"auto_start_state": self.autostart_status()}

    def autostart_status(self) -> str:
        return "enabled" if self.paths.autostart.is_file() else "disabled"

    def launch_background_enable(self) -> dict[str, Any]:
        """Keep every launch in the background: no window, no Dock presence.

        The preference is a launch-time promise, not a live window state, so it
        is recorded as a marker file beside the login-item flag and answered to
        the host through the ordinary service status projection.  A missing
        marker is the default: a launch presents the providers-and-models
        window.
        """

        atomic_write_text(self.paths.launch_background, "1\n")
        # The preference reaches every window through ``status``, so a cached
        # read must not keep answering the value from before this write.
        self._invalidate_status_cache()
        return {"launch_background_state": self.launch_background_status()}

    def launch_background_disable(self) -> dict[str, Any]:
        """Return to the default launch: a launch presents its window."""

        try:
            self.paths.launch_background.unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            raise RuntimeError("Background launch preference could not be updated") from exc
        self._invalidate_status_cache()
        return {"launch_background_state": self.launch_background_status()}

    def launch_background_status(self) -> str:
        return "enabled" if self.paths.launch_background.is_file() else "disabled"

    def set_auto_update(self, enabled: bool) -> dict[str, Any]:
        # This is a desktop preference. It does not change the proxy environment
        # or call a lifecycle operation.
        if enabled:
            self.paths.auto_update_disabled.unlink(missing_ok=True)
        else:
            atomic_write_text(self.paths.auto_update_disabled, "1\n")
        self._invalidate_status_cache()
        return self.status(force=False)

    def _recovery_summary(self) -> dict[str, Any]:
        try:
            recoveries = read_json(self.paths.recovery, default={}).get("recoveries", {})
            cooldowns = read_json(self.paths.cooldowns, default={}).get("cooldowns", {})
        except PersistenceError:
            recoveries, cooldowns = {}, {}
        now = time.time()
        recovery_count = len(active_recovery_states(recoveries, now=now))
        cooldown_count = len(active_cooldown_states(cooldowns, now=now))
        return {"summary": f"{recovery_count} recovering / {cooldown_count} cooldown", "recovering": recovery_count, "cooldown": cooldown_count}

    def _webdav_summary(self) -> dict[str, Any]:
        try:
            status = read_json(self.paths.webdav_status, default={})
        except PersistenceError:
            status = {}
        try:
            baseline = read_json(self.paths.webdav_sync_state, default={})
        except PersistenceError:
            baseline = {}
        checked_at = status.get("checked_at") if isinstance(status.get("checked_at"), str) else None
        action = status.get("action") if isinstance(status.get("action"), str) else None
        ok = status.get("ok") if isinstance(status.get("ok"), bool) else None
        if checked_at is None:
            checked_at = baseline.get("updated_at") if isinstance(baseline.get("updated_at"), str) else None
            action = baseline.get("action") if isinstance(baseline.get("action"), str) else action
            ok = True if checked_at is not None else ok
        return {
            "enabled": self.paths.webdav_enabled.is_file(),
            "ok": ok,
            "checked_at": _bounded_text(checked_at, limit=40) if checked_at else None,
            "action": _bounded_text(action, limit=80) if action else None,
        }


class ConfigurationPackageAdapter:
    """Adapt the established package format without exposing its contents."""

    def __init__(self, *, config_path: Path, settings_path: Path) -> None:
        self.config_path = config_path
        self.settings_path = settings_path

    @staticmethod
    def _package_sections(sections: Sequence[str]) -> tuple[str, ...]:
        selected = set(sections)
        valid = {"providers_models", "runtime"}
        if not selected or selected - valid:
            raise ValueError("Configuration packages support Providers & Models and Runtime Settings")
        translated: list[str] = []
        if "runtime" in selected:
            translated.append("runtime_settings")
        if "providers_models" in selected:
            translated.append("providers_models")
        return tuple(translated)

    def export(self, *, sections: Sequence[str], destination: Path) -> tuple[str, ...]:
        from . import configuration_package

        translated = self._package_sections(sections)
        return configuration_package.export_package(
            sections=translated,
            config_path=self.config_path if "providers_models" in translated else None,
            settings_file=self.settings_path if "runtime_settings" in translated else None,
            output_path=destination,
        )

    def load(self, source: Path) -> dict[str, Any]:
        from . import configuration_package

        return configuration_package.import_package(source)

    @staticmethod
    def core_sections(payload: Mapping[str, Any], selected: Sequence[str] | None) -> dict[str, object]:
        allowed = set(selected) if selected is not None else {"providers_models", "runtime"}
        result: dict[str, object] = {}
        if "providers_models" in allowed and isinstance(payload.get("providers_models"), Mapping):
            result["providers_models"] = dict(payload["providers_models"])
        if "runtime" in allowed and isinstance(payload.get("runtime_settings"), Mapping):
            result["runtime"] = dict(payload["runtime_settings"])
        if not result:
            raise ValueError("Configuration package does not contain the selected section")
        return result


class OnlineUsageReader:
    """Call the existing opt-in remote usage reader only on explicit refresh."""

    def __init__(self, config_path: Path, accounts: object | None = None) -> None:
        self.config_path = config_path
        self.accounts = accounts

    def _install_quota_reader(self) -> None:
        """Use the same display unit as the account's balance."""

        from . import remote_usage_logs

        remote_usage_logs.set_quota_unit_reader(getattr(self.accounts, "quota_unit", None))

    def _relogin(self, account_id: str) -> bool:
        """Sign one relay account in again from its remembered password.

        A dashboard login expires in hours, and the account usually has its
        password remembered, so this is a renewal the app can do itself.  The
        relay-account store owns the sign-in: it already enforces the station's
        own session cap and its post-refusal wait, and it keeps the new session
        it mints.  Returning False means the account could not be signed in —
        which is the only case where the pane should say the login expired.
        """

        store = self.accounts
        restore = getattr(store, "restore_saved_password", None)
        if not callable(restore):
            return False
        try:
            restored = restore(account_id)
        except Exception:
            # A refused password, a station at its session cap, or a station that
            # could not be reached: the read that follows reports the usage it
            # can actually see, and the login state is the relay panes' story.
            return False
        return bool(getattr(restored, "get", lambda *_: None)("login_status") == "signed_in")

    def sources(self) -> list[dict[str, str]]:
        """The relays this configuration can read, for the tab's own dropdown."""

        from . import remote_usage_logs

        try:
            return remote_usage_logs.usage_sources(self.config_path)
        except Exception:
            return []

    def refresh(
        self,
        source_id: str | None = None,
        *,
        page: int = 1,
        rows_per_page: int | None = None,
    ) -> tuple[list[dict[str, str]], str, int, int]:
        """Read one page of usage rows and the account's total row count.

        The station owns the history: a busy relay reports tens of thousands of
        rows, and reading them all before answering took 28 s on a real account,
        far past the moment the pane stops waiting.  One page per read is what
        keeps a page turn as fast as the station's own single request.
        """

        from . import remote_usage_logs

        self._install_quota_reader()
        try:
            records, reason, total, page_rows = remote_usage_logs.collect(
                self.config_path,
                # One page from one relay is what this waits for, and a busy
                # station answers a page in anywhere from one second to well
                # over a minute.  The old five-second bound turned that variance
                # into a table that never filled: the read was abandoned while
                # the station was still working, and the pane reported the relay
                # as unsupported.
                USAGE_PAGE_TIMEOUT_SECONDS,
                source_id,
                self._relogin if self.accounts is not None else None,
                page=page,
                rows_per_page=rows_per_page,
            )
        except Exception:
            return [], remote_usage_logs.USAGE_REASON_UNAVAILABLE, 0, 0
        return records, reason, total, page_rows


__all__ = [
    "ConfigurationPackageAdapter",
    "CoreServiceController",
    "OnlineUsageReader",
    "RuntimePaths",
]
