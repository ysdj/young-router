"""Focused coverage for the Antigravity external-settings domain."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from young_router import antigravity_addon
from young_router.core import codex_config
from young_router.core.domains.antigravity import AntigravitySettingsDomain, DomainError
from young_router.core.ipc import CoreIPCClient, CoreIPCServer
from young_router.core.protocol import validate_method_result
from young_router.core.service import CoreStore


def _config(root: Path) -> Path:
    path = root / "config.yaml"
    path.write_text(
        """
general_settings:
  master_key: sk-local-test
model_list:
  - model_name: chat-model
    litellm_params:
      model: openai/chat-model
      api_key: upstream
    model_info:
      provider: openai
  - model_name: second-model
    litellm_params:
      model: openai/second-model
      api_key: upstream
    model_info:
      provider: openai
""".lstrip(),
        encoding="utf-8",
    )
    return path


def _domain(root: Path, **kwargs) -> AntigravitySettingsDomain:
    return AntigravitySettingsDomain(
        _config(root),
        settings_path=root / "home" / ".gemini" / "config" / "config.json",
        runtime_root=root / "state",
        **kwargs,
    )


def _set_api(target: AntigravitySettingsDomain | CoreStore, enabled: bool) -> dict:
    action = "antigravity.api.set"
    payload = {"enabled": enabled}
    if isinstance(target, CoreStore):
        return target.dispatch({"type": action, "domain": "antigravity", "payload": payload})
    return target.dispatch(action, payload)


def _listing(*names: str) -> dict:
    return {name: {"id": name, "max_input_tokens": 32768, "supported_efforts": []} for name in names}


class _IsolatedAntigravityTestCase(unittest.TestCase):
    def setUp(self) -> None:
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.object(antigravity_addon, "DEFAULT_DATA_DIR", home / ".gemini" / "antigravity"))
        self.enterContext(mock.patch.object(antigravity_addon, "_profile_path", return_value=home / ".zshrc"))
        self.enterContext(mock.patch.object(antigravity_addon, "launch_agent_path", return_value=home / "agent.plist"))


class AntigravityDomainTests(_IsolatedAntigravityTestCase):
    def test_staged_text_is_written_to_the_client_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            domain = _domain(root)
            domain.dispatch("set_raw", {"document": "config", "text": '{"theme": "dark"}\n'})
            domain.apply()

            path = root / "home" / ".gemini" / "config" / "config.json"
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), {"theme": "dark"})
            self.assertTrue(domain.snapshot()["config_exists"])

            # A fresh domain (a Core restart) reads the same document.
            self.assertEqual(_domain(root).raw_text("config"), '{"theme": "dark"}\n')

    def test_an_untouched_document_is_not_created(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            domain = _domain(root)
            domain.apply()
            self.assertFalse((root / "home" / ".gemini" / "config" / "config.json").exists())

    def test_reset_discards_staged_text(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            domain = _domain(root)
            domain.dispatch("set_raw", {"document": "config", "text": '{"theme": "dark"}\n'})
            domain.dispatch("reset")
            self.assertEqual(domain.raw_text("config"), "")


class GatewayTests(_IsolatedAntigravityTestCase):
    def setUp(self) -> None:
        super().setUp()
        listing = mock.patch.object(codex_config, "local_conversational_model_listing", return_value=None)
        listing.start()
        self.addCleanup(listing.stop)

    def test_use_local_api_writes_the_gateway_document(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            domain = _domain(root)
            with mock.patch.object(antigravity_addon, "env_present", return_value=False):
                _set_api(domain, True)
            self.assertEqual(domain.snapshot()["api_mode"], "gateway")

            path = root / "home" / ".gemini" / "config" / "config.json"
            value = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(
                value["gateway"],
                {
                    "enabled": True,
                    "url": "http://127.0.0.1:12390",
                    "apiKey": "sk-local-test",
                    "wireProtocol": "openai",
                },
            )
            self.assertEqual(
                value["models"]["listSource"],
                "http://127.0.0.1:12390/v1/models?format=antigravity",
            )
            self.assertEqual(value["models"]["defaultModelId"], "chat-model:medium")

            # A fresh domain (a Core restart) reads the same identity.
            self.assertEqual(_domain(root).snapshot()["api_mode"], "gateway")

    def test_leave_restores_a_previous_gateway_and_removes_the_created_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            primary = root / "home" / ".gemini" / "config" / "config.json"
            primary.parent.mkdir(parents=True)
            previous = {
                "theme": "dark",
                "gateway": {
                    "enabled": True,
                    "url": "https://corp.example",
                    "apiKey": "corp-key",
                    "wireProtocol": "genai",
                },
                "models": {"defaultModelId": "corp-model", "list": [{"modelId": "corp-model"}]},
            }
            primary.write_text(json.dumps(previous), encoding="utf-8")

            domain = _domain(root)
            with mock.patch.object(antigravity_addon, "env_present", return_value=False):
                _set_api(domain, True)
                _set_api(domain, False)
            self.assertEqual(json.loads(primary.read_text(encoding="utf-8")), previous)
            self.assertEqual(domain.snapshot()["api_mode"], "off")

    def test_apply_refuses_an_external_change(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            domain = _domain(root)
            primary = root / "home" / ".gemini" / "config" / "config.json"
            primary.parent.mkdir(parents=True)
            primary.write_text("{}\n", encoding="utf-8")
            domain = _domain(root)
            domain.dispatch("set_raw", {"document": "config", "text": '{"theme": "light"}\n'})
            primary.write_text('{"theme": "dark"}\n', encoding="utf-8")
            with self.assertRaises(Exception):
                domain.apply()

    def test_malformed_json_is_refused_before_it_is_written(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            domain = _domain(root)
            domain.dispatch("set_raw", {"document": "config", "text": "{not json"})
            validation = domain.validate()
            self.assertFalse(validation["valid"])
            with self.assertRaises(Exception):
                domain.apply()

    def test_the_core_editor_offers_config_when_the_native_catalog_is_absent(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            domain = _domain(root)
            store = CoreStore(metadata_path=root / "metadata.json", domains=[domain])
            listing = store.client_files()
            validate_method_result("files", listing)
            self.assertEqual(
                {row["document"] for row in listing["files"]},
                {"config"},
            )
            self.assertTrue(all(row["client"] == "antigravity" for row in listing["files"]))
            with self.assertRaises(Exception):
                store.editor_document("antigravity", "legacy")
            editor = store.editor_document("antigravity", "config")
            staged = store.stage_editor_text(
                "antigravity",
                "config",
                '{"theme": "dark"}\n',
                revision=editor["revision"],
            )
            self.assertEqual(staged["baseline"], "")
            store.apply(domains=["antigravity"], revision=staged["revision"])
            self.assertEqual(
                (root / "home" / ".gemini" / "config" / "config.json").read_text(encoding="utf-8"),
                '{"theme": "dark"}\n',
            )


class BridgeTests(_IsolatedAntigravityTestCase):
    def test_native_switch_publishes_every_change_without_a_gateway_draft(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "Antigravity.app"
            data = root / ".gemini" / "antigravity"
            profile = root / ".zshrc"
            listing = {
                f"model-{index}": {
                    "id": f"model-{index}",
                    "max_input_tokens": 100_000,
                    "supported_efforts": ["low", "medium", "high", "xhigh"][:3 + index % 2],
                }
                for index in range(16)
            }

            def runner(_root, _script, args, **_kwargs):
                status = "running" if args[0] in {"start", "status"} else "stopped"
                return mock.Mock(stdout=json.dumps({"status": status}))

            with (
                mock.patch.object(antigravity_addon, "official_app", return_value=source),
                mock.patch.object(antigravity_addon, "staged_root", return_value=root),
                mock.patch.object(antigravity_addon, "available", return_value=True),
                mock.patch.object(antigravity_addon, "DEFAULT_DATA_DIR", data),
                mock.patch.object(antigravity_addon, "_profile_path", return_value=profile),
                mock.patch.object(antigravity_addon, "launch_agent_path", return_value=root / "agent.plist"),
                mock.patch.object(antigravity_addon, "_install_launch_agent"),
                mock.patch.object(antigravity_addon, "_remove_launch_agent"),
                mock.patch.object(antigravity_addon, "_run", side_effect=runner),
                mock.patch.object(codex_config, "local_conversational_model_listing", return_value=listing) as list_models,
            ):
                domain = _domain(root)
                store = CoreStore(metadata_path=root / "metadata.json", domains=[domain])
                cached = store.snapshot()
                self.assertEqual(cached["domains"]["antigravity"]["api_mode"], "off")
                for enabled in (True, False, True):
                    answer = _set_api(store, enabled)
                    state = store.snapshot()
                    self.assertGreater(answer["revision"], cached["revision"])
                    self.assertEqual(state["revision"], answer["revision"])
                    self.assertEqual(state["domains"]["antigravity"]["api_mode"], "native" if enabled else "off")
                    self.assertFalse(state["drafts"]["antigravity"]["dirty"])
                    self.assertFalse(domain.settings_path.exists())
                    self.assertEqual(antigravity_addon.owned_rows(data), 56 if enabled else 0)
                    self.assertEqual(antigravity_addon.ENV_BLOCK_START in profile.read_text(), enabled)
                    cached = state
                self.assertEqual(list_models.call_count, 2)
                self.assertEqual(_domain(root).snapshot()["api_mode"], "native")

    def test_a_small_roster_uses_the_gateway_without_asking(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            listing = {"chat-model": {
                "id": "chat-model",
                "max_input_tokens": 100_000,
                "supported_efforts": ["low", "medium"],
            }}
            with (
                mock.patch.object(codex_config, "local_conversational_model_listing", return_value=listing) as list_models,
                mock.patch.object(antigravity_addon, "env_present", return_value=False),
                mock.patch.object(antigravity_addon, "env_installed", return_value=False),
            ):
                domain = _domain(root)
                store = CoreStore(metadata_path=root / "metadata.json", domains=[domain])
                for enabled in (True, False, True):
                    _set_api(store, enabled)
                    state = store.snapshot()
                    self.assertEqual(state["domains"]["antigravity"]["api_mode"], "gateway" if enabled else "off")
                    self.assertFalse(state["drafts"]["antigravity"]["dirty"])
                    self.assertFalse(state["disk"]["antigravity"]["changed"])
                    self.assertEqual(domain.settings_path.exists(), enabled)
                    if enabled:
                        self.assertEqual(json.loads(domain.settings_path.read_text())["models"]["defaultModelId"], "chat-model:medium")
                self.assertEqual(list_models.call_count, 2)

    def test_off_removes_an_incomplete_install_even_if_the_client_was_uninstalled(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            data = root / "antigravity"
            data.mkdir()
            (data / "native_catalog.on").write_text("1\n")
            with (
                mock.patch.object(antigravity_addon, "official_app", return_value=None),
                mock.patch.object(antigravity_addon, "staged_root", return_value=root),
                mock.patch.object(antigravity_addon, "available", return_value=True),
                mock.patch.object(antigravity_addon, "DEFAULT_DATA_DIR", data),
                mock.patch.object(antigravity_addon, "remove_env") as remove,
            ):
                domain = _domain(root)
                self.assertEqual(domain.snapshot()["api_mode"], "off")
                _set_api(domain, False)
                remove.assert_called_once_with(root, data)

    def test_a_dirty_draft_is_not_discarded_by_the_switch(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with mock.patch.object(codex_config, "local_conversational_model_listing") as list_models:
                domain = _domain(root)
                domain.dispatch("set_raw", {"document": "config", "text": '{"theme": "dark"}\n'})
                with self.assertRaisesRegex(DomainError, "Apply or discard"):
                    _set_api(domain, True)
                list_models.assert_not_called()


class CatalogSyncTests(_IsolatedAntigravityTestCase):
    def test_gateway_repairs_only_a_missing_default_and_keeps_its_mode(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with (
                mock.patch.object(antigravity_addon, "DEFAULT_DATA_DIR", root / "native"),
                mock.patch.object(antigravity_addon, "env_present", return_value=False),
                mock.patch.object(codex_config, "local_conversational_model_listing", return_value=_listing("alpha", "beta")) as live,
            ):
                domain = _domain(root)
                store = CoreStore(domains=[domain])
                self.addCleanup(store.shutdown)
                _set_api(store, True)
                saved = domain.settings_path.read_bytes()
                self.assertEqual("alpha", json.loads(saved)["models"]["defaultModelId"])

                live.return_value = _listing("alpha", *(f"entry-{i:02d}" for i in range(34)))
                store.refresh_client_model_lists(refresh_contexts=False)
                self.assertEqual(saved, domain.settings_path.read_bytes())
                self.assertEqual(35, store.snapshot()["domains"]["antigravity"]["gateway_catalog_overflow"])

                live.return_value = None
                store.refresh_client_model_lists(refresh_contexts=False)
                self.assertEqual(saved, domain.settings_path.read_bytes())

                live.return_value = _listing("beta", "gamma")
                store.refresh_client_model_lists(refresh_contexts=False)
                data = json.loads(domain.settings_path.read_bytes())
                self.assertEqual("beta", data["models"]["defaultModelId"])
                self.assertEqual(json.loads(saved)["gateway"], data["gateway"])
                view = store.snapshot()
                self.assertEqual("gateway", view["domains"]["antigravity"]["api_mode"])
                self.assertEqual(0, view["domains"]["antigravity"]["gateway_catalog_overflow"])
                self.assertFalse(view["drafts"]["antigravity"]["dirty"])

                live.return_value = {}
                store.refresh_client_model_lists(refresh_contexts=False)
                self.assertNotIn("defaultModelId", json.loads(domain.settings_path.read_bytes())["models"])
                self.assertEqual("gateway", domain.snapshot()["api_mode"])

    def test_native_sync_keeps_manual_rows_and_refuses_a_stale_editor(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            data = root / "native"
            data.mkdir()
            (data / "native_catalog.on").touch()
            path = data / antigravity_addon.CONFIG_FILE
            manual = {"name": "models/manual", "provider": "custom", "apiUrl": "http://127.0.0.1/v1"}
            path.write_text(json.dumps({"models": [manual]}))
            with (
                mock.patch.object(antigravity_addon, "DEFAULT_DATA_DIR", data),
                mock.patch.object(antigravity_addon, "_has_env_block", return_value=True),
                mock.patch.object(AntigravitySettingsDomain, "_observe_bridge_service", return_value="running"),
                mock.patch.object(codex_config, "local_conversational_model_listing", return_value=_listing("old")) as live,
            ):
                domain = _domain(root)
                store = CoreStore(domains=[domain])
                self.addCleanup(store.shutdown)
                server = CoreIPCServer(store)
                endpoint = server.start()
                self.addCleanup(server.stop)
                client = CoreIPCClient(endpoint, server.bootstrap_token)
                self.addCleanup(client.close)
                store.refresh_client_model_lists(refresh_contexts=False)
                files = client.call("files", {})["files"]
                self.assertIn("custom_models", {row["document"] for row in files})
                doc = {"domain": "antigravity", "document": "custom_models"}
                editor = client.call("editor", doc)

                live.return_value = {}
                store.refresh_client_model_lists(refresh_contexts=False)
                self.assertEqual([manual], json.loads(path.read_bytes())["models"])
                self.assertEqual("native", domain.snapshot()["api_mode"])
                with self.assertRaisesRegex(Exception, "state changed"):
                    client.call("editor", {"editor_token": editor["editor_token"], "text": editor["text"] + "\n"})

                editor = client.call("editor", doc)
                manual["displayName"] = "Edited by user"
                staged = client.call("editor", {
                    "editor_token": editor["editor_token"], "text": json.dumps({"models": [manual]}),
                })
                live.return_value = _listing("added")
                store.refresh_client_model_lists(refresh_contexts=False)
                self.assertNotIn("displayName", json.loads(path.read_bytes())["models"][0])
                client.call("apply", {"domain": "antigravity", "revision": staged["revision"]})
                store.refresh_client_model_lists(refresh_contexts=False)
                rows = json.loads(path.read_bytes())["models"]
                self.assertEqual(manual, rows[0])
                self.assertEqual(["added"], [row["externalModelName"] for row in rows[1:]])
                timestamp = path.stat().st_mtime_ns
                store.refresh_client_model_lists(refresh_contexts=False)
                self.assertEqual(timestamp, path.stat().st_mtime_ns)


class BridgeSupervisionTests(_IsolatedAntigravityTestCase):
    def _native(self, root: Path) -> Path:
        data = root / "native"
        data.mkdir()
        (data / "native_catalog.on").touch()
        (data / antigravity_addon.CONFIG_FILE).write_text('{"models": []}', encoding="utf-8")
        return data

    def test_a_native_sync_restarts_a_stopped_bridge_and_projects_it(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            data = self._native(root)
            with (
                mock.patch.object(antigravity_addon, "DEFAULT_DATA_DIR", data),
                mock.patch.object(antigravity_addon, "_has_env_block", return_value=True),
                mock.patch.object(antigravity_addon, "official_app", return_value=root / "Antigravity.app"),
                mock.patch.object(antigravity_addon, "staged_root", return_value=root),
                mock.patch.object(antigravity_addon, "available", return_value=True),
                mock.patch.object(
                    antigravity_addon, "ensure_service", return_value={"status": "running", "started": True},
                ) as ensure,
                mock.patch.object(codex_config, "local_conversational_model_listing", return_value=_listing("alpha")),
            ):
                domain = _domain(root)
                store = CoreStore(domains=[domain])
                self.addCleanup(store.shutdown)
                store.refresh_client_model_lists(refresh_contexts=False)
                ensure.assert_called_once_with(root, data)
                state = store.snapshot()["domains"]["antigravity"]
                self.assertEqual("native", state["api_mode"])
                self.assertEqual("running", state["bridge_service"])

                revision = store.snapshot()["revision"]
                store.refresh_client_model_lists(refresh_contexts=False)
                self.assertEqual(revision, store.snapshot()["revision"])
                self.assertEqual(2, ensure.call_count)

    def test_a_failed_restart_is_reported_and_the_rows_are_kept(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            data = self._native(root)
            with (
                mock.patch.object(antigravity_addon, "DEFAULT_DATA_DIR", data),
                mock.patch.object(antigravity_addon, "_has_env_block", return_value=True),
                mock.patch.object(antigravity_addon, "official_app", return_value=root / "Antigravity.app"),
                mock.patch.object(antigravity_addon, "staged_root", return_value=root),
                mock.patch.object(antigravity_addon, "available", return_value=True),
                mock.patch.object(
                    antigravity_addon, "ensure_service", side_effect=antigravity_addon.AddonError("no service"),
                ),
                mock.patch.object(codex_config, "local_conversational_model_listing", return_value=_listing("alpha")),
            ):
                domain = _domain(root)
                store = CoreStore(domains=[domain])
                self.addCleanup(store.shutdown)
                store.refresh_client_model_lists(refresh_contexts=False)
                self.assertEqual("stopped", store.snapshot()["domains"]["antigravity"]["bridge_service"])
                rows = json.loads((data / antigravity_addon.CONFIG_FILE).read_text(encoding="utf-8"))["models"]
                self.assertEqual(["alpha"], [row["externalModelName"] for row in rows])

    def test_a_missing_client_is_not_reported_as_a_stopped_service(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            data = self._native(root)
            with (
                mock.patch.object(antigravity_addon, "DEFAULT_DATA_DIR", data),
                mock.patch.object(antigravity_addon, "_has_env_block", return_value=True),
                mock.patch.object(antigravity_addon, "official_app", return_value=None),
                mock.patch.object(antigravity_addon, "ensure_service") as ensure,
                mock.patch.object(codex_config, "local_conversational_model_listing", return_value=_listing("alpha")),
            ):
                domain = _domain(root)
                domain.refresh_model_list()
                ensure.assert_not_called()
                self.assertEqual("unknown", domain.snapshot()["bridge_service"])


if __name__ == "__main__":
    unittest.main()
