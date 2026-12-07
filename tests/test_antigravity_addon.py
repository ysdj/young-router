"""The native bridge publishes this router's routes to Antigravity.

Its configuration is the addon's own model document, so these tests keep the
boundaries that matter: every route level becomes one owned row, and an
install never overwrites the user's own addon models or the encrypted
credential the addon wrote on its first start.
"""

from __future__ import annotations

import json
from pathlib import Path
import plistlib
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
    def make(self):
        with mock.patch.object(antigravity_addon.antigravity_catalog, "bridge_entries", return_value=ENTRIES):
            return antigravity_addon.addon_models(
                ["alpha", "beta"],
                base_url="http://127.0.0.1:12390/v1",
                api_key="local-key",
            )

    def test_every_level_is_a_native_row_with_its_route_and_effort(self) -> None:
        rows = self.make()
        self.assertEqual([row["youngRouterModelId"] for row in rows], ["alpha:low", "alpha:high", "beta"])
        high = next(row for row in rows if row["youngRouterModelId"] == "alpha:high")
        self.assertEqual(high["externalModelName"], "alpha")
        self.assertEqual(high["reasoningEffort"], "high")
        self.assertEqual(high["effortGroup"], "alpha")
        low = next(row for row in rows if row["youngRouterModelId"] == "alpha:low")
        self.assertEqual(low["effortGroup"], "alpha")
        self.assertEqual(high["apiUrl"], "http://127.0.0.1:12390/v1/chat/completions")
        self.assertTrue(high["supportsThinking"])
        self.assertEqual(high["contextWindow"], 200_000)
        # The App's 50k default would checkpoint far below this route's window.
        self.assertEqual(high["compactionThresholdPercent"], 80)

    def test_a_plain_route_has_no_effort(self) -> None:
        row = next(row for row in self.make() if row["youngRouterModelId"] == "beta")
        self.assertNotIn("reasoningEffort", row)
        self.assertNotIn("effortGroup", row)
        self.assertTrue(row["supportsVision"])
        self.assertEqual(row["compactionThresholdPercent"], 80)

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


