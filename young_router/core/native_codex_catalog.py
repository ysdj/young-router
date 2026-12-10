"""Read the model catalog bundled with the installed native Codex binary."""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
from collections.abc import Callable, Mapping, Sequence
from typing import Any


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
    "native_codex_client_version",
    "native_codex_executable_candidates",
    "read_native_catalog",
]
