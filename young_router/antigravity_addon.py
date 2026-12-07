"""The native-catalog bridge that publishes this router's routes to Antigravity.

Antigravity's picker reads its own native model catalog.  The staged
standalone proxy publishes saved models in that catalog with
``MODEL_PLACEHOLDER_M*`` ids, so this router's routes appear in the picker
without the client's gateway catalog.

This module builds the addon's configuration and installs it without touching
the client: a standalone proxy on loopback plus a login-shell
``CLOUD_CODE_URL`` handoff.  It does not modify or re-sign Antigravity.  Young
Router supplies the route list and a provider pointing back at this router.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import sys
import time
from typing import Any

from . import antigravity_catalog
from .core.model_contexts import ModelContextRegistry
from .core.persistence import atomic_write_json


DEFAULT_APP = Path("/Applications/Antigravity.app")
DEFAULT_DATA_DIR = Path.home() / ".gemini" / "antigravity"
ADDON_DIRECTORY = "antigravity-proxy"
CONFIG_FILE = "custom_models.json"
ADDON_MARKER = "youngRouter"
ENV_BLOCK_START = "# >>> agy-native proxy >>>"
ENV_BLOCK_END = "# <<< agy-native proxy <<<"
DEFAULT_SERVICE_PORT = 50999


class AddonError(RuntimeError):
    """The staged addon cannot be used or its installation failed."""

    def __init__(self, message: str, *, code: str = "") -> None:
        super().__init__(message)
        self.code = code


def staged_root() -> Path | None:
    """Prefer a durable installed runtime, including when the CLI is run from source."""

    installed = Path(__file__).resolve().parent / "adapters" / ADDON_DIRECTORY
    if (installed / "scripts" / "desktop-service.mjs").is_file():
        return installed
    if sys.platform == "darwin":
        release = Path("/Applications/Young Router.app/Contents/Resources/Core/young_router/adapters") / ADDON_DIRECTORY
        if (release / "scripts" / "desktop-service.mjs").is_file():
            return release
    checkout = Path(__file__).resolve().parents[1] / "rn" / ".staging-cache" / ADDON_DIRECTORY
    if (checkout / "scripts" / "desktop-service.mjs").is_file():
        return checkout
    return None


def available(root: Path | None = None) -> bool:
    root = root or staged_root()
    return bool(
        root
        and (root / "scripts" / "desktop-service.mjs").is_file()
        and (root / "dist" / "standaloneService.js").is_file()
        and (root / "dist" / "proxy.js").is_file()
    )


def _node(root: Path) -> str:
    # A staged Core ships the same Node that runs its workers.  A source
    # checkout falls back to PATH, as the build's own stager does.
    name = "node.exe" if sys.platform == "win32" else "node"
    candidate = root.resolve().parent.parent.parent / "runtime" / "bin" / name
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


#: Share of a route's own window the App may fill before it checkpoints.  The
#: App's native default is 50k tokens for every model, so a 1M-context route was
#: being summarized away at 5% of its capacity; a long agent conversation then
#: resumed with only the checkpoint summary and lost the files it had read.
#: The bridge turns this into the per-model checkpoint experiment it already
#: understands (10-90 is its validator's range).
NATIVE_COMPACTION_PERCENT = 80


def addon_models(
    names: Sequence[str],
    *,
    registry: ModelContextRegistry | None = None,
    facts: Mapping[str, Mapping[str, object]] | None = None,
    base_url: str,
    api_key: str,
) -> list[dict[str, object]]:
    """The entries the addon injects into the App's native catalog.

    Every conversational route is published, once per reasoning level it
    offers, with a provider pointing back at this router.  A route with no
    level remains a plain entry.
    """

    resolved = registry or ModelContextRegistry()
    entries = antigravity_catalog.bridge_entries(
        names,
        registry=resolved,
        facts=facts,
    )
    result: list[dict[str, object]] = []
    used: set[str] = set()
    for entry in entries:
        model_id = str(entry.get("modelId") or "")
        if not model_id:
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
            # Opt-in to the addon's native groupedModels submenu: every level of
            # one base shares the group, so Antigravity shows one row with a
            # reasoning menu instead of separate base rows.  The group is the
            # base model id, never the display name, so renames stay stable.
            value["effortGroup"] = base
        window = entry.get("maxTokens")
        output = entry.get("maxOutputTokens")
        if isinstance(window, int) and window > 0:
            value["contextWindow"] = window
        if isinstance(output, int) and output > 0:
            value["maxOutputTokens"] = output
        value["compactionThresholdPercent"] = NATIVE_COMPACTION_PERCENT
        if entry.get("supportsVision") is True or entry.get("supportsImages") is True:
            value["supportsVision"] = True
        if entry.get("supportsThinking") is True:
            value["supportsThinking"] = True
        result.append(value)
    return result


@dataclass(frozen=True)
class RouterCatalog:
    names: list[str]
    facts: dict[str, dict[str, object]]
    base_url: str
    api_key: str = field(repr=False)

    def native_models(self, registry: ModelContextRegistry) -> list[dict[str, object]]:
        return addon_models(
            self.names,
            registry=registry,
            facts=self.facts,
            base_url=self.base_url,
            api_key=self.api_key,
        )


def read_router_catalog(config_path: Path, *, live_only: bool = False) -> RouterCatalog | None:
    """Use one listing for the route names and their reasoning and context."""

    from .core import codex_config
    from .core.domains._shared_api import local_proxy_endpoint

    base, key = local_proxy_endpoint(config_path)
    rows = codex_config.local_conversational_model_listing(key, config_path)
    if rows is None and live_only:
        return None
    names = (
        list(rows)
        if rows is not None
        else codex_config.configured_exposed_models(codex_config.load_yaml(config_path))
    )
    if not names and not live_only:
        raise AddonError(
            "Young Router has no exposed models or local endpoint to publish",
            code="antigravity_catalog_unavailable",
        )
    facts = antigravity_catalog.listing_facts(list(rows.values())) if rows is not None else {}
    return RouterCatalog(names, facts, base, key)


def router_entries(config_path: Path | str | None = None) -> list[dict[str, object]]:
    from .core import codex_config

    path = Path(config_path).expanduser() if config_path is not None else codex_config.default_config_path()
    catalog = read_router_catalog(path)
    assert catalog is not None  # The install may use the configured routes while the proxy is down.
    return catalog.native_models(
        ModelContextRegistry(runtime_config_path=path, refresh_enabled=False)
    )


def parse_model_document(raw: str) -> tuple[dict[str, object], list[dict[str, object]]]:
    """Read the flat model document that the editor and generator share."""

    try:
        payload = json.loads(raw)
    except (json.JSONDecodeError, RecursionError):
        raise AddonError("custom_models.json is not valid JSON") from None
    if not isinstance(payload, dict):
        raise AddonError("custom_models.json must be a JSON object")
    models = payload.get("models")
    if not isinstance(models, list) or any(not isinstance(row, dict) for row in models):
        raise AddonError("custom_models.json must have a models array of objects")
    return payload, models


def _read_models(path: Path) -> tuple[dict[str, object], list[dict[str, object]]]:
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}, []
    except (OSError, UnicodeError) as exc:
        raise AddonError("custom_models.json could not be read") from exc
    return parse_model_document(raw)


def _owned_model(row: Mapping[str, object]) -> bool:
    return row.get(ADDON_MARKER) is True or bool(
        isinstance(row.get("youngRouterModelId"), str) and row["youngRouterModelId"]
    )


def write_models(
    path: Path,
    entries: Sequence[Mapping[str, object]],
    *,
    preserve_credentials: bool = True,
) -> int:
    """Replace the entries this bridge owns and preserve the user's models.

    The App's proxy encrypts ``apiKey`` in place on its first load.  A later
    install must not turn that ciphertext back into a plaintext key or drop the
    user's own custom models, so an existing row with the same name keeps its
    credential fields.  The returned count is the number of owned rows.
    """

    path = path.expanduser()
    payload, existing = _read_models(path)
    kept = [item for item in existing if not _owned_model(item)]
    by_name = {str(item.get("name")): item for item in existing if _owned_model(item)}
    merged: list[dict[str, object]] = []
    for entry in entries:
        value = dict(entry)
        previous = by_name.get(str(value.get("name")))
        if (
            preserve_credentials
            and previous is not None
            and previous.get("apiUrl") == value.get("apiUrl")
            and previous.get("externalModelName") == value.get("externalModelName")
        ):
            for field in ("apiKey", "encrypted", "customHeaders", "encryptedHeaders"):
                if field in previous:
                    value[field] = previous[field]
        merged.append(value)
    result = {**payload, "models": [*kept, *merged]}
    if result != payload:
        atomic_write_json(path, result)
    return len(merged)


def remove_models(path: Path) -> int:
    path = path.expanduser()
    payload, existing = _read_models(path)
    kept = [item for item in existing if not _owned_model(item)]
    # The native-catalog marker is owned by this bridge too; removing the rows
    # must also put the language server back on the custom-model path.
    marker = path.parent / "native_catalog.on"
    marked = marker.is_file()
    try:
        marker.unlink()
    except FileNotFoundError:
        pass
    if len(kept) == len(existing) and (kept or not marked):
        return 0
    if not kept and payload.keys() == {"models"}:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        return len(existing)
    payload["models"] = kept
    if payload.get("models") != existing:
        atomic_write_json(path, payload)
    return len(existing) - len(kept)


def owned_rows(data_dir: Path | str = DEFAULT_DATA_DIR) -> int:
    """How many rows this bridge owns in the addon's model document."""

    path = Path(data_dir).expanduser() / CONFIG_FILE
    try:
        _payload, rows = _read_models(path)
    except AddonError:
        return 0
    return sum(_owned_model(row) for row in rows)


