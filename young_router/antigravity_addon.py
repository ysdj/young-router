"""Optional native-catalog bridge for Antigravity's 32-entry gateway cap.

The Enterprise Gateway catalog Antigravity reads is a list of at most 32
custom models.  The staged ``antigravity-add-model`` addon solves that at the
client layer instead: it appends saved models to the App's native model
catalog with ``MODEL_PLACEHOLDER_M*`` ids, which are outside the gateway's ring.

This module only builds and installs that addon's configuration.  The addon
itself remains the owner of the client patch, the proxy and the native model
identity allocation; Young Router supplies the route list and a provider
pointing back at this router.  It is deliberately separate from the gateway
domain: the addon redirects the client's inference endpoint, so the two modes
are alternatives rather than two writers of the same catalog.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
from typing import Any

from . import antigravity_catalog
from .core.model_contexts import ModelContextRegistry


DEFAULT_APP = Path("/Applications/Antigravity.app")
DEFAULT_DATA_DIR = Path.home() / ".gemini" / "antigravity"
ADDON_DIRECTORY = "antigravity-add-model"
CONFIG_FILE = "custom_models.json"
ADDON_MARKER = "youngRouter"
GATEWAY_STATE_FILE = "antigravity-addon-gateway.json"


class AddonError(RuntimeError):
    """The staged addon cannot be used or its installation failed."""


def staged_root() -> Path | None:
    """The staged addon directory in an installed Core or this checkout."""

    installed = Path(__file__).resolve().parent / "adapters" / ADDON_DIRECTORY
    if (installed / "scripts" / "deploy.mjs").is_file():
        return installed
    checkout = Path(__file__).resolve().parents[1] / "rn" / ".staging-cache" / ADDON_DIRECTORY
    if (checkout / "scripts" / "deploy.mjs").is_file():
        return checkout
    return None


def available(root: Path | None = None) -> bool:
    root = root or staged_root()
    return bool(root and (root / "scripts" / "deploy.mjs").is_file() and (root / "dist" / "customPreload.js").is_file())


def _node(root: Path) -> str:
    # A staged Core ships the same Node that runs its workers.  A source
    # checkout falls back to PATH, as the build's own stager does.
    candidate = Path(__file__).resolve().parent.parent / "runtime" / "bin" / "node"
    if candidate.is_file():
        return str(candidate)
    found = shutil.which("node")
    if not found:
        raise AddonError("Node.js is required to install the Antigravity addon")
    return found


def _run(root: Path, script: str, arguments: Sequence[str], *, timeout: int = 300) -> subprocess.CompletedProcess[str]:
    command = [_node(root), str(Path("scripts") / script), *arguments]
    try:
        result = subprocess.run(
            command,
            cwd=root,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise AddonError(f"The addon command could not run: {exc}") from exc
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()[-2000:]
        raise AddonError(detail or f"{script} exited {result.returncode}")
    return result


def _api_url(base_url: str) -> str:
    value = base_url.strip().rstrip("/")
    if value.endswith("/v1"):
        return value + "/chat/completions"
    return value + "/v1/chat/completions"


def _slug(model_id: str) -> str:
    value = "".join(character.lower() if character.isalnum() else "-" for character in model_id)
    value = "-".join(part for part in value.split("-") if part)
    return value or "model"


def addon_models(
    names: Sequence[str],
    *,
    registry: ModelContextRegistry | None = None,
    gateway_entries: Sequence[Mapping[str, object]] = (),
    facts: Mapping[str, Mapping[str, object]] | None = None,
    base_url: str,
    api_key: str,
    start: str = "",
) -> list[dict[str, object]]:
    """The entries the addon must inject beyond the gateway catalog.

    ``gateway_entries`` is the exact 32-entry catalog Young Router serves.
    Entries already published there are not repeated: the App gets one row per
    model level, with the gateway owning the first 32 and the addon owning the
    rest.  A route with no level remains a plain entry.
    """

    resolved = registry or ModelContextRegistry()
    entries = antigravity_catalog.catalog_entries(
        names,
        registry=resolved,
        facts=facts,
        start=start,
        limit=100_000,
    )
    published = {
        str(entry.get("modelId"))
        for entry in gateway_entries
        if isinstance(entry, Mapping) and isinstance(entry.get("modelId"), str)
    }
    result: list[dict[str, object]] = []
    used: set[str] = set()
    for entry in entries:
        model_id = str(entry.get("modelId") or "")
        if not model_id or model_id in published:
            continue
        base = model_id
        level = ""
        for candidate in antigravity_catalog.REASONING_LEVELS:
            suffix = f":{candidate}"
            if model_id.endswith(suffix):
                base, level = model_id[: -len(suffix)], candidate
                break
        name = f"models/young-router-{_slug(model_id)}"
        suffix = 2
        while name in used:
            name = f"models/young-router-{_slug(model_id)}-{suffix}"
            suffix += 1
        used.add(name)
        value: dict[str, object] = {
            "name": name,
            "displayName": entry.get("displayName") or model_id,
            "description": "Young Router route served through the Antigravity native catalog bridge.",
            "provider": "custom",
            "apiFormat": "openai",
            "apiUrl": _api_url(base_url),
            "apiKey": api_key,
            "externalModelName": base,
            "enabled": True,
            ADDON_MARKER: True,
            "youngRouterModelId": model_id,
        }
        if level:
            value["reasoningEffort"] = level
        window = entry.get("maxTokens")
        output = entry.get("maxOutputTokens")
        if isinstance(window, int) and window > 0:
            value["contextWindow"] = window
        if isinstance(output, int) and output > 0:
            value["maxOutputTokens"] = output
        if entry.get("supportsVision") is True or entry.get("supportsImages") is True:
            value["supportsVision"] = True
        if entry.get("supportsThinking") is True:
            value["supportsThinking"] = True
        result.append(value)
    return result


def _read_models(path: Path) -> tuple[dict[str, object], list[dict[str, object]]]:
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}, []
    except (OSError, UnicodeError) as exc:
        raise AddonError("The addon's custom_models.json could not be read") from exc
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise AddonError("The addon's custom_models.json is not valid JSON") from exc
    if not isinstance(payload, dict):
        raise AddonError("The addon's custom_models.json is not an object")
    models = payload.get("models")
    if models is None:
        return payload, []
    if not isinstance(models, list):
        raise AddonError("The addon's custom_models.json models entry is not a list")
    return payload, [dict(item) for item in models if isinstance(item, Mapping)]


def write_models(path: Path, entries: Sequence[Mapping[str, object]]) -> int:
    """Replace the entries this bridge owns and preserve the user's models.

    The App's proxy encrypts ``apiKey`` in place on its first load.  A later
    install must not turn that ciphertext back into a plaintext key or drop the
    user's own custom models, so an existing row with the same name keeps its
    credential fields.  The returned count is the number of owned rows.
    """

    path = path.expanduser()
    payload, existing = _read_models(path)
    kept = [
        item
        for item in existing
        if item.get(ADDON_MARKER) is not True
        and not (isinstance(item.get("youngRouterModelId"), str) and item.get("youngRouterModelId"))
    ]
    by_name = {str(item.get("name")): item for item in existing if isinstance(item.get("name"), str)}
    merged: list[dict[str, object]] = []
    for entry in entries:
        value = dict(entry)
        previous = by_name.get(str(value.get("name")))
        if (
            previous is not None
            and previous.get("apiUrl") == value.get("apiUrl")
            and previous.get("externalModelName") == value.get("externalModelName")
        ):
            for field in ("apiKey", "encrypted", "customHeaders", "encryptedHeaders"):
                if field in previous:
                    value[field] = previous[field]
        merged.append(value)
    result = {**payload, "models": [*kept, *merged]}
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=path.name + ".", dir=path.parent)
    try:
        with open(descriptor, "w", encoding="utf-8") as handle:
            json.dump(result, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        Path(temporary).chmod(0o600)
        Path(temporary).replace(path)
    finally:
        try:
            Path(temporary).unlink()
        except FileNotFoundError:
            pass
    return len(merged)


def remove_models(path: Path) -> int:
    path = path.expanduser()
    payload, existing = _read_models(path)
    kept = [item for item in existing if item.get(ADDON_MARKER) is not True]
    if len(kept) == len(existing):
        return 0
    if not kept:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        return len(existing)
    payload["models"] = kept
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.chmod(0o600)
    temporary.replace(path)
    return len(existing) - len(kept)


def check(root: Path, app: Path) -> dict[str, object]:
    result = _run(root, "deploy.mjs", ["--check", "--resources", str(app)])
    return {"ok": True, "output": (result.stdout or result.stderr).strip()}


def install(root: Path, app: Path, data_dir: Path, entries: Sequence[Mapping[str, object]], *, clone: bool = False) -> dict[str, object]:
    if not available(root):
        raise AddonError("The antigravity-add-model addon is not staged")
    if not entries:
        raise AddonError("There are no routes outside the gateway catalog to install")
    check(root, app)
    target_app = app
    count = write_models(data_dir / CONFIG_FILE, entries)
    try:
        if clone:
            target_app = Path.home() / "Applications" / (app.stem + " (Young Router).app")
            # The clone command runs the same deploy plan and re-signs the copy;
            # running deploy a second time would look for restore data the clone
            # deliberately does not keep.
            _run(root, "macos-clone.mjs", ["--source", str(app), "--target", str(target_app)], timeout=900)
        else:
            _run(root, "deploy.mjs", ["--resources", str(target_app)], timeout=900)
    except Exception:
        remove_models(data_dir / CONFIG_FILE)
        raise
    return {"ok": True, "app": str(target_app), "models": count}


def restore(root: Path, app: Path, data_dir: Path) -> dict[str, object]:
    removed = remove_models(data_dir / CONFIG_FILE)
    _run(root, "deploy.mjs", ["--restore", "--resources", str(app)], timeout=900)
    return {"ok": True, "removed": removed}


__all__ = [
    "ADDON_DIRECTORY",
    "ADDON_MARKER",
    "AddonError",
    "addon_models",
    "available",
    "check",
    "install",
    "remove_models",
    "restore",
    "staged_root",
    "write_models",
]
