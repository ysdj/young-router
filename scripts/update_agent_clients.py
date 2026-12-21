#!/usr/bin/env python3
"""Refresh the Agent User-Agent registry from the public Magpie project.

Magpie maintains one Agent description per supported coding client and is the
single source for the generated ``young_router/agent_clients.json`` baseline.
Curated extra prefixes stay in that document and are preserved by this script.
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TARGET = ROOT / "young_router" / "agent_clients.json"
REPOSITORY = "https://github.com/yetone/magpie"
EXPORTER = """package main

import (
    "encoding/json"
    "os"

    "github.com/yetone/magpie/internal/agent"
)

func main() {
    type row struct {
        ID string   `json:"id"`
        UA []string `json:"ua"`
    }
    rows := make([]row, 0)
    for _, item := range agent.All() {
        rows = append(rows, row{ID: item.ID, UA: item.UA})
    }
    _ = json.NewEncoder(os.Stdout).Encode(rows)
}
"""


def _clean_prefix(value: object) -> str:
    return str(value).strip().lower().rstrip("/")


def _run(command: list[str], *, cwd: Path) -> str:
    completed = subprocess.run(
        command,
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )
    return completed.stdout


def update(ref: str) -> None:
    go = shutil.which("go")
    if go is None:
        raise SystemExit("Go is required to read Magpie's compiled Agent registry")
    current = json.loads(TARGET.read_text(encoding="utf-8"))
    extras = current.get("extra_ua_prefixes", [])
    if not isinstance(extras, list) or not all(
        isinstance(item, str) for item in extras
    ):
        raise SystemExit("agent_clients.json has no valid extra_ua_prefixes list")
    with tempfile.TemporaryDirectory(prefix="young-router-agent-clients-") as temporary:
        checkout = Path(temporary) / "magpie"
        _run(
            [
                "git",
                "clone",
                "--depth",
                "1",
                "--branch",
                ref,
                REPOSITORY,
                str(checkout),
            ],
            cwd=Path(temporary),
        )
        commit = _run(["git", "rev-parse", "HEAD"], cwd=checkout).strip()
        exporter = checkout / "cmd" / "export-agent-clients"
        exporter.mkdir(parents=True)
        (exporter / "main.go").write_text(EXPORTER, encoding="utf-8")
        rows = json.loads(_run([go, "run", "./cmd/export-agent-clients"], cwd=checkout))
    prefixes = sorted(
        {
            _clean_prefix(prefix)
            for row in rows
            if isinstance(row, dict)
            for prefix in (row.get("ua") or [])
            if isinstance(prefix, str) and _clean_prefix(prefix)
        }
    )
    document = {
        "source": {
            "repository": REPOSITORY,
            "commit": commit,
            "license": "MIT",
            "registration": "agent.All() User-Agent prefixes, refreshed by scripts/update_agent_clients.py",
            "key_identity": "https://github.com/crazymsn/Agent-Link/blob/main/internal/gateway/gateway.go",
        },
        "ua_prefixes": prefixes,
        "extra_ua_prefixes": extras,
    }
    TARGET.write_text(
        json.dumps(document, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ref", default="main", help="Magpie branch or tag to read")
    args = parser.parse_args()
    update(args.ref)


if __name__ == "__main__":
    main()
