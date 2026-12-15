from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import hashlib
import json
import os
import tempfile
import textwrap
import threading
import time
import unittest
from unittest import mock

from young_router.core.domains.codex import CodexSettingsDomain
from young_router.core.domains.providers_models import ProvidersModelsDomain
from young_router.core.domains.runtime import RuntimeSettingsDomain
from young_router.core.operations import CoreServiceController
from young_router.core.persistence import atomic_write_json
from young_router.core.service import CoreStore, MemoryDomain


class RollbackWriteTests(unittest.TestCase):
    def test_a_rollback_that_changes_nothing_leaves_the_file_alone(self) -> None:
        """The mtime is the document's identity to everything watching it.

        Measured on lv: a WebDAV sync that stopped on a conflict rolled every
        checkpoint back -- rewriting `config.yaml` with the same bytes -- and
        the client-model loop read the new mtime as an edit, so the proxy took a
        rolling reload every two minutes for eleven hours.
        """

        from young_router.core.service import _checkpoint_files, _restore_files

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text("providers: {}\n", encoding="utf-8")
            before = path.stat().st_mtime_ns
            _restore_files(_checkpoint_files([path]))
            self.assertEqual(before, path.stat().st_mtime_ns)

            # A file that really moved is still restored from the checkpoint
            # taken before it moved.
            checkpoints = _checkpoint_files([path])
            path.write_text("providers: {sisct2: {}}\n", encoding="utf-8")
            _restore_files(checkpoints)
            self.assertEqual("providers: {}\n", path.read_text(encoding="utf-8"))