def _has_resources(app: Path) -> bool:
    return (app / "Contents" / "Resources" / "app.asar").is_file() or (
        app / "resources" / "app.asar"
    ).is_file()


def official_app() -> Path | None:
    """The installed Antigravity app whose language server reads the env handoff."""

    home = Path.home()
    if sys.platform == "darwin":
        candidates = (
            DEFAULT_APP,
            home / "Applications" / "Antigravity.app",
            Path("/Applications/Antigravity IDE.app"),
        )
    elif sys.platform == "win32":
        local = Path(os.environ.get("LOCALAPPDATA", home / "AppData" / "Local"))
        candidates = (
            local / "Programs" / "antigravity",
            local / "Programs" / "Antigravity IDE",
        )
    else:
        candidates = (
            home / ".local" / "share" / "Programs" / "antigravity",
            Path("/opt/antigravity"),
            Path("/usr/local/lib/antigravity"),
        )
    for candidate in candidates:
        if _has_resources(candidate):
            return candidate
    return None


def _profile_path(home: Path | None = None) -> Path:
    """The login shell profile Antigravity's language server reads on this host."""

    root = Path(home).expanduser() if home is not None else Path.home()
    shell = Path(os.environ.get("SHELL", "")).name
    if shell == "bash":
        for name in (".bash_profile", ".bash_login", ".profile"):
            if (root / name).exists():
                return root / name
        return root / ".bash_profile"
    if shell == "fish":
        return root / ".config" / "fish" / "config.fish"
    return root / ".zshrc"


