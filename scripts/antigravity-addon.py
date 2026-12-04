#!/usr/bin/env python3
"""Install the staged Antigravity native-catalog bridge.

The Enterprise Gateway catalog has 32 placeholder slots.  The staged
``antigravity-add-model`` addon appends Young Router's remaining routes to the
App's native catalog, so this command installs that addon and writes the
routes it should inject.  It does not write the Enterprise Gateway block; the
Antigravity pane's "Leave local API" is still the owner of that document.

Examples:
    python3 scripts/antigravity-addon.py check
    python3 scripts/antigravity-addon.py install --clone
    python3 scripts/antigravity-addon.py install --app "/Applications/Antigravity.app"
    python3 scripts/antigravity-addon.py remove --app "/Applications/Antigravity.app"

Turn off the Antigravity pane's "Use local API" before installing.  The addon
replaces the client's inference endpoint; the Enterprise Gateway's first 32
rows would not be routed through it.  ``--force`` is only for a client that was
already configured for the native bridge.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from young_router import antigravity_addon, antigravity_catalog
from young_router.core import codex_config
from young_router.core.domains._shared_api import local_proxy_endpoint
from young_router.core.model_contexts import ModelContextRegistry
from young_router.antigravity_catalog import split_model_id


def _names_and_key(config: Path) -> tuple[list[str], str, str]:
    document = codex_config.load_yaml(config)
    key = codex_config.local_api_key(document)
    names, available = codex_config.local_exposed_models(key, config)
    if not available or not names:
        names = codex_config.configured_exposed_models(document)
    base, endpoint_key = local_proxy_endpoint(config)
    return names, endpoint_key or key, base


def _listing_facts(base_url: str, key: str) -> dict[str, dict[str, object]]:
    """The authenticated listing's per-route reasoning/context facts, when live."""

    url = base_url.rstrip("/") + "/models"
    try:
        request = Request(url, headers={"Authorization": f"Bearer {key}"})
        with urlopen(request, timeout=10) as response:  # noqa: S310 - local router
            payload = json.loads(response.read().decode("utf-8"))
    except Exception:
        return {}
    rows = payload.get("data") if isinstance(payload, dict) else None
    return antigravity_catalog.listing_facts(rows) if isinstance(rows, list) else {}


def _gateway_enabled() -> bool:
    try:
        document = json.loads((Path.home() / ".gemini" / "config" / "config.json").read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return False
    gateway = document.get("gateway") if isinstance(document, dict) else None
    return isinstance(gateway, dict) and gateway.get("enabled") is True


def _start(config_path: Path, names: list[str]) -> str:
    try:
        document = json.loads((Path.home() / ".gemini" / "config" / "config.json").read_text(encoding="utf-8"))
        models = document.get("models") if isinstance(document, dict) else None
        value = models.get("defaultModelId") if isinstance(models, dict) else None
        if isinstance(value, str):
            split = split_model_id(value.strip(), names)
            return split[0] if split else (value.strip() if value.strip() in names else "")
    except (OSError, UnicodeError, ValueError):
        pass
    return ""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("check", "install", "remove"))
    parser.add_argument("--root", type=Path, default=None, help="staged addon directory")
    parser.add_argument("--app", type=Path, default=antigravity_addon.DEFAULT_APP)
    parser.add_argument("--data-dir", type=Path, default=antigravity_addon.DEFAULT_DATA_DIR)
    parser.add_argument("--config", type=Path, default=None, help="Young Router runtime config (defaults to this installation)")
    parser.add_argument("--clone", action="store_true", help="patch and sign a copy instead of the official app")
    parser.add_argument("--exclude-gateway", action="store_true", help="omit rows already in the 32-entry gateway catalog")
    parser.add_argument("--force", action="store_true", help="install even while the Young Router gateway is enabled")
    arguments = parser.parse_args(argv)
    root = arguments.root or antigravity_addon.staged_root()
    if root is None or not antigravity_addon.available(root):
        print("The antigravity-add-model addon is not staged. Run the build first.", file=sys.stderr)
        return 2

    try:
        if arguments.command == "check":
            report = antigravity_addon.check(root, arguments.app)
            print(report["output"])
            return 0

        if arguments.command == "remove":
            report = antigravity_addon.restore(root, arguments.app, arguments.data_dir)
            print(f"removed {report['removed']} Young Router model row(s)")
            return 0

        if _gateway_enabled() and not arguments.force:
            print(
                "Antigravity is still using the Young Router Enterprise Gateway. "
                "Turn off Use local API in the Antigravity pane first: the native bridge replaces the client endpoint "
                "and would otherwise leave the gateway's first 32 rows unroutable. Re-run with --force only if you know "
                "the client is configured differently.",
                file=sys.stderr,
            )
            return 2
        config = arguments.config or codex_config.default_config_path()
        names, key, base = _names_and_key(config)
        if not names or not key or not base:
            print("Young Router has no exposed models or local endpoint to publish.", file=sys.stderr)
            return 2
        registry = ModelContextRegistry()
        facts = _listing_facts(base, key)
        gateway_entries = []
        if arguments.exclude_gateway:
            gateway_entries = antigravity_catalog.catalog_entries(
                names, registry=registry, facts=facts, start=_start(config, names)
            )
        entries = antigravity_addon.addon_models(
            names,
            registry=registry,
            gateway_entries=gateway_entries,
            facts=facts,
            base_url=base,
            api_key=key,
            start=_start(config, names),
        )
        if not entries:
            print("There are no routes for the addon to add.", file=sys.stderr)
            return 2
        report = antigravity_addon.install(
            root,
            arguments.app,
            arguments.data_dir,
            entries,
            clone=arguments.clone,
        )
        print(f"installed {report['models']} native model row(s) into {report['app']}")
        print("Quit Antigravity completely, then reopen it to load the native catalog.")
        return 0
    except antigravity_addon.AddonError as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