class CoreServiceReloadTests(unittest.TestCase):
    def test_provider_delete_commits_while_client_catalog_is_waiting(self) -> None:
        with tempfile.TemporaryDirectory() as directory, ThreadPoolExecutor(2) as pool:
            config = Path(directory) / "config.yaml"
            config.write_text(textwrap.dedent("""\
                providers:
                  primary:
                    api_base: https://example.test/v1
                    api_keys:
                      - name: default
                        value: fixture-key
                model_list:
                  - model_name: public-chat
                    litellm_params: {model: openai/upstream, api_key: fixture-key}
                    model_info: {id: deadbeef, provider: primary}
                """), encoding="utf-8")
            entered, release = threading.Event(), threading.Event()

            class SlowCatalog(MemoryDomain):
                def refresh_model_catalog(self) -> None:
                    entered.set()
                    release.wait(5)

            core = CoreStore(domains=[ProvidersModelsDomain(config), SlowCatalog("codex", {})])
            core.snapshot()
            original_bytes = config.read_bytes()
            original_mtime = config.stat().st_mtime_ns

            def delete_provider() -> dict:
                return core.dispatch({"domain": "providers_models", "type": "provider.delete", "payload": {"provider_id": "primary"}})

            refreshing = pool.submit(core.refresh_client_model_lists, refresh_contexts=False, include_claude=False)
            try:
                self.assertTrue(entered.wait(2))
                result = pool.submit(delete_provider).result(2)
                self.assertTrue(result["action_summary"]["applied"])
                self.assertNotEqual(original_bytes, config.read_bytes())
                self.assertGreater(config.stat().st_mtime_ns, original_mtime)
                self.assertIn("model_list: []", config.read_text(encoding="utf-8"))
                disk_domain = ProvidersModelsDomain(config)
                self.assertEqual([], disk_domain.snapshot()["providers"])
                self.assertFalse(refreshing.done())
            finally:
                release.set()
            self.assertEqual("succeeded", refreshing.result(2)[0])
            self.assertEqual([], core.snapshot()["domains"]["providers_models"]["providers"])

    def test_provider_delete_only_reloads_when_the_served_configuration_changes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / ".litellm-runtime" / "config.yaml"
            config.parent.mkdir()
            config.write_text(textwrap.dedent("""\
                providers:
                  zz-parked: {api_base: 'https://example.test/v1', enabled: false}
                  zz-serving:
                    api_base: https://active.example.test/v1
                    api_keys: [{name: default, value: fixture-key}]
                model_list:
                  - model_name: public-chat
                    litellm_params: {model: openai/upstream, api_key: fixture-key}
                    model_info: {id: deadbeef, provider: zz-serving}
                """), encoding="utf-8")
            with mock.patch.dict(os.environ, {
                "LITELLM_CONFIG_FILE": str(config),
                "LITELLM_RUNTIME_CONFIG": str(config),
                "YOUNG_ROUTER_HOST_PROFILE": "",
            }):
                controller = CoreServiceController(root)
            # Use the real controller and the desktop's single config file.
            # Save with the editor first so the starting document is normalised.
            providers = ProvidersModelsDomain(config)
            providers.apply()
            reloads: list[str] = []
            core = CoreStore(
                domains=[providers],
                service_handlers={
                    "status": lambda _operation: {"state": "running"},
                    "reload": lambda operation: (reloads.append(operation), {"state": "running"})[1],
                    "runtime_fingerprint": controller.runtime_fingerprint,
                    "stage_runtime_config": controller.stage_runtime_config,
                },
            )
            core.snapshot()
            with mock.patch.dict(os.environ, {"YOUNG_ROUTER_HOST_PROFILE": ""}):
                for name, expected in (("zz-parked", []), ("zz-serving", ["reload"])):
                    with self.subTest(name=name):
                        deleted = core.dispatch({
                            "domain": "providers_models",
                            "type": "provider.delete",
                            "payload": {"provider_id": name},
                        })
                        self.assertTrue(deleted["action_summary"]["applied"])
                        self.assertNotIn(name, config.read_text(encoding="utf-8"))
                        self.assertTrue(core.wait_for_service_reload(1.0))
                        self.assertEqual(expected, reloads)

    def test_provider_apply_reloads_service_after_source_config_commit(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            config_path = Path(directory) / "config.yaml"
            config_path.write_text(
                "providers:\n"
                "  primary:\n"
                "    api_base: https://example.test/v1\n"
                "    api_keys:\n"
                "      - name: default\n"
                "        value: replace-me\n"
                "model_list:\n"
                "  - model_name: public-chat\n"
                "    litellm_params:\n"
                "      model: openai/old-chat\n"
                "      api_base: https://example.test/v1\n"
                "      api_key: replace-me\n"
                "    model_info:\n"
                "      id: deadbeef\n"
                "      provider: primary\n"
                "      upstream_url_surface: openai/responses\n"
                "litellm_settings:\n"
                "  public_model_groups: [public-chat]\n",
                encoding="utf-8",
            )
            provider_domain = ProvidersModelsDomain(config_path)
            reload_calls: list[str] = []

            def reload_service(operation: str) -> dict[str, str]:
                reload_calls.append(operation)
                return {"state": "running"}

            core = CoreStore(
                domains=[provider_domain],
                service_handlers={
                    "status": lambda _operation: {"state": "running"},
                    "reload": reload_service,
                },
            )
            core.snapshot()
            staged = core.dispatch(
                {
                    "domain": "providers_models",
                    "type": "model.patch",
                    "payload": {
                        "provider_id": "primary",
                        "model_id": "deadbeef",
                        "changes": {"upstream_model": "openai/new-chat"},
                    },
                },
                expected_revision=core.revision,
            )

            result = core.apply("providers_models", revision=staged["revision"])

            self.assertTrue(result["applied"])
            # The proxy restart runs in the background; wait for it before
            # observing the controller calls it made.
            self.assertTrue(core.wait_for_service_reload(5.0))
            self.assertEqual(["reload"], reload_calls)
            self.assertIn("model: openai/new-chat", config_path.read_text(encoding="utf-8"))

    def test_provider_apply_regenerates_the_claude_code_model_list(self) -> None:
        """A route change reaches Claude Code's picker through the reload.

        Adding or renaming a model is an Apply, and an Apply reloads the proxy.
        The reload regenerates the one Claude list this app still writes --
        Claude Code's picker -- so a route the operator just changed is in the
        client without anybody reopening the pane.  Claude Desktop discovers
        ``/v1/models`` instead and needs no file rewritten.
        """

        with tempfile.TemporaryDirectory() as directory:
            config_path = Path(directory) / "config.yaml"
            config_path.write_text(
                "providers:\n"
                "  primary:\n"
                "    api_base: https://example.test/v1\n"
                "    api_keys:\n"
                "      - name: default\n"
                "        value: replace-me\n"
                "model_list:\n"
                "  - model_name: public-chat\n"
                "    litellm_params:\n"
                "      model: openai/old-chat\n"
                "      api_base: https://example.test/v1\n"
                "      api_key: replace-me\n"
                "    model_info:\n"
                "      id: deadbeef\n"
                "      provider: primary\n"
                "      upstream_url_surface: openai/responses\n",
                encoding="utf-8",
            )

            refreshed: list[int] = []

            class ClaudeProbe:
                name = "claude"

                def refresh_model_lists(self) -> bool:
                    refreshed.append(1)
                    return True

                def snapshot(self) -> dict[str, object]:
                    return {"domain": "claude"}

                def dispatch(self, action: str, payload: object | None = None) -> dict[str, object]:
                    return self.snapshot()

                def draft_state(self) -> object:
                    return {}

                def validate(self, payload: object | None = None) -> dict[str, object]:
                    return {"valid": True, "errors": []}

            core = CoreStore(
                domains=[ProvidersModelsDomain(config_path), ClaudeProbe()],
                service_handlers={
                    "status": lambda _operation: {"state": "running"},
                    "reload": lambda _operation: {"state": "running"},
                },
            )
            core.snapshot()
            staged = core.dispatch(
                {
                    "domain": "providers_models",
                    "type": "model.patch",
                    "payload": {
                        "provider_id": "primary",
                        "model_id": "deadbeef",
                        "changes": {"upstream_model": "openai/new-chat"},
                    },
                },
                expected_revision=core.revision,
            )
            result = core.apply("providers_models", revision=staged["revision"])

            self.assertTrue(result["applied"])
            self.assertTrue(core.wait_for_service_reload(5.0))
            self.assertTrue(refreshed, "a reload must regenerate the Claude model lists")

    def test_provider_apply_does_not_start_a_stopped_service(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            config_path = Path(directory) / "config.yaml"
            config_path.write_text(
                "providers:\n"
                "  primary:\n"
                "    api_base: https://example.test/v1\n"
                "    api_keys:\n"
                "      - name: default\n"
                "        value: replace-me\n"
                "model_list:\n"
                "  - model_name: public-chat\n"
                "    litellm_params:\n"
                "      model: openai/old-chat\n"
                "      api_base: https://example.test/v1\n"
                "      api_key: replace-me\n"
                "    model_info:\n"
                "      id: deadbeef\n"
                "      provider: primary\n"
                "      upstream_url_surface: openai/responses\n"
                "litellm_settings:\n"
                "  public_model_groups: [public-chat]\n",
                encoding="utf-8",
            )
            reload_calls: list[str] = []

            def reload_service(operation: str) -> dict[str, str]:
                reload_calls.append(operation)
                return {"state": "running"}

            core = CoreStore(
                domains=[ProvidersModelsDomain(config_path)],
                service_handlers={
                    "status": lambda _operation: {"state": "stopped"},
                    "reload": reload_service,
                },
            )
            core.snapshot()
            staged = core.dispatch(
                {
                    "domain": "providers_models",
                    "type": "model.patch",
                    "payload": {
                        "provider_id": "primary",
                        "model_id": "deadbeef",
                        "changes": {"upstream_model": "openai/new-chat"},
                    },
                },
                expected_revision=core.revision,
            )

            result = core.apply("providers_models", revision=staged["revision"])

            self.assertTrue(result["applied"])
            self.assertEqual([], reload_calls)

    def test_provider_apply_refreshes_enabled_codex_catalog(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config_path = root / "config.yaml"
            config_path.write_text(
                textwrap.dedent(
                    """
                    providers:
                      primary:
                        api_base: https://example.test/v1
                        api_keys:
                          - name: default
                            value: replace-me
                    model_list:
                      - model_name: public-a
                        litellm_params:
                          model: openai/upstream-a
                          api_base: https://example.test/v1
                          api_key: replace-me
                        model_info:
                          id: deadbeef
                          provider: primary
                          upstream_url_surface: openai/responses
                    litellm_settings:
                      public_model_groups: [public-a]
                    general_settings:
                      master_key: sk-synthetic-master
                    """
                ).lstrip(),
                encoding="utf-8",
            )
            codex_home = root / "codex"
            codex_home.mkdir()
            (codex_home / "config.toml").write_text('model = "public-a"\n', encoding="utf-8")
            (codex_home / "auth.json").write_text("{}\n", encoding="utf-8")
            live_models = {"names": ["public-a"]}

            def exposed_models(_api_key: str, _config_path=None) -> tuple[list[str], bool]:
                return list(live_models["names"]), True

            def reload_service(operation: str) -> dict[str, str]:
                self.assertEqual("reload", operation)
                live_models["names"] = ["public-b"]
                return {"state": "running"}

            def status_service(operation: str) -> dict[str, str]:
                self.assertEqual("status", operation)
                return {"state": "running"}

            with mock.patch(
                "young_router.core.codex_config.local_exposed_models",
                side_effect=exposed_models,
            ), mock.patch(
                "young_router.core.model_catalog.load_native_catalog",
                return_value=[],
            ):
                providers = ProvidersModelsDomain(config_path)
                codex = CodexSettingsDomain(config_path, codex_home=codex_home)
                core = CoreStore(
                    domains=[providers, codex],
                    service_handlers={"status": status_service, "reload": reload_service},
                )
                core.snapshot()
                enabled = core.dispatch(
                    {
                        "domain": "codex",
                        "type": "codex.model_catalog.set",
                        "payload": {"enabled": True},
                    },
                    expected_revision=core.revision,
                )
                staged = core.dispatch(
                    {
                        "domain": "providers_models",
                        "type": "model.patch",
                        "payload": {
                            "provider_id": "primary",
                            "model_id": "deadbeef",
                            "changes": {"name": "public-b"},
                        },
                    },
                    expected_revision=enabled["revision"],
                )

                result = core.apply("providers_models", revision=staged["revision"])
                self.assertTrue(core.wait_for_service_reload(5.0))
                # Endpoint-backed repairs require two fresh observations so a
                # transient post-reload worker view cannot rewrite the client's
                # model list. The reload's forced refresh is the first; the
                # client-list worker supplies the next observation.
                core.refresh_client_model_lists(refresh_contexts=False, include_claude=False)
                catalog_state = core.snapshot()["domains"]["codex"]["model_catalog"]

            catalog = json.loads(
                (codex_home / "model-catalog.json").read_text(encoding="utf-8")
            )
            self.assertTrue(result["applied"])
            self.assertEqual(["public-b"], [model["slug"] for model in catalog["models"]])
            self.assertEqual(["public-b"], catalog_state["public_models"])


    def test_proxy_restart_moves_a_codex_client_that_uses_this_apps_proxy(self) -> None:
        """A client on the proxy follows the endpoint the restart adopts."""

        with tempfile.TemporaryDirectory() as directory:
            from young_router.core.domains import _shared

            root = Path(directory)
            config_path = root / "config.yaml"
            config_path.write_text(
                "providers:\n"
                "  primary:\n"
                "    api_base: https://example.test/v1\n"
                "    api_keys:\n"
                "      - name: default\n"
                "        value: replace-me\n"
                "model_list:\n"
                "  - model_name: public-chat\n"
                "    litellm_params:\n"
                "      model: openai/old-chat\n"
                "      api_base: https://example.test/v1\n"
                "      api_key: replace-me\n"
                "    model_info:\n"
                "      id: deadbeef\n"
                "      provider: primary\n"
                "      upstream_url_surface: openai/responses\n"
                "litellm_settings:\n"
                "  public_model_groups: [public-chat]\n",
                encoding="utf-8",
            )
            codex_home = root / "codex"
            codex_home.mkdir()
            (codex_home / "config.toml").write_text(
                'model = "public-chat"\n'
                'model_provider = "relay"\n'
                '\n'
                '[model_providers.relay]\n'
                'name = "relay"\n'
                'base_url = "http://127.0.0.1:19999/v1"\n'
                'wire_api = "responses"\n'
                'requires_openai_auth = true\n',
                encoding="utf-8",
            )
            (codex_home / "auth.json").write_text('{"OPENAI_API_KEY": "retired-key"}\n', encoding="utf-8")

            def reload_service(_operation: str) -> dict[str, str]:
                return {"state": "running"}

            def status_service(_operation: str) -> dict[str, str]:
                return {"state": "running"}

            # The app is running on the endpoint the client already uses; the
            # restart below moves the proxy to another one.
            with mock.patch.object(
                _shared, "local_proxy_endpoint", return_value=("http://127.0.0.1:19999/v1", "retired-key")
            ):
                providers = ProvidersModelsDomain(config_path)
                codex = CodexSettingsDomain(config_path, codex_home=codex_home)
            with mock.patch.object(
                _shared, "local_proxy_endpoint", return_value=("http://127.0.0.1:20001/v1", "sk-second")
            ):
                core = CoreStore(
                    domains=[providers, codex],
                    service_handlers={"status": status_service, "reload": reload_service},
                )
                core.snapshot()
                staged = core.dispatch(
                    {
                        "domain": "providers_models",
                        "type": "model.patch",
                        "payload": {
                            "provider_id": "primary",
                            "model_id": "deadbeef",
                            "changes": {"upstream_model": "openai/new-chat"},
                        },
                    },
                    expected_revision=core.revision,
                )

                result = core.apply("providers_models", revision=staged["revision"])
                self.assertTrue(core.wait_for_service_reload(5.0))
                snapshot = core.snapshot()

            config_text = (codex_home / "config.toml").read_text(encoding="utf-8")
            auth_text = (codex_home / "auth.json").read_text(encoding="utf-8")
            self.assertTrue(result["applied"])
            self.assertIn("http://127.0.0.1:20001/v1", config_text)
            self.assertNotIn("19999", config_text)
            # The rewrite stays under the provider the client already named.
            self.assertIn('model_provider = "relay"', config_text)
            self.assertNotIn("[model_providers.custom]", config_text)
            self.assertIn("sk-second", auth_text)
            self.assertNotIn("retired-key", auth_text)
            # The write is part of the applied state: the pane must not show a
            # pending change for a file the user never edited.
            self.assertFalse(snapshot["drafts"]["codex"]["dirty"])
            self.assertTrue(snapshot["domains"]["codex"]["uses_local_api"])

    def test_a_start_that_is_already_serving_stops_saying_starting(self) -> None:
        """A start has no earlier proxy, so its own running answer is the truth.

        A start's dispatch keeps the store busy until its follow-up work (the
        Codex endpoint rewrite, under the same lock) returns, and a window asks
        for snapshots the whole time.  While that count is held the projection
        deliberately keeps a planned *replacement*'s announcement standing; a
        start has no earlier proxy a running reading could be hiding, so the
        same rule left a proxy that already answered ``/health/liveliness``
        described as 启动中, with no pid, for as long as the follow-up ran --
        and a window whose re-read outlived the host's request budget had the
        Core replaced under it.  The start's own running answer is projected;
        a failing or foreign reading still leaves the announcement standing.
        """

        started = threading.Event()
        release = threading.Event()
        readings = {"state": "stopped"}

        def start_service(_operation: str) -> dict[str, object]:
            started.set()
            self.assertTrue(release.wait(5.0))
            readings["state"] = "running"
            return {"state": "running", "pid": 4242, "port": 49173}

        core = CoreStore(
            domains=[ProvidersModelsDomain(Path(tempfile.mkdtemp()) / "config.yaml")],
            service_handlers={
                "start": start_service,
                "status": lambda _operation: dict(readings, pid=4242, port=49173),
            },
        )
        worker = threading.Thread(
            target=lambda: core.dispatch({"type": "service.start"}),
            daemon=True,
        )
        worker.start()
        self.assertTrue(started.wait(5.0))

        # The child is not up yet: the announcement stays exactly as published.
        self.assertEqual("stopped", readings["state"])
        self.assertEqual("starting", core.snapshot()["service"]["state"])

        # It came up, and the start is still finishing its own work.
        readings["state"] = "running"
        serving = core.snapshot()["service"]
        self.assertEqual("running", serving["state"])
        self.assertEqual(4242, serving["pid"])
        self.assertEqual(49173, serving["port"])

        release.set()
        worker.join(5.0)
        self.assertFalse(worker.is_alive())
        self.assertEqual("running", core.snapshot()["service"]["state"])

    def test_a_planned_restart_keeps_the_rest_of_the_service_record(self) -> None:
        """A replacement is a claim about the process, not about the record.

        Both transition paths announce the proxy leaving its state.  The menu
        path edited the record in place while the Apply path rebuilt it from a
        bare ``{"state": "starting"}``, so an ordinary settings edit — 跟随倍率,
        a rename, a new model — wiped the port, the recovery summary and the
        WebDAV result for the whole replacement.  The 常规 pane draws those
        rows, and the port is what tells the user which endpoint their clients
        are talking to.
        """

        with tempfile.TemporaryDirectory() as directory:
            config_path = Path(directory) / "config.yaml"
            config_path.write_text(
                "providers:\n"
                "  primary:\n"
                "    api_base: https://example.test/v1\n"
                "    api_keys:\n"
                "      - name: default\n"
                "        value: replace-me\n"
                "model_list:\n"
                "  - model_name: public-chat\n"
                "    litellm_params:\n"
                "      model: openai/old-chat\n"
                "      api_base: https://example.test/v1\n"
                "      api_key: replace-me\n"
                "    model_info:\n"
                "      id: deadbeef\n"
                "      provider: primary\n"
                "      upstream_url_surface: openai/responses\n"
                "litellm_settings:\n"
                "  public_model_groups: [public-chat]\n",
                encoding="utf-8",
            )
            restart_started = threading.Event()
            restart_release = threading.Event()

            def status_service(_operation: str) -> dict[str, object]:
                return {
                    "state": "running",
                    "pid": 4242,
                    "port": 49173,
                    "auto_start_state": "enabled",
                    "route_recovery": {"recovering": 2, "cooldown": 1},
                    "webdav": {"enabled": True, "ok": True},
                }

            def reload_service(_operation: str) -> dict[str, object]:
                restart_started.set()
                self.assertTrue(restart_release.wait(5.0))
                return status_service("status")

            core = CoreStore(
                domains=[ProvidersModelsDomain(config_path)],
                service_handlers={"status": status_service, "reload": reload_service},
            )
            core.snapshot()
            staged = core.dispatch(
                {
                    "domain": "providers_models",
                    "type": "model.patch",
                    "payload": {
                        "provider_id": "primary",
                        "model_id": "deadbeef",
                        "changes": {"upstream_model": "openai/new-chat"},
                    },
                },
                expected_revision=core.revision,
            )

            core.apply("providers_models", revision=staged["revision"])
            self.assertTrue(restart_started.wait(5.0))
            transitional = core.snapshot()["service"]
            self.assertEqual("starting", transitional["state"])
            # The rows a restart does not touch survive the announcement.
            self.assertEqual(49173, transitional["port"])
            self.assertEqual(4242, transitional["pid"])
            self.assertEqual({"recovering": 2, "cooldown": 1}, transitional["route_recovery"])
            self.assertEqual({"enabled": True, "ok": True}, transitional["webdav"])

            restart_release.set()
            self.assertTrue(core.wait_for_service_reload(5.0))
            self.assertEqual("running", core.snapshot()["service"]["state"])

    def test_provider_apply_returns_before_the_background_restart_finishes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            config_path = Path(directory) / "config.yaml"
            config_path.write_text(
                "providers:\n"
                "  primary:\n"
                "    api_base: https://example.test/v1\n"
                "    api_keys:\n"
                "      - name: default\n"
                "        value: replace-me\n"
                "model_list:\n"
                "  - model_name: public-chat\n"
                "    litellm_params:\n"
                "      model: openai/old-chat\n"
                "      api_base: https://example.test/v1\n"
                "      api_key: replace-me\n"
                "    model_info:\n"
                "      id: deadbeef\n"
                "      provider: primary\n"
                "      upstream_url_surface: openai/responses\n"
                "litellm_settings:\n"
                "  public_model_groups: [public-chat]\n",
                encoding="utf-8",
            )
            restart_started = threading.Event()
            restart_release = threading.Event()
            reload_calls: list[str] = []

            def reload_service(operation: str) -> dict[str, str]:
                reload_calls.append(operation)
                restart_started.set()
                self.assertTrue(restart_release.wait(5.0))
                return {"state": "running"}

            core = CoreStore(
                domains=[ProvidersModelsDomain(config_path)],
                service_handlers={
                    "status": lambda _operation: {"state": "running"},
                    "reload": reload_service,
                },
            )
            core.snapshot()
            staged = core.dispatch(
                {
                    "domain": "providers_models",
                    "type": "model.patch",
                    "payload": {
                        "provider_id": "primary",
                        "model_id": "deadbeef",
                        "changes": {"upstream_model": "openai/new-chat"},
                    },
                },
                expected_revision=core.revision,
            )

            started = time.monotonic()
            result = core.apply("providers_models", revision=staged["revision"])
            elapsed = time.monotonic() - started

            self.assertTrue(result["applied"])
            # A committed edit must not wait for the seconds-long restart.
            self.assertLess(elapsed, 2.0)
            self.assertTrue(restart_started.wait(5.0))
            # While the planned restart runs, snapshots keep the transitional
            # state instead of a cached controller status.
            self.assertEqual("starting", core.snapshot()["service"]["state"])
            restart_release.set()
            self.assertTrue(core.wait_for_service_reload(5.0))
            self.assertEqual("running", core.snapshot()["service"]["state"])
            self.assertEqual(["reload"], reload_calls)

    def test_provider_apply_coalesces_a_burst_of_edits_into_one_restart(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            config_path = Path(directory) / "config.yaml"
            config_path.write_text(
                "providers:\n"
                "  primary:\n"
                "    api_base: https://example.test/v1\n"
                "    api_keys:\n"
                "      - name: default\n"
                "        value: replace-me\n"
                "model_list:\n"
                "  - model_name: public-chat\n"
                "    litellm_params:\n"
                "      model: openai/old-chat\n"
                "      api_base: https://example.test/v1\n"
                "      api_key: replace-me\n"
                "    model_info:\n"
                "      id: deadbeef\n"
                "      provider: primary\n"
                "      upstream_url_surface: openai/responses\n"
                "litellm_settings:\n"
                "  public_model_groups: [public-chat]\n",
                encoding="utf-8",
            )
            restart_started = threading.Event()
            restart_release = threading.Event()
            reload_calls: list[str] = []

            def reload_service(operation: str) -> dict[str, str]:
                reload_calls.append(operation)
                if len(reload_calls) == 1:
                    restart_started.set()
                    self.assertTrue(restart_release.wait(5.0))
                return {"state": "running"}

            core = CoreStore(
                domains=[ProvidersModelsDomain(config_path)],
                service_handlers={
                    "status": lambda _operation: {"state": "running"},
                    "reload": reload_service,
                },
            )
            core.snapshot()

            def stage(name: str) -> int:
                staged = core.dispatch(
                    {
                        "domain": "providers_models",
                        "type": "model.patch",
                        "payload": {
                            "provider_id": "primary",
                            "model_id": "deadbeef",
                            "changes": {"name": name},
                        },
                    },
                    expected_revision=core.revision,
                )
                return staged["revision"]

            core.apply("providers_models", revision=stage("public-first"))
            self.assertTrue(restart_started.wait(5.0))
            # Two more edits land while the first restart is in flight; both
            # answer immediately and fold into one follow-up restart.
            core.apply("providers_models", revision=stage("public-second"))
            core.apply("providers_models", revision=stage("public-third"))
            restart_release.set()
            self.assertTrue(core.wait_for_service_reload(5.0))
            self.assertEqual(["reload", "reload"], reload_calls)
            self.assertIn("public-third", config_path.read_text(encoding="utf-8"))

    def test_a_parked_row_does_not_replace_the_proxy(self) -> None:
        """Only a commit the proxy can see replaces it.

        A providers Apply rewrites config.yaml whether or not the edit reaches
        the runtime list.  A parked row — and the credential materialization that
        writes a relay slot's value — changes the editor document while leaving
        the document the proxy loads byte-identical, yet each still replaced the
        managed proxy.  That is a full drain, minutes on a machine with long
        turns in flight, and every window reads 启动中 for a reload that could
        not change anything.
        """

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config_path = root / "config.yaml"
            config_path.write_text(
                "providers:\n"
                "  primary:\n"
                "    api_base: https://example.test/v1\n"
                "    api_keys:\n"
                "      - name: default\n"
                "        value: replace-me\n"
                "    x-young-router-relay-keys: {version: 1, slots: [{id: provider-slot-k, api_key_name: default, source: {kind: independent}}]}\n"
                "model_list:\n"
                "  - model_name: public-chat\n"
                "    litellm_params:\n"
                "      model: openai/old-chat\n"
                "      api_base: https://example.test/v1\n"
                "      api_key: replace-me\n"
                "      order: 0\n"
                "    model_info:\n"
                "      id: deadbeef\n"
                "      provider: primary\n"
                "      api_key_name: default\n"
                "      x-young-router-provider-key-id: provider-slot-k\n"
                "      x-young-router-model-enabled: true\n"
                "      upstream_url_surface: openai/responses\n"
                "litellm_settings:\n"
                "  public_model_groups: [public-chat]\n",
                encoding="utf-8",
            )
            reload_calls: list[str] = []
            # The real controller stages the runtime document the proxy loads and
            # answers its digest; the fixture mirrors that seam exactly.
            runtime_config = root / ".litellm-runtime" / "config.yaml"

            def stage_runtime_config(_operation: object = None) -> dict[str, object]:
                runtime_config.parent.mkdir(parents=True, exist_ok=True)
                runtime_config.write_bytes(config_path.read_bytes())
                return {"fingerprint": hashlib.sha256(runtime_config.read_bytes()).hexdigest()}

            core = CoreStore(
                domains=[ProvidersModelsDomain(config_path)],
                service_handlers={
                    "status": lambda _operation: {"state": "running"},
                    "reload": lambda _operation: (reload_calls.append("reload"), {"state": "running"})[1],
                    "stage_runtime_config": stage_runtime_config,
                    "runtime_fingerprint": lambda _operation=None: (
                        hashlib.sha256(runtime_config.read_bytes()).hexdigest()
                        if runtime_config.exists()
                        else None
                    ),
                },
            )
            core.snapshot()
            # The running proxy already holds this document.
            stage_runtime_config()

            def stage(name: str, enabled: bool) -> None:
                core.dispatch(
                    {
                        "domain": "providers_models",
                        "type": "model.add",
                        "payload": {
                            "provider_id": "primary",
                            "model": {
                                "name": name,
                                "upstream_model": name,
                                "enabled": enabled,
                                "order": 0,
                                "api_key_name": "default",
                                "provider_key_id": "provider-slot-k",
                            },
                        },
                    },
                    expected_revision=core.revision,
                )

            # A live row reaches the runtime list, so the proxy must be replaced.
            stage("live-chat", True)
            core.apply("providers_models", revision=core.revision)
            self.assertTrue(core.wait_for_service_reload(5.0))
            self.assertEqual(["reload"], reload_calls)

            # A parked row does not: the runtime document is byte-identical.
            stage("parked-chat", False)
            core.apply("providers_models", revision=core.revision)
            self.assertTrue(core.wait_for_service_reload(5.0))
            self.assertEqual(["reload"], reload_calls)
            self.assertNotIn("parked-chat", runtime_config.read_text(encoding="utf-8"))

    def test_a_runtime_apply_replaces_the_process_the_live_environment_cannot_change(self) -> None:
        """A runtime setting arrives as an environment variable.

        The rolling reload keeps the running master, and a process can never
        acquire a variable it did not start with -- verified against a real
        uvicorn master, where a worker forked after the signal still read the
        original value.  So a runtime commit must ask for a full replacement
        while a document commit keeps the non-interrupting reload.
        """

        reload_calls: list[str] = []

        def reload_service(operation: str) -> dict[str, str]:
            reload_calls.append(operation)
            return {"state": "running"}

        core = CoreStore(
            domains=[],
            service_handlers={
                "status": lambda _operation: {"state": "running"},
                "reload": reload_service,
            },
        )
        core.snapshot()

        core._schedule_service_reload_after_apply(replace_process=True)
        self.assertTrue(core.wait_for_service_reload(5.0))
        self.assertEqual(["restart"], reload_calls)

        core._schedule_service_reload_after_apply()
        self.assertTrue(core.wait_for_service_reload(5.0))
        self.assertEqual(["restart", "reload"], reload_calls)

    def test_a_runtime_change_keeps_its_replacement_when_providers_apply_with_it(self) -> None:
        """One Apply can carry both domains; the environment change is still one.

        The providers branch decides by the runtime document's digest, which an
        environment setting never moves.  A runtime change committed together
        with a provider edit therefore got a rolling reload -- or, when the
        provider edit left the served document as it was, no restart at all --
        and the proxy went on serving the environment the pane said was
        replaced.
        """

        scheduled: list[bool] = []
        for applied, expected in (
            (("providers_models", "runtime"), [True]),
            (("runtime", "providers_models"), [True]),
            (("runtime",), [True]),
            (("relay_accounts",), []),
            (("codex", "claude"), []),
            # The providers-only rules are unchanged: a document the proxy
            # already holds is not reloaded, a new one is rolled.
            (("providers_models",), []),
        ):
            with self.subTest(applied=applied):
                scheduled.clear()
                core = CoreStore(
                    domains=[],
                    service_handlers={
                        "status": lambda _operation: {"state": "running"},
                        "stage_runtime_config": lambda _operation: {"fingerprint": "served-document"},
                    },
                )
                with mock.patch.object(
                    core,
                    "_schedule_service_reload_after_apply",
                    lambda *, replace_process=False: scheduled.append(replace_process),
                ):
                    core._schedule_reload_for_applied_domains(applied, "served-document")
                self.assertEqual(expected, scheduled)

        scheduled.clear()
        core = CoreStore(
            domains=[],
            service_handlers={
                "status": lambda _operation: {"state": "running"},
                "stage_runtime_config": lambda _operation: {"fingerprint": "new-document"},
            },
        )
        with mock.patch.object(
            core,
            "_schedule_service_reload_after_apply",
            lambda *, replace_process=False: scheduled.append(replace_process),
        ):
            core._schedule_reload_for_applied_domains(("providers_models",), "served-document")
        self.assertEqual([False], scheduled)

    def test_a_failed_replacement_stays_owed_instead_of_becoming_a_reload(self) -> None:
        """A replacement that did not come up must not be downgraded.

        Answering the next pass with a rolling reload would leave the proxy
        running the environment the commit could not adopt while reporting
        success.
        """

        reload_calls: list[str] = []

        def reload_service(operation: str) -> dict[str, str]:
            reload_calls.append(operation)
            return {"state": "running"} if operation == "reload" else {"state": "stopped"}

        core = CoreStore(
            domains=[],
            service_handlers={
                "status": lambda _operation: {"state": "running"},
                "reload": reload_service,
            },
        )
        core.snapshot()

        core._schedule_service_reload_after_apply(replace_process=True)
        self.assertTrue(core.wait_for_service_reload(5.0))
        self.assertEqual(["restart"], reload_calls)
        # Still owed: the next pass must replace the process, not roll it.
        self.assertTrue(core._service_reload_replace_process)

        core._schedule_service_reload_after_apply()
        self.assertTrue(core.wait_for_service_reload(5.0))
        self.assertEqual(["restart", "restart"], reload_calls)


    def test_a_chatgpt_signin_is_a_route_not_a_process_replacement(self) -> None:
        """A signed-in account is served by its own deployment.

        The adapter used to read one process-global token directory, so the only
        way to serve a newly signed-in account was to replace the proxy (a
        reload keeps the environment the workers started with). Each route now
        states the account it answers with, which the proxy's account patch
        resolves per deployment -- so a status poll must not restart anything.
        """

        reload_calls: list[str] = []

        def reload_service(operation: str) -> dict[str, str]:
            reload_calls.append(operation)
            return {"state": "running"}

        with tempfile.TemporaryDirectory() as directory:
            domain = ProvidersModelsDomain(Path(directory) / "config.yaml")
            core = CoreStore(
                domains=[domain],
                service_handlers={
                    "status": lambda _operation: {"state": "running"},
                    "reload": reload_service,
                },
            )
            core.snapshot()
            core.dispatch(
                {
                    "domain": "providers_models",
                    "type": "service_provider.add",
                    "payload": {"kind": "openai_login", "name": "OpenAI"},
                }
            )
            provider_id = domain.snapshot()["providers"][0]["id"]
            ref = domain._provider_auth_state(domain.draft_state()["providers"][0])["credential_ref"]
            manager = domain._auth_manager()
            atomic_write_json(
                manager._secure_chatgpt_auth_file(ref, create=True),
                {"access_token": "synthetic-access-token", "expires_at": 4102444800},
            )
            manager.activate("openai_login", ref)

            result = core.dispatch(
                {
                    "domain": "providers_models",
                    "type": "service_provider.auth_status",
                    "payload": {"provider_id": provider_id},
                }
            )
            self.assertNotIn("requires_restart", result["action_summary"])
            self.assertEqual([], reload_calls)


class WebDAVPullReloadTests(unittest.TestCase):
    """A bundle that arrived from another machine has to reach its proxy.

    Every machine now runs its own app and its own proxy, and WebDAV is the
    only thing between them.  A pull therefore has the same obligation an Apply
    has: the document on disk is not the document being served until the proxy
    is told.  On the machine that is a gateway -- no window, nobody watching --
    nothing else would ever tell it.
    """

    CONFIG = """\
        providers:
          primary:
            api_base: https://example.test/v1
            api_keys:
              - name: default
                value: local-secret
        model_list:
          - model_name: public-chat
            litellm_params:
              model: openai/old-chat
              api_base: https://example.test/v1
              api_key: local-secret
            model_info:
              id: deadbeef
              provider: primary
              upstream_url_surface: openai/responses
        general_settings:
          master_key: sk-local-key
        litellm_settings:
          public_model_groups: [public-chat]
        """

    def _core(
        self,
        root: Path,
        reload_calls: list[str],
        staged: dict[str, str],
        *,
        document: str | None = None,
        runtime_settings_path: Path | None = None,
    ):
        from young_router.core.domains.relay_accounts import RelayAccountsDomain
        from young_router.core.domains.webdav import WebDAVSettingsDomain

        config_path = root / "config.yaml"
        config_path.write_text(textwrap.dedent(document or self.CONFIG).lstrip(), encoding="utf-8")
        runtime_config = root / ".litellm-runtime" / "config.yaml"

        def stage_runtime_config(_operation: object = None) -> dict[str, object]:
            runtime_config.parent.mkdir(parents=True, exist_ok=True)
            runtime_config.write_bytes(config_path.read_bytes())
            staged["sha"] = hashlib.sha256(runtime_config.read_bytes()).hexdigest()
            return {"fingerprint": staged["sha"]}

        def reload_service(operation: str) -> dict[str, str]:
            reload_calls.append(operation)
            return {"state": "running"}

        webdav = WebDAVSettingsDomain(
            root / "webdav.json",
            enabled_path=root / "webdav.enabled",
            status_path=root / "webdav-status.json",
            config_path=config_path,
            state_path=root / "webdav-state.json",
        )
        webdav.stage_secret("password", None, "webdav-secret")
        webdav.dispatch(
            "patch",
            {"url": "https://webdav.example.test/config/", "username": "person", "remote_name": "menu.json"},
        )
        webdav.apply()
        providers = ProvidersModelsDomain(config_path)
        relay = RelayAccountsDomain(storage_path=root / ".litellm-runtime" / "relay-accounts.json")
        domains = [providers, relay, webdav]
        if runtime_settings_path is not None:
            domains.append(RuntimeSettingsDomain(runtime_settings_path, config_path=config_path))
        core = CoreStore(
            domains=list(domains),
            service_handlers={
                "status": lambda _operation: {"state": "running"},
                "reload": reload_service,
                "stage_runtime_config": stage_runtime_config,
                "runtime_fingerprint": lambda _operation=None: staged.get("sha"),
            },
        )
        core.snapshot()
        # The proxy is already serving this document.
        stage_runtime_config()
        return core, config_path, webdav, domains

    def _pull(self, core: CoreStore, remote_document: str) -> None:
        """Install ``remote_document`` the way a pull does, and return."""

        from young_router.webdav import core as webdav_core

        bundle = webdav_core.bundle_from_files({"config.yaml": textwrap.dedent(remote_document).lstrip().encode()})
        with mock.patch.object(webdav_core.WebDAVClient, "get", return_value=bundle), mock.patch(
            "young_router.webdav.operations.publish_remote_digests", return_value=True
        ):
            core.dispatch(
                {"domain": "webdav", "type": "pull", "payload": {"sections": ["providers_models", "relay_accounts"]}},
                expected_revision=core.revision,
            )

    def test_an_installed_bundle_reaches_the_proxy_that_serves_it(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            staged: dict[str, str] = {}
            reload_calls: list[str] = []
            core, config_path, _webdav, _domains = self._core(Path(directory), reload_calls, staged)

            self._pull(
                core,
                self.CONFIG.replace("openai/old-chat", "openai/new-chat"),
            )

            self.assertTrue(core.wait_for_service_reload(5.0))
            # A rolling reload: the document moved, the key did not, so the
            # workers can simply load it.
            self.assertEqual(["reload"], reload_calls)
            self.assertIn("openai/new-chat", config_path.read_text(encoding="utf-8"))

    def test_a_bundle_that_changes_nothing_the_proxy_loads_does_not_replace_it(self) -> None:
        """A pull that only touched the relay store is not a restart.

        The relay document is the editor's, not the router's.  Replacing the
        proxy for it would cut every in-flight turn to load the bytes it is
        already serving.
        """

        with tempfile.TemporaryDirectory() as directory:
            staged: dict[str, str] = {}
            reload_calls: list[str] = []
            core, _config_path, _webdav, _domains = self._core(Path(directory), reload_calls, staged)

            self._pull(core, self.CONFIG)

            self.assertTrue(core.wait_for_service_reload(5.0))
            self.assertEqual([], reload_calls)

    def test_a_key_that_arrived_with_the_bundle_replaces_the_process(self) -> None:
        """A master key is read once at startup, so a roll cannot apply it.

        LiteLLM takes ``master_key`` when it starts and this app hands it to
        the child in its environment.  A worker forked by a rolling reload
        keeps the key the old master was started with, so a client presenting
        the key the bundle just installed would be refused by a proxy that
        believes it has no such key.
        """

        with tempfile.TemporaryDirectory() as directory:
            staged: dict[str, str] = {}
            reload_calls: list[str] = []
            core, _config_path, _webdav, _domains = self._core(Path(directory), reload_calls, staged)

            self._pull(core, self.CONFIG.replace("sk-local-key", "sk-arrived-from-another-machine"))

            self.assertTrue(core.wait_for_service_reload(5.0))
            self.assertEqual(["restart"], reload_calls)

    def test_the_pane_that_states_the_key_follows_the_one_that_arrived(self) -> None:
        """The runtime pane states the proxy key, so a pulled key is its baseline.

        The key lives in the provider document, but the pane that shows it is
        the runtime one.  Without this the pane keeps a baseline from before the
        pull and reports "changed on disk" about a file this sync itself
        rewrote -- a permanent nag on every machine but the one that edited.
        """

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            staged: dict[str, str] = {}
            reload_calls: list[str] = []
            core, config_path, _webdav, domains = self._core(
                root, reload_calls, staged, runtime_settings_path=root / "runtime-settings.env"
            )
            runtime_domain = domains[-1]
            self.assertFalse(runtime_domain.external_disk_state()["changed"])

            self._pull(core, self.CONFIG.replace("sk-local-key", "sk-arrived-from-another-machine"))

            self.assertTrue(core.wait_for_service_reload(5.0))
            self.assertEqual(["restart"], reload_calls)
            # The pane now reads the document the bundle installed rather than
            # the one it was showing before.
            self.assertFalse(runtime_domain.external_disk_state()["changed"])
            self.assertEqual("sk-arrived-from-another-machine", self._document_key(config_path))

    @staticmethod
    def _document_key(config_path: Path) -> str:
        from young_router.core.domains.runtime import master_key_from_document

        return master_key_from_document(config_path.read_text(encoding="utf-8"))

    def test_a_host_profile_owns_the_key_so_a_pull_never_replaces_the_process(self) -> None:
        """A gateway's key is the gateway's, and the proxy never sees another.

        The document a sync installs carries the key of whichever machine
        published it.  On a host that states its own key the proxy is staged
        from a projection in which that key already won, so a pull owes a
        rolling reload and nothing more -- replacing the whole process for a
        key the running proxy never reads is a drained turn for no change.
        """

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            staged: dict[str, str] = {}
            reload_calls: list[str] = []
            core, config_path, _webdav, _domains = self._core(root, reload_calls, staged)
            key_file = root / "host-key"
            key_file.write_text("sk-this-gateway\n", encoding="utf-8")

            with mock.patch.dict(
                "os.environ",
                {
                    "YOUNG_ROUTER_HOST_PROFILE": "gateway",
                    "YOUNG_ROUTER_HOST_PROXY_KEY_FILE": str(key_file),
                },
            ):
                self._pull(
                    core,
                    self.CONFIG.replace("sk-local-key", "sk-another-machine").replace(
                        "openai/old-chat", "openai/arrived-chat"
                    ),
                )
                self.assertTrue(core.wait_for_service_reload(5.0))

            self.assertEqual(["reload"], reload_calls)
            # The editor document keeps what was published; the projection is
            # what the proxy loads, and it is built at staging time.
            self.assertIn("sk-another-machine", config_path.read_text(encoding="utf-8"))
            self.assertIn("openai/arrived-chat", config_path.read_text(encoding="utf-8"))

    def test_the_interval_loop_applies_what_it_pulled(self) -> None:
        """The unattended path owes the same reload as the button.

        The interval loop is the one that runs on a machine nobody is looking
        at, so "the pane shows the new routes" cannot be the signal that the
        proxy caught up.
        """

        with tempfile.TemporaryDirectory() as directory:
            staged: dict[str, str] = {}
            reload_calls: list[str] = []
            root = Path(directory)
            core, config_path, webdav, _domains = self._core(root, reload_calls, staged)
            webdav.dispatch("patch", {"enabled": True})
            webdav.apply()

            from young_router.webdav import core as webdav_core

            # The baseline is what this Mac last synced, and the remote has
            # moved since: the comparison owes a pull, and the loop runs it
            # without being told a direction.
            baseline = webdav_core.local_snapshot(config_path).manifest
            webdav_core.save_sync_state(root / "webdav-state.json", webdav.sync_settings(), baseline, "sync")
            remote = textwrap.dedent(self.CONFIG.replace("openai/old-chat", "openai/arrived-chat")).lstrip()
            bundle = webdav_core.bundle_from_files({"config.yaml": remote.encode()})

            with mock.patch("young_router.webdav.core.WebDAVClient", return_value=object()), mock.patch(
                "young_router.webdav.operations.read_remote_snapshot",
                return_value=webdav_core.bundle_snapshot(*webdav_core.read_config_bundle(bundle)),
            ), mock.patch("young_router.webdav.operations.publish_remote_digests", return_value=True):
                core.run_automatic_webdav_sync()

            self.assertTrue(core.wait_for_service_reload(5.0))
            self.assertEqual(["reload"], reload_calls)


if __name__ == "__main__":
    unittest.main()