def _env_block(port: int) -> str:
    return (
        f"{ENV_BLOCK_START}\n"
        'if [ -n "$ANTIGRAVITY_RESOLVING_ENVIRONMENT" ]; then\n'
        f"  case \"$(command curl -s -m 1 --noproxy '*' -o /dev/null -w '%{{http_code}}' http://127.0.0.1:{port}/_addon/health 2>/dev/null)\" in\n"
        f"    200|401) export CLOUD_CODE_URL=http://127.0.0.1:{port} ;;\n"
        "  esac\n"
        "fi\n"
        f"{ENV_BLOCK_END}\n"
    )


def _without_env_block(text: str) -> str:
    start = text.find(ENV_BLOCK_START)
    if start < 0:
        return text
    end = text.find(ENV_BLOCK_END, start)
    if end < 0:
        return text
    end += len(ENV_BLOCK_END)
    while end < len(text) and text[end] in "\r\n":
        end += 1
    return text[:start] + text[end:]


def write_env_block(path: Path | str | None = None, port: int = DEFAULT_SERVICE_PORT) -> Path:
    """Point Antigravity's login shell at the standalone service, without patching the app."""

    profile = Path(path).expanduser() if path is not None else _profile_path()
    profile.parent.mkdir(parents=True, exist_ok=True)
    before = profile.read_text(encoding="utf-8") if profile.exists() else ""
    after = _without_env_block(before).rstrip() + "\n\n" + _env_block(port)
    profile.write_text(after, encoding="utf-8")
    return profile


