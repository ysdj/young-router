"""The native addon gets only the routes the gateway cannot publish.

The addon appends native-placeholder entries to Antigravity's picker.  Its
configuration is a second writer of model rows, so these tests keep the two
boundaries that matter: the gateway's 32 rows are not repeated, and an install
never overwrites the user's own addon models or the encrypted credential the
addon wrote on its first start.
"""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from young_router import antigravity_addon


ENTRIES = [
    {
        "modelId": "alpha:low",
        "displayName": "alpha (Low)",
        "maxTokens": 200_000,
        "maxOutputTokens": 32_768,
        "supportsThinking": True,
    },
    {
        "modelId": "alpha:high",
        "displayName": "alpha (High)",
        "maxTokens": 200_000,
        "maxOutputTokens": 32_768,
        "supportsThinking": True,
    },
    {
        "modelId": "beta",
        "displayName": "beta",
        "maxTokens": 100_000,
        "maxOutputTokens": 8_192,
        "supportsImages": True,
    },
]


class ModelEntryTests(unittest.TestCase):
    def make(self, gateway_entries=()):
        with mock.patch.object(antigravity_addon.antigravity_catalog, "catalog_entries", return_value=ENTRIES):
            return antigravity_addon.addon_models(
                ["alpha", "beta"],
                gateway_entries=gateway_entries,
                base_url="http://127.0.0.1:12390/v1",
                api_key="local-key",
            )

    def test_a_gateway_row_is_not_repeated_by_the_addon(self) -> None:
        rows = self.make([{"modelId": "alpha:low"}])
        self.assertEqual([row["youngRouterModelId"] for row in rows], ["alpha:high", "beta"])

    def test_every_level_is_a_native_row_with_its_route_and_effort(self) -> None:
        rows = self.make()
        high = next(row for row in rows if row["youngRouterModelId"] == "alpha:high")
        self.assertEqual(high["externalModelName"], "alpha")
        self.assertEqual(high["reasoningEffort"], "high")
        self.assertEqual(high["apiUrl"], "http://127.0.0.1:12390/v1/chat/completions")
        self.assertTrue(high["supportsThinking"])
        self.assertEqual(high["contextWindow"], 200_000)

    def test_a_plain_route_has_no_effort(self) -> None:
        row = next(row for row in self.make() if row["youngRouterModelId"] == "beta")
        self.assertNotIn("reasoningEffort", row)
        self.assertTrue(row["supportsVision"])

    def test_the_addon_name_is_stable_for_the_same_route(self) -> None:
        first = {row["name"] for row in self.make()}
        second = {row["name"] for row in self.make()}
        self.assertEqual(first, second)


