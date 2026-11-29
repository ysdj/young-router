from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from young_router.core import ConfirmationNeeded, CoreStore
from young_router.core import model_list_plugin
from young_router.core.domains import claude as claude_domain
from young_router.core.domains._shared_api import store_direct_connection, store_generated_models
from young_router.core.domains.claude import ClaudeSettingsDomain
from young_router.core.domains.codex import CodexSettingsDomain
from young_router.core.domains.providers_models import ProvidersModelsDomain
from young_router.core.domains.runtime import RuntimeSettingsDomain
from young_router.core.domains.webdav import WebDAVSettingsDomain
from young_router.core.service import RecoverableDomain


class CoreDiskConflictTests(unittest.TestCase):
    def test_disk_state_probes_only_requested_domains(self) -> None:
        class ProbeDomain:
            def __init__(self, name: str):
                self.name = name
                self.probes = 0
                self.identities = 0

            def draft_state(self) -> dict[str, object]:
                return {}

            def snapshot(self) -> dict[str, object]:
                return {"domain": self.name}

            def dispatch(self, _action: str, _payload: object | None = None) -> dict[str, object]:
                return {}

            def validate(self, _payload: object | None = None) -> dict[str, object]:
                return {"valid": True, "errors": []}

            def apply(self, _payload: object | None = None) -> dict[str, object]:
                return {}

            def reload(self) -> dict[str, object]:
                return {}

            def external_disk_state(self) -> dict[str, bool]:
                self.probes += 1
                return {"changed": False, "exists": True}

            def external_disk_identity(self) -> str:
                self.identities += 1
                return self.name

        runtime = ProbeDomain("runtime")
        webdav = ProbeDomain("webdav")
        core = CoreStore(domains=[runtime, webdav])

        result = core.disk_state(["runtime"])

        self.assertEqual({"runtime"}, set(result["disk"]))
        self.assertEqual(1, runtime.probes)
        self.assertEqual(2, runtime.identities)  # registration plus the requested probe
        self.assertEqual(0, webdav.probes)
        self.assertEqual(1, webdav.identities)  # registration establishes its baseline

    def test_codex_disk_probe_does_not_load_or_probe_the_model_endpoint(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "config.toml"
            auth = root / "auth.json"
            config.write_text('model = "example"\n', encoding="utf-8")
            auth.write_text("{}\n", encoding="utf-8")
            domain = CodexSettingsDomain(root / "runtime.yaml", codex_home=root)

            with mock.patch.object(domain, "_load_editor", side_effect=AssertionError("full editor load")):
                self.assertEqual({"changed": False, "exists": True}, domain.external_disk_state())
                self.assertTrue(domain.external_disk_identity())

    def test_confirmation_required_does_not_checkpoint_or_restore_external_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            path.write_text('{"model":"baseline"}\n', encoding="utf-8")
            core = CoreStore(domains=[ClaudeSettingsDomain(path)])
            core.dispatch(
                {
                    "domain": "claude",
                    "type": "patch",
                    "payload": {"model": "draft"},
                }
            )
            external = '{"model":"external"}\n'
            path.write_text(external, encoding="utf-8")

            with (
                mock.patch("young_router.core.service._checkpoint_files") as checkpoints,
                self.assertRaises(ConfirmationNeeded) as raised,
            ):
                core.apply("claude", revision=core.revision)

            self.assertEqual(("overwrite_external_claude",), raised.exception.codes)
            checkpoints.assert_not_called()
            self.assertEqual(external, path.read_text(encoding="utf-8"))

    def test_each_observed_external_write_advances_conflict_generation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            path.write_text('{"model":"baseline"}\n', encoding="utf-8")
            core = CoreStore(domains=[ClaudeSettingsDomain(path)])
            core.dispatch(
                {
                    "domain": "claude",
                    "type": "patch",
                    "payload": {"model": "draft"},
                }
            )

            path.write_text('{"model":"external-one"}\n', encoding="utf-8")
            first = core.snapshot()
            path.write_text('{"model":"external-two"}\n', encoding="utf-8")
            second = core.snapshot()

            self.assertTrue(first["disk"]["claude"]["changed"])
            self.assertEqual(1, first["disk"]["claude"]["generation"])
            self.assertTrue(second["disk"]["claude"]["changed"])
            self.assertEqual(2, second["disk"]["claude"]["generation"])
            self.assertEqual("draft", second["domains"]["claude"]["settings"]["model"])
            self.assertEqual(
                {"changed", "generation", "keep_draft"},
                set(second["disk"]["claude"]),
            )
            self.assertNotIn(str(path), json.dumps(second))

    def test_clean_auto_reload_keeps_generation_and_event_revision_in_sync(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            path.write_text('{"model":"baseline"}\n', encoding="utf-8")
            core = CoreStore(domains=[ClaudeSettingsDomain(path)])
            events: list[dict[str, object]] = []
            unsubscribe = core.subscribe(events.append)
            self.addCleanup(unsubscribe)

            path.write_text('{"model":"external"}\n', encoding="utf-8")
            core._emit()

            self.assertEqual(1, len(events))
            event = events[0]
            snapshot = event["snapshot"]
            self.assertIsInstance(snapshot, dict)
            assert isinstance(snapshot, dict)
            self.assertEqual(event["revision"], snapshot["revision"])
            self.assertEqual(core.revision, snapshot["revision"])
            self.assertEqual(
                {"changed": False, "generation": 1, "keep_draft": False},
                snapshot["disk"]["claude"],
            )
            self.assertEqual("external", snapshot["domains"]["claude"]["settings"]["model"])

            unchanged = core.snapshot()
            self.assertEqual(1, unchanged["disk"]["claude"]["generation"])
            self.assertEqual(
                {"changed", "generation", "keep_draft"},
                set(unchanged["disk"]["claude"]),
            )

    def test_invalid_claude_source_recovers_when_disk_file_becomes_valid(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            path.write_text('{"model":', encoding="utf-8")
            factory = lambda: ClaudeSettingsDomain(path)
            core = CoreStore(domains=[RecoverableDomain("claude", factory)])

            unavailable = core.snapshot()
            self.assertFalse(unavailable["domains"]["claude"]["available"])

            path.write_text('{"model":"recovered"}\n', encoding="utf-8")
            recovered = core.snapshot()

            self.assertEqual("recovered", recovered["domains"]["claude"]["settings"]["model"])
            self.assertEqual(1, recovered["disk"]["claude"]["generation"])
            self.assertFalse(recovered["disk"]["claude"]["changed"])
            self.assertIn('"recovered"', core.trusted_editor_text("claude", "settings", revision=core.revision))

    def test_clean_external_changes_auto_reload_every_editable_domain(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            providers_path = root / "config.yaml"
            providers_path.write_text("model_list: []\n", encoding="utf-8")
            runtime_path = root / "runtime-settings.env"
            runtime_path.write_text("LITELLM_PORT=4100\n", encoding="utf-8")
            webdav_path = root / "webdav.json"
            enabled_path = root / "webdav.enabled"
            core = CoreStore(
                domains=[
                    ProvidersModelsDomain(providers_path),
                    RuntimeSettingsDomain(runtime_path),
                    WebDAVSettingsDomain(webdav_path, enabled_path=enabled_path),
                ]
            )

            providers_path.write_text("model_list: []\nlitellm_settings: {}\n", encoding="utf-8")
            runtime_path.write_text("LITELLM_PORT=4200\n", encoding="utf-8")
            webdav_path.write_text('{"url":"https://example.test/webdav/","remote_name":"config.json"}\n', encoding="utf-8")
            enabled_path.write_text("1\n", encoding="utf-8")
            snapshot = core.snapshot()

            for name in ("providers_models", "runtime", "webdav"):
                self.assertFalse(snapshot["disk"][name]["changed"])
                self.assertEqual(1, snapshot["disk"][name]["generation"])
                self.assertFalse(snapshot["drafts"][name]["dirty"])
            self.assertEqual("4200", snapshot["domains"]["runtime"]["values"]["LITELLM_PORT"])
            self.assertTrue(snapshot["domains"]["webdav"]["enabled"])

    def test_provider_disk_state_reports_a_deleted_source_file_immediately(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text("model_list: []\n", encoding="utf-8")
            domain = ProvidersModelsDomain(path)

            path.unlink()

            state = domain.external_disk_state()
            self.assertTrue(state["changed"])
            self.assertFalse(state["exists"])

    def test_dirty_external_changes_keep_draft_and_require_explicit_overwrite(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runtime_path = root / "runtime-settings.env"
            runtime_path.write_text("LITELLM_PORT=4100\n", encoding="utf-8")
            domain = RuntimeSettingsDomain(runtime_path)
            core = CoreStore(domains=[domain])
            core.dispatch({"domain": "runtime", "type": "set_setting", "payload": {"key": "LITELLM_PORT", "value": "4300"}})
            runtime_path.write_text("LITELLM_PORT=4200\n", encoding="utf-8")

            snapshot = core.snapshot()
            self.assertTrue(snapshot["disk"]["runtime"]["changed"])
            self.assertEqual("4300", snapshot["domains"]["runtime"]["values"]["LITELLM_PORT"])
            with self.assertRaises(ConfirmationNeeded) as raised:
                core.apply("runtime", revision=core.revision)
            self.assertEqual(("overwrite_external_runtime",), raised.exception.codes)

            applied = core.apply(
                "runtime",
                revision=core.revision,
                confirmation=["overwrite_external_runtime"],
            )
            self.assertTrue(applied["applied"])
            self.assertIn("LITELLM_PORT=4300", runtime_path.read_text(encoding="utf-8"))

    def test_a_model_list_plugin_write_belongs_to_the_gesture_that_asked_for_it(self) -> None:
        """Turning the API off runs the plugin's own restore, not a second editor.

        ``disable`` rewrites ~/.claude/settings.json with the picker the plugin
        replaced.  Read as an external edit, the Leave Apply that follows in the
        same gesture raised ``overwrite_external_claude`` (磁盘上的设置已变化) for
        a write nobody else made, and accepting it wrote the window's stale
        picker back over the restore.  The command and the Apply are one
        gesture: the plugin's fields are adopted instead.
        """

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            plugin_root = root / "plugin"
            plugin_root.mkdir()
            plugin_root.joinpath("config.json").write_text(
                json.dumps({"enabled": True, "targets": {"claude": True}}), encoding="utf-8"
            )
            settings_path = root / "settings.json"
            document = {
                "env": {"ANTHROPIC_BASE_URL": "http://127.0.0.1:4100", "ANTHROPIC_AUTH_TOKEN": "sk-local"},
                "enabledPlugins": {"model-list-plugin@model-list-plugin": True},
                "modelPicker": {"replaceBuiltInOptions": True, "options": [{"model": "claude-served[1m]"}]},
                "modelSettings": {"claude-served[1m]": {"autoCompactWindow": 1000000}},
            }
            settings_path.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            runtime = root / "config.yaml"
            runtime.write_text("model_list: []\n", encoding="utf-8")
            store_direct_connection(root, "claudeCode", {"provider": "official", "base_url": ""})
            store_generated_models(root, "claudeCode", ["claude-served"])
            # The plugin's own configuration is a temp one for the whole test:
            # whether it owns the picker decides what the Leave Apply stages.
            with mock.patch.dict(os.environ, {"MODEL_LIST_PLUGIN_DATA": str(plugin_root)}):
                with mock.patch.object(
                    claude_domain._shared_api,
                    "endpoint",
                    return_value=("http://127.0.0.1:4100/v1", "sk-local"),
                ):
                    domain = ClaudeSettingsDomain(settings_path, runtime_config_path=runtime, runtime_root=root)
                    self.assertTrue(domain.plugin_owns_model_list())
                core = CoreStore(domains=[domain])

                def plugin_restores(_host: str, _operation: str) -> dict[str, object]:
                    # The plugin's own disable: its target goes off and the
                    # picker it replaced returns.  Nobody else writes the file.
                    plugin_root.joinpath("config.json").write_text(
                        json.dumps({"enabled": True, "targets": {"claude": False}}), encoding="utf-8"
                    )
                    disk = json.loads(settings_path.read_text(encoding="utf-8"))
                    disk["modelPicker"] = {"replaceBuiltInOptions": True, "options": [{"model": "claude-before[1m]"}]}
                    disk["modelSettings"] = {"claude-before[1m]": {"autoCompactWindow": 500000}}
                    settings_path.write_text(json.dumps(disk, indent=2, sort_keys=True) + "\n", encoding="utf-8")
                    return {"installed": True, "enabled": False}

                with mock.patch.object(model_list_plugin, "manage", side_effect=plugin_restores):
                    core.dispatch({"type": "model_list_plugin", "payload": {"host": "claude", "operation": "disable"}})
                core.dispatch({"domain": "claude", "type": "leave_local_api", "payload": {"client": "claudeCode"}})

                plan = core.commit_plan(["claude"])
                self.assertFalse(plan["disk"]["claude"]["changed"])
                applied = core.apply("claude", revision=plan["revision"])
                self.assertTrue(applied["applied"])
                saved = json.loads(settings_path.read_text(encoding="utf-8"))
                self.assertNotIn("modelPicker", saved)
                self.assertNotIn("ANTHROPIC_BASE_URL", saved["env"])

    def test_a_plugin_command_keeps_the_window_revision_usable(self) -> None:
        """The plugin's restore is this app's write, not an unseen settings edit.

        The off gesture reads the revision, runs the plugin's ``disable``, then
        dispatches the leave with the revision that gesture started from.  When
        the adoption counted as a settings change, Core refused that dispatch
        with ``revision_conflict`` and the pane reported 这次没保存上 while the
        plugin had already restored its list.  Turn the control off ten times
        and the same gesture has to commit every time.
        """

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            plugin_root = root / "plugin"
            plugin_root.mkdir()
            plugin_root.joinpath("config.json").write_text(
                json.dumps({"enabled": True, "targets": {"claude": True}}), encoding="utf-8"
            )
            settings_path = root / "settings.json"
            settings_path.write_text(
                json.dumps({
                    "env": {"ANTHROPIC_BASE_URL": "http://127.0.0.1:4100", "ANTHROPIC_AUTH_TOKEN": "sk-local"},
                    "enabledPlugins": {"model-list-plugin@model-list-plugin": True},
                    "modelPicker": {"replaceBuiltInOptions": True, "options": [{"model": "served-route"}]},
                }, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
            runtime = root / "config.yaml"
            runtime.write_text("model_list: []\n", encoding="utf-8")
            store_direct_connection(root, "claudeCode", {"provider": "official", "base_url": ""})
            with mock.patch.dict(os.environ, {"MODEL_LIST_PLUGIN_DATA": str(plugin_root)}):
                domain = ClaudeSettingsDomain(settings_path, runtime_config_path=runtime, runtime_root=root)
                core = CoreStore(domains=[domain])
                window_revision = core.revision

                def plugin_restores(_host: str, _operation: str) -> dict[str, object]:
                    disk = json.loads(settings_path.read_text(encoding="utf-8"))
                    disk["modelPicker"] = {"replaceBuiltInOptions": True, "options": [{"model": "before-route"}]}
                    settings_path.write_text(json.dumps(disk, indent=2, sort_keys=True) + "\n", encoding="utf-8")
                    return {"installed": True, "enabled": False}

                with mock.patch.object(model_list_plugin, "manage", side_effect=plugin_restores):
                    answer = core.dispatch(
                        {"type": "model_list_plugin", "payload": {"host": "claude", "operation": "disable"}}
                    )

                # The adopted document still reaches windows as a newer answer…
                self.assertGreater(answer["revision"], window_revision)
                self.assertFalse(core.disk_state(["claude"])["disk"]["claude"]["changed"])
                # …while a window at the revision the gesture started from is
                # not told it missed a settings edit it never saw.
                staged = core.dispatch(
                    {"domain": "claude", "type": "leave_local_api", "payload": {"client": "claudeCode"}},
                    expected_revision=window_revision,
                )
                self.assertGreaterEqual(staged["revision"], answer["revision"])

    def test_a_plugin_command_does_not_adopt_an_edit_beside_its_own(self) -> None:
        """Adoption stops at the fields the plugin owns.

        The same command may run against a document somebody else just edited.
        Taking the whole document would hide that edit behind the plugin's
        write, so a change outside the plugin's fields still asks.
        """

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            plugin_root = root / "plugin"
            plugin_root.mkdir()
            plugin_root.joinpath("config.json").write_text(
                json.dumps({"enabled": True, "targets": {"claude": True}}), encoding="utf-8"
            )
            settings_path = root / "settings.json"
            settings_path.write_text(
                json.dumps({"model": "baseline", "theme": "auto"}, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {"MODEL_LIST_PLUGIN_DATA": str(plugin_root)}):
                domain = ClaudeSettingsDomain(settings_path)
                core = CoreStore(domains=[domain])
                core.dispatch({"domain": "claude", "type": "patch", "payload": {"theme": "light"}})

                def plugin_restores_beside_an_edit(_host: str, _operation: str) -> dict[str, object]:
                    disk = json.loads(settings_path.read_text(encoding="utf-8"))
                    disk["modelPicker"] = {"replaceBuiltInOptions": True, "options": [{"model": "claude-before"}]}
                    disk["permissions"] = {"allow": ["Bash"]}
                    settings_path.write_text(json.dumps(disk, indent=2, sort_keys=True) + "\n", encoding="utf-8")
                    return {"installed": True}

                with mock.patch.object(model_list_plugin, "manage", side_effect=plugin_restores_beside_an_edit):
                    core.dispatch({"type": "model_list_plugin", "payload": {"host": "claude", "operation": "sync"}})

                # Neither the plugin's picker nor the other edit was adopted:
                # the draft is still the window's own, and the conflict stands.
                self.assertNotIn("modelPicker", domain._draft)
                self.assertEqual("light", domain._draft["theme"])
                self.assertTrue(core.commit_plan(["claude"])["disk"]["claude"]["changed"])
                with self.assertRaises(ConfirmationNeeded) as raised:
                    core.apply("claude", revision=core.revision)
                self.assertEqual(("overwrite_external_claude",), raised.exception.codes)


if __name__ == "__main__":
    unittest.main()