def remove_env_block(path: Path | str | None = None) -> bool:
    profile = Path(path).expanduser() if path is not None else _profile_path()
    if not profile.exists():
        return False
    before = profile.read_text(encoding="utf-8")
    after = _without_env_block(before)
    if after == before:
        return False
    profile.write_text(after, encoding="utf-8")
    return True


def _has_env_block(profile: Path | str | None) -> bool:
    path = Path(profile).expanduser() if profile is not None else _profile_path()
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return False
    return _without_env_block(text) != text


def _service_args(data_dir: Path | str, port: int) -> list[str]:
    return ["--port", str(port), "--data-dir", str(Path(data_dir).expanduser())]


def service_status(root: Path, data_dir: Path | str, port: int = DEFAULT_SERVICE_PORT) -> dict[str, object]:
    result = _run(root, "desktop-service.mjs", ["status", *_service_args(data_dir, port)])
    try:
        value = json.loads(result.stdout or "{}")
    except json.JSONDecodeError:
        return {}
    return value if isinstance(value, dict) else {}


def service_running(root: Path, data_dir: Path | str, port: int = DEFAULT_SERVICE_PORT) -> bool:
    try:
        return service_status(root, data_dir, port).get("status") == "running"
    except AddonError:
        return False


def start_service(root: Path, data_dir: Path | str, port: int = DEFAULT_SERVICE_PORT) -> dict[str, object]:
    result = _run(root, "desktop-service.mjs", ["start", *_service_args(data_dir, port)], timeout=120)
    try:
        value = json.loads(result.stdout or "{}")
    except json.JSONDecodeError:
        value = {}
    if not isinstance(value, dict) or value.get("status") != "running":
        raise AddonError("The Antigravity model proxy did not start")
    return value


def stop_service(root: Path, data_dir: Path | str, port: int = DEFAULT_SERVICE_PORT) -> None:
    # The runner already succeeds when nothing is running. An ownership or
    # shutdown error must reach the caller before it replaces the live rows.
    _run(root, "desktop-service.mjs", ["stop", *_service_args(data_dir, port)], timeout=120)


def ensure_service(
    root: Path, data_dir: Path | str, port: int = DEFAULT_SERVICE_PORT
) -> dict[str, object]:
    """Start the standalone service unless its own status says it is answering.

    The caller owns the intent to keep the native catalog published and calls
    this on its own reconciliation pass; the status answer is the service's,
    never a stale pid or port guess.  On macOS the start goes through the login
    agent: a process spawned directly by this process belongs to its app's
    coalition and would die with the app, while the agent's daemon belongs to
    launchd and keeps serving Antigravity after Young Router quits.
    """

    if service_running(root, data_dir, port):
        return {"status": "running", "started": False}
    if sys.platform == "darwin":
        return _start_via_launch_agent(root, data_dir, port)
    return {**start_service(root, data_dir, port), "started": True}


#: How long a launchd start may take to answer as this data directory's owner.
LAUNCH_AGENT_START_TIMEOUT_SECONDS = 20.0


def _start_via_launch_agent(
    root: Path, data_dir: Path | str, port: int = DEFAULT_SERVICE_PORT
) -> dict[str, object]:
    """Start the service as a launchd job instead of as this process's child.

    macOS terminates an app's process coalition when the app quits, and a
    detached child is still in it.  A bridge started by the installer's
    terminal or by Core therefore died with that app (live 2026-12-07: quitting
    Codex took the proxy down while Antigravity was still using it).  The
    agent's own start runs in launchd's coalition, which is what keeps the
    bridge up after both apps are gone.
    """

    _install_launch_agent(root, data_dir, port)
    deadline = time.monotonic() + LAUNCH_AGENT_START_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        if service_running(root, data_dir, port):
            return {"status": "running", "started": True}
        time.sleep(0.5)
    raise AddonError("The Antigravity model proxy did not start")


LAUNCH_AGENT_LABEL = "com.youngrouter.antigravity-proxy"


def launch_agent_path(home: Path | None = None) -> Path:
    root = Path(home).expanduser() if home is not None else Path.home()
    return root / "Library" / "LaunchAgents" / f"{LAUNCH_AGENT_LABEL}.plist"


