"""The in-repo Antigravity bridge builds from its own JavaScript source."""

from __future__ import annotations

import shutil
import subprocess
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
BRIDGE = ROOT / "scripts" / "antigravity_bridge"
BUILD = BRIDGE / "build.mjs"


@unittest.skipUnless(BUILD.is_file() and shutil.which("node"), "requires node")
class BridgeBuildTests(unittest.TestCase):
    def test_the_source_builds_the_service_and_launcher(self) -> None:
        import tempfile

        output = Path(tempfile.mkdtemp(prefix="young-router-antigravity-build-"))
        self.addCleanup(lambda: shutil.rmtree(output, ignore_errors=True))
        completed = subprocess.run(
            ["node", str(BUILD), "--output", str(output)],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        self.assertEqual(completed.returncode, 0, completed.stdout + "\n" + completed.stderr)
        service = output / "dist" / "standaloneService.js"
        self.assertTrue(service.is_file())
        self.assertGreater(service.stat().st_size, 5_000)
        for name in ("catalog.js", "config.js", "google.js", "router.js", "translate.js"):
            self.assertTrue((output / "dist" / name).is_file(), name)
        self.assertTrue((output / "scripts" / "desktop-service.mjs").is_file())
        self.assertTrue((output / "package.json").is_file())
        self.assertFalse((output / "LICENSE").exists())
        self.assertFalse((output / "NOTICE").exists())
        self.assertFalse((output / "source").exists())

    def test_the_snapshot_is_not_a_vendored_upstream_tree(self) -> None:
        self.assertFalse((BRIDGE / "source").exists())
        text = (BRIDGE / "src" / "config.js").read_text(encoding="utf-8")
        self.assertIn("row.youngRouter !== true", text)
        service = (BRIDGE / "src" / "service.js").read_text(encoding="utf-8")
        self.assertNotIn("modelManagement", service)
        self.assertNotIn("electron-log", service)
        self.assertNotIn("antigravity-add-model", service)


if __name__ == "__main__":
    unittest.main()