class ConfigWriteTests(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = Path(tempfile.mkdtemp(prefix="young-router-addon-test-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.directory, ignore_errors=True))
        self.path = self.directory / "custom_models.json"

    def test_user_models_are_kept_and_owned_rows_are_replaced(self) -> None:
        self.path.write_text(
            json.dumps(
                {
                    "models": [
                        {"name": "models/user", "provider": "custom", "apiUrl": "https://example.test/v1"},
                        {
                            "name": "models/young-router-alpha-high",
                            "youngRouter": True,
                            "youngRouterModelId": "alpha:high",
                            "apiKey": "enc:ciphertext",
                            "encrypted": True,
                            "provider": "custom",
                            "apiUrl": "http://127.0.0.1/v1/chat/completions",
                            "externalModelName": "alpha",
                        },
                    ]
                }
            ),
            encoding="utf-8",
        )
        rows = [
            {
                "name": "models/young-router-alpha-high",
                "youngRouter": True,
                "youngRouterModelId": "alpha:high",
                "apiKey": "plaintext",
                "provider": "custom",
                "apiUrl": "http://127.0.0.1/v1/chat/completions",
                "externalModelName": "alpha",
            }
        ]
        self.assertEqual(antigravity_addon.write_models(self.path, rows), 1)
        models = json.loads(self.path.read_text(encoding="utf-8"))["models"]
        self.assertEqual([row["name"] for row in models], ["models/user", "models/young-router-alpha-high"])
        owned = models[1]
        self.assertEqual(owned["apiKey"], "enc:ciphertext")
        self.assertTrue(owned["encrypted"])

    def test_remove_deletes_only_owned_rows(self) -> None:
        self.path.write_text(
            json.dumps(
                {
                    "models": [
                        {"name": "models/user", "provider": "custom", "apiUrl": "https://example.test/v1"},
                        {"name": "models/ours", "youngRouter": True},
                    ]
                }
            ),
            encoding="utf-8",
        )
        self.assertEqual(antigravity_addon.remove_models(self.path), 1)
        models = json.loads(self.path.read_text(encoding="utf-8"))["models"]
        self.assertEqual([row["name"] for row in models], ["models/user"])


class InstallPlanTests(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = Path(tempfile.mkdtemp(prefix="young-router-addon-install-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.directory, ignore_errors=True))
        self.root = self.directory / "addon"
        (self.root / "scripts").mkdir(parents=True)
        (self.root / "dist").mkdir()
        (self.root / "scripts" / "deploy.mjs").write_text("", encoding="utf-8")
        (self.root / "dist" / "customPreload.js").write_text("", encoding="utf-8")
        self.app = self.directory / "Antigravity.app"
        self.data = self.directory / "data"
        self.rows = [
            {
                "name": "models/young-router-alpha-high",
                "youngRouter": True,
                "youngRouterModelId": "alpha:high",
                "apiKey": "key",
                "provider": "custom",
                "apiUrl": "http://127.0.0.1/v1/chat/completions",
            }
        ]

    def test_an_official_install_deploys_after_writing_the_rows(self) -> None:
        calls: list[str] = []

        def run(root, script, arguments, **kwargs):
            calls.append(script)
            return mock.Mock(stdout="ok", stderr="")

        with mock.patch.object(antigravity_addon, "_run", side_effect=run):
            report = antigravity_addon.install(self.root, self.app, self.data, self.rows)
        self.assertEqual(calls, ["deploy.mjs", "deploy.mjs"])
        self.assertTrue((self.data / antigravity_addon.CONFIG_FILE).is_file())
        self.assertEqual(report["models"], 1)

    def test_a_clone_install_uses_the_clone_signed_copy_and_not_a_second_deploy(self) -> None:
        calls: list[tuple[str, list[str]]] = []

        def run(root, script, arguments, **kwargs):
            calls.append((script, list(arguments)))
            return mock.Mock(stdout="ok", stderr="")

        with mock.patch.object(antigravity_addon, "_run", side_effect=run):
            report = antigravity_addon.install(self.root, self.app, self.data, self.rows, clone=True)
        self.assertEqual([script for script, _ in calls], ["deploy.mjs", "macos-clone.mjs"])
        self.assertEqual(calls[1][1][0], "--source")
        self.assertTrue(report["app"].endswith("(Young Router).app"))

    def test_a_failed_patch_removes_the_rows_it_just_wrote(self) -> None:
        calls = 0

        def fail_on_patch(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls > 1:
                raise antigravity_addon.AddonError("PATCH_FAILED")
            return mock.Mock(stdout="ok", stderr="")

        with mock.patch.object(antigravity_addon, "_run", side_effect=fail_on_patch):
            with self.assertRaises(antigravity_addon.AddonError):
                antigravity_addon.install(self.root, self.app, self.data, self.rows)
        self.assertFalse((self.data / antigravity_addon.CONFIG_FILE).exists())


class StagedFilesTests(unittest.TestCase):
    def test_available_requires_the_built_preload(self) -> None:
        root = Path(tempfile.mkdtemp(prefix="young-router-addon-root-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(root, ignore_errors=True))
        (root / "scripts").mkdir()
        (root / "scripts" / "deploy.mjs").write_text("", encoding="utf-8")
        self.assertFalse(antigravity_addon.available(root))
        (root / "dist").mkdir()
        (root / "dist" / "customPreload.js").write_text("", encoding="utf-8")
        self.assertTrue(antigravity_addon.available(root))


if __name__ == "__main__":
    unittest.main()
