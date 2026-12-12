"""The route note window, typed in the running page.

The note is the one field in this app whose value is the user's own writing, so
a source assertion cannot answer the questions that matter.  Does 编辑 present
the note's own child surface — a real window on the native hosts, the page's
layer here — instead of a field or a card inside the inspector?  Does Enter
insert a line break (a note of two lines has to be typeable)?  Does the text
reach the document?  Does it come back exactly as typed once the window is
closed, the pane left and reopened?  Only the real page against a real Core
answers those, so this drives the built bundle in a browser.

The measurement is repeated in `tests/test_browser_route_note.mjs`, which is
also runnable by hand:

    node tests/test_browser_route_note.mjs http://127.0.0.1:PORT/ui/
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from young_router.core import CoreIPCServer, CoreStore

ROOT = Path(__file__).resolve().parents[1]
BUILT_PAGE = ROOT / "rn" / "apps" / "web" / "dist"
DRIVER = Path(__file__).resolve().with_name("test_browser_route_note.mjs")


def _noted_document() -> str:
    """One provider with two routes: one carries a note, its peer does not."""

    return "\n".join(
        [
            "providers:",
            "  primary:",
            '    api_base: "https://relay.example.test/v1"',
            "    api_keys:",
            '      - name: key',
            '        value: "sk-replace-primary"',
            "model_list:",
            "  - model_name: noted-model",
            "    litellm_params:",
            "      model: openai/upstream-noted",
            '      api_base: "https://relay.example.test/v1"',
            '      api_key: "sk-replace-primary"',
            "    model_info:",
            "      id: 0000a001",
            "      provider: primary",
            "      upstream_url_surface: openai/responses",
            "  - model_name: other-model",
            "    litellm_params:",
            "      model: openai/upstream-other",
            '      api_base: "https://relay.example.test/v1"',
            '      api_key: "sk-replace-primary"',
            "    model_info:",
            "      id: 0000a002",
            "      provider: primary",
            "      upstream_url_surface: openai/responses",
            "general_settings:",
            "  master_key: sk-replace-master",
            "",
        ]
    )


def _browser() -> str | None:
    candidates = [
        os.environ.get("CHROME_PATH", ""),
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Chromium.app/Contents/MacOS/Chromium",
        "/usr/bin/google-chrome",
        "/usr/bin/chromium",
        "/usr/bin/chromium-browser",
    ]
    return next((candidate for candidate in candidates if candidate and Path(candidate).exists()), None)


@unittest.skipUnless(shutil.which("node"), "node is required to drive the browser")
@unittest.skipUnless(_browser(), "a Chrome or Chromium binary is required (set CHROME_PATH)")
class RouteNoteWindowTests(unittest.TestCase):
    def setUp(self) -> None:
        if not (BUILT_PAGE / "index.html").exists():
            self.skipTest(f"no built page at {BUILT_PAGE}; run `pnpm run build:web` first")
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        root = Path(self.directory.name)
        self.config_path = root / ".litellm-runtime" / "config.yaml"
        self.config_path.parent.mkdir(parents=True)
        self.config_path.write_text(_noted_document(), encoding="utf-8")
        self.settings_path = root / "runtime-settings.env"
        self.settings_path.write_text("", encoding="utf-8")
        codex_home = root / "codex"
        codex_home.mkdir()
        self._environment = {
            "YOUNG_ROUTER_HOME": str(root),
            "LITELLM_RUNTIME_ROOT": str(root),
            "YOUNG_ROUTER_RUNTIME_SETTINGS_FILE": str(self.settings_path),
            "CODEX_HOME": str(codex_home),
            "LITELLM_CONFIG_FILE": "",
        }
        self._saved = {key: os.environ.get(key) for key in self._environment}
        for key, value in self._environment.items():
            os.environ[key] = value
        self.addCleanup(self._restore_environment)
        self.core = CoreStore.with_default_domains(
            config_path=self.config_path,
            codex_home=codex_home,
            runtime_settings_path=self.settings_path,
            runtime_root=root,
        )
        self.core.snapshot()
        self.server = CoreIPCServer(self.core)
        self.server.start()
        self.addCleanup(self.server.stop)
        self.server.enable_web_host(BUILT_PAGE)

    def _restore_environment(self) -> None:
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def test_the_note_typed_in_its_window_is_written_and_read_back_whole(self) -> None:
        endpoint = self.server.endpoint
        completed = subprocess.run(
            ["node", str(DRIVER), f"http://{endpoint.address}:{endpoint.port}/ui/"],
            capture_output=True,
            text=True,
            timeout=300,
        )
        payload = completed.stdout.strip().splitlines()[-1] if completed.stdout.strip() else "{}"
        try:
            measured = json.loads(payload)
        except ValueError:
            self.fail(f"the page driver answered no measurement:\n{completed.stdout}\n{completed.stderr}")
        measured["stderr"] = completed.stderr[-2000:]
        self.assertTrue(
            measured.get("ok"),
            "the note window did not behave as its route promises:\n"
            + json.dumps(measured, indent=2)
            + "\n\ncontrol:\n"
            + self.config_path.read_text(encoding="utf-8"),
        )
        # The commit is Core's: the document states the two lines the page
        # typed, byte for byte, under this route and no other.
        saved = self.config_path.read_text(encoding="utf-8")
        self.assertIn("x-young-router-note:", saved)
        self.assertIn("第一条备份线路", saved)
        self.assertIn("2026-01 开通", saved)
        # The row states the note the window committed, after leaving the pane
        # and coming back: the read-back is what proves the writer kept it.
        self.assertEqual("第一条备份线路\n2026-01 开通", measured["measured"]["typed"])


if __name__ == "__main__":
    unittest.main()