def _install_launch_agent(root: Path, data_dir: Path | str, port: int, *, home: Path | None = None) -> None:
    """Start the standalone proxy at login without touching the client app."""

    if sys.platform != "darwin":
        return
    path = launch_agent_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    plist = {
        "Label": LAUNCH_AGENT_LABEL,
        "ProgramArguments": [
            _node(root),
            str(Path(root) / "scripts" / "desktop-service.mjs"),
            "start",
            "--port",
            str(port),
            "--data-dir",
            str(Path(data_dir).expanduser()),
        ],
        "RunAtLoad": True,
        "WorkingDirectory": str(root),
        "StandardOutPath": str(Path(data_dir).expanduser() / ".ide-proxy" / "launchd.log"),
        "StandardErrorPath": str(Path(data_dir).expanduser() / ".ide-proxy" / "launchd.log"),
    }
    path.write_bytes(plistlib.dumps(plist))
    subprocess.run(["launchctl", "unload", str(path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    result = subprocess.run(["launchctl", "load", "-w", str(path)], capture_output=True, text=True, check=False)
    if result.returncode != 0:
        raise AddonError((result.stderr or result.stdout).strip() or "The login service could not be loaded")


def _remove_launch_agent(home: Path | None = None) -> None:
    if sys.platform != "darwin":
        return
    path = launch_agent_path(home)
    subprocess.run(["launchctl", "unload", str(path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    try:
        path.unlink()
    except FileNotFoundError:
        pass


def install_env(
    root: Path,
    app: Path,
    data_dir: Path,
    entries: Sequence[Mapping[str, object]],
    *,
    port: int = DEFAULT_SERVICE_PORT,
    profile: Path | str | None = None,
) -> dict[str, object]:
    """Install without touching app.asar: standalone service + login-shell env."""

    if not available(root):
        raise AddonError("The Antigravity standalone proxy is not staged")
    if not entries:
        raise AddonError("There are no routes for the addon to install")
    target = Path(app).expanduser()
    # `start` reuses an existing daemon. A reinstall must load this bundle's
    # catalog/routing code rather than report success against the old daemon.
    stop_service(root, data_dir, port)
    count = write_models(data_dir / CONFIG_FILE, entries, preserve_credentials=False)
    (Path(data_dir).expanduser() / "native_catalog.on").write_text("1\n", encoding="utf-8")
    try:
        # The shell block only exports the endpoint when the service answers, so
        # the handoff may be written before the start.
        write_env_block(profile, port)
        if profile is None and sys.platform == "darwin":
            _start_via_launch_agent(root, data_dir, port)
        else:
            start_service(root, data_dir, port)
    except Exception:
        if profile is None:
            _remove_launch_agent()
        remove_env_block(profile)
        stop_service(root, data_dir, port)
        remove_models(Path(data_dir).expanduser() / CONFIG_FILE)
        raise
    return {"ok": True, "app": str(target), "models": count, "port": port, "mode": "env"}


def remove_env(
    root: Path,
    data_dir: Path,
    *,
    port: int = DEFAULT_SERVICE_PORT,
    profile: Path | str | None = None,
) -> int:
    if profile is None:
        _remove_launch_agent()
    stop_service(root, data_dir, port)
    remove_env_block(profile)
    return remove_models(Path(data_dir).expanduser() / CONFIG_FILE)


def env_installed(data_dir: Path | str, *, profile: Path | str | None = None) -> bool:
    """Whether the model document and shell handoff are both configured."""

    directory = Path(data_dir).expanduser()
    return (directory / "native_catalog.on").is_file() and _has_env_block(profile)


def env_present(data_dir: Path | str) -> bool:
    """An incomplete install still needs removing when leaving this mode."""

    directory = Path(data_dir).expanduser()
    return (
        (directory / "native_catalog.on").is_file()
        or _has_env_block(None)
        or (sys.platform == "darwin" and launch_agent_path().is_file())
        or owned_rows(directory) > 0
    )


__all__ = [
    "ADDON_DIRECTORY",
    "ADDON_MARKER",
    "AddonError",
    "DEFAULT_APP",
    "DEFAULT_DATA_DIR",
    "DEFAULT_SERVICE_PORT",
    "ENV_BLOCK_END",
    "ENV_BLOCK_START",
    "LAUNCH_AGENT_LABEL",
    "addon_models",
    "available",
    "ensure_service",
    "env_installed",
    "env_present",
    "install_env",
    "launch_agent_path",
    "official_app",
    "owned_rows",
    "remove_env",
    "remove_env_block",
    "remove_models",
    "router_entries",
    "service_running",
    "staged_root",
    "start_service",
    "stop_service",
    "write_env_block",
    "write_models",
]
