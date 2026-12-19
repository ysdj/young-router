from __future__ import annotations

import contextlib
import json
import importlib.util
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import stat
import sys
import inspect
import tempfile
import tomllib
import textwrap
import yaml
import threading
import time
import unittest
from unittest import mock

from young_router.core.domains import DomainError
from young_router.core.domains.codex import CodexSettingsDomain
from young_router.core.domains.providers_models import ProvidersModelsDomain
from young_router.adapters import modelprint
from young_router.core.domains.relay_accounts import RelayAccountsDomain
from young_router.core.domains.runtime import RuntimeSettingsDomain
from young_router.core.domains.webdav import WebDAVSettingsDomain
from young_router.webdav import core as webdav_core
from young_router.core.model_catalog import catalog_is_current
from young_router.core.service import CoreError, CoreStore
from young_router.core.runtime_settings_io import RuntimeSettingSpec


PROVIDER_CONFIG = """
providers:
  primary:
    api_base: "https://example.test/v1"
    api_keys:
      - name: default
        value: "replace-me-secret"
    future_provider_field:
      keep: true
model_list:
  - model_name: default-chat
    litellm_params:
      model: openai/default-chat
      api_base: "https://example.test/v1"
      api_key: "replace-me-secret"
      future_param: keep
    model_info:
      id: "00000071"
      provider: primary
      upstream_url_surface: openai/responses
      supported_upstream_url_surfaces: [openai/responses]
      future_info: keep
litellm_settings:
  public_model_groups: [default-chat]
future_top_level:
  keep: true
# The Codex catalog source is the proxy's authenticated ``/v1/models``, so it
# needs the key a client would present.  ``local_api_key`` deliberately refuses
# a document whose key it cannot read -- answering with the built-in placeholder
# makes the request fail as a database error instead -- and that refusal made the
# catalog tests report "Young Router is not running or exposes no models"
# whatever their endpoint stub answered.
general_settings:
  master_key: sk-synthetic-master
"""


DEEP_TEST_MODEL = "gpt-6.1-sol"
DEEP_TEST_PROTOCOL = "openai"


def deep_test_config(model_name: str = DEEP_TEST_MODEL, *, protocol_mode: str = "") -> str:
    """The provider fixture renamed to a model the staged scan program carries."""

    config = textwrap.dedent(PROVIDER_CONFIG).lstrip().replace("default-chat", model_name)
    config = config.replace("upstream_url_surface: openai/responses", "upstream_url_surface: anthropic")
    if protocol_mode:
        config = config.replace(
            "upstream_url_surface: anthropic",
            f"upstream_url_surface: anthropic\n      upstream_protocol_mode: {protocol_mode}",
            1,
        )
    return config


@contextlib.contextmanager
def degradation_engine(
    *,
    decision: dict[str, object] | None = None,
    supported: bool = True,
    engine: dict[str, object] | None = None,
    error: BaseException | None = None,
    model: str = DEEP_TEST_MODEL,
    protocol: str = DEEP_TEST_PROTOCOL,
):
    """Patch the modelprint adapter so a test never needs the staged tables."""

    resolved_engine = engine or {
        "name": "modelprint",
        "source": "test",
        "license": "MIT",
        "revision": "test",
        "staged_at": "",
        "mode": "quick",
        "available": True,
    }
    resolved_plan = (
        {
            "includes_degradation": True,
            "target": model,
            "protocol": protocol,
            "surface": "anthropic" if protocol == "anthropic" else "openai/chat",
            "probes": ["tok-english"],
            "reason": "",
        }
        if supported
        else {
            "includes_degradation": False,
            "target": model,
            "protocol": protocol,
            "surface": "",
            "probes": [],
            "reason": "no-baseline",
        }
    )

    def run_probes(**_kwargs: object) -> dict[str, object]:
        if error is not None:
            raise error
        return dict(decision or {})

    with mock.patch.object(modelprint, "plan", return_value=dict(resolved_plan)), mock.patch.object(
        modelprint, "engine", return_value=resolved_engine
    ), mock.patch.object(modelprint, "run", side_effect=run_probes) as staged:
        yield staged



