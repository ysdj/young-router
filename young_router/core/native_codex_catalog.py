"""Read the model catalog bundled with the installed native Codex binary."""

from __future__ import annotations

import copy
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from ..browser_identity import browser_request_headers


NATIVE_CATALOG_TIMEOUT_SECONDS = 2.0
NATIVE_CATALOG_MAX_BYTES = 16 * 1024 * 1024
_NATIVE_CATALOG_COMMAND = ("debug", "models", "--bundled")
# Current ChatGPT/Codex clients ship the CLI as a ``codex-cli`` package inside
# the app's Resources directory and name the executable in its manifest; the
# historic layout kept the binary directly at ``Resources/codex``.
_CODEX_CLI_PACKAGE_DIR_NAME = "codex-cli"
_CODEX_CLI_PACKAGE_FILE_NAME = "codex-package.json"
_CODEX_CLI_DEFAULT_ENTRYPOINT = "bin/codex"

_CACHE_LOCK = threading.RLock()
_CATALOG_CACHE: dict[tuple[str, int, int], tuple[dict[str, Any], ...]] = {}
# Keyed like the catalog cache, because a replaced binary is a replaced client.
_CLIENT_VERSION_CACHE: dict[tuple[str, int, int], str] = {}
_VERSION_PATTERN = re.compile(r"(\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?)")
#: The official Codex release catalog a remote client's `client_version` names.
#: Same files LiteLLM's codex_catalog_source reads for its automatic discovery
#: listing; Core reads them itself because importing LiteLLM's proxy package
#: costs ~20 s cold on the request path (see model_contexts._cost_map's note on
#: Core's normal case importing no LiteLLM).
_RELEASE_CATALOG_URL = (
    "https://raw.githubusercontent.com/openai/codex/rust-v{version}/codex-rs/models-manager/models.json"
)
_RELEASE_CATALOG_VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.]+)?")
RELEASE_CATALOG_TIMEOUT_SECONDS = 3.0
RELEASE_CATALOG_FAILURE_TTL_SECONDS = 60.0
_RELEASE_CATALOG_MAX_VERSIONS = 8
_RELEASE_CATALOG_LOCK = threading.Lock()
_RELEASE_CATALOG_CACHE: dict[str, tuple[tuple[dict[str, Any], ...], tuple[Any, ...]]] = {}
_RELEASE_CATALOG_FAILED_UNTIL: dict[str, float] = {}


def _append_candidate(result: list[Path], seen: set[str], value: object) -> None:
    if not isinstance(value, (str, Path)):
        return
    raw = os.fspath(value).strip()
    if not raw:
        return
    path = Path(raw).expanduser()
    try:
        normalized = str(path.resolve(strict=False))
    except OSError:
        normalized = str(path.absolute())
    if normalized in seen:
        return
    seen.add(normalized)
    try:
        if not path.is_file():
            return
        if os.name != "nt" and not os.access(path, os.X_OK):
            return
    except OSError:
        return
    result.append(path)


