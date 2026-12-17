from __future__ import annotations

import base64
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
import socket
import stat
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

import yaml

from young_router.core import CoreStore
from young_router.core.service import CoreError
from young_router.core.domains.providers_models import ProvidersModelsDomain
from young_router.core.domains.relay_accounts import RelayAccountsDomain
from young_router.core.domains.runtime import RuntimeSettingsDomain
from young_router.core.domains.webdav import WebDAVSettingsDomain
from young_router.core.domains._shared import DomainError
from young_router.core import operations as operations_module
from young_router.core.operations import CoreServiceController, _provider_config_source

from young_router.webdav import core as webdav_core  # noqa: E402
from young_router.core.persistence import PersistenceError


PROVIDER_CONFIG = """
providers:
  primary:
    api_base: "https://example.test/v1"
    api_keys:
      - name: default
        value: "replace-me-secret"
model_list: []
"""


class CoreOperationsTests(unittest.TestCase):
    def test_default_domains_read_the_private_runtime_config(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            # A bare Core reads the runtime's own staged document, not a file at
            # the runtime root: that is the copy the proxy child is started
            # from, and a default domain that loaded anything else would show
            # rows the proxy is not serving.
            config = root / ".litellm-runtime" / "config.yaml"
            config.parent.mkdir(parents=True, exist_ok=True)
            config.write_text("providers: {}\nmodel_list: []\n", encoding="utf-8")
            with mock.patch.dict(
                os.environ,
                {"YOUNG_ROUTER_HOME": str(root), "LITELLM_CONFIG_FILE": ""},
                clear=False,
            ), mock.patch(
                "young_router.core.operations.CoreServiceController"
            ) as controller_type:
                controller_type.return_value.status.return_value = {"state": "stopped"}
                core = CoreStore.with_default_domains(runtime_root=root)

        self.assertTrue(core._domains["providers_models"]._exists)
        self.assertEqual([], core._domains["providers_models"].snapshot()["providers"])

    def test_provider_settings_follow_the_owning_core_runtime(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            host = base / "host"
            runtime = base / "isolated"
            host.mkdir()
            runtime.mkdir()
            config = base / "config.yaml"
            config.write_text(
                PROVIDER_CONFIG.replace(
                    "model_list: []",
                    textwrap.dedent("""\
                        model_list:
                          - model_name: test-unlisted-model
                            litellm_params:
                              model: openai/test-unlisted-model
                              api_base: https://example.test/v1
                              api_key: replace-me-secret
                            model_info:
                              id: "00000001"
                              provider: primary
                        """).rstrip(),
                ),
                encoding="utf-8",
            )
            (host / "runtime-settings.env").write_text(
                "YOUNG_ROUTER_MODEL_CONCURRENCY_LIMIT=7\n"
                "YOUNG_ROUTER_UNKNOWN_MODEL_CONTEXT_WINDOW=18000\n"
                "YOUNG_ROUTER_SERVICE_ACCOUNT_RECHECK_SECONDS=17\n"
                "YOUNG_ROUTER_STREAM_START_TIMEOUT_SECONDS=18\n",
                encoding="utf-8",
            )
            (runtime / "runtime-settings.env").write_text(
                "YOUNG_ROUTER_MODEL_CONCURRENCY_LIMIT=9\n"
                "YOUNG_ROUTER_UNKNOWN_MODEL_CONTEXT_WINDOW=90000\n"
                "YOUNG_ROUTER_SERVICE_ACCOUNT_RECHECK_SECONDS=27\n"
                "YOUNG_ROUTER_STREAM_START_TIMEOUT_SECONDS=28\n",
                encoding="utf-8",
            )
            override = base / "runtime-override.env"
            override.write_text(
                "YOUNG_ROUTER_MODEL_CONCURRENCY_LIMIT=11\n"
                "YOUNG_ROUTER_UNKNOWN_MODEL_CONTEXT_WINDOW=110000\n"
                "YOUNG_ROUTER_SERVICE_ACCOUNT_RECHECK_SECONDS=37\n"
                "YOUNG_ROUTER_STREAM_START_TIMEOUT_SECONDS=38\n",
                encoding="utf-8",
            )
            for override_path, limit, window, recheck, timeout in (
                ("", 9, 90_000, 27, 28),
                (str(override), 11, 110_000, 37, 38),
            ):
                with self.subTest(explicit_settings=bool(override_path)), mock.patch.dict(
                    os.environ,
                    {
                        "LITELLM_RUNTIME_ROOT": str(host),
                        "YOUNG_ROUTER_RUNTIME_SETTINGS_FILE": override_path,
                        "YOUNG_ROUTER_MODEL_PROBE_TIMEOUT_SECONDS": "",
                    },
                ), mock.patch("young_router.core.operations.CoreServiceController"):
                    core = CoreStore.with_default_domains(
                        runtime_root=runtime,
                        config_path=config,
                        codex_home=base / "codex",
                        claude_settings_path=base / "claude" / "settings.json",
                    )
                    providers = core._domains["providers_models"]
                    snapshot = providers.snapshot()
                    self.assertEqual(limit, snapshot["model_concurrency_default"])
                    self.assertEqual(recheck, snapshot["service_account_recheck_seconds"])
                    self.assertEqual(
                        window,
                        snapshot["model_contexts"]["test-unlisted-model"]["context_window"],
                    )
                    public_registry = providers._public_model_context_registry()
                    self.assertEqual(
                        window,
                        public_registry.record_for("test-unlisted-model").context_window,
                    )
                    with mock.patch(
                        "young_router.core.domains.providers_models.isolated_http_opener"
                    ) as opener:
                        request = opener.return_value.open
                        request.side_effect = ConnectionRefusedError
                        providers.probe({
                            "provider_id": "primary",
                            "model_id": "00000001",
                            "kind": "reachability",
                        })
                    self.assertEqual({timeout}, {call.kwargs["timeout"] for call in request.call_args_list})

    def test_a_provider_key_read_never_waits_for_the_store_lock(self) -> None:
        """A key on screen may not queue behind relay work.

        A relay login or a station refresh holds the store lock across its own
        network round trip.  The pane draws the provider's key when it opens, so
        that read uses the free lock when it can have it and the live document
        otherwise, instead of leaving the field on its loading hint.
        """

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / ".litellm-runtime" / "config.yaml"
            config.parent.mkdir(parents=True, exist_ok=True)
            config.write_text(PROVIDER_CONFIG, encoding="utf-8")
            with mock.patch.dict(
                os.environ,
                {"YOUNG_ROUTER_HOME": str(root), "LITELLM_CONFIG_FILE": ""},
                clear=False,
            ), mock.patch(
                "young_router.core.operations.CoreServiceController"
            ):
                core = CoreStore.with_default_domains(runtime_root=root)
                target = "primary\u001fdefault"
                self.assertEqual(
                    "replace-me-secret",
                    core.trusted_secret_value(
                        "providers_models", "api_key", target, revision=core.revision
                    ),
                )

                holding = threading.Event()
                release = threading.Event()
                # The revision the capability was issued for is read before the
                # lock is taken: it is itself a locked property.
                revision = core.revision

                def hold_store_lock() -> None:
                    with core._lock:
                        holding.set()
                        release.wait(5.0)

                thread = threading.Thread(target=hold_store_lock, daemon=True)
                thread.start()
                try:
                    self.assertTrue(holding.wait(5.0))
                    started = time.monotonic()
                    # Both halves of drawing the key: the lease that authorizes
                    # the read, then the read itself.
                    descriptor = core.trusted_secret_read_descriptor(
                        "providers_models", "api_key", target
                    )
                    value = core.trusted_secret_value(
                        "providers_models", "api_key", target, revision=revision
                    )
                    elapsed = time.monotonic() - started
                    self.assertEqual("primary", descriptor["target"].split("\u001f")[0])
                finally:
                    release.set()
                    thread.join(5.0)

        self.assertEqual("replace-me-secret", value)
        self.assertLess(elapsed, 1.0)

    @staticmethod
    def _configured_webdav_domain(root: Path, config: Path) -> WebDAVSettingsDomain:
        domain = WebDAVSettingsDomain(
            root / "webdav.json",
            enabled_path=root / "webdav.enabled",
            status_path=root / "webdav-status.json",
            config_path=config,
            state_path=root / "webdav-state.json",
            conflict_path=root / "webdav-conflict.json",
        )
        domain.stage_secret("password", None, "replace-webdav-password")
        domain.dispatch(
            "patch",
            {
                "url": "https://webdav.example.test/config/",
                "username": "person",
            },
        )
        domain.apply()
        return domain

    def test_a_window_status_never_scans_process_groups(self) -> None:
        """A snapshot's service row is a projection, not an ownership audit.

        Verifying an orphan runs ``ps`` and waits on its own two-second bound.
        During a proxy replacement the recorded pid is briefly absent, so a
        poll taken then ran that scan every second and queued every later
        request behind it.
        """

        controller = CoreServiceController("/tmp/unused-runtime")
        with mock.patch.object(controller, "_pid", return_value=None), mock.patch.object(
            controller, "_health", return_value=False
        ), mock.patch.object(
            controller,
            "_recorded_proxy_is_orphaned",
            side_effect=AssertionError("a snapshot scanned the process table"),
        ):
            projected = controller.status(force=False)
        self.assertEqual("stopped", projected["state"])

        # An explicit operation still asks the real ownership question.
        with mock.patch.object(controller, "_pid", return_value=None), mock.patch.object(
            controller, "_health", return_value=False
        ), mock.patch.object(
            controller, "_recorded_proxy_is_orphaned", return_value=None
        ) as orphaned:
            controller.status(force=True)
        orphaned.assert_called_once_with()

    def test_reload_rolls_the_workers_instead_of_interrupting_the_service(self) -> None:
        controller = CoreServiceController("/tmp/unused-runtime")
        expected = {"state": "running"}
        with mock.patch.object(controller, "_pid", return_value=4811), mock.patch.object(
            controller, "_rolling_restart", return_value=True
        ) as rolling, mock.patch.object(
            controller, "_health", return_value=True
        ), mock.patch.object(
            controller, "_stage_runtime_config"
        ), mock.patch.object(
            controller, "reset_transient_routing_state"
        ), mock.patch.object(
            controller, "restart"
        ) as restart:
            self.assertEqual("running", controller.reload()["state"])

        rolling.assert_called_once_with(4811)
        # A reload keeps serving: replacing the whole tree is what turned every
        # settings apply into a refused port, so it must not be the reload path.
        restart.assert_not_called()

    def test_reload_stages_the_committed_document_before_rolling(self) -> None:
        """A roll must replace the workers with the NEW document.

        ``reload`` used to reach staging only because it went through
        ``start()``.  The rolling path is the same process, so the document the
        workers read is whatever was staged last: rolling without restaging
        replaces every worker with the one the proxy already had, and reports
        success for a change that never took effect.
        """

        controller = CoreServiceController("/tmp/unused-runtime")
        order: list[str] = []

        def rolling(_pid: int) -> bool:
            order.append("roll")
            return True

        with mock.patch.object(controller, "_pid", return_value=4811), mock.patch.object(
            controller, "_rolling_restart", side_effect=rolling
        ), mock.patch.object(
            controller, "_health", return_value=True
        ), mock.patch.object(
            controller, "_stage_runtime_config", side_effect=lambda: order.append("stage")
        ), mock.patch.object(
            controller, "reset_transient_routing_state", side_effect=lambda: order.append("reset")
        ):
            self.assertEqual("running", controller.reload()["state"])

        # Both pre-flight steps run, and they run before the workers roll.
        self.assertEqual(["stage", "reset", "roll"], order)

    def test_reload_falls_back_to_a_restart_when_the_proxy_cannot_be_signalled(self) -> None:
        controller = CoreServiceController("/tmp/unused-runtime")
        expected = {"state": "running"}
        with mock.patch.object(controller, "_pid", return_value=4811), mock.patch.object(
            controller, "_rolling_restart", return_value=False
        ), mock.patch.object(controller, "restart", return_value=expected) as restart, mock.patch.object(
            controller, "_stage_runtime_config"
        ), mock.patch.object(
            controller, "reset_transient_routing_state"
        ):
            self.assertEqual(expected, controller.reload())

        restart.assert_called_once_with()

    @unittest.skipIf(os.name == "nt", "POSIX process states are unavailable on Windows")
    def test_process_alive_rejects_zombies(self) -> None:
        zombie = subprocess.CompletedProcess(
            ["ps", "-o", "stat=", "-p", "4811"],
            returncode=0,
            stdout="Z+\n",
            stderr="",
        )
        sleeping = subprocess.CompletedProcess(
            ["ps", "-o", "stat=", "-p", "4811"],
            returncode=0,
            stdout="S+\n",
            stderr="",
        )
        with mock.patch("young_router.core.operations.subprocess.run", return_value=zombie):
            self.assertFalse(CoreServiceController._process_alive(4811))
        with mock.patch("young_router.core.operations.subprocess.run", return_value=sleeping):
            self.assertTrue(CoreServiceController._process_alive(4811))

    def test_windows_batch_launcher_uses_the_bundled_python(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            controller = CoreServiceController(
                directory,
                python=r"C:\\Young Router\\Core\\runtime\\python.exe",
                litellm_bin=r"C:\\Young Router\\Core\\runtime\\bin\\litellm.cmd",
            )
            process = mock.Mock(pid=4812)
            process.poll.return_value = None
            with mock.patch("young_router.core.operations.os.name", "nt"), mock.patch.object(
                controller, "status", return_value={"state": "stopped"}
            ), mock.patch.object(controller, "_stage_runtime_config"), mock.patch.object(
                controller, "_runtime_env", return_value={"LITELLM_PORT": "4000", "LITELLM_NUM_WORKERS": "1"}
            ), mock.patch.object(controller, "_write_owner_record"), mock.patch.object(
                controller, "_health", return_value=True
            ), mock.patch(
                "young_router.core.operations.atomic_write_text"
            ), mock.patch("young_router.core.operations.subprocess.Popen", return_value=process) as popen:
                controller.start()

            command = popen.call_args.args[0]
            self.assertEqual(controller.python, command[0])
            self.assertEqual("-c", command[1])
            self.assertIn("from litellm import run_server", command[2])
            self.assertNotIn(controller.litellm_bin, command)

    def test_macos_uses_configured_forkserver_workers(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            controller = CoreServiceController(directory)
            process = mock.Mock(pid=4813)
            process.poll.return_value = None
            with mock.patch("young_router.core.operations.os.name", "posix"), mock.patch(
                "young_router.core.operations.sys.platform", "darwin"
            ), mock.patch.object(controller, "status", return_value={"state": "stopped"}), mock.patch.object(
                controller, "_stage_runtime_config"
            ), mock.patch.object(
                controller,
                "_runtime_env",
                return_value={"LITELLM_PORT": "4000", "LITELLM_NUM_WORKERS": "16"},
            ), mock.patch.object(controller, "_write_owner_record"), mock.patch.object(
                controller, "_health", return_value=True
            ), mock.patch(
                "young_router.core.operations.atomic_write_text"
            ), mock.patch("young_router.core.operations.subprocess.Popen", return_value=process) as popen:
                controller.start()

            command = popen.call_args.args[0]
            self.assertEqual([controller.python, "-m", "young_router.proxy.macos_proxy"], command[:3])
            workers_index = command.index("--workers")
            self.assertEqual("16", command[workers_index + 1])
            self.assertNotIn("--run_gunicorn", command)
            self.assertNotIn(controller.litellm_bin, command)

    def test_default_forkserver_workers_follow_the_platform(self) -> None:
        # The macOS default and the fallback currently agree, so pin the macOS
        # constant to a different value; otherwise the platform branch could be
        # dropped and every case would still start the same number of workers.
        for platform, expected in (("darwin", "7"), ("linux", "16")):
            with self.subTest(platform=platform), tempfile.TemporaryDirectory() as directory:
                controller = CoreServiceController(directory)
                process = mock.Mock(pid=4815)
                process.poll.return_value = None
                with mock.patch("young_router.core.operations.os.name", "posix"), mock.patch(
                    "young_router.core.operations.sys.platform", platform
                ), mock.patch(
                    "young_router.core.operations.MACOS_DEFAULT_WORKERS", "7"
                ), mock.patch.object(
                    controller, "status", return_value={"state": "stopped"}
                ), mock.patch.object(
                    controller, "_stage_runtime_config"
                ), mock.patch.object(
                    controller,
                    "_runtime_env",
                    return_value={"LITELLM_PORT": "4000"},
                ), mock.patch.object(controller, "_write_owner_record"), mock.patch.object(
                    controller, "_health", return_value=True
                ), mock.patch(
                    "young_router.core.operations.atomic_write_text"
                ), mock.patch("young_router.core.operations.subprocess.Popen", return_value=process) as popen:
                    controller.start()

                command = popen.call_args.args[0]
                workers_index = command.index("--workers")
                self.assertEqual(expected, command[workers_index + 1])
                self.assertNotIn("--run_gunicorn", command)

    def test_every_posix_host_starts_the_app_rather_than_bare_litellm(self) -> None:
        """A Linux host is the same app on the same port, not only LiteLLM.

        The gateway object is LiteLLM's app plus the page and its API on ``/ui``
        and ``/ipc``, the provider-side search route, the image-context endpoint
        and the managed workers.  Launching ``litellm``'s own CLI on Linux left
        a proxy that answered ``/v1`` correctly while every one of those
        returned 404 -- so the one host that runs this app without a native
        window would have been the only machine without the app on it.
        """

        with tempfile.TemporaryDirectory() as directory:
            controller = CoreServiceController(directory)
            process = mock.Mock(pid=4816)
            process.poll.return_value = None
            with mock.patch("young_router.core.operations.os.name", "posix"), mock.patch(
                "young_router.core.operations.sys.platform", "linux"
            ), mock.patch.object(controller, "status", return_value={"state": "stopped"}), mock.patch.object(
                controller, "_stage_runtime_config"
            ), mock.patch.object(
                controller,
                "_runtime_env",
                return_value={"LITELLM_PORT": "4000", "LITELLM_NUM_WORKERS": "8"},
            ), mock.patch.object(controller, "_write_owner_record"), mock.patch.object(
                controller, "_health", return_value=True
            ), mock.patch(
                "young_router.core.operations.atomic_write_text"
            ), mock.patch("young_router.core.operations.subprocess.Popen", return_value=process) as popen:
                controller.start()

            command = popen.call_args.args[0]
            self.assertEqual([controller.python, "-m", "young_router.proxy.macos_proxy"], command[:3])
            workers_index = command.index("--workers")
            self.assertEqual("8", command[workers_index + 1])
            # Gunicorn was what the bare CLI needed; uvicorn's own supervisor
            # owns the rolling restart this app signals with SIGHUP.
            self.assertNotIn("--run_gunicorn", command)
            self.assertNotIn(controller.litellm_bin, command)

    def test_service_dispatch_projects_real_status_and_autostart(self) -> None:
        calls: list[str] = []

        def handler(operation: str) -> dict[str, object]:
            calls.append(operation)
            return {
                "state": "running",
                "pid": 123,
                "port": 49173,
                "auto_start_state": "enabled",
                "launch_background_state": "enabled",
                "route_recovery": {"recovering": 1},
            }

        core = CoreStore(service_handlers={"health": handler})
        core.dispatch({"type": "service.health"})
        service = core.snapshot()["service"]

        self.assertEqual(["health"], calls)
        self.assertEqual("running", service["state"])
        self.assertEqual(49173, service["port"])
        self.assertEqual("enabled", service["auto_start_state"])
        self.assertEqual("enabled", service["launch_background_state"])
        self.assertEqual(1, service["route_recovery"]["recovering"])

    def test_recovery_summary_counts_only_live_recoveries_and_cooldowns(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            controller = CoreServiceController(directory)
            controller.paths.recovery.parent.mkdir(parents=True)
            now = datetime.now(timezone.utc)
            controller.paths.recovery.write_text(
                json.dumps(
                    {
                        "recoveries": {
                            "live": {"heartbeat_at": (now - timedelta(seconds=5)).isoformat()},
                            "stale": {"heartbeat_at": (now - timedelta(minutes=5)).isoformat()},
                        }
                    }
                ),
                encoding="utf-8",
            )
            controller.paths.cooldowns.write_text(
                json.dumps(
                    {
                        "cooldowns": {
                            "active": {"cooldown_until": now.timestamp() + 60},
                            "expired": {"cooldown_until": now.timestamp() - 60},
                        }
                    }
                ),
                encoding="utf-8",
            )

            summary = controller._recovery_summary()

            self.assertEqual(1, summary["recovering"])
            self.assertEqual(1, summary["cooldown"])

    def test_new_proxy_start_clears_previous_recovery_and_cooldown_state(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            controller = CoreServiceController(directory)
            controller.paths.recovery.parent.mkdir(parents=True)
            controller.paths.recovery.write_text('{"recoveries":{"old":{}}}', encoding="utf-8")
            controller.paths.cooldowns.write_text('{"cooldowns":{"old":{}}}', encoding="utf-8")
            process = mock.Mock(pid=4817)
            process.poll.return_value = None

            def spawn(*_args: object, **_kwargs: object) -> mock.Mock:
                self.assertFalse(controller.paths.recovery.exists())
                self.assertFalse(controller.paths.cooldowns.exists())
                return process

            with mock.patch.object(controller, "status", return_value={"state": "stopped"}), mock.patch.object(
                controller, "_stage_runtime_config"
            ), mock.patch.object(
                controller,
                "_runtime_env",
                return_value={"LITELLM_PORT": "4000", "LITELLM_NUM_WORKERS": "16"},
            ), mock.patch.object(controller, "_write_owner_record"), mock.patch.object(
                controller, "_health", return_value=True
            ), mock.patch(
                "young_router.core.operations.atomic_write_text"
            ), mock.patch("young_router.core.operations.subprocess.Popen", side_effect=spawn):
                controller.start()

            self.assertFalse(controller.paths.recovery.exists())
            self.assertFalse(controller.paths.cooldowns.exists())

    def test_repeated_start_of_running_proxy_keeps_current_routing_state(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            controller = CoreServiceController(directory)
            controller.paths.recovery.parent.mkdir(parents=True)
            controller.paths.recovery.write_text('{"recoveries":{"live":{}}}', encoding="utf-8")
            controller.paths.cooldowns.write_text('{"cooldowns":{"live":{}}}', encoding="utf-8")
            running = {"state": "running", "pid": 4818, "port": 4000}

            with mock.patch.object(controller, "status", return_value=running), mock.patch(
                "young_router.core.operations.subprocess.Popen"
            ) as popen:
                self.assertEqual(running, controller.start())

            popen.assert_not_called()
            self.assertTrue(controller.paths.recovery.exists())
            self.assertTrue(controller.paths.cooldowns.exists())

    def test_a_slow_service_transition_keeps_snapshots_answering(self) -> None:
        """A lifecycle operation never holds the lock snapshots need.

        The proxy replacement is the one service call that takes minutes under
        the drain budget.  Holding ``self._lock`` across it blocked every
        ``snapshot``; each native host caps a request at 30 s and tears Core
        down when it expires, which left every window stating "starting" with
        nothing left to correct it.
        """

        release = threading.Event()
        entered = threading.Event()

        def handler(operation: str) -> dict[str, object]:
            if operation == "status":
                return {"state": "running", "pid": 1, "port": 49173}
            entered.set()
            self.assertTrue(release.wait(10.0))
            return {"state": "running", "pid": 2, "port": 49173}

        core = CoreStore(service_handlers={"status": handler, "restart": handler})
        core.snapshot()
        events: list[dict[str, object]] = []
        unsubscribe = core.subscribe(events.append)
        self.addCleanup(unsubscribe)

        dispatched: list[dict[str, object]] = []
        worker = threading.Thread(
            target=lambda: dispatched.append(core.dispatch({"type": "service.restart"})),
            daemon=True,
        )
        worker.start()
        self.assertTrue(entered.wait(5.0))

        answer: list[dict[str, object]] = []
        reader = threading.Thread(target=lambda: answer.append(core.snapshot()), daemon=True)
        reader.start()
        reader.join(2.0)
        self.assertFalse(reader.is_alive(), "snapshot() blocked while a restart replaced the proxy")
        # The window that asked for the restart sees the proxy leave its state
        # immediately, instead of after the whole replacement finished.
        self.assertEqual("starting", answer[0]["service"]["state"])
        self.assertEqual(["starting"], [event["snapshot"]["service"]["state"] for event in events])

        release.set()
        worker.join(10.0)
        reader.join(10.0)
        self.assertEqual("running", core.snapshot()["service"]["state"])
        self.assertEqual(1, len(dispatched))

    def test_a_failed_service_transition_projects_the_controllers_real_state(self) -> None:
        """A refused replacement answers with the real state, never "starting".

        The transitional state is published before the controller runs, so the
        failure path has to hand the window Core's actual answer back.
        """

        def handler(operation: str) -> dict[str, object]:
            if operation == "status":
                return {"state": "stopped"}
            raise RuntimeError("LiteLLM service could not start")

        core = CoreStore(service_handlers={"status": handler, "restart": handler})
        core.snapshot()

        with self.assertRaises(CoreError):
            core.dispatch({"type": "service.restart"})

        self.assertEqual("stopped", core.snapshot()["service"]["state"])

    def test_unchanged_service_health_does_not_publish_a_new_revision(self) -> None:
        status = {
            "state": "running",
            "pid": 123,
            "port": 49173,
            "auto_start_state": "enabled",
            "route_recovery": {"recovering": 0},
        }
        core = CoreStore(service_handlers={"health": lambda _operation: dict(status)})

        core.dispatch({"type": "service.health"})
        revision = core.revision
        events: list[dict[str, object]] = []
        unsubscribe = core.subscribe(events.append)
        self.addCleanup(unsubscribe)

        core.dispatch({"type": "service.health"})

        self.assertEqual(revision, core.revision)
        self.assertEqual([], events)

    def test_snapshot_projects_live_service_status_without_persisting_a_transition(self) -> None:
        status = {
            "state": "running",
            "pid": 123,
            "port": 49173,
            "auto_start_state": "enabled",
        }
        calls: list[str] = []

        def handler(operation: str) -> dict[str, object]:
            calls.append(operation)
            return dict(status)

        with tempfile.TemporaryDirectory() as directory:
            metadata = Path(directory) / "core-state.json"
            prior_core = CoreStore(metadata_path=metadata)
            prior_core.set_service_status("starting")
            core = CoreStore(metadata_path=metadata, service_handlers={"status": handler})
            revision = core.revision
            persisted = metadata.read_bytes()
            events: list[dict[str, object]] = []
            unsubscribe = core.subscribe(events.append)
            self.addCleanup(unsubscribe)

            snapshot = core.snapshot()

            self.assertEqual(["status"], calls)
            self.assertEqual("running", snapshot["service"]["state"])
            self.assertEqual(49173, snapshot["service"]["port"])
            self.assertEqual(revision, core.revision)
            self.assertEqual(persisted, metadata.read_bytes())
            self.assertEqual([], events)

    def test_a_second_core_root_does_not_inherit_the_homes_webdav_identity(self) -> None:
        """WebDAV settings, baseline and conflict follow the Core's own root.

        A probe Core started with ``--runtime-root`` used to resolve all four
        from the home directory, so it read the real installation's WebDAV
        account and its bundle baseline, and its two-minute interval loop
        pushed the probe document over the live remote.  The gateway that
        pulled that bundle served zero models, and every client got
        ``Invalid model name`` until the real document was pulled back.
        """

        with tempfile.TemporaryDirectory() as directory, tempfile.TemporaryDirectory() as home:
            root = Path(directory)
            config = root / "config.yaml"
            config.write_text("providers: {}\nmodel_list: []\n", encoding="utf-8")
            with mock.patch.dict(
                os.environ,
                {
                    "YOUNG_ROUTER_HOME": home,
                    "LITELLM_RUNTIME_ROOT": home,
                    "LITELLM_CONFIG_FILE": "",
                    "LITELLM_WEBDAV_SYNC_SETTINGS": "",
                    "LITELLM_WEBDAV_SYNC_STATE": "",
                    "LITELLM_WEBDAV_SYNC_STATUS_FILE": "",
                    "LITELLM_WEBDAV_CONFLICT_FILE": "",
                },
                clear=False,
            ), mock.patch("young_router.core.operations.CoreServiceController"):
                core = CoreStore.with_default_domains(runtime_root=root, config_path=config)

            webdav = core._domains["webdav"]
            self.assertEqual(root / "webdav-sync.json", webdav.settings_path)
            self.assertEqual(root / ".litellm-runtime" / "webdav-sync.enabled", webdav.enabled_path)
            self.assertEqual(root / ".litellm-runtime" / "webdav-sync-state.json", webdav.state_path)
            self.assertEqual(root / ".litellm-runtime" / "webdav-sync-status.json", webdav.status_path)
            self.assertEqual(root / ".litellm-runtime" / "webdav-conflict.json", webdav.conflict_path)

    def test_webdav_paths_still_follow_the_root_environment(self) -> None:
        """No explicit root: the same two variables every other path reads."""

        with tempfile.TemporaryDirectory() as home, mock.patch.dict(
            os.environ,
            {
                "YOUNG_ROUTER_HOME": home,
                "LITELLM_RUNTIME_ROOT": "",
                "LITELLM_WEBDAV_SYNC_SETTINGS": "",
                "LITELLM_WEBDAV_SYNC_STATE": "",
                "LITELLM_WEBDAV_CONFLICT_FILE": "",
            },
            clear=False,
        ):
            self.assertEqual(Path(home) / "webdav-sync.json", webdav_core.default_settings_file())
            self.assertEqual(
                Path(home) / ".litellm-runtime" / "webdav-sync-state.json",
                webdav_core.default_state_file(),
            )
            self.assertEqual(
                Path(home) / ".litellm-runtime" / "webdav-conflict.json",
                webdav_core.default_conflict_file(),
            )

    def test_default_core_exposes_stopped_service_before_starting_the_proxy(self) -> None:
        with tempfile.TemporaryDirectory() as directory, mock.patch(
            "young_router.core.operations.CoreServiceController"
        ) as controller_type:
            config = Path(directory) / "config.yaml"
            config.write_text("providers: {}\nmodel_list: []\n", encoding="utf-8")
            controller = controller_type.return_value
            controller.status.return_value = {"state": "stopped"}
            controller.dispatch.return_value = {"state": "stopped"}

            core = CoreStore.with_default_domains(runtime_root=directory, config_path=config)

        controller.start.assert_not_called()
        self.assertEqual("stopped", core.snapshot()["service"]["state"])

    def test_new_app_core_resets_transient_routing_state(self) -> None:
        with tempfile.TemporaryDirectory() as directory, mock.patch(
            "young_router.core.operations.CoreServiceController"
        ) as controller_type:
            config = Path(directory) / "config.yaml"
            config.write_text("providers: {}\nmodel_list: []\n", encoding="utf-8")
            controller = controller_type.return_value
            controller.status.return_value = {"state": "stopped"}
            controller.dispatch.return_value = {"state": "stopped"}

            CoreStore.with_default_domains(
                runtime_root=directory,
                config_path=config,
                reset_transient_routing_state=True,
            )

        controller.reset_transient_routing_state.assert_called_once_with()

    def test_default_core_dispatches_the_background_launch_preference(self) -> None:
        """The General switch's action has to reach a real controller.

        A preference the store does not wire fails as an unavailable operation
        the first time a user touches the switch, so the registration is part
        of the contract rather than an implementation detail.
        """

        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.yaml"
            config.write_text("providers: {}\nmodel_list: []\n", encoding="utf-8")
            core = CoreStore.with_default_domains(runtime_root=directory, config_path=config)
            controller = CoreServiceController(directory)

            # A service dispatch answers with the revision; the promise is read
            # back from the controller the store wired the operation to, the
            # same real answer the General switch's switch shows.
            self.assertEqual("disabled", controller.launch_background_status())
            core.dispatch({"type": "service.launch_background_enable"})
            self.assertEqual("enabled", controller.launch_background_status())
            self.assertTrue(controller.paths.launch_background.is_file())
            core.dispatch({"type": "service.launch_background_status"})
            self.assertEqual("enabled", controller.launch_background_status())
            core.dispatch({"type": "service.launch_background_disable"})
            self.assertEqual("disabled", controller.launch_background_status())
            self.assertFalse(controller.paths.launch_background.exists())

    def test_controller_status_and_autostart_use_private_runtime_files(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            controller = CoreServiceController(directory)
            with mock.patch.object(controller, "_health", return_value=False):
                self.assertEqual("stopped", controller.status()["state"])
            self.assertEqual("disabled", controller.autostart_status())
            controller.autostart_enable()
            with mock.patch.object(controller, "_health", return_value=False):
                self.assertEqual("enabled", controller.status()["auto_start_state"])
            self.assertEqual(0o600, controller.paths.autostart.stat().st_mode & 0o777)
            controller.autostart_disable()
            self.assertEqual("disabled", controller.autostart_status())

    def test_launch_background_preference_defaults_off_and_round_trips(self) -> None:
        """A launch presents its window unless the user asked for background.

        The preference is a promise about the next launch, so it has to survive
        a Core restart, be answered through the same public service projection
        the switch reads, and never be written anywhere the router config
        describes routes.
        """

        with tempfile.TemporaryDirectory() as directory:
            controller = CoreServiceController(directory)
            with mock.patch.object(controller, "_health", return_value=False):
                # The default is a window, so the marker is absent, not an
                # explicit "off" file that would have to be cleaned up.
                self.assertEqual("disabled", controller.launch_background_status())
                self.assertFalse(controller.paths.launch_background.exists())
                self.assertEqual("disabled", controller.status()["launch_background_state"])
                self.assertEqual({"launch_background_state": "enabled"}, controller.launch_background_enable())
                self.assertTrue(controller.paths.launch_background.is_file())
                self.assertEqual(0o600, controller.paths.launch_background.stat().st_mode & 0o777)
                self.assertEqual("enabled", controller.status()["launch_background_state"])
                # A second enable is the same answer, not an error.
                self.assertEqual("enabled", controller.dispatch("launch_background_enable")["launch_background_state"])
                self.assertEqual("enabled", controller.dispatch("launch_background_status")["launch_background_state"])
                # Disabling an absent marker is the default state again.
                self.assertEqual({"launch_background_state": "disabled"}, controller.dispatch("launch_background_disable"))
                self.assertEqual({"launch_background_state": "disabled"}, controller.launch_background_disable())
                self.assertFalse(controller.paths.launch_background.exists())
            # The marker lives beside the login-item flag, never in the config
            # that describes the routes themselves.
            self.assertEqual("launch-background.enabled", controller.paths.launch_background.name)
            self.assertNotEqual(controller.paths.config, controller.paths.launch_background)

    def test_launch_background_state_file_location_is_overridable(self) -> None:
        """A packaged launch reads the same promise the Core wrote."""

        with tempfile.TemporaryDirectory() as directory:
            override = Path(directory) / "custom-background.enabled"
            with mock.patch.dict(
                os.environ, {"YOUNG_ROUTER_LAUNCH_BACKGROUND_STATE_FILE": str(override)}
            ):
                controller = CoreServiceController(Path(directory) / "root")
                controller.launch_background_enable()

            self.assertTrue(override.is_file())

    def test_auto_update_preference_defaults_on_and_round_trips(self) -> None:
        """Stable desktop builds update unless the General switch disables it."""

        with tempfile.TemporaryDirectory() as directory:
            controller = CoreServiceController(directory)
            with mock.patch.object(controller, "_health", return_value=False):
                self.assertTrue(controller.status()["auto_update_enabled"])
                self.assertFalse(controller.paths.auto_update_disabled.exists())
                self.assertFalse(controller.dispatch("auto_update_disable")["auto_update_enabled"])
                self.assertTrue(controller.paths.auto_update_disabled.is_file())
                self.assertFalse(controller.status()["auto_update_enabled"])
                self.assertTrue(controller.dispatch("auto_update_enable")["auto_update_enabled"])
                self.assertFalse(controller.paths.auto_update_disabled.exists())
                self.assertTrue(controller.dispatch("auto_update_enable")["auto_update_enabled"])

    def test_default_core_dispatches_auto_update_preference(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.yaml"
            config.write_text("providers: {}\nmodel_list: []\n", encoding="utf-8")
            core = CoreStore.with_default_domains(runtime_root=directory, config_path=config)
            controller = CoreServiceController(directory)

            self.assertTrue(core.snapshot()["service"]["auto_update_enabled"])
            core.dispatch({"type": "service.auto_update_disable"})
            self.assertFalse(core.snapshot()["service"]["auto_update_enabled"])
            self.assertFalse(controller.status()["auto_update_enabled"])
            core.dispatch({"type": "service.auto_update_enable"})
            self.assertTrue(core.snapshot()["service"]["auto_update_enabled"])
            self.assertTrue(controller.status()["auto_update_enabled"])

    def test_snapshot_status_reuses_recent_probe_but_health_forces_refresh(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            controller = CoreServiceController(directory)
            with mock.patch.object(controller, "_pid", side_effect=[4819, None]) as pid, mock.patch.object(
                controller, "_health", side_effect=[True, False]
            ) as health, mock.patch.object(
                controller, "_recorded_proxy_is_orphaned", return_value=None
            ):
                first = controller.dispatch("status")
                cached = controller.dispatch("status")
                refreshed = controller.dispatch("health")

            self.assertEqual("running", first["state"])
            self.assertEqual(first, cached)
            self.assertEqual("stopped", refreshed["state"])
            self.assertEqual(2, pid.call_count)
            self.assertEqual(2, health.call_count)

    def test_controller_status_exposes_the_configured_port_only_while_running(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "runtime-settings.env").write_text("LITELLM_PORT=49173\n", encoding="utf-8")
            controller = CoreServiceController(root)

            with mock.patch.object(controller, "_pid", return_value=1234), mock.patch.object(
                controller, "_health", return_value=True
            ):
                running = controller.status()
            self.assertEqual("running", running["state"])
            self.assertEqual(49173, running["port"])

            with mock.patch.object(controller, "_pid", return_value=None), mock.patch.object(
                controller, "_health", return_value=False
            ):
                stopped = controller.status()
            self.assertEqual("stopped", stopped["state"])
            self.assertNotIn("port", stopped)

            with mock.patch.object(controller, "_pid", return_value=None), mock.patch.object(
                controller, "_health", return_value=True
            ):
                unknown = controller.status()
            self.assertEqual("unknown", unknown["state"])
            self.assertNotIn("port", unknown)

    def test_controller_projects_the_latest_webdav_result_without_overwriting_a_failure(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            controller = CoreServiceController(directory)
            controller.paths.webdav_enabled.parent.mkdir(parents=True, exist_ok=True)
            controller.paths.webdav_enabled.write_text("1\n", encoding="utf-8")
            controller.paths.webdav_sync_state.write_text(
                json.dumps({"updated_at": "2026-07-29T04:42:00Z", "action": "sync"}),
                encoding="utf-8",
            )
            controller.paths.webdav_status.write_text(
                json.dumps({"checked_at": "2026-07-29T04:43:00Z", "action": "probe", "ok": False}),
                encoding="utf-8",
            )

            summary = controller._webdav_summary()

            self.assertEqual(
                {"enabled": True, "ok": False, "checked_at": "2026-07-29T04:43:00Z", "action": "probe"},
                summary,
            )

    def test_controller_uses_the_successful_baseline_only_when_no_status_exists(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            controller = CoreServiceController(directory)
            controller.paths.webdav_sync_state.parent.mkdir(parents=True, exist_ok=True)
            controller.paths.webdav_sync_state.write_text(
                json.dumps({"updated_at": "2026-07-29T04:42:00Z", "action": "sync"}),
                encoding="utf-8",
            )

            summary = controller._webdav_summary()

            self.assertEqual(
                {"enabled": False, "ok": True, "checked_at": "2026-07-29T04:42:00Z", "action": "sync"},
                summary,
            )

    def test_webdav_probe_refreshes_the_service_menu_projection(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            status_path = root / ".litellm-runtime" / "webdav-sync-status.json"
            domain = WebDAVSettingsDomain(root / "webdav.json", enabled_path=root / "enabled", status_path=status_path)
            domain.dispatch("patch", {"url": "https://example.test/webdav/", "remote_name": "config.json"})
            controller = CoreServiceController(root)
            core = CoreStore(
                domains=[domain],
                service_handlers={"status": lambda _operation: {"state": "stopped", "webdav": controller._webdav_summary()}},
            )

            with mock.patch("young_router.webdav.core.WebDAVClient.head", return_value=(200, {})), mock.patch(
                "young_router.webdav.core.WebDAVClient.collection_access", return_value="writable"
            ):
                core.probe(domain="webdav")

            menu_webdav = core.snapshot()["service"]["webdav"]
            self.assertTrue(menu_webdav["ok"])
            self.assertEqual("probe", menu_webdav["action"])
            self.assertIsInstance(menu_webdav["checked_at"], str)

    def test_controller_uses_validated_saved_runtime_settings(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "runtime-settings.env").write_text(
                "LITELLM_PORT=49173\n"
                "LITELLM_NUM_WORKERS=3\n"
                "LITELLM_CONFIG_WATCH_INTERVAL=5\n"
                "LITELLM_CONFIG_WATCH_SETTLE_INTERVAL=2\n",
                encoding="utf-8",
            )
            controller = CoreServiceController(
                root,
                environment={
                    "YOUNG_ROUTER_VISION_BRIDGE_API_KEY": "test-inherited-secret",
                    "YOUNG_ROUTER_DSH_VISION_ROUTER_CONFIG_JSON": '{"enabled":false}',
                    "YOUNG_ROUTER_VISION_ROUTER_CONFIG_JSON": '{"enabled":false}',
                },
            )
            environment = controller._runtime_env()

            self.assertEqual("49173", environment["LITELLM_PORT"])
            self.assertEqual("3", environment["LITELLM_NUM_WORKERS"])
            self.assertNotIn("LITELLM_CONFIG_WATCH_INTERVAL", environment)
            self.assertNotIn("LITELLM_CONFIG_WATCH_SETTLE_INTERVAL", environment)
            self.assertNotIn("YOUNG_ROUTER_VISION_BRIDGE_API_KEY", environment)
            self.assertEqual(
                json.loads(environment["YOUNG_ROUTER_DSH_VISION_ROUTER_CONFIG_JSON"]),
                {
                    "enabled": True,
                    "backend": "auto",
                    "freeFallback": True,
                    "timeoutSeconds": 45,
                    "maxTokens": 4096,
                    "providers": [],
                    "httpProviders": [],
                    "localOllama": {"enabled": False},
                    "localLmStudio": {"enabled": False},
                },
            )
            self.assertNotIn("YOUNG_ROUTER_VISION_ROUTER_CONFIG_JSON", environment)
            with mock.patch.object(controller, "_health", return_value=True):
                self.assertEqual("unknown", controller.status()["state"])

    def test_dsh_quick_runtime_settings_merge_into_json(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            domain = RuntimeSettingsDomain(root / "runtime-settings.env")
            json_key = "YOUNG_ROUTER_DSH_VISION_ROUTER_CONFIG_JSON"
            domain.dispatch(
                "set_setting",
                {
                    "key": json_key,
                    "value": json.dumps(
                        {
                            "enabled": True,
                            "backend": "api",
                            "freeFallback": True,
                            "timeoutSeconds": 9,
                            "maxTokens": 321,
                            "localOllama": {"enabled": False, "model": "custom-local"},
                        }
                    ),
                },
            )
            domain.dispatch("set_setting", {"key": "YOUNG_ROUTER_DSH_VISION_ROUTER_ENABLED", "value": "off"})
            domain.dispatch("set_setting", {"key": "YOUNG_ROUTER_DSH_VISION_ROUTER_BACKEND", "value": "local"})
            domain.dispatch("set_setting", {"key": "YOUNG_ROUTER_DSH_VISION_ROUTER_FREE_FALLBACK", "value": "off"})
            domain.dispatch("set_setting", {"key": "YOUNG_ROUTER_DSH_VISION_ROUTER_TIMEOUT_SECONDS", "value": "27"})
            domain.dispatch("set_setting", {"key": "YOUNG_ROUTER_DSH_VISION_ROUTER_MAX_TOKENS", "value": "2048"})
            domain.dispatch("set_setting", {"key": "YOUNG_ROUTER_DSH_VISION_ROUTER_LOCAL_OLLAMA_ENABLED", "value": "off"})
            domain.apply()

            environment = CoreServiceController(root)._runtime_env()
            merged = json.loads(environment[json_key])
            self.assertEqual(
                {
                    "enabled": False,
                    "backend": "local",
                    "freeFallback": False,
                    "timeoutSeconds": 27,
                    "maxTokens": 2048,
                    "localOllama": {"enabled": False, "model": "custom-local"},
                },
                merged,
            )
            self.assertNotIn("YOUNG_ROUTER_DSH_VISION_ROUTER_ENABLED", environment)
            self.assertNotIn("YOUNG_ROUTER_DSH_VISION_ROUTER_BACKEND", environment)

    def test_dsh_json_values_remain_when_quick_settings_are_unconfigured(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            domain = RuntimeSettingsDomain(root / "runtime-settings.env")
            json_key = "YOUNG_ROUTER_DSH_VISION_ROUTER_CONFIG_JSON"
            custom = {
                "enabled": False,
                "backend": "local",
                "freeFallback": False,
                "timeoutSeconds": 9,
                "maxTokens": 321,
                "localOllama": {"enabled": True, "model": "custom-local"},
            }
            domain.dispatch("set_setting", {"key": json_key, "value": json.dumps(custom)})
            domain.apply()

            environment = CoreServiceController(root)._runtime_env()
            self.assertEqual(custom, json.loads(environment[json_key]))

    def test_dsh_quick_inherit_values_restore_advanced_json(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            domain = RuntimeSettingsDomain(root / "runtime-settings.env")
            json_key = "YOUNG_ROUTER_DSH_VISION_ROUTER_CONFIG_JSON"
            custom = {
                "enabled": False,
                "backend": "api",
                "freeFallback": False,
                "timeoutSeconds": 13,
                "maxTokens": 513,
                "localOllama": {"enabled": True, "model": "custom-local"},
            }
            domain.dispatch("set_setting", {"key": json_key, "value": json.dumps(custom)})
            # Explicit values override JSON, including values that previously
            # collided with schema defaults.
            domain.dispatch("set_setting", {"key": "YOUNG_ROUTER_DSH_VISION_ROUTER_ENABLED", "value": "on"})
            domain.dispatch("set_setting", {"key": "YOUNG_ROUTER_DSH_VISION_ROUTER_TIMEOUT_SECONDS", "value": "45"})
            domain.dispatch("set_setting", {"key": "YOUNG_ROUTER_DSH_VISION_ROUTER_MAX_TOKENS", "value": "4096"})
            domain.dispatch("set_setting", {"key": "YOUNG_ROUTER_DSH_VISION_ROUTER_LOCAL_OLLAMA_ENABLED", "value": "off"})
            domain.apply()

            overridden = json.loads(CoreServiceController(root)._runtime_env()[json_key])
            self.assertTrue(overridden["enabled"])
            self.assertEqual(45, overridden["timeoutSeconds"])
            self.assertEqual(4096, overridden["maxTokens"])
            self.assertFalse(overridden["localOllama"]["enabled"])

            domain.dispatch("set_setting", {"key": "YOUNG_ROUTER_DSH_VISION_ROUTER_ENABLED", "value": "inherit"})
            domain.dispatch("set_setting", {"key": "YOUNG_ROUTER_DSH_VISION_ROUTER_TIMEOUT_SECONDS", "value": ""})
            domain.dispatch("set_setting", {"key": "YOUNG_ROUTER_DSH_VISION_ROUTER_MAX_TOKENS", "value": ""})
            domain.dispatch("set_setting", {"key": "YOUNG_ROUTER_DSH_VISION_ROUTER_LOCAL_OLLAMA_ENABLED", "value": "inherit"})
            domain.apply()

            inherited = json.loads(CoreServiceController(root)._runtime_env()[json_key])
            self.assertEqual(custom, inherited)

    def test_dsh_inherit_and_empty_quick_values_do_not_reach_proxy_environment(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            json_key = "YOUNG_ROUTER_DSH_VISION_ROUTER_CONFIG_JSON"
            config = '{"enabled":false,"timeoutSeconds":13}'
            encoded = base64.urlsafe_b64encode(config.encode("utf-8")).decode("ascii").rstrip("=")
            (root / "runtime-settings.env").write_text(
                f"{json_key}=base64:{encoded}\n"
                "YOUNG_ROUTER_DSH_VISION_ROUTER_ENABLED=inherit\n"
                "YOUNG_ROUTER_DSH_VISION_ROUTER_TIMEOUT_SECONDS=\n",
                encoding="utf-8",
            )

            environment = CoreServiceController(root)._runtime_env()
            self.assertEqual(json.loads(config), json.loads(environment[json_key]))
            self.assertNotIn("YOUNG_ROUTER_DSH_VISION_ROUTER_ENABLED", environment)
            self.assertNotIn("YOUNG_ROUTER_DSH_VISION_ROUTER_TIMEOUT_SECONDS", environment)

    def test_dsh_quick_controls_and_json_are_one_bidirectional_draft(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            domain = RuntimeSettingsDomain(root / "runtime-settings.env")
            config_key = "YOUNG_ROUTER_DSH_VISION_ROUTER_CONFIG_JSON"
            enabled_key = "YOUNG_ROUTER_DSH_VISION_ROUTER_ENABLED"
            backend_key = "YOUNG_ROUTER_DSH_VISION_ROUTER_BACKEND"

            fields = {item["key"]: item for item in domain.snapshot()["settings"]}
            self.assertEqual("on", fields[enabled_key]["value"])
            self.assertEqual("on", fields[enabled_key]["default"])
            self.assertNotIn("inherit", fields[enabled_key]["options"])

            domain.dispatch("set_setting", {"key": enabled_key, "value": "off"})
            quick_updated = json.loads(domain.trusted_secret_value("setting", config_key))
            self.assertFalse(quick_updated["enabled"])
            with self.assertRaisesRegex(DomainError, "Runtime settings are invalid"):
                domain.dispatch(
                    "set_setting",
                    {"key": "YOUNG_ROUTER_DSH_VISION_ROUTER_TIMEOUT_SECONDS", "value": "0"},
                )

            domain.stage_secret(
                "setting",
                config_key,
                json.dumps({"enabled": True, "backend": "local", "timeoutSeconds": 12}),
            )
            fields = {item["key"]: item for item in domain.snapshot()["settings"]}
            self.assertEqual("on", fields[enabled_key]["value"])
            self.assertEqual("local", fields[backend_key]["value"])
            self.assertEqual("12", fields["YOUNG_ROUTER_DSH_VISION_ROUTER_TIMEOUT_SECONDS"]["value"])

            domain.dispatch("clear_setting", {"key": "YOUNG_ROUTER_DSH_VISION_ROUTER_TIMEOUT_SECONDS"})
            cleared = json.loads(domain.trusted_secret_value("setting", config_key))
            self.assertNotIn("timeoutSeconds", cleared)

    def test_invalid_dsh_json_stops_runtime_environment_materialization(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "runtime-settings.env").write_text(
                "YOUNG_ROUTER_DSH_VISION_ROUTER_CONFIG_JSON=base64:not-valid-json\n"
                "YOUNG_ROUTER_DSH_VISION_ROUTER_ENABLED=0\n",
                encoding="utf-8",
            )
            controller = CoreServiceController(root)

            with self.assertRaisesRegex(RuntimeError, "Runtime settings are invalid"):
                controller._runtime_env()

            fallback = controller._runtime_env(strict=False)
            self.assertNotIn("YOUNG_ROUTER_DSH_VISION_ROUTER_CONFIG_JSON", fallback)
            self.assertNotIn("YOUNG_ROUTER_DSH_VISION_ROUTER_ENABLED", fallback)

    def test_codex_descendant_cleanup_uses_runtime_settings_value(self) -> None:
        key = "YOUNG_ROUTER_CODEX_DESCENDANT_CLEANUP"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            domain = RuntimeSettingsDomain(root / "runtime-settings.env")
            domain.dispatch("set_setting", {"key": key, "value": "0"})
            domain.apply()

            saved_off = CoreServiceController(root, environment={key: "1"})
            self.assertEqual("0", saved_off._runtime_env()[key])

            domain.dispatch("set_setting", {"key": key, "value": "1"})
            domain.apply()

            restored_default = CoreServiceController(root, environment={key: "0"})
            self.assertEqual("1", restored_default._runtime_env()[key])
            self.assertNotIn(key, (root / "runtime-settings.env").read_text(encoding="utf-8"))

    def test_image_generation_guidance_setting_is_exported_to_proxy(self) -> None:
        from young_router.core.runtime_settings_schema import IMAGE_GENERATION_GUIDANCE_ENABLED_KEY

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            domain = RuntimeSettingsDomain(root / "runtime-settings.env")
            domain.dispatch("set_setting", {"key": IMAGE_GENERATION_GUIDANCE_ENABLED_KEY, "value": "0"})
            domain.apply()

            disabled = CoreServiceController(root, environment={IMAGE_GENERATION_GUIDANCE_ENABLED_KEY: "1"})
            self.assertEqual("0", disabled._runtime_env()[IMAGE_GENERATION_GUIDANCE_ENABLED_KEY])

            domain.dispatch("set_setting", {"key": IMAGE_GENERATION_GUIDANCE_ENABLED_KEY, "value": "1"})
            domain.apply()
            restored_default = CoreServiceController(root, environment={IMAGE_GENERATION_GUIDANCE_ENABLED_KEY: "0"})
            self.assertEqual("1", restored_default._runtime_env()[IMAGE_GENERATION_GUIDANCE_ENABLED_KEY])
            self.assertNotIn(IMAGE_GENERATION_GUIDANCE_ENABLED_KEY, (root / "runtime-settings.env").read_text(encoding="utf-8"))

    def test_video_generation_guidance_setting_is_exported_to_proxy(self) -> None:
        from young_router.core.runtime_settings_schema import VIDEO_GENERATION_GUIDANCE_ENABLED_KEY

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            domain = RuntimeSettingsDomain(root / "runtime-settings.env")
            domain.dispatch("set_setting", {"key": VIDEO_GENERATION_GUIDANCE_ENABLED_KEY, "value": "0"})
            domain.apply()

            disabled = CoreServiceController(root, environment={VIDEO_GENERATION_GUIDANCE_ENABLED_KEY: "1"})
            self.assertEqual("0", disabled._runtime_env()[VIDEO_GENERATION_GUIDANCE_ENABLED_KEY])

            domain.dispatch("set_setting", {"key": VIDEO_GENERATION_GUIDANCE_ENABLED_KEY, "value": "1"})
            domain.apply()
            restored_default = CoreServiceController(root, environment={VIDEO_GENERATION_GUIDANCE_ENABLED_KEY: "0"})
            self.assertEqual("1", restored_default._runtime_env()[VIDEO_GENERATION_GUIDANCE_ENABLED_KEY])
            self.assertNotIn(VIDEO_GENERATION_GUIDANCE_ENABLED_KEY, (root / "runtime-settings.env").read_text(encoding="utf-8"))

    def test_agent_model_list_hide_generation_setting_is_exported_to_proxy(self) -> None:
        from young_router.core.runtime_settings_schema import AGENT_MODEL_LIST_HIDE_GENERATION_KEY

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            domain = RuntimeSettingsDomain(root / "runtime-settings.env")
            domain.dispatch("set_setting", {"key": AGENT_MODEL_LIST_HIDE_GENERATION_KEY, "value": "0"})
            domain.apply()

            disabled = CoreServiceController(root, environment={AGENT_MODEL_LIST_HIDE_GENERATION_KEY: "1"})
            self.assertEqual("0", disabled._runtime_env()[AGENT_MODEL_LIST_HIDE_GENERATION_KEY])

            domain.dispatch("set_setting", {"key": AGENT_MODEL_LIST_HIDE_GENERATION_KEY, "value": "1"})
            domain.apply()
            restored_default = CoreServiceController(root, environment={AGENT_MODEL_LIST_HIDE_GENERATION_KEY: "0"})
            self.assertEqual("1", restored_default._runtime_env()[AGENT_MODEL_LIST_HIDE_GENERATION_KEY])
            self.assertNotIn(AGENT_MODEL_LIST_HIDE_GENERATION_KEY, (root / "runtime-settings.env").read_text(encoding="utf-8"))

    def test_proxy_environment_loads_bundled_callback_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            controller = CoreServiceController(directory)
            environment = controller._runtime_env()
            core_root = Path(__file__).resolve().parents[1]

            self.assertEqual("1", environment["YOUNG_ROUTER_PROXY_PROCESS"])
            self.assertEqual("1", environment["YOUNG_ROUTER_TIMESTAMP_OUTPUT"])
            self.assertEqual(str(Path(directory) / "server.log"), environment["YOUNG_ROUTER_SERVICE_LOG"])
            self.assertEqual(str(Path(directory) / "recent-requests.jsonl"), environment["LITELLM_RECENT_REQUESTS_LOG"])
            self.assertEqual("true", environment["LITELLM_LOCAL_MODEL_COST_MAP"])
            self.assertEqual(str(controller.paths.recovery), environment["YOUNG_ROUTER_ROUTE_RECOVERY_STATE_FILE"])
            self.assertEqual(str(controller.paths.cooldowns), environment["YOUNG_ROUTER_DEPLOYMENT_COOLDOWN_FILE"])
            self.assertEqual(str(core_root), environment["LITELLM_TEMPLATE_ROOT"])
            self.assertEqual(str(core_root), environment["PYTHONPATH"].split(os.pathsep)[0])
            self.assertTrue((core_root / "sitecustomize.py").is_file())

    def test_explicit_controller_port_overrides_persisted_runtime_port(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            settings = Path(directory) / "runtime-settings.env"
            settings.write_text("LITELLM_PORT=4000\n", encoding="utf-8")
            controller = CoreServiceController(
                directory,
                environment={"LITELLM_PORT": "44001"},
            )

            self.assertEqual("44001", controller._runtime_env()["LITELLM_PORT"])

    def test_staged_runtime_config_restates_a_retired_reference(self) -> None:
        # Staging copies the source document verbatim, so a document written
        # before the WorkBuddy rename hands the proxy an ``os.environ/`` name
        # this build no longer publishes.  The child then resolves that base to
        # nothing and the provider's routes answer into an empty address, while
        # the pane -- which reads through the loader -- shows the provider as
        # fine.  The staged copy must carry the name that exists, and the source
        # file must be left for the next save to restate.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            controller = CoreServiceController(root)
            runtime = root / ".litellm-runtime"
            runtime.mkdir(parents=True)
            source = textwrap.dedent(
                """
                providers:
                  wbi:
                    api_base: "os.environ/YOUNG_ROUTER_WORKBUDDY_AI_BASE"
                    api_keys:
                      - name: workbuddy-local
                        value: "os.environ/YOUNG_ROUTER_WORKBUDDY_AI_KEY"
                    x-young-router-provider-auth: {kind: workbuddy_ai_login, credential_ref: provider-auth-b}
                model_list:
                  - model_name: wbi-model
                    litellm_params:
                      model: openai/workbuddy-local
                      api_base: "os.environ/YOUNG_ROUTER_WORKBUDDY_AI_BASE"
                      api_key: "os.environ/YOUNG_ROUTER_WORKBUDDY_AI_KEY"
                    model_info: {provider: wbi, auth_kind: workbuddy_ai_login, model_enabled: true}
                """
            ).lstrip()
            (runtime / "config.yaml").write_text(source, encoding="utf-8")

            controller._stage_runtime_config()

            staged = yaml.safe_load(
                (runtime / "config.yaml").read_text(encoding="utf-8")
            )
            self.assertEqual(
                "os.environ/YOUNG_ROUTER_WORKBUDDY_GLOBAL_BASE",
                staged["providers"]["wbi"]["api_base"],
            )
            self.assertEqual(
                "os.environ/YOUNG_ROUTER_WORKBUDDY_GLOBAL_KEY",
                staged["providers"]["wbi"]["api_keys"][0]["value"],
            )
            params = staged["model_list"][0]["litellm_params"]
            self.assertEqual(
                "os.environ/YOUNG_ROUTER_WORKBUDDY_GLOBAL_BASE", params["api_base"]
            )
            self.assertEqual(
                "os.environ/YOUNG_ROUTER_WORKBUDDY_GLOBAL_KEY", params["api_key"]
            )

    def test_staged_runtime_config_moves_retry_counts_into_the_policy(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            controller = CoreServiceController(root)
            # The document the editor writes *is* the configuration; there is
            # no second file for staging to prefer or ignore.
            runtime = root / ".litellm-runtime"
            runtime.mkdir(parents=True)
            (runtime / "config.yaml").write_text(
                textwrap.dedent(
                    """
                    model_list: []
                    router_settings:
                      num_retries: 2
                      retry_policy:
                        TimeoutErrorRetries: 2
                      RateLimitErrorRetries: 8
                      InternalServerErrorRetries: 2
                      fallbacks:
                        - first-model:
                            - second-model
                    """
                ).lstrip(),
                encoding="utf-8",
            )

            controller._stage_runtime_config()

            staged = yaml.safe_load(
                (root / ".litellm-runtime" / "config.yaml").read_text(encoding="utf-8")
            )
            self.assertEqual(2, staged["router_settings"]["num_retries"])
            self.assertEqual(
                {
                    "TimeoutErrorRetries": 2,
                    "RateLimitErrorRetries": 8,
                    "InternalServerErrorRetries": 2,
                },
                staged["router_settings"]["retry_policy"],
            )
            self.assertEqual(
                [{"first-model": ["second-model"]}],
                staged["router_settings"]["fallbacks"],
            )

    def test_staged_runtime_config_is_a_byte_copy_without_misplaced_counts(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            controller = CoreServiceController(root)
            runtime = root / ".litellm-runtime"
            runtime.mkdir(parents=True)
            source = runtime / "config.yaml"
            source.write_text(
                textwrap.dedent(
                    """
                    model_list: []
                    router_settings:
                      retry_policy:
                        RateLimitErrorRetries: 8
                    """
                ).lstrip(),
                encoding="utf-8",
            )
            before = source.read_bytes()

            controller._stage_runtime_config()

            # Nothing to move, so the staged copy is the source byte for byte.
            self.assertEqual(
                before,
                (root / ".litellm-runtime" / "config.yaml").read_bytes(),
            )

    def test_a_restage_with_nothing_to_change_leaves_the_document_alone(self) -> None:
        """An unchanged restage must not move the timestamp an edit is read from.

        The staged document and the provider editor's document are the same
        file, and the client-model watcher reloads the proxy when that file's
        timestamp moves.  A restage that rewrote identical bytes therefore read
        as an edit by somebody else, queued a reload, and that reload's own
        restage moved it again -- back-to-back worker replacements while every
        window stayed on 启动中.  The write is skipped when there is nothing to
        write, so the watcher is not told about a change nobody made.
        """

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runtime = root / ".litellm-runtime"
            runtime.mkdir(parents=True)
            document = runtime / "config.yaml"
            document.write_text("model_list: []\n", encoding="utf-8")
            before = document.read_bytes()
            # A timestamp far enough in the past that a replacement cannot be
            # mistaken for the same value on a coarse filesystem clock.
            os.utime(document, (1_600_000_000, 1_600_000_000))
            stamped = document.stat().st_mtime_ns

            CoreServiceController(root)._stage_runtime_config()

            self.assertEqual(before, document.read_bytes())
            self.assertEqual(stamped, document.stat().st_mtime_ns)

    def test_a_restage_stages_the_document_the_provider_editor_writes(self) -> None:
        """Staging reads the editor's document, never a stale sibling beside it.

        The retired root-level document is not a candidate.  It used to be one:
        staging preferred ``<root>/config.yaml`` when it existed, so a provider
        the user deleted came back on the next restart.  The root-level file now
        has no reader at all, and this test keeps it that way.
        """

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runtime = root / ".litellm-runtime"
            runtime.mkdir(parents=True)
            committed = runtime / "config.yaml"
            committed.write_text(
                textwrap.dedent(
                    """
                    providers:
                      kept: &kept_provider
                        api_base: "https://kept.example/v1"
                    model_list: []
                    """
                ).lstrip(),
                encoding="utf-8",
            )
            # The stale sibling still names a provider the user deleted.  It is
            # the file the packaged defaults made the old staging read.
            (root / "config.yaml").write_text(
                textwrap.dedent(
                    """
                    providers:
                      kept: &kept_provider
                        api_base: "https://kept.example/v1"
                      deleted: &deleted_provider
                        api_base: "https://deleted.example/v1"
                    model_list: []
                    """
                ).lstrip(),
                encoding="utf-8",
            )

            controller = CoreServiceController(root)
            self.assertEqual(committed, _provider_config_source(controller.paths))
            controller._stage_runtime_config()

            staged = committed.read_text(encoding="utf-8")
            self.assertIn("kept:", staged)
            self.assertNotIn("deleted:", staged)

    def test_service_start_appends_proxy_output_to_service_log(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            controller = CoreServiceController(directory)
            process = mock.Mock(pid=4814)
            process.poll.return_value = None
            with mock.patch.object(controller, "status", return_value={"state": "stopped"}), mock.patch.object(
                controller, "_stage_runtime_config"
            ), mock.patch.object(
                controller, "_runtime_env", return_value={"LITELLM_PORT": "4000", "LITELLM_NUM_WORKERS": "1"}
            ), mock.patch.object(controller, "_write_owner_record"), mock.patch.object(
                controller, "_health", return_value=True
            ), mock.patch(
                "young_router.core.operations.atomic_write_text"
            ), mock.patch("young_router.core.operations.subprocess.Popen", return_value=process) as popen:
                controller.start()

            service_log = Path(directory) / "server.log"
            self.assertTrue(service_log.exists())
            self.assertIs(popen.call_args.kwargs["stderr"], subprocess.STDOUT)
            self.assertEqual(str(service_log), popen.call_args.kwargs["stdout"].name)

    def test_relocated_core_resolves_the_owned_callback_from_pythonpath(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            package = root / "young_router"
            package.mkdir()
            (package / "__init__.py").write_text("", encoding="utf-8")
            (package / "callbacks.py").write_text("value = 'portable'\n", encoding="utf-8")
            (root / "sitecustomize.py").write_text(
                (Path(__file__).resolve().parents[1] / "sitecustomize.py").read_text(encoding="utf-8"),
                encoding="utf-8",
            )
            runtime = root / "runtime"
            runtime.mkdir()
            (runtime / "config.yaml").write_text("model_list: []\n", encoding="utf-8")
            environment = os.environ.copy()
            environment.update(
                {
                    "YOUNG_ROUTER_PROXY_PROCESS": "1",
                    "PYTHONPATH": str(root),
                }
            )
            # The runner's own interpreter when it named one: the bundled
            # runtime's ``bin/python`` puts the runtime's ``site-packages`` on
            # PYTHONPATH before it execs the real interpreter, so launching
            # ``sys.executable`` here would leave the child without LiteLLM and
            # skip a test that only ever meant to check the callback import.
            selected = os.environ.get("LITELLM_TEST_PYTHON", "").strip()
            interpreter = selected if selected and Path(selected).exists() else sys.executable
            completed = subprocess.run(
                [
                    interpreter,
                    "-c",
                    (
                        "from litellm.proxy.types_utils.utils import get_instance_fn; "
                        "print(get_instance_fn('young_router.callbacks.value', "
                        "config_file_path='config.yaml'))"
                    ),
                ],
                cwd=runtime,
                env=environment,
                text=True,
                capture_output=True,
                check=False,
            )

            if completed.returncode != 0 and "No module named 'litellm'" in completed.stderr:
                self.skipTest("litellm is not installed for this Python")
            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertEqual("portable", completed.stdout.strip())

    def test_owner_record_requires_the_current_core_identity(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            controller = CoreServiceController(directory)
            controller.paths.pid.parent.mkdir(parents=True, exist_ok=True)
            controller.paths.pid.write_text("4242\n", encoding="utf-8")
            controller.paths.owner.write_text(
                json.dumps(
                    {
                        "version": 2,
                        "pid": 4242,
                        "identity": "synthetic-process-identity",
                        "token": "synthetic-service-owner-token-1234567890",
                        "core_pid": 4343,
                        "core_identity": "synthetic-core-identity",
                    }
                ),
                encoding="utf-8",
            )

            with mock.patch.object(
                controller, "_recorded_pid", return_value=4242
            ), mock.patch.object(controller, "_core_identity", return_value=(4343, "synthetic-core-identity")):
                self.assertEqual(4242, controller._pid())
            with mock.patch.object(
                controller, "_recorded_pid", return_value=4242
            ), mock.patch.object(controller, "_core_identity", return_value=(4444, "replacement-core-identity")):
                self.assertIsNone(controller._pid())

    @unittest.skipIf(os.name == "nt", "the fixture uses POSIX signals")
    def test_controller_reclaims_only_a_verified_orphan_proxy(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            first = CoreServiceController(directory)
            token = "synthetic-service-owner-token-1234567890"
            environment = os.environ.copy()
            environment["YOUNG_ROUTER_SERVICE_OWNER_TOKEN"] = token
            process = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(30)"],
                env=environment,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )

            def cleanup() -> None:
                if process.poll() is None:
                    try:
                        os.killpg(process.pid, 9)
                    except OSError:
                        process.kill()
                process.wait(timeout=2)

            self.addCleanup(cleanup)
            first._write_owner_record(process, token)
            first.paths.pid.write_text(f"{process.pid}\n", encoding="utf-8")

            replacement = CoreServiceController(directory)
            record = first._read_owner_record()
            self.assertIsNotNone(record)
            assert record is not None

            self.assertEqual(0o600, stat.S_IMODE(replacement.paths.owner.stat().st_mode))
            with mock.patch.object(
                replacement, "_core_identity", return_value=(record.core_pid + 1, "replacement-core-identity")
            ), mock.patch.object(replacement, "_recorded_pid", return_value=process.pid), mock.patch.object(
                replacement, "_process_identity", side_effect=lambda pid: (
                    record.identity if pid == process.pid else record.core_identity if pid == record.core_pid else None
                )
            ):
                self.assertIsNone(replacement._pid())
                self.assertIsNone(replacement._recorded_proxy_is_orphaned())
            with mock.patch.object(
                replacement, "_core_identity", return_value=(record.core_pid + 1, "replacement-core-identity")
            ), mock.patch.object(replacement, "_process_identity", side_effect=lambda pid: (
                record.identity if pid == process.pid else None
            )), mock.patch.object(replacement, "_posix_process_has_token", return_value=True):
                self.assertEqual(process.pid, replacement._recorded_proxy_is_orphaned())

    def test_stop_preserves_another_core_ownership_record(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            controller = CoreServiceController(directory)
            controller.paths.pid.parent.mkdir(parents=True, exist_ok=True)
            controller.paths.pid.write_text("4242\n", encoding="utf-8")
            controller.paths.owner.write_text("owner\n", encoding="utf-8")

            with mock.patch.object(controller, "_pid", return_value=None), mock.patch.object(
                controller, "status", return_value={"state": "unknown"}
            ) as status:
                result = controller.stop()

            self.assertEqual({"state": "unknown"}, result)
            status.assert_called_once_with()
            self.assertEqual("4242\n", controller.paths.pid.read_text(encoding="utf-8"))
            self.assertEqual("owner\n", controller.paths.owner.read_text(encoding="utf-8"))

    def test_verified_orphan_projects_as_stopped_for_normal_recovery(self) -> None:
        controller = CoreServiceController("/tmp/unused-runtime")

        with mock.patch.object(controller, "_pid", return_value=None), mock.patch.object(
            controller, "_health", return_value=True
        ), mock.patch.object(controller, "_recorded_proxy_is_orphaned", return_value=4242):
            self.assertEqual("stopped", controller.status()["state"])

    def test_a_host_port_outranks_a_document_that_states_another_one(self) -> None:
        """The vhost and the health probe name a number; the document cannot.

        A gateway publishes its port in its reverse proxy and its probe, so a
        stored value (or one that arrived over WebDAV) must not move the
        listener those two already point at.  The pane states the same number
        for the same reason, and refuses to store a competing one: a value that
        sits inert in the document reads as a change that happened.
        """

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "config.yaml"
            config.write_text("general_settings:\n  master_key: sk-young-router\n", encoding="utf-8")
            (root / "runtime-settings.env").write_text("LITELLM_PORT=12390\n", encoding="utf-8")

            with mock.patch.dict(
                "os.environ", {"YOUNG_ROUTER_HOST_PROFILE": "gateway", "LITELLM_PORT": "4401"}
            ):
                environment = CoreServiceController(root)._runtime_env()
                self.assertEqual("4401", environment["LITELLM_PORT"])
                domain = RuntimeSettingsDomain(root / "runtime-settings.env", config_path=config)
                field = next(item for item in domain.snapshot()["settings"] if item["id"] == "LITELLM_PORT")
                self.assertEqual("4401", field["value"])
                self.assertTrue(field["host_stated"])
                with self.assertRaisesRegex(DomainError, "host states its port"):
                    domain.dispatch("set_setting", {"key": "LITELLM_PORT", "value": "5000"})

            # A desktop publishes nothing, so there the setting is the only
            # writer and the pane keeps offering it.
            with mock.patch.dict("os.environ", {}, clear=False):
                os.environ.pop("YOUNG_ROUTER_HOST_PROFILE", None)
                self.assertEqual("12390", CoreServiceController(root)._runtime_env()["LITELLM_PORT"])
                desktop = RuntimeSettingsDomain(root / "runtime-settings.env", config_path=config)
                field = next(item for item in desktop.snapshot()["settings"] if item["id"] == "LITELLM_PORT")
                self.assertEqual("12390", field["value"])
                self.assertFalse(field["host_stated"])
                desktop.dispatch("set_setting", {"key": "LITELLM_PORT", "value": "5000"})

    def test_a_host_refuses_an_occupied_port_instead_of_stepping_forward(self) -> None:
        """Landing on the next free port is a 502 that every pane calls running."""

        with tempfile.TemporaryDirectory() as directory:
            controller = CoreServiceController(directory)
            with mock.patch.object(controller, "status", return_value={"state": "stopped"}), mock.patch.object(
                controller, "_stage_runtime_config"
            ), mock.patch.object(
                controller, "_runtime_env", return_value={"LITELLM_PORT": "4401", "LITELLM_HEALTH_WAIT_SECONDS": "1"}
            ), mock.patch.dict(
                "os.environ", {"YOUNG_ROUTER_HOST_PROFILE": "gateway", "LITELLM_PORT": "4401"}
            ), mock.patch.object(
                controller, "_port_available", return_value=False
            ), mock.patch(
                "young_router.core.operations.subprocess.Popen"
            ) as popen:
                with self.assertRaisesRegex(RuntimeError, "occupied: 4401"):
                    controller.start()
            popen.assert_not_called()

    def test_a_desktop_refuses_an_occupied_port_too(self) -> None:
        """The configured port is not negotiable anywhere, so no start moves.

        Stepping forward was never a host-only problem: the client files point
        at the number the user chose, so a proxy on the next free port answers
        nobody (measured 2026-11-04: a leftover proxy on 12390 while the install
        had moved to 12391).
        """

        with tempfile.TemporaryDirectory() as directory:
            controller = CoreServiceController(directory)
            with mock.patch.object(controller, "status", return_value={"state": "stopped"}), mock.patch.object(
                controller, "_stage_runtime_config"
            ), mock.patch.object(
                controller, "_runtime_env", return_value={"LITELLM_PORT": "12390", "LITELLM_HEALTH_WAIT_SECONDS": "1"}
            ), mock.patch.dict(os.environ, {}, clear=False), mock.patch.object(
                controller, "_port_available", return_value=False
            ) as preflight, mock.patch(
                "young_router.core.operations.subprocess.Popen"
            ) as popen:
                os.environ.pop("YOUNG_ROUTER_HOST_PROFILE", None)
                os.environ.pop("LITELLM_PORT", None)
                with self.assertRaisesRegex(RuntimeError, "occupied: 12390"):
                    controller.start()
            preflight.assert_called_once()
            popen.assert_not_called()

    def test_status_reports_the_port_another_program_holds(self) -> None:
        """The pane's reclaim control is Core's fact, not a guessed state."""

        with tempfile.TemporaryDirectory() as directory:
            controller = CoreServiceController(directory)
            with mock.patch.object(controller, "_pid", return_value=None), mock.patch.object(
                controller, "_health", return_value=False
            ), mock.patch.object(controller, "_recorded_proxy_is_orphaned", return_value=None), mock.patch.object(
                controller, "_port_available", return_value=False
            ), mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("YOUNG_ROUTER_HOST_PROFILE", None)
                os.environ.pop("LITELLM_PORT", None)
                status = controller.status(force=True)
            self.assertEqual("stopped", status["state"])
            self.assertEqual({"port": 12390}, status["port_conflict"])

    def test_status_keeps_no_port_conflict_while_the_port_is_free(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            controller = CoreServiceController(directory)
            with mock.patch.object(controller, "_pid", return_value=None), mock.patch.object(
                controller, "_health", return_value=False
            ), mock.patch.object(controller, "_recorded_proxy_is_orphaned", return_value=None), mock.patch.object(
                controller, "_port_available", return_value=True
            ):
                self.assertNotIn("port_conflict", controller.status(force=True))

    def test_status_never_calls_the_owns_proxy_a_port_conflict(self) -> None:
        """A proxy of this installation holds its own port; that is not a conflict."""

        with tempfile.TemporaryDirectory() as directory:
            controller = CoreServiceController(directory)
            with mock.patch.object(controller, "_pid", return_value=4819), mock.patch.object(
                controller, "_health", return_value=False
            ), mock.patch.object(controller, "_recorded_proxy_within_startup_grace", return_value=True), mock.patch.object(
                controller, "_port_available", return_value=False
            ) as preflight:
                status = controller.status(force=True)
            self.assertEqual("starting", status["state"])
            self.assertNotIn("port_conflict", status)
            preflight.assert_not_called()

    def test_reclaiming_the_port_ends_the_holder_then_starts(self) -> None:
        """The button's whole action: end what holds the port, serve on it."""

        with tempfile.TemporaryDirectory() as directory:
            controller = CoreServiceController(directory)
            signals: list[tuple[int, int]] = []
            released = {"now": False}

            def available(_port: int, _address: str) -> bool:
                return released["now"]

            def send(pid: int, number: int) -> None:
                signals.append((pid, number))
                released["now"] = True

            with mock.patch.object(controller, "_pid", return_value=None), mock.patch.object(
                controller, "_listening_pids", return_value=[4242]
            ), mock.patch.object(controller, "_port_available", side_effect=available), mock.patch.object(
                controller, "_inherited_gateway_socket", return_value=None
            ), mock.patch("young_router.core.operations.os.kill", side_effect=send), mock.patch.object(
                controller, "start", return_value={"state": "running", "port": 12390}
            ) as start:
                result = controller.reclaim_port()
            self.assertEqual("running", result["state"])
            self.assertEqual([(4242, operations_module.signal.SIGTERM)], signals)
            start.assert_called_once_with()

    def test_reclaiming_a_free_port_only_starts(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            controller = CoreServiceController(directory)
            with mock.patch.object(controller, "_pid", return_value=None), mock.patch.object(
                controller, "_inherited_gateway_socket", return_value=None
            ), mock.patch.object(controller, "_port_available", return_value=True), mock.patch.object(
                controller, "_listening_pids"
            ) as pids, mock.patch("young_router.core.operations.os.kill") as kill, mock.patch.object(
                controller, "start", return_value={"state": "running", "port": 12390}
            ) as start:
                controller.reclaim_port()
            pids.assert_not_called()
            kill.assert_not_called()
            start.assert_called_once_with()

    def test_reclaiming_leaves_the_owned_proxy_alone(self) -> None:
        """A proxy of this installation owns the port; 重启服务 is its control."""

        with tempfile.TemporaryDirectory() as directory:
            controller = CoreServiceController(directory)
            with mock.patch.object(controller, "_pid", return_value=4819), mock.patch.object(
                controller, "_listening_pids"
            ) as pids, mock.patch("young_router.core.operations.os.kill") as kill, mock.patch.object(
                controller, "status", return_value={"state": "running", "port": 12390}
            ), mock.patch.object(controller, "start") as start:
                result = controller.reclaim_port()
            self.assertEqual("running", result["state"])
            pids.assert_not_called()
            kill.assert_not_called()
            start.assert_not_called()

    def test_reclaiming_a_port_it_cannot_name_is_an_error_not_a_restart(self) -> None:
        """No tool answered, or one answered "nothing" on a held port.

        Both leave nothing to end, and a start would only refuse again, so the
        action states the port instead of pretending it repaired anything.
        """

        for answer in (None, []):
            with tempfile.TemporaryDirectory() as directory:
                controller = CoreServiceController(directory)
                with mock.patch.object(controller, "_pid", return_value=None), mock.patch.object(
                    controller, "_inherited_gateway_socket", return_value=None
                ), mock.patch.object(controller, "_port_available", return_value=False), mock.patch.object(
                    controller, "_listening_pids", return_value=answer
                ), mock.patch("young_router.core.operations.os.kill") as kill, mock.patch.object(
                    controller, "start"
                ) as start:
                    with self.assertRaisesRegex(RuntimeError, "could not be identified"):
                        controller.reclaim_port()
                kill.assert_not_called()
                start.assert_not_called()

    def test_a_start_refused_by_an_occupied_port_names_that_reason(self) -> None:
        """The pane says "port occupied" in its own language, not Core's English."""

        with tempfile.TemporaryDirectory() as directory, mock.patch(
            "young_router.core.operations.CoreServiceController"
        ) as controller_type:
            config = Path(directory) / "config.yaml"
            config.write_text("providers: {}\nmodel_list: []\n", encoding="utf-8")
            controller = controller_type.return_value
            controller.status.return_value = {"state": "stopped"}

            def dispatch(operation: str) -> dict[str, object]:
                if operation == "start":
                    raise operations_module.PortUnavailable(12390)
                return {"state": "stopped", "port_conflict": {"port": 12390}}

            controller.dispatch.side_effect = dispatch
            core = CoreStore.with_default_domains(runtime_root=directory, config_path=config)
            with self.assertRaises(CoreError) as raised:
                core.dispatch({"type": "service.start"})
        self.assertEqual("port_occupied", raised.exception.code)

    def test_a_host_launches_on_the_port_it_states(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            controller = CoreServiceController(directory)
            process = mock.Mock()
            process.pid = 4242
            process.poll.return_value = None
            with mock.patch.object(
                controller, "status", side_effect=[{"state": "stopped"}, {"state": "running", "port": 4401}]
            ), mock.patch.object(controller, "_stage_runtime_config"), mock.patch.object(
                controller, "_runtime_env", return_value={"LITELLM_PORT": "12390", "LITELLM_HEALTH_WAIT_SECONDS": "1"}
            ), mock.patch.dict(
                "os.environ", {"YOUNG_ROUTER_HOST_PROFILE": "gateway", "LITELLM_PORT": "4401", "YOUNG_ROUTER_PROXY_BIND": "0.0.0.0"}
            ), mock.patch.object(
                controller, "_port_available", return_value=True
            ) as preflight, mock.patch.object(
                controller, "_write_owner_record"
            ), mock.patch.object(
                controller, "_health", return_value=True
            ), mock.patch(
                "young_router.core.operations.subprocess.Popen", return_value=process
            ) as popen:
                controller.start()
            command = popen.call_args[0][0]
            address = "127.0.0.1" if os.name == "nt" else "0.0.0.0"
            preflight.assert_called_once_with(4401, address)
            self.assertEqual(address, command[command.index("--host") + 1])
            self.assertEqual("4401", command[command.index("--port") + 1])
            self.assertEqual("4401", popen.call_args[1]["env"]["LITELLM_PORT"])

    def test_unhealthy_start_cleans_the_owned_process_group(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            controller = CoreServiceController(directory)
            controller.paths.pid.parent.mkdir(parents=True, exist_ok=True)
            process = mock.Mock()
            process.pid = 4242
            process.poll.return_value = None
            controller.paths.pid.write_text("4242\n", encoding="utf-8")
            controller.paths.owner.write_text("owner\n", encoding="utf-8")

            with mock.patch.object(controller, "status", side_effect=[{"state": "stopped"}]), mock.patch.object(
                controller, "_stage_runtime_config"
            ), mock.patch.object(controller, "_runtime_env", return_value={"LITELLM_HEALTH_WAIT_SECONDS": "1"}), mock.patch.object(
                controller, "_port_available", return_value=True
            ), mock.patch.object(
                controller, "_configured_port", return_value=4000
            ), mock.patch(
                "young_router.core.operations.subprocess.Popen", return_value=process
            ), mock.patch.object(controller, "_write_owner_record"), mock.patch.object(
                controller, "_health", return_value=False
            ), mock.patch.object(controller, "_stop_process_group") as stop_group, mock.patch(
                "young_router.core.operations.time.sleep"
            ), mock.patch(
                "young_router.core.operations.time.monotonic", side_effect=[0, 0, 2]
            ):
                with self.assertRaisesRegex(RuntimeError, "did not become healthy: timeout"):
                    controller.start()

            stop_group.assert_called_once_with(4242)
            self.assertFalse(controller.paths.pid.exists())
            self.assertFalse(controller.paths.owner.exists())

    def test_health_wait_upper_bound_matches_the_runtime_settings_schema(self) -> None:
        from young_router.core.operations import MAX_SERVICE_HEALTH_WAIT_SECONDS
        from young_router.core.runtime_settings_schema import runtime_settings_metadata

        setting = next(
            item
            for item in runtime_settings_metadata()
            if item["key"] == "LITELLM_HEALTH_WAIT_SECONDS"
        )
        # The start/restart health loop must honor the documented range; a
        # narrower hardcoded cap made every value above the cap redundant.
        self.assertEqual(float(setting["maximum"]), MAX_SERVICE_HEALTH_WAIT_SECONDS)

    def test_start_recovers_a_recorded_zombie_proxy_without_a_listener(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            controller = CoreServiceController(directory)
            controller.paths.pid.parent.mkdir(parents=True, exist_ok=True)
            replacement = mock.Mock()
            replacement.pid = 9999
            replacement.poll.return_value = None
            controller.paths.pid.write_text("4242\n", encoding="utf-8")
            controller.paths.owner.write_text("owner\n", encoding="utf-8")

            with mock.patch.object(
                controller,
                "status",
                side_effect=[{"state": "unhealthy"}, {"state": "stopped"}, {"state": "running"}],
            ), mock.patch.object(controller, "_recorded_pid", return_value=4242), mock.patch.object(
                controller, "_health_refused", return_value=True
            ), mock.patch.object(
                controller, "_stop_process_group"
            ) as stop_group, mock.patch.object(
                controller, "_stage_runtime_config"
            ), mock.patch.object(
                controller, "_runtime_env", return_value={"LITELLM_HEALTH_WAIT_SECONDS": "1"}
            ), mock.patch.object(controller, "_configured_port", return_value=4000), mock.patch(
                "young_router.core.operations.subprocess.Popen", return_value=replacement
            ), mock.patch.object(controller, "_write_owner_record"), mock.patch.object(
                controller, "_health", return_value=True
            ):
                controller.start()

            stop_group.assert_called_once_with(4242)
            self.assertEqual("9999\n", controller.paths.pid.read_text(encoding="utf-8"))

    def test_start_does_not_kill_a_busy_unhealthy_proxy(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            controller = CoreServiceController(directory)
            with mock.patch.object(
                controller,
                "status",
                side_effect=[{"state": "unhealthy"}],
            ), mock.patch.object(controller, "_recorded_pid", return_value=4242), mock.patch.object(
                controller, "_health_refused", return_value=False
            ), mock.patch.object(controller, "_stop_process_group") as stop_group:
                with self.assertRaisesRegex(RuntimeError, "already active"):
                    controller.start()

            stop_group.assert_not_called()

    def test_start_failure_clears_partial_ownership_files(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            controller = CoreServiceController(directory)
            controller.paths.pid.parent.mkdir(parents=True, exist_ok=True)
            controller.paths.pid.write_text("4242\n", encoding="utf-8")
            controller.paths.owner.write_text("owner\n", encoding="utf-8")
            process = mock.Mock(pid=4242)
            process.poll.return_value = None  # A live child, not a startup exit.

            with mock.patch.object(controller, "status", return_value={"state": "stopped"}), mock.patch.object(
                controller, "_stage_runtime_config"
            ), mock.patch.object(controller, "_runtime_env", return_value={}), mock.patch.object(
                controller, "_configured_port", return_value=4000
            ), mock.patch(
                "young_router.core.operations.subprocess.Popen", return_value=process
            ), mock.patch.object(
                controller, "_write_owner_record", side_effect=PersistenceError("write failed")
            ), mock.patch.object(controller, "_stop_process_group") as stop_group:
                with self.assertRaisesRegex(RuntimeError, "could not start"):
                    controller.start()

            stop_group.assert_called_once_with(4242)
            self.assertFalse(controller.paths.pid.exists())
            self.assertFalse(controller.paths.owner.exists())

    @unittest.skipIf(os.name == "nt", "the fixture uses POSIX process metadata")
    def test_controller_rejects_forged_or_reused_pid_record(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            controller = CoreServiceController(directory)
            token = "synthetic-service-owner-token-1234567890"
            environment = os.environ.copy()
            environment["YOUNG_ROUTER_SERVICE_OWNER_TOKEN"] = token
            process = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(30)"],
                env=environment,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )

            def cleanup() -> None:
                if process.poll() is None:
                    process.kill()
                process.wait(timeout=2)

            self.addCleanup(cleanup)
            identity = controller._process_identity(process.pid)
            self.assertIsNotNone(identity)
            controller.paths.pid.parent.mkdir(parents=True, exist_ok=True)
            controller.paths.pid.write_text(f"{process.pid}\n", encoding="utf-8")
            controller.paths.owner.write_text(
                json.dumps(
                    {
                        "version": 2,
                        "pid": process.pid,
                        "identity": identity,
                        "token": "different-synthetic-owner-token-12345",
                        "core_pid": os.getpid(),
                        "core_identity": controller._process_identity(os.getpid()),
                    }
                ),
                encoding="utf-8",
            )

            self.assertIsNone(controller._pid())

            controller.paths.owner.write_text(
                json.dumps(
                    {
                        "version": 2,
                        "pid": process.pid,
                        "identity": "posix-lstart-sha256:" + "0" * 64,
                        "token": token,
                        "core_pid": os.getpid(),
                        "core_identity": controller._process_identity(os.getpid()),
                    }
                ),
                encoding="utf-8",
            )
            self.assertIsNone(controller._pid())

    def test_core_file_package_uses_existing_format_and_stages_import(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "config.yaml"
            settings = root / "runtime-settings.env"
            package = root / "package.json"
            config.write_text(textwrap.dedent(PROVIDER_CONFIG).lstrip(), encoding="utf-8")
            settings.write_text("LITELLM_PORT=4100\n", encoding="utf-8")
            core = CoreStore(domains=[ProvidersModelsDomain(config), RuntimeSettingsDomain(settings)])

            export_token = core.file_capabilities.register(package, "export")
            exported = core.export(["providers_models", "runtime"], destination_token=export_token)
            payload = json.loads(package.read_text(encoding="utf-8"))

            self.assertEqual("young-router-configuration-package", payload["format"])
            self.assertEqual(2, exported["section_count"])
            self.assertNotIn("replace-me-secret", json.dumps(exported))
            import_token = core.file_capabilities.register(package, "import")
            prepared = core.prepare_import(source_token=import_token, revision=core.revision)
            imported = core.import_package(
                package=prepared.package,
                sections=["providers_models", "runtime"],
                revision=prepared.revision,
            )
            self.assertEqual(["providers_models", "runtime"], imported["draft_domains"])
            self.assertFalse(imported["preview"]["providers_models"]["will_replace_draft"])
            self.assertFalse(imported["preview"]["runtime"]["will_replace_draft"])

    def test_preview_detects_a_single_domain_file_before_staging(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "config.yaml"
            settings = root / "runtime-settings.env"
            config.write_text(textwrap.dedent(PROVIDER_CONFIG).lstrip(), encoding="utf-8")
            settings.write_text("LITELLM_PORT=4100\n", encoding="utf-8")
            core = CoreStore(domains=[ProvidersModelsDomain(config), RuntimeSettingsDomain(settings)])
            provider_file = root / "providers.json"
            core.export(
                ["providers_models"],
                destination_token=core.file_capabilities.register(provider_file, "export"),
            )

            import_token = core.file_capabilities.register(provider_file, "import")
            prepared = core.prepare_import(source_token=import_token, revision=core.revision)
            self.assertEqual(("providers_models",), prepared.detected_sections)
            self.assertEqual(
                {"providers_models": {"available": True, "will_replace_draft": False}},
                dict(prepared.preview),
            )
            result = core.import_package(
                package=prepared.package,
                sections=["providers_models"],
                revision=prepared.revision,
            )

            self.assertEqual(["providers_models"], result["draft_domains"])

    def test_manual_webdav_push_uses_selected_bundle_sections_and_records_status(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "config.yaml"
            config.write_text(textwrap.dedent(PROVIDER_CONFIG).lstrip(), encoding="utf-8")
            providers = ProvidersModelsDomain(config)
            relay = RelayAccountsDomain(storage_path=root / ".litellm-runtime" / "relay-accounts.json")
            webdav = self._configured_webdav_domain(root, config)
            core = CoreStore(domains=[providers, relay, webdav])

            with mock.patch("young_router.webdav.core.WebDAVClient", return_value=object()), mock.patch(
                "young_router.webdav.operations.upload_bundle",
            ) as pushed:
                result = core.dispatch(
                    {
                        "domain": "webdav",
                        "type": "push",
                        "payload": {"sections": ["providers_models", "relay_accounts"]},
                    },
                    expected_revision=core.revision,
                )

            self.assertEqual({"revision"}, set(result))
            pushed.assert_called_once()
            status = json.loads((root / "webdav-status.json").read_text(encoding="utf-8"))
            self.assertEqual({"action": "push", "ok": True}, {key: status[key] for key in ("action", "ok")})
            summary = core.snapshot()["action_summaries"]["webdav"]
            self.assertEqual(["providers_models", "relay_accounts"], summary["sections"])
            self.assertNotIn("replace-webdav-password", json.dumps(core.snapshot()))

    def test_the_interval_loop_reads_the_saved_switch_and_interval(self) -> None:
        """The loop's view is committed state, never a half-typed draft."""

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "config.yaml"
            config.write_text(textwrap.dedent(PROVIDER_CONFIG).lstrip(), encoding="utf-8")
            webdav = self._configured_webdav_domain(root, config)
            core = CoreStore(domains=[webdav])

            webdav.dispatch("patch", {"enabled": True, "sync_interval_minutes": 15})
            webdav.apply()
            self.assertEqual(
                {
                    "enabled": True,
                    "configured": True,
                    "sync_interval_minutes": 15,
                    "last_sync_at": None,
                },
                core.webdav_auto_sync_state(),
            )

            # Editing fields in an open window leaves the loop's view alone: a
            # half-typed interval must not change what runs in the background.
            webdav.dispatch("patch", {"enabled": False, "sync_interval_minutes": 0})
            state = core.webdav_auto_sync_state()
            self.assertTrue(state["enabled"])
            self.assertEqual(15, state["sync_interval_minutes"])

    def test_a_pending_webdav_pull_does_not_block_or_undo_a_group_delete(self) -> None:
        with tempfile.TemporaryDirectory() as directory, ThreadPoolExecutor(2) as pool:
            root = Path(directory)
            config = root / "config.yaml"
            config.write_text(PROVIDER_CONFIG, encoding="utf-8")
            providers = ProvidersModelsDomain(config)
            relay = RelayAccountsDomain(storage_path=webdav_core.relay_accounts_path(config))
            core = CoreStore(domains=[providers, relay, self._configured_webdav_domain(root, config)])
            for order in (1, 2):
                core.dispatch({"domain": "providers_models", "type": "model.add", "payload": {
                    "provider_id": "primary", "model": {"name": "same-public-name", "upstream_model": f"wire-{order}", "order": order},
                }})
            core.apply("providers_models", revision=core.revision)
            bundle, _ = webdav_core.create_bundle(config)
            entered, release = threading.Event(), threading.Event()

            def download(*args, **kwargs):
                entered.set()
                self.assertTrue(release.wait(5))
                return bundle

            def delete_group():
                staged = core.dispatch({"domain": "providers_models", "type": "public.model_delete", "payload": {"public_model": "same-public-name"}})
                return core.apply("providers_models", revision=staged["revision"])

            with mock.patch.object(webdav_core.WebDAVClient, "get", side_effect=download), mock.patch(
                "young_router.webdav.operations.publish_remote_digests", return_value=True
            ):
                pending = pool.submit(core.dispatch, {"domain": "webdav", "type": "pull", "payload": {
                    "sections": ["providers_models", "relay_accounts"],
                }})
                try:
                    self.assertTrue(entered.wait(2))
                    self.assertTrue(pool.submit(delete_group).result(2)["applied"])
                    self.assertFalse(pending.done())
                    self.assertEqual([], yaml.safe_load(config.read_text())["model_list"])
                finally:
                    release.set()
                with self.assertRaises(CoreError) as rejected:
                    pending.result(2)
            self.assertEqual("webdav_sync_unsaved", rejected.exception.code)
            self.assertEqual([], yaml.safe_load(config.read_text())["model_list"])

    def test_an_automatic_run_is_always_the_comparing_sync(self) -> None:
        """There is no direction to read: every unattended run compares both sides."""

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "config.yaml"
            config.write_text(textwrap.dedent(PROVIDER_CONFIG).lstrip(), encoding="utf-8")
            webdav = self._configured_webdav_domain(root, config)
            core = CoreStore(domains=[webdav])
            webdav.dispatch("patch", {"enabled": True})
            webdav.apply()

            recorded: list[tuple[tuple[object, ...], dict[str, object]]] = []
            with mock.patch.object(
                core,
                "_dispatch_webdav_sync",
                side_effect=lambda *args, **kwargs: recorded.append((args, kwargs)),
            ):
                core.run_automatic_webdav_sync()
            (operation, payload, _revision), flags = recorded[-1]
            self.assertEqual("sync", operation)
            self.assertEqual({"sections": ["providers_models", "relay_accounts"]}, payload)
            # Only the Core's own loop may ask for the unattended behaviour.
            self.assertEqual({"automatic": True}, flags)

    def test_an_automatic_sync_is_not_stopped_by_an_open_draft(self) -> None:
        """A background sync reads the files; a pane's draft is the pane's.

        A reader's own sync must still refuse to race their unsaved edits, so
        the guard stays for the button and the loop goes around it.
        """

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "config.yaml"
            config.write_text(textwrap.dedent(PROVIDER_CONFIG).lstrip(), encoding="utf-8")
            providers = ProvidersModelsDomain(config)
            relay = RelayAccountsDomain(storage_path=root / ".litellm-runtime" / "relay-accounts.json")
            webdav = self._configured_webdav_domain(root, config)
            core = CoreStore(domains=[providers, relay, webdav])

            # A window's unsaved draft, as Core tracks it for the guard.  The
            # WebDAV pane stages edits of its own too (its draft_state proves
            # the window has something unapplied).
            core._drafts.setdefault("webdav", {})["dirty"] = True
            core._drafts.setdefault("providers_models", {})["dirty"] = True
            webdav.dispatch("patch", {"sync_interval_minutes": 45, "url": "https://draft.example.test/"})
            self.assertEqual(45, webdav.draft_state()["settings"]["sync_interval_minutes"])

            pushed: list[object] = []
            with mock.patch("young_router.webdav.core.WebDAVClient", return_value=object()) as client, mock.patch(
                "young_router.webdav.operations.read_remote_snapshot",
                return_value=webdav_core.SyncSnapshot(None),
            ), mock.patch("young_router.webdav.operations.upload_bundle", side_effect=lambda *args: pushed.append(args)):
                core.run_automatic_webdav_sync()

            self.assertEqual(1, len(pushed))
            self.assertEqual("https://webdav.example.test/config/", client.call_args.args[0].url)
            with self.assertRaises(CoreError) as raised:
                core.dispatch(
                    {"domain": "webdav", "type": "sync", "payload": {"sections": ["providers_models", "relay_accounts"]}},
                    expected_revision=core.revision,
                )
            self.assertEqual("webdav_sync_unsaved", raised.exception.code)

    def test_changing_webdav_settings_wakes_the_interval_loop(self) -> None:
        """A saved setting takes effect at once, not at the next wake."""

        from young_router.core.webdav_scheduler import WebDAVSyncScheduler

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "config.yaml"
            config.write_text(textwrap.dedent(PROVIDER_CONFIG).lstrip(), encoding="utf-8")
            webdav = self._configured_webdav_domain(root, config)
            providers = ProvidersModelsDomain(config)
            core = CoreStore(domains=[providers, webdav])
            core.webdav_scheduler()

            with mock.patch.object(WebDAVSyncScheduler, "kick") as kick:
                core.dispatch({"domain": "webdav", "action": "patch", "payload": {"sync_interval_minutes": 5}})
                kick.assert_not_called()
                core.apply("webdav")
            kick.assert_called_once()

            # Any other domain's action leaves the loop's sleep alone.
            with mock.patch.object(WebDAVSyncScheduler, "kick") as kick:
                core.dispatch({"domain": "providers_models", "action": "reload", "payload": {}})
            kick.assert_not_called()

    def test_the_pane_sees_the_last_recorded_run(self) -> None:
        """A window opened after a failed automatic sync can say why."""

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "config.yaml"
            config.write_text(textwrap.dedent(PROVIDER_CONFIG).lstrip(), encoding="utf-8")
            webdav = self._configured_webdav_domain(root, config)
            self.assertIsNone(webdav.snapshot()["last_result"])

            webdav.status_path.write_text(
                json.dumps({"action": "sync", "checked_at": "2026-09-25T02:00:00Z", "ok": False}),
                encoding="utf-8",
            )
            self.assertEqual(
                {"action": "sync", "ok": False, "code": "", "at": "2026-09-25T02:00:00Z"},
                webdav.snapshot()["last_result"],
            )

            # The cause travels with the outcome, so the pane can name the step
            # that clears it instead of only saying the run failed.
            from young_router.webdav import core as webdav_core

            webdav_core.save_sync_status(webdav.status_path, "sync", False, "webdav_sync_conflict")
            self.assertEqual("webdav_sync_conflict", webdav.snapshot()["last_result"]["code"])
            # A run that succeeded has no cause to report, and the file says so
            # by carrying no code at all.
            webdav_core.save_sync_status(webdav.status_path, "sync", True)
            self.assertEqual("", webdav.snapshot()["last_result"]["code"])
            self.assertNotIn("code", json.loads(webdav.status_path.read_text(encoding="utf-8")))

    def test_smart_sync_keeps_an_unreadable_remote_file_and_pushes_over_it(self) -> None:
        """Smart sync resolves a remote file from another version by itself.

        A probe beside the sync button only proves the connection, and the
        guard refuses to *read* a bundle from another app identity or archive
        version.  Asking the reader to switch 同步方向 by hand is not what
        "smart" means, so the sync keeps that file under a dated sibling name
        and pushes this Mac's state over it -- and says so in its own summary.
        """
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "config.yaml"
            config.write_text(textwrap.dedent(PROVIDER_CONFIG).lstrip(), encoding="utf-8")
            providers = ProvidersModelsDomain(config)
            relay = RelayAccountsDomain(storage_path=root / ".litellm-runtime" / "relay-accounts.json")
            webdav = self._configured_webdav_domain(root, config)
            core = CoreStore(domains=[providers, relay, webdav])

            archived: list[str] = []

            def archive(client: object, settings: object) -> str:
                archived.append("menu-config.bak-20260924-200000.json")
                return archived[-1]

            with mock.patch("young_router.webdav.core.WebDAVClient", return_value=object()), mock.patch(
                "young_router.webdav.operations.read_remote_snapshot",
                side_effect=webdav_core.SyncError(
                    "WebDAV sync bundle was not created by this Young Router version",
                    webdav_core.INCOMPATIBLE_BUNDLE_CODE,
                ),
            ), mock.patch("young_router.webdav.operations.archive_remote_bundle", side_effect=archive), mock.patch(
                "young_router.webdav.operations.upload_bundle",
            ) as pushed:
                result = core.dispatch(
                    {
                        "domain": "webdav",
                        "type": "sync",
                        "payload": {"sections": ["providers_models", "relay_accounts"]},
                    },
                    expected_revision=core.revision,
                )

            self.assertEqual(["menu-config.bak-20260924-200000.json"], archived)
            pushed.assert_called_once()
            self.assertEqual(
                {"outcome": "push", "archived_remote": "menu-config.bak-20260924-200000.json"},
                {key: result["action_summary"][key] for key in ("outcome", "archived_remote")},
            )

    def test_a_conflicting_automatic_run_leaves_the_document_untouched(self) -> None:
        """A sync that stops must not look like somebody edited the roster.

        Its rollback restores every checkpoint, and rewriting `config.yaml` with
        the same bytes still moves the mtime -- which is the document's identity
        to the client-model loop.  Measured on lv: a conflict nobody answered,
        re-detected every two minutes, put the proxy through a rolling reload on
        each one for eleven hours.  The file, and the mtime the loop reads, are
        the same after the run as before it.
        """

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "config.yaml"
            original = textwrap.dedent(PROVIDER_CONFIG).lstrip()
            config.write_text(original, encoding="utf-8")
            providers = ProvidersModelsDomain(config)
            relay = RelayAccountsDomain(storage_path=root / ".litellm-runtime" / "relay-accounts.json")
            webdav = self._configured_webdav_domain(root, config)
            core = CoreStore(domains=[providers, relay, webdav])

            base = {"files": [{"path": "config.yaml", "present": True, "sha256": "base"}]}
            local = {"files": [{"path": "config.yaml", "present": True, "sha256": "local"}]}
            remote = {"files": [{"path": "config.yaml", "present": True, "sha256": "remote"}]}
            webdav_core.save_sync_state(root / "webdav-state.json", webdav.sync_settings(), base, "sync")
            mtime_before = config.stat().st_mtime_ns
            with mock.patch("young_router.webdav.core.WebDAVClient", return_value=object()), mock.patch(
                "young_router.webdav.core.local_snapshot",
                return_value=webdav_core.SyncSnapshot(local),
            ), mock.patch("young_router.webdav.operations.read_remote_snapshot", return_value=webdav_core.SyncSnapshot(remote)), mock.patch(
                "young_router.webdav.operations.remote_snapshot_from_bundle", return_value=None
            ), mock.patch(
                "young_router.webdav.operations.remember_remote_bundle"
            ), mock.patch("young_router.webdav.operations.upload_bundle") as pushed, mock.patch(
                "young_router.webdav.core.install_snapshot"
            ) as pulled:
                core.webdav_scheduler()._run()

            # The loop is told what happened, so it can stop asking.
            task = next(row for row in core.log_view("scheduled-tasks")["log"]["records"] if row["id"] == "webdav-sync")
            run = task["history"][0]
            self.assertEqual("failed", run["outcome"])
            self.assertEqual("webdav_sync_conflict", run["detail"]["code"])
            self.assertIn("both ends changed the same content", run["detail"]["message"])
            self.assertTrue(run["detail"]["blocked"])
            pushed.assert_not_called()
            pulled.assert_not_called()
            self.assertEqual(original, config.read_text(encoding="utf-8"))
            self.assertEqual(mtime_before, config.stat().st_mtime_ns)

    def test_a_diverged_sync_keeps_both_sides_and_writes_nothing(self) -> None:
        """Both ends changed: the run stops, and the comparison survives it.

        The pane that shows the diff usually opens after this run is over, so
        the remote side has to land somewhere durable.  What must not happen is
        either file being replaced: a conflict is a question, not a merge.
        """

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "config.yaml"
            original = textwrap.dedent(PROVIDER_CONFIG).lstrip()
            config.write_text(original, encoding="utf-8")
            providers = ProvidersModelsDomain(config)
            relay = RelayAccountsDomain(storage_path=root / ".litellm-runtime" / "relay-accounts.json")
            webdav = self._configured_webdav_domain(root, config)
            core = CoreStore(domains=[providers, relay, webdav])

            base = {"files": [{"path": "config.yaml", "present": True, "sha256": "base"}]}
            local = {"files": [{"path": "config.yaml", "present": True, "sha256": "local"}]}
            remote = {"created_at": "2026-09-25T09:59:00Z", "files": [{"path": "config.yaml", "present": True, "sha256": "remote"}]}
            remote_text = original.replace("replace-me-secret", "another-machine-secret")

            # A window has already read this state: the projection is memoized
            # on the revision, and a stopped run does not move it.
            core.snapshot()
            webdav_core.save_sync_state(root / "webdav-state.json", webdav.sync_settings(), base, "sync")
            with mock.patch("young_router.webdav.core.WebDAVClient", return_value=object()), mock.patch(
                "young_router.webdav.core.local_snapshot",
                return_value=webdav_core.SyncSnapshot(local),
            ), mock.patch(
                "young_router.webdav.operations.read_remote_snapshot",
                return_value=webdav_core.SyncSnapshot(remote, {"config.yaml": "remote"}, {"config.yaml": remote_text.encode()}),
            ), mock.patch("young_router.webdav.operations.upload_bundle") as pushed, mock.patch(
                "young_router.webdav.core.install_snapshot"
            ) as pulled:
                with self.assertRaises(CoreError) as raised:
                    core.dispatch(
                        {"domain": "webdav", "type": "sync", "payload": {"sections": ["providers_models", "relay_accounts"]}},
                        expected_revision=core.revision,
                    )

            self.assertEqual("webdav_sync_conflict", raised.exception.code)
            pushed.assert_not_called()
            pulled.assert_not_called()
            self.assertEqual(original, config.read_text(encoding="utf-8"))
            status = json.loads((root / "webdav-status.json").read_text(encoding="utf-8"))
            self.assertEqual("webdav_sync_conflict", status["code"])

            # The pane reads what is waiting to be compared, and the two texts
            # through the versioned editor lease: the local file against the
            # kept-aside remote copy.
            conflict = webdav.snapshot()["conflict"]
            # The Core projection is what the pane actually reads.
            self.assertEqual(conflict, core.snapshot()["domains"]["webdav"]["conflict"])
            self.assertEqual("2026-09-25T09:59:00Z", conflict["remote_at"])
            self.assertEqual(
                [{"name": "config", "changed": True, "local_present": True, "remote_present": True}],
                [row for row in conflict["files"] if row["name"] == "config"],
            )
            self.assertTrue(conflict["comparable"])
            descriptor = core.editor_document("webdav", "config")
            self.assertEqual(original, descriptor["text"])
            self.assertEqual(remote_text, descriptor["baseline"])

            # A comparison is a read: staging over a config file would bypass
            # the sync's own validation, so the surface refuses every write.
            with self.assertRaises(CoreError):
                core.stage_editor_text("webdav", "config", local, revision=core.revision)

    def test_a_diverged_sync_merges_both_edits_and_publishes_them(self) -> None:
        """Two routes added on two machines are two edits, not one question.

        ``smart_sync_plan`` only knows that both sides moved.  The documents
        say what moved, and different rows of one file are exactly what a
        three-way merge settles: this run installs the combined configuration,
        publishes it so the other machine converges, and reports "merge" as its
        outcome instead of raising the choice the pane would have to offer.
        """

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "config.yaml"
            original = textwrap.dedent(PROVIDER_CONFIG).lstrip()
            config.write_text(original, encoding="utf-8")
            providers = ProvidersModelsDomain(config)
            relay = RelayAccountsDomain(storage_path=root / ".litellm-runtime" / "relay-accounts.json")
            webdav = self._configured_webdav_domain(root, config)
            core = CoreStore(domains=[providers, relay, webdav])
            state_path = root / "webdav-state.json"

            def with_route(text: str, name: str, deployment_id: str) -> bytes:
                document = yaml.safe_load(text)
                document["model_list"] = [
                    *document["model_list"],
                    {
                        "model_name": name,
                        "litellm_params": {"model": f"openai/{name}", "api_base": "https://example.test/v1"},
                        "model_info": {"id": deployment_id, "provider": "primary"},
                    },
                ]
                return yaml.safe_dump(
                    document, allow_unicode=True, default_flow_style=False, sort_keys=False
                ).encode("utf-8")

            def manifest(sha: str) -> dict[str, object]:
                return {
                    "app": "young-router",
                    "version": 1,
                    "format": "json",
                    "created_at": "2026-11-13T15:29:00Z",
                    "summary": {},
                    "files": [
                        {"path": "config.yaml", "present": True, "sha256": sha},
                        {"path": "config.disabled-models.yaml", "present": False},
                        {"path": "relay-accounts.json", "present": False},
                    ],
                }

            local_text = with_route(original, "added-here", "0000aaaa")
            remote_text = with_route(original, "added-there", "0000bbbb")
            webdav_core.save_sync_state(
                state_path,
                webdav.sync_settings(),
                webdav_core.SyncSnapshot(
                    manifest("base"),
                    {"config.yaml": "base", "config.disabled-models.yaml": None, "relay-accounts.json": None},
                    {"config.yaml": original.encode("utf-8")},
                ),
                "sync",
            )
            local = webdav_core.SyncSnapshot(
                manifest("local"),
                {"config.yaml": "local", "config.disabled-models.yaml": None, "relay-accounts.json": None},
                {"config.yaml": local_text},
            )
            remote = webdav_core.SyncSnapshot(
                manifest("remote"),
                {"config.yaml": "remote", "config.disabled-models.yaml": None, "relay-accounts.json": None},
                {"config.yaml": remote_text},
            )

            pushed: list[object] = []
            with mock.patch("young_router.webdav.core.WebDAVClient", return_value=object()), mock.patch(
                "young_router.webdav.core.local_snapshot", return_value=local
            ), mock.patch(
                "young_router.webdav.operations.read_remote_snapshot", return_value=remote
            ), mock.patch(
                "young_router.webdav.operations.upload_bundle",
                side_effect=lambda _client, _settings, bundle, _snapshot: pushed.append(bundle),
            ):
                result = core.dispatch(
                    {
                        "domain": "webdav",
                        "type": "sync",
                        "payload": {"sections": ["providers_models", "relay_accounts"]},
                    },
                    expected_revision=core.revision,
                )

            merged = yaml.safe_load(config.read_text(encoding="utf-8"))
            self.assertEqual(["added-here", "added-there"], [row["model_name"] for row in merged["model_list"]])
            # The merged document is what was published, and the run says so.
            self.assertEqual(1, len(pushed))
            _, files = webdav_core.read_config_bundle(pushed[0])
            self.assertEqual(merged, yaml.safe_load(files["config.yaml"]))
            self.assertEqual("merge", result["action_summary"]["outcome"])
            self.assertFalse((root / "webdav-conflict.json").exists())
            status = json.loads((root / "webdav-status.json").read_text(encoding="utf-8"))
            self.assertTrue(status["ok"])

    def test_a_route_edit_beside_a_relay_read_is_pushed_not_contested(self) -> None:
        """The reported false conflict: a host's balance read is not an edit.

        The desktop edited one route; the gateway only re-read its relay
        stations.  Whole-file comparison said both ends moved and the sync
        stopped with a dialog whose other side nobody had changed.  The
        compared digests answer for the relay store without its observations,
        so this run carries the edit instead of asking a question.
        """

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "config.yaml"
            original = textwrap.dedent(PROVIDER_CONFIG).lstrip()
            config.write_text(original, encoding="utf-8")
            providers = ProvidersModelsDomain(config)
            relay = RelayAccountsDomain(storage_path=root / ".litellm-runtime" / "relay-accounts.json")
            webdav = self._configured_webdav_domain(root, config)
            core = CoreStore(domains=[providers, relay, webdav])
            state_path = root / "webdav-state.json"

            def relay_store(read_at: str) -> dict[str, object]:
                return {
                    "version": 3,
                    "stations": [
                        {"id": "station-nimbus", "name": "nimbus", "origin": "https://relay.example.test", "type": "newapi"}
                    ],
                    "accounts": [
                        {
                            "id": "account-nimbus",
                            "station_id": "station-nimbus",
                            "type": "newapi",
                            "label": "nimbus",
                            "origin": "https://relay.example.test",
                            "username": "person@example.test",
                            "remember_password": True,
                            "password": "replace-relay-password",
                            "login_status": "signed_in",
                            "session": {"cookie": "session=this-machine", "access_token": "", "refresh_token": ""},
                            "balance": 12.5,
                            "last_updated_at": read_at,
                            "resource_status": "ready",
                            "resource_error": "none",
                            "resources": [],
                            "groups": [],
                        }
                    ],
                    "pending_credential_cleanups": [],
                }

            relay_path = root / ".litellm-runtime" / "relay-accounts.json"
            relay_path.parent.mkdir(parents=True, exist_ok=True)
            relay_path.write_text(json.dumps(relay_store("2026-11-08T03:07:33Z")), encoding="utf-8")
            host_snapshot = webdav_core.local_snapshot(config)
            host_manifest, host_digests = host_snapshot.manifest, host_snapshot.digests

            # The baseline is the state both ends last agreed on: same route,
            # an older balance read, and the digests that say so.
            base_dir = root / "base"
            base_dir.mkdir()
            (base_dir / "config.yaml").write_text(original, encoding="utf-8")
            base_relay = base_dir / ".litellm-runtime" / "relay-accounts.json"
            base_relay.parent.mkdir(parents=True, exist_ok=True)
            base_relay.write_text(json.dumps(relay_store("2026-11-08T03:00:00Z")), encoding="utf-8")
            base_snapshot = webdav_core.local_snapshot(base_dir / "config.yaml")
            base_manifest, base_digests = base_snapshot.manifest, base_snapshot.digests
            webdav_core.save_sync_state(state_path, webdav.sync_settings(), base_manifest, "sync", base_digests)

            # The reader edits a route; this machine's own poller also refreshes
            # the relay observation, which is exactly what made the bytes of
            # both sides differ from the baseline.
            config.write_text(original.replace("replace-me-secret", "edited-secret"), encoding="utf-8")
            relay_path.write_text(json.dumps(relay_store("2026-11-08T03:11:37Z")), encoding="utf-8")
            local_snapshot = webdav_core.local_snapshot(config)
            local_manifest, local_digests = local_snapshot.manifest, local_snapshot.digests
            self.assertEqual(
                "conflict",
                webdav_core.smart_sync_plan(local_manifest, host_manifest, base_manifest),
            )
            self.assertEqual(
                "push",
                webdav_core.smart_sync_plan(
                    webdav_core.SyncSnapshot(local_manifest, local_digests),
                    webdav_core.SyncSnapshot(host_manifest, host_digests),
                    webdav_core.SyncSnapshot(base_manifest, base_digests),
                ),
            )

            pushed: list[object] = []
            with mock.patch("young_router.webdav.core.WebDAVClient", return_value=object()), mock.patch(
                "young_router.webdav.operations.read_remote_snapshot", return_value=webdav_core.SyncSnapshot(host_manifest, host_digests)
            ), mock.patch(
                "young_router.webdav.operations.upload_bundle",
                side_effect=lambda *args: pushed.append(args),
            ), mock.patch("young_router.webdav.core.install_snapshot") as pulled:
                core.run_automatic_webdav_sync()

            self.assertEqual(1, len(pushed))
            pulled.assert_not_called()
            self.assertFalse((root / "webdav-conflict.json").exists())
            status = json.loads((root / "webdav-status.json").read_text(encoding="utf-8"))
            self.assertTrue(status["ok"])
            self.assertNotIn("code", status)

    def test_a_remote_without_a_digest_record_still_carries_the_real_edit(self) -> None:
        """A remote published before digests existed still gets a fair compare.

        The record is new, so the first run after an upgrade finds none.  The
        remote's relay bytes differ from the baseline, which is a move confined
        to the one file a pull merges: the local route edit is the side to
        carry, and the run does not have to download the bundle to learn that.
        A same-file question still reads the bundle (see the plan test in
        ``test_webdav_sync``).
        """

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "config.yaml"
            config.write_text(textwrap.dedent(PROVIDER_CONFIG).lstrip(), encoding="utf-8")
            providers = ProvidersModelsDomain(config)
            relay = RelayAccountsDomain(storage_path=root / ".litellm-runtime" / "relay-accounts.json")
            webdav = self._configured_webdav_domain(root, config)
            core = CoreStore(domains=[providers, relay, webdav])

            def manifest(config_sha: str, relay_sha: str) -> dict[str, object]:
                return {
                    "app": "young-router",
                    "version": 1,
                    "format": "json",
                    "created_at": "2026-11-08T03:00:00Z",
                    "summary": {},
                    "files": [
                        {"path": "config.yaml", "present": True, "sha256": config_sha},
                        {"path": "config.disabled-models.yaml", "present": False},
                        {"path": "relay-accounts.json", "present": True, "sha256": relay_sha},
                    ],
                }

            base = manifest("base-config", "base-relay")
            base_digests = {"config.yaml": "base-config", "config.disabled-models.yaml": None, "relay-accounts.json": "same-account"}
            remote = manifest("base-config", "remote-read")
            local = manifest("local-config", "local-read")
            local_digests = {"config.yaml": "local-config", "config.disabled-models.yaml": None, "relay-accounts.json": "same-account"}
            remote_digests = {"config.yaml": "base-config", "config.disabled-models.yaml": None, "relay-accounts.json": "same-account"}
            webdav_core.save_sync_state(
                root / "webdav-state.json", webdav.sync_settings(), base, "sync", base_digests
            )

            pushed: list[object] = []
            local_files = {"config.yaml": config.read_bytes(), "relay-accounts.json": b"{}"}
            with mock.patch("young_router.webdav.core.WebDAVClient", return_value=object()), mock.patch(
                "young_router.webdav.core.local_snapshot",
                return_value=webdav_core.SyncSnapshot(local, local_digests, local_files),
            ), mock.patch(
                "young_router.webdav.operations.read_remote_snapshot",
                return_value=webdav_core.SyncSnapshot(remote, remote_digests),
            ) as read_snapshot, mock.patch(
                "young_router.webdav.operations.publish_remote_digests", return_value=True
            ), mock.patch(
                "young_router.webdav.operations.upload_bundle",
                side_effect=lambda *args: pushed.append(args),
            ), mock.patch("young_router.webdav.core.install_snapshot") as pulled:
                core.run_automatic_webdav_sync()

            read_snapshot.assert_called_once()
            self.assertEqual(1, len(pushed))
            pulled.assert_not_called()
            self.assertFalse((root / "webdav-conflict.json").exists())

    def test_a_sync_that_lands_clears_the_kept_aside_comparison(self) -> None:
        """Once the two ends agree there is no conflict left to show."""

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "config.yaml"
            config.write_text(textwrap.dedent(PROVIDER_CONFIG).lstrip(), encoding="utf-8")
            providers = ProvidersModelsDomain(config)
            relay = RelayAccountsDomain(storage_path=root / ".litellm-runtime" / "relay-accounts.json")
            webdav = self._configured_webdav_domain(root, config)
            core = CoreStore(domains=[providers, relay, webdav])
            record = root / "webdav-conflict.json"
            record.write_text(
                json.dumps({"version": 1, "recorded_at": "2026-09-25T10:00:00Z", "files": {}}),
                encoding="utf-8",
            )
            self.assertIsNotNone(webdav.snapshot()["conflict"])

            with mock.patch("young_router.webdav.core.WebDAVClient", return_value=object()), mock.patch(
                "young_router.webdav.operations.upload_bundle",
            ):
                core.dispatch(
                    {"domain": "webdav", "type": "push", "payload": {"sections": ["providers_models", "relay_accounts"]}},
                    expected_revision=core.revision,
                )

            self.assertFalse(record.exists())
            self.assertIsNone(webdav.snapshot()["conflict"])

    def test_manual_webdav_sync_rejects_partial_sections_and_dirty_sources(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "config.yaml"
            config.write_text(textwrap.dedent(PROVIDER_CONFIG).lstrip(), encoding="utf-8")
            providers = ProvidersModelsDomain(config)
            relay = RelayAccountsDomain(storage_path=root / ".litellm-runtime" / "relay-accounts.json")
            webdav = self._configured_webdav_domain(root, config)
            core = CoreStore(domains=[providers, relay, webdav])

            with self.assertRaises(Exception) as partial:
                core.dispatch(
                    {
                        "domain": "webdav",
                        "type": "sync",
                        "payload": {"sections": ["providers_models"]},
                    },
                    expected_revision=core.revision,
                )
            self.assertEqual("invalid_sections", partial.exception.code)

            core.dispatch(
                {
                    "domain": "webdav",
                    "type": "patch",
                    "payload": {"sync_interval": "20"},
                },
                expected_revision=core.revision,
            )
            with self.assertRaises(Exception) as dirty_webdav:
                core.dispatch(
                    {"domain": "webdav", "type": "push", "payload": {}},
                    expected_revision=core.revision,
                )
            self.assertEqual("webdav_sync_unsaved", dirty_webdav.exception.code)

            core.reload("webdav", revision=core.revision)
            core.dispatch(
                {
                    "domain": "providers_models",
                    "type": "provider.patch",
                    "payload": {"provider_id": "primary", "changes": {"enabled": False}},
                },
                expected_revision=core.revision,
            )
            with self.assertRaises(Exception) as dirty_providers:
                core.dispatch(
                    {"domain": "webdav", "type": "pull", "payload": {}},
                    expected_revision=core.revision,
                )
            self.assertEqual("webdav_sync_unsaved", dirty_providers.exception.code)

    def test_manual_webdav_failure_records_failed_status_without_leaking_details(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "config.yaml"
            config.write_text(textwrap.dedent(PROVIDER_CONFIG).lstrip(), encoding="utf-8")
            providers = ProvidersModelsDomain(config)
            relay = RelayAccountsDomain(storage_path=root / ".litellm-runtime" / "relay-accounts.json")
            webdav = self._configured_webdav_domain(root, config)
            core = CoreStore(domains=[providers, relay, webdav])

            with mock.patch("young_router.webdav.core.WebDAVClient", return_value=object()), mock.patch(
                "young_router.webdav.operations.push_bundle",
                side_effect=RuntimeError("replace-webdav-password /private/config.yaml"),
            ), self.assertRaises(Exception) as raised:
                core.dispatch(
                    {"domain": "webdav", "type": "push", "payload": {}},
                    expected_revision=core.revision,
                )

            self.assertEqual("webdav_sync_failed", raised.exception.code)
            self.assertEqual("WebDAV sync failed", str(raised.exception))
            status = json.loads((root / "webdav-status.json").read_text(encoding="utf-8"))
            self.assertEqual({"action": "push", "ok": False}, {key: status[key] for key in ("action", "ok")})

    def test_a_webdav_http_status_is_named_as_a_sync_failure_not_carried_as_a_code(self) -> None:
        """The remote server's status is its word, never an IPC error code.

        ``WebDAVHTTPError`` subclasses ``SyncError`` and keeps the HTTP status
        in ``code``, which is an int; the response envelope refuses a code that
        is not a lowercase token, and a refused answer closes the socket with
        nothing written.  The host could only read that as a Core that is gone,
        so a 404 on the remote file was reported as 本地 Core 不可用 while Core
        was answering every other request.  The sentence a reader can act on
        survives instead, on one line.
        """

        from young_router.core.protocol import is_error_code

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "config.yaml"
            config.write_text(textwrap.dedent(PROVIDER_CONFIG).lstrip(), encoding="utf-8")
            providers = ProvidersModelsDomain(config)
            relay = RelayAccountsDomain(storage_path=root / ".litellm-runtime" / "relay-accounts.json")
            webdav = self._configured_webdav_domain(root, config)
            core = CoreStore(domains=[providers, relay, webdav])

            missing = webdav_core.WebDAVHTTPError(
                "GET", "https://webdav.example.test/config/menu-config.json", 404, "Not Found"
            )
            with mock.patch("young_router.webdav.core.WebDAVClient", return_value=object()), mock.patch(
                "young_router.webdav.operations.read_remote_snapshot",
                side_effect=missing,
            ), self.assertRaises(CoreError) as raised:
                core.dispatch(
                    {"domain": "webdav", "type": "sync", "payload": {"sections": ["providers_models", "relay_accounts"]}},
                    expected_revision=core.revision,
                )

            self.assertEqual("webdav_sync_failed", raised.exception.code)
            self.assertTrue(is_error_code(raised.exception.code))
            self.assertIn("HTTP 404", str(raised.exception))
            status = json.loads((root / "webdav-status.json").read_text(encoding="utf-8"))
            self.assertEqual("webdav_sync_failed", status["code"])
            self.assertFalse(status["ok"])

    def test_a_multiline_webdav_failure_reaches_the_pane_on_one_line(self) -> None:
        """A remote server's paragraph is not a shape this wire can carry."""

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "config.yaml"
            config.write_text(textwrap.dedent(PROVIDER_CONFIG).lstrip(), encoding="utf-8")
            providers = ProvidersModelsDomain(config)
            relay = RelayAccountsDomain(storage_path=root / ".litellm-runtime" / "relay-accounts.json")
            webdav = self._configured_webdav_domain(root, config)
            core = CoreStore(domains=[providers, relay, webdav])

            blocked = webdav_core.WebDAVHTTPError(
                "PROPFIND",
                "https://webdav.example.test/config/",
                403,
                "Forbidden",
                b"<html><title>Vercel Security Checkpoint</title></html>",
            )
            self.assertIn("\n", str(blocked))
            with mock.patch("young_router.webdav.core.WebDAVClient", return_value=object()), mock.patch(
                "young_router.webdav.operations.read_remote_snapshot",
                side_effect=blocked,
            ), self.assertRaises(CoreError) as raised:
                core.dispatch(
                    {"domain": "webdav", "type": "sync", "payload": {"sections": ["providers_models", "relay_accounts"]}},
                    expected_revision=core.revision,
                )

            message = str(raised.exception)
            self.assertNotIn("\n", message)
            self.assertLessEqual(len(message.encode("utf-8")), 512)
            self.assertEqual("webdav_sync_failed", raised.exception.code)

    def test_single_domain_files_are_json_and_provider_yaml_remains_importable(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "config.yaml"
            settings = root / "runtime-settings.env"
            config.write_text(textwrap.dedent(PROVIDER_CONFIG).lstrip(), encoding="utf-8")
            settings.write_text("LITELLM_PORT=4100\n", encoding="utf-8")
            core = CoreStore(domains=[ProvidersModelsDomain(config), RuntimeSettingsDomain(settings)])

            provider_json = root / "providers.json"
            result = core.export(
                ["providers_models"],
                destination_token=core.file_capabilities.register(provider_json, "export"),
            )
            payload = json.loads(provider_json.read_text(encoding="utf-8"))
            self.assertEqual("young-router-domain-settings", payload["format"])
            self.assertEqual("providers_models", payload["domain"])
            self.assertEqual(1, result["section_count"])
            self.assertNotIn("replace-me-secret", json.dumps(result))
            self.assertIn("replace-me-secret", json.dumps(payload))
            provider_token = core.file_capabilities.register(provider_json, "import")
            provider_plan = core.prepare_import(source_token=provider_token, revision=core.revision)
            imported = core.import_package(
                package=provider_plan.package,
                sections=["providers_models"],
                revision=provider_plan.revision,
            )
            self.assertEqual(["providers_models"], imported["draft_domains"])

            runtime_json = root / "runtime.json"
            core.export(
                ["runtime"],
                destination_token=core.file_capabilities.register(runtime_json, "export"),
            )
            runtime_payload = json.loads(runtime_json.read_text(encoding="utf-8"))
            self.assertEqual("runtime", runtime_payload["domain"])
            self.assertEqual("4100", runtime_payload["settings"]["values"]["LITELLM_PORT"])
            runtime_token = core.file_capabilities.register(runtime_json, "import")
            runtime_plan = core.prepare_import(source_token=runtime_token, revision=core.revision)
            core.import_package(
                package=runtime_plan.package,
                sections=["runtime"],
                revision=runtime_plan.revision,
            )

            yaml_token = core.file_capabilities.register(config, "import")
            yaml_plan = core.prepare_import(source_token=yaml_token, revision=core.revision)
            yaml_import = core.import_package(
                package=yaml_plan.package,
                sections=["providers_models"],
                revision=yaml_plan.revision,
            )
            self.assertEqual(["providers_models"], yaml_import["draft_domains"])

    def test_single_domain_export_cannot_replace_the_active_settings_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "config.yaml"
            config.write_text(textwrap.dedent(PROVIDER_CONFIG).lstrip(), encoding="utf-8")
            core = CoreStore(domains=[ProvidersModelsDomain(config)])

            with self.assertRaisesRegex(Exception, "outside the active settings files"):
                core.export(
                    ["providers_models"],
                    destination_token=core.file_capabilities.register(config, "export"),
                )


class ServiceStatusProjectionTests(unittest.TestCase):
    """What a window's snapshot read is allowed to reuse.

    The service row draws whatever this answers, so a transitional answer must
    never be served twice: doing that is what left a window stating "starting"
    for seconds after the proxy had already answered.
    """

    def test_a_transitional_answer_is_not_served_from_the_cache(self) -> None:
        from young_router.core.operations import CoreServiceController

        with tempfile.TemporaryDirectory() as directory:
            controller = CoreServiceController(Path(directory))
            with mock.patch.object(controller, "_pid", return_value=None), mock.patch.object(
                controller, "_health", return_value=False
            ):
                self.assertEqual("stopped", controller.status(force=False)["state"])

            # The proxy comes up between two window reads.
            with mock.patch.object(controller, "_pid", return_value=os.getpid()), mock.patch.object(
                controller, "_health", return_value=True
            ):
                self.assertEqual("running", controller.status(force=False)["state"])

    def test_a_settled_answer_is_reused_for_the_open_windows(self) -> None:
        from young_router.core.operations import CoreServiceController

        with tempfile.TemporaryDirectory() as directory:
            controller = CoreServiceController(Path(directory))
            health = mock.Mock(return_value=True)
            with mock.patch.object(controller, "_pid", return_value=os.getpid()), mock.patch.object(
                controller, "_health", health
            ):
                self.assertEqual("running", controller.status(force=False)["state"])
                self.assertEqual("running", controller.status(force=False)["state"])

            self.assertEqual(1, health.call_count)

    def test_a_liveness_probe_cannot_hold_a_window_for_half_a_second(self) -> None:
        """A booting proxy holds its port long before it can answer on it.

        The probe crossed a loopback socket with a 0.5 s wait, and a *negative*
        answer is deliberately not cached long, so every open window's snapshot
        paid that wait once per poll for as long as the boot lasted.  The proxy
        answers a healthy probe in about a millisecond, so the bound is far
        above the healthy case and well inside one window's budget.
        """


        self.assertLessEqual(
            operations_module.SERVICE_HEALTH_PROBE_TIMEOUT_SECONDS, 0.2
        )
        self.assertGreaterEqual(
            operations_module.SERVICE_HEALTH_PROBE_TIMEOUT_SECONDS, 0.05
        )

    def test_a_timed_out_probe_is_not_repaid_by_every_poll(self) -> None:
        """A silent port must not cost one full timeout per snapshot."""

        import socket
        import threading

        from young_router.core.operations import CoreServiceController

        # A listener that accepts and never answers: a master still importing
        # its runtime looks exactly like this from the outside.
        server = socket.socket()
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server.bind(("127.0.0.1", 0))
        server.listen(64)
        held: list[socket.socket] = []

        def accept() -> None:
            while True:
                try:
                    held.append(server.accept()[0])
                except OSError:
                    return

        threading.Thread(target=accept, daemon=True).start()

        def cleanup() -> None:
            server.close()
            for item in held:
                try:
                    item.close()
                except OSError:
                    pass

        self.addCleanup(cleanup)
        port = server.getsockname()[1]

        with tempfile.TemporaryDirectory() as directory:
            controller = CoreServiceController(Path(directory))
            with mock.patch.object(controller, "_pid", return_value=os.getpid()), \
                    mock.patch.object(controller, "_effective_port", return_value=port), \
                    mock.patch.object(
                        controller, "_recorded_proxy_within_startup_grace", return_value=True
                    ):
                started = time.perf_counter()
                first = controller.status(force=False)
                first_ms = (time.perf_counter() - started) * 1000.0
                started = time.perf_counter()
                second = controller.status(force=False)
                second_ms = (time.perf_counter() - started) * 1000.0

        self.assertEqual("starting", first["state"])
        self.assertEqual("starting", second["state"])
        self.assertLess(
            first_ms,
            250.0,
            "one probe may not hold a window for more than its own budget",
        )
        self.assertLess(
            second_ms,
            50.0,
            "an unanswered probe was paid again by the next read",
        )


class OwnershipTokenMemoTests(unittest.TestCase):
    """The token check answers for a second instead of spawning `ps` per snapshot.

    Every window's snapshot asks whether this Core still owns the proxy, and
    while the proxy is stopped, starting or unhealthy the answer is not cached
    anywhere: each ask spawned `ps eww` -- 10 to 20 ms, or its own second when
    the process table is wedged -- on the state-lock-free snapshot path every
    window shares.  The identity beside it was already memoized for a second;
    this is the other half.
    """

    def tearDown(self) -> None:
        CoreServiceController._process_token_memo.clear()

    def test_a_second_call_within_the_window_does_not_spawn(self) -> None:
        controller = CoreServiceController(tempfile.mkdtemp())
        calls: list[list[str]] = []

        def run(command, **_kwargs):
            calls.append(list(command))
            return subprocess.CompletedProcess(command, 0, stdout=f"ps eww {operations_module.OWNER_TOKEN_ENV}=abc\n", stderr="")

        with mock.patch("young_router.core.operations.os.name", "posix"), mock.patch(
            "young_router.core.operations.subprocess.run", side_effect=run
        ):
            self.assertTrue(controller._posix_process_has_token(4811, "abc"))
            self.assertTrue(controller._posix_process_has_token(4811, "abc"))
        self.assertEqual(1, len(calls), "the token check spawned `ps` twice in one second")

    def test_a_different_token_is_asked_again(self) -> None:
        controller = CoreServiceController(tempfile.mkdtemp())
        calls: list[list[str]] = []

        def run(command, **_kwargs):
            calls.append(list(command))
            return subprocess.CompletedProcess(command, 0, stdout=f"ps eww {operations_module.OWNER_TOKEN_ENV}=abc\n", stderr="")

        with mock.patch("young_router.core.operations.os.name", "posix"), mock.patch(
            "young_router.core.operations.subprocess.run", side_effect=run
        ):
            self.assertTrue(controller._posix_process_has_token(4811, "abc"))
            self.assertFalse(controller._posix_process_has_token(4811, "another-token"))
        self.assertEqual(2, len(calls))


class InheritedGatewaySocketTests(unittest.TestCase):
    """A socket unit's descriptor is what the proxy is told to serve.

    Measured 2026-11-20: a restart closed the published port for 18 s (eight
    workers importing LiteLLM), and nginx -- which only holds a request when the
    connection is established -- answered 316 of them with its own 502.  With
    the listener owned by systemd the port never closes, connections wait in the
    backlog, and a reverse proxy holds the client until the answer arrives.
    """

    def setUp(self) -> None:
        import os

        self.os = os
        self.saved = {key: os.environ.get(key) for key in ("LISTEN_FDS", "LISTEN_PID", "LISTEN_FDNAMES")}
        for key in self.saved:
            os.environ.pop(key, None)

    def tearDown(self) -> None:
        for key, value in self.saved.items():
            if value is None:
                self.os.environ.pop(key, None)
            else:
                self.os.environ[key] = value

    def _controller(self):
        return operations_module

    def test_no_descriptor_without_socket_activation(self) -> None:
        operations = self._controller()
        controller = operations.CoreServiceController.__new__(
            operations.CoreServiceController
        )

        self.assertIsNone(controller._inherited_gateway_socket())

    @unittest.skipIf(os.name == "nt", "Windows does not inherit a systemd descriptor")
    def test_the_first_systemd_descriptor_is_the_gateway(self) -> None:
        operations = self._controller()
        controller = operations.CoreServiceController.__new__(
            operations.CoreServiceController
        )
        self.os.environ["LISTEN_FDS"] = "1"
        self.os.environ["LISTEN_PID"] = str(self.os.getpid())

        self.assertEqual(3, controller._inherited_gateway_socket())

    def test_a_descriptor_addressed_to_another_process_is_not_ours(self) -> None:
        operations = self._controller()
        controller = operations.CoreServiceController.__new__(
            operations.CoreServiceController
        )
        self.os.environ["LISTEN_FDS"] = "1"
        self.os.environ["LISTEN_PID"] = str(self.os.getpid() + 1)

        self.assertIsNone(controller._inherited_gateway_socket())

    @unittest.skipIf(os.name == "nt", "Windows does not inherit a systemd descriptor")
    def test_start_reports_the_port_the_inherited_listener_owns(self) -> None:
        """The bound socket is already occupied; searching would probe the wrong port."""

        with tempfile.TemporaryDirectory() as directory, socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen(8)
            port = listener.getsockname()[1]
            fd = listener.fileno()
            configured_port = str(4401 if port != 4401 else 4402)
            controller = CoreServiceController(directory)
            process = mock.Mock(pid=4242)
            process.poll.return_value = None
            with (
                mock.patch.dict(os.environ, {"YOUNG_ROUTER_HOST_PROFILE": "gateway", "LITELLM_PORT": configured_port}),
                mock.patch.object(controller, "_inherited_gateway_socket", return_value=fd),
                mock.patch.object(controller, "_stage_runtime_config"),
                mock.patch.object(controller, "_runtime_env", return_value={"LITELLM_PORT": configured_port}),
                mock.patch.object(controller, "_process_identity", return_value="test-process"),
                mock.patch.object(controller, "_posix_process_has_token", return_value=True),
                mock.patch.object(controller, "_health", side_effect=[False, True, True]) as health,
                mock.patch.object(controller, "_port_available") as available,
                mock.patch.object(controller, "_stop_process_group"),
                mock.patch.object(operations_module.subprocess, "Popen", return_value=process) as popen,
            ):
                result = controller.start()

            available.assert_not_called()
            self.assertEqual("running", result["state"])
            self.assertEqual(port, result["port"])
            self.assertEqual(port, controller._recorded_port())
            health.assert_called_with(port)
            command = popen.call_args.args[0]
            self.assertEqual(str(port), command[command.index("--port") + 1])
            self.assertEqual(str(port), popen.call_args.kwargs["env"]["LITELLM_PORT"])
            self.assertEqual(str(fd), popen.call_args.kwargs["env"]["YOUNG_ROUTER_PROXY_LISTEN_FD"])
            self.assertEqual((fd,), popen.call_args.kwargs["pass_fds"])
            self.assertEqual(port, listener.getsockname()[1])


if __name__ == "__main__":
    unittest.main()