class ProvidersModelsDomainTests(unittest.TestCase):
    def test_account_login_provider_stages_the_openai_adapter(self) -> None:
        from young_router.core.provider_auth import ProviderAuthManager

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "config.yaml"
            path.write_text("providers: {}\nmodel_list: []\n", encoding="utf-8")
            domain = ProvidersModelsDomain(path, auth_manager=ProviderAuthManager(root))

            snapshot = domain.dispatch(
                "service_provider.add",
                {
                    "provider": {
                        "name": "account-provider",
                        "auth_kind": "openai_login",
                    }
                },
            )
            provider = snapshot["providers"][0]
            self.assertEqual("openai_login", provider["auth_kind"])
            self.assertEqual([], provider["api_key_names"])
            self.assertEqual("signed_out", provider["auth_status"])

            snapshot = domain.dispatch(
                "model.add",
                {
                    "provider_id": provider["id"],
                    "model": {"name": "gpt-5.4", "upstream_model": "gpt-5.4"},
                },
            )
            model = snapshot["providers"][0]["models"][0]
            self.assertEqual("chatgpt/gpt-5.4", model["litellm_model"])
            self.assertEqual("openai/responses", model["upstream_url_surface"])
            self.assertEqual("fixed", model["upstream_protocol_mode"])

            # Claude's device login is gone: the service surface refuses the
            # kind instead of minting a row whose sign-in this build cannot run,
            # and no secret field exists to paste a token into.
            with self.assertRaisesRegex(DomainError, "login type is unavailable"):
                domain.dispatch(
                    "service_provider.add",
                    {
                        "provider": {
                            "name": "account-claude",
                            "auth_kind": "claude_login",
                        }
                    },
                )
            with self.assertRaisesRegex(DomainError, "secret field is unavailable"):
                domain.stage_secret("provider_auth_token", provider["id"], "sk-ant-oat" + "synthetic0" * 4)

    def test_relay_provider_source_sets_name_and_url_atomically(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config_path = root / "config.yaml"
            config_path.write_text(textwrap.dedent(PROVIDER_CONFIG).lstrip(), encoding="utf-8")
            relay = RelayAccountsDomain(root / "relay")
            station = relay.dispatch(
                "station.add",
                {
                    "name": "Relay Station",
                    "origin": "https://relay.example.test",
                    "type": "newapi",
                },
            )["stations"][0]
            providers = ProvidersModelsDomain(config_path)
            core = CoreStore(domains=[relay, providers])
            provider_id = core.snapshot()["domains"]["providers_models"]["providers"][0]["editor_id"]

            core.dispatch(
                {
                    "domain": "providers_models",
                    "type": "provider.select_relay_station",
                    "payload": {"provider_id": provider_id, "station_id": station["id"]},
                }
            )

            selected = core.snapshot()["domains"]["providers_models"]["providers"][0]
            self.assertEqual("Relay Station", selected["name"])
            self.assertEqual("https://relay.example.test", selected["api_base"])
            self.assertEqual("relay", selected["provider_type"])
            self.assertEqual(station["id"], selected["relay_station_id"])
            self.assertEqual("Relay Station", selected["models"][0]["provider"])
            # The route inherits its provider's address instead of carrying a
            # second copy of it: one provider, one base URL.
            self.assertEqual("", selected["models"][0]["api_base"])

            with self.assertRaisesRegex(CoreError, "set by its station"):
                core.dispatch(
                    {
                        "domain": "providers_models",
                        "type": "provider.patch",
                        "payload": {"provider_id": provider_id, "changes": {"name": "mixed"}},
                    }
                )
            with self.assertRaisesRegex(CoreError, "Select a relay station"):
                core.dispatch(
                    {
                        "domain": "providers_models",
                        "type": "provider.patch",
                        "payload": {
                            "provider_id": provider_id,
                            "changes": {"provider_type": "relay", "relay_station_id": station["id"]},
                        },
                    }
                )

            core.dispatch(
                {
                    "domain": "providers_models",
                    "type": "provider.patch",
                    "payload": {
                        "provider_id": provider_id,
                        "changes": {"provider_type": "custom", "relay_station_id": ""},
                    },
                }
            )
            core.dispatch(
                {
                    "domain": "providers_models",
                    "type": "provider.patch",
                    "payload": {
                        "provider_id": provider_id,
                        "changes": {
                            "provider_type": "custom",
                            "relay_station_id": "",
                            "extra": {
                                "x-young-router-provider-source": {
                                    "kind": "relay",
                                    "station_id": station["id"],
                                }
                            },
                        },
                    },
                }
            )
            core.dispatch(
                {
                    "domain": "providers_models",
                    "type": "provider.patch",
                    "payload": {
                        "provider_id": provider_id,
                        "changes": {"name": "Custom Provider", "endpoint": "https://custom.example.test/v1"},
                    },
                }
            )
            custom = core.snapshot()["domains"]["providers_models"]["providers"][0]
            self.assertEqual("custom", custom["provider_type"])
            self.assertEqual("", custom["relay_station_id"])
            self.assertEqual(
                {"kind": "custom"},
                custom["extra"]["x-young-router-provider-source"],
            )
            self.assertEqual("Custom Provider", custom["name"])
            self.assertEqual("https://custom.example.test/v1", custom["api_base"])
            self.assertEqual("Custom Provider", custom["models"][0]["provider"])
            # The route inherits its provider's address instead of carrying a
            # second copy of it: one provider, one base URL.
            self.assertEqual("", custom["models"][0]["api_base"])

            providers.apply()
            saved = config_path.read_text(encoding="utf-8")
            self.assertIn("x-young-router-provider-source: {kind: custom}", saved)
            reloaded = ProvidersModelsDomain(config_path).snapshot()["providers"][0]
            self.assertEqual("custom", reloaded["provider_type"])
            self.assertEqual("", reloaded["relay_station_id"])

    def test_canonical_actions_stage_and_apply_without_exposing_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text(textwrap.dedent(PROVIDER_CONFIG).lstrip(), encoding="utf-8")
            domain = ProvidersModelsDomain(path)

            snapshot = domain.snapshot()
            self.assertNotIn("replace-me-secret", json.dumps(snapshot))
            self.assertNotIn(str(path), json.dumps(snapshot))
            domain.dispatch("provider.patch", {"provider_id": "primary", "changes": {"endpoint": "https://example.com/v1"}})
            domain.dispatch("model.patch", {"provider_id": "primary", "model_id": "00000071", "changes": {"upstream_model": "openai/fast-chat"}})
            domain.dispatch("provider.add", {"provider": {"name": "backup", "enabled": True, "models": []}})
            domain.dispatch("provider.move", {"provider_id": "backup", "direction": "up"})
            self.assertTrue(domain.validate()["valid"])

            result = domain.apply()

            self.assertTrue(result["applied"])
            saved = path.read_text(encoding="utf-8")
            self.assertIn("future_top_level", saved)
            self.assertIn("future_param", saved)
            self.assertIn("future_info", saved)
            self.assertIn("openai/fast-chat", saved)
            self.assertEqual(0o600, stat.S_IMODE(path.stat().st_mode))

    def test_core_snapshot_keeps_api_key_labels_without_exposing_values(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text(textwrap.dedent(PROVIDER_CONFIG).lstrip(), encoding="utf-8")

            snapshot = CoreStore(domains=[ProvidersModelsDomain(path)]).snapshot()
            provider = snapshot["domains"]["providers_models"]["providers"][0]

            self.assertEqual(["default"], provider["api_key_names"])
            self.assertEqual("default", provider["models"][0]["api_key_name"])
            self.assertEqual(1, len(provider["key_states"]))
            key_state = provider["key_states"][0]
            self.assertEqual("default", key_state["name"])
            self.assertTrue(key_state["configured"])
            self.assertEqual(1, key_state["model_count"])
            self.assertRegex(key_state["id"], r"^provider-slot-[0-9a-f]{32}$")
            self.assertEqual({"kind": "independent"}, key_state["source"])
            self.assertNotIn("replace-me-secret", json.dumps(snapshot))

    def test_provider_model_contract_has_no_upstream_billing_state_or_action(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text(textwrap.dedent(PROVIDER_CONFIG).lstrip(), encoding="utf-8")
            domain = ProvidersModelsDomain(path)

            model = domain.snapshot()["providers"][0]["models"][0]

            self.assertNotIn("billing", model)
            self.assertNotIn("multiplier", model)
            with self.assertRaisesRegex(DomainError, "action is unavailable"):
                domain.dispatch("providers.refresh_multiplier")

    def test_model_api_key_configured_requires_the_selected_named_key_value(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text(textwrap.dedent(PROVIDER_CONFIG).lstrip(), encoding="utf-8")
            domain = ProvidersModelsDomain(path)
            domain.dispatch("provider.key_add", {"provider_id": "primary", "name": "secondary"})
            empty = domain.dispatch(
                "model.patch",
                {"provider_id": "primary", "model_id": "00000071", "changes": {"api_key_name": "secondary", "api_key": ""}},
            )
            empty_model = empty["providers"][0]["models"][0]
            self.assertIs(empty_model["api_key_configured"], False)
            self.assertEqual(False, empty["providers"][0]["key_states"][1]["configured"])

            domain.stage_secret("api_key", "primary\x1fsecondary", "replace-me-secondary-secret")
            configured = domain.snapshot()
            configured_model = configured["providers"][0]["models"][0]
            self.assertIs(configured_model["api_key_configured"], True)
            self.assertEqual(True, configured["providers"][0]["key_states"][1]["configured"])

            domain.dispatch(
                "model.patch",
                {"provider_id": "primary", "model_id": "00000071", "changes": {"api_key_name": "missing", "api_key": ""}},
            )
            missing_model = domain.snapshot()["providers"][0]["models"][0]
            self.assertIs(missing_model["api_key_configured"], False)

    def test_apply_refuses_an_external_disk_change(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            source = textwrap.dedent(PROVIDER_CONFIG).lstrip()
            path.write_text(source, encoding="utf-8")
            domain = ProvidersModelsDomain(path)
            domain.dispatch("provider.patch", {"provider_id": "primary", "changes": {"enabled": False}})
            path.write_text(source + "external_change: true\n", encoding="utf-8")

            with self.assertRaisesRegex(DomainError, "changed on disk"):
                domain.apply()

    def test_first_apply_creates_private_config_and_rejects_concurrent_target(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "nested" / "config.yaml"
            domain = ProvidersModelsDomain(path)
            domain.dispatch(
                "provider.add",
                {"provider": {"name": "primary", "api_base": "https://example.test/v1", "enabled": True, "models": []}},
            )
            domain.apply()

            self.assertTrue(path.is_file())
            self.assertEqual(0o600, stat.S_IMODE(path.stat().st_mode))
            self.assertEqual(0o700, stat.S_IMODE(path.parent.stat().st_mode))

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            domain = ProvidersModelsDomain(path)
            domain.dispatch("provider.add", {"provider": {"name": "primary", "models": []}})
            path.write_text(textwrap.dedent(PROVIDER_CONFIG).lstrip(), encoding="utf-8")

            with self.assertRaisesRegex(DomainError, "changed on disk"):
                domain.apply()

    def test_new_provider_gets_a_core_owned_blank_named_key_slot(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            domain = ProvidersModelsDomain(Path(directory) / "config.yaml")
            snapshot = domain.dispatch(
                "provider.add",
                {
                    "provider": {
                        "name": "primary",
                        "models": [],
                        "create_default_api_key": True,
                    }
                },
            )

            provider = snapshot["providers"][0]
            self.assertEqual(["default"], provider["api_key_names"])
            self.assertFalse(provider["api_key_configured"])
            self.assertNotIn("value", json.dumps(snapshot))
            self.assertTrue(domain.validate()["valid"])
            domain.apply()
            self.assertEqual(["default"], domain.snapshot()["providers"][0]["api_key_names"])

            named = domain.dispatch(
                "provider.add",
                {
                    "provider": {
                        "name": "named",
                        "models": [],
                        "create_default_api_key": True,
                        "initial_api_key_name": "coral",
                    }
                },
            )
            self.assertEqual(["coral"], named["providers"][1]["api_key_names"])
            self.assertNotIn("value", json.dumps(named))

    def test_new_draft_ids_stay_stable_across_move_and_order_remains_numeric(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            domain = ProvidersModelsDomain(Path(directory) / "config.yaml")
            domain.dispatch("provider.add", {"provider": {"name": "", "models": []}})
            first = domain.snapshot()["providers"][0]["id"]
            domain.dispatch("provider.add", {"provider": {"name": "backup", "models": []}})
            domain.dispatch("provider.move", {"provider_id": first, "direction": "down"})
            moved = next(item for item in domain.snapshot()["providers"] if not item["name"])
            domain.dispatch("model.add", {"provider_id": first, "model": {"name": "", "order": 2}})
            model = next(item for item in domain.snapshot()["providers"] if not item["name"])["models"][0]

            self.assertEqual(first, moved["id"])
            self.assertTrue(model["editor_id"].startswith("model-"))
            self.assertRegex(model["id"], r"^[0-9a-f]{8}$")
            self.assertEqual(2, model["order"])

    def test_new_models_default_to_zero_order_and_fetch_batches_share_one_add_action(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text(textwrap.dedent(PROVIDER_CONFIG).lstrip(), encoding="utf-8")
            domain = ProvidersModelsDomain(path)
            provider_id = domain.snapshot()["providers"][0]["editor_id"]

            domain.dispatch(
                "model.add",
                {
                    "provider_id": provider_id,
                    "model": {"name": "manual", "upstream_model": "manual", "api_key_name": "default"},
                },
            )
            batch = domain.dispatch(
                "model.add_many",
                {
                    "provider_id": provider_id,
                    "models": [
                        {
                            "name": "fetched-one",
                            "upstream_model": "fetched-one",
                            "api_key_name": "default",
                            "supports_web_search": True,
                        },
                        {
                            "name": "fetched-two",
                            "upstream_model": "fetched-two",
                            "api_key_name": "default",
                            "supports_responses_web_search": False,
                        },
                    ],
                },
            )

            models = batch["providers"][0]["models"]
            added = [model for model in models if model["name"] in {"manual", "fetched-one", "fetched-two"}]
            self.assertEqual(3, len(added))
            self.assertEqual([0, 0, 0], [model["order"] for model in added])
            self.assertEqual(3, len({model["editor_id"] for model in added}))
            private_models = domain.export(include_sensitive=True)["providers"][0]["models"]
            by_name = {model["model_name"]: model for model in private_models}
            self.assertEqual({"supports_web_search": True}, by_name["fetched-one"]["model_info_extra"])
            self.assertEqual(
                {"supports_responses_web_search": False},
                by_name["fetched-two"]["model_info_extra"],
            )
            domain.apply()
            reloaded = ProvidersModelsDomain(path).export(include_sensitive=True)
            reloaded_models = {
                model["model_name"]: model
                for model in reloaded["providers"][0]["models"]
            }
            self.assertEqual(
                {"supports_web_search": True},
                reloaded_models["fetched-one"]["model_info_extra"],
            )
            self.assertEqual(
                {"supports_responses_web_search": False},
                reloaded_models["fetched-two"]["model_info_extra"],
            )

    def test_a_live_create_stays_before_the_parked_rows_across_apply(self) -> None:
        """A row the user just made must not move when the document is written.

        ``save_config`` writes one provider's live models to ``model_list`` and
        its parked ones to the disabled companion, and the read-back appends
        every live entry before every parked one.  A live \uff0b create that was
        simply appended therefore hopped over that provider's parked rows on the
        first Apply; the staged order is the written order now.
        """

        source = textwrap.dedent(
            """
            providers:
              primary:
                api_base: "https://example.test/v1"
                api_keys:
                  - name: default
                    value: "replace-me-secret"
            model_list:
              - model_name: live-one
                litellm_params:
                  model: openai/live-one
                  api_base: "https://example.test/v1"
                  api_key: "replace-me-secret"
                model_info:
                  id: "000000a1"
                  provider: primary
              - model_name: parked-one
                litellm_params:
                  model: openai/parked-one
                  api_base: "https://example.test/v1"
                  api_key: "replace-me-secret"
                model_info:
                  id: "000000a2"
                  provider: primary
                  x-young-router-model-enabled: false
            litellm_settings:
              public_model_groups: [live-one]
            """
        ).lstrip()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text(source, encoding="utf-8")
            domain = ProvidersModelsDomain(path)
            provider_id = domain.snapshot()["providers"][0]["editor_id"]
            self.assertEqual(
                ["live-one", "parked-one"],
                [model["model_name"] for model in domain.export(include_sensitive=True)["providers"][0]["models"]],
            )

            domain.dispatch(
                "model.add",
                {
                    "provider_id": provider_id,
                    "model": {"name": "live-two", "upstream_model": "live-two", "api_key_name": "default"},
                },
            )
            staged = [
                model["model_name"]
                for model in domain.export(include_sensitive=True)["providers"][0]["models"]
            ]
            self.assertEqual(["live-one", "live-two", "parked-one"], staged)

            domain.apply()
            reloaded = [
                model["model_name"]
                for model in ProvidersModelsDomain(path).export(include_sensitive=True)["providers"][0]["models"]
            ]
            self.assertEqual(staged, reloaded)
            companion = (path.parent / "config.disabled-models.yaml").read_text(encoding="utf-8")
            self.assertIn("parked-one", companion)
            self.assertNotIn("live-two", companion)

    def test_new_model_uses_public_name_as_upstream_when_route_is_blank(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text(textwrap.dedent(PROVIDER_CONFIG).lstrip(), encoding="utf-8")
            domain = ProvidersModelsDomain(path)
            provider_id = domain.snapshot()["providers"][0]["editor_id"]

            added = domain.dispatch(
                "model.add",
                {
                    "provider_id": provider_id,
                    "model": {"name": "draft-chat"},
                },
            )["providers"][0]["models"][-1]
            self.assertEqual("draft-chat", added["name"])
            self.assertEqual("draft-chat", added["upstream_model"])
            self.assertEqual("openai/draft-chat", added["litellm_model"])

            blank_route = domain.dispatch(
                "model.add",
                {
                    "provider_id": provider_id,
                    "model": {"name": "empty-route", "litellm_model": ""},
                },
            )["providers"][0]["models"][-1]
            self.assertEqual("empty-route", blank_route["upstream_model"])

    def test_model_name_patch_fills_only_an_empty_upstream_route(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text(textwrap.dedent(PROVIDER_CONFIG).lstrip(), encoding="utf-8")
            domain = ProvidersModelsDomain(path)
            provider_id = domain.snapshot()["providers"][0]["editor_id"]
            added = domain.dispatch(
                "model.add",
                {"provider_id": provider_id, "model": {"name": ""}},
            )["providers"][0]["models"][-1]

            domain.dispatch(
                "model.patch",
                {
                    "provider_id": provider_id,
                    "model_id": added["editor_id"],
                    "changes": {"name": "named-route"},
                },
            )
            patched = domain.snapshot()["providers"][0]["models"][-1]
            self.assertEqual("named-route", patched["name"])
            self.assertEqual("named-route", patched["upstream_model"])

            domain.dispatch(
                "model.patch",
                {
                    "provider_id": provider_id,
                    "model_id": patched["editor_id"],
                    "changes": {"upstream_model": "different-route"},
                },
            )
            domain.dispatch(
                "model.patch",
                {
                    "provider_id": provider_id,
                    "model_id": patched["editor_id"],
                    "changes": {"name": "renamed-route"},
                },
            )
            explicit = domain.snapshot()["providers"][0]["models"][-1]
            self.assertEqual("renamed-route", explicit["name"])
            self.assertEqual("different-route", explicit["upstream_model"])

    def test_provider_and_model_editor_ids_survive_in_place_edits(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text(textwrap.dedent(PROVIDER_CONFIG).lstrip(), encoding="utf-8")
            domain = ProvidersModelsDomain(path)
            before = domain.snapshot()["providers"][0]
            provider_id = before["editor_id"]
            model_id = before["models"][0]["editor_id"]

            domain.dispatch(
                "provider.patch",
                {"provider_id": provider_id, "changes": {"endpoint": "https://changed.example.test/v1"}},
            )
            domain.dispatch(
                "model.patch",
                {"provider_id": provider_id, "model_id": model_id, "changes": {"upstream_model": "new-upstream"}},
            )

            after = domain.snapshot()["providers"][0]
            self.assertEqual(provider_id, after["editor_id"])
            self.assertEqual(model_id, after["models"][0]["editor_id"])
            self.assertEqual("new-upstream", after["models"][0]["upstream_model"])

            domain.apply()

            applied = domain.snapshot()["providers"][0]
            self.assertEqual(provider_id, applied["editor_id"])
            self.assertEqual(model_id, applied["models"][0]["editor_id"])

    def test_new_model_editor_id_survives_apply(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text(textwrap.dedent(PROVIDER_CONFIG).lstrip(), encoding="utf-8")
            domain = ProvidersModelsDomain(path)
            provider_id = domain.snapshot()["providers"][0]["editor_id"]

            domain.dispatch(
                "model.add",
                {
                    "provider_id": provider_id,
                    "model": {
                        "name": "alternate-chat",
                        "upstream_model": "alternate-chat",
                        "api_key_name": "default",
                        "order": 2,
                        "enabled": True,
                        "upstream_url_surface": "openai/responses",
                        "supported_upstream_url_surfaces": ["openai/responses"],
                    },
                },
            )
            added_id = domain.snapshot()["providers"][0]["models"][1]["editor_id"]

            domain.apply()

            applied = domain.snapshot()["providers"][0]
            self.assertEqual(provider_id, applied["editor_id"])
            self.assertIn(added_id, [model["editor_id"] for model in applied["models"]])

    def test_new_claude_model_defaults_to_anthropic_surface(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text(textwrap.dedent(PROVIDER_CONFIG).lstrip(), encoding="utf-8")
            domain = ProvidersModelsDomain(path)
            provider_id = domain.snapshot()["providers"][0]["editor_id"]

            domain.dispatch(
                "model.add",
                {
                    "provider_id": provider_id,
                    "model": {
                        "name": "claude-sonnet-4-5",
                        "upstream_model": "claude-sonnet-4-5",
                        "api_key_name": "default",
                        "order": 2,
                        "enabled": True,
                    },
                },
            )

            model = domain.snapshot()["providers"][0]["models"][1]
            self.assertEqual("anthropic", model["upstream_url_surface"])
            self.assertEqual("claude-sonnet-4-5", model["upstream_model"])
            self.assertEqual("anthropic/claude-sonnet-4-5", model["litellm_model"])

    def test_new_non_claude_model_defaults_to_chat_surface(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text(textwrap.dedent(PROVIDER_CONFIG).lstrip(), encoding="utf-8")
            domain = ProvidersModelsDomain(path)
            provider_id = domain.snapshot()["providers"][0]["editor_id"]

            domain.dispatch(
                "model.add",
                {
                    "provider_id": provider_id,
                    "model": {
                        "name": "kimi-k3",
                        "upstream_model": "kimi-k3",
                        "api_key_name": "default",
                        "order": 2,
                        "enabled": True,
                    },
                },
            )

            model = domain.snapshot()["providers"][0]["models"][1]
            self.assertEqual("openai/chat", model["upstream_url_surface"])
            self.assertEqual("openai/kimi-k3", model["litellm_model"])
            self.assertEqual("fallback", model["upstream_protocol_mode"])

    def test_new_gpt_model_defaults_to_responses_surface(self) -> None:
        """A GPT route starts on Responses, pinned like a Claude route.

        Responses is that family's native wire, and the Images member of it is
        excluded: ``gpt-image-*`` answers the Images wire alone, so a chat
        surface there would name a wire the route refuses.
        """

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text(textwrap.dedent(PROVIDER_CONFIG).lstrip(), encoding="utf-8")
            domain = ProvidersModelsDomain(path)
            provider_id = domain.snapshot()["providers"][0]["editor_id"]

            for order, name in ((2, "gpt-5"), (3, "gpt-image-2")):
                domain.dispatch(
                    "model.add",
                    {
                        "provider_id": provider_id,
                        "model": {
                            "name": name,
                            "upstream_model": name,
                            "api_key_name": "default",
                            "order": order,
                            "enabled": True,
                        },
                    },
                )

            models = {
                model["model_name"]: model
                for model in domain.snapshot()["providers"][0]["models"]
            }
            self.assertEqual("openai/responses", models["gpt-5"]["upstream_url_surface"])
            self.assertEqual("openai/gpt-5", models["gpt-5"]["litellm_model"])
            self.assertEqual("fixed", models["gpt-5"]["upstream_protocol_mode"])
            self.assertEqual("openai/chat", models["gpt-image-2"]["upstream_url_surface"])
            self.assertEqual("fallback", models["gpt-image-2"]["upstream_protocol_mode"])

    def test_upstream_model_is_displayed_without_prefix_and_saved_canonically(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text(textwrap.dedent(PROVIDER_CONFIG).lstrip(), encoding="utf-8")
            domain = ProvidersModelsDomain(path)
            domain.dispatch(
                "model.patch",
                {"provider_id": "primary", "model_id": "00000071", "changes": {"upstream_model": "plain-name"}},
            )
            model = domain.snapshot()["providers"][0]["models"][0]
            self.assertEqual("plain-name", model["upstream_model"])
            self.assertEqual("openai/plain-name", model["litellm_model"])
            domain.apply()
            self.assertIn("openai/plain-name", path.read_text(encoding="utf-8"))

    def test_model_api_key_name_patch_is_safe_and_survives_apply(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text(textwrap.dedent(PROVIDER_CONFIG).lstrip(), encoding="utf-8")
            domain = ProvidersModelsDomain(path)
            domain.dispatch(
                "provider.patch",
                {
                    "provider_id": "primary",
                    "changes": {
                        "api_keys": [
                            {"name": "default", "value": "replace-me-secret"},
                            {"name": "secondary", "value": "replace-me-secondary-secret"},
                        ]
                    },
                },
            )
            snapshot = domain.dispatch(
                "model.patch",
                {
                    "provider_id": "primary",
                    "model_id": "00000071",
                    "changes": {"api_key_name": "secondary"},
                },
            )

            provider = snapshot["providers"][0]
            self.assertEqual(["default", "secondary"], provider["api_key_names"])
            self.assertEqual("secondary", provider["models"][0]["api_key_name"])
            self.assertNotIn("replace-me-secret", json.dumps(snapshot))
            self.assertNotIn("replace-me-secondary-secret", json.dumps(snapshot))

            domain.apply()
            reloaded = ProvidersModelsDomain(path).snapshot()["providers"][0]
            self.assertEqual("secondary", reloaded["models"][0]["api_key_name"])

    def test_model_move_provider_uses_destination_key_without_exposing_values(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text(textwrap.dedent(PROVIDER_CONFIG).lstrip(), encoding="utf-8")
            domain = ProvidersModelsDomain(path)
            domain.dispatch(
                "provider.add",
                {
                    "provider": {
                        "name": "backup",
                        "enabled": True,
                        "api_base": "https://backup.example.test/v1",
                        "api_key": "replace-me-backup-secret",
                        "api_keys": [
                            {"name": "backup-first", "value": "replace-me-backup-secret"},
                            {"name": "backup-second", "value": "replace-me-other-secret"},
                        ],
                        "models": [],
                    }
                },
            )

            snapshot = domain.dispatch(
                "model.move_provider",
                {
                    "provider_id": "primary",
                    "model_id": "00000071",
                    "destination_provider_id": "backup",
                },
            )
            providers = {provider["name"]: provider for provider in snapshot["providers"]}
            self.assertEqual([], providers["primary"]["models"])
            self.assertEqual(["backup-first", "backup-second"], providers["backup"]["api_key_names"])
            moved = providers["backup"]["models"][0]
            self.assertEqual("backup", moved["provider"])
            self.assertEqual("", moved["api_base"])
            self.assertEqual("backup-first", moved["api_key_name"])
            self.assertNotIn("replace-me-secret", json.dumps(snapshot))
            self.assertNotIn("replace-me-backup-secret", json.dumps(snapshot))
            self.assertNotIn("replace-me-other-secret", json.dumps(snapshot))

            domain.apply()
            reloaded = ProvidersModelsDomain(path).snapshot()
            reloaded_providers = {provider["name"]: provider for provider in reloaded["providers"]}
            reloaded_model = reloaded_providers["backup"]["models"][0]
            self.assertEqual("backup", reloaded_model["provider"])
            self.assertEqual("backup-first", reloaded_model["api_key_name"])

    def test_model_move_provider_prefers_a_same_named_destination_key(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text(textwrap.dedent(PROVIDER_CONFIG).lstrip(), encoding="utf-8")
            domain = ProvidersModelsDomain(path)
            domain.dispatch(
                "provider.add",
                {
                    "provider": {
                        "name": "backup",
                        "enabled": True,
                        "api_base": "https://backup.example.test/v1",
                        "api_key": "replace-me-backup-secret",
                        "api_keys": [
                            {"name": "backup-first", "value": "replace-me-backup-secret"},
                            {"name": "default", "value": "replace-me-default-secret"},
                        ],
                        "models": [],
                    }
                },
            )

            snapshot = domain.dispatch(
                "model.move_provider",
                {
                    "provider_id": "primary",
                    "model_id": "00000071",
                    "destination_provider_id": "backup",
                },
            )
            providers = {provider["name"]: provider for provider in snapshot["providers"]}
            moved = providers["backup"]["models"][0]
            # The destination offers a ProviderKey with the moved model's own
            # key name, so the move keeps the route identity instead of
            # silently re-pointing the model at another credential.
            self.assertEqual("default", moved["api_key_name"])
            destination_slot = next(
                slot
                for slot in providers["backup"]["key_states"]
                if slot["name"] == "default"
            )
            self.assertEqual(destination_slot["id"], moved["provider_key_id"])
            self.assertNotIn("replace-me-default-secret", json.dumps(snapshot))

            domain.apply()
            reloaded = ProvidersModelsDomain(path).snapshot()
            reloaded_providers = {provider["name"]: provider for provider in reloaded["providers"]}
            self.assertEqual("default", reloaded_providers["backup"]["models"][0]["api_key_name"])

    def test_provider_key_actions_stage_values_only_through_named_secret_targets(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text(textwrap.dedent(PROVIDER_CONFIG).lstrip(), encoding="utf-8")
            domain = ProvidersModelsDomain(path)

            pending = domain.dispatch(
                "provider.key_add",
                {"provider_id": "primary", "name": "secondary"},
            )
            self.assertEqual(["default", "secondary"], pending["providers"][0]["api_key_names"])
            self.assertFalse(domain.secret_present("api_key", "primary\x1fsecondary"))
            self.assertTrue(domain.validate()["valid"])
            self.assertNotIn("value", json.dumps(pending))

            domain.stage_secret("api_key", "primary\x1fsecondary", "replace-me-secondary-secret")
            self.assertTrue(domain.secret_present("api_key", "primary\x1fsecondary"))
            self.assertTrue(domain.secret_present("api_key", "primary"))
            self.assertTrue(domain.validate()["valid"])

            renamed = domain.dispatch(
                "provider.key_patch",
                {"provider_id": "primary", "old_name": "secondary", "name": "fallback"},
            )
            provider = renamed["providers"][0]
            self.assertEqual(["default", "fallback"], provider["api_key_names"])
            domain.dispatch(
                "model.patch",
                {
                    "provider_id": "primary",
                    "model_id": "00000071",
                    "changes": {"api_key_name": "fallback"},
                },
            )
            deleted = domain.dispatch(
                "provider.key_delete",
                {"provider_id": "primary", "name": "fallback"},
            )
            provider = deleted["providers"][0]
            self.assertEqual(["default"], provider["api_key_names"])
            self.assertEqual([], provider["models"])
            self.assertNotIn("replace-me-secondary-secret", json.dumps(deleted))

            domain.apply()
            saved = path.read_text(encoding="utf-8")
            self.assertNotIn("name: fallback", saved)
            self.assertNotIn("model_name: default-chat", saved)
            self.assertIn("replace-me-secret", saved)

            emptied = ProvidersModelsDomain(path).dispatch(
                "provider.key_delete",
                {"provider_id": "primary", "name": "default"},
            )
            self.assertEqual([], emptied["providers"][0]["api_key_names"])
            self.assertEqual([], emptied["providers"][0]["models"])

    def test_provider_import_link_is_staged_only_through_native_secret_input(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            domain = ProvidersModelsDomain(Path(directory) / "config.yaml")
            link = (
                "ccswitch://v1/import?resource=provider&app=codex&name=primary"
                "&endpoint=https%3A%2F%2Fexample.test%2Fv1&apiKey=replace-me-secret"
                "&model=default-chat"
            )

            self.assertFalse(domain.secret_present("import_link"))
            domain.stage_secret("import_link", None, link)
            snapshot = domain.snapshot()
            self.assertEqual(1, snapshot["provider_count"])
            self.assertNotIn("replace-me-secret", json.dumps(snapshot))
            self.assertNotIn(link, json.dumps(snapshot))

    def test_provider_key_rename_updates_model_references_and_named_secret_only(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text(textwrap.dedent(PROVIDER_CONFIG).lstrip(), encoding="utf-8")
            domain = ProvidersModelsDomain(path)
            domain.dispatch(
                "provider.key_add",
                {"provider_id": "primary", "name": "secondary"},
            )
            domain.stage_secret("api_key", "primary\x1fsecondary", "replace-me-secondary-secret")
            domain.dispatch(
                "model.patch",
                {
                    "provider_id": "primary",
                    "model_id": "00000071",
                    "changes": {"api_key_name": "secondary"},
                },
            )

            snapshot = domain.dispatch(
                "provider.key_patch",
                {"provider_id": "primary", "old_name": "secondary", "name": "fallback"},
            )
            provider = snapshot["providers"][0]
            self.assertEqual("fallback", provider["models"][0]["api_key_name"])
            self.assertTrue(domain.secret_present("api_key", "primary\x1ffallback"))
            with self.assertRaisesRegex(DomainError, "unavailable"):
                domain.secret_present("api_key", "primary\x1fsecondary")
            with self.assertRaisesRegex(DomainError, "already in use"):
                domain.dispatch(
                    "provider.key_patch",
                    {"provider_id": "primary", "old_name": "fallback", "name": "default"},
                )
            self.assertNotIn("replace-me-secondary-secret", json.dumps(snapshot))

            domain.apply()
            reloaded = ProvidersModelsDomain(path).snapshot()["providers"][0]
            self.assertEqual(["default", "fallback"], reloaded["api_key_names"])
            self.assertEqual("fallback", reloaded["models"][0]["api_key_name"])

    def test_named_provider_key_secret_uses_the_existing_core_capability_path(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text(textwrap.dedent(PROVIDER_CONFIG).lstrip(), encoding="utf-8")
            core = CoreStore(domains=[ProvidersModelsDomain(path)])
            core.dispatch(
                {
                    "domain": "providers_models",
                    "type": "provider.key_add",
                    "payload": {"provider_id": "primary", "name": "secondary"},
                }
            )

            named_target = "primary\x1fsecondary"
            descriptor = core.secret_descriptor("providers_models", "api_key", named_target)
            self.assertEqual(named_target, descriptor["target"])
            self.assertFalse(descriptor["present"])
            result = core.stage_secret(
                "providers_models",
                "api_key",
                named_target,
                "replace-me-secondary-secret",
                revision=core.revision,
            )
            self.assertTrue(result["present"])
            self.assertNotIn("replace-me-secondary-secret", json.dumps(result))

            first_key = core.secret_descriptor("providers_models", "api_key", "primary")
            named_key = core.secret_descriptor("providers_models", "api_key", named_target)
            self.assertTrue(first_key["present"])
            self.assertTrue(named_key["present"])
            self.assertNotIn("replace-me-secondary-secret", json.dumps(core.snapshot()))

    def test_model_duplicate_uses_private_draft_and_rebuilds_deployment_id(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text(textwrap.dedent(PROVIDER_CONFIG).lstrip(), encoding="utf-8")
            domain = ProvidersModelsDomain(path)

            snapshot = domain.dispatch(
                "model.duplicate",
                {"provider_id": "primary", "model_id": "00000071"},
            )
            models = snapshot["providers"][0]["models"]
            self.assertEqual(2, len(models))
            self.assertEqual("00000071", models[0]["deployment_id"])
            self.assertRegex(models[1]["deployment_id"], r"^[0-9a-f]{8}$")
            self.assertNotEqual(models[0]["deployment_id"], models[1]["deployment_id"])
            self.assertNotEqual(models[0]["editor_id"], models[1]["editor_id"])
            self.assertNotIn("replace-me-secret", json.dumps(snapshot))

            private_models = domain.export(include_sensitive=True)["providers"][0]["models"]
            self.assertEqual("keep", private_models[1]["litellm_extra"]["future_param"])
            self.assertEqual("keep", private_models[1]["model_info_extra"]["future_info"])
            self.assertEqual("replace-me-secret", private_models[1]["api_key"])
            domain.apply()

            reloaded = ProvidersModelsDomain(path).snapshot()["providers"][0]["models"]
            self.assertEqual(2, len(reloaded))
            self.assertEqual(2, len({model["deployment_id"] for model in reloaded}))

    def test_fetch_models_and_probe_use_generic_openai_model_endpoint(self) -> None:
        requests: list[tuple[str, str]] = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                requests.append((self.path, self.headers.get("Authorization", "")))
                body = json.dumps(
                    {
                        "object": "list",
                        "data": [
                            {"id": "model-b", "supported_tools": ["web_search"]},
                            {"id": "new-cog", "type": "video"},
                            {
                                "id": "model-image",
                                "type": "image",
                                "architecture": {
                                    "input_modalities": ["text", "image"],
                                    "output_modalities": ["image"],
                                },
                                "supported_parameters": ["size", "quality"],
                                "default_parameters": {"quality": "auto"},
                            },
                            {"id": "model-a", "supports_responses_web_search": False},
                        ],
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, _format: str, *_args: object) -> None:
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            port = server.server_address[1]
            config = PROVIDER_CONFIG.replace("https://example.test/v1", f"http://127.0.0.1:{port}/v1")
            config = config.replace("openai/default-chat", "openai/new-cog")
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "config.yaml"
                path.write_text(textwrap.dedent(config).lstrip(), encoding="utf-8")
                domain = ProvidersModelsDomain(path)

                fetched = domain.dispatch("providers.fetch_models", {"provider_id": "primary"})[
                    "operation_summary"
                ]
                reloaded = ProvidersModelsDomain(path).snapshot()["providers"][0]["models"][0]
                self.assertTrue(reloaded["serves_video"])
                self.assertEqual(["openai/videos"], reloaded["probe_surfaces"])
                probed = domain.probe({"provider_id": "primary"})

            self.assertTrue(fetched["available"])
            self.assertEqual(["model-b", "new-cog", "model-image", "model-a"], fetched["models"])
            self.assertEqual(["openai-models-v1"], fetched["protocols"])
            self.assertEqual(
                {"supports_web_search": True},
                fetched["model_capabilities"]["model-b"],
            )
            self.assertEqual(
                {"supports_responses_web_search": False},
                fetched["model_capabilities"]["model-a"],
            )
            self.assertEqual(
                {
                    "type": "image",
                    "input_modalities": ["text", "image"],
                    "output_modalities": ["image"],
                    "supported_parameters": ["size", "quality"],
                    "default_parameters": {"quality": "auto"},
                    "id": "model-image",
                },
                fetched["model_capabilities"]["model-image"]["image_model_metadata"],
            )
            self.assertNotIn("replace-me-secret", json.dumps(fetched))
            self.assertEqual(fetched["models"], probed["models"])
            self.assertEqual(
                [("/v1/models", "Bearer replace-me-secret"), ("/v1/models", "Bearer replace-me-secret")],
                requests,
            )
            self.assertNotIn("replace-me-secret", json.dumps(fetched))
            self.assertNotIn("replace-me-secret", json.dumps(probed))
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_fetch_models_exposes_explicit_responses_compaction_opt_in(self) -> None:
        """Fetched catalog capability records carry the compaction opt-in.

        Only an explicit boolean in the model record counts (canonical key or
        unified alias); absent capability stays unknown and is not included.
        """

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                body = json.dumps(
                    {
                        "object": "list",
                        "data": [
                            {
                                "id": "model-a",
                                "capabilities": {"supports_responses_compaction": True},
                            },
                            {"id": "model-b", "supports_compaction": False},
                            {"id": "model-c"},
                            {"id": "model-d", "supports_compaction": True},
                        ],
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, _format: str, *_args: object) -> None:
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            port = server.server_address[1]
            config = PROVIDER_CONFIG.replace("https://example.test/v1", f"http://127.0.0.1:{port}/v1")
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "config.yaml"
                path.write_text(textwrap.dedent(config).lstrip(), encoding="utf-8")
                domain = ProvidersModelsDomain(path)
                fetched = domain.dispatch(
                    "providers.fetch_models", {"provider_id": "primary"}
                )["operation_summary"]

            capabilities = fetched["model_capabilities"]
            self.assertEqual(
                {"supports_responses_compaction": True},
                capabilities["model-a"],
            )
            self.assertEqual(
                {"supports_responses_compaction": False},
                capabilities["model-b"],
            )
            # Alias resolves to the canonical field.
            self.assertEqual(
                {"supports_responses_compaction": True},
                capabilities["model-d"],
            )
            # Absent capability is unknown, not unsupported.
            self.assertNotIn("model-c", capabilities)
            self.assertNotIn("replace-me-secret", json.dumps(fetched))
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_new_model_canonicalizes_responses_compaction_opt_in(self) -> None:
        """Top-level add payloads persist the canonical model_info key.

        The unified alias maps to ``supports_responses_compaction`` and the
        canonical spelling wins over an alias when both are supplied. The key
        survives Apply and a reload round trip so Codex Settings selection can
        read it from the runtime config's ``model_info``.
        """

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text(textwrap.dedent(PROVIDER_CONFIG).lstrip(), encoding="utf-8")
            domain = ProvidersModelsDomain(path)
            provider_id = domain.snapshot()["providers"][0]["editor_id"]
            domain.dispatch(
                "model.add_many",
                {
                    "provider_id": provider_id,
                    "models": [
                        {
                            "name": "opt-in-canonical",
                            "upstream_model": "opt-in-canonical",
                            "api_key_name": "default",
                            "supports_responses_compaction": True,
                        },
                        {
                            "name": "opt-in-aliased",
                            "upstream_model": "opt-in-aliased",
                            "api_key_name": "default",
                            "supports_compaction": True,
                        },
                        {
                            "name": "opt-in-conflict",
                            "upstream_model": "opt-in-conflict",
                            "api_key_name": "default",
                            "supports_responses_compaction": False,
                            "supports_compaction": True,
                        },
                        {
                            "name": "opt-out",
                            "upstream_model": "opt-out",
                            "api_key_name": "default",
                            "supports_responses_compaction": False,
                        },
                        {
                            "name": "unmarked",
                            "upstream_model": "unmarked",
                            "api_key_name": "default",
                        },
                    ],
                },
            )
            domain.apply()

            reloaded = ProvidersModelsDomain(path).export(include_sensitive=True)
            reloaded_models = {
                model["model_name"]: model
                for model in reloaded["providers"][0]["models"]
            }
            self.assertEqual(
                {"supports_responses_compaction": True},
                reloaded_models["opt-in-canonical"]["model_info_extra"],
            )
            self.assertEqual(
                {"supports_responses_compaction": True},
                reloaded_models["opt-in-aliased"]["model_info_extra"],
            )
            self.assertEqual(
                {"supports_responses_compaction": False},
                reloaded_models["opt-in-conflict"]["model_info_extra"],
            )
            self.assertEqual(
                {"supports_responses_compaction": False},
                reloaded_models["opt-out"]["model_info_extra"],
            )
            self.assertEqual({}, reloaded_models["unmarked"]["model_info_extra"])

    def test_imported_persistent_capability_is_saved_for_the_listed_deployment(self) -> None:
        budget = {"instructions": "Verify the result.", "deadline_template": "Finish by {{ deadline }}.", "budget_seconds": 3600}
        data = {"data": [
            {"id": "new-upstream", "supported_reasoning_levels": [{"effort": "persistent"}],
             "model_messages": {"persistent_turn_budget": budget}},
            {"id": "gpt-native", "model_info": {"supports_codex_persistent_mode": False}},
            {"id": "undeclared", "supported_efforts": ["high", "ultra"], "reasoning": True},
        ]}
        answer = mock.MagicMock()
        answer.__enter__.return_value.status = 200
        answer.__enter__.return_value.read.return_value = json.dumps(data).encode()
        opener = mock.MagicMock()
        opener.open.return_value = answer
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text(textwrap.dedent(PROVIDER_CONFIG).lstrip(), encoding="utf-8")
            domain = ProvidersModelsDomain(path)
            with mock.patch("young_router.core.domains.providers_models.isolated_http_opener", return_value=opener):
                summary = domain.dispatch("providers.fetch_models", {
                    "provider_id": "primary", "api_key_name": "default",
                })["operation_summary"]
            capabilities = summary["model_capabilities"]
            self.assertEqual({
                "new-upstream": {"supports_codex_persistent_mode": True, "codex_persistent_turn_budget": budget},
                "gpt-native": {"supports_codex_persistent_mode": False},
            }, capabilities)
            domain.dispatch("model.add_many", {"provider_id": "primary", "models": [
                {"name": "New alias", "upstream_model": "new-upstream", "api_key_name": "default",
                 **capabilities["new-upstream"]},
            ]})
            domain.apply()

            def saved_info() -> dict:
                return next(row["model_info"] for row in yaml.safe_load(path.read_text())["model_list"]
                            if row["model_name"] == "New alias")

            self.assertEqual(budget, saved_info()["codex_persistent_turn_budget"])
            self.assertIs(True, saved_info()["supports_codex_persistent_mode"])
            self.assertEqual("openai/responses", saved_info()["upstream_url_surface"])
            self.assertEqual("fixed", saved_info()["upstream_protocol_mode"])

            # Retargeting keeps the public name, but the new upstream did not make the declaration.
            domain = ProvidersModelsDomain(path)
            domain.dispatch("model.patch", {"provider_id": "primary", "model_id": "New alias",
                                             "changes": {"upstream_model": "undeclared"}})
            domain.apply()
            self.assertNotIn("supports_codex_persistent_mode", saved_info())
            self.assertNotIn("codex_persistent_turn_budget", saved_info())

    def test_fetch_models_uses_only_the_requested_named_api_key(self) -> None:
        requests: list[str] = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                requests.append(self.headers.get("Authorization", ""))
                body = json.dumps({"object": "list", "data": [{"id": "model-a"}]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, _format: str, *_args: object) -> None:
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            port = server.server_address[1]
            config = PROVIDER_CONFIG.replace("https://example.test/v1", f"http://127.0.0.1:{port}/v1")
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "config.yaml"
                path.write_text(textwrap.dedent(config).lstrip(), encoding="utf-8")
                domain = ProvidersModelsDomain(path)
                domain.dispatch(
                    "provider.patch",
                    {
                        "provider_id": "primary",
                        "changes": {
                            "api_keys": [
                                {"name": "default", "value": "replace-me-default-secret"},
                                {"name": "secondary", "value": "replace-me-secondary-secret"},
                            ]
                        },
                    },
                )

                fetched = domain.dispatch(
                    "providers.fetch_models",
                    {"provider_id": "primary", "api_key_name": "secondary"},
                )["operation_summary"]

                self.assertEqual("secondary", fetched["api_key_name"])
                self.assertEqual(["model-a"], fetched["models"])
                self.assertNotIn("replace-me-secondary-secret", json.dumps(fetched))
                with self.assertRaisesRegex(DomainError, "selected API key is unavailable"):
                    domain.dispatch(
                        "providers.fetch_models",
                        {"provider_id": "primary", "api_key_name": "missing"},
                    )

            self.assertEqual(["Bearer replace-me-secondary-secret"], requests)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_fetch_models_has_a_wall_clock_deadline_for_slow_drip_endpoints(self) -> None:
        finished = threading.Event()

        class Response:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *_args: object) -> None:
                return None

            def read(self, _limit: int) -> bytes:
                return b'{"object":"list","data":[{"id":"too-late"}]}'

        class SlowOpener:
            def open(self, _request: object, *, timeout: float):
                # urllib's socket timeout is per idle read. A response can
                # continue past it; this simulates a transport that never
                # completes before the total listing deadline.
                time.sleep(0.15)
                finished.set()
                return Response()

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text(textwrap.dedent(PROVIDER_CONFIG).lstrip(), encoding="utf-8")
            domain = ProvidersModelsDomain(path)
            started = time.monotonic()
            with mock.patch.object(ProvidersModelsDomain, "_MODEL_LIST_WALL_TIMEOUT_SECONDS", 0.02), \
                    mock.patch("young_router.core.domains.providers_models.isolated_http_opener", return_value=SlowOpener()):
                summary = domain.dispatch(
                    "providers.fetch_models", {"provider_id": "primary"}
                )["operation_summary"]
            elapsed = time.monotonic() - started

        self.assertLess(elapsed, 0.12, f"listing held the caller for {elapsed:.3f}s")
        self.assertFalse(summary["available"])
        self.assertTrue(summary["timed_out"])
        self.assertEqual(1, summary["attempts"])
        self.assertEqual([], summary["models"])
        self.assertTrue(finished.wait(1), "the bounded worker did not drain after its deadline")

    def test_fetch_models_accepts_a_model_catalog_larger_than_512_kib(self) -> None:
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                body = json.dumps(
                    {
                        "object": "list",
                        "data": [
                            {"id": "model-a", "description": "x" * (600 * 1024)},
                            {"id": "model-b"},
                        ],
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, _format: str, *_args: object) -> None:
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            port = server.server_address[1]
            config = PROVIDER_CONFIG.replace(
                "https://example.test/v1",
                f"http://127.0.0.1:{port}/v1",
            )
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "config.yaml"
                path.write_text(textwrap.dedent(config).lstrip(), encoding="utf-8")
                domain = ProvidersModelsDomain(path)

                fetched = domain.dispatch(
                    "providers.fetch_models",
                    {"provider_id": "primary"},
                )["operation_summary"]

            self.assertTrue(fetched["available"])
            self.assertEqual(["model-a", "model-b"], fetched["models"])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_model_probe_checks_all_protocols_in_one_action(self) -> None:
        requests: list[tuple[str, str, str]] = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                payload = json.loads(self.rfile.read(length).decode("utf-8"))
                requests.append(
                    (
                        self.path,
                        self.headers.get("Authorization", self.headers.get("x-api-key", "")),
                        str(payload.get("model", "")),
                    )
                )
                body = json.dumps(
                    {"id": "response-1", "output": []}
                    if self.path == "/v1/responses"
                    else {"content": [{"type": "text", "text": "OK"}]}
                    if self.path == "/v1/messages"
                    else {"choices": [{"message": {"role": "assistant", "content": "OK"}}]}
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, _format: str, *_args: object) -> None:
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            port = server.server_address[1]
            config = PROVIDER_CONFIG.replace("https://example.test/v1", f"http://127.0.0.1:{port}/v1")
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "config.yaml"
                path.write_text(textwrap.dedent(config).lstrip(), encoding="utf-8")
                domain = ProvidersModelsDomain(path)
                result = domain.probe({"provider_id": "primary", "model_id": "00000071"})
                model = domain.snapshot()["providers"][0]["models"][0]

            self.assertTrue(result["available"])
            self.assertEqual("openai/chat", result["recommended_surface"])
            self.assertEqual(["openai/responses", "openai/chat", "anthropic"], result["protocols"])
            self.assertTrue(model["probe"]["available"])
            self.assertTrue(model["probe"]["surfaces"]["openai/responses"]["available"])
            self.assertTrue(model["model_enabled"])
            self.assertEqual("openai/responses", model["upstream_url_surface"])
            self.assertNotIn("supported_upstream_url_surfaces", model)
            self.assertEqual(
                [
                    ("/v1/chat/completions", "Bearer replace-me-secret", "default-chat"),
                    ("/v1/messages", "replace-me-secret", "default-chat"),
                    ("/v1/responses", "Bearer replace-me-secret", "default-chat"),
                ],
                sorted(requests),
            )
            self.assertNotIn("replace-me-secret", json.dumps(result))
            self.assertNotIn("replace-me-secret", json.dumps(model))
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_model_probe_asks_the_documented_messages_root(self) -> None:
        """A DeepSeek base serves Messages under `/anthropic`, not its OpenAI base.

        The probe is where a route's usable protocols are decided, so asking
        the OpenAI base for `/v1/messages` reported a working Messages wire as
        unreachable and offered no way to select it.  The probe now reads the
        same resolver the request adapter does.
        """

        requested: list[str] = []

        class Response:
            status = 200

            def read(self, _limit: int) -> bytes:
                return b'{"content":[{"type":"text","text":"OK"}]}'

            def __enter__(self) -> "Response":
                return self

            def __exit__(self, _type: object, _value: object, _traceback: object) -> bool:
                return False

        class Opener:
            def open(self, request: object, *, timeout: float) -> Response:
                requested.append(request.full_url)
                return Response()

        with mock.patch(
            "young_router.core.domains.providers_models.isolated_http_opener",
            return_value=Opener(),
        ):
            result = ProvidersModelsDomain._surface_probe(
                surface="anthropic",
                api_base="https://api.deepseek.com/v1",
                credential="sk-synthetic-deepseek",
                model_name="deepseek-flash",
                timeout=5.0,
            )

        self.assertEqual(
            ["https://api.deepseek.com/anthropic/v1/messages"], requested
        )
        self.assertTrue(result["available"])
        self.assertEqual("ok", result["status"])

    def test_model_probe_reaches_each_minimax_wire_from_either_official_base(self) -> None:
        """MiniMax's two roots are siblings, not interchangeable prefixes.

        MiniMax documents the OpenAI wires on ``/v1`` and Messages on
        ``/anthropic`` (``https://api.minimax.cn`` here; ``api.minimax.io`` and
        ``api.minimaxi.com`` split the same way).  Measured live on 2026-12-11,
        ``/v1/messages`` and ``/anthropic/v1/chat/completions`` answer 404
        while the three documented endpoints exist.  The availability matrix is
        where the pane learns which protocols a route serves, so asking the
        typed base for each wire would report two working protocols as
        unreachable.
        """

        requested: list[tuple[str, str]] = []

        class Response:
            status = 200

            def __init__(self, body: bytes) -> None:
                self._body = body

            def read(self, _limit: int) -> bytes:
                return self._body

            def __enter__(self) -> "Response":
                return self

            def __exit__(self, _type: object, _value: object, _traceback: object) -> bool:
                return False

        class Opener:
            def open(self, request: object, *, timeout: float) -> Response:
                url = str(getattr(request, "full_url", ""))
                get_header = getattr(request, "get_header", None)
                credential = ""
                if callable(get_header):
                    credential = str(
                        get_header("X-api-key") or get_header("Authorization") or ""
                    )
                requested.append((url, credential))
                if url.endswith("/messages"):
                    return Response(b'{"content":[{"type":"text","text":"OK"}]}')
                if url.endswith("/chat/completions"):
                    return Response(b'{"choices":[{"message":{"content":"OK"}}]}')
                return Response(b'{"id":"resp","output":[]}')

        cases = (
            (
                "anthropic",
                "https://api.minimax.cn",
                "https://api.minimax.cn/anthropic/v1/messages",
            ),
            (
                "anthropic",
                "https://api.minimax.cn/v1",
                "https://api.minimax.cn/anthropic/v1/messages",
            ),
            (
                "openai/chat",
                "https://api.minimax.cn/anthropic",
                "https://api.minimax.cn/v1/chat/completions",
            ),
            (
                "openai/responses",
                "https://api.minimax.cn/anthropic/v1",
                "https://api.minimax.cn/v1/responses",
            ),
        )
        with mock.patch(
            "young_router.core.domains.providers_models.isolated_http_opener",
            return_value=Opener(),
        ):
            for surface, api_base, expected in cases:
                with self.subTest(surface=surface, api_base=api_base):
                    result = ProvidersModelsDomain._surface_probe(
                        surface=surface,
                        api_base=api_base,
                        credential="sk-synthetic-minimax",
                        model_name="MiniMax-M4",
                        timeout=5.0,
                    )

                    self.assertTrue(result["available"], result)
                    self.assertEqual(expected, requested[-1][0])

        self.assertEqual(
            [
                ("https://api.minimax.cn/anthropic/v1/messages", "sk-synthetic-minimax"),
                ("https://api.minimax.cn/anthropic/v1/messages", "sk-synthetic-minimax"),
                (
                    "https://api.minimax.cn/v1/chat/completions",
                    "Bearer sk-synthetic-minimax",
                ),
                ("https://api.minimax.cn/v1/responses", "Bearer sk-synthetic-minimax"),
            ],
            requested,
        )

    def test_a_probed_gpt_route_recommends_chat_when_responses_is_refused(self) -> None:
        """A GPT route starts pinned to Responses; the probe is how that moves.

        The pin means a refused Responses wire is not retried per request, so
        probing is the only place the route can learn otherwise: a route that
        answers Chat alone must recommend it.  What the pane writes is the
        surface, and the mode it keeps pins the answer it just measured.
        """

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text(textwrap.dedent(PROVIDER_CONFIG).lstrip(), encoding="utf-8")
            domain = ProvidersModelsDomain(path)
            provider_id = domain.snapshot()["providers"][0]["editor_id"]
            domain.dispatch(
                "model.add",
                {
                    "provider_id": provider_id,
                    "model": {
                        "name": "gpt-5",
                        "upstream_model": "openai/gpt-5",
                        "api_key_name": "default",
                        "order": 2,
                        "enabled": True,
                    },
                },
            )
            route = next(
                model
                for model in domain.snapshot()["providers"][0]["models"]
                if model["model_name"] == "gpt-5"
            )
            self.assertEqual("openai/responses", route["upstream_url_surface"])
            self.assertEqual("fixed", route["upstream_protocol_mode"])

            def surface_probe(*, surface: str, **_kwargs: object) -> dict[str, object]:
                answered = surface == "openai/chat"
                return {
                    "surface": surface,
                    "available": answered,
                    "status": "ok" if answered else "unsupported",
                }

            with mock.patch.object(ProvidersModelsDomain, "_surface_probe", side_effect=surface_probe):
                result = domain.probe(
                    {"provider_id": provider_id, "model_id": route["editor_id"]}
                )

            self.assertTrue(result["ok"])
            self.assertEqual("openai/chat", result["recommended_surface"])
            surfaces = {entry["surface"]: entry for entry in result["surfaces"]}
            self.assertTrue(surfaces["openai/chat"]["available"])
            self.assertFalse(surfaces["openai/responses"]["available"])

    def test_model_probe_reports_recommendation_without_staging_configuration(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text(textwrap.dedent(PROVIDER_CONFIG).lstrip(), encoding="utf-8")
            domain = ProvidersModelsDomain(path)
            domain.dispatch(
                "model.patch",
                {
                    "provider_id": "primary",
                    "model_id": "00000071",
                    "changes": {
                        "model_enabled": False,
                        "upstream_url_surface": "openai/chat",
                    },
                },
            )
            domain.apply()
            core = CoreStore(domains=[domain])
            saved_before_probe = path.read_text(encoding="utf-8")

            def surface_probe(*, surface: str, **_kwargs: object) -> dict[str, object]:
                return {"surface": surface, "available": surface == "openai/responses", "status": "ok" if surface == "openai/responses" else "unsupported"}

            with mock.patch.object(ProvidersModelsDomain, "_surface_probe", side_effect=surface_probe):
                result = core.probe(
                    {"provider_id": "primary", "model_id": "00000071"},
                    domain="providers_models",
                )

            model = core.snapshot()["domains"]["providers_models"]["providers"][0]["models"][0]
            self.assertTrue(result["ok"])
            self.assertEqual("openai/responses", result["recommended_surface"])
            self.assertFalse(model["model_enabled"])
            self.assertEqual("openai/chat", model["upstream_url_surface"])
            self.assertNotIn("supported_upstream_url_surfaces", model)
            self.assertFalse(core.snapshot()["drafts"]["providers_models"]["dirty"])
            self.assertEqual(saved_before_probe, path.read_text(encoding="utf-8"))

    def test_a_changed_probe_input_drops_the_stored_finding(self) -> None:
        """A finding is a claim about one address, model, protocol, and key."""

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text(textwrap.dedent(PROVIDER_CONFIG).lstrip(), encoding="utf-8")
            domain = ProvidersModelsDomain(path)

            def surface_probe(*, surface: str, **_kwargs: object) -> dict[str, object]:
                return {"surface": surface, "available": True, "status": "ok"}

            def probe() -> None:
                with mock.patch.object(ProvidersModelsDomain, "_surface_probe", side_effect=surface_probe):
                    domain.probe({"provider_id": "primary", "model_id": "00000071"})

            def stored_probe() -> object:
                return domain.snapshot()["providers"][0]["models"][0]["probe"]

            probe()
            self.assertIsNotNone(stored_probe())
            # An edit that is not a probe input keeps the finding: the route it
            # describes is still the route on screen.
            domain.dispatch(
                "model.patch",
                {"provider_id": "primary", "model_id": "00000071", "changes": {"manual_order": 7}},
            )
            self.assertIsNotNone(stored_probe())
            for changes in (
                {"upstream_model": "other-chat"},
                {"upstream_protocol_mode": "fixed"},
                {"upstream_url_surface": "anthropic"},
                {"provider_key_id": ""},
            ):
                probe()
                self.assertIsNotNone(stored_probe())
                domain.dispatch(
                    "model.patch",
                    {"provider_id": "primary", "model_id": "00000071", "changes": changes},
                )
                self.assertIsNone(stored_probe(), changes)

    def test_a_moved_address_or_rekeyed_slot_drops_the_stored_finding(self) -> None:
        """The address and the credential are probe inputs too."""

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text(textwrap.dedent(PROVIDER_CONFIG).lstrip(), encoding="utf-8")
            domain = ProvidersModelsDomain(path)

            def surface_probe(*, surface: str, **_kwargs: object) -> dict[str, object]:
                return {"surface": surface, "available": True, "status": "ok"}

            def probe() -> None:
                with mock.patch.object(ProvidersModelsDomain, "_surface_probe", side_effect=surface_probe):
                    domain.probe({"provider_id": "primary", "model_id": "00000071"})

            def stored_probe() -> object:
                return domain.snapshot()["providers"][0]["models"][0]["probe"]

            probe()
            self.assertIsNotNone(stored_probe())
            # A provider that moved is a different route at the same name.
            domain.dispatch(
                "provider.patch",
                {"provider_id": "primary", "changes": {"api_base": "https://moved.example.test/v1"}},
            )
            self.assertIsNone(stored_probe())

            probe()
            self.assertIsNotNone(stored_probe())
            # The credential the probed route answered with is replaced.
            domain.stage_secret("api_key", "primary\x1fdefault", "replace-me-rotated-secret")
            self.assertIsNone(stored_probe())

            probe()
            self.assertIsNotNone(stored_probe())
            domain.dispatch("provider.clear_key", {"provider_id": "primary"})
            self.assertIsNone(stored_probe())

    def test_model_deep_test_probes_a_supported_route_with_the_staged_program(self) -> None:
        """A supported route is handed to the staged quick suite, not prompted here."""

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802 - stdlib handler hook
                length = int(self.headers.get("Content-Length", "0"))
                self.rfile.read(length)
                if self.path == "/v1/messages":
                    body = {
                        "id": "msg_1",
                        "model": DEEP_TEST_MODEL,
                        "content": [{"type": "text", "text": "OK"}],
                        "stop_reason": "end_turn",
                        "usage": {"input_tokens": 11, "output_tokens": 1},
                    }
                else:
                    body = {
                        "id": "chatcmpl-1",
                        "model": DEEP_TEST_MODEL,
                        "choices": [
                            {
                                "message": {"role": "assistant", "content": "OK"},
                                "finish_reason": "stop",
                            }
                        ],
                        "usage": {"prompt_tokens": 11, "completion_tokens": 1},
                    }
                encoded = json.dumps(body).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

            def log_message(self, _format: str, *_args: object) -> None:
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            port = server.server_address[1]
            config = deep_test_config(protocol_mode="fixed").replace(
                "https://example.test/v1", f"http://127.0.0.1:{port}/v1"
            )
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "config.yaml"
                path.write_text(config, encoding="utf-8")
                domain = ProvidersModelsDomain(path)
                core = CoreStore(domains=[domain])
                with degradation_engine(
                    decision={
                        "verdict": "passed",
                        "score": 100.0,
                        "summary": "the tokenizer and shape rows match claude-opus-4-8",
                        "label": DEEP_TEST_MODEL,
                        "label_source": "baseline",
                        "label_confidence": 1.0,
                        "measured": ["tok-english", "tok-chinese"],
                        "probes": [
                            {"name": "tok-english", "value": "47"},
                            {"name": "tok-chinese", "value": "56"},
                        ],
                    }
                ) as staged:
                    result = core.probe(
                        {"provider_id": "primary", "model_id": "00000071"},
                        domain="providers_models",
                    )
                    model = core.snapshot()["domains"]["providers_models"]["providers"][0]["models"][0]
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

        arguments = staged.call_args.kwargs
        self.assertEqual(f"http://127.0.0.1:{port}", arguments["api_base"])
        self.assertEqual("replace-me-secret", arguments["api_key"])
        self.assertEqual(DEEP_TEST_PROTOCOL, arguments["protocol"])
        self.assertEqual("matched", result["degradation"]["status"])
        self.assertEqual(DEEP_TEST_MODEL, result["degradation"]["target"])
        self.assertEqual("openai", result["degradation"]["protocol"])
        self.assertEqual("passed", result["degradation"]["verdict"])
        self.assertEqual(100.0, result["degradation"]["score"])
        self.assertEqual("modelprint", result["degradation"]["engine"]["name"])
        self.assertTrue(result["degradation"]["engine"]["available"])
        self.assertEqual("matched", model["probe"]["degradation"]["status"])
        self.assertEqual(
            {
                "includes_degradation": True,
                "target": DEEP_TEST_MODEL,
                "protocol": "openai",
                "surface": "openai/chat",
                "probes": ["tok-english"],
                "reason": "",
                # The plan names the engine before the press runs, so the pane
                # can state which measurement it is about to spend requests on.
                "engine": {
                    "name": "modelprint",
                    "source": "test",
                    "license": "MIT",
                    "revision": "test",
                    "staged_at": "",
                    "mode": "quick",
                    "available": True,
                },
                "precision_reference": None,
            },
            model["deep_probe"],
        )
        self.assertTrue(model["model_enabled"])
        self.assertNotIn("replace-me-secret", json.dumps(result))

    def test_model_deep_test_keeps_a_diluted_model_enabled(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text(deep_test_config(), encoding="utf-8")
            domain = ProvidersModelsDomain(path)
            core = CoreStore(domains=[domain])

            def surface_probe(*, surface: str, **_kwargs: object) -> dict[str, object]:
                return {"surface": surface, "available": True, "status": "ok"}

            with mock.patch.object(ProvidersModelsDomain, "_surface_probe", side_effect=surface_probe), degradation_engine(
                decision={
                    "verdict": "failed",
                    "score": 100.0,
                    "summary": "the rows match claude-opus-4-7, not claude-opus-4-8",
                    "label": "claude-opus-4-7",
                    "label_source": "baseline",
                    "label_confidence": 1.0,
                    "brands": ["anthropic"],
                    "measured": ["tok-english"],
                    "probes": [{"name": "tok-english", "value": "49"}],
                }
            ):
                result = core.probe(
                    {"provider_id": "primary", "model_id": "00000071"},
                    domain="providers_models",
                )
            snapshot = core.snapshot()
            model = snapshot["domains"]["providers_models"]["providers"][0]["models"][0]

        self.assertEqual("mismatch", result["degradation"]["status"])
        self.assertEqual("failed", result["degradation"]["verdict"])
        self.assertEqual("claude-opus-4-7", result["degradation"]["label"])
        self.assertIn("claude-opus-4-7", result["degradation"]["detail"])
        self.assertIn("1 rows", result["degradation"]["detail"])
        # A failed check is a finding, never a routing decision: the model keeps
        # its enable checkbox and the draft stays clean.
        self.assertTrue(model["model_enabled"])
        self.assertTrue(model["enabled"])
        self.assertEqual("mismatch", model["probe"]["degradation"]["status"])
        self.assertFalse(snapshot["drafts"]["providers_models"]["dirty"])

    def _speed_reading(self, events: list[tuple[float, str]], tokens: int = 3) -> dict:
        """Run one speed check against a fake clock and a fake stream.

        The clock advances a fixed step per read, so the ordering the reading
        depends on is deterministic without pinning the exact call count: the
        assertions are about what the numbers mean, not about how many times
        the implementation happened to look at a clock.
        """

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        domain = ProvidersModelsDomain(
            root / "config.yaml", runtime_settings_path=root / "runtime-settings.env"
        )
        ticks = iter(range(0, 10_000))
        # Two seconds per clock read: strictly ordered, and fast enough that the
        # window closes inside the first round, so one run measures one round
        # instead of as many as the clock allows.
        clock = lambda: next(ticks) * 2.0

        class Response:
            def __enter__(self) -> "Response":
                return self

            def __exit__(self, *_args: object) -> bool:
                return False

        class Opener:
            def open(self, *_args: object, **_kwargs: object) -> Response:
                return Response()

        with mock.patch(
            "young_router.core.domains.providers_models.isolated_http_opener",
            return_value=Opener(),
        ), mock.patch.object(
            ProvidersModelsDomain, "_speed_test_events",
            return_value=((piece, count, False) for piece, count in events),
        ), mock.patch.object(
            ProvidersModelsDomain, "_count_tokens", return_value=tokens
        ), mock.patch.object(
            ProvidersModelsDomain, "_speed_test_request",
            return_value={
                "method": "POST",
                "url": "https://example.test/v1/chat/completions",
                "headers": {},
                "display_headers": {},
                "body": {},
            },
        ), mock.patch(
            "young_router.core.domains.providers_models.time.monotonic", side_effect=clock
        ), mock.patch(
            "young_router.core.domains.providers_models.time.sleep"
        ):
            return domain._speed_test_run(
                protocol="openai/chat",
                api_base="https://example.test/v1",
                credential="replace-me-secret",
                model_name="default-chat",
            )

    def test_the_speed_check_reports_the_wait_before_the_first_token(self) -> None:
        """Time to first token is the wait a user feels, and it is its own field.

        It is taken on the first round only.  Later rounds re-prefill the same
        prompt, so their first token measures the queue on the second request
        rather than this route's own startup.
        """

        reading = self._speed_reading([("", 0), ("one ", 0), ("two ", 0), ("three", 0)])

        self.assertEqual("ok", reading["status"])
        self.assertIsNotNone(reading["first_token_seconds"])
        # The prefill happened before the first content piece, so the wait is
        # strictly positive rather than zero.
        self.assertGreater(reading["first_token_seconds"], 0.0)
        self.assertEqual(3, reading["output_token_count"])
        # A rate is divided over emission, never across the wait for it: a rate
        # that included the prefill would report how busy the queue was.
        self.assertGreater(reading["output_token_count_per_second"], 0.0)

    def test_a_silent_route_reports_no_rate_and_no_first_token(self) -> None:
        """Silence is a finding, and it is never reported as a speed."""

        reading = self._speed_reading([("", 0)], tokens=0)

        # The stream ended by itself without emitting anything, which is an
        # empty answer rather than silence inside the window.
        self.assertEqual("invalid_response", reading["status"])
        self.assertIsNone(reading["first_token_seconds"])
        self.assertIsNone(reading["output_token_count_per_second"])
        self.assertEqual(0, reading["output_token_count"])

    def test_a_newer_press_supersedes_the_one_that_is_running(self) -> None:
        """Choosing another check stops the old one before its expensive layers.

        A probe is a run of network reads.  The check is consulted between its
        phases -- never inside one -- because each phase is a bounded read of
        its own, and the point is to stop before the fingerprint table and the
        precision battery rather than to interrupt a request mid-flight.
        """

        domain = ProvidersModelsDomain.__new__(ProvidersModelsDomain)

        # No check is a run nobody replaced: it goes all the way.
        self.assertFalse(domain._probe_superseded(None))
        self.assertTrue(domain._probe_superseded(lambda: True))
        self.assertFalse(domain._probe_superseded(lambda: False))
        # A cancelled run names its own status: it is not a failure of the
        # route and not a finding about it either.
        record = domain._cancelled_probe()
        self.assertEqual("cancelled", record["status"])
        self.assertIn("replaced", record["detail"])

    def test_a_superseded_press_stops_before_the_fingerprint_layers(self) -> None:
        """The expensive layers never run for a press that was replaced."""

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        domain = ProvidersModelsDomain(
            root / "config.yaml", runtime_settings_path=root / "runtime-settings.env"
        )
        ran: list[str] = []

        def never(*_args: object, **_kwargs: object) -> object:
            ran.append("degradation")
            raise AssertionError("a superseded press must not run the fingerprint layers")

        with mock.patch.object(ProvidersModelsDomain, "_degradation_probe", side_effect=never), mock.patch.object(
            ProvidersModelsDomain, "_speed_test_run", side_effect=never
        ), mock.patch.object(
            ProvidersModelsDomain, "_probe_surfaces", return_value=["openai/chat"]
        ), mock.patch.object(
            ProvidersModelsDomain, "_surface_probe",
            return_value={"surface": "openai/chat", "available": True, "status": "ok"},
        ), mock.patch.object(
            ProvidersModelsDomain, "_model_api_base", return_value="https://example.test/v1"
        ), mock.patch.object(
            ProvidersModelsDomain, "_model_credential", return_value=("k", "replace-me-secret")
        ), mock.patch.object(
            ProvidersModelsDomain, "_wire_model_name", return_value="default-chat"
        ), mock.patch.object(
            ProvidersModelsDomain, "_account_ref_for_probe", return_value=None
        ), mock.patch.object(
            ProvidersModelsDomain, "_serves_images", return_value=False
        ):
            result = domain._probe_model(
                {"name": "p"},
                {"litellm_model": "openai/default-chat"},
                provider_id="p",
                model_id="m",
                kind="full",
                stop_check=lambda: True,
            )

        self.assertEqual([], ran)
        self.assertEqual("cancelled", result["status"])
        self.assertEqual("full", result["kind"])

    def test_a_staged_program_failure_is_a_finding_not_a_python_error(self) -> None:
        """An unstaged program or a failed run reports its own cause."""

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text(textwrap.dedent(PROVIDER_CONFIG).lstrip(), encoding="utf-8")
            domain = ProvidersModelsDomain(path)
            plan = {
                "includes_degradation": True,
                "target": DEEP_TEST_MODEL,
                "protocol": DEEP_TEST_PROTOCOL,
                "surface": "openai/chat",
            }
            arguments = {
                "plan": plan,
                "api_base": "https://example.test/v1",
                "credential": "replace-me-secret",
                "model_name": "default-chat",
                "surface_status": "ok",
            }
            with mock.patch.object(
                modelprint, "engine", return_value={"name": "modelprint", "available": False, "revision": ""}
            ):
                unstaged = domain._degradation_probe(**arguments)
            with mock.patch.object(
                modelprint,
                "engine",
                return_value={"name": "modelprint", "available": True, "revision": "test"},
            ), mock.patch.object(
                modelprint,
                "run",
                side_effect=modelprint.ModelPrintUnavailable("modelprint is not staged"),
            ):
                missing = domain._degradation_probe(**arguments)
            with mock.patch.object(
                modelprint,
                "engine",
                return_value={"name": "modelprint", "available": True, "revision": "test"},
            ), mock.patch.object(modelprint, "run", side_effect=RuntimeError("program exploded")):
                broken = domain._degradation_probe(**arguments)

        self.assertEqual("unavailable", unstaged["status"])
        # The finding still names the route it was about.
        self.assertEqual(DEEP_TEST_MODEL, unstaged["target"])
        self.assertEqual("unavailable", missing["status"])
        self.assertIn("modelprint is not staged", missing["detail"])
        self.assertEqual("error", broken["status"])
        self.assertIn("program exploded", broken["detail"])
        self.assertNotIn("replace-me-secret", json.dumps(unstaged) + json.dumps(missing) + json.dumps(broken))

    def test_model_probe_does_not_retry_a_slow_surface(self) -> None:
        """A read timeout is the verdict; only a dropped connection is retried."""
        attempts: list[str] = []

        # The probe floors its own budget at one second however small a value
        # the environment names, so the surface has to be slower than *that*
        # floor, not slower than the value below.  A handler that slept exactly
        # one second raced the floor and reported a late answer as ``ok``
        # whenever the machine was idle enough to deliver it, which made this
        # test pass on a loaded host and fail on a quiet one.
        slow_seconds = 3.0

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802 - stdlib handler hook
                attempts.append(self.path)
                time.sleep(slow_seconds)
                body = b'{"id": "late", "output": []}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                try:
                    self.wfile.write(body)
                except OSError:
                    # The probe hung up on schedule; the handler's own write is
                    # not what this test is about.
                    pass

            def log_message(self, _format: str, *_args: object) -> None:
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            port = server.server_address[1]
            config = PROVIDER_CONFIG.replace("https://example.test/v1", f"http://127.0.0.1:{port}/v1")
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "config.yaml"
                path.write_text(textwrap.dedent(config).lstrip(), encoding="utf-8")
                domain = ProvidersModelsDomain(path)
                with mock.patch.dict(os.environ, {ProvidersModelsDomain._MODEL_PROBE_TIMEOUT_ENV: "0.4"}):
                    result = domain.probe({"provider_id": "primary", "model_id": "00000071"})
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)

        self.assertEqual(3, len(attempts), attempts)
        self.assertFalse(result["ok"])
        self.assertTrue(result["unreachable"])
        self.assertEqual(["timeout"] * 3, list(result["summary"]["statuses"].values()))

    def test_probe_names_a_rejected_connection_as_rejected(self) -> None:
        """A refusal is reported as a refusal; only silence is a timeout."""

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802 - stdlib handler hook
                self.close_connection = True
                self.wfile.close()

            def log_message(self, _format: str, *_args: object) -> None:
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            port = server.server_address[1]
            config = PROVIDER_CONFIG.replace("https://example.test/v1", f"http://127.0.0.1:{port}/v1")
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "config.yaml"
                path.write_text(textwrap.dedent(config).lstrip(), encoding="utf-8")
                domain = ProvidersModelsDomain(path)
                result = domain.probe({"provider_id": "primary", "model_id": "00000071"})
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)

        self.assertFalse(result["ok"])
        self.assertTrue(result["unreachable"])
        self.assertEqual("refused", result["summary"]["transport"])
        self.assertEqual(
            {"openai/responses", "openai/chat", "anthropic"},
            set(result["summary"]["unreachable_surfaces"]),
        )
        self.assertEqual(["refused"] * 3, list(result["summary"]["statuses"].values()))
        self.assertNotIn("network_error", json.dumps(result["summary"]["statuses"]))

    def test_probe_budget_follows_the_runtime_first_event_setting(self) -> None:
        """Unreachable means what the router means by it, not a private ceiling."""

        self.assertEqual(
            "YOUNG_ROUTER_STREAM_START_TIMEOUT_SECONDS",
            ProvidersModelsDomain._MODEL_PROBE_TIMEOUT_SETTING_KEY,
        )
        self.assertGreater(ProvidersModelsDomain._DEGRADATION_PROBE_TIMEOUT_SECONDS, 200.0)
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(
            os.environ, {ProvidersModelsDomain._MODEL_PROBE_TIMEOUT_ENV: ""}
        ):
            settings = Path(directory) / "runtime-settings.env"
            settings.write_text("YOUNG_ROUTER_STREAM_START_TIMEOUT_SECONDS=42\n", encoding="utf-8")
            domain = ProvidersModelsDomain(
                Path(directory) / "config.yaml", runtime_settings_path=settings
            )
            self.assertEqual(42.0, domain._model_probe_timeout_seconds())
            # An explicit override still wins for a focused local run.
            with mock.patch.dict(
                os.environ,
                {ProvidersModelsDomain._MODEL_PROBE_TIMEOUT_ENV: "7"},
            ):
                self.assertEqual(7.0, domain._model_probe_timeout_seconds())
            settings.unlink()
            # With nothing configured the probe waits as long as the proxy does
            # by default -- the number the pane shows for First-event timeout.
            # The literal is not restated here: the point of this assertion is
            # that the two agree, and a third copy is what let them drift apart
            # (the proxy answered 120 while this file still said 300).
            from young_router.proxy import base as proxy_base

            self.assertEqual(
                proxy_base._STREAM_START_TIMEOUT_DEFAULT_SECONDS,
                ProvidersModelsDomain._MODEL_PROBE_TIMEOUT_SECONDS,
            )
            self.assertEqual(
                ProvidersModelsDomain._MODEL_PROBE_TIMEOUT_SECONDS,
                domain._model_probe_timeout_seconds(),
            )

    def test_model_probe_does_not_recommend_a_protocol_change_after_a_dropped_connection(self) -> None:
        """A reset on the configured surface must not re-point a working route."""

        def surface_probe(*, surface: str, **_kwargs: object) -> dict[str, object]:
            return {
                "surface": surface,
                "available": surface == "openai/chat",
                "status": "ok" if surface == "openai/chat" else "network_error",
            }

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text(deep_test_config(protocol_mode="fixed"), encoding="utf-8")
            domain = ProvidersModelsDomain(path)
            with mock.patch.object(ProvidersModelsDomain, "_surface_probe", side_effect=surface_probe):
                result = domain.probe({"provider_id": "primary", "model_id": "00000071"})

        # The route is configured for Responses and that attempt was reset, so
        # the pane reports reachability instead of offering a protocol switch.
        self.assertIsNone(result["recommended_surface"])
        self.assertFalse(result["ok"])
        self.assertEqual(["openai/chat"], result["summary"]["available_surfaces"])
        self.assertIn("no protocol change is recommended", result["detail"])

    def test_model_probe_recommends_the_answering_surface_after_a_real_rejection(self) -> None:
        def surface_probe(*, surface: str, **_kwargs: object) -> dict[str, object]:
            return {
                "surface": surface,
                "available": surface == "openai/chat",
                "status": "ok" if surface == "openai/chat" else "unsupported",
            }

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text(textwrap.dedent(PROVIDER_CONFIG).lstrip(), encoding="utf-8")
            domain = ProvidersModelsDomain(path)
            with mock.patch.object(ProvidersModelsDomain, "_surface_probe", side_effect=surface_probe):
                result = domain.probe({"provider_id": "primary", "model_id": "00000071"})

        self.assertEqual("openai/chat", result["recommended_surface"])
        self.assertTrue(result["ok"])
        self.assertFalse(result["unreachable"])

    def test_an_image_route_is_measured_on_the_wire_it_actually_serves(self) -> None:
        """A generator refuses every chat surface by design, not by failing.

        Asking a generator the three chat questions reported 0/3 with
        «协议不通» on a route that answers its own Images endpoint perfectly,
        and offered a protocol switch the route cannot honour.  The modality
        decides the question, so the probe asks the Images endpoint and reports
        one surface answering.  ``gpt-image-2.5-flare`` is the spelling the
        bundled cost map states, which is the configuration this install ships:
        a name the table omits is covered by the behavioural fallback below.
        """

        surfaces_asked: list[str] = []

        def surface_probe(*, surface: str, **_kwargs: object) -> dict[str, object]:
            surfaces_asked.append(surface)
            return {
                "surface": surface,
                "available": surface == "openai/images",
                "status": "ok" if surface == "openai/images" else "http_error",
            }

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text(deep_test_config(model_name="gpt-image-2.5-flare"), encoding="utf-8")
            domain = ProvidersModelsDomain(path)
            with mock.patch.object(
                ProvidersModelsDomain, "_surface_probe", side_effect=surface_probe
            ):
                result = domain.probe({"provider_id": "primary", "model_id": "00000071"})

        self.assertEqual(["openai/images"], surfaces_asked)
        self.assertTrue(result["ok"])
        self.assertTrue(result["available"])
        # The chat wires are not candidates, so there is nothing to move it to.
        self.assertIsNone(result["recommended_surface"])
        self.assertEqual({"openai/images": "ok"}, result["summary"]["statuses"])
        # The staged authenticity suite compares a chat answer against the
        # request that asked for it, and an Images answer is not one.
        self.assertFalse(result["degradation"]["status"] == "error")

    def test_a_generator_refused_on_images_is_asked_on_its_conversation_wire(self) -> None:
        """A relay that refuses the Images endpoint may still sell the model on chat.

        Live: sisct2 answered ``/v1/images/generations`` for
        ``gemini-nano-banana-2.1`` with 404 "Images API is not supported for
        this platform" while the same model generated on its chat wire.  Asking
        only the refused endpoint reported a working route as "no such
        protocol"; the data plane already bridges such a call, so the probe
        asks the declared conversation wire the same question.
        """

        asked: list[tuple[str, bool]] = []

        def surface_probe(
            *, surface: str, image_via_chat: bool = False, **_kwargs: object
        ) -> dict[str, object]:
            asked.append((surface, image_via_chat))
            if surface == "openai/images":
                return {"surface": surface, "available": False, "status": "unsupported"}
            return {
                "surface": surface,
                "available": image_via_chat,
                "status": "ok" if image_via_chat else "http_error",
            }

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            # The real route declares its conversation wire; the shared fixture
            # pins every route to Anthropic, so state the chat declaration.
            path.write_text(
                deep_test_config(model_name="gemini-nano-banana-2.1").replace(
                    "upstream_url_surface: anthropic",
                    "upstream_url_surface: openai/chat\n      upstream_protocol_mode: fallback",
                ),
                encoding="utf-8",
            )
            domain = ProvidersModelsDomain(path)
            with mock.patch.object(
                ProvidersModelsDomain, "_serves_images", return_value=True
            ), mock.patch.object(
                ProvidersModelsDomain, "_surface_probe", side_effect=surface_probe
            ):
                result = domain.probe({"provider_id": "primary", "model_id": "00000071"})

        self.assertEqual(
            [("openai/images", False), ("openai/chat", True)],
            asked,
        )
        self.assertTrue(result["ok"])
        self.assertEqual({"openai/chat": "ok"}, result["summary"]["statuses"])
        self.assertIsNone(result["recommended_surface"])

    def test_a_generator_the_cost_map_omits_is_found_by_asking_the_images_wire(self) -> None:
        """The modality is not always readable before the first request.

        The Core fixes LiteLLM's cost map to the copy bundled with this install
        (``sitecustomize`` sets ``LITELLM_LOCAL_MODEL_COST_MAP``), and
        ``gpt-image-2.6-flare`` is absent from 1.108.1's: a provider that ships
        a model ahead of the table leaves the modality unknown.  The answer is
        then behavioural -- every chat wire refused, the Images wire answered --
        and a route that answers any chat wire is never asked the extra
        question.
        """

        surfaces_asked: list[str] = []

        # The three refusals are the three shapes a relay really gives this
        # route: 400/502 on the chat wires and a 403 permission body (read as
        # ``egress_blocked``) on Messages.  All three are the model not being
        # served there, so all three send the probe to the Images wire.
        refusals = {
            "openai/chat": "http_error",
            "openai/responses": "http_error",
            "anthropic": "egress_blocked",
        }

        def surface_probe(*, surface: str, **_kwargs: object) -> dict[str, object]:
            surfaces_asked.append(surface)
            answered = surface == "openai/images"
            return {
                "surface": surface,
                "available": answered,
                "status": "ok" if answered else refusals.get(surface, "http_error"),
            }

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text(deep_test_config(model_name="gpt-image-2.5-flare"), encoding="utf-8")
            domain = ProvidersModelsDomain(path)
            with mock.patch.object(
                ProvidersModelsDomain, "_surface_probe", side_effect=surface_probe
            ), mock.patch.object(
                ProvidersModelsDomain, "_serves_images", return_value=False
            ):
                result = domain.probe({"provider_id": "primary", "model_id": "00000071"})

        self.assertIn("openai/images", surfaces_asked)
        self.assertTrue(result["ok"])
        self.assertEqual({"openai/images": "ok"}, result["summary"]["statuses"])
        self.assertIsNone(result["recommended_surface"])

    def test_a_transport_failure_does_not_send_the_probe_to_the_images_wire(self) -> None:
        """An unreachable route has no answer to learn from.

        A refused or timed-out connection says nothing about which wire the
        route serves, so asking the Images endpoint would replace "could not
        reach it" with a verdict about a wire that was never the question.
        """

        surfaces_asked: list[str] = []

        def surface_probe(*, surface: str, **_kwargs: object) -> dict[str, object]:
            surfaces_asked.append(surface)
            return {"surface": surface, "available": False, "status": "network_error"}

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text(deep_test_config(model_name="gpt-image-2.5-flare"), encoding="utf-8")
            domain = ProvidersModelsDomain(path)
            with mock.patch.object(
                ProvidersModelsDomain, "_surface_probe", side_effect=surface_probe
            ), mock.patch.object(
                ProvidersModelsDomain, "_serves_images", return_value=False
            ):
                result = domain.probe({"provider_id": "primary", "model_id": "00000071"})

        self.assertNotIn("openai/images", surfaces_asked)
        self.assertTrue(result["unreachable"])

    def test_a_video_route_is_measured_on_the_videos_wire(self) -> None:
        """A video generator refuses the chat wires by design, not by failing.

        Its modality is published on the model projection (``serves_video``),
        and the probe asks the Videos endpoint once instead of reporting three
        failed chat protocols for a route that queues jobs.
        """

        surfaces_asked: list[str] = []

        def surface_probe(*, surface: str, **_kwargs: object) -> dict[str, object]:
            surfaces_asked.append(surface)
            return {
                "surface": surface,
                "available": surface == "openai/videos",
                "status": "ok" if surface == "openai/videos" else "http_error",
            }

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text(deep_test_config(model_name="seedance-2.5"), encoding="utf-8")
            domain = ProvidersModelsDomain(path)
            with mock.patch.object(
                ProvidersModelsDomain, "_surface_probe", side_effect=surface_probe
            ):
                result = domain.probe({"provider_id": "primary", "model_id": "00000071"})

        self.assertEqual(["openai/videos"], surfaces_asked)
        self.assertTrue(result["ok"])
        self.assertTrue(result["available"])
        # The Videos wire is not a protocol choice, so there is nothing to
        # recommend switching it to.
        self.assertIsNone(result["recommended_surface"])
        self.assertEqual({"openai/videos": "ok"}, result["summary"]["statuses"])
        self.assertNotEqual(result["degradation"]["status"], "error")

    def test_a_route_the_cost_map_omits_is_still_known_video_by_its_name(self) -> None:
        """A station's video family reaches the pane before any table does."""

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text(deep_test_config(model_name="MAGI-2"), encoding="utf-8")
            domain = ProvidersModelsDomain(path)
            model = domain.snapshot()["providers"][0]["models"][0]

        self.assertTrue(model["serves_video"])
        self.assertFalse(model["serves_images"])
        self.assertEqual(["openai/videos"], model["probe_surfaces"])
        self.assertEqual("videos", model["deep_probe"].get("reason"))

    def test_the_video_probe_asks_the_videos_endpoint_for_one_queued_job(self) -> None:
        """The connectivity question is one real POST to ``/v1/videos``."""

        requests: list[object] = []

        class Response:
            status = 200

            def read(self, _limit: int) -> bytes:
                return b'{"id":"task_1","object":"video","status":"queued","task_id":"task_1"}'

            def __enter__(self) -> "Response":
                return self

            def __exit__(self, _type: object, _value: object, _traceback: object) -> bool:
                return False

        class Opener:
            def open(self, request: object, *, timeout: float) -> Response:
                requests.append(request)
                return Response()

        with mock.patch(
            "young_router.core.domains.providers_models.isolated_http_opener",
            return_value=Opener(),
        ):
            result = ProvidersModelsDomain._surface_probe(
                surface="openai/videos",
                api_base="https://hanbao.test/v1",
                credential="sk-synthetic-video",
                model_name="seedance-2.5",
                timeout=5.0,
            )

        self.assertTrue(result["available"])
        self.assertEqual("ok", result["status"])
        self.assertEqual("https://hanbao.test/v1/videos", requests[0].full_url)
        body = json.loads(requests[0].data.decode("utf-8"))
        self.assertEqual("seedance-2.5", body["model"])
        self.assertEqual("A grey square on a white background.", body["prompt"])
        # The first question states only the prompt: accepted resolution tiers
        # and durations differ per family, and each model's defaults are the
        # widest body that queues.
        self.assertNotIn("duration", body)
        self.assertNotIn("resolution", body)

    def test_the_video_probe_adds_only_the_parameter_the_refusal_names(self) -> None:
        """Each family's missing field is read from its own refusal."""

        import io
        import urllib.error

        cases = (
            (
                '{"error":{"message":"duration is required for per-second video billing","type":"video_tariff_unavailable"}}',
                {"duration": 5},
                ("reference_image_urls", "reference_videos", "aspect_ratio"),
            ),
            (
                '{"error":{"type":"invalid_request_error","code":"video_reference_required","param":"reference_image_urls"}}',
                {"aspect_ratio": "16:9", "reference_image_urls": ["https://example.com/probe.png"]},
                ("reference_videos",),
            ),
            (
                '{"error":{"type":"invalid_request_error","code":"video_reference_required","param":"reference_videos"}}',
                {"aspect_ratio": "16:9", "reference_videos": ["https://example.com/probe.mp4"]},
                ("reference_image_urls",),
            ),
        )
        for error_body, expected, absent in cases:
            with self.subTest(error_body=error_body):
                sent: list[dict[str, object]] = []

                class Response:
                    status = 200

                    def read(self, _limit: int) -> bytes:
                        return b'{"id":"task_1","object":"video","status":"queued"}'

                    def __enter__(self) -> "Response":
                        return self

                    def __exit__(self, _type: object, _value: object, _traceback: object) -> bool:
                        return False

                class Opener:
                    def open(self, request: object, *, timeout: float) -> Response:
                        sent.append(json.loads(request.data.decode("utf-8")))
                        if len(sent) == 1:
                            raise urllib.error.HTTPError(
                                "https://hanbao.test/v1/videos",
                                400,
                                "Bad Request",
                                {},
                                io.BytesIO(error_body.encode("utf-8")),
                            )
                        return Response()

                with mock.patch(
                    "young_router.core.domains.providers_models.isolated_http_opener",
                    return_value=Opener(),
                ):
                    result = ProvidersModelsDomain._surface_probe(
                        surface="openai/videos",
                        api_base="https://hanbao.test/v1",
                        credential="sk-synthetic-video",
                        model_name="family-model",
                        timeout=5.0,
                    )

                self.assertTrue(result["available"])
                self.assertEqual(2, len(sent))
                for key, value in expected.items():
                    self.assertEqual(value, sent[1].get(key))
                for key in absent:
                    self.assertNotIn(key, sent[1])

    def test_the_pane_is_told_when_a_route_only_generates_images(self) -> None:
        """The window row has nothing to state for a generator.

        Core publishes ``serves_images`` on the model projection, and the pane
        draws no 公开上下文 row when it is true -- a generator holds no
        conversation, so a number there would describe something that does not
        exist.  The flag travels with the same surface list the probe uses, so
        the pane and the probe cannot disagree about the modality.
        """

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text(deep_test_config(model_name="gpt-image-2.5-flare"), encoding="utf-8")
            domain = ProvidersModelsDomain(path)
            # The answer must be an instance method: as a classmethod, `self` is
            # the class and `_context_registry` does not exist on it, so the
            # `except` below swallowed the AttributeError and the pane kept the
            # row it was supposed to drop.
            self.assertNotIsInstance(
                inspect.getattr_static(ProvidersModelsDomain, "_serves_images"),
                classmethod,
            )
            with mock.patch.object(
                ProvidersModelsDomain, "_serves_images", return_value=True
            ):
                model = domain.snapshot()["providers"][0]["models"][0]
                self.assertTrue(model["serves_images"])
                self.assertEqual(["openai/images"], model["probe_surfaces"])

            with mock.patch.object(
                ProvidersModelsDomain, "_serves_images", return_value=False
            ):
                model = domain.snapshot()["providers"][0]["models"][0]
                self.assertFalse(model["serves_images"])
                self.assertEqual(
                    ["openai/responses", "openai/chat", "anthropic"],
                    model["probe_surfaces"],
                )

    def test_a_relay_short_name_is_recognised_through_the_public_name(self) -> None:
        """A station's upstream id is not always the name a table states.

        sisct2 lists ``nano-banana-2.1`` while the public route -- and every
        client-facing list -- calls the same model ``gemini-nano-banana-2.1``,
        the spelling LiteLLM's cost map carries.  The deployment id alone
        states nothing, so the pane used to draw a 公开上下文 row and send the
        probe to the three chat wires for a model the listing already reported
        as ``conversation: false``.  The route's own answer is the fallback.
        """

        config = textwrap.dedent(
            """
            providers:
              relay:
                api_base: "https://relay.test/v1"
                api_keys:
                  - name: images
                    value: "replace-me-secret"
            model_list:
              - model_name: gemini-nano-banana-2.1
                litellm_params:
                  model: openai/nano-banana-2.1
                  api_base: "https://relay.test/v1"
                  api_key: "replace-me-secret"
                model_info:
                  id: "00000091"
                  provider: relay
                  upstream_url_surface: openai/chat
            general_settings:
              master_key: sk-synthetic-master
            """
        ).lstrip()

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ".litellm-runtime" / "config.yaml"
            path.parent.mkdir(parents=True)
            path.write_text(config, encoding="utf-8")
            domain = ProvidersModelsDomain(path)
            with mock.patch(
                "litellm.model_cost",
                {"gemini-nano-banana-2.1": {"mode": "image_generation"}},
            ):
                model = domain.snapshot()["providers"][0]["models"][0]

        self.assertTrue(model["serves_images"])
        self.assertEqual(["openai/images"], model["probe_surfaces"])
        self.assertEqual("images", model["deep_probe"].get("reason"))

    def test_a_generator_s_next_version_keeps_its_images_surface(self) -> None:
        """A version bump is not a new modality.

        The route asked to ``gemini-nano-banana-3`` while the shipped cost map
        still stops at ``-2.1``.  Read by exact spelling only, the pane drew a
        公开上下文 row and sent the probe to the three chat wires for a model
        the listing already hid as ``conversation: false``.
        """

        config = textwrap.dedent(
            """
            providers:
              relay:
                api_base: "https://relay.test/v1"
                api_keys:
                  - name: images
                    value: "replace-me-secret"
            model_list:
              - model_name: gemini-nano-banana-3
                litellm_params:
                  model: openai/gemini-nano-banana-3
                  api_base: "https://relay.test/v1"
                  api_key: "replace-me-secret"
                model_info:
                  id: "00000092"
                  provider: relay
                  upstream_url_surface: openai/chat
            general_settings:
              master_key: sk-synthetic-master
            """
        ).lstrip()

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ".litellm-runtime" / "config.yaml"
            path.parent.mkdir(parents=True)
            path.write_text(config, encoding="utf-8")
            domain = ProvidersModelsDomain(path)
            with mock.patch(
                "young_router.core.model_contexts._cost_map",
                return_value={"gemini-nano-banana-2.1": {"mode": "image_generation"}},
            ):
                model = domain.snapshot()["providers"][0]["models"][0]

        self.assertTrue(model["serves_images"])
        self.assertEqual(["openai/images"], model["probe_surfaces"])
        self.assertEqual("images", model["deep_probe"].get("reason"))

    def test_a_text_route_is_still_measured_on_the_three_chat_wires(self) -> None:
        """The Images question is asked only where the modality says so."""

        surfaces_asked: list[str] = []

        def surface_probe(*, surface: str, **_kwargs: object) -> dict[str, object]:
            surfaces_asked.append(surface)
            return {"surface": surface, "available": True, "status": "ok"}

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text(deep_test_config(model_name="gpt-6.1-sol"), encoding="utf-8")
            domain = ProvidersModelsDomain(path)
            with mock.patch.object(
                ProvidersModelsDomain, "_surface_probe", side_effect=surface_probe
            ):
                result = domain.probe({"provider_id": "primary", "model_id": "00000071"})

        self.assertEqual(["anthropic", "openai/chat", "openai/responses"], sorted(surfaces_asked))
        self.assertNotIn("openai/images", surfaces_asked)
        self.assertTrue(result["ok"])

    def test_model_probe_names_a_403_permission_body_as_an_egress_block(self) -> None:
        """A 403 that refused the network is not a refused credential.

        The free lane's upstream answers its blocked hosts with 403 and
        ``"type": "permission_error"``, stating in the body that the refusal is
        unrelated to the account.  Reporting that as ``auth_error`` sent the
        pane to "密钥被拒" and the user to re-enter a key that was never read.
        A 403 that does blame the credential keeps the old name.
        """

        cases = {
            "egress_blocked": {
                "error": {
                    "message": (
                        "OpenCode's free models aren't available from your current "
                        "network because we've detected abusive traffic from this IP "
                        "address. This isn't related to your account."
                    ),
                    "type": "permission_error",
                }
            },
            "auth_error": {
                "error": {"message": "invalid api key", "type": "authentication_error"}
            },
        }

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802 - stdlib handler hook
                body = json.dumps(cases[self.server.answer]).encode("utf-8")
                self.send_response(403)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, _format: str, *_args: object) -> None:
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            port = server.server_address[1]
            statuses = {}
            for answer in cases:
                server.answer = answer  # type: ignore[attr-defined]
                result = ProvidersModelsDomain._surface_probe(
                    surface="openai/responses",
                    api_base=f"http://127.0.0.1:{port}/v1",
                    credential="local-token",
                    model_name="deepseek-v4.1-flash-free",
                    timeout=5.0,
                )
                statuses[answer] = result["status"]
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

        self.assertEqual("egress_blocked", statuses["egress_blocked"])
        self.assertEqual("auth_error", statuses["auth_error"])

    def test_model_probe_retries_a_dropped_connection_once(self) -> None:
        """A relay edge that drops the first connection must not read as unavailable."""
        attempts: list[str] = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802 - stdlib handler hook
                attempts.append(self.path)
                if len(attempts) == 1:
                    # Drop the connection without an HTTP answer, the way a
                    # challenging relay edge does for a fresh diagnostic client.
                    self.close_connection = True
                    self.wfile.close()
                    return
                body = json.dumps(
                    {"id": "response-1", "output": []}
                    if self.path == "/v1/responses"
                    else {"content": [{"type": "text", "text": "OK"}]}
                    if self.path == "/v1/messages"
                    else {"choices": [{"message": {"role": "assistant", "content": "OK"}}]}
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, _format: str, *_args: object) -> None:
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            port = server.server_address[1]
            config = PROVIDER_CONFIG.replace("https://example.test/v1", f"http://127.0.0.1:{port}/v1")
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "config.yaml"
                path.write_text(textwrap.dedent(config).lstrip(), encoding="utf-8")
                domain = ProvidersModelsDomain(path)
                result = domain.probe({"provider_id": "primary", "model_id": "00000071"})
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

        self.assertTrue(result["ok"], result)
        self.assertFalse(result["unreachable"])
        # Three surfaces plus exactly one transport retry, whichever surface
        # happened to lose the first connection.
        self.assertEqual(4, len(attempts))
        self.assertEqual(
            ["/v1/chat/completions", "/v1/messages", "/v1/responses"],
            sorted(set(attempts)),
        )
        self.assertEqual(1, len([path for path in set(attempts) if attempts.count(path) == 2]))

    def test_model_deep_test_never_calls_an_unreachable_route_diluted(self) -> None:
        """Zero usable surfaces is a reachability finding, never a dilution one.

        The scan never ran, because there was no endpoint to measure. Whatever
        the suite would have said, this probe has no evidence about what
        answers behind the name, and the row must not print a word about it.
        """

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text(deep_test_config(), encoding="utf-8")
            domain = ProvidersModelsDomain(path)

            def surface_probe(*, surface: str, **_kwargs: object) -> dict[str, object]:
                return {"surface": surface, "available": False, "status": "auth_error"}

            with mock.patch.object(ProvidersModelsDomain, "_surface_probe", side_effect=surface_probe), degradation_engine(
                decision={"verdict": "failed", "score": 0.0, "brands": ["Amazon Q"], "summary": "x"}
            ) as staged:
                result = domain.probe({"provider_id": "primary", "model_id": "00000071"})

        self.assertEqual([], staged.call_args_list)
        self.assertEqual(0, sum(1 for s in result["surfaces"] if s["available"]))
        self.assertEqual("error", result["degradation"]["status"])
        self.assertNotEqual("mismatch", result["degradation"]["status"])
        # An unmeasured route carries no verdict and no brand at all, so no
        # surface can turn it into "疑似注水".
        self.assertEqual("", result["degradation"]["verdict"])
        self.assertIsNone(result["degradation"]["label"])

    def test_a_route_with_no_probe_transport_never_reports_a_brand(self) -> None:
        """The protocol with no probe surface still may not invent a verdict.

        A Gemini route carries no surface precondition, so the plan's surface is
        empty and the other surfaces' statuses say nothing about that protocol.
        The run itself is still unmeasured - the address never answered - so no
        brand may be reported for it, however the suite's own zero score reads.
        """

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text(deep_test_config(model_name="gemini-3.8-flash"), encoding="utf-8")
            domain = ProvidersModelsDomain(path)

            def run_probes(**_kwargs: object) -> dict[str, object]:
                return {
                    "verdict": "failed",
                    "score": 100.0,
                    "label": "some-other-model",
                    "brands": ["amazon"],
                    "summary": "x",
                    "probes": [],
                }

            with mock.patch.object(modelprint, "engine", return_value={"name": "modelprint", "available": True, "revision": "t"}), mock.patch.object(
                modelprint, "run", side_effect=run_probes
            ) as staged:
                finding = domain._degradation_probe(
                    plan={"includes_degradation": True, "target": "gemini-3.8-flash", "protocol": "openai", "surface": ""},
                    api_base="https://example.test/v1",
                    credential="replace-me-secret",
                    model_name="gemini-3.8-flash",
                    surface_status="network_error",
                )

        self.assertEqual([], staged.call_args_list)
        self.assertEqual("unreachable", finding["status"])
        self.assertNotEqual("mismatch", finding["status"])
        self.assertIsNone(finding["label"])
        self.assertEqual("", finding["verdict"])
        self.assertIn("No surface answered", finding["detail"])

    def test_a_probe_kind_names_which_layers_a_press_runs(self) -> None:
        """The button asks one of four questions, and each names its own layers.

        They are separate because they cost wildly different amounts: a
        reachability check is a handful of requests, identity is the
        fingerprint table's 23, precision is a 40-request battery.  A pane that
        ran all of them for every press made the cheapest question cost as much
        as the most expensive one.
        """

        domain = ProvidersModelsDomain.__new__(ProvidersModelsDomain)

        self.assertEqual(("reachability",), domain._PROBE_KIND_LAYERS["reachability"])
        self.assertEqual(("reachability", "identity"), domain._PROBE_KIND_LAYERS["identity"])
        self.assertEqual(("reachability", "precision"), domain._PROBE_KIND_LAYERS["precision"])
        self.assertEqual(("reachability", "speed"), domain._PROBE_KIND_LAYERS["speed"])
        self.assertEqual(
            ("reachability", "identity", "precision", "speed"),
            domain._PROBE_KIND_LAYERS["full"],
        )
        # Every layer set is reachable from the public names, so a kind the
        # pane offers can never fall through to a default.
        for kind in domain._PROBE_KINDS:
            self.assertIn(kind, domain._PROBE_KIND_LAYERS)

    def test_an_unknown_probe_kind_falls_back_to_identity(self) -> None:
        """An old client that sends no kind keeps the behaviour it had.

        The default is the fingerprint check because that is what this button
        has always run; a Core that read a missing kind as "reachability" would
        silently stop checking identity for every caller that predates the
        menu.
        """

        domain = ProvidersModelsDomain.__new__(ProvidersModelsDomain)

        self.assertEqual("identity", domain._probe_kind({}))
        self.assertEqual("identity", domain._probe_kind({"kind": "nonsense"}))
        self.assertEqual("speed", domain._probe_kind({"kind": "speed"}))
        self.assertEqual("speed", domain._probe_kind({"probe_kind": "SPEED"}))
        # The pane sends a press's own options under ``values``, the same place
        # every other per-press choice travels.  Reading only the top level made
        # every menu row fall back to the default, so choosing 测速 or 量化 ran
        # the identity check instead - a silent wrong answer, not a visible one.
        self.assertEqual("speed", domain._probe_kind({"values": {"kind": "speed"}}))
        self.assertEqual("precision", domain._probe_kind({"values": {"kind": "precision"}}))
        self.assertEqual("identity", domain._probe_kind({"values": {}}))
        self.assertEqual("identity", domain._probe_kind({"values": {"kind": "nonsense"}}))

    def test_the_identity_layer_does_not_run_when_only_precision_was_asked(self) -> None:
        """A precision-only press must not spend the fingerprint table's requests."""

        domain = ProvidersModelsDomain.__new__(ProvidersModelsDomain)
        calls: list[str] = []

        def never(*args: object, **kwargs: object) -> object:
            calls.append("modelprint")
            raise AssertionError("the identity table must not run for a precision-only press")

        with mock.patch.object(modelprint, "engine", return_value={"name": "modelprint", "available": True, "revision": "t"}), mock.patch.object(
            modelprint, "run", side_effect=never
        ):
            finding = domain._degradation_probe(
                plan={
                    "includes_degradation": True,
                    "target": "gpt-5.5",
                    "protocol": "openai",
                    "surface": "",
                    "precision_reference": None,
                },
                api_base="https://example.test/v1",
                credential="replace-me-secret",
                model_name="gpt-5.5",
                surface_status="ok",
                layers=("reachability", "precision"),
            )

        self.assertEqual([], calls)
        # The identity table never ran, and neither a "mismatch" nor an
        # "unavailable" about it appears: a check that was not asked for must
        # never read as a finding about the route.
        self.assertNotEqual("mismatch", finding["status"])
        self.assertIsNone(finding["label"])
        self.assertEqual("", finding["verdict"])
        # The precision layer did run, and with no baseline to compare against
        # it recorded one and said so.  A comparison of the route with itself
        # would always agree, which is the one answer a dilution check must
        # never give.
        precision = finding.get("precision") or {}
        self.assertIn(precision.get("status"), {"captured", "unavailable"})
        self.assertNotEqual("match", precision.get("verdict"))
        self.assertIn("precision_capture", finding)

    def test_a_layer_that_did_not_run_says_so_instead_of_reporting_a_finding(self) -> None:
        """A probe that was not asked for carries no verdict to misread."""

        domain = ProvidersModelsDomain.__new__(ProvidersModelsDomain)

        record = domain._probe_not_run({"target": "gpt-5.5", "protocol": "openai"}, "identity")

        self.assertEqual("not_run", record["status"])
        self.assertEqual("", record["verdict"])
        self.assertIsNone(record["label"])
        self.assertIsNone(record["score"])
        self.assertEqual([], record["detectors"])
        self.assertEqual("gpt-5.5", record["target"])
        # No engine was consulted.  The IPC contract types an engine as one
        # that names itself, so the record omits the key rather than sending
        # an empty object the validator refuses.
        self.assertNotIn("engine", record)

    def test_a_reachable_route_without_a_probe_surface_is_still_scanned(self) -> None:
        """A protocol with no surface precondition is gated by what answered.

        The probe table speaks one protocol per run, and a model this app has no
        wire for carries no surface to require.  A route that answered anywhere
        is measured; only a route that answered nowhere is left unscanned.
        """

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text(deep_test_config(model_name="gemini-3.8-flash"), encoding="utf-8")
            domain = ProvidersModelsDomain(path)

            def surface_probe(*, surface: str, **_kwargs: object) -> dict[str, object]:
                answered = surface == "openai/chat"
                return {"surface": surface, "available": answered, "status": "ok" if answered else "network_error"}

            def run_probes(**_kwargs: object) -> dict[str, object]:
                return {
                    "verdict": "failed",
                    "score": 100.0,
                    "label": "some-other-model",
                    "label_source": "baseline",
                    "brands": ["amazon"],
                    "summary": "x",
                    "measured": ["tok-english"],
                    "probes": [{"name": "tok-english", "value": "49"}],
                }

            with mock.patch.object(ProvidersModelsDomain, "_surface_probe", side_effect=surface_probe), mock.patch.object(
                modelprint, "engine", return_value={"name": "modelprint", "available": True, "revision": "t"}
            ), mock.patch.object(
                modelprint,
                "plan",
                return_value={
                    "includes_degradation": True,
                    "target": "gemini-3.8-flash",
                    "protocol": "openai",
                    "surface": "",
                    "probes": ["tok-english"],
                    "reason": "",
                },
            ), mock.patch.object(modelprint, "run", side_effect=run_probes) as staged:
                result = domain.probe({"provider_id": "primary", "model_id": "00000071"})

        # Something answered, so the scan ran and its real finding survives.
        self.assertEqual(1, len(staged.call_args_list))
        self.assertEqual("openai", staged.call_args.kwargs["protocol"])
        self.assertEqual("mismatch", result["degradation"]["status"])
        self.assertEqual("some-other-model", result["degradation"]["label"])

    def test_a_run_upstream_refused_is_not_a_dilution_finding(self) -> None:
        """A blocked run scored 0 by the suite must not read as a diluted route.

        A blocked run reports its own run-level error when upstream has no
        balance or no channel for the model, and its zero score belongs to that
        invalid run rather than to the route. Scoring it as a dilution verdict
        is how an unrunnable account produced a "diluted" finding for models
        that were never measured.
        """

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text(deep_test_config(model_name="gpt-5.5"), encoding="utf-8")
            domain = ProvidersModelsDomain(path)
            blocked = {
                "verdict": "failed",
                "score": 0.0,
                "run_error": "检测无效: 上游返回余额不足或用量限制错误。",
                "brands": ["amazon"],
                "summary": "检测无效",
            }

            def run_probes(**_kwargs: object) -> dict[str, object]:
                return dict(blocked)

            with mock.patch.object(modelprint, "engine", return_value={"name": "modelprint", "available": True, "revision": "t"}), mock.patch.object(
                modelprint, "run", side_effect=run_probes
            ):
                finding = domain._degradation_probe(
                    plan={"includes_degradation": True, "target": "gpt-5.5", "protocol": "openai", "surface": "openai/chat"},
                    api_base="https://example.test/v1",
                    credential="replace-me-secret",
                    model_name="gpt-5.5",
                    surface_status="ok",
                )

        self.assertEqual("unavailable", finding["status"])
        self.assertNotEqual("mismatch", finding["status"])
        self.assertEqual("", finding["verdict"])
        self.assertIsNone(finding["score"])
        self.assertIsNone(finding["label"])
        self.assertIn("余额不足", finding["detail"])

    def test_model_deep_test_skips_the_scan_when_the_surface_never_answered(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text(deep_test_config(), encoding="utf-8")
            domain = ProvidersModelsDomain(path)

            def surface_probe(*, surface: str, **_kwargs: object) -> dict[str, object]:
                return {"surface": surface, "available": False, "status": "network_error"}

            with mock.patch.object(ProvidersModelsDomain, "_surface_probe", side_effect=surface_probe), degradation_engine(
                decision={"verdict": "passed", "score": 100.0}
            ) as staged:
                result = domain.probe({"provider_id": "primary", "model_id": "00000071"})

        # The route already failed its tiny surface probe, so the longer scan
        # never runs.
        self.assertEqual([], staged.call_args_list)
        self.assertFalse(result["ok"])
        self.assertTrue(result["unreachable"])
        self.assertEqual([], result["summary"]["available_surfaces"])
        self.assertEqual(
            ["anthropic", "openai/chat", "openai/responses"],
            sorted(result["summary"]["unreachable_surfaces"]),
        )
        self.assertEqual("unreachable", result["degradation"]["status"])
        # the guard reports the surface's own status, not a generic failure
        self.assertEqual("network_error", result["degradation"]["cause"])
        self.assertIn("did not answer", result["degradation"]["detail"])

    def test_model_deep_test_scans_a_name_the_staged_tables_do_not_carry(self) -> None:
        """An unlisted name is scanned when there is something to compare it to.

        The probe table measures any route it can reach, but naming what
        answered needs a reference: a staged baseline for this model, or a
        fingerprint the route recorded from an endpoint the caller trusts.  An
        unlisted name without a reference is skipped instead of reporting a
        "no match" that only means nothing was on file.
        """

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text(deep_test_config(model_name="gpt-6-astra"), encoding="utf-8")
            domain = ProvidersModelsDomain(path)
            core = CoreStore(domains=[domain])

            def surface_probe(*, surface: str, **_kwargs: object) -> dict[str, object]:
                return {"surface": surface, "available": True, "status": "ok"}

            with mock.patch.object(ProvidersModelsDomain, "_surface_probe", side_effect=surface_probe), degradation_engine(
                supported=True, model="gpt-6-astra", protocol="openai"
            ) as staged:
                result = core.probe(
                    {"provider_id": "primary", "model_id": "00000071"},
                    domain="providers_models",
                )
                # The projection asks the same plan question, so it is read
                # while the staged tables answer for this name.
                model = core.snapshot()["domains"]["providers_models"]["providers"][0]["models"][0]

        self.assertEqual(1, len(staged.call_args_list))
        # Scanned under this route's own wire name, on the wire its name
        # resolves to.
        self.assertEqual("openai", staged.call_args.kwargs["protocol"])
        self.assertEqual("gpt-6-astra", result["degradation"]["target"])
        self.assertEqual(
            {
                "includes_degradation": True,
                "target": "gpt-6-astra",
                "protocol": "openai",
                "surface": "openai/chat",
                "probes": ["tok-english"],
                "reason": "",
                # The plan names the engine before the press runs, so the pane
                # can state which measurement it is about to spend requests on.
                "engine": {
                    "name": "modelprint",
                    "source": "test",
                    "license": "MIT",
                    "revision": "test",
                    "staged_at": "",
                    "mode": "quick",
                    "available": True,
                },
                "precision_reference": None,
            },
            model["deep_probe"],
        )
        self.assertTrue(model["model_enabled"])

    def test_model_deep_test_skips_a_name_no_protocol_can_speak_for(self) -> None:
        """A name that resolves to no suite protocol reports itself skipped."""

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text(deep_test_config(model_name="space-bunny"), encoding="utf-8")
            domain = ProvidersModelsDomain(path)
            core = CoreStore(domains=[domain])

            def surface_probe(*, surface: str, **_kwargs: object) -> dict[str, object]:
                return {"surface": surface, "available": True, "status": "ok"}

            with mock.patch.object(ProvidersModelsDomain, "_surface_probe", side_effect=surface_probe), degradation_engine(
                supported=False, model="space-bunny", protocol="openai"
            ) as staged:
                result = core.probe(
                    {"provider_id": "primary", "model_id": "00000071"},
                    domain="providers_models",
                )
                # The projection asks the same plan question, so it is read
                # while the staged tables answer for this name: the engine the
                # plan names is the staged one, not the unconfigured default.
                model = core.snapshot()["domains"]["providers_models"]["providers"][0]["models"][0]

        self.assertEqual([], staged.call_args_list)
        self.assertEqual("skipped", result["degradation"]["status"])
        # The finding still names the route it was about, and says why it is
        # skipped: there is no reference to compare this model's answers to.
        self.assertEqual("space-bunny", result["degradation"]["target"])
        self.assertIn("no fingerprint", result["degradation"]["detail"])
        self.assertEqual(
            {
                "includes_degradation": False,
                "target": "space-bunny",
                "protocol": "",
                "surface": "",
                "probes": [],
                "reason": "no-baseline",
                # The plan names the engine before the press runs, so the pane
                # can state which measurement it is about to spend requests on.
                "engine": {
                    "name": "modelprint",
                    "source": "test",
                    "license": "MIT",
                    "revision": "test",
                    "staged_at": "",
                    "mode": "quick",
                    "available": True,
                },
                "precision_reference": None,
            },
            model["deep_probe"],
        )
        self.assertTrue(model["model_enabled"])


    def test_model_probes_are_independent_and_do_not_lock_provider_edits(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text(textwrap.dedent(PROVIDER_CONFIG).lstrip(), encoding="utf-8")
            domain = ProvidersModelsDomain(path)
            first = domain.snapshot()["providers"][0]
            provider_id = first["editor_id"]
            first_model_id = first["models"][0]["editor_id"]
            added = domain.dispatch(
                "model.add",
                {
                    "provider_id": provider_id,
                    "model": {
                        "name": "second-chat",
                        "upstream_model": "second-chat",
                        "order": 2,
                        "upstream_url_surface": "openai/responses",
                    },
                },
            )
            second_model_id = added["providers"][0]["models"][1]["editor_id"]
            core = CoreStore(domains=[domain])
            first_started = threading.Event()
            both_started = threading.Event()
            release = threading.Event()
            started_models: set[str] = set()
            started_lock = threading.Lock()

            def surface_probe(*, model_name: str, surface: str, **_kwargs: object) -> dict[str, object]:
                with started_lock:
                    started_models.add(model_name)
                    if model_name == "default-chat":
                        first_started.set()
                    if {"default-chat", "second-chat"}.issubset(started_models):
                        both_started.set()
                self.assertTrue(release.wait(timeout=3))
                return {"surface": surface, "available": surface == "openai/responses", "status": "ok"}

            results: dict[str, dict[str, object]] = {}

            def run_probe(key: str, model_id: str) -> None:
                results[key] = core.probe(
                    {"provider_id": provider_id, "model_id": model_id},
                    domain="providers_models",
                )

            with mock.patch.object(ProvidersModelsDomain, "_surface_probe", side_effect=surface_probe):
                first_thread = threading.Thread(target=run_probe, args=("first", first_model_id), daemon=True)
                second_thread = threading.Thread(target=run_probe, args=("second", second_model_id), daemon=True)
                first_thread.start()
                self.assertTrue(first_started.wait(timeout=3))
                # The probe has released CoreStore's lock before network work,
                # so ordinary input staging remains available immediately.
                core.dispatch(
                    {
                        "domain": "providers_models",
                        "type": "provider.patch",
                        "payload": {"provider_id": provider_id, "changes": {"endpoint": "https://edited.example.test/v1"}},
                    }
                )
                second_thread.start()
                self.assertTrue(both_started.wait(timeout=3))
                release.set()
                first_thread.join(timeout=3)
                second_thread.join(timeout=3)

            self.assertFalse(first_thread.is_alive())
            self.assertFalse(second_thread.is_alive())
            self.assertFalse(results["first"]["ok"])
            self.assertTrue(results["second"]["ok"])
            models = core.snapshot()["domains"]["providers_models"]["providers"][0]["models"]
            self.assertIsNone(models[0].get("probe"))
            self.assertTrue(models[1]["probe"]["available"])
            self.assertEqual("https://edited.example.test/v1", core.snapshot()["domains"]["providers_models"]["providers"][0]["api_base"])

    def test_claude_model_probe_prefers_anthropic_in_diagnostics(self) -> None:
        config = textwrap.dedent(PROVIDER_CONFIG).lstrip().replace("default-chat", "claude-sonnet")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text(config, encoding="utf-8")
            domain = ProvidersModelsDomain(path)

            def surface_probe(*, surface: str, **_kwargs: object) -> dict[str, object]:
                return {"surface": surface, "available": True, "status": "ok"}

            with mock.patch.object(ProvidersModelsDomain, "_surface_probe", side_effect=surface_probe):
                result = domain.probe({"provider_id": "primary", "model_id": "00000071"})

            model = domain.snapshot()["providers"][0]["models"][0]
            self.assertEqual("anthropic", result["recommended_surface"])
            self.assertEqual("anthropic", model["probe"]["recommended_surface"])
            self.assertEqual("openai/responses", model["upstream_url_surface"])
            self.assertNotIn("supported_upstream_url_surfaces", model)


class CodexSettingsDomainTests(unittest.TestCase):
    def test_image_context_switch_writes_and_removes_only_this_apps_mcp_entry(self) -> None:
        """The switch alone never edits Codex: only an explicit MCP choice does."""

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runtime = root / "config.yaml"
            runtime.write_text(textwrap.dedent(PROVIDER_CONFIG).lstrip(), encoding="utf-8")
            home = root / "codex"
            home.mkdir()
            (home / "config.toml").write_text(
                'model = "default-chat"\n\n'
                '[mcp_servers.other]\ncommand = "/usr/bin/other"\n',
                encoding="utf-8",
            )
            (home / "auth.json").write_text("{}\n", encoding="utf-8")
            settings = root / "runtime-settings.env"
            settings.write_text(
                "YOUNG_ROUTER_CODEX_IMAGE_CONTEXT_ENABLED=1\n", encoding="utf-8"
            )

            with mock.patch(
                "young_router.core.domains.codex._default_runtime_settings_path",
                return_value=settings,
            ), mock.patch.dict(
                "os.environ",
                {"YOUNG_ROUTER_CODEX_IMAGE_CONTEXT_FETCH": "auto"},
            ):
                codex = CodexSettingsDomain(runtime, codex_home=home)
                self.assertFalse(codex.snapshot()["image_context_mcp"])
                # The switch on its own leaves the client's file alone: the
                # desktop client can open a file, so no server is needed.
                self.assertFalse(codex.sync_image_context_mcp())
                untouched = (home / "config.toml").read_text(encoding="utf-8")
                self.assertNotIn("young_router_image_context", untouched)
                self.assertIn("[mcp_servers.other]", untouched)

                # The saved choice is authoritative even while the Core's
                # process still carries the environment from before Apply.
                settings.write_text(
                    "YOUNG_ROUTER_CODEX_IMAGE_CONTEXT_ENABLED=1\n"
                    "YOUNG_ROUTER_CODEX_IMAGE_CONTEXT_FETCH=stdio\n", encoding="utf-8"
                )
                self.assertTrue(codex.sync_image_context_mcp())
                self.assertTrue(codex.snapshot()["image_context_mcp"])
                written = (home / "config.toml").read_text(encoding="utf-8")
                self.assertIn("[mcp_servers.young_router_image_context]", written)
                self.assertIn("[mcp_servers.other]", written)

                # Going back to the file-based fetch removes it again, and
                # leaves the user's own server where it was.
                settings.write_text("YOUNG_ROUTER_CODEX_IMAGE_CONTEXT_ENABLED=1\n", encoding="utf-8")
                self.assertTrue(codex.sync_image_context_mcp())
                self.assertFalse(codex.snapshot()["image_context_mcp"])
                after = (home / "config.toml").read_text(encoding="utf-8")
                self.assertNotIn("young_router_image_context", after)
                self.assertIn("[mcp_servers.other]", after)



    def test_use_local_api_rewrites_the_selected_provider_in_place(self) -> None:
        """The pane's Codex action adopts this app's own proxy as the backend."""

        with tempfile.TemporaryDirectory() as directory, \
                mock.patch("young_router.core.domains.codex._ensure_browser_plugins"):
            from young_router.core.domains._shared import local_proxy_endpoint

            root = Path(directory)
            runtime = root / "config.yaml"
            runtime.write_text(textwrap.dedent(PROVIDER_CONFIG).lstrip(), encoding="utf-8")
            home = root / "codex"
            home.mkdir()
            (home / "config.toml").write_text(
                'model = "relay-model"\n'
                'model_provider = "relay"\n'
                '\n'
                '[model_providers.relay]\n'
                'name = "relay"\n'
                'base_url = "https://relay.example.test/v1"\n'
                'wire_api = "responses"\n'
                'requires_openai_auth = true\n',
                encoding="utf-8",
            )
            (home / "auth.json").write_text('{"OPENAI_API_KEY": "replace-me-secret"}\n', encoding="utf-8")
            domain = CodexSettingsDomain(runtime, codex_home=home)
            self.assertFalse(domain.snapshot()["uses_local_api"])

            # The pane names the route the client leaves behind: the proxy
            # serves public model names, so the direct route id would not
            # resolve there.
            domain.dispatch("use_local_api", {"model": "default-chat"})
            domain.apply()

            # The document this test wrote answers for its own key; asking
            # the default locations made the expectation depend on
            # whatever config the machine running the suite happens to have.
            base_url, key = local_proxy_endpoint(runtime)
            self.assertRegex(base_url, r"^http://127\.0\.0\.1:\d+/v1$")
            structured = domain.snapshot()["structured"]
            # The client keeps the provider ``model_provider`` names; only that
            # row's endpoint changes, so no provider identity is invented and
            # the client keeps its own backend name.
            self.assertEqual("relay", structured["model_provider"])
            relay = next(item for item in structured["providers"] if item["id"] == "relay")
            self.assertEqual(base_url, relay["base_url"])
            self.assertEqual("default-chat", structured["model"])
            documents = domain.export(include_sensitive=True)
            self.assertIn(base_url, documents["config_text"])
            self.assertNotIn("relay.example.test", documents["config_text"])
            self.assertNotIn("[model_providers.custom]", documents["config_text"])
            # The proxy's master key replaces the relay credential.
            self.assertIn(key, documents["config_text"] + documents["auth_text"])
            # The pane's switch reports this state instead of offering a no-op.
            self.assertTrue(domain.snapshot()["uses_local_api"])
            domain.dispatch("use_local_api", {"model": "default-chat"})
            self.assertEqual(documents, domain.export(include_sensitive=True))
            self.assertTrue(domain.snapshot()["uses_local_api"])

    def test_the_edit_api_form_reports_the_live_connection(self) -> None:
        """The dialog opens on what the client is using now.

        The off toggle applies the remembered direct route before opening the
        form, so that path still edits the route the switch returns to.  Opening
        the form while the switch is on shows the live proxy URL, master key,
        and catalog: an unchanged save keeps the switch on.
        """

        with tempfile.TemporaryDirectory() as directory, \
                mock.patch("young_router.core.domains.codex._ensure_browser_plugins"):
            from young_router.core.domains._shared import local_proxy_endpoint

            root = Path(directory)
            runtime = root / "config.yaml"
            runtime.write_text(textwrap.dedent(PROVIDER_CONFIG).lstrip(), encoding="utf-8")
            home = root / "codex"
            home.mkdir()
            (home / "config.toml").write_text(
                'model = "relay-model"\n'
                'model_provider = "relay"\n'
                '\n'
                '[model_providers.relay]\n'
                'name = "relay"\n'
                'base_url = "https://relay.example.test/v1"\n'
                'wire_api = "responses"\n'
                'requires_openai_auth = true\n',
                encoding="utf-8",
            )
            (home / "auth.json").write_text('{"OPENAI_API_KEY": "relay-secret"}\n', encoding="utf-8")
            domain = CodexSettingsDomain(runtime, codex_home=home)
            self.assertEqual(
                "https://relay.example.test/v1",
                domain.snapshot()["direct_api"]["base_url"],
            )

            domain.dispatch("use_local_api", {"model": "default-chat"})
            domain.apply()
            base_url, key = local_proxy_endpoint(runtime)
            form = domain.snapshot()["direct_api"]
            self.assertEqual(base_url, form["base_url"])
            self.assertEqual("default-chat", form["model"])
            self.assertTrue(form["key_configured"])
            # The form prefills the credential the client currently sends.
            self.assertEqual(key, domain.trusted_secret_value("direct_api_key", "edit-api"))

            self.assertTrue(domain.snapshot()["uses_yrapi_api"])

            # Saving the form is the off direction: a different triplet moves
            # the client and the switch follows it in the same commit.
            domain.dispatch("use_direct_api", {
                "base_url": "https://direct.example.test/v1",
                "model": "direct-model",
                "model_catalog_url": "https://direct.example.test/catalog",
                "api_key": "direct-secret",
                "clear_key": False,
            })
            domain.apply()
            self.assertFalse(domain.snapshot()["uses_yrapi_api"])
            self.assertFalse(domain.snapshot()["uses_local_api"])
            self.assertEqual(
                "direct-secret",
                domain.trusted_secret_value("direct_api_key", "edit-api"),
            )

            # Saving the exact yrapi triplet turns the switch back on without
            # the dialog.  The catalog switch is off here, so that third value
            # is empty; URL and key are the two live ones.
            domain.dispatch("use_direct_api", {
                "base_url": base_url,
                "model": "default-chat",
                "model_catalog_url": "",
                "api_key": key,
                "clear_key": False,
            })
            domain.apply()
            self.assertTrue(domain.snapshot()["uses_yrapi_api"])
            self.assertTrue(domain.snapshot()["uses_local_api"])
            # The form follows the live connection onto the proxy.
            form = domain.snapshot()["direct_api"]
            self.assertEqual(base_url, form["base_url"])
            self.assertEqual(key, domain.trusted_secret_value("direct_api_key", "edit-api"))

            # URL and key can be yrapi while the catalog is the operator's;
            # that is a direct connection with a local address, not yrapi.
            domain.dispatch("use_direct_api", {
                "base_url": base_url,
                "model": "default-chat",
                "model_catalog_url": "https://direct.example.test/catalog",
                "api_key": key,
                "clear_key": False,
            })
            domain.apply()
            self.assertFalse(domain.snapshot()["uses_yrapi_api"])
            self.assertTrue(domain.snapshot()["uses_local_api"])

            # The on direction replaces the whole triplet, including that
            # catalog URL.
            domain.dispatch("use_local_api", {})
            domain.apply()
            self.assertTrue(domain.snapshot()["uses_yrapi_api"])
            documents = domain.export(include_sensitive=True)
            document = tomllib.loads(documents["config_text"])
            active = document["model_providers"][document["model_provider"]]
            self.assertEqual("", active.get("model_catalog_url", ""))
            self.assertEqual(key, json.loads(documents["auth_text"])["OPENAI_API_KEY"])

            # The remembered direct triplet is app-private state: mode 0600,
            # and never in a snapshot the window can read.
            state_path = root / "client-routes.json"
            self.assertEqual(stat.S_IMODE(state_path.stat().st_mode), 0o600)
            remembered = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(
                key,
                remembered["codex"]["direct_connection"]["api_key"],
            )
            self.assertNotIn("direct-secret", json.dumps(domain.snapshot()))

    def test_leaving_the_local_api_restores_the_remembered_provider(self) -> None:
        """Off returns to the same provider row, model, and credential."""

        with tempfile.TemporaryDirectory() as directory, \
                mock.patch("young_router.core.domains.codex._ensure_browser_plugins"):
            root = Path(directory)
            runtime = root / "config.yaml"
            runtime.write_text(textwrap.dedent(PROVIDER_CONFIG).lstrip(), encoding="utf-8")
            home = root / "codex"
            home.mkdir()
            (home / "config.toml").write_text(
                'model = "relay-model"\n'
                'model_provider = "relay"\n'
                '\n'
                '[model_providers.relay]\n'
                'name = "relay"\n'
                'base_url = "https://relay.example.test/v1"\n'
                'wire_api = "responses"\n'
                'requires_openai_auth = true\n',
                encoding="utf-8",
            )
            (home / "auth.json").write_text('{"OPENAI_API_KEY": "relay-secret"}\n', encoding="utf-8")
            domain = CodexSettingsDomain(runtime, codex_home=home)

            domain.dispatch("use_local_api", {})
            domain.apply()
            domain.dispatch("leave_local_api", {})
            domain.apply()

            self.assertFalse(domain.snapshot()["uses_local_api"])
            documents = domain.export(include_sensitive=True)
            self.assertIn('[model_providers.relay]', documents["config_text"])
            self.assertIn('base_url = "https://relay.example.test/v1"', documents["config_text"])
            self.assertIn('requires_openai_auth = true', documents["config_text"])
            self.assertIn('model = "relay-model"', documents["config_text"])
            self.assertEqual('{\n  "OPENAI_API_KEY": "relay-secret"\n}', documents["auth_text"].strip())
            # The proxy's own search opt-in belongs to the row it was written
            # for; the direct row does not serve ``/alpha/search``.
            self.assertNotIn("supports_standalone_web_search", documents["config_text"])

    def test_a_bearer_row_keeps_its_own_token_across_the_round_trip(self) -> None:
        """The raw row, not the redacted projection, is where the token lives."""

        with tempfile.TemporaryDirectory() as directory, \
                mock.patch("young_router.core.domains.codex._ensure_browser_plugins"):
            root = Path(directory)
            runtime = root / "config.yaml"
            runtime.write_text(textwrap.dedent(PROVIDER_CONFIG).lstrip(), encoding="utf-8")
            home = root / "codex"
            home.mkdir()
            (home / "config.toml").write_text(
                'model = "direct-model"\n'
                'model_provider = "direct"\n'
                '\n'
                '[model_providers.direct]\n'
                'name = "direct"\n'
                'base_url = "https://gateway.example.test/v1"\n'
                'wire_api = "responses"\n'
                'model_catalog_url = "https://gateway.example.test/catalog"\n'
                'experimental_bearer_token = "direct-token"\n',
                encoding="utf-8",
            )
            (home / "auth.json").write_text('{}\n', encoding="utf-8")
            domain = CodexSettingsDomain(runtime, codex_home=home)

            domain.dispatch("use_local_api", {})
            domain.apply()
            remembered = json.loads((root / "client-routes.json").read_text(encoding="utf-8"))
            self.assertEqual(
                "direct-token", remembered["codex"]["direct_connection"]["api_key"]
            )

            domain.dispatch("leave_local_api", {})
            domain.apply()
            document = tomllib.loads((home / "config.toml").read_text(encoding="utf-8"))
            self.assertEqual("direct", document["model_provider"])
            provider = document["model_providers"]["direct"]
            self.assertEqual("https://gateway.example.test/v1", provider["base_url"])
            self.assertEqual("direct-token", provider["experimental_bearer_token"])
            self.assertEqual({}, json.loads((home / "auth.json").read_text(encoding="utf-8")))

    def test_the_edit_api_form_saves_a_typed_key_where_the_client_reads_it(self) -> None:
        """A key typed into the form must end up in a document Codex reads.

        The form is the off editor, and the row it edits is usually the proxy's
        own ``openai_auth`` row: that carrier is ``auth.json``, so a key typed
        for a *different* endpoint used to be written nowhere -- the row kept
        ``requires_openai_auth`` while ``apply`` dropped ``auth.json``, which
        left the client sending no credential at all.
        """

        with tempfile.TemporaryDirectory() as directory, \
                mock.patch("young_router.core.domains.codex._ensure_browser_plugins"):
            root = Path(directory)
            runtime = root / "config.yaml"
            runtime.write_text(textwrap.dedent(PROVIDER_CONFIG).lstrip(), encoding="utf-8")
            home = root / "codex"
            home.mkdir()
            (home / "config.toml").write_text(
                'model = "public-a"\n'
                'model_provider = "custom"\n'
                '\n'
                '[model_providers.custom]\n'
                'name = "custom"\n'
                'base_url = "http://127.0.0.1:12390/v1"\n'
                'wire_api = "responses"\n'
                'requires_openai_auth = true\n',
                encoding="utf-8",
            )
            (home / "auth.json").write_text(
                '{"OPENAI_API_KEY": "sk-synthetic-master", "tokens": {"keep": true}}\n',
                encoding="utf-8",
            )
            domain = CodexSettingsDomain(runtime, codex_home=home)
            self.assertTrue(domain.snapshot()["uses_yrapi_api"])

            domain.dispatch("use_direct_api", {
                "base_url": "https://gateway.example.test/v1",
                "model": "direct-chat",
                "model_catalog_url": "https://gateway.example.test/codex/models",
                "api_key": "typed-direct-secret",
            })
            domain.apply()

            document = tomllib.loads((home / "config.toml").read_text(encoding="utf-8"))
            provider = document["model_providers"]["young-router-direct"]
            self.assertEqual("https://gateway.example.test/v1", provider["base_url"])
            # The typed value is the one the client sends for this connection.
            self.assertEqual("typed-direct-secret", provider["experimental_bearer_token"])
            self.assertNotIn("requires_openai_auth", provider)
            self.assertEqual(
                "typed-direct-secret",
                domain.trusted_secret_value("direct_api_key", "edit-api"),
            )
            # The proxy's master key is not copied into a row that never sends
            # it, and the client's own auth fields survive the move.
            auth = json.loads((home / "auth.json").read_text(encoding="utf-8"))
            self.assertNotIn("OPENAI_API_KEY", auth)
            self.assertEqual({"keep": True}, auth["tokens"])

    def test_the_form_reports_the_credential_it_observes_without_echoing_it(self) -> None:
        """A clean form reloads when the key (or its carrier) changes on disk."""

        with tempfile.TemporaryDirectory() as directory, \
                mock.patch("young_router.core.domains.codex._ensure_browser_plugins"):
            root = Path(directory)
            runtime = root / "config.yaml"
            runtime.write_text(textwrap.dedent(PROVIDER_CONFIG).lstrip(), encoding="utf-8")
            home = root / "codex"
            home.mkdir()
            config = home / "config.toml"
            config.write_text(
                'model = "public-a"\n'
                'model_provider = "custom"\n'
                '\n'
                '[model_providers.custom]\n'
                'name = "custom"\n'
                'base_url = "http://127.0.0.1:12390/v1"\n'
                'wire_api = "responses"\n'
                'requires_openai_auth = true\n',
                encoding="utf-8",
            )
            (home / "auth.json").write_text(
                '{"OPENAI_API_KEY": "sk-synthetic-master"}\n', encoding="utf-8"
            )
            domain = CodexSettingsDomain(runtime, codex_home=home)
            first = domain.snapshot()["direct_api"]
            self.assertTrue(first["key_configured"])
            self.assertTrue(first["key_fingerprint"])
            # The fingerprint names the credential without being it.
            self.assertNotIn("sk-synthetic-master", json.dumps(first))

            # A manual edit to the key alone is a different connection even
            # though the address beside it did not move.
            (home / "auth.json").write_text(
                '{"OPENAI_API_KEY": "sk-synthetic-other"}\n', encoding="utf-8"
            )
            domain.reload()
            self.assertNotEqual(first["key_fingerprint"], domain.snapshot()["direct_api"]["key_fingerprint"])

            # Moving the same credential to the row is a different carrier, so
            # the form follows it instead of keeping the source it read at open.
            domain.reload()
            moved = domain.snapshot()["direct_api"]["key_fingerprint"]
            config.write_text(
                'model = "public-a"\n'
                'model_provider = "custom"\n'
                '\n'
                '[model_providers.custom]\n'
                'name = "custom"\n'
                'base_url = "http://127.0.0.1:12390/v1"\n'
                'wire_api = "responses"\n'
                'experimental_bearer_token = "sk-synthetic-other"\n',
                encoding="utf-8",
            )
            domain.reload()
            self.assertNotEqual(moved, domain.snapshot()["direct_api"]["key_fingerprint"])

    def test_a_remembered_openai_auth_route_keeps_its_own_carrier(self) -> None:
        """Restoring a saved route does not rewrite how that row authenticates."""

        with tempfile.TemporaryDirectory() as directory, \
                mock.patch("young_router.core.domains.codex._ensure_browser_plugins"):
            root = Path(directory)
            runtime = root / "config.yaml"
            runtime.write_text(textwrap.dedent(PROVIDER_CONFIG).lstrip(), encoding="utf-8")
            home = root / "codex"
            home.mkdir()
            (home / "config.toml").write_text(
                'model = "relay-model"\n'
                'model_provider = "relay"\n'
                '\n'
                '[model_providers.relay]\n'
                'name = "relay"\n'
                'base_url = "https://relay.example.test/v1"\n'
                'wire_api = "responses"\n'
                'requires_openai_auth = true\n',
                encoding="utf-8",
            )
            (home / "auth.json").write_text('{"OPENAI_API_KEY": "relay-secret"}\n', encoding="utf-8")
            domain = CodexSettingsDomain(runtime, codex_home=home)

            domain.dispatch("use_local_api", {})
            domain.apply()
            # The off action restores the remembered route as it was recorded.
            domain.dispatch("leave_local_api", {})
            domain.apply()

            document = tomllib.loads((home / "config.toml").read_text(encoding="utf-8"))
            provider = document["model_providers"]["relay"]
            self.assertIs(True, provider["requires_openai_auth"])
            self.assertNotIn("experimental_bearer_token", provider)
            self.assertEqual(
                "relay-secret",
                json.loads((home / "auth.json").read_text(encoding="utf-8"))["OPENAI_API_KEY"],
            )

    def test_leaving_without_a_backup_keeps_the_client_until_the_form_is_saved(self) -> None:
        """The form is the off action; without a backup it starts from yrapi."""

        with tempfile.TemporaryDirectory() as directory, \
                mock.patch("young_router.core.domains.codex._ensure_browser_plugins"):
            from young_router.core.domains._shared import local_proxy_endpoint

            root = Path(directory)
            runtime = root / "config.yaml"
            runtime.write_text(textwrap.dedent(PROVIDER_CONFIG).lstrip(), encoding="utf-8")
            base_url, key = local_proxy_endpoint(runtime)
            home = root / "codex"
            home.mkdir()
            (home / "config.toml").write_text(
                'model = "public-a"\n'
                'model_provider = "custom"\n'
                '\n'
                '[model_providers.custom]\n'
                'name = "custom"\n'
                f'base_url = "{base_url}"\n'
                'wire_api = "responses"\n'
                'requires_openai_auth = true\n',
                encoding="utf-8",
            )
            (home / "auth.json").write_text(json.dumps({"OPENAI_API_KEY": key}) + "\n", encoding="utf-8")
            domain = CodexSettingsDomain(runtime, codex_home=home)
            self.assertTrue(domain.snapshot()["uses_yrapi_api"])

            domain.dispatch("leave_local_api", {})
            domain.apply()
            # No remembered route: the client stays on yrapi, and the form
            # opens on the values it can edit into a direct one.
            self.assertTrue(domain.snapshot()["uses_yrapi_api"])
            form = domain.snapshot()["direct_api"]
            self.assertEqual(base_url, form["base_url"])
            self.assertEqual(key, domain.trusted_secret_value("direct_api_key", "edit-api"))

    def test_use_local_api_moves_a_built_in_openai_selection_to_the_proxy_row(self) -> None:
        """A built-in OpenAI selection cannot hold this app's catalog URL.

        The built-in row has no editable table, so adopting the proxy moves the
        client to the app's own provider row; the catalog therefore stays a
        provider address instead of a top-level file the desktop can rewrite.
        """

        with tempfile.TemporaryDirectory() as directory, \
                mock.patch("young_router.core.domains.codex._ensure_browser_plugins"):
            from young_router.core.domains._shared import local_proxy_endpoint

            root = Path(directory)
            runtime = root / "config.yaml"
            runtime.write_text(textwrap.dedent(PROVIDER_CONFIG).lstrip(), encoding="utf-8")
            home = root / "codex"
            home.mkdir()
            (home / "config.toml").write_text(
                'model = "gpt-5.6-sol"\n'
                'model_provider = "openai"\n',
                encoding="utf-8",
            )
            (home / "auth.json").write_text('{"OPENAI_API_KEY": "replace-me-secret"}\n', encoding="utf-8")
            domain = CodexSettingsDomain(runtime, codex_home=home)

            domain.dispatch("use_local_api", {"model": "default-chat"})
            domain.apply()

            # The document this test wrote answers for its own key; asking
            # the default locations made the expectation depend on
            # whatever config the machine running the suite happens to have.
            base_url, key = local_proxy_endpoint(runtime)
            structured = domain.snapshot()["structured"]
            self.assertEqual("custom", structured["model_provider"])
            custom = next(item for item in structured["providers"] if item["id"] == "custom")
            self.assertEqual(base_url, custom["base_url"])
            documents = domain.export(include_sensitive=True)
            self.assertIn("[model_providers.custom]", documents["config_text"])
            self.assertNotIn("openai_base_url", documents["config_text"])
            self.assertIn(key, documents["auth_text"])
            self.assertTrue(domain.snapshot()["uses_local_api"])

    def test_use_local_api_follows_the_runtime_port_and_master_key(self) -> None:
        """A client on the proxy follows the endpoint the runtime settings own."""

        with tempfile.TemporaryDirectory() as directory, \
                mock.patch("young_router.core.domains.codex._ensure_browser_plugins"):
            from young_router.core.domains import _shared

            root = Path(directory)
            runtime = root / "config.yaml"
            runtime.write_text(textwrap.dedent(PROVIDER_CONFIG).lstrip(), encoding="utf-8")
            home = root / "codex"
            home.mkdir()
            (home / "config.toml").write_text(
                'model = "default-chat"\n'
                'model_provider = "relay"\n'
                '\n'
                '[model_providers.relay]\n'
                'name = "relay"\n'
                'base_url = "https://relay.example.test/v1"\n'
                'wire_api = "responses"\n'
                'requires_openai_auth = true\n',
                encoding="utf-8",
            )
            (home / "auth.json").write_text('{"OPENAI_API_KEY": "retired-key"}\n', encoding="utf-8")
            with mock.patch.object(
                _shared, "local_proxy_endpoint", return_value=("http://127.0.0.1:19999/v1", "sk-first")
            ):
                domain = CodexSettingsDomain(runtime, codex_home=home)
                # A client on one of its own backends is never rewritten: the
                # row names the user's provider, not this app's proxy.
                self.assertFalse(domain.follow_local_api_endpoint())
                domain.dispatch("use_local_api", {"model": "default-chat"})
                domain.apply()
            self.assertIn("http://127.0.0.1:19999/v1", domain.export(include_sensitive=True)["config_text"])

            # The runtime pane moved the proxy to another port and issued a new
            # master key; the client has to follow both, and only the row
            # ``model_provider`` names plus the client's key may change.
            with mock.patch.object(
                _shared, "local_proxy_endpoint", return_value=("http://127.0.0.1:20001/v1", "sk-second")
            ):
                self.assertTrue(domain.follow_local_api_endpoint())
                self.assertFalse(domain.follow_local_api_endpoint())
            documents = domain.export(include_sensitive=True)
            self.assertIn("http://127.0.0.1:20001/v1", documents["config_text"])
            self.assertNotIn("19999", documents["config_text"])
            self.assertEqual(1, documents["config_text"].count("[model_providers.relay]"))
            self.assertIn('model_provider = "relay"', documents["config_text"])
            self.assertNotIn("[model_providers.custom]", documents["config_text"])
            self.assertNotIn("sk-first", documents["auth_text"])
            self.assertIn("sk-second", documents["auth_text"])
            # The model the client runs is not part of the endpoint.
            self.assertEqual("default-chat", domain.snapshot()["structured"]["model"])
            self.assertTrue(domain.snapshot()["uses_local_api"])

    def test_use_local_api_leaves_a_hand_written_provider_alone(self) -> None:
        """A provider row that is not this app's proxy is never rewritten."""

        with tempfile.TemporaryDirectory() as directory:
            from young_router.core.domains import _shared

            root = Path(directory)
            runtime = root / "config.yaml"
            runtime.write_text(textwrap.dedent(PROVIDER_CONFIG).lstrip(), encoding="utf-8")
            home = root / "codex"
            home.mkdir()
            (home / "config.toml").write_text(
                'model = "default-chat"\n'
                'model_provider = "local-llama"\n'
                '\n'
                '[model_providers.local-llama]\n'
                'name = "local-llama"\n'
                'base_url = "http://127.0.0.1:11434/v1"\n'
                'wire_api = "chat"\n'
                'requires_openai_auth = true\n',
                encoding="utf-8",
            )
            (home / "auth.json").write_text('{"OPENAI_API_KEY": "local-key"}\n', encoding="utf-8")
            with mock.patch.object(
                _shared, "local_proxy_endpoint", return_value=("http://127.0.0.1:20002/v1", "sk-second")
            ):
                domain = CodexSettingsDomain(runtime, codex_home=home)
                self.assertFalse(domain.follow_local_api_endpoint())
                documents = domain.export(include_sensitive=True)
                self.assertIn("http://127.0.0.1:11434/v1", documents["config_text"])
                self.assertNotIn("sk-second", documents["auth_text"])

    def test_adopting_the_local_api_registers_the_search_tool(self) -> None:
        """The proxy route is the only one that can answer Codex's search.

        Codex's Responses Lite lane declares no hosted ``web_search`` tool; it
        calls ``{base_url}/alpha/search`` on the provider it was given, and
        ``supports_standalone_web_search`` is the switch that registers that
        executor at all.  A client moved onto this proxy without it runs with
        no web tool, and the agent answers by driving a browser instead of
        searching -- which is exactly what the DeepSeek route must not do,
        since this proxy reaches DeepSeek's own ``/tools/search`` for it.
        """

        with tempfile.TemporaryDirectory() as directory, \
                mock.patch("young_router.core.domains.codex._ensure_browser_plugins"):
            from young_router.core.domains import _shared

            root = Path(directory)
            runtime = root / "config.yaml"
            runtime.write_text(textwrap.dedent(PROVIDER_CONFIG).lstrip(), encoding="utf-8")
            home = root / "codex"
            home.mkdir()
            (home / "config.toml").write_text(
                'model = "default-chat"\n'
                'model_provider = "relay"\n'
                '\n'
                '[model_providers.relay]\n'
                'name = "relay"\n'
                'base_url = "https://relay.example.test/v1"\n'
                'wire_api = "responses"\n'
                'requires_openai_auth = true\n',
                encoding="utf-8",
            )
            (home / "auth.json").write_text('{"OPENAI_API_KEY": "retired-key"}\n', encoding="utf-8")
            with mock.patch.object(
                _shared, "local_proxy_endpoint", return_value=("http://127.0.0.1:19999/v1", "sk-first")
            ):
                domain = CodexSettingsDomain(runtime, codex_home=home)
                self.assertFalse(domain.snapshot()["standalone_search"])
                domain.dispatch("use_local_api", {"model": "default-chat"})

            snapshot = domain.snapshot()
            self.assertTrue(snapshot["standalone_search"])
            # The executor inherits ``cached``, which registers it with live
            # web access off; the opt-in and the mode are one decision.
            self.assertEqual("live", snapshot["structured"]["web_search"])

    def test_a_restart_heals_a_client_adopted_before_the_search_opt_in(self) -> None:
        """A missing opt-in is repaired; an explicit off is left alone.

        ``follow_local_api_endpoint`` runs on every proxy restart.  A client
        adopted by a build that did not write the opt-in has to be healed, or
        it keeps running with no web tool for as long as the file exists.  An
        operator's own ``false`` (``codex_search_set``) and Codex's own
        ``web_search = "disabled"`` are decisions, not absences, and reviving
        either would be the router overriding the user on every start.
        """

        def config_text(*, opt_in: str, mode: str = "") -> str:
            return (
                'model = "default-chat"\n'
                'model_provider = "relay"\n'
                f'{mode}'
                '\n'
                '[model_providers.relay]\n'
                'name = "relay"\n'
                'base_url = "http://127.0.0.1:21000/v1"\n'
                'wire_api = "responses"\n'
                'requires_openai_auth = true\n'
                f'{opt_in}'
            )

        with tempfile.TemporaryDirectory() as directory, \
                mock.patch("young_router.core.domains.codex._ensure_browser_plugins"):
            from young_router.core.domains import _shared

            root = Path(directory)
            runtime = root / "config.yaml"
            runtime.write_text(textwrap.dedent(PROVIDER_CONFIG).lstrip(), encoding="utf-8")

            def open_domain(name: str, text: str):
                home = root / name
                home.mkdir()
                (home / "config.toml").write_text(text, encoding="utf-8")
                (home / "auth.json").write_text('{"OPENAI_API_KEY": "sk-first"}\n', encoding="utf-8")
                return CodexSettingsDomain(runtime, codex_home=home)

            with mock.patch.object(
                _shared, "local_proxy_endpoint", return_value=("http://127.0.0.1:21000/v1", "sk-first")
            ):
                healed = open_domain("missing", config_text(opt_in=""))
                self.assertFalse(healed.snapshot()["standalone_search"])
                self.assertTrue(healed.follow_local_api_endpoint())
                self.assertTrue(healed.snapshot()["standalone_search"])
                # The reconcile is idempotent: a second start writes nothing.
                self.assertFalse(healed.follow_local_api_endpoint())

                kept_off = open_domain(
                    "explicit-off", config_text(opt_in="supports_standalone_web_search = false\n")
                )
                self.assertFalse(kept_off.follow_local_api_endpoint())
                self.assertFalse(kept_off.snapshot()["standalone_search"])

                disabled = open_domain(
                    "mode-disabled", config_text(opt_in="", mode='web_search = "disabled"\n')
                )
                self.assertFalse(disabled.follow_local_api_endpoint())
                self.assertFalse(disabled.snapshot()["standalone_search"])

    @mock.patch("young_router.core.codex_config.local_exposed_models", return_value=([], False))
    def test_direct_api_switch_leaves_the_managed_proxy_provider(self, _live_models) -> None:
        """A client leaving the proxy takes the proxy's own settings with it.

        The managed model list and the standalone search opt-in are both
        written into the client's document and both name this app: the list
        holds public model names only the proxy serves, and the opt-in aims
        Codex at ``{base_url}/alpha/search``, which only a gateway this app
        fronts answers.  Left behind, the first would list models the direct
        route cannot resolve and the second would aim the client at an endpoint
        the provider does not serve -- and the pane's disabled switches beside
        "use this app's API" would keep reading them as on.
        """

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runtime = root / "config.yaml"
            runtime.write_text(textwrap.dedent(PROVIDER_CONFIG).lstrip(), encoding="utf-8")
            home = root / "codex"
            home.mkdir()
            catalog_path = home / "model-catalog.json"
            # Codex refuses a configuration whose catalog names a missing file,
            # so the domain drops such a pointer while loading the document: a
            # usable file is what lets this test start from "the list is on".
            catalog_path.write_text('{"models": [{"slug": "default-chat"}]}', encoding="utf-8")
            (home / "config.toml").write_text(
                'model = "default-chat"\n'
                f'model_catalog_json = "{catalog_path}"\n'
                'web_search = "live"\n'
                'model_provider = "newapi"\n'
                '\n'
                '[model_providers.newapi]\n'
                'name = "newapi"\n'
                'base_url = "http://127.0.0.1:12390/v1"\n'
                'wire_api = "responses"\n'
                'requires_openai_auth = true\n'
                'supports_standalone_web_search = true\n',
                encoding="utf-8",
            )
            (home / "auth.json").write_text('{"OPENAI_API_KEY": "sk-young-router"}\n', encoding="utf-8")
            domain = CodexSettingsDomain(runtime, codex_home=home)
            self.assertTrue(domain.snapshot()["model_catalog"]["enabled"])
            self.assertTrue(domain.snapshot()["standalone_search"])

            left = domain.dispatch("use_direct_api", {
                "base_url": "https://other.example.test/v1", "model": "direct-chat", "api_key": "fixture-direct",
            })
            domain.apply()

            documents = domain.export(include_sensitive=True)
            self.assertNotIn("model_catalog_json", documents["config_text"])
            self.assertIn("supports_standalone_web_search = true", documents["config_text"])
            self.assertFalse(left["model_catalog"]["enabled"])
            self.assertFalse(domain.snapshot()["standalone_search"])

            # Switching back restores the proxy while retaining direct settings.
            domain.dispatch("use_local_api", {})
            domain.apply()
            self.assertTrue(domain.snapshot()["uses_local_api"])
            self.assertIn(
                "supports_standalone_web_search = true",
                domain.export(include_sensitive=True)["config_text"],
            )

    def test_a_rejected_patch_leaves_the_projection_it_was_staged_against(self) -> None:
        """A refused structured edit reports instead of emptying the draft.

        ``sync_editor`` treats a rejected edit as non-fatal so the raw text
        panes can keep a user's work on screen, and it answers with an empty
        projection beside the unchanged text.  For an action that already
        decided what to write that answer became the draft's state: the next
        action then read no provider row at all, and reported the proxy's model
        catalog as off while it was still the client's list.
        """

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runtime = root / "config.yaml"
            runtime.write_text(textwrap.dedent(PROVIDER_CONFIG).lstrip(), encoding="utf-8")
            home = root / "codex"
            home.mkdir()
            (home / "config.toml").write_text(
                'model = "default-chat"\n'
                'model_provider = "newapi"\n'
                '\n'
                '[model_providers.newapi]\n'
                'name = "newapi"\n'
                'base_url = "http://127.0.0.1:12390/v1"\n'
                'wire_api = "responses"\n'
                'requires_openai_auth = true\n',
                encoding="utf-8",
            )
            (home / "auth.json").write_text('{}\n', encoding="utf-8")
            domain = CodexSettingsDomain(runtime, codex_home=home)

            with self.assertRaises(DomainError) as raised:
                domain.dispatch(
                    "patch",
                    {"providers": [{"id": "newapi", "name": "newapi", "wire_api": "chat"}]},
                )
            self.assertIn("wire_api", str(raised.exception))
            structured = domain.snapshot()["structured"] or {}
            self.assertEqual("newapi", structured.get("model_provider"))
            self.assertEqual(["newapi"], [row.get("id") for row in structured.get("providers") or []])

    def test_staged_edits_preserve_existing_codex_file_presence(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runtime = root / "config.yaml"
            runtime.write_text(textwrap.dedent(PROVIDER_CONFIG).lstrip(), encoding="utf-8")
            home = root / "codex"
            home.mkdir()
            (home / "config.toml").write_text('model = "default-chat"\n', encoding="utf-8")
            (home / "auth.json").write_text("{}\n", encoding="utf-8")
            domain = CodexSettingsDomain(runtime, codex_home=home)

            initial = domain.snapshot()
            self.assertTrue(initial["config_exists"])
            self.assertTrue(initial["auth_file_exists"])

            structured = domain.dispatch("patch", {"model_reasoning_effort": "high"})
            self.assertTrue(structured["config_exists"])
            self.assertTrue(structured["auth_file_exists"])

            raw = domain.dispatch("set_raw", {"document": "config", "text": 'model = "edited"\n'})
            self.assertTrue(raw["config_exists"])
            self.assertTrue(raw["auth_file_exists"])

    @mock.patch("young_router.core.codex_config.local_exposed_models", return_value=(["default-chat"], True))
    def test_live_catalog_refresh_does_not_make_a_noop_editor_stage_dirty(self, _live_models) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runtime = root / "config.yaml"
            runtime.write_text(textwrap.dedent(PROVIDER_CONFIG).lstrip(), encoding="utf-8")
            home = root / "codex"
            home.mkdir()
            catalog_path = home / "model-catalog.json"
            (home / "config.toml").write_text(
                f'model = "default-chat"\nmodel_catalog_json = "{catalog_path}"\n',
                encoding="utf-8",
            )
            (home / "auth.json").write_text("{}\n", encoding="utf-8")
            codex = CodexSettingsDomain(runtime, codex_home=home)
            core = CoreStore(domains=[codex])

            text = core.editor_document("codex", "config")["text"]
            core.snapshot()
            core.stage_editor_text(
                "codex",
                "config",
                text,
                revision=core.revision,
                expected_text_digest=CoreStore._editor_text_digest(text),
            )

            self.assertFalse(core.snapshot()["drafts"]["codex"]["dirty"])

    def test_missing_codex_file_remains_missing_until_apply_creates_it(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runtime = root / "config.yaml"
            runtime.write_text(textwrap.dedent(PROVIDER_CONFIG).lstrip(), encoding="utf-8")
            home = root / "codex"
            domain = CodexSettingsDomain(runtime, codex_home=home)

            staged = domain.dispatch("set_raw", {"document": "config", "text": 'model = "draft"\n'})
            self.assertFalse(staged["config_exists"])
            self.assertFalse(staged["auth_file_exists"])

            applied = domain.apply()
            self.assertTrue(applied["config_exists"])
            self.assertTrue(applied["auth_file_exists"])

    @mock.patch("young_router.core.domains.codex._ensure_browser_plugins", return_value=[])
    @mock.patch("young_router.core.domains.codex._installed_surface_plugins")
    def test_surface_sync_follows_each_explicit_codex_feature(
        self,
        installed_surfaces: mock.Mock,
        _ensure_plugins: mock.Mock,
    ) -> None:
        installed_surfaces.return_value = (
            {
                "browser_use": "browser@openai-bundled",
                "computer_use": "computer-use@openai-bundled",
                "future_use": "future@openai-bundled",
            },
            "unified-computer-use@openai-bundled",
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runtime = root / "config.yaml"
            runtime.write_text(textwrap.dedent(PROVIDER_CONFIG).lstrip(), encoding="utf-8")
            home = root / "codex"
            home.mkdir()
            (home / "config.toml").write_text(
                "[features]\n"
                "js_repl = false\n"
                "browser_use = true\n"
                "computer_use = false\n"
                "future_use = false\n\n"
                "[plugins.\"browser@openai-bundled\"]\nenabled = false\n\n"
                "[plugins.\"computer-use@openai-bundled\"]\nenabled = true\n\n"
                "[plugins.\"future@openai-bundled\"]\nenabled = true\n\n"
                "[plugins.\"unified-computer-use@openai-bundled\"]\nenabled = true\n\n"
                "[mcp_servers.computer-use]\nenabled = true\ncommand = \"old-client\"\n",
                encoding="utf-8",
            )
            (home / "auth.json").write_text("{}\n", encoding="utf-8")
            domain = CodexSettingsDomain(runtime, codex_home=home)

            snapshot = domain.dispatch("use_local_api", {"model": "default-chat"})
            features = snapshot["structured"]["features"]
            self.assertTrue(features["browser_use"])
            self.assertFalse(features["computer_use"])
            self.assertFalse(features["future_use"])
            self.assertFalse(features["js_repl"])
            plugins = {item["id"]: item["enabled"] for item in snapshot["structured"]["plugins"]}
            self.assertTrue(plugins["browser@openai-bundled"])
            self.assertFalse(plugins["computer-use@openai-bundled"])
            self.assertFalse(plugins["future@openai-bundled"])
            self.assertNotIn("unified-computer-use@openai-bundled", plugins)
            self.assertNotIn("computer-use", snapshot["structured"]["mcp_servers"] or [])
            self.assertEqual(
                ["browser@openai-bundled"],
                _ensure_plugins.call_args.args[2],
            )

    @mock.patch("young_router.core.domains.codex._ensure_browser_plugins", return_value=[])
    @mock.patch("young_router.core.domains.codex._installed_surface_plugins")
    def test_new_desktop_feature_keeps_an_unset_choice_unset(
        self,
        installed_surfaces: mock.Mock,
        _ensure_plugins: mock.Mock,
    ) -> None:
        installed_surfaces.return_value = (
            {"future_use": "future@openai-bundled"},
            "future-runtime@openai-bundled",
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runtime = root / "config.yaml"
            runtime.write_text(textwrap.dedent(PROVIDER_CONFIG).lstrip(), encoding="utf-8")
            home = root / "codex"
            home.mkdir()
            (home / "config.toml").write_text(
                "[features]\njs_repl = false\n",
                encoding="utf-8",
            )
            (home / "auth.json").write_text("{}\n", encoding="utf-8")
            with mock.patch(
                "young_router.core.codex_config._installed_surface_feature_keys",
                return_value=("future_use",),
            ):
                domain = CodexSettingsDomain(runtime, codex_home=home)
                snapshot = domain.dispatch("use_local_api", {"model": "default-chat"})
            self.assertIsNone(snapshot["structured"]["features"].get("future_use"))
            self.assertFalse(snapshot["structured"]["features"]["js_repl"])
            plugins = {item["id"]: item["enabled"] for item in snapshot["structured"]["plugins"]}
            self.assertNotIn("future@openai-bundled", plugins)
            self.assertNotIn("future-runtime@openai-bundled", plugins)
            _ensure_plugins.assert_not_called()

    @mock.patch("young_router.core.domains.codex._ensure_browser_plugins", return_value=[])
    @mock.patch("young_router.core.domains.codex._installed_surface_plugins")
    def test_new_desktop_switch_writes_and_syncs_its_discovered_plugin(
        self,
        installed_surfaces: mock.Mock,
        _ensure_plugins: mock.Mock,
    ) -> None:
        installed_surfaces.return_value = (
            {"future_use": "future@openai-bundled"},
            "future-runtime@openai-bundled",
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runtime = root / "config.yaml"
            runtime.write_text(textwrap.dedent(PROVIDER_CONFIG).lstrip(), encoding="utf-8")
            home = root / "codex"
            home.mkdir()
            (home / "config.toml").write_text(
                "[features]\njs_repl = false\n",
                encoding="utf-8",
            )
            (home / "auth.json").write_text("{}\n", encoding="utf-8")
            domain = CodexSettingsDomain(runtime, codex_home=home)

            snapshot = domain.dispatch(
                "codex_feature_set",
                {"feature": "future_use", "enabled": True},
            )
            self.assertTrue(snapshot["structured"]["features"]["future_use"])
            self.assertFalse(snapshot["structured"]["features"]["js_repl"])
            plugins = {item["id"]: item["enabled"] for item in snapshot["structured"]["plugins"]}
            self.assertTrue(plugins["future@openai-bundled"])
            self.assertTrue(plugins["future-runtime@openai-bundled"])
            self.assertEqual(
                ["future-runtime@openai-bundled", "future@openai-bundled"],
                _ensure_plugins.call_args.args[2],
            )

    def test_search_switch_writes_the_provider_standalone_opt_in(self) -> None:
        """Codex only registers its own search executor from the provider row.

        The Responses Lite lane these routes inherit never declares the hosted
        ``web_search`` tool, so the switch has to reach the provider row and the
        live search mode; a top-level flag alone would ship a tool that cannot
        use the web.
        """

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runtime = root / "config.yaml"
            runtime.write_text(textwrap.dedent(PROVIDER_CONFIG).lstrip(), encoding="utf-8")
            home = root / "codex"
            home.mkdir()
            (home / "config.toml").write_text(
                textwrap.dedent(
                    """
                    model = "default-chat"
                    model_provider = "newapi"

                    [model_providers.newapi]
                    name = "newapi"
                    base_url = "http://127.0.0.1:4999/v1"
                    wire_api = "responses"
                    requires_openai_auth = true
                    """
                ).lstrip(),
                encoding="utf-8",
            )
            (home / "auth.json").write_text("{}\n", encoding="utf-8")
            domain = CodexSettingsDomain(runtime, codex_home=home)
            self.assertFalse(domain.snapshot()["standalone_search"])

            enabled = domain.dispatch("codex_search_set", {"enabled": True})
            self.assertTrue(enabled["standalone_search"])
            row = next(
                item
                for item in enabled["structured"]["providers"]
                if item["id"] == "newapi"
            )
            self.assertIs(True, row["supports_standalone_web_search"])
            self.assertEqual("live", enabled["structured"]["web_search"])

            disabled = domain.dispatch("codex_search_set", {"enabled": False})
            self.assertFalse(disabled["standalone_search"])
            row = next(
                item
                for item in disabled["structured"]["providers"]
                if item["id"] == "newapi"
            )
            self.assertIs(False, row["supports_standalone_web_search"])
            self.assertIsNone(disabled["structured"]["web_search"])

    @mock.patch("young_router.core.domains.codex._ensure_browser_plugins", return_value=[])
    @mock.patch("young_router.core.domains.codex._installed_surface_plugins")
    def test_surface_sync_leaves_unrelated_discovered_switches_unset(
        self,
        installed_surfaces: mock.Mock,
        _ensure_plugins: mock.Mock,
    ) -> None:
        installed_surfaces.return_value = (
            {
                "browser_use": "browser@openai-bundled",
                "future_use": "future@openai-bundled",
            },
            "unified-computer-use@openai-bundled",
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runtime = root / "config.yaml"
            runtime.write_text(textwrap.dedent(PROVIDER_CONFIG).lstrip(), encoding="utf-8")
            home = root / "codex"
            home.mkdir()
            (home / "config.toml").write_text(
                "[features]\n"
                "browser_use = true\n\n"
                "[plugins.\"browser@openai-bundled\"]\nenabled = false\n\n"
                "[plugins.\"future@openai-bundled\"]\nenabled = false\n",
                encoding="utf-8",
            )
            (home / "auth.json").write_text("{}\n", encoding="utf-8")
            domain = CodexSettingsDomain(runtime, codex_home=home)

            snapshot = domain.dispatch("use_local_api", {"model": "default-chat"})
            features = snapshot["structured"]["features"]
            self.assertTrue(features["browser_use"])
            self.assertIsNone(features.get("future_use"))
            plugins = {item["id"]: item["enabled"] for item in snapshot["structured"]["plugins"]}
            self.assertTrue(plugins["browser@openai-bundled"])
            self.assertNotIn("future@openai-bundled", plugins)
            self.assertEqual(
                {
                    "browser@openai-bundled",
                    "unified-computer-use@openai-bundled",
                },
                set(_ensure_plugins.call_args.args[2]),
            )

    @mock.patch("young_router.core.domains.codex._installed_surface_plugins")
    def test_surface_sync_refuses_an_unknown_switch(
        self,
        installed_surfaces: mock.Mock,
    ) -> None:
        installed_surfaces.return_value = ({}, None)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runtime = root / "config.yaml"
            runtime.write_text(textwrap.dedent(PROVIDER_CONFIG).lstrip(), encoding="utf-8")
            home = root / "codex"
            home.mkdir()
            (home / "config.toml").write_text("[features]\n", encoding="utf-8")
            (home / "auth.json").write_text("{}\n", encoding="utf-8")
            domain = CodexSettingsDomain(runtime, codex_home=home)

            with self.assertRaisesRegex(DomainError, "did not declare"):
                domain.dispatch(
                    "codex_feature_set",
                    {"feature": "future_use", "enabled": True},
                )

    @mock.patch("young_router.core.codex_config.local_exposed_models", return_value=(['default-chat'], True))
    def test_menu_catalog_toggle_preserves_staged_codex_edits_and_tracks_public_models(self, _live_models) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runtime = root / "config.yaml"
            runtime.write_text(textwrap.dedent(PROVIDER_CONFIG).lstrip(), encoding="utf-8")
            home = root / "codex"
            home.mkdir()
            (home / "config.toml").write_text('model = "default-chat"\npersonality = "pragmatic"\n', encoding="utf-8")
            (home / "auth.json").write_text("{}\n", encoding="utf-8")
            providers = ProvidersModelsDomain(runtime)
            codex = CodexSettingsDomain(runtime, codex_home=home)
            core = CoreStore(domains=[providers, codex])

            staged = core.dispatch(
                {"domain": "codex", "type": "patch", "payload": {"model_reasoning_effort": "high"}},
                expected_revision=core.revision,
            )
            toggled = core.dispatch(
                {"domain": "codex", "type": "codex.model_catalog.set", "payload": {"enabled": True}},
                expected_revision=staged["revision"],
            )

            applied_text = (home / "config.toml").read_text(encoding="utf-8")
            self.assertIn("model_catalog_json", applied_text)
            self.assertNotIn("model_reasoning_effort", applied_text)
            snapshot = core.snapshot()
            self.assertEqual(toggled["revision"], snapshot["revision"])
            self.assertTrue(snapshot["drafts"]["codex"]["dirty"])
            self.assertTrue(snapshot["domains"]["codex"]["model_catalog"]["enabled"])
            catalog = json.loads((home / "model-catalog.json").read_text(encoding="utf-8"))
            self.assertEqual(["default-chat"], [model["slug"] for model in catalog["models"]])

            disabled = core.dispatch(
                {"domain": "codex", "type": "codex.model_catalog.set", "payload": {"enabled": False}},
                expected_revision=snapshot["revision"],
            )
            disabled_catalog = core.snapshot()["domains"]["codex"]["model_catalog"]
            self.assertEqual(disabled["revision"], core.snapshot()["revision"])
            self.assertFalse(disabled_catalog["enabled"])
            self.assertEqual([], disabled_catalog["public_models"])

    @mock.patch(
        "young_router.core.codex_config.local_exposed_models",
        return_value=(['default-chat', 'second-chat', 'third-chat'], True),
    )
    def test_model_catalog_uses_every_litellm_exposed_model(self, _live_models) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runtime = root / "config.yaml"
            runtime_text = textwrap.dedent(PROVIDER_CONFIG).lstrip()
            model_list_suffix = (
                "  - model_name: second-chat\n"
                "    litellm_params:\n"
                "      model: openai/second-chat\n"
                "      api_base: \"https://example.test/v1\"\n"
                "      api_key: \"replace-me-secret\"\n"
                "    model_info:\n"
                "      id: \"00000072\"\n"
                "      provider: primary\n"
                "      upstream_url_surface: openai/responses\n"
                "  - model_name: third-chat\n"
                "    litellm_params:\n"
                "      model: openai/third-chat\n"
                "      api_base: \"https://example.test/v1\"\n"
                "      api_key: \"replace-me-secret\"\n"
                "    model_info:\n"
                "      id: \"00000073\"\n"
                "      provider: primary\n"
                "      upstream_url_surface: openai/responses\n"
            )
            runtime_text = runtime_text.replace(
                "litellm_settings:\n",
                model_list_suffix + "litellm_settings:\n",
                1,
            )
            runtime.write_text(runtime_text, encoding="utf-8")
            home = root / "codex"
            home.mkdir()
            (home / "config.toml").write_text('model = "default-chat"\n', encoding="utf-8")
            (home / "auth.json").write_text("{}\n", encoding="utf-8")
            codex = CodexSettingsDomain(runtime, codex_home=home)
            core = CoreStore(domains=[codex])

            before = core.snapshot()["domains"]["codex"]["model_catalog"]
            self.assertEqual([], before["public_models"])

            enabled = core.dispatch(
                {"domain": "codex", "type": "codex.model_catalog.set", "payload": {"enabled": True}},
                expected_revision=core.revision,
            )
            # The switch answers through the dispatch envelope's own
            # ``action_summary``: the IPC contract has no top-level result
            # field, so the catalog projection is read there.
            self.assertEqual(
                ["default-chat", "second-chat", "third-chat"],
                enabled["action_summary"]["model_catalog"]["public_models"],
            )
            catalog = json.loads((home / "model-catalog.json").read_text(encoding="utf-8"))
            self.assertEqual(
                ["default-chat", "second-chat", "third-chat"],
                [model["slug"] for model in catalog["models"]],
            )

    def test_enabled_catalog_keeps_last_verified_models_when_young_router_is_unavailable(self) -> None:
        endpoint = {"result": (["default-chat"], True)}

        def exposed_models(_api_key: str, _config_path=None):
            return endpoint["result"]

        with tempfile.TemporaryDirectory() as directory, mock.patch(
            "young_router.core.codex_config.local_exposed_models",
            side_effect=exposed_models,
        ):
            root = Path(directory)
            runtime = root / "config.yaml"
            runtime.write_text(textwrap.dedent(PROVIDER_CONFIG).lstrip(), encoding="utf-8")
            home = root / "codex"
            home.mkdir()
            (home / "config.toml").write_text('model = "default-chat"\n', encoding="utf-8")
            (home / "auth.json").write_text("{}\n", encoding="utf-8")
            codex = CodexSettingsDomain(runtime, codex_home=home)
            core = CoreStore(domains=[codex])

            core.dispatch(
                {"domain": "codex", "type": "codex.model_catalog.set", "payload": {"enabled": True}},
                expected_revision=core.revision,
            )

            endpoint["result"] = ([], False)
            codex._catalog_source_checked_at = 0.0
            snapshot = core.snapshot()["domains"]["codex"]["model_catalog"]

            self.assertEqual(["default-chat"], snapshot["public_models"])
            catalog = json.loads((home / "model-catalog.json").read_text(encoding="utf-8"))
            self.assertEqual(["default-chat"], [model["slug"] for model in catalog["models"]])

    def test_enabled_catalog_keeps_the_last_usable_file_when_the_live_view_empties(self) -> None:
        """An empty live view must never become the catalog Codex loads.

        ``/v1/models`` answers 200 with no model while the proxy is still
        loading its routes and for part of a worker reload.  Writing that view
        left the client with a catalog it refuses outright — "must contain at
        least one model" — so the last usable file stands until a real model
        set is observed.
        """

        endpoint = {"result": (["default-chat"], True)}

        def exposed_models(_api_key: str, _config_path=None):
            return endpoint["result"]

        with tempfile.TemporaryDirectory() as directory, mock.patch(
            "young_router.core.codex_config.local_exposed_models",
            side_effect=exposed_models,
        ):
            root = Path(directory)
            runtime = root / "config.yaml"
            runtime.write_text(textwrap.dedent(PROVIDER_CONFIG).lstrip(), encoding="utf-8")
            home = root / "codex"
            home.mkdir()
            (home / "config.toml").write_text('model = "default-chat"\n', encoding="utf-8")
            (home / "auth.json").write_text("{}\n", encoding="utf-8")
            codex = CodexSettingsDomain(runtime, codex_home=home)
            core = CoreStore(domains=[codex])

            core.dispatch(
                {"domain": "codex", "type": "codex.model_catalog.set", "payload": {"enabled": True}},
                expected_revision=core.revision,
            )
            catalog_path = home / "model-catalog.json"
            before = catalog_path.read_text(encoding="utf-8")

            endpoint["result"] = ([], True)
            for _ in range(2):
                core.refresh_client_model_lists(include_claude=False)

            # The file Codex loads is unchanged, so the client still starts with
            # a usable model list of its own.
            self.assertEqual(before, catalog_path.read_text(encoding="utf-8"))
            catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
            self.assertEqual(["default-chat"], [model["slug"] for model in catalog["models"]])

            # A real model set is adopted as soon as the surface reports one.
            runtime.write_text(
                textwrap.dedent(PROVIDER_CONFIG).lstrip().replace(
                    "litellm_settings:",
                    "  - model_name: extra-chat\n"
                    "    litellm_params:\n"
                    "      model: openai/extra-chat\n"
                    '      api_base: "https://example.test/v1"\n'
                    '      api_key: "replace-me-secret"\n'
                    "    model_info:\n"
                    '      id: "00000072"\n'
                    "      provider: primary\n"
                    "      upstream_url_surface: openai/responses\n"
                    "litellm_settings:",
                ).replace(
                    "public_model_groups: [default-chat]",
                    "public_model_groups: [default-chat, extra-chat]",
                ),
                encoding="utf-8",
            )
            endpoint["result"] = (["default-chat", "extra-chat"], True)
            for _ in range(3):
                core.refresh_client_model_lists(include_claude=False)
            catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
            self.assertEqual(
                ["default-chat", "extra-chat"],
                [model["slug"] for model in catalog["models"]],
            )

    @mock.patch("young_router.core.codex_config.local_exposed_models", return_value=(["default-chat"], True))
    def test_catalog_metadata_repair_keeps_the_catalog_current(self, _live_models) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runtime = root / "config.yaml"
            runtime.write_text(textwrap.dedent(PROVIDER_CONFIG).lstrip(), encoding="utf-8")
            home = root / "codex"
            home.mkdir()
            (home / "config.toml").write_text('model = "default-chat"\n', encoding="utf-8")
            (home / "auth.json").write_text("{}\n", encoding="utf-8")
            codex = CodexSettingsDomain(runtime, codex_home=home)
            core = CoreStore(domains=[codex])

            enabled = core.dispatch(
                {"domain": "codex", "type": "codex.model_catalog.set", "payload": {"enabled": True}},
                expected_revision=core.revision,
            )
            catalog_path = home / "model-catalog.json"
            catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
            catalog["models"][0]["description"] = "stale metadata"
            catalog_path.write_text(json.dumps(catalog), encoding="utf-8")

            core.refresh_client_model_lists(include_claude=False)
            snapshot = core.snapshot()["domains"]["codex"]["model_catalog"]

            self.assertEqual(["default-chat"], snapshot["public_models"])
            self.assertTrue(catalog_is_current(catalog_path, ["default-chat"], registry=codex._context_registry))

    @mock.patch("young_router.core.codex_config.local_exposed_models", return_value=(["default-chat"], True))
    def test_missing_catalog_is_rebuilt(self, _live_models) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runtime = root / "config.yaml"
            runtime.write_text(textwrap.dedent(PROVIDER_CONFIG).lstrip(), encoding="utf-8")
            home = root / "codex"
            home.mkdir()
            (home / "config.toml").write_text('model = "default-chat"\n', encoding="utf-8")
            (home / "auth.json").write_text("{}\n", encoding="utf-8")
            codex = CodexSettingsDomain(runtime, codex_home=home)
            core = CoreStore(domains=[codex])

            enabled = core.dispatch(
                {"domain": "codex", "type": "codex.model_catalog.set", "payload": {"enabled": True}},
                expected_revision=core.revision,
            )
            catalog_path = home / "model-catalog.json"
            catalog_path.unlink()

            core.refresh_client_model_lists(include_claude=False)
            snapshot = core.snapshot()["domains"]["codex"]["model_catalog"]

            self.assertTrue(catalog_is_current(catalog_path, ["default-chat"], registry=codex._context_registry))

    def test_the_catalog_is_alphabetical_whatever_model_is_active(self) -> None:
        # The picker lists the catalog by ``priority`` ascending, so that number
        # is the row's place in an alphabetical list -- switching the active
        # model re-orders nothing, because no model holds a special place.
        with tempfile.TemporaryDirectory() as directory, mock.patch(
            "young_router.core.codex_config.local_exposed_models",
            return_value=(["model-a", "model-b"], True),
        ), mock.patch(
            "young_router.core.model_catalog.load_native_catalog",
            return_value=[],
        ):
            root = Path(directory)
            runtime = root / "config.yaml"
            runtime.write_text(
                textwrap.dedent(
                    """
                    providers:
                      primary:
                        api_base: "https://example.test/v1"
                        api_keys:
                          - name: default
                            value: "replace-me-secret"
                    model_list:
                      - model_name: model-a
                        litellm_params:
                          model: openai/model-a
                          api_base: "https://example.test/v1"
                          api_key: "replace-me-secret"
                      - model_name: model-b
                        litellm_params:
                          model: openai/model-b
                          api_base: "https://example.test/v1"
                          api_key: "replace-me-secret"
                    litellm_settings:
                      public_model_groups: [model-a, model-b]
                    general_settings:
                      master_key: sk-synthetic-master
                    """
                ).lstrip(),
                encoding="utf-8",
            )
            home = root / "codex"
            home.mkdir()
            (home / "config.toml").write_text('model = "model-a"\n', encoding="utf-8")
            (home / "auth.json").write_text("{}\n", encoding="utf-8")
            codex = CodexSettingsDomain(runtime, codex_home=home)
            core = CoreStore(domains=[codex])

            enabled = core.dispatch(
                {"domain": "codex", "type": "codex.model_catalog.set", "payload": {"enabled": True}},
                expected_revision=core.revision,
            )
            staged = core.dispatch(
                {"domain": "codex", "type": "patch", "payload": {"model": "model-b"}},
                expected_revision=enabled["revision"],
            )
            core.apply("codex", revision=staged["revision"])

            snapshot = core.snapshot()["domains"]["codex"]["model_catalog"]
            catalog = json.loads((home / "model-catalog.json").read_text(encoding="utf-8"))

            self.assertEqual(["model-a", "model-b"], snapshot["public_models"])
            self.assertEqual(["model-a", "model-b"], [model["slug"] for model in catalog["models"]])

    def test_provider_apply_updates_enabled_catalog(self) -> None:
        live_models = {"names": ["default-chat"]}

        def exposed_models(_api_key: str, _config_path=None) -> tuple[list[str], bool]:
            return list(live_models["names"]), True

        with tempfile.TemporaryDirectory() as directory, mock.patch(
            "young_router.core.codex_config.local_exposed_models",
            side_effect=exposed_models,
        ), mock.patch(
            "young_router.core.model_catalog.load_native_catalog",
            return_value=[],
        ):
            root = Path(directory)
            runtime = root / "config.yaml"
            runtime.write_text(textwrap.dedent(PROVIDER_CONFIG).lstrip(), encoding="utf-8")
            home = root / "codex"
            home.mkdir()
            (home / "config.toml").write_text('model = "default-chat"\n', encoding="utf-8")
            (home / "auth.json").write_text("{}\n", encoding="utf-8")
            providers = ProvidersModelsDomain(runtime)
            codex = CodexSettingsDomain(runtime, codex_home=home)
            core = CoreStore(domains=[providers, codex])

            enabled = core.dispatch(
                {"domain": "codex", "type": "codex.model_catalog.set", "payload": {"enabled": True}},
                expected_revision=core.revision,
            )
            upstream_only = core.dispatch(
                {
                    "domain": "providers_models",
                    "type": "model.patch",
                    "payload": {
                        "provider_id": "primary",
                        "model_id": "00000071",
                        "changes": {"upstream_model": "openai/fast-chat"},
                    },
                },
                expected_revision=enabled["revision"],
            )
            upstream_applied = core.apply("providers_models", revision=upstream_only["revision"])
            unchanged_public_name = core.snapshot()["domains"]["codex"]["model_catalog"]
            self.assertEqual(["default-chat"], unchanged_public_name["public_models"])
            changed = core.dispatch(
                {
                    "domain": "providers_models",
                    "type": "model.patch",
                    "payload": {
                        "provider_id": "primary",
                        "model_id": "00000071",
                        "changes": {"name": "deepseek-v4-flash"},
                    },
                },
                expected_revision=upstream_applied["revision"],
            )
            # The reloaded proxy exposes the renamed public model.
            live_models["names"] = ["deepseek-v4-flash"]
            providers_applied = core.apply("providers_models", revision=changed["revision"])

            # The first post-apply observation is not stable yet: the catalog
            # still carries the previously written name.
            core.refresh_client_model_lists(include_claude=False)
            catalog = json.loads((home / "model-catalog.json").read_text(encoding="utf-8"))
            self.assertEqual(["default-chat"], [model["slug"] for model in catalog["models"]])

            # A second fresh observation completes the repair.
            core.refresh_client_model_lists(include_claude=False)
            repaired = core.snapshot()["domains"]["codex"]["model_catalog"]
            self.assertEqual(["deepseek-v4-flash"], repaired["public_models"])
            catalog = json.loads((home / "model-catalog.json").read_text(encoding="utf-8"))
            self.assertEqual(["deepseek-v4-flash"], [model["slug"] for model in catalog["models"]])

            selected = core.dispatch(
                {
                    "domain": "codex",
                    "type": "patch",
                    "payload": {"model": "missing-model"},
                },
                expected_revision=core.revision,
            )
            core.apply("codex", revision=selected["revision"])

            snapshot = core.snapshot()
            catalog_state = snapshot["domains"]["codex"]["model_catalog"]
            # A Codex selection alone cannot add a model that LiteLLM's live
            # /v1/models endpoint does not expose.
            self.assertEqual(["deepseek-v4-flash"], catalog_state["public_models"])
            catalog = json.loads((home / "model-catalog.json").read_text(encoding="utf-8"))
            self.assertEqual(["deepseek-v4-flash"], [model["slug"] for model in catalog["models"]])

    def test_sync_and_apply_preserve_unknown_toml_and_auth_fields(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runtime = root / "config.yaml"
            runtime.write_text(textwrap.dedent(PROVIDER_CONFIG).lstrip(), encoding="utf-8")
            home = root / "codex"
            home.mkdir()
            config = home / "config.toml"
            auth = home / "auth.json"
            config.write_text('model = "default-chat"\npersonality = "pragmatic"\n\n[future]\nkeep = true\n', encoding="utf-8")
            auth.write_text(json.dumps({"OPENAI_API_KEY": "replace-me-secret", "future": {"keep": True}}) + "\n", encoding="utf-8")
            domain = CodexSettingsDomain(runtime, codex_home=home)

            self.assertNotIn("replace-me-secret", json.dumps(domain.snapshot()))
            domain.dispatch("patch", {"model_reasoning_effort": "high"})
            domain.apply()

            self.assertIn('[future]', config.read_text(encoding="utf-8"))
            self.assertIn('model_reasoning_effort = "high"', config.read_text(encoding="utf-8"))
            self.assertEqual({"keep": True}, json.loads(auth.read_text(encoding="utf-8"))["future"])
            self.assertEqual(0o600, stat.S_IMODE(config.stat().st_mode))
            self.assertEqual(0o600, stat.S_IMODE(auth.stat().st_mode))

    def test_raw_editor_document_action_updates_only_the_selected_document(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runtime = root / "config.yaml"
            runtime.write_text(textwrap.dedent(PROVIDER_CONFIG).lstrip(), encoding="utf-8")
            home = root / "codex"
            home.mkdir()
            (home / "auth.json").write_text('{"future": true}\n', encoding="utf-8")
            domain = CodexSettingsDomain(runtime, codex_home=home)

            domain.dispatch("set_raw", {"document": "config", "text": 'personality = "pragmatic"\n'})
            exported = domain.export(include_sensitive=True)

            self.assertEqual('{"future": true}\n', exported["auth_text"])
            self.assertEqual('personality = "pragmatic"\n', exported["config_text"])


class RuntimeSettingsDomainTests(unittest.TestCase):
    def test_optional_runtime_numbers_allow_empty_inherit_and_enforce_bounds(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            domain = RuntimeSettingsDomain(Path(directory) / "runtime-settings.env")
            key = "YOUNG_ROUTER_DSH_VISION_ROUTER_TIMEOUT_SECONDS"
            projected = next(item for item in domain.snapshot()["settings"] if item["key"] == key)
            self.assertEqual("integer", projected["kind"])
            self.assertEqual("optional_int", projected["storage_kind"])
            # The quick control projects the advanced vision-router JSON,
            # whose default fallback timeout is 45 seconds.
            self.assertEqual("45", projected["value"])

            def projection() -> str:
                item = next(entry for entry in domain.snapshot()["settings"] if entry["key"] == key)
                return str(item["value"])

            domain.dispatch("set_setting", {"key": key, "value": "27"})
            self.assertEqual("27", projection())
            # Quick fields are a JSON projection, so their storage marker stays
            # empty instead of duplicating the override.
            self.assertEqual("", domain.draft_state()[key])
            domain.dispatch("set_setting", {"key": key, "value": ""})
            self.assertEqual("45", projection())
            self.assertEqual("", domain.draft_state()[key])
            with self.assertRaisesRegex(DomainError, "invalid"):
                domain.dispatch("set_setting", {"key": key, "value": "0"})

    def test_runtime_schema_loads_from_an_isolated_bundled_core_without_service_shells(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            package = root / "young_router" / "core"
            package.mkdir(parents=True)
            (root / "young_router" / "__init__.py").write_text("", encoding="utf-8")
            (package / "__init__.py").write_text("", encoding="utf-8")
            source_root = Path(__file__).resolve().parents[1]
            (package / "runtime_settings_schema.py").write_bytes(
                (source_root / "young_router/core/runtime_settings_schema.py").read_bytes()
            )
            module_path = package / "young_router.core.runtime_settings_io.py"
            module_path.write_bytes(
                (source_root / "young_router/core/runtime_settings_io.py").read_bytes()
            )
            spec = importlib.util.spec_from_file_location("bundled_runtime_settings_io", module_path)
            self.assertIsNotNone(spec)
            self.assertIsNotNone(spec.loader if spec is not None else None)
            module = importlib.util.module_from_spec(spec)
            sys.modules[spec.name] = module
            with mock.patch.dict(os.environ, {"PYTHONPATH": str(root)}, clear=False), mock.patch.object(
                sys, "path", [str(root), *list(sys.path)]
            ):
                assert spec is not None and spec.loader is not None
                try:
                    spec.loader.exec_module(module)
                finally:
                    sys.modules.pop(spec.name, None)

            loaded = module.load_specs()
            self.assertGreater(len(loaded), 20)
            self.assertEqual("12390", loaded["LITELLM_PORT"].default)
            self.assertEqual("0", loaded["YOUNG_ROUTER_MCP_AUTO_APPROVE"].default)

    def test_bool_auto_uses_checkbox_projection_and_auto_off_storage(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "runtime-settings.env"
            domain = RuntimeSettingsDomain(path)
            spec = RuntimeSettingSpec(
                key="EXAMPLE_AUTO_SETTING",
                kind="bool_auto",
                default="off",
                minimum=None,
                maximum=None,
                options=(),
            )
            domain.specs[spec.key] = spec
            domain._raw_values[spec.key] = "off"
            domain._draft_values[spec.key] = "off"

            setting = next(item for item in domain.snapshot()["settings"] if item["key"] == spec.key)
            self.assertEqual("toggle", setting["kind"])
            self.assertEqual("bool_auto", setting["storage_kind"])

            domain.dispatch("set_setting", {"key": spec.key, "value": True})
            self.assertEqual("auto", domain.export(include_sensitive=True)["values"][spec.key])
            domain.dispatch("set_setting", {"key": spec.key, "value": False})
            self.assertEqual("off", domain.export(include_sensitive=True)["values"][spec.key])

            domain.dispatch("set_setting", {"key": spec.key, "value": True})
            with mock.patch.object(domain, "reload", return_value=domain.snapshot()):
                domain.apply()

            self.assertIn(f"{spec.key}=auto", path.read_text(encoding="utf-8"))

    def test_runtime_schema_actions_write_private_atomic_env(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "runtime-settings.env"
            domain = RuntimeSettingsDomain(path)
            self.assertGreater(len(domain.snapshot()["settings"]), 20)

            domain.dispatch("set_setting", {"key": "LITELLM_PORT", "value": "4100"})
            self.assertTrue(domain.validate()["valid"])
            domain.apply()

            saved = path.read_text(encoding="utf-8")
            self.assertIn("LITELLM_PORT=4100", saved)
            self.assertEqual(0o600, stat.S_IMODE(path.stat().st_mode))

    def test_runtime_schema_exposes_split_cooldown_write_controls(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "runtime-settings.env"
            domain = RuntimeSettingsDomain(path)
            settings = {
                item["key"]: item for item in domain.snapshot()["settings"]
            }

            self.assertEqual(
                "1",
                settings["YOUNG_ROUTER_DEPLOYMENT_COOLDOWN_ORDINARY_ENABLED"]["value"],
            )
            self.assertEqual(
                "0",
                settings["YOUNG_ROUTER_DEPLOYMENT_COOLDOWN_COMPACTION_ENABLED"]["value"],
            )
            self.assertEqual(
                "toggle",
                settings["YOUNG_ROUTER_DEPLOYMENT_COOLDOWN_ORDINARY_ENABLED"]["kind"],
            )
            self.assertEqual(
                "toggle",
                settings["YOUNG_ROUTER_DEPLOYMENT_COOLDOWN_COMPACTION_ENABLED"]["kind"],
            )

            domain.dispatch(
                "set_setting",
                {
                    "key": "YOUNG_ROUTER_DEPLOYMENT_COOLDOWN_COMPACTION_ENABLED",
                    "value": True,
                },
            )
            domain.apply()

            self.assertIn(
                "YOUNG_ROUTER_DEPLOYMENT_COOLDOWN_COMPACTION_ENABLED=1",
                path.read_text(encoding="utf-8"),
            )

    def test_retired_config_watch_values_load_once_and_are_removed_on_apply(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "runtime-settings.env"
            path.write_text(
                "LITELLM_PORT=4100\n"
                "LITELLM_CONFIG_WATCH_INTERVAL=5\n"
                "LITELLM_CONFIG_WATCH_SETTLE_INTERVAL=2\n",
                encoding="utf-8",
            )

            domain = RuntimeSettingsDomain(path)

            self.assertEqual(
                "4100",
                next(item for item in domain.snapshot()["settings"] if item["key"] == "LITELLM_PORT")["value"],
            )
            self.assertNotIn(
                "LITELLM_CONFIG_WATCH_INTERVAL",
                {item["key"] for item in domain.snapshot()["settings"]},
            )
            domain.apply()
            saved = path.read_text(encoding="utf-8")
            self.assertIn("LITELLM_PORT=4100", saved)
            self.assertNotIn("LITELLM_CONFIG_WATCH", saved)

    def test_retired_shell_service_settings_load_once_and_are_removed_on_apply(self) -> None:
        from young_router.core.runtime_settings_io import RETIRED_PERSISTED_SETTINGS

        retired = (
            "LITELLM_MAX_REQUESTS_BEFORE_RESTART",
            "LITELLM_STATE_TTL_SECONDS",
            "LITELLM_RUNTIME_VERIFY_WAIT_SECONDS",
            "LITELLM_SERVICE_LIFECYCLE_LOCK_WAIT_SECONDS",
            "YOUNG_ROUTER_RELAY_AUTO_GROUP_INTERVAL_MINUTES",
        )
        for key in retired:
            self.assertIn(key, RETIRED_PERSISTED_SETTINGS)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "runtime-settings.env"
            path.write_text(
                "LITELLM_PORT=4100\n" + "".join(f"{key}=10\n" for key in retired),
                encoding="utf-8",
            )

            domain = RuntimeSettingsDomain(path)

            settings = {item["key"]: item for item in domain.snapshot()["settings"]}
            self.assertEqual("4100", settings["LITELLM_PORT"]["value"])
            for key in retired:
                self.assertNotIn(key, settings)
            domain.apply()
            saved = path.read_text(encoding="utf-8")
            self.assertIn("LITELLM_PORT=4100", saved)
            for key in retired:
                self.assertNotIn(key, saved)

    def test_runtime_schema_exposes_keepalive_affinity_and_log_backup_controls(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "runtime-settings.env"
            domain = RuntimeSettingsDomain(path)
            settings = {item["key"]: item for item in domain.snapshot()["settings"]}

            keepalive = settings["YOUNG_ROUTER_STREAM_KEEPALIVE_INTERVAL_SECONDS"]
            self.assertEqual("float", keepalive["storage_kind"])
            self.assertEqual("number", keepalive["kind"])
            self.assertEqual("15", keepalive["value"])
            self.assertEqual(0, keepalive["minimum"])
            self.assertEqual(3600, keepalive["maximum"])

            affinity = settings["YOUNG_ROUTER_SESSION_DEPLOYMENT_AFFINITY"]
            self.assertEqual("bool", affinity["storage_kind"])
            self.assertEqual("toggle", affinity["kind"])
            self.assertEqual("1", affinity["value"])

            backups = settings["YOUNG_ROUTER_LOG_BACKUP_SEGMENTS"]
            self.assertEqual("int", backups["storage_kind"])
            self.assertEqual("integer", backups["kind"])
            self.assertEqual("2", backups["value"])
            self.assertEqual(1, backups["minimum"])
            self.assertEqual(8, backups["maximum"])

            domain.dispatch(
                "set_setting",
                {"key": "YOUNG_ROUTER_STREAM_KEEPALIVE_INTERVAL_SECONDS", "value": "30"},
            )
            domain.dispatch(
                "set_setting",
                {"key": "YOUNG_ROUTER_SESSION_DEPLOYMENT_AFFINITY", "value": False},
            )
            domain.dispatch(
                "set_setting",
                {"key": "YOUNG_ROUTER_LOG_BACKUP_SEGMENTS", "value": "4"},
            )
            domain.apply()

            saved = path.read_text(encoding="utf-8")
            self.assertIn("YOUNG_ROUTER_STREAM_KEEPALIVE_INTERVAL_SECONDS=30", saved)
            self.assertIn("YOUNG_ROUTER_SESSION_DEPLOYMENT_AFFINITY=0", saved)
            self.assertIn("YOUNG_ROUTER_LOG_BACKUP_SEGMENTS=4", saved)

    def test_retired_vision_bridge_settings_are_removed_on_apply(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "runtime-settings.env"
            path.write_text(
                "YOUNG_ROUTER_VISION_BRIDGE_API_KEY=replace-me-secret\n",
                encoding="utf-8",
            )
            domain = RuntimeSettingsDomain(path)
            self.assertNotIn("YOUNG_ROUTER_VISION_BRIDGE_API_KEY", {item["key"] for item in domain.snapshot()["settings"]})
            domain.apply()
            self.assertNotIn("YOUNG_ROUTER_VISION_BRIDGE_API_KEY", path.read_text(encoding="utf-8"))

    def test_retired_search_settings_never_load_from_a_persisted_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "runtime-settings.env"
            path.write_text(
                "YOUNG_ROUTER_WEB_SEARCH_CONFIG_JSON=replace-me-secret\n"
                "YOUNG_ROUTER_WEB_SEARCH_MAX_ROUNDS=4\n",
                encoding="utf-8",
            )
            domain = RuntimeSettingsDomain(path)
            keys = {item["key"] for item in domain.snapshot()["settings"]}
            self.assertNotIn("YOUNG_ROUTER_WEB_SEARCH_CONFIG_JSON", keys)
            self.assertNotIn("YOUNG_ROUTER_WEB_SEARCH_MAX_ROUNDS", keys)
            with self.assertRaisesRegex(DomainError, "unavailable"):
                domain.secret_present("setting", "YOUNG_ROUTER_WEB_SEARCH_CONFIG_JSON")
            self.assertFalse(domain.secret_present("setting", "YOUNG_ROUTER_DSH_VISION_ROUTER_CONFIG_JSON"))
            domain.apply()
            self.assertNotIn("YOUNG_ROUTER_WEB_SEARCH_CONFIG_JSON", path.read_text(encoding="utf-8"))

    def test_vision_config_json_multiline_value_uses_only_the_native_read_lease(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            domain = RuntimeSettingsDomain(Path(directory) / "runtime-settings.env")
            core = CoreStore(domains=[domain])
            key = "YOUNG_ROUTER_DSH_VISION_ROUTER_CONFIG_JSON"
            value = '{\n  "backend": "auto"\n}'

            result = core.stage_secret("runtime", "setting", key, value, revision=core.revision)
            self.assertTrue(result["present"])
            self.assertEqual('{"backend":"auto"}', core.trusted_secret_value("runtime", "setting", key, revision=core.revision))
            self.assertNotIn(value, json.dumps(core.snapshot()))

            with self.assertRaisesRegex(CoreError, "unavailable"):
                core.trusted_secret_descriptor("runtime", "setting", "YOUNG_ROUTER_WEB_SEARCH_CONFIG_JSON")


class WebDAVSettingsDomainTests(unittest.TestCase):
    def test_webdav_remote_file_name_is_fixed_and_a_patch_cannot_change_it(self) -> None:
        """The remote file is the app's name, not a field a form stages."""

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            settings = root / "webdav.json"
            domain = WebDAVSettingsDomain(settings, enabled_path=root / "webdav.enabled")
            domain.dispatch(
                "patch",
                {"url": "https://example.test/webdav/", "remote_name": "my-own-config.json"},
            )

            self.assertEqual(webdav_core.DEFAULT_REMOTE_NAME, domain.snapshot()["remote_name"])
            domain.apply()
            saved = json.loads(settings.read_text(encoding="utf-8"))
            self.assertEqual(webdav_core.DEFAULT_REMOTE_NAME, saved["remote_name"])

    def test_webdav_patch_apply_and_password_presence_are_safe(self) -> None:
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(os.environ, {}, clear=False):
            root = Path(directory)
            settings = root / "webdav.json"
            enabled = root / "webdav.enabled"
            domain = WebDAVSettingsDomain(settings, enabled_path=enabled)
            domain.dispatch(
                "patch",
                {
                    "url": "https://example.test/webdav/",
                    "username": "example-user",
                    "password": "replace-me-secret",
                    "remote_name": "config.json",
                    "sync_interval": "15",
                    "timeout": "10",
                    "enabled": True,
                },
            )

            snapshot = domain.snapshot()
            self.assertEqual("https://example.test/webdav/", snapshot["url"])
            self.assertTrue(snapshot["password_configured"])
            self.assertNotIn("replace-me-secret", json.dumps(snapshot))
            domain.apply()

            saved = json.loads(settings.read_text(encoding="utf-8"))
            self.assertEqual("replace-me-secret", saved["password"])
            self.assertEqual(15, saved["sync_interval_minutes"])
            self.assertEqual(10, saved["timeout_seconds"])
            self.assertTrue(enabled.exists())
            self.assertEqual(0o600, stat.S_IMODE(settings.stat().st_mode))
            self.assertEqual(0o600, stat.S_IMODE(enabled.stat().st_mode))

    def test_webdav_snapshot_preserves_url_credentials_for_local_editing(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            domain = WebDAVSettingsDomain(Path(directory) / "webdav.json")
            url = "https://editor-user:editor-token@example.test/webdav/?folder=menu"
            domain.dispatch("patch", {"url": url})

            self.assertEqual(url, domain.snapshot()["url"])

    def test_probe_uses_existing_webdav_client_without_echoing_failure(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            status = root / "webdav-sync-status.json"
            domain = WebDAVSettingsDomain(root / "webdav.json", enabled_path=root / "enabled", status_path=status)
            domain.dispatch("patch", {"url": "https://example.test/webdav/", "remote_name": "config.json"})

            def must_not_create(*args: object, **kwargs: object) -> None:
                raise AssertionError("a probe must not create the collection")

            with mock.patch("young_router.webdav.core.WebDAVClient.head", return_value=(200, {})), mock.patch(
                "young_router.webdav.core.WebDAVClient.collection_access", return_value="writable"
            ), mock.patch("young_router.webdav.core.WebDAVClient.try_mkcol", must_not_create):
                result = domain.probe()

            self.assertEqual(
                {"ok": True, "writable": True, "protocols": ["webdav"], "detail": "WebDAV probe succeeded"}, result
            )
            recorded = json.loads(status.read_text(encoding="utf-8"))
            self.assertEqual("probe", recorded["action"])
            self.assertTrue(recorded["ok"])
            self.assertEqual(0o600, stat.S_IMODE(status.stat().st_mode))

    def test_a_collection_that_does_not_exist_yet_is_not_a_failure(self) -> None:
        """409 is how a server answers HEAD under a folder that is not there.

        坚果云 answers HEAD ``<missing folder>/bundle.json`` with 409, and a
        probe read that as a broken connection.  It has to mean "nothing to
        show yet": the collection is created by the first push, not by asking.
        """

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            domain = WebDAVSettingsDomain(root / "webdav.json", enabled_path=root / "enabled", status_path=root / "status.json")
            domain.dispatch("patch", {"url": "https://example.test/dav/new/", "remote_name": "config.json"})
            conflict = webdav_core.WebDAVHTTPError("HEAD", "https://example.test/dav/new/config.json", 409, "Conflict", b"")
            with mock.patch("young_router.webdav.core.WebDAVClient.head", side_effect=conflict), mock.patch(
                "young_router.webdav.core.WebDAVClient.collection_access", return_value="missing"
            ):
                result = domain.probe()

            self.assertTrue(result["ok"])
            self.assertTrue(result["writable"])
            self.assertEqual("WebDAV collection does not exist yet", result["detail"])

    def test_a_read_only_collection_is_not_reported_as_a_working_one(self) -> None:
        """Connected is not the same as able to receive the bundle.

        The URL that failed to sync pointed at a mount point the server grants
        read only, and the probe still answered "connection OK" -- the one
        fact that would have explained the failure was the one it withheld.
        """

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            domain = WebDAVSettingsDomain(root / "webdav.json", enabled_path=root / "enabled", status_path=root / "status.json")
            domain.dispatch("patch", {"url": "https://example.test/dav/", "remote_name": "config.json"})
            with mock.patch("young_router.webdav.core.WebDAVClient.head", return_value=(404, {})), mock.patch(
                "young_router.webdav.core.WebDAVClient.collection_access", return_value="read_only"
            ):
                result = domain.probe()

            self.assertTrue(result["ok"])
            self.assertFalse(result["writable"])
            self.assertEqual("WebDAV collection is read-only", result["detail"])

    def test_a_candidate_probe_tests_the_form_values_without_staging_them(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            status = root / "webdav-sync-status.json"
            domain = WebDAVSettingsDomain(root / "webdav.json", enabled_path=root / "enabled", status_path=status)
            domain.dispatch("patch", {"url": "https://saved.test/webdav/", "remote_name": "config.json"})
            seen: dict[str, str] = {}

            class Client:
                def __init__(self, settings: object) -> None:
                    seen["url"] = str(getattr(settings, "url", ""))

                def collection_access(self) -> str:
                    seen["access"] = "asked"
                    return "writable"

                def head(self, url: str) -> tuple[int, dict[str, str]]:
                    return 404, {}

            with mock.patch("young_router.webdav.core.WebDAVClient", Client):
                result = domain.probe({"values": {"url": "https://draft.test/webdav/", "sync_interval": "5"}})

            self.assertTrue(result["ok"])
            # The probe named the form's URL, and the form's values were not
            # staged: the saved settings and the recorded status are untouched.
            self.assertEqual("https://draft.test/webdav/", seen["url"])
            self.assertEqual("https://saved.test/webdav/", domain.snapshot()["url"])
            self.assertEqual("unknown", domain.snapshot()["last_probe"])
            self.assertFalse(status.exists())




class RetiredAuthKindLoadsTests(unittest.TestCase):
    """Renaming an identifier must not make a document unreadable.

    The auth kind is validated against a whitelist, so retiring a spelling from
    that set made every installation written by the previous build fail to load:
    the app refused its own configuration and the affected provider disappeared
    from the list.  The old spelling stays *readable* — the pane then shows the
    current name and the next save stores it — while an unknown kind is still
    refused.
    """

    def test_a_retired_auth_kind_is_loaded_under_its_current_name(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text(
                textwrap.dedent(
                    """
                    providers:
                      ofm:
                        api_base: "os.environ/YOUNG_ROUTER_OPENCODE2DSH_BASE"
                        api_keys:
                          - name: our-free-model-local
                            value: "os.environ/YOUNG_ROUTER_OPENCODE2DSH_KEY"
                        x-young-router-provider-auth: {kind: opencode2dsh_login, credential_ref: provider-auth-a}
                    model_list:
                      - model_name: space-bunny
                        litellm_params:
                          model: openai/space-bunny-free
                          api_base: "os.environ/YOUNG_ROUTER_OPENCODE2DSH_BASE"
                          api_key: "os.environ/YOUNG_ROUTER_OPENCODE2DSH_KEY"
                        model_info: {provider: ofm, auth_kind: opencode2dsh_login, model_enabled: true}
                    """
                ).lstrip(),
                encoding="utf-8",
            )
            domain = ProvidersModelsDomain(path)
            provider = domain.snapshot()["providers"][0]
            self.assertEqual("our_free_model_login", provider["auth_kind"])
            # The user's own provider name is not the app's to rewrite: only
            # the vocabulary this build owns is normalised.
            self.assertEqual("ofm", provider["name"])
            self.assertEqual(["space-bunny"], [m["model_name"] for m in provider["models"]])

            domain.apply()
            saved = yaml.safe_load(path.read_text(encoding="utf-8"))
            self.assertEqual(
                "our_free_model_login",
                saved["providers"]["ofm"]["x-young-router-provider-auth"]["kind"],
            )

    def test_the_workbuddy_split_maps_the_retired_sign_in_to_the_global_one(self) -> None:
        # The rename named the two gateways by region.  The retired spelling was
        # the INTERNATIONAL sign-in -- its ``workbuddy.ai`` address and its own
        # credit -- so it becomes the global kind.  Mapping it to the desktop
        # kind filed that account under the domestic gateway and the pane read
        # the domestic account's credit for it, which is the defect this pins.
        #
        # The document still has to load at all: refusing it stages nothing, so
        # the Core reports an invalid provider configuration and never starts
        # the proxy.
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text(
                textwrap.dedent(
                    """
                    providers:
                      wbi:
                        api_base: "os.environ/YOUNG_ROUTER_WORKBUDDY_AI_BASE"
                        api_keys:
                          - name: workbuddy-local
                            value: "os.environ/YOUNG_ROUTER_WORKBUDDY_AI_KEY"
                        x-young-router-provider-auth: {kind: workbuddy_ai_login, credential_ref: provider-auth-b}
                    model_list:
                      - model_name: workbuddy-model
                        litellm_params:
                          model: openai/workbuddy-local
                          api_base: "os.environ/YOUNG_ROUTER_WORKBUDDY_AI_BASE"
                          api_key: "os.environ/YOUNG_ROUTER_WORKBUDDY_AI_KEY"
                        model_info: {provider: wbi, auth_kind: workbuddy_ai_login, model_enabled: true}
                    """
                ).lstrip(),
                encoding="utf-8",
            )
            domain = ProvidersModelsDomain(path)
            provider = domain.snapshot()["providers"][0]
            self.assertEqual("workbuddy_global_login", provider["auth_kind"])
            # The retired ``os.environ/`` names are rewritten on read: a
            # reference this build no longer publishes stages a route with no
            # base URL, so the provider would answer nothing at all.
            self.assertEqual(
                "os.environ/YOUNG_ROUTER_WORKBUDDY_GLOBAL_BASE", provider["api_base"]
            )
            # The document loads, which is the whole point: a strict rejection
            # here is a Core that cannot stage its own configuration.
            domain.apply()
            saved = yaml.safe_load(path.read_text(encoding="utf-8"))
            block = saved["providers"]["wbi"]
            self.assertEqual(
                "workbuddy_global_login",
                block["x-young-router-provider-auth"]["kind"],
            )
            self.assertEqual(
                "os.environ/YOUNG_ROUTER_WORKBUDDY_GLOBAL_BASE", block["api_base"]
            )
            self.assertEqual(
                "os.environ/YOUNG_ROUTER_WORKBUDDY_GLOBAL_KEY",
                block["api_keys"][0]["value"],
            )


    def test_an_unknown_auth_kind_is_still_refused(self) -> None:
        from young_router.config.schema import _provider_auth

        with self.assertRaises(ValueError):
            _provider_auth({"kind": "not_a_login_kind", "credential_ref": "x"})


if __name__ == "__main__":
    unittest.main()
