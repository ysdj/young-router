#!/usr/bin/env python3
"""Install the bundled Antigravity environment bridge.

The addon publishes this router's routes through Google's native model
catalog.  This command starts its standalone loopback service and writes the
``CLOUD_CODE_URL`` handoff into the login shell; it does not patch or re-sign
``app.asar`` and does not write the client's own
``~/.gemini/config/config.json``.

Examples:
    python3 scripts/antigravity-addon.py install --app "/Applications/Antigravity.app"
    python3 scripts/antigravity-addon.py remove --app "/Applications/Antigravity.app"

Restart Antigravity after installing so its language server reads the new
``CLOUD_CODE_URL``.
"""

from __future__ import annotations

import argparse
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from young_router import antigravity_addon


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("install", "remove"))
    parser.add_argument("--root", type=Path, default=None, help="built addon directory")
    parser.add_argument("--app", type=Path, default=antigravity_addon.DEFAULT_APP)
    parser.add_argument("--data-dir", type=Path, default=antigravity_addon.DEFAULT_DATA_DIR)
    parser.add_argument("--config", type=Path, default=None, help="Young Router runtime config (defaults to this installation)")
    parser.add_argument("--port", type=int, default=antigravity_addon.DEFAULT_SERVICE_PORT)
    arguments = parser.parse_args(argv)
    root = arguments.root or antigravity_addon.bridge_root()
    if root is None or not antigravity_addon.available(root):
        print("The standalone Antigravity bridge is not built. Run the build first.", file=sys.stderr)
        return 2

    try:
        if arguments.command == "remove":
            removed = antigravity_addon.remove_env(
                root,
                arguments.data_dir,
                port=arguments.port,
            )
            print(f"removed {removed} Young Router model row(s)")
            return 0

        entries = antigravity_addon.router_entries(arguments.config)
        if not entries:
            print("There are no routes for the addon to add.", file=sys.stderr)
            return 2
        report = antigravity_addon.install_env(
            root,
            arguments.app,
            arguments.data_dir,
            entries,
            port=arguments.port,
        )
        print(f"installed {report['models']} native model row(s) through {report['port']}")
        print("Restart Antigravity; no app.asar change was made.")
        return 0
    except antigravity_addon.AddonError as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