class EnvInstallTests(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = Path(tempfile.mkdtemp(prefix="young-router-env-install-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.directory, ignore_errors=True))
        self.root = self.directory / "addon"
        (self.root / "scripts").mkdir(parents=True)
        (self.root / "dist").mkdir()
        (self.root / "scripts" / "desktop-service.mjs").write_text("", encoding="utf-8")
        (self.root / "dist" / "standaloneService.js").write_text("", encoding="utf-8")
        (self.root / "dist" / "proxy.js").write_text("", encoding="utf-8")
        self.app = self.directory / "Antigravity.app"
        self.data = self.directory / "data"
        self.profile = self.directory / ".zshrc"
        self.rows = [
            {
                "name": "models/young-router-alpha-high",
                "youngRouter": True,
                "youngRouterModelId": "alpha:high",
                "apiKey": "plaintext-key",
                "provider": "custom",
                "apiUrl": "http://127.0.0.1/v1/chat/completions",
            }
        ]

    def test_env_install_writes_plain_rows_starts_the_service_and_the_shell_block(self) -> None:
        calls: list[tuple[str, list[str]]] = []

        def run(root, script, arguments, **kwargs):
            calls.append((script, list(arguments)))
            return mock.Mock(stdout=json.dumps({"status": "running"}), stderr="")

        with mock.patch.object(antigravity_addon, "_run", side_effect=run):
            report = antigravity_addon.install_env(
                self.root,
                self.app,
                self.data,
                self.rows,
                port=50999,
                profile=self.profile,
            )
        self.assertEqual([args[0] for _, args in calls], ["stop", "start"])
        self.assertTrue((self.data / antigravity_addon.CONFIG_FILE).is_file())
        self.assertTrue((self.data / "native_catalog.on").is_file())
        self.assertTrue(antigravity_addon.env_installed(self.data, profile=self.profile))
        self.assertIn(antigravity_addon.ENV_BLOCK_START, self.profile.read_text(encoding="utf-8"))
        self.assertIn("CLOUD_CODE_URL=http://127.0.0.1:50999", self.profile.read_text(encoding="utf-8"))
        model = json.loads((self.data / antigravity_addon.CONFIG_FILE).read_text(encoding="utf-8"))["models"][0]
        self.assertEqual(model["apiKey"], "plaintext-key")
        self.assertNotIn("encrypted", model)
        self.assertEqual(report["mode"], "env")
        self.profile.unlink()
        self.assertFalse(antigravity_addon.env_installed(self.data, profile=self.profile))

    def test_a_failed_stop_leaves_the_existing_models_alone(self) -> None:
        self.data.mkdir(parents=True)
        config = self.data / antigravity_addon.CONFIG_FILE
        config.write_text('{"models":[]}')
        with mock.patch.object(antigravity_addon, "_run", side_effect=antigravity_addon.AddonError("still running")):
            with self.assertRaisesRegex(antigravity_addon.AddonError, "still running"):
                antigravity_addon.install_env(self.root, self.app, self.data, self.rows, profile=self.profile)
        self.assertEqual(config.read_text(), '{"models":[]}')

    def test_env_install_starts_through_the_login_agent(self) -> None:
        with (
            mock.patch.object(antigravity_addon, "_install_launch_agent") as agent,
            mock.patch.object(antigravity_addon, "service_running", side_effect=[False, True]),
            mock.patch.object(antigravity_addon, "_profile_path", return_value=self.profile),
            mock.patch.object(antigravity_addon.time, "sleep"),
            mock.patch.object(antigravity_addon, "sys") as system,
            mock.patch.object(
                antigravity_addon,
                "_run",
                return_value=mock.Mock(stdout=json.dumps({"status": "stopped"}), stderr=""),
            ) as run,
        ):
            system.platform = "darwin"
            report = antigravity_addon.install_env(self.root, self.app, self.data, self.rows, port=50999)
        agent.assert_called_once_with(self.root, self.data, 50999)
        self.assertEqual([call.args[2][0] for call in run.call_args_list], ["stop"])
        self.assertEqual(report["mode"], "env")
        self.assertIn(antigravity_addon.ENV_BLOCK_START, self.profile.read_text(encoding="utf-8"))

    def test_env_remove_stops_the_service_and_clears_the_block(self) -> None:
        self.profile.write_text("before\n", encoding="utf-8")
        self.data.mkdir(parents=True)
        (self.data / antigravity_addon.CONFIG_FILE).write_text(
            json.dumps({"models": [{"name": "models/ours", "youngRouter": True}]}),
            encoding="utf-8",
        )
        (self.data / "native_catalog.on").write_text("1\n", encoding="utf-8")
        antigravity_addon.write_env_block(self.profile, 50999)
        calls: list[str] = []

        def run(root, script, arguments, **kwargs):
            calls.append(script)
            return mock.Mock(stdout=json.dumps({"status": "stopped"}), stderr="")

        with mock.patch.object(antigravity_addon, "_run", side_effect=run):
            removed = antigravity_addon.remove_env(
                self.root,
                self.data,
                port=50999,
                profile=self.profile,
            )
        self.assertEqual(removed, 1)
        self.assertEqual(calls, ["desktop-service.mjs"])
        self.assertNotIn("agy-native proxy", self.profile.read_text(encoding="utf-8"))
        self.assertFalse((self.data / "native_catalog.on").is_file())
        self.assertFalse(antigravity_addon.env_installed(self.data, profile=self.profile))

    def test_env_install_replaces_a_previous_encrypted_credential(self) -> None:
        self.data.mkdir(parents=True)
        (self.data / antigravity_addon.CONFIG_FILE).write_text(
            json.dumps(
                {
                    "models": [
                        {
                            "name": "models/young-router-alpha-high",
                            "youngRouter": True,
                            "youngRouterModelId": "alpha:high",
                            "apiKey": "enc:ciphertext",
                            "encrypted": True,
                            "provider": "custom",
                            "apiUrl": "http://127.0.0.1/v1/chat/completions",
                            "externalModelName": "alpha",
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        antigravity_addon.write_models(
            self.data / antigravity_addon.CONFIG_FILE,
            self.rows,
            preserve_credentials=False,
        )
        model = json.loads((self.data / antigravity_addon.CONFIG_FILE).read_text(encoding="utf-8"))["models"][0]
        self.assertEqual(model["apiKey"], "plaintext-key")
        self.assertNotIn("encrypted", model)

class BridgeStateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = Path(tempfile.mkdtemp(prefix="young-router-bridge-state-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.directory, ignore_errors=True))
        self.data = self.directory / "data"

    def test_ensure_service_starts_only_when_status_says_nothing_serves(self) -> None:
        calls: list[list[str]] = []

        def run(root, script, arguments, **kwargs):
            calls.append(list(arguments))
            return mock.Mock(stdout=json.dumps({"status": "running"}), stderr="")

        with mock.patch.object(antigravity_addon, "_run", side_effect=run):
            running = antigravity_addon.ensure_service(self.directory, self.data, port=50999)
        self.assertEqual(running, {"status": "running", "started": False})
        self.assertEqual([arguments[0] for arguments in calls], ["status"])

        with (
            mock.patch.object(antigravity_addon, "_install_launch_agent") as agent,
            mock.patch.object(antigravity_addon, "service_running", side_effect=[False, True]) as status,
            mock.patch.object(antigravity_addon.time, "sleep"),
            mock.patch.object(antigravity_addon, "sys") as system,
        ):
            system.platform = "darwin"
            started = antigravity_addon.ensure_service(self.directory, self.data, port=50999)
        self.assertEqual(started, {"status": "running", "started": True})
        agent.assert_called_once_with(self.directory, self.data, 50999)
        self.assertEqual(2, status.call_count)

    def test_ensure_service_uses_the_runner_where_launchd_is_absent(self) -> None:
        calls: list[list[str]] = []

        def stopped_then_started(root, script, arguments, **kwargs):
            calls.append(list(arguments))
            status = "stopped" if arguments[0] == "status" else "running"
            return mock.Mock(stdout=json.dumps({"status": status}), stderr="")

        with (
            mock.patch.object(antigravity_addon, "_run", side_effect=stopped_then_started),
            mock.patch.object(antigravity_addon, "sys") as system,
        ):
            system.platform = "linux"
            started = antigravity_addon.ensure_service(self.directory, self.data, port=50999)
        self.assertEqual(started, {"status": "running", "started": True})
        self.assertEqual([arguments[0] for arguments in calls], ["status", "start"])
        self.assertIn("--data-dir", calls[1])
        self.assertIn(str(self.data), calls[1])

    def test_ensure_service_reports_a_start_that_never_answered(self) -> None:
        with (
            mock.patch.object(antigravity_addon, "_install_launch_agent"),
            mock.patch.object(antigravity_addon, "service_running", return_value=False),
            mock.patch.object(antigravity_addon, "LAUNCH_AGENT_START_TIMEOUT_SECONDS", 0.0),
            mock.patch.object(antigravity_addon, "sys") as system,
        ):
            system.platform = "darwin"
            with self.assertRaisesRegex(antigravity_addon.AddonError, "did not start"):
                antigravity_addon.ensure_service(self.directory, self.data, port=50999)

    def test_owned_rows_counts_only_the_rows_the_bridge_wrote(self) -> None:
        (self.data).mkdir(parents=True)
        (self.data / antigravity_addon.CONFIG_FILE).write_text(
            json.dumps(
                {
                    "models": [
                        {"name": "models/user", "provider": "custom"},
                        {"name": "models/ours", "youngRouter": True},
                        {"name": "models/legacy", "youngRouterModelId": "m1:low"},
                    ]
                }
            ),
            encoding="utf-8",
        )
        self.assertEqual(antigravity_addon.owned_rows(self.data), 2)



class StagedFilesTests(unittest.TestCase):
    def test_available_requires_the_built_preload(self) -> None:
        root = Path(tempfile.mkdtemp(prefix="young-router-addon-root-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(root, ignore_errors=True))
        (root / "scripts").mkdir()
        (root / "scripts" / "deploy.mjs").write_text("", encoding="utf-8")
        self.assertFalse(antigravity_addon.available(root))
        (root / "dist").mkdir()
        (root / "dist" / "standaloneService.js").write_text("", encoding="utf-8")
        (root / "dist" / "proxy.js").write_text("", encoding="utf-8")
        (root / "scripts" / "desktop-service.mjs").write_text("", encoding="utf-8")
        self.assertTrue(antigravity_addon.available(root))


if __name__ == "__main__":
    unittest.main()