def _codex_cli_package_entrypoint(package_dir: Path) -> str:
    """The executable the ``codex-cli`` package names, or its documented one.

    The manifest is read so a further packaging change keeps working without
    this repository naming a new path; a missing, unreadable, or malformed
    manifest falls back to the entry point the package has always declared.
    """

    try:
        payload = json.loads(
            (package_dir / _CODEX_CLI_PACKAGE_FILE_NAME).read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        return _CODEX_CLI_DEFAULT_ENTRYPOINT
    entrypoint = payload.get("entrypoint") if isinstance(payload, Mapping) else None
    if not isinstance(entrypoint, str) or not entrypoint.strip():
        return _CODEX_CLI_DEFAULT_ENTRYPOINT
    candidate = entrypoint.strip()
    # The manifest names a path inside its own package; never follow one out.
    if candidate.startswith("/") or ".." in Path(candidate).parts:
        return _CODEX_CLI_DEFAULT_ENTRYPOINT
    return candidate


def _codex_cli_package_manifest(executable: Path) -> dict[str, Any]:
    """The manifest of the package an executable sits in, when it sits in one.

    The entry point lives at ``<package>/bin/codex`` and its manifest beside the
    ``bin`` directory; a historic layout put the binary at the app's Resources
    root with no manifest at all.  Only a bounded walk upward is attempted, so
    this never reads a manifest that belongs to some unrelated directory.
    """

    for parent in list(executable.parents)[:3]:
        manifest = parent / _CODEX_CLI_PACKAGE_FILE_NAME
        try:
            payload = json.loads(manifest.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(payload, Mapping):
            return dict(payload)
    return {}


def codex_app_cli_candidates(resources_dir: Path) -> tuple[Path, ...]:
    """Bundled Codex CLI paths one app layout can hold, in probe order."""

    package_dir = resources_dir / _CODEX_CLI_PACKAGE_DIR_NAME
    return (
        resources_dir / "codex",
        package_dir / _codex_cli_package_entrypoint(package_dir),
    )


def native_codex_executable_candidates() -> tuple[Path, ...]:
    """Return bounded, platform-aware candidates for the native Codex CLI."""

    result: list[Path] = []
    seen: set[str] = set()

    # The override is useful for portable installs and for hosts that do not
    # expose the native CLI in the desktop app's inherited PATH.
    _append_candidate(
        result,
        seen,
        os.environ.get("YOUNG_ROUTER_CODEX_EXECUTABLE", ""),
    )
    if sys.platform == "darwin":
        # Use the desktop client's profiles when it is installed. An older
        # standalone CLI on PATH can make its native models look like aliases.
        for root in (Path("/Applications"), Path.home() / "Applications"):
            for app in ("ChatGPT.app", "Codex.app"):
                for candidate in codex_app_cli_candidates(
                    root / app / "Contents" / "Resources"
                ):
                    _append_candidate(result, seen, candidate)

    for command in ("codex", "codex-cli"):
        _append_candidate(result, seen, shutil.which(command))

    if sys.platform == "win32":
        roots = [
            os.environ.get("LOCALAPPDATA", ""),
            os.environ.get("APPDATA", ""),
            os.environ.get("ProgramFiles", ""),
            os.environ.get("ProgramFiles(x86)", ""),
        ]
        for raw_root in roots:
            if not raw_root:
                continue
            root = Path(raw_root)
            for relative in (
                Path("Programs") / "ChatGPT" / "resources" / "codex.exe",
                Path("ChatGPT") / "resources" / "codex.exe",
                Path("OpenAI") / "Codex" / "codex.exe",
                Path("Codex") / "codex.exe",
            ):
                _append_candidate(result, seen, root / relative)

    return tuple(result)


def _models_from_payload(payload: object) -> list[dict[str, Any]]:
    if not isinstance(payload, Mapping):
        return []
    raw_models = payload.get("models")
    if not isinstance(raw_models, Sequence) or isinstance(raw_models, (str, bytes, bytearray)):
        return []
    models: list[dict[str, Any]] = []
    for raw_model in raw_models:
        if not isinstance(raw_model, Mapping):
            continue
        slug = raw_model.get("slug")
        if not isinstance(slug, str) or not slug.strip():
            continue
        models.append(copy.deepcopy(dict(raw_model)))
    return models


def read_native_catalog(
    executable: Path | str,
    *,
    runner: Callable[..., Any] | None = None,
) -> list[dict[str, Any]]:
    """Read one native catalog without invoking a shell or a refresh."""

    invoke = runner or subprocess.run
    try:
        completed = invoke(
            [os.fspath(executable), *_NATIVE_CATALOG_COMMAND],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=NATIVE_CATALOG_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return []

    if getattr(completed, "returncode", None) != 0:
        return []
    output = getattr(completed, "stdout", None)
    if isinstance(output, str):
        encoded = output.encode("utf-8")
    elif isinstance(output, bytes):
        encoded = output
    else:
        return []
    if len(encoded) > NATIVE_CATALOG_MAX_BYTES:
        return []
    try:
        payload = json.loads(encoded.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return []
    return _models_from_payload(payload)


def _read_client_version(executable: Path) -> str:
    """The version one installed client reports, or nothing.

    The manifest is read first because it costs no process; a layout without
    one is asked directly.  Either answer is the client's own claim about
    itself, which is exactly what a roster endpoint gates on.
    """

    manifest = _codex_cli_package_manifest(executable)
    declared = manifest.get("version")
    if isinstance(declared, str):
        declared_match = _VERSION_PATTERN.search(declared)
        if declared_match:
            return declared_match.group(1)
    try:
        completed = subprocess.run(
            [os.fspath(executable), "--version"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=NATIVE_CATALOG_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return ""
    output = getattr(completed, "stdout", None)
    if getattr(completed, "returncode", None) != 0 or not isinstance(output, bytes):
        return ""
    match = _VERSION_PATTERN.search(output.decode("utf-8", "replace"))
    return match.group(1) if match else ""


def native_codex_client_version() -> str:
    """The version of the installed Codex client, or ``""`` when none is.

    Not this app's identity: it is the *client* version a model roster is asked
    for, and a roster endpoint answers an old claim with an empty list instead
    of a refusal.  Naming a version this installation no longer is, or none at
    all, is how an account that serves plenty of models reported none.
    """

    for executable in native_codex_executable_candidates():
        key = _cache_key(executable)
        if key is None:
            continue
        with _CACHE_LOCK:
            cached = _CLIENT_VERSION_CACHE.get(key)
        if cached is not None:
            return cached
        version = _read_client_version(executable)
        if not version:
            continue
        with _CACHE_LOCK:
            _CLIENT_VERSION_CACHE[key] = version
        return version
    return ""


def _fetch_release_payload(version: str) -> bytes:
    """One release's models.json, bounded like the installed-client reader.

    A pre-release client reports its whole version (``0.178.0-alpha.5``) while
    the model catalog may only be tagged at the earlier stable release
    (``0.178.0-alpha.5.2`` exists, ``0.178.0`` does not yet): try the exact
    tag, then its shortened and stable prefixes.  The tag set being probed is
    the client's own claim, not a fabricated version.
    """

    candidates = [version]
    base = version.split("-", 1)[0]
    stable = ".".join(base.split(".")[:3])
    for candidate in (base, f"{stable}-alpha.5", stable):
        if candidate and candidate not in candidates:
            candidates.append(candidate)
    last_error: Exception | None = None
    for candidate in candidates:
        request = urllib.request.Request(
            _RELEASE_CATALOG_URL.format(version=candidate),
            headers=browser_request_headers(),
        )
        try:
            with urllib.request.urlopen(
                request, timeout=RELEASE_CATALOG_TIMEOUT_SECONDS
            ) as response:
                payload = response.read(NATIVE_CATALOG_MAX_BYTES + 1)
        except Exception as exc:
            last_error = exc
            continue
        if len(payload) > NATIVE_CATALOG_MAX_BYTES:
            raise ValueError("the Codex release catalog is too large")
        return payload
    assert last_error is not None
    raise last_error


def load_release_catalog(
    client_version: str | None,
) -> tuple[list[dict[str, Any]], tuple[Any, ...] | None]:
    """Read the Codex catalog of the release a remote client names.

    A host serving ``/codex/models`` to another machine may have no local Codex
    binary, so ``load_native_catalog`` is empty.  The requesting client states
    its release in ``client_version``; the official release catalog carries the
    same profiles an installed client ships (Persistent mode's reasoning preset
    and turn budget included).  A short bounded read keeps that host's served
    catalog aligned with the client instead of degrading every model to Core's
    minimal fallback profile.

    Returns the profiles in the shape ``load_native_catalog`` returns plus an
    identity token for payload caches.  An unreachable release is ``([], None)``,
    never a fabricated profile.
    """

    version = (client_version or "").strip()
    if not version or _RELEASE_CATALOG_VERSION.fullmatch(version) is None:
        return [], None
    with _RELEASE_CATALOG_LOCK:
        cached = _RELEASE_CATALOG_CACHE.get(version)
        if cached is not None:
            models, token = cached
            return copy.deepcopy(list(models)), token
        now = time.monotonic()
        if now < _RELEASE_CATALOG_FAILED_UNTIL.get(version, float("-inf")):
            return [], None
        try:
            raw = _fetch_release_payload(version)
            payload = json.loads(raw.decode("utf-8"))
        except Exception:
            _RELEASE_CATALOG_FAILED_UNTIL[version] = now + RELEASE_CATALOG_FAILURE_TTL_SECONDS
            while len(_RELEASE_CATALOG_FAILED_UNTIL) > _RELEASE_CATALOG_MAX_VERSIONS:
                oldest = next(iter(_RELEASE_CATALOG_FAILED_UNTIL))
                _RELEASE_CATALOG_FAILED_UNTIL.pop(oldest, None)
            return [], None
        _RELEASE_CATALOG_FAILED_UNTIL.pop(version, None)
        models = _models_from_payload(payload)
        if not models:
            return [], None
        token: tuple[Any, ...] = (
            "release",
            version,
            hashlib.sha256(raw).hexdigest(),
        )
        _RELEASE_CATALOG_CACHE[version] = (tuple(copy.deepcopy(models)), token)
        while len(_RELEASE_CATALOG_CACHE) > _RELEASE_CATALOG_MAX_VERSIONS:
            oldest = next(iter(_RELEASE_CATALOG_CACHE))
            _RELEASE_CATALOG_CACHE.pop(oldest, None)
        return models, token


def _cache_key(executable: Path) -> tuple[str, int, int] | None:
    try:
        details = executable.stat()
    except OSError:
        return None
    return (str(executable), int(details.st_mtime_ns), int(details.st_size))


def native_catalog_identity() -> tuple[str, int, int] | None:
    """The installed catalog's own identity: executable, mtime and size.

    A catalog memo keyed on this rebuilds exactly when the client it was read
    from changes, which is the only way its prompts can change underneath a
    caller that is holding the parsed answer.
    """

    for executable in native_codex_executable_candidates():
        key = _cache_key(executable)
        if key is not None:
            return key
    return None


def load_native_catalog() -> list[dict[str, Any]]:
    """Load and cache the native catalog, invalidating when the binary changes."""

    for executable in native_codex_executable_candidates():
        key = _cache_key(executable)
        if key is None:
            continue
        with _CACHE_LOCK:
            cached = _CATALOG_CACHE.get(key)
        if cached is not None:
            return copy.deepcopy(list(cached))
        models = read_native_catalog(executable)
        if not models:
            continue
        with _CACHE_LOCK:
            _CATALOG_CACHE[key] = tuple(copy.deepcopy(models))
        return models
    return []


__all__ = [
    "NATIVE_CATALOG_MAX_BYTES",
    "native_catalog_identity",
    "NATIVE_CATALOG_TIMEOUT_SECONDS",
    "load_native_catalog",
    "load_release_catalog",
    "native_codex_client_version",
    "native_codex_executable_candidates",
    "read_native_catalog",
]
