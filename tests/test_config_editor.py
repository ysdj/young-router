from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import textwrap
import unittest
import unittest.mock
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from young_router.config import api as config_api  # noqa: E402
from young_router.config import load as config_load  # noqa: E402
from young_router.config import schema as config_schema  # noqa: E402

import yaml  # noqa: E402


class ConfigEditorProviderKeyTests(unittest.TestCase):
    def write_config(self, text: str) -> Path:
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        path = Path(temp_dir.name) / "config.yaml"
        path.write_text(textwrap.dedent(text).lstrip(), encoding="utf-8")
        return path

    def test_an_empty_provider_key_slot_survives_a_config_round_trip(self) -> None:
        path = self.write_config(
            """
            providers:
              example:
                api_base: "https://example.test/v1"
            model_list: []
            """
        )
        provider = config_load.load_config(path)["providers"][0]
        provider["api_keys"] = [
            {"id": "provider-slot-pending", "name": "first-key", "value": "", "source": {"kind": "independent"}}
        ]

        config_api.save_config([provider], path)
        reloaded = config_load.load_config(path)["providers"][0]

        self.assertEqual("provider-slot-pending", reloaded["api_keys"][0]["id"])
        self.assertEqual("first-key", reloaded["api_keys"][0]["name"])
        self.assertEqual("", reloaded["api_keys"][0]["value"])
        self.assertNotIn("api_keys:", path.read_text(encoding="utf-8"))

    def test_cli_load_does_not_import_save_or_litellm_modules(self) -> None:
        path = self.write_config(
            """
            providers:
              primary:
                api_base: "https://example.test/v1"
                api_keys:
                  - name: default
                    value: "synthetic-secret"
            model_list: []
            """
        )
        script = textwrap.dedent(
            """
            import sys

            from young_router.config.api import main

            sys.argv = ["config_editor.py", "load", "--config", sys.argv[1]]
            exit_code = main()
            if "young_router.config.dump" in sys.modules:
                raise SystemExit("load imported the save-only dump module")
            if any(name == "litellm" or name.startswith("litellm.") for name in sys.modules):
                raise SystemExit("load imported LiteLLM")
            raise SystemExit(exit_code)
            """
        )
        env = dict(os.environ)
        env.pop("YOUNG_ROUTER_PROXY_PROCESS", None)

        result = subprocess.run(
            [sys.executable, "-c", script, str(path)],
            cwd=ROOT,
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )

        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertEqual("primary", json.loads(result.stdout)["providers"][0]["name"])

    def test_invalid_yaml_error_does_not_echo_source_or_secret(self) -> None:
        marker = "sk-synthetic-leak-marker"
        path = self.write_config(f'providers:\n  primary:\n    value: "{marker}\n')

        with self.assertRaisesRegex(ValueError, r"config\.yaml is not valid YAML") as context:
            config_schema.load_yaml_text(path.read_text(encoding="utf-8"), path)

        self.assertNotIn(marker, str(context.exception))

    def test_deleting_a_route_from_a_document_with_model_list_first(self) -> None:
        path = self.write_config("""
            model_list:
              - model_name: remove-me
                litellm_params: {model: openai/first, api_key: fixture-key}
                model_info: {id: deadbeef, provider: primary}
              - model_name: keep-me
                litellm_params: {model: openai/second, api_key: fixture-key}
                model_info: {id: cafe1234, provider: primary}
            providers:
              primary:
                api_base: https://example.test/v1
                api_keys: [{name: default, value: fixture-key}]
            """)
        providers = config_load.load_config(path)["providers"]
        del providers[0]["models"][0]

        config_api.save_config(providers, path)

        reloaded = config_schema.load_yaml_text(path.read_text(encoding="utf-8"), path)
        self.assertEqual(["keep-me"], [row["model_name"] for row in reloaded["model_list"]])
        self.assertEqual("fixture-key", reloaded["model_list"][0]["litellm_params"]["api_key"])

    def test_load_rejects_exponential_alias_expansion_without_leaking_source(self) -> None:
        marker = "sk-alias-bomb-leak-marker"
        aliases = ", ".join(["*previous"] * 10)
        layers = ["seed: &previous [safe]"]
        for index in range(6):
            anchor = f"layer_{index}"
            layers.append(f"{anchor}: &{anchor} [{aliases}]")
            aliases = ", ".join([f"*{anchor}"] * 10)
        layers.append(f'secret: "{marker}"')
        path = self.write_config("\n".join(layers))

        with self.assertRaisesRegex(
            ValueError, r"config\.yaml exceeds safe YAML structure limits"
        ) as context:
            config_schema.load_yaml_text(path.read_text(encoding="utf-8"), path)

        self.assertNotIn(marker, str(context.exception))

    def test_load_rejects_alias_expansion_that_exceeds_depth_limit(self) -> None:
        layers = ["level_0: &level_0 safe"]
        for index in range(1, config_schema.YAML_MAX_NESTING_DEPTH + 1):
            layers.append(f"level_{index}: &level_{index} [*level_{index - 1}]")
        path = self.write_config("\n".join(layers))

        with self.assertRaisesRegex(ValueError, "safe YAML structure limits"):
            config_schema.load_yaml_text(path.read_text(encoding="utf-8"), path)

    def test_loaded_yaml_structure_has_independent_hard_limit(self) -> None:
        original_limit = config_schema.YAML_MAX_FINAL_STRUCTURE_NODES
        self.addCleanup(
            setattr,
            config_schema,
            "YAML_MAX_FINAL_STRUCTURE_NODES",
            original_limit,
        )
        config_schema.YAML_MAX_FINAL_STRUCTURE_NODES = 2
        path = self.write_config("model_list: []\n")

        with self.assertRaisesRegex(ValueError, "safe YAML structure limits"):
            config_schema.load_yaml_text(path.read_text(encoding="utf-8"), path)

    def test_load_uses_explicit_api_key_label(self) -> None:
        path = self.write_config(
            """
            providers:
              experimental_provider:
                api_base: &experimental_provider_api_base "https://example.com/v1"
                api_keys:
                  - name: renamed
                    value: &experimental_provider_api_key "sk-renamed"
            model_list:
              - model_name: experimental-chat
                litellm_params:
                  model: openai/experimental-chat
                  api_base: *experimental_provider_api_base
                  api_key: *experimental_provider_api_key
                model_info:
                  id: "00000001"
                  provider: experimental_provider
                  upstream_url_surface: openai/responses
                  supported_upstream_url_surfaces: [openai/responses]
            """
        )

        provider = config_load.load_config(path)["providers"][0]

        self.assertEqual(["renamed"], [key["name"] for key in provider["api_keys"]])
        self.assertEqual("renamed", provider["models"][0]["api_key_name"])

    def test_load_names_an_inline_model_key_when_provider_has_no_keys(self) -> None:
        path = self.write_config(
            """
            providers:
              experimental_provider:
                api_base: "https://example.com/v1"
            model_list:
              - model_name: Experimental Chat
                litellm_params:
                  model: openai/experimental-chat
                  api_base: "https://example.com/v1"
                  api_key: "sk-inline"
                model_info:
                  id: "0000000a"
                  provider: experimental_provider
                  upstream_url_surface: openai/responses
                  supported_upstream_url_surfaces: [openai/responses]
            """
        )

        provider = config_load.load_config(path)["providers"][0]

        self.assertEqual(1, len(provider["api_keys"]))
        key = provider["api_keys"][0]
        self.assertEqual("Experimental-Chat", key["name"])
        self.assertEqual("sk-inline", key["value"])
        self.assertRegex(key["id"], r"^provider-slot-[0-9a-f]{32}$")
        self.assertEqual({"kind": "independent"}, key["source"])
        self.assertEqual(
            "Experimental-Chat",
            provider["models"][0]["api_key_name"],
        )

    def test_load_accepts_current_disabled_models_companion_file(self) -> None:
        path = self.write_config(
            """
            providers:
              experimental_provider:
                api_base: "https://example.com/v1"
                api_keys:
                  - name: default
                    value: "sk-test"
            model_list: []
            """
        )
        disabled_path = path.with_name("config.disabled-models.yaml")
        disabled_path.write_text(
            textwrap.dedent(
                """
                disabled_model_list:
                  - model_name: disabled-chat
                    litellm_params:
                      model: openai/disabled-chat
                      api_base: https://example.com/v1
                      api_key: sk-test
                    model_info:
                      id: "0000000d"
                      provider: experimental_provider
                      upstream_url_surface: openai/chat
                      supported_upstream_url_surfaces: [openai/chat]
                """
            ).lstrip(),
            encoding="utf-8",
        )

        provider = config_load.load_config(path)["providers"][0]

        self.assertEqual(1, len(provider["models"]))
        self.assertFalse(provider["models"][0]["enabled"])
        self.assertEqual("openai/chat", provider["models"][0]["upstream_url_surface"])

    def test_provider_toggle_preserves_each_model_switch_across_save(self) -> None:
        path = self.write_config(
            """
            providers:
              primary:
                api_base: "https://example.test/v1"
                api_keys:
                  - name: default
                    value: "replace-me"
            model_list:
              - model_name: enabled-chat
                litellm_params:
                  model: openai/enabled-chat
                  api_base: "https://example.test/v1"
                  api_key: "replace-me"
                model_info:
                  id: "00000041"
                  provider: primary
                  upstream_url_surface: openai/responses
                  supported_upstream_url_surfaces: [openai/responses]
              - model_name: disabled-chat
                litellm_params:
                  model: openai/disabled-chat
                  api_base: "https://example.test/v1"
                  api_key: "replace-me"
                model_info:
                  id: "00000042"
                  provider: primary
                  x-young-router-model-enabled: false
                  upstream_url_surface: openai/responses
                  supported_upstream_url_surfaces: [openai/responses]
            """
        )
        providers = config_load.load_config(path)["providers"]
        providers[0]["enabled"] = False

        config_api.save_config(providers, path)
        disabled_entries = config_schema._load_yaml(
            path.with_name("config.disabled-models.yaml")
        )["disabled_model_list"]
        saved_states = {
            entry["model_name"]: entry["model_info"]["x-young-router-model-enabled"]
            for entry in disabled_entries
        }
        self.assertEqual(
            {"enabled-chat": True, "disabled-chat": False},
            saved_states,
        )

        reloaded = config_load.load_config(path)["providers"][0]
        self.assertFalse(reloaded["enabled"])
        self.assertEqual(
            {model["model_name"]: model["model_enabled"] for model in reloaded["models"]},
            {"enabled-chat": True, "disabled-chat": False},
        )
        self.assertEqual(
            {model["model_name"]: model["enabled"] for model in reloaded["models"]},
            {"enabled-chat": True, "disabled-chat": False},
        )

    def test_load_rejects_disabled_models_embedded_in_main_config(self) -> None:
        path = self.write_config(
            """
            model_list: []
            disabled_model_list: []
            """
        )

        with self.assertRaisesRegex(ValueError, "config.disabled-models.yaml"):
            config_load.load_config(path)

    def test_save_round_trip_preserves_renamed_primary_api_key_label(self) -> None:
        path = self.write_config(
            """
            providers:
              experimental_provider:
                api_base: "https://example.com/v1"
                api_keys:
                  - name: default
                    value: "sk-renamed"
            model_list:
              - model_name: experimental-chat
                litellm_params:
                  model: openai/experimental-chat
                  api_base: "https://example.com/v1"
                  api_key: "sk-renamed"
                model_info:
                  id: "00000002"
                  provider: experimental_provider
                  upstream_url_surface: openai/responses
                  supported_upstream_url_surfaces: [openai/responses]
            """
        )
        payload = config_load.load_config(path)
        provider = payload["providers"][0]
        provider["api_keys"][0]["name"] = "renamed"
        provider["models"][0]["api_key_name"] = "renamed"

        config_api.save_config(payload["providers"], path)
        reloaded = config_load.load_config(path)["providers"][0]

        self.assertEqual(["renamed"], [key["name"] for key in reloaded["api_keys"]])
        self.assertEqual("renamed", reloaded["models"][0]["api_key_name"])

    def test_two_key_labels_that_are_not_ascii_get_distinct_anchors(self) -> None:
        """A Chinese key label must not collide with another one on write.

        The YAML anchor for a key is derived from its label, and the derivation
        keeps only ``[A-Za-z0-9_]``: a label written entirely in Chinese, which
        is ordinary for a relay key, contributed nothing and reduced to the
        provider's bare ``api_key`` anchor.  The second such label then hit
        ``duplicate YAML anchors``, so the whole write was refused -- which the
        pane reported as the key the user had just added being "unavailable".
        Two distinct labels must therefore stay two distinct anchors, and a
        label that already produced an anchor must keep producing that same one
        so existing documents round-trip unchanged.
        """

        from young_router.config import dump as config_dump

        provider = {
            "name": "collider",
            "api_base": "https://example.com/v1",
            "api_keys": [
                {"id": "provider-slot-00000000000000000000000000000201", "name": "混合分组", "value": "sk-a"},
                {"id": "provider-slot-00000000000000000000000000000202", "name": "国产模型", "value": "sk-b"},
                {"id": "provider-slot-00000000000000000000000000000203", "name": "生图分组", "value": "sk-c"},
            ],
            "models": [],
            "extra": {},
        }

        text = config_dump._dump_providers_section([provider])
        document = yaml.safe_load(text)

        # Every label survives with its own credential, and the document is
        # readable YAML -- the duplicate-anchor failure would have raised first.
        self.assertEqual(
            ["混合分组", "国产模型", "生图分组"],
            [item["name"] for item in document["providers"]["collider"]["api_keys"]],
        )
        self.assertEqual(
            ["sk-a", "sk-b", "sk-c"],
            [item["value"] for item in document["providers"]["collider"]["api_keys"]],
        )
        anchors = re.findall(r"&([A-Za-z0-9_]+)", text)
        key_anchors = [anchor for anchor in anchors if "api_key" in anchor]
        self.assertEqual(len(key_anchors), len(set(key_anchors)))
        # The first label to claim the shared anchor keeps it, so a document
        # that already loaded is rewritten with the anchors it already had.
        self.assertEqual("collider_api_key", key_anchors[0])

    def test_a_route_bound_to_a_non_ascii_label_reloads_with_that_key(self) -> None:
        """The write must not only succeed; the route must still find its key.

        A model's key is written as an alias pointing at that key's anchor, so
        the alias has to be the anchor the *matched slot* actually owns.  A
        provider whose labels collide is exactly where re-deriving the anchor
        from the label names the wrong one -- the route would then reference a
        credential that is not its own.
        """

        from young_router.config import dump as config_dump

        provider = {
            "name": "collider",
            "api_base": "https://example.com/v1",
            "api_keys": [
                {"id": "provider-slot-00000000000000000000000000000301", "name": "混合分组", "value": "sk-first"},
                {"id": "provider-slot-00000000000000000000000000000302", "name": "国产模型", "value": "sk-second"},
            ],
            "models": [],
            "extra": {},
        }
        model = {
            "model_name": "deepseek-v4.1-flash",
            "litellm_model": "openai/deepseek-v4.1-flash",
            "enabled": True,
            "model_enabled": True,
            "api_key_name": "国产模型",
            "provider_key_id": "provider-slot-00000000000000000000000000000302",
            "order": 0,
        }

        _enabled, entry = config_dump._entry_from_editor(
            model,
            provider,
            0,
            True,
            True,
        )

        # The route's credential is the second slot's, resolved through the
        # anchor that slot actually owns rather than the provider's first one.
        # Re-deriving the anchor from the label would have named
        # ``collider_api_key`` -- the *other* slot, and the wrong credential.
        text = config_dump._dump_providers_section([provider])
        declared = set(re.findall(r"&([A-Za-z0-9_]+)", text))
        aliased = entry["litellm_params"]["api_key"]
        self.assertEqual("collider_api_key_2", aliased["__alias__"])
        self.assertIn(aliased["__alias__"], declared)
        first_anchor, second_anchor = [
            anchor for anchor in re.findall(r"&([A-Za-z0-9_]+)", text) if "api_key" in anchor
        ][:2]
        self.assertEqual(("collider_api_key", "collider_api_key_2"), (first_anchor, second_anchor))

        # The anchor is only right if the written document resolves it to the
        # second slot's credential: an alias pointing at the first anchor reads
        # back as ``sk-first`` while still naming the second label.
        path = self.write_config(
            text + config_dump._dump_model_list_section("model_list", [entry])
        )
        reloaded = config_load.load_config(path)["providers"][0]["models"][0]
        self.assertEqual("国产模型", reloaded["api_key_name"])
        self.assertEqual("sk-second", reloaded["api_key"])

    def test_load_keeps_a_key_whose_credential_another_key_already_carries(self) -> None:
        """One name is one key; one value is not.

        A station key the user also pasted by hand is two slots holding the same
        credential, and the relay-linked one carries the source a fetch just
        staged.  Deduplicating by value deleted that slot — and its source — on
        the next read, which is how a fetched relay key vanished from the pane.
        """

        path = self.write_config(
            """
            providers:
              experimental_provider:
                api_base: "https://example.com/v1"
                api_keys:
                  - name: hand-made
                    value: "sk-shared-station-key"
                  - name: GroupB
                    value: "sk-shared-station-key"
                x-young-router-relay-keys:
                  version: 1
                  slots:
                    - id: provider-slot-00000000000000000000000000000101
                      api_key_name: GroupB
                      source: {kind: relay, station_id: station-a, account_id: account-a, resource_id: sub2api-7}
            model_list:
              - model_name: experimental-chat
                litellm_params:
                  model: openai/experimental-chat
                  api_base: "https://example.com/v1"
                  api_key: "sk-shared-station-key"
                model_info:
                  id: "0000000b"
                  provider: experimental_provider
                  upstream_url_surface: openai/responses
                  supported_upstream_url_surfaces: [openai/responses]
            """
        )

        provider = config_load.load_config(path)["providers"][0]

        self.assertEqual(
            ["hand-made", "GroupB"],
            [key["name"] for key in provider["api_keys"]],
        )
        self.assertEqual(
            "sk-shared-station-key",
            provider["api_keys"][1]["value"],
        )
        self.assertEqual(
            {
                "kind": "relay",
                "station_id": "station-a",
                "account_id": "account-a",
                "resource_id": "sub2api-7",
            },
            provider["api_keys"][1]["source"],
        )

    def test_provider_source_metadata_defaults_to_custom_and_round_trips(self) -> None:
        path = self.write_config(
            """
            providers:
              custom_provider:
                api_base: "https://custom.example.test/v1"
                api_keys:
                  - name: default
                    value: "sk-custom"
            model_list: []
            """
        )

        payload = config_load.load_config(path)
        provider = payload["providers"][0]
        self.assertEqual("custom", provider["provider_type"])
        self.assertEqual("", provider["relay_station_id"])

        provider["provider_type"] = "relay"
        provider["relay_station_id"] = "station-example"
        config_api.save_config(payload["providers"], path)

        saved = config_schema._load_yaml(path)
        self.assertEqual(
            {"kind": "relay", "station_id": "station-example"},
            saved["providers"]["custom_provider"]["x-young-router-provider-source"],
        )
        reloaded = config_load.load_config(path)["providers"][0]
        self.assertEqual("relay", reloaded["provider_type"])
        self.assertEqual("station-example", reloaded["relay_station_id"])

    def test_login_auth_metadata_and_chatgpt_adapter_round_trip_without_api_key(self) -> None:
        path = self.write_config(
            """
            providers:
              openai-account:
                x-young-router-provider-auth:
                  kind: openai_login
                  credential_ref: provider-auth-example
            model_list:
              - model_name: gpt-5.4
                litellm_params:
                  model: chatgpt/gpt-5.4
                  order: 1
                model_info:
                  id: "00000003"
                  provider: openai-account
                  upstream_url_surface: openai/responses
                  upstream_protocol_mode: fixed
            """
        )

        payload = config_load.load_config(path)
        provider = payload["providers"][0]
        self.assertEqual("openai_login", provider["auth_kind"])
        self.assertEqual("provider-auth-example", provider["auth_credential_ref"])
        self.assertEqual([], provider["api_keys"])
        self.assertEqual("chatgpt/gpt-5.4", provider["models"][0]["litellm_model"])

        config_api.save_config(payload["providers"], path)

        saved = config_schema._load_yaml(path)
        self.assertNotIn("api_keys", saved["providers"]["openai-account"])
        self.assertEqual(
            {"kind": "openai_login", "credential_ref": "provider-auth-example"},
            saved["providers"]["openai-account"]["x-young-router-provider-auth"],
        )
        self.assertEqual(
            "chatgpt/gpt-5.4",
            saved["model_list"][0]["litellm_params"]["model"],
        )

    def test_a_chatgpt_route_states_the_account_it_answers_with(self) -> None:
        """Each ChatGPT account is one deployment, not one proxy process.

        The adapter reads a token directory per process, so a route that named
        nothing could only ever reach the one account that directory belonged
        to. The route now carries its account's reference, which the proxy's own
        patch resolves to that account's auth file — and the reference is not a
        secret, so it may live in the document exactly like a relay key id does.
        """

        path = self.write_config(
            """
            providers:
              openai-account:
                x-young-router-provider-auth:
                  kind: openai_login
                  credential_ref: provider-auth-example
            model_list:
              - model_name: gpt-5.4
                litellm_params:
                  model: chatgpt/gpt-5.4
                  order: 1
                model_info:
                  id: "00000003"
                  provider: openai-account
                  upstream_url_surface: openai/responses
                  upstream_protocol_mode: fixed
            """
        )

        payload = config_load.load_config(path)
        config_api.save_config(payload["providers"], path)

        saved = config_schema._load_yaml(path)
        self.assertEqual(
            "young-router-auth:provider-auth-example",
            saved["model_list"][0]["litellm_params"]["api_key"],
        )

    def test_a_retired_claude_login_reads_back_as_a_plain_key(self) -> None:
        path = self.write_config(
            """
            providers:
              claude-account:
                api_keys:
                  - name: claude-oauth
                    value: os.environ/YOUNG_ROUTER_AUTH_EXAMPLE
                x-young-router-provider-auth:
                  kind: claude_login
                  credential_ref: provider-auth-claude
            model_list:
              - model_name: claude-sonnet
                litellm_params:
                  model: anthropic/claude-sonnet-4-5
                  api_key: sk-ant-oat-synthetic
                  order: 1
                model_info:
                  id: "00000004"
                  provider: claude-account
                  api_key_name: claude-oauth
                  upstream_url_surface: anthropic
                  upstream_protocol_mode: fixed
            """
        )

        payload = config_load.load_config(path)
        provider = payload["providers"][0]
        # A document that still names the retired kind stays loadable — the
        # strict whitelist would otherwise refuse the whole file and take every
        # unrelated provider with it — and it reads back as the plain key this
        # build can actually serve.  The dead credential reference goes with
        # the kind: a flow this build cannot run has nothing left to describe.
        self.assertEqual("api_key", provider["auth_kind"])
        self.assertEqual("", provider["auth_credential_ref"])
        config_api.save_config(payload["providers"], path)
        source = path.read_text(encoding="utf-8")

        self.assertNotIn("claude_login", source)
        self.assertNotIn("credential_ref", source)
        # The route's own token is replaced by the plain key its slot names.
        self.assertNotIn("sk-ant-oat", source)

    def test_workbuddy_login_round_trip_keeps_the_loopback_reference(self) -> None:
        path = self.write_config(
            """
            providers:
              WorkBuddy:
                api_base: os.environ/YOUNG_ROUTER_WORKBUDDY_BASE
                api_keys:
                  - name: workbuddy-local
                    value: os.environ/YOUNG_ROUTER_WORKBUDDY_KEY
                x-young-router-provider-auth:
                  kind: workbuddy_login
                  credential_ref: provider-auth-workbuddy
            model_list:
              - model_name: glm-5.3
                litellm_params:
                  model: openai/glm-5.3
                  api_base: os.environ/YOUNG_ROUTER_WORKBUDDY_BASE
                  api_key: os.environ/YOUNG_ROUTER_WORKBUDDY_KEY
                  order: 1
                model_info:
                  id: "00000005"
                  provider: WorkBuddy
                  api_key_name: workbuddy-local
                  upstream_url_surface: openai/chat
                  upstream_protocol_mode: fixed
            """
        )

        payload = config_load.load_config(path)
        provider = payload["providers"][0]
        self.assertEqual("workbuddy_login", provider["auth_kind"])
        self.assertEqual("os.environ/YOUNG_ROUTER_WORKBUDDY_BASE", provider["api_base"])
        self.assertEqual("openai/glm-5.3", provider["models"][0]["litellm_model"])

        config_api.save_config(payload["providers"], path)
        source = path.read_text(encoding="utf-8")

        # The loopback base stays a reference: no worker port and no bearer
        # value may be written into the configuration file.
        self.assertIn("os.environ/YOUNG_ROUTER_WORKBUDDY_BASE", source)
        self.assertIn("os.environ/YOUNG_ROUTER_WORKBUDDY_KEY", source)
        self.assertNotIn("127.0.0.1", source)
        self.assertIn("model: openai/glm-5.3", source)

    def test_save_round_trip_keeps_multiple_providers_nested(self) -> None:
        path = self.write_config(
            """
            providers:
              primary:
                api_base: "https://primary.example.test/v1"
                api_keys:
                  - name: default
                    value: "sk-primary"
              backup:
                api_base: "https://backup.example.test/v1"
                api_keys:
                  - name: default
                    value: "sk-backup"
            model_list:
              - model_name: default-chat
                litellm_params:
                  model: openai/default-chat
                  api_base: "https://primary.example.test/v1"
                  api_key: "sk-primary"
                model_info:
                  id: "00000021"
                  provider: primary
                  upstream_url_surface: openai/responses
                  supported_upstream_url_surfaces: [openai/responses]
              - model_name: default-chat
                litellm_params:
                  model: openai/default-chat
                  api_base: "https://backup.example.test/v1"
                  api_key: "sk-backup"
                model_info:
                  id: "00000022"
                  provider: backup
                  upstream_url_surface: openai/chat
                  supported_upstream_url_surfaces: [openai/chat]
            router_settings: {}
            """
        )
        payload = config_load.load_config(path)

        result = config_api.save_config(payload["providers"], path)
        saved = config_schema._load_yaml(path)

        self.assertEqual(2, result["providers"])
        self.assertEqual({"primary", "backup"}, set(saved["providers"]))
        self.assertNotIn("primary", saved)
        self.assertNotIn("backup", saved)
        self.assertEqual({}, saved["router_settings"])
        self.assertEqual(2, len(saved["model_list"]))

    def test_deleting_provider_replaces_anchored_sections_without_intermediate_alias_failure(self) -> None:
        path = self.write_config(
            """
            providers:
              primary:
                api_base: &primary_api_base "https://primary.example.test/v1"
                api_keys:
                  - name: default
                    value: &primary_api_key "replace-primary"
              backup:
                api_base: &backup_api_base "https://backup.example.test/v1"
                api_keys:
                  - name: default
                    value: &backup_api_key "replace-backup"
            model_list:
              - model_name: default-chat
                litellm_params:
                  model: openai/default-chat
                  api_base: *primary_api_base
                  api_key: *primary_api_key
                model_info:
                  id: "00000031"
                  provider: primary
                  upstream_url_surface: openai/responses
                  supported_upstream_url_surfaces: [openai/responses]
              - model_name: default-chat
                litellm_params:
                  model: openai/default-chat
                  api_base: *backup_api_base
                  api_key: *backup_api_key
                model_info:
                  id: "00000032"
                  provider: backup
                  upstream_url_surface: openai/chat
                  supported_upstream_url_surfaces: [openai/chat]
            litellm_settings:
              public_model_groups: [default-chat]
            router_settings: {}
            """
        )
        payload = config_load.load_config(path)
        remaining = [
            provider for provider in payload["providers"] if provider["name"] != "primary"
        ]

        result = config_api.save_config(remaining, path, payload["revision"])
        saved = config_schema._load_yaml(path)

        self.assertEqual(1, result["providers"])
        self.assertEqual({"backup"}, set(saved["providers"]))
        self.assertEqual(["backup"], [row["model_info"]["provider"] for row in saved["model_list"]])
        self.assertNotIn("primary_api_base", path.read_text(encoding="utf-8"))
        self.assertEqual({}, saved["router_settings"])

    def test_deleting_the_only_provider_writes_a_valid_empty_config(self) -> None:
        path = self.write_config(
            """
            providers:
              default:
                api_base: "https://api.example.test/v1"
                api_keys:
                  - name: default
                    value: "replace-me"
            model_list:
              - model_name: default-chat
                litellm_params:
                  model: openai/chat-model
                  api_base: "https://api.example.test/v1"
                  api_key: "replace-me"
                model_info:
                  id: "00000033"
                  provider: default
                  upstream_url_surface: openai/responses
                  supported_upstream_url_surfaces: [openai/responses]
            litellm_settings:
              public_model_groups: [default-chat]
            """
        )
        payload = config_load.load_config(path)

        result = config_api.save_config([], path, payload["revision"])
        saved = config_schema._load_yaml(path)

        self.assertEqual(0, result["providers"])
        self.assertEqual({}, saved["providers"])
        self.assertEqual([], saved["model_list"])
        self.assertEqual([], saved["litellm_settings"]["public_model_groups"])

    def test_load_rejects_removed_supports_vision_flag(self) -> None:
        path = self.write_config(
            """
            providers:
              provider_alpha:
                api_base: "https://example.com/v1"
                api_keys:
                  - name: default
                    value: "sk-test"
            model_list:
              - model_name: default-chat
                litellm_params:
                  model: openai/default-chat
                  api_base: "https://example.com/v1"
                  api_key: "sk-test"
                model_info:
                  id: "00000003"
                  provider: provider_alpha
                  supports_vision: true
                  upstream_url_surface: openai/responses
                  supported_upstream_url_surfaces: [openai/responses]
            """
        )
        with self.assertRaisesRegex(ValueError, "supports_vision"):
            config_load.load_config(path)

    def test_load_rejects_removed_supports_image_generation_flag(self) -> None:
        path = self.write_config(
            """
            providers:
              compat_provider:
                api_base: "https://example.com/v1"
                api_keys:
                  - name: default
                    value: "sk-test"
            model_list:
              - model_name: default-chat
                litellm_params:
                  model: openai/default-chat
                  api_base: "https://example.com/v1"
                  api_key: "sk-test"
                model_info:
                  id: "00000005"
                  provider: compat_provider
                  supports_image_generation: true
            """
        )

        with self.assertRaisesRegex(ValueError, "unsupported supports_image_generation"):
            config_load.load_config(path)

    def test_save_writes_upstream_url_surface_as_first_class_model_info(self) -> None:
        path = self.write_config(
            """
            providers:
              provider_alpha:
                api_base: "https://example.com/v1"
                api_keys:
                  - name: default
                    value: "sk-test"
            model_list:
              - model_name: balanced-chat
                litellm_params:
                  model: openai/vendor-chat
                  api_base: "https://example.com/v1"
                  api_key: "sk-test"
                model_info:
                  id: "00000004"
                  provider: provider_alpha
                  upstream_url_surface: openai/responses
                  supported_upstream_url_surfaces: [openai/responses]
            """
        )
        payload = config_load.load_config(path)
        model = payload["providers"][0]["models"][0]
        model["upstream_url_surface"] = "openai/chat"

        config_api.save_config(payload["providers"], path)
        reloaded_model = config_load.load_config(path)["providers"][0]["models"][0]

        self.assertEqual("openai/chat", reloaded_model["upstream_url_surface"])
        self.assertNotIn("supported_upstream_url_surfaces", reloaded_model)
        self.assertNotIn("upstream_api_mode", reloaded_model["model_info_extra"])
        self.assertNotIn("upstream_url_surface", reloaded_model["model_info_extra"])
        self.assertNotIn("supported_upstream_api_modes", reloaded_model["model_info_extra"])
        self.assertNotIn("supported_upstream_url_surfaces", reloaded_model["model_info_extra"])

    def test_save_drops_removed_protocol_order_metadata(self) -> None:
        path = self.write_config(
            """
            providers:
              primary:
                api_base: "https://example.test/v1"
                api_keys:
                  - name: default
                    value: "replace-me"
            model_list:
              - model_name: default-chat
                litellm_params:
                  model: openai/default-chat
                  api_base: "https://example.test/v1"
                  api_key: "replace-me"
                model_info:
                  id: "00000009"
                  provider: primary
                  upstream_url_surface: openai/responses
                  supported_upstream_url_surfaces: [openai/responses]
                  x-young-router-upstream-url-surface-order:
                    - openai/responses
                    - anthropic
                    - openai/chat
            """
        )

        payload = config_load.load_config(path)
        model = payload["providers"][0]["models"][0]
        self.assertNotIn("x-young-router-upstream-url-surface-order", model["model_info_extra"])
        self.assertNotIn("supported_upstream_url_surfaces", model)

        config_api.save_config(payload["providers"], path)
        saved_model_info = config_schema._load_yaml(path)["model_list"][0]["model_info"]
        self.assertEqual("openai/responses", saved_model_info["upstream_url_surface"])
        self.assertNotIn("x-young-router-upstream-url-surface-order", saved_model_info)
        self.assertNotIn("supported_upstream_url_surfaces", saved_model_info)

    def test_load_rejects_removed_api_key_enabled_flag(self) -> None:
        path = self.write_config(
            """
            providers:
              primary:
                api_base: "https://example.test/v1"
                api_keys:
                  - name: default
                    value: "replace-me"
                    enabled: false
            model_list:
              - model_name: default-chat
                litellm_params:
                  model: openai/default-chat
                  api_base: "https://example.test/v1"
                  api_key: "replace-me"
                model_info:
                  id: "0000000a"
                  provider: primary
                  upstream_url_surface: openai/responses
                  supported_upstream_url_surfaces: [openai/responses]
            """
        )

        with self.assertRaisesRegex(ValueError, "uses unsupported enabled"):
            config_load.load_config(path)

    def test_load_rejects_removed_context_metadata(self) -> None:
        path = self.write_config(
            """
            providers:
              provider_alpha:
                api_base: "https://example.com/v1"
                api_keys:
                  - name: default
                    value: "sk-test"
            model_list:
              - model_name: balanced-chat
                litellm_params:
                  model: openai/vendor-chat
                  api_base: "https://example.com/v1"
                  api_key: "sk-test"
                model_info:
                  id: "00000004"
                  provider: provider_alpha
                  context_metadata_source: learned-upstream-error
                  context_metadata_model_id: openai/vendor-chat
            """
        )
        with self.assertRaisesRegex(ValueError, "unsupported context_metadata_source"):
            config_load.load_config(path)

    def test_public_model_context_round_trips_through_model_info(self) -> None:
        path = self.write_config(
            """
            providers:
              provider_alpha:
                api_base: "https://example.com/v1"
                api_keys:
                  - name: default
                    value: "sk-test"
            model_list:
              - model_name: balanced-chat
                litellm_params:
                  model: openai/vendor-chat
                  api_base: "https://example.com/v1"
                  api_key: "sk-test"
                model_info:
                  id: "00000004"
                  provider: provider_alpha
                  max_input_tokens: 372000
            """
        )

        payload = config_load.load_config(path)
        model = payload["providers"][0]["models"][0]
        self.assertEqual(372000, model["max_input_tokens"])
        self.assertNotIn("max_input_tokens", model["model_info_extra"])

        config_api.save_config(payload["providers"], path)
        source = path.read_text(encoding="utf-8")
        self.assertIn("max_input_tokens: 372000", source)

        # Clearing the field removes the key instead of writing a zero the
        # proxy would read as a real limit.
        model["max_input_tokens"] = None
        config_api.save_config(payload["providers"], path)
        source = path.read_text(encoding="utf-8")
        self.assertNotIn("max_input_tokens", source)

    def test_ssl_verify_round_trips_through_litellm_params(self) -> None:
        """A route keeps the transport trust it was configured with.

        The editor reads `litellm_params.ssl_verify` out of the entry and shows
        it, so a save that dropped it silently re-enabled TLS verification for
        a route pointing at a self-signed upstream.  The value keeps its type:
        a boolean stays a boolean, and anything else is the CA bundle path the
        proxy reads as a string.
        """

        path = self.write_config(
            """
            providers:
              provider_alpha:
                api_base: "https://example.com/v1"
                api_keys:
                  - name: default
                    value: "sk-test"
            model_list:
              - model_name: balanced-chat
                litellm_params:
                  model: openai/vendor-chat
                  api_base: "https://example.com/v1"
                  api_key: "sk-test"
                  ssl_verify: false
                model_info:
                  id: "00000004"
                  provider: provider_alpha
              - model_name: bundle-chat
                litellm_params:
                  model: openai/vendor-chat
                  api_base: "https://example.com/v1"
                  api_key: "sk-test"
                  ssl_verify: "/etc/ssl/certs/company.pem"
                model_info:
                  id: "00000005"
                  provider: provider_alpha
              - model_name: plain-chat
                litellm_params:
                  model: openai/vendor-chat
                  api_base: "https://example.com/v1"
                  api_key: "sk-test"
                model_info:
                  id: "00000006"
                  provider: provider_alpha
            """
        )

        payload = config_load.load_config(path)
        models = {model["model_name"]: model for model in payload["providers"][0]["models"]}
        self.assertEqual("false", models["balanced-chat"]["ssl_verify"])
        self.assertTrue(models["balanced-chat"]["ssl_verify_present"])
        self.assertEqual("/etc/ssl/certs/company.pem", models["bundle-chat"]["ssl_verify"])
        self.assertFalse(models["plain-chat"]["ssl_verify_present"])

        config_api.save_config(payload["providers"], path)
        saved = path.read_text(encoding="utf-8")
        self.assertIn("ssl_verify: false", saved)
        self.assertIn("ssl_verify: /etc/ssl/certs/company.pem", saved)
        # The route that stated nothing keeps stating nothing.
        self.assertEqual(2, saved.count("ssl_verify:"))

        # A second round trip is stable: the boolean is read back as one.
        reloaded = config_load.load_config(path)
        again = {model["model_name"]: model for model in reloaded["providers"][0]["models"]}
        self.assertEqual("false", again["balanced-chat"]["ssl_verify"])
        self.assertTrue(again["balanced-chat"]["ssl_verify_present"])

    def test_a_round_trip_keeps_a_routes_own_adapter_base_and_flag(self) -> None:
        """Three entry fields the app only reads must still be written back.

        A model-level ``api_base`` override was flattened onto the provider's
        base, an adapter prefix the app does not manage (``azure/``) was nested
        into ``openai/azure/…`` (changing which adapter serves the route), and
        the image-generation capability flag was coerced with ``bool()``, so the
        string ``"false"`` read as enabled and the first save flipped it on.
        """

        path = self.write_config(
            """
            providers:
              alpha:
                api_base: "https://alpha.test/v1"
                api_keys:
                  - name: default
                    value: "sk-alpha"
              beta:
                api_base: "https://beta.test/v1"
                api_keys:
                  - name: default
                    value: "sk-beta"
            model_list:
              - model_name: overridden
                litellm_params:
                  model: openai/vendor-a
                  api_base: "https://override.test/v1"
                  api_key: "sk-alpha"
                model_info:
                  id: "00000001"
                  provider: alpha
              - model_name: azure-route
                litellm_params:
                  model: azure/gpt-4o
                  api_base: "https://azure.test"
                  api_key: "sk-beta"
                model_info:
                  id: "00000002"
                  provider: beta
              - model_name: namespaced
                litellm_params:
                  model: meta-llama/Llama-3-70b
                  api_base: "https://beta.test/v1"
                  api_key: "sk-beta"
                model_info:
                  id: "00000003"
                  provider: beta
                  supports_responses_image_generation_tool: "false"
            """
        )

        payload = config_load.load_config(path)
        models = {model["model_name"]: model for provider in payload["providers"] for model in provider["models"]}
        self.assertEqual("https://override.test/v1", models["overridden"]["api_base"])
        self.assertEqual("azure/gpt-4o", models["azure-route"]["litellm_model"])
        self.assertFalse(models["namespaced"]["supports_responses_image_generation_tool"])

        config_api.save_config(payload["providers"], path)
        saved = path.read_text(encoding="utf-8")
        self.assertIn("https://override.test/v1", saved)
        self.assertIn("model: azure/gpt-4o", saved)
        self.assertIn("supports_responses_image_generation_tool: false", saved)
        # A model path that merely contains a slash is not an adapter: it keeps
        # the app's own prefix.
        self.assertIn("model: openai/meta-llama/Llama-3-70b", saved)

        # The second round trip is stable.
        reloaded = config_load.load_config(path)
        again = {model["model_name"]: model for provider in reloaded["providers"] for model in provider["models"]}
        self.assertEqual("https://override.test/v1", again["overridden"]["api_base"])
        self.assertEqual("azure/gpt-4o", again["azure-route"]["litellm_model"])
        self.assertFalse(again["namespaced"]["supports_responses_image_generation_tool"])

    def test_an_unmanaged_model_info_key_still_round_trips(self) -> None:
        """The app manages the context window only; other keys stay untouched."""
        path = self.write_config(
            """
            providers:
              provider_alpha:
                api_base: "https://example.com/v1"
                api_keys:
                  - name: default
                    value: "sk-test"
            model_list:
              - model_name: balanced-chat
                litellm_params:
                  model: openai/vendor-chat
                  api_base: "https://example.com/v1"
                  api_key: "sk-test"
                model_info:
                  id: "00000004"
                  provider: provider_alpha
                  max_output_tokens: 64000
            """
        )

        payload = config_load.load_config(path)
        model = payload["providers"][0]["models"][0]
        self.assertNotIn("max_output_tokens", model)
        self.assertEqual(64000, model["model_info_extra"]["max_output_tokens"])

        config_api.save_config(payload["providers"], path)
        source = path.read_text(encoding="utf-8")
        self.assertIn("max_output_tokens: 64000", source)

    def test_load_rejects_a_non_positive_public_model_context(self) -> None:
        path = self.write_config(
            """
            providers:
              provider_alpha:
                api_base: "https://example.com/v1"
                api_keys:
                  - name: default
                    value: "sk-test"
            model_list:
              - model_name: balanced-chat
                litellm_params:
                  model: openai/vendor-chat
                  api_base: "https://example.com/v1"
                  api_key: "sk-test"
                model_info:
                  id: "00000004"
                  provider: provider_alpha
                  max_input_tokens: -1
            """
        )
        with self.assertRaisesRegex(ValueError, "max_input_tokens must be a positive integer"):
            config_load.load_config(path)

    def test_load_rejects_removed_responses_endpoint_flag(self) -> None:
        path = self.write_config(
            """
            providers:
              provider_alpha:
                api_base: "https://example.com/v1"
                api_keys:
                  - name: default
                    value: "sk-test"
            model_list:
              - model_name: balanced-chat
                litellm_params:
                  model: openai/vendor-chat
                  api_base: "https://example.com/v1"
                  api_key: "sk-test"
                model_info:
                  id: "00000005"
                  provider: provider_alpha
                  supports_responses_endpoint: false
            """
        )

        with self.assertRaisesRegex(ValueError, "unsupported supports_responses_endpoint"):
            config_load.load_config(path)

    def test_single_upstream_url_surface_is_the_only_protocol_field(self) -> None:
        path = self.write_config(
            """
            providers:
              provider_alpha:
                api_base: "https://example.com/v1"
                api_keys:
                  - name: default
                    value: "sk-test"
            model_list:
              - model_name: balanced-chat
                litellm_params:
                  model: openai/vendor-chat
                  api_base: "https://example.com/v1"
                  api_key: "sk-test"
                model_info:
                  id: "00000006"
                  provider: provider_alpha
                  upstream_url_surface: openai/chat
                  supported_upstream_url_surfaces:
                    - openai/chat
                    - openai/responses
            """
        )

        payload = config_load.load_config(path)
        model = payload["providers"][0]["models"][0]

        self.assertEqual("openai/chat", model["upstream_url_surface"])
        self.assertNotIn("supported_upstream_url_surfaces", model)

        config_api.save_config(payload["providers"], path)
        saved = config_schema._load_yaml(path)["model_list"][0]["model_info"]
        self.assertEqual("openai/chat", saved["upstream_url_surface"])
        self.assertNotIn("supported_upstream_url_surfaces", saved)
        self.assertNotIn("supports_responses_endpoint", saved)

    def test_missing_protocol_fields_default_to_inferred_fallback_mode(self) -> None:
        path = self.write_config(
            """
            providers:
              provider_alpha:
                api_base: "https://example.com/v1"
                api_keys:
                  - name: default
                    value: "sk-test"
            model_list:
              - model_name: claude-shaped-public-name
                litellm_params:
                  model: openai/kimi-k3
                  api_base: "https://example.com/v1"
                  api_key: "sk-test"
                model_info:
                  id: "00000027"
                  provider: provider_alpha
            """
        )

        payload = config_load.load_config(path)
        model = payload["providers"][0]["models"][0]

        self.assertEqual("fallback", model["upstream_protocol_mode"])
        self.assertEqual("openai/chat", model["upstream_url_surface"])

    def test_fallback_protocol_inference_uses_exact_upstream_model(self) -> None:
        self.assertEqual(
            "openai/chat",
            config_schema.infer_upstream_fallback_surface("openai/kimi-k3"),
        )
        self.assertEqual(
            "openai/responses",
            config_schema.infer_upstream_fallback_surface("openai/gpt-5"),
        )
        self.assertEqual(
            "anthropic",
            config_schema.infer_upstream_fallback_surface("anthropic/claude-sonnet"),
        )
        # An Images name states the one wire such a route serves, so it stays
        # on the Chat inference its probe never contradicts.
        for image_model in (
            "openai/gpt-image-2",
            "openai/gpt-image-2.6-flare",
        ):
            with self.subTest(model=image_model):
                self.assertEqual(
                    "openai/chat",
                    config_schema.infer_upstream_fallback_surface(image_model),
                )

    def test_a_gpt_route_defaults_to_responses_pinned(self) -> None:
        """A GPT route starts pinned to Responses, its native wire.

        Responses is the wire the gpt family was built for; a route left on
        ``fallback`` pays the Chat bridge's rewrite on every request.  The
        pin is the same decision a Claude route makes for Messages, so a
        probe that finds Responses unsupported can still rewrite the surface
        and this mode keeps that answer pinned.  Every other family -- and
        every Images route, which answers neither chat wire -- keeps the old
        default: follow the client, fall back to Chat.
        """

        for model in ("openai/gpt-5", "gpt-5.1", "openai/gpt-5.1-codex"):
            with self.subTest(model=model):
                self.assertEqual(
                    "openai/responses",
                    config_schema.infer_upstream_fallback_surface(model),
                )
                self.assertEqual(
                    "fixed",
                    config_schema.inferred_upstream_protocol_mode(model),
                )
        self.assertEqual(
            "fixed",
            config_schema.default_upstream_protocol_mode("openai/responses", "openai/gpt-5"),
        )
        for model in (
            "openai/kimi-k3",
            "openai/qwen3.8-max",
            "azure/gpt-4o",
            "openai/gpt-image-2",
        ):
            with self.subTest(model=model):
                self.assertEqual(
                    "fallback",
                    config_schema.inferred_upstream_protocol_mode(model),
                )

        # A document that states no protocol fields reads back with the same
        # defaults the pane would have written, so the next save keeps them.
        path = self.write_config(
            """
            providers:
              gpt_channel:
                api_base: "https://example.com/v1"
                api_keys:
                  - name: default
                    value: "sk-test"
            model_list:
              - model_name: gpt-5
                litellm_params:
                  model: openai/gpt-5
                  api_base: "https://example.com/v1"
                  api_key: "sk-test"
                model_info:
                  id: "00000029"
                  provider: gpt_channel
            """
        )
        payload = config_load.load_config(path)
        model = payload["providers"][0]["models"][0]
        self.assertEqual("openai/responses", model["upstream_url_surface"])
        self.assertEqual("fixed", model["upstream_protocol_mode"])

    def test_a_claude_route_defaults_to_the_wire_it_serves(self) -> None:
        """A Claude route starts pinned to Messages, not on the client's wire.

        Claude models are reached through relay channels that mount Messages and
        refuse the Responses shape: one station answered every ``/responses``
        call for a Claude model with HTTP 400 "Claude Code <v> does not support
        this model", while the same bytes on ``/messages`` answered normally.
        Left on ``fallback``, every request first pays that refused round trip
        before the alternate surface is tried -- which is exactly the repeated
        failure a whole model group was producing.

        The mode follows the route's own surface, so a route the user pinned to
        another protocol keeps its choice, and a non-Claude, non-GPT route still
        follows the client.
        """

        self.assertEqual(
            "fixed",
            config_schema.default_upstream_protocol_mode("anthropic"),
        )
        for surface in ("openai/chat", "openai/responses", ""):
            self.assertEqual(
                "fallback",
                config_schema.default_upstream_protocol_mode(surface, "openai/kimi-k3"),
            )
        self.assertEqual(
            "fixed",
            config_schema.inferred_upstream_protocol_mode("anthropic/claude-sonnet"),
        )
        self.assertEqual(
            "fallback",
            config_schema.inferred_upstream_protocol_mode("openai/kimi-k3"),
        )

        # The same default is what a document that states no mode is read back
        # with, so the next save cannot silently return the route to fallback.
        path = self.write_config(
            """
            providers:
              claude_channel:
                api_base: "https://example.com/v1"
                api_keys:
                  - name: default
                    value: "sk-test"
            model_list:
              - model_name: claude-opus-5-5
                litellm_params:
                  model: anthropic/claude-opus-5-5
                  api_base: "https://example.com/v1"
                  api_key: "sk-test"
                model_info:
                  id: "00000028"
                  provider: claude_channel
            """
        )
        payload = config_load.load_config(path)
        model = payload["providers"][0]["models"][0]
        self.assertEqual("anthropic", model["upstream_url_surface"])
        self.assertEqual("fixed", model["upstream_protocol_mode"])

        config_api.save_config(payload["providers"], path)
        saved = config_schema._load_yaml(path)
        saved_info = saved["model_list"][0]["model_info"]
        self.assertEqual("anthropic", saved_info["upstream_url_surface"])
        self.assertEqual("fixed", saved_info["upstream_protocol_mode"])

        # A route that states its own mode keeps it: the pane offers 协议方式 on
        # every route, and re-deciding for the user would discard that edit.
        chosen = self.write_config(
            """
            providers:
              claude_channel:
                api_base: "https://example.com/v1"
                api_keys:
                  - name: default
                    value: "sk-test"
            model_list:
              - model_name: claude-opus-5-5
                litellm_params:
                  model: anthropic/claude-opus-5-5
                  api_base: "https://example.com/v1"
                  api_key: "sk-test"
                model_info:
                  id: "00000029"
                  provider: claude_channel
                  upstream_url_surface: anthropic
                  upstream_protocol_mode: fallback
            """
        )
        chosen_model = config_load.load_config(chosen)["providers"][0]["models"][0]
        self.assertEqual("fallback", chosen_model["upstream_protocol_mode"])

    def test_public_model_mapping_keeps_exact_namespaced_upstream_model(self) -> None:
        path = self.write_config(
            """
            providers:
              compat_provider:
                api_base: "https://example.com/v1"
                api_keys:
                  - name: default
                    value: "sk-test"
            model_list:
              - model_name: gpt-compatible
                litellm_params:
                  model: openai/vendor/glm-compatible
                  api_base: "https://example.com/v1"
                  api_key: "sk-test"
                model_info:
                  id: "00000026"
                  provider: compat_provider
                  upstream_url_surface: openai/responses
                  supported_upstream_url_surfaces: [openai/responses, openai/chat]
            litellm_settings:
              public_model_groups: [gpt-compatible]
            """
        )

        payload = config_load.load_config(path)
        model = payload["providers"][0]["models"][0]
        self.assertEqual("gpt-compatible", model["model_name"])
        self.assertEqual("openai/vendor/glm-compatible", model["litellm_model"])

        config_api.save_config(payload["providers"], path)
        saved = config_schema._load_yaml(path)
        entry = saved["model_list"][0]

        self.assertEqual("gpt-compatible", entry["model_name"])
        self.assertEqual("openai/vendor/glm-compatible", entry["litellm_params"]["model"])
        self.assertEqual(["gpt-compatible"], saved["litellm_settings"]["public_model_groups"])
        self.assertIn("model=gpt-compatible", entry["model_info"]["route_key"])
        self.assertIn("upstream=openai/vendor/glm-compatible", entry["model_info"]["route_key"])

    def test_load_uses_single_surface_and_drops_removed_ordered_list(self) -> None:
        path = self.write_config(
            """
            providers:
              provider_alpha:
                api_base: "https://example.com/v1"
                api_keys:
                  - name: default
                    value: "sk-test"
            model_list:
              - model_name: balanced-chat
                litellm_params:
                  model: openai/vendor-chat
                  api_base: "https://example.com/v1"
                  api_key: "sk-test"
                model_info:
                  id: "00000016"
                  provider: provider_alpha
                  upstream_url_surface: openai/chat
                  supported_upstream_url_surfaces:
                    - openai/responses
                    - anthropic
                    - openai/chat
            """
        )

        payload = config_load.load_config(path)
        model = payload["providers"][0]["models"][0]
        self.assertEqual("openai/chat", model["upstream_url_surface"])
        self.assertNotIn("supported_upstream_url_surfaces", model)

        config_api.save_config(payload["providers"], path)
        saved = config_schema._load_yaml(path)["model_list"][0]["model_info"]
        self.assertEqual("openai/chat", saved["upstream_url_surface"])
        self.assertNotIn("supported_upstream_url_surfaces", saved)

    def test_save_generates_random_deployment_token_and_explicit_route_key(self) -> None:
        path = self.write_config(
            """
            providers:
              compat_provider:
                api_base: "https://example.com/v1"
                api_keys:
                  - name: key-two
                    value: "sk-test"
            model_list: []
            """
        )
        payload = config_load.load_config(path)
        provider = payload["providers"][0]
        provider["models"].append({
            "enabled": True,
            "model_enabled": True,
            "provider": "compat_provider",
            "model_name": "balanced-chat",
            "litellm_model": "openai/default-chat",
            "api_base": "https://example.com/v1",
            "api_key": "sk-test",
            "api_key_name": "key-two",
            "order": "2",
            "ssl_verify": "",
            "ssl_verify_present": False,
            "deployment_id": "",
            "supports_responses_image_generation_tool": False,
            "supports_responses_image_generation_tool_present": False,
            "upstream_url_surface": "openai/responses",
            "supported_upstream_url_surfaces": ["openai/responses"],
            "entry_extra": {},
            "litellm_extra": {},
            "model_info_extra": {},
        })

        config_api.save_config(payload["providers"], path)
        reloaded_model = config_load.load_config(path)["providers"][0]["models"][0]

        self.assertRegex(reloaded_model["deployment_id"], r"^[0-9a-f]{8}$")
        saved = config_schema._load_yaml(path)["model_list"][0]
        self.assertEqual(
            "model=balanced-chat / provider=compat_provider / upstream=openai/default-chat / host=example.com / key=key-two / order=0",
            saved["model_info"]["route_key"],
        )
        self.assertEqual("key-two", saved["model_info"]["api_key_name"])

    def test_save_refuses_a_model_naming_a_key_the_provider_does_not_carry(self) -> None:
        """A dangling key name is never resolved to another slot.

        Falling back to the provider's first key would silently answer the route
        with a different credential — the wrong station group, the wrong quota —
        and nothing on screen would say so.  The write names the missing key
        instead, and the file keeps what it had.
        """

        path = self.write_config(
            """
            providers:
              compat_provider:
                api_base: "https://example.com/v1"
                api_keys:
                  - name: key-one
                    value: "sk-first"
                  - name: key-two
                    value: "sk-second"
            model_list:
              - model_name: balanced-chat
                litellm_params:
                  model: openai/default-chat
                  api_base: "https://example.com/v1"
                  api_key: "sk-second"
                model_info:
                  id: "00000009"
                  provider: compat_provider
                  api_key_name: key-two
                  upstream_url_surface: openai/responses
                  supported_upstream_url_surfaces: [openai/responses]
            """
        )
        before = path.read_text(encoding="utf-8")
        payload = config_load.load_config(path)
        model = payload["providers"][0]["models"][0]
        # The pane's own add names a key and carries no slot id; only Core's
        # binding step mints one, and a name it cannot resolve mints none.
        model["api_key_name"] = "GroupB"
        model["provider_key_id"] = ""
        model["api_key"] = ""

        with self.assertRaises(ValueError) as raised:
            config_api.save_config(payload["providers"], path)

        self.assertIn("GroupB", str(raised.exception))
        self.assertEqual(before, path.read_text(encoding="utf-8"))

    def test_save_keeps_a_model_that_names_no_key_unbound(self) -> None:
        """A keyless route follows the provider default without claiming a key.

        The entry carries the default credential — an anchor to that key, so a
        rotated credential keeps flowing — but records no key name and no slot
        id: the pane's own “no key” choice has to survive the read that follows
        Apply, or the row silently joins a key group the user never picked.
        """

        path = self.write_config(
            """
            providers:
              compat_provider:
                api_base: "https://example.com/v1"
                api_keys:
                  - name: key-one
                    value: "sk-first"
                  - name: key-two
                    value: "sk-second"
            model_list: []
            """
        )
        payload = config_load.load_config(path)
        provider = payload["providers"][0]
        provider["models"].append({
            "enabled": True,
            "model_enabled": True,
            "provider": "compat_provider",
            "model_name": "balanced-chat",
            "litellm_model": "openai/default-chat",
            "api_base": "https://example.com/v1",
            "api_key": "",
            "api_key_name": "",
            "provider_key_id": "",
            "order": "0",
            "deployment_id": "",
            "upstream_url_surface": "openai/responses",
            "entry_extra": {},
            "litellm_extra": {},
            "model_info_extra": {},
        })

        config_api.save_config(payload["providers"], path)
        saved = config_schema._load_yaml(path)["model_list"][0]

        self.assertEqual("sk-first", saved["litellm_params"]["api_key"])
        self.assertNotIn("api_key_name", saved["model_info"])
        self.assertNotIn("x-young-router-provider-key-id", saved["model_info"])

        # Reading the file back keeps the route unbound, and writing that same
        # view again changes nothing about the binding: a credential must never
        # become a claim.
        reloaded = config_load.load_config(path)
        model = reloaded["providers"][0]["models"][0]
        self.assertEqual("", model["api_key_name"])
        self.assertEqual("", model["provider_key_id"])
        config_api.save_config(reloaded["providers"], path, document=reloaded.get("document"))
        again = config_load.load_config(path)["providers"][0]["models"][0]
        self.assertEqual("", again["api_key_name"])
        self.assertEqual("", again["provider_key_id"])
        entry = config_schema._load_yaml(path)["model_list"][0]
        self.assertNotIn("api_key_name", entry["model_info"])
        self.assertEqual("sk-first", entry["litellm_params"]["api_key"])

    def test_save_binds_a_route_the_user_gives_a_key_again(self) -> None:
        """Choosing a key again clears the “no key” record and follows that key."""

        path = self.write_config(
            """
            providers:
              compat_provider:
                api_base: "https://example.com/v1"
                api_keys:
                  - name: key-one
                    value: "sk-first"
                  - name: GroupB
                    value: "sk-second"
            model_list: []
            """
        )
        payload = config_load.load_config(path)
        provider = payload["providers"][0]
        provider["models"].append({
            "enabled": True,
            "model_enabled": True,
            "provider": "compat_provider",
            "model_name": "unbound-chat",
            "litellm_model": "openai/default-chat",
            "api_base": "https://example.com/v1",
            "api_key": "",
            "api_key_name": "",
            "provider_key_id": "",
            "order": "0",
            "deployment_id": "",
            "upstream_url_surface": "openai/responses",
            "entry_extra": {},
            "litellm_extra": {},
            "model_info_extra": {},
        })
        config_api.save_config(payload["providers"], path, document=payload.get("document"))
        self.assertEqual(
            "unbound",
            config_schema._load_yaml(path)["model_list"][0]["model_info"]["x-young-router-key-binding"],
        )

        # The user now picks the second key: the route claims it, and the
        # unbound record goes away instead of contradicting the binding.
        payload = config_load.load_config(path)
        model = payload["providers"][0]["models"][0]
        second = payload["providers"][0]["api_keys"][1]
        model["api_key_name"] = second["name"]
        model["provider_key_id"] = second["id"]
        config_api.save_config(payload["providers"], path, document=payload.get("document"))

        entry = config_schema._load_yaml(path)["model_list"][0]
        self.assertNotIn("x-young-router-key-binding", entry["model_info"])
        self.assertEqual(second["name"], entry["model_info"]["api_key_name"])
        self.assertEqual(second["id"], entry["model_info"]["x-young-router-provider-key-id"])
        self.assertEqual("sk-second", entry["litellm_params"]["api_key"])
        reloaded = config_load.load_config(path)["providers"][0]["models"][0]
        self.assertEqual(second["name"], reloaded["api_key_name"])
        self.assertNotIn("x-young-router-key-binding", reloaded["model_info_extra"])

    def test_save_keeps_a_disabled_keyless_route_unbound(self) -> None:
        """A parked route keeps its own credential and claims no key."""

        path = self.write_config(
            """
            providers:
              compat_provider:
                api_base: "https://example.com/v1"
                api_keys:
                  - name: key-one
                    value: "sk-first"
            model_list: []
            """
        )
        payload = config_load.load_config(path)
        payload["providers"][0]["models"].append({
            "enabled": False,
            "model_enabled": False,
            "provider": "compat_provider",
            "model_name": "parked-chat",
            "litellm_model": "openai/default-chat",
            "api_base": "https://example.com/v1",
            "api_key": "sk-own",
            "api_key_name": "",
            "provider_key_id": "",
            "order": "0",
            "deployment_id": "",
            "upstream_url_surface": "openai/responses",
            "entry_extra": {},
            "litellm_extra": {},
            "model_info_extra": {},
        })

        config_api.save_config(payload["providers"], path, document=payload.get("document"))

        entry = config_schema._load_yaml(path.with_name("config.disabled-models.yaml"))[
            "disabled_model_list"
        ][0]
        self.assertEqual("unbound", entry["model_info"]["x-young-router-key-binding"])
        self.assertNotIn("api_key_name", entry["model_info"])
        self.assertNotIn("x-young-router-provider-key-id", entry["model_info"])
        self.assertEqual("sk-own", entry["litellm_params"]["api_key"])
        self.assertEqual(
            "",
            config_load.load_config(path)["providers"][0]["models"][0]["api_key_name"],
        )

    def test_save_keeps_a_disabled_route_naming_a_missing_key(self) -> None:
        """A disabled route is not served, so it keeps its own key reference."""

        path = self.write_config(
            """
            providers:
              compat_provider:
                api_base: "https://example.com/v1"
                api_keys:
                  - name: key-one
                    value: "sk-first"
            model_list: []
            """
        )
        payload = config_load.load_config(path)
        payload["providers"][0]["models"].append({
            "enabled": False,
            "model_enabled": False,
            "provider": "compat_provider",
            "model_name": "balanced-chat",
            "litellm_model": "openai/default-chat",
            "api_base": "https://example.com/v1",
            "api_key": "",
            "api_key_name": "GroupB",
            "provider_key_id": "",
            "order": "0",
            "deployment_id": "",
            "upstream_url_surface": "openai/responses",
            "entry_extra": {},
            "litellm_extra": {},
            "model_info_extra": {},
        })

        config_api.save_config(payload["providers"], path)

        disabled = config_schema._load_yaml(path.with_name("config.disabled-models.yaml"))
        entry = disabled["disabled_model_list"][0]
        # The route keeps the key it names — never the provider's first key, and
        # never a credential it did not choose.
        self.assertEqual("GroupB", entry["model_info"]["api_key_name"])
        self.assertNotIn("api_key", entry["litellm_params"])
        self.assertNotIn("x-young-router-provider-key-id", entry["model_info"])

    def test_save_allows_duplicate_route_key_for_distinct_deployments(self) -> None:
        path = self.write_config(
            """
            providers:
              compat_provider:
                api_base: "https://example.com/v1"
                api_keys:
                  - name: key-two
                    value: "sk-test"
            model_list:
              - model_name: default-chat
                litellm_params:
                  model: openai/default-chat
                  api_base: "https://example.com/v1"
                  api_key: "sk-test"
                  order: 2
                model_info:
                  id: "00000007"
                  provider: compat_provider
                  upstream_url_surface: openai/responses
                  supported_upstream_url_surfaces: [openai/responses]
              - model_name: default-chat
                litellm_params:
                  model: openai/default-chat
                  api_base: "https://example.com/v1"
                  api_key: "sk-test"
                  order: 2
                model_info:
                  id: "00000008"
                  provider: compat_provider
                  upstream_url_surface: openai/responses
                  supported_upstream_url_surfaces: [openai/responses]
            """
        )
        payload = config_load.load_config(path)

        config_api.save_config(payload["providers"], path)

        saved = config_schema._load_yaml(path)["model_list"]
        self.assertEqual(
            ["00000007", "00000008"],
            [entry["model_info"]["id"] for entry in saved],
        )
        self.assertEqual(
            [
                "model=default-chat / provider=compat_provider / upstream=openai/default-chat / host=example.com / key=key-two / order=0",
                "model=default-chat / provider=compat_provider / upstream=openai/default-chat / host=example.com / key=key-two / order=0",
            ],
            [entry["model_info"]["route_key"] for entry in saved],
        )

    def test_save_route_key_includes_public_model_name(self) -> None:
        path = self.write_config(
            """
            providers:
              openrouter:
                api_base: "https://openrouter.ai/api/v1"
                api_keys:
                  - name: default
                    value: "sk-test"
            model_list:
              - model_name: vendor-chat
                litellm_params:
                  model: openai/vendor/vendor-chat
                  api_base: "https://openrouter.ai/api/v1"
                  api_key: "sk-test"
                  order: 1
                model_info:
                  id: "00000018"
                  provider: openrouter
                  upstream_url_surface: openai/responses
                  supported_upstream_url_surfaces: [openai/responses]
              - model_name: llmwebsearch
                litellm_params:
                  model: openai/vendor/vendor-chat
                  api_base: "https://openrouter.ai/api/v1"
                  api_key: "sk-test"
                  order: 1
                model_info:
                  id: "00000019"
                  provider: openrouter
                  upstream_url_surface: openai/responses
                  supported_upstream_url_surfaces: [openai/responses]
            """
        )
        payload = config_load.load_config(path)

        config_api.save_config(payload["providers"], path)

        saved = config_schema._load_yaml(path)["model_list"]
        route_keys = [entry["model_info"]["route_key"] for entry in saved]
        self.assertEqual(
            [
                "model=vendor-chat / provider=openrouter / upstream=openai/vendor/vendor-chat / host=openrouter.ai / key=default / order=0",
                "model=llmwebsearch / provider=openrouter / upstream=openai/vendor/vendor-chat / host=openrouter.ai / key=default / order=0",
            ],
            route_keys,
        )
        self.assertNotEqual(route_keys[0], route_keys[1])

    def test_save_preserves_a_full_api_endpoint_for_protocol_aware_routing(self) -> None:
        path = self.write_config(
            """
            providers:
              endpoint_provider:
                api_base: "https://example.com/v1/messages/"
                api_keys:
                  - name: default
                    value: "sk-test"
            model_list:
              - model_name: default-chat
                litellm_params:
                  model: anthropic/claude-compatible
                  api_base: "https://example.com/v1/messages/"
                  api_key: "sk-test"
                model_info:
                  id: "00000020"
                  provider: endpoint_provider
                  upstream_url_surface: anthropic
                  supported_upstream_url_surfaces: [anthropic]
            """
        )
        payload = config_load.load_config(path)

        config_api.save_config(payload["providers"], path)

        saved = config_schema._load_yaml(path)
        self.assertEqual(
            saved["providers"]["endpoint_provider"]["api_base"],
            "https://example.com/v1/messages",
        )
        self.assertEqual(
            saved["model_list"][0]["litellm_params"]["api_base"],
            "https://example.com/v1/messages",
        )

    def test_save_preserves_an_unversioned_complete_api_endpoint(self) -> None:
        path = self.write_config(
            """
            providers:
              endpoint_provider:
                api_base: "https://example.com/messages/"
                api_keys:
                  - name: default
                    value: "sk-test"
            model_list:
              - model_name: default-chat
                litellm_params:
                  model: anthropic/claude-compatible
                  api_base: "https://example.com/messages/"
                  api_key: "sk-test"
                model_info:
                  id: "00000022"
                  provider: endpoint_provider
                  upstream_url_surface: anthropic
                  supported_upstream_url_surfaces: [anthropic]
            """
        )
        payload = config_load.load_config(path)

        config_api.save_config(payload["providers"], path)

        saved = config_schema._load_yaml(path)
        self.assertEqual(
            saved["providers"]["endpoint_provider"]["api_base"],
            "https://example.com/messages",
        )

    def test_save_adds_https_and_v1_to_a_bare_provider_host(self) -> None:
        path = self.write_config(
            """
            providers:
              endpoint_provider:
                api_base: "example.com"
                api_keys:
                  - name: default
                    value: "sk-test"
            model_list:
              - model_name: default-chat
                litellm_params:
                  model: openai/compatible
                  api_base: "example.com"
                  api_key: "sk-test"
                model_info:
                  id: "00000021"
                  provider: endpoint_provider
                  upstream_url_surface: openai/responses
                  supported_upstream_url_surfaces: [openai/responses]
            """
        )
        payload = config_load.load_config(path)

        config_api.save_config(payload["providers"], path)

        saved = config_schema._load_yaml(path)
        self.assertEqual(
            saved["providers"]["endpoint_provider"]["api_base"],
            "https://example.com/v1",
        )

    def test_save_makes_generated_deployment_tokens_unique(self) -> None:
        path = self.write_config(
            """
            providers:
              backup_provider:
                api_base: "https://example.com/v1"
                api_keys:
                  - name: default
                    value: "sk-test"
            model_list: []
            """
        )
        payload = config_load.load_config(path)
        provider = payload["providers"][0]
        base_model = {
            "enabled": True,
            "model_enabled": True,
            "provider": "backup_provider",
            "model_name": "default-chat",
            "litellm_model": "openai/default-chat",
            "api_base": "https://example.com/v1",
            "api_key": "sk-test",
            "api_key_name": "default",
            "order": "",
            "ssl_verify": "",
            "ssl_verify_present": False,
            "deployment_id": "",
            "supports_responses_image_generation_tool": False,
            "supports_responses_image_generation_tool_present": False,
            "upstream_url_surface": "openai/responses",
            "supported_upstream_url_surfaces": ["openai/responses"],
            "entry_extra": {},
            "litellm_extra": {},
            "model_info_extra": {},
        }
        second_model = dict(base_model)
        second_model["order"] = "2"
        provider["models"].extend([dict(base_model), second_model])

        config_api.save_config(payload["providers"], path)
        models = config_load.load_config(path)["providers"][0]["models"]

        deployment_ids = [model["deployment_id"] for model in models]
        self.assertEqual(2, len(set(deployment_ids)))
        self.assertTrue(all(re.fullmatch(r"[0-9a-f]{8}", value) for value in deployment_ids))

    def test_missing_or_blank_order_defaults_to_zero(self) -> None:
        """The app's automatic order starts at 0, the slot of its own first route."""
        path = self.write_config(
            """
            providers:
              compat_provider:
                api_base: "https://example.com/v1"
                api_keys:
                  - name: default
                    value: "sk-test"
                  - name: backup
                    value: "sk-test-2"
            model_list:
              - model_name: gpt-image-2
                litellm_params:
                  model: openai/gpt-image-2
                  api_base: "https://example.com/v1"
                  api_key: "sk-test"
                model_info:
                  id: "00000009"
                  provider: compat_provider
                  upstream_url_surface: openai/responses
                  supported_upstream_url_surfaces: [openai/responses]
              - model_name: gpt-image-2
                litellm_params:
                  model: openai/gpt-image-2
                  api_base: "https://example.com/v1"
                  api_key: "sk-test-2"
                  order: ""
                model_info:
                  id: "0000000a"
                  provider: compat_provider
                  upstream_url_surface: openai/responses
                  supported_upstream_url_surfaces: [openai/responses]
            """
        )

        payload = config_load.load_config(path)
        models = payload["providers"][0]["models"]

        self.assertEqual(["0", "0"], [model["order"] for model in models])

        config_api.save_config(payload["providers"], path)
        saved = config_schema._load_yaml(path)["model_list"]
        self.assertEqual([0, 0], [entry["litellm_params"]["order"] for entry in saved])
        self.assertEqual(
            [
                "model=gpt-image-2 / provider=compat_provider / upstream=openai/gpt-image-2 / host=example.com / key=default / order=0",
                "model=gpt-image-2 / provider=compat_provider / upstream=openai/gpt-image-2 / host=example.com / key=backup / order=0",
            ],
            [entry["model_info"]["route_key"] for entry in saved],
        )

    def test_a_stale_model_info_order_does_not_survive_a_save(self) -> None:
        """The number the pane shows must be the number the router ranks.

        ``model_info.order`` used to be copied through the entry's leftover
        fields, and the dumper only rewrote it when the integer tier differed
        from the stated order.  A route whose manual order was set back to 0
        therefore kept displaying its old 0.35 while LiteLLM ranked it at the
        same tier as every other 0 -- two routes the user had separated looked
        tied, and the one they put first was selected at random.
        """

        path = self.write_config(
            """
            providers:
              compat_provider:
                api_base: "https://example.com/v1"
                api_keys:
                  - name: default
                    value: "sk-test"
            model_list:
              - model_name: default-chat
                litellm_params:
                  model: openai/vendor-model
                  api_base: "https://example.com/v1"
                  api_key: "sk-test"
                  order: 0
                model_info:
                  id: "0000000d"
                  provider: compat_provider
                  order: 0.35
                  x-young-router-manual-order: 0
                  x-young-router-order-mode: manual
                  upstream_url_surface: openai/responses
                  supported_upstream_url_surfaces: [openai/responses]
            """
        )

        payload = config_load.load_config(path)
        model = payload["providers"][0]["models"][0]
        self.assertNotIn("order", model["model_info_extra"])

        config_api.save_config(payload["providers"], path)
        saved = config_schema._load_yaml(path)["model_list"][0]
        self.assertEqual(0, saved["litellm_params"]["order"])
        self.assertEqual(0, saved["model_info"]["order"])

        # And the editor reads that same number back, not the stale one.
        reread = config_load.load_config(path)["providers"][0]["models"][0]
        self.assertEqual(0, reread["effective_order"])

    def test_negative_and_fractional_orders_round_trip_as_numbers(self) -> None:
        path = self.write_config(
            """
            providers:
              compat_provider:
                api_base: "https://example.com/v1"
                api_keys:
                  - name: default
                    value: "sk-test"
            model_list:
              - model_name: default-chat
                litellm_params:
                  model: openai/negative
                  api_base: "https://example.com/v1"
                  api_key: "sk-test"
                  order: -2.5
                model_info:
                  id: "0000000b"
                  provider: compat_provider
                  upstream_url_surface: openai/responses
                  supported_upstream_url_surfaces: [openai/responses]
              - model_name: default-chat
                litellm_params:
                  model: openai/fractional
                  api_base: "https://example.com/v1"
                  api_key: "sk-test"
                  order: 0.25
                model_info:
                  id: "0000000c"
                  provider: compat_provider
                  upstream_url_surface: openai/responses
                  supported_upstream_url_surfaces: [openai/responses]
            """
        )

        payload = config_load.load_config(path)
        models = payload["providers"][0]["models"]
        self.assertEqual(["-2.5", "0.25"], [model["order"] for model in models])

        config_api.save_config(payload["providers"], path)
        saved = config_schema._load_yaml(path)["model_list"]
        # LiteLLM compares an integer tier, so the config states the order on a
        # hundredths ladder; the number the user set stays on ``model_info``.
        # LiteLLM compares an integer tier, so the two distinct orders become
        # ranks 0 and 1 -- exact however many decimal places the order states.
        self.assertEqual([0, 1], [entry["litellm_params"]["order"] for entry in saved])
        self.assertEqual([-2.5, 0.25], [entry["model_info"]["order"] for entry in saved])
        self.assertEqual(
            [
                "model=default-chat / provider=compat_provider / upstream=openai/negative / host=example.com / key=default / order=0",
                "model=default-chat / provider=compat_provider / upstream=openai/fractional / host=example.com / key=default / order=1",
            ],
            [entry["model_info"]["route_key"] for entry in saved],
        )
        # And the editor reads the user's number back, not the ladder.
        round_tripped = config_load.load_config(path)["providers"][0]["models"]
        self.assertEqual(["-2.5", "0.25"], [model["order"] for model in round_tripped])

    def test_non_numeric_order_is_rejected(self) -> None:
        path = self.write_config(
            """
            providers:
              compat_provider:
                api_base: "https://example.com/v1"
                api_keys:
                  - name: default
                    value: "sk-test"
            model_list: []
            """
        )
        payload = config_load.load_config(path)
        model = {
            "enabled": True,
            "model_enabled": True,
            "provider": "compat_provider",
            "model_name": "default-chat",
            "litellm_model": "openai/default-chat",
            "api_base": "https://example.com/v1",
            "api_key": "sk-test",
            "api_key_name": "default",
            "order": "first",
            "ssl_verify": "",
            "ssl_verify_present": False,
            "deployment_id": "",
            "supports_responses_image_generation_tool": False,
            "supports_responses_image_generation_tool_present": False,
            "upstream_url_surface": "openai/responses",
            "supported_upstream_url_surfaces": ["openai/responses"],
            "entry_extra": {},
            "litellm_extra": {},
            "model_info_extra": {},
        }
        payload["providers"][0]["models"].append(model)

        with self.assertRaisesRegex(ValueError, "Invalid route order"):
            config_api.save_config(payload["providers"], path)

    def test_load_rejects_unsupported_semantic_deployment_id(self) -> None:
        path = self.write_config(
            """
            providers:
              provider_alpha:
                api_base: "https://example.com/v1"
                api_keys:
                  - name: default
                    value: "sk-test"
            model_list:
              - model_name: default-chat
                litellm_params:
                  model: openai/default-chat
                  api_base: "https://example.com/v1"
                  api_key: "sk-test"
                model_info:
                  id: openai-default-chat-provider_alpha-team-o1
                  provider: provider_alpha
            """
        )

        with self.assertRaisesRegex(ValueError, "model_info.id"):
            config_load.load_config(path)

    def test_load_rejects_provider_scalar_api_key(self) -> None:
        path = self.write_config(
            """
            providers:
              provider_alpha:
                api_base: "https://example.com/v1"
                api_key: "sk-test"
            model_list: []
            """
        )

        with self.assertRaisesRegex(ValueError, "unsupported scalar api_key"):
            config_load.load_config(path)

    def test_load_rejects_unsupported_upstream_api_mode(self) -> None:
        path = self.write_config(
            """
            providers:
              provider_alpha:
                api_base: "https://example.com/v1"
                api_keys:
                  - name: default
                    value: "sk-test"
            model_list:
              - model_name: default-chat
                litellm_params:
                  model: openai/default-chat
                  api_base: "https://example.com/v1"
                  api_key: "sk-test"
                model_info:
                  id: "00000007"
                  provider: provider_alpha
                  upstream_api_mode: openai/chat
            """
        )

        with self.assertRaisesRegex(ValueError, "unsupported upstream_api_mode"):
            config_load.load_config(path)

    def test_load_rejects_unsupported_callbacks(self) -> None:
        path = self.write_config(
            """
            providers:
              provider_alpha:
                api_base: "https://example.com/v1"
                api_keys:
                  - name: default
                    value: "sk-test"
            model_list: []
            litellm_settings:
              callbacks:
                - young_router.callbacks.image_generation_routing_hook
                - example.unsupported_callback
            """
        )

        with self.assertRaisesRegex(ValueError, "unsupported callback"):
            config_load.load_config(path)

    def test_example_config_uses_current_schema(self) -> None:
        example = ROOT / "config.example.yaml"
        text = example.read_text(encoding="utf-8")

        self.assertNotRegex(text, r"(?m)^  [^:\n]+:\n(?:    .*\n)*    api_key:")
        self.assertNotIn("disabled_api_keys", text)
        self.assertNotIn("upstream_api_mode", text)
        self.assertNotIn("supported_upstream_api_modes", text)
        self.assertGreater(len(config_load.load_config(example)["providers"]), 0)

    def test_example_config_starts_with_one_deletable_provider(self) -> None:
        example = ROOT / "config.example.yaml"
        payload = config_load.load_config(example)

        self.assertEqual(["default"], [provider["name"] for provider in payload["providers"]])
        self.assertEqual(1, len(payload["providers"][0]["models"]))
        self.assertEqual("default-chat", payload["providers"][0]["models"][0]["model_name"])

    def test_save_rejects_stale_editor_revision(self) -> None:
        path = self.write_config(
            """
            providers:
              compat_provider:
                api_base: "https://example.com/v1"
                api_keys:
                  - name: default
                    value: "sk-test"
            model_list:
              - model_name: balanced-chat
                litellm_params:
                  model: openai/default-chat
                  api_base: "https://example.com/v1"
                  api_key: "sk-test"
                model_info:
                  id: "00000008"
                  provider: compat_provider
                  alias_target: default-chat
                  upstream_url_surface: openai/responses
                  supported_upstream_url_surfaces: [openai/responses]
            """
        )
        payload = config_load.load_config(path)
        path.write_text(
            textwrap.dedent(
                """
                providers:
                  compat_provider:
                    api_base: "https://example.com/v1"
                    api_keys:
                      - name: default
                        value: "sk-test"
                model_list: []
                litellm_settings:
                  public_model_groups: []
                """
            ).lstrip(),
            encoding="utf-8",
        )

        with self.assertRaisesRegex(ValueError, "changed on disk"):
            config_api.save_config(payload["providers"], path, payload["revision"])

    def test_save_restricts_active_and_backup_configuration_permissions(self) -> None:
        path = self.write_config(
            """
            providers:
              primary:
                api_base: "https://example.test/v1"
                api_keys:
                  - name: default
                    value: "synthetic-secret"
            model_list: []
            """
        )
        path.chmod(0o644)
        payload = config_load.load_config(path)

        result = config_api.save_config(payload["providers"], path, payload["revision"])

        self.assertEqual(0o600, stat.S_IMODE(path.stat().st_mode))
        self.assertEqual(0o600, stat.S_IMODE(Path(result["backup"]).stat().st_mode))

    def test_save_uses_imported_document_as_the_complete_base(self) -> None:
        target = self.write_config(
            """
            providers:
              local:
                api_base: "https://local.example.test/v1"
                api_keys:
                  - name: default
                    value: "sk-local"
            model_list:
              - model_name: local-chat
                litellm_params:
                  model: openai/local-chat
                  api_base: "https://local.example.test/v1"
                  api_key: "sk-local"
                model_info:
                  id: "00000061"
                  provider: local
                  upstream_url_surface: openai/responses
                  supported_upstream_url_surfaces: [openai/responses]
            general_settings:
              master_key: sk-local-litellm
              ui: true
              source: local
            router_settings:
              routing_strategy: local-only
            """
        )
        source_dir = target.parent / "import-source"
        source_dir.mkdir()
        source = source_dir / "config.yaml"
        source.write_text(
            textwrap.dedent(
                """
                providers:
                  imported:
                    api_base: "https://imported.example.test/v1"
                    api_keys:
                      - name: default
                        value: "sk-imported"
                model_list:
                  - model_name: imported-chat
                    litellm_params:
                      model: openai/imported-chat
                      api_base: "https://imported.example.test/v1"
                      api_key: "sk-imported"
                    model_info:
                      id: "00000062"
                      provider: imported
                      upstream_url_surface: openai/responses
                      supported_upstream_url_surfaces: [openai/responses]
                general_settings:
                  master_key: sk-local-litellm
                  ui: false
                  source: imported
                router_settings:
                  routing_strategy: imported-priority
                """
            ).lstrip(),
            encoding="utf-8",
        )
        imported = config_load.load_config(source)
        target_payload = config_load.load_config(target)

        result = config_api.save_config(
            imported["providers"],
            target,
            target_payload["revision"],
            imported["document"],
        )
        saved = config_schema._load_yaml(target)

        self.assertEqual("imported-priority", saved["router_settings"]["routing_strategy"])
        self.assertEqual("imported", saved["general_settings"]["source"])
        self.assertFalse(saved["general_settings"]["ui"])
        self.assertEqual({"imported"}, set(saved["providers"]))
        self.assertEqual(result["document"]["config"], target.read_text(encoding="utf-8"))

    def test_imported_document_cannot_bypass_target_revision_check(self) -> None:
        target = self.write_config(
            """
            providers:
              target:
                api_base: "https://target.example.test/v1"
                api_keys:
                  - name: default
                    value: "sk-target"
            model_list: []
            """
        )
        source = target.with_name("source.yaml")
        source.write_text(
            textwrap.dedent(
                """
                providers:
                  source:
                    api_base: "https://source.example.test/v1"
                    api_keys:
                      - name: default
                        value: "sk-source"
                model_list: []
                """
            ).lstrip(),
            encoding="utf-8",
        )
        imported = config_load.load_config(source)
        target_payload = config_load.load_config(target)
        target.write_text(
            target.read_text(encoding="utf-8") + "\nrouter_settings: {}\n",
            encoding="utf-8",
        )

        with self.assertRaisesRegex(ValueError, "changed on disk"):
            config_api.save_config(
                imported["providers"],
                target,
                target_payload["revision"],
                imported["document"],
            )


class ConfigBackupRetentionTests(unittest.TestCase):
    """A save keeps a hand-undoable copy, not the whole edit history.

    Every Apply copies the document it is about to replace.  Nothing removed
    those copies, so an installation opened a few hundred times held a thousand
    of them and nineteen megabytes of configuration history no pane reads.
    """

    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.path = self.root / "config.yaml"
        self.path.write_text(
            textwrap.dedent(
                """
                providers:
                  primary:
                    api_base: "https://example.test/v1"
                    api_keys:
                      - name: default
                        value: "sk-replace-me-secret"
                model_list:
                  - model_name: default-chat
                    litellm_params:
                      model: openai/default-chat
                      api_base: "https://example.test/v1"
                      api_key: "sk-replace-me-secret"
                    model_info:
                      id: "00000091"
                      provider: primary
                """
            ).lstrip(),
            encoding="utf-8",
        )

    def _apply(self) -> dict:
        loaded = config_api.load_config(self.path)
        return config_api.save_config(
            loaded["providers"],
            self.path,
            _revision_of(self.path),
            loaded["document"],
        )

    def test_only_the_newest_copies_of_one_document_survive(self) -> None:
        for _ in range(config_api.BACKUP_RETENTION + 3):
            self._apply()

        before = sorted(
            candidate.name
            for candidate in self.root.glob("config.yaml.bak-*")
        )
        pre_apply = self.path.read_text(encoding="utf-8")
        self._apply()

        stamps = sorted(
            candidate.name
            for candidate in self.root.glob("config.yaml.bak-*")
        )
        self.assertEqual(config_api.BACKUP_RETENTION, len(stamps))
        # Rotation drops the oldest copies, never the one written a moment
        # ago: that copy is the document this Apply replaced.
        self.assertIn(before[-1], stamps)
        self.assertNotIn(before[0], stamps)
        newest = self.root / f"config.yaml.bak-{_newest_stamp(self.root)}"
        self.assertNotIn(newest.name, before)
        self.assertEqual(pre_apply, newest.read_text(encoding="utf-8"))

    def test_a_copy_this_build_did_not_write_is_never_deleted(self) -> None:
        """A hand-made name states an intent no rotation rule can know."""

        handmade = self.root / "config.yaml.bak-before-key-switch-20260920-215017"
        handmade.write_text("kept\n", encoding="utf-8")

        for _ in range(config_api.BACKUP_RETENTION + 2):
            self._apply()

        self.assertTrue(handmade.exists())
        self.assertEqual("kept\n", handmade.read_text(encoding="utf-8"))

    def test_the_stamped_copies_still_bound_the_disabled_companion(self) -> None:
        companion = config_api._disabled_models_path(self.path)
        companion.write_text("disabled_model_list: []\n", encoding="utf-8")

        for _ in range(config_api.BACKUP_RETENTION + 3):
            self._apply()
            # A copy is only written when the file it guards exists, so the
            # companion has to be present before each save that may drop it.
            companion.write_text("disabled_model_list: []\n", encoding="utf-8")

        self.assertEqual(
            config_api.BACKUP_RETENTION,
            len(list(self.root.glob(f"{companion.name}.bak-*"))),
        )


def _revision_of(path: Path) -> str:
    return config_schema._config_revision(path)


def _newest_stamp(root: Path) -> str:
    stamps = sorted(
        candidate.name.rsplit(".bak-", 1)[1]
        for candidate in root.glob("config.yaml.bak-*")
        if re.fullmatch(r"config\.yaml\.bak-\d{8}-\d{6}-\d{6}", candidate.name)
    )
    return stamps[-1]


class YamlTextParseReuseTests(unittest.TestCase):
    """One settings action must not re-parse the same document ten times.

    A key deletion validated, wrote, and re-read the same 40 KB config, and
    every one of those steps walked the whole document from the text.  The
    scan is now shared by the hash of the text, so a repeated text is answered
    with a value the very same parse produced.
    """

    def test_the_same_text_is_parsed_once(self) -> None:
        text = textwrap.dedent(
            """
            providers:
              primary:
                api_base: "https://example.test/v1"
                api_keys:
                  - name: default
                    value: "sk-replace-me-secret"
            model_list:
              - model_name: default-chat
                model_info:
                  id: "00000071"
                litellm_params:
                  model: openai/default-chat
                  api_base: "https://example.test/v1"
                  api_key: "sk-replace-me-secret"
            litellm_settings:
              callbacks: ["young_router.callbacks.image_generation_routing_hook"]
            """
        ).lstrip()
        parses = 0
        real_yaml_load = config_schema._yaml_load

        def counting_yaml_load(document: str) -> object:
            nonlocal parses
            parses += 1
            return real_yaml_load(document)

        with unittest.mock.patch.object(config_schema, "_yaml_load", counting_yaml_load):
            first = config_schema.load_yaml_text(text, Path("config.yaml"))
            # A second copy of the same document, as the commit path builds it.
            second = config_schema.load_yaml_text(str(text), Path("config.yaml"))
        self.assertEqual(1, parses)
        self.assertEqual(first, second)
        # The caller owns its mapping: mutating one may not reach the next
        # reader, which is served from the parse this one already produced.
        first["model_list"].clear()
        third = config_schema.load_yaml_text(text, Path("config.yaml"))
        self.assertEqual(1, len(third["model_list"]))
        self.assertEqual(1, parses)

    def test_a_different_document_is_never_answered_from_the_cache(self) -> None:
        first = textwrap.dedent(
            """
            providers:
              primary:
                api_base: "https://example.test/v1"
                api_keys:
                  - name: default
                    value: "sk-replace-me-secret"
            model_list: []
            """
        ).lstrip()
        second = first.replace("default", "secondary")
        loaded_first = config_schema.load_yaml_text(first, Path("config.yaml"))
        loaded_second = config_schema.load_yaml_text(second, Path("config.yaml"))
        self.assertEqual("default", loaded_first["providers"]["primary"]["api_keys"][0]["name"])
        self.assertEqual("secondary", loaded_second["providers"]["primary"]["api_keys"][0]["name"])

    def test_a_structurally_unsafe_document_still_fails_every_time(self) -> None:
        bomb = "a: &a [*a]\n"
        for _ in range(3):
            with self.assertRaises(ValueError):
                config_schema.load_yaml_text(bomb, Path("config.yaml"))


    def test_one_provider_serves_its_accounts_and_its_keys_as_peer_routes(self) -> None:
        """A route answers with the one credential it names.

        An OpenAI row is the service, and its routes pick what serves them: an
        account through the ChatGPT adapter, or a custom key as an ordinary
        OpenAI route at the provider's address.  One route is one deployment of
        one credential, and the route id a credential produces survives a second
        save, so the routes table keeps one identity per account.

        Writing a route once per credential is the shape this replaces: every
        route answered with every credential, so the pane listed each model under
        every account and key at once and could not say which one it belonged to.
        """

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text("providers: {}\nmodel_list: []\n", encoding="utf-8")
            provider = {
                "name": "OpenAI",
                "enabled": True,
                "auth_kind": "openai_login",
                "api_base": "",
                "auth_credential_ref": "provider-auth-one",
                "auth_accounts": [
                    {"ref": "provider-auth-one", "label": "", "enabled": True},
                    {"ref": "provider-auth-two", "label": "", "enabled": False},
                ],
                "api_keys": [{"id": "slot-1", "name": "platform", "value": "sk-platform"}],
                "models": [
                    {
                        "model_name": "gpt-5.4",
                        "upstream_model": "gpt-5.4",
                        "litellm_model": "chatgpt/gpt-5.4",
                        "enabled": True,
                        "deployment_id": "abcd1234",
                    },
                    {
                        # The same model on the row's key is a second route, and
                        # only that one answers with the key.
                        "model_name": "gpt-5.4",
                        "upstream_model": "gpt-5.4",
                        "litellm_model": "chatgpt/gpt-5.4",
                        "provider_key_id": "slot-1",
                        "api_key_name": "platform",
                        "enabled": True,
                        "deployment_id": "abcd5678",
                    },
                ],
            }
            config_api.save_config([provider], path=path)
            document = yaml.safe_load(path.read_text(encoding="utf-8"))
            routes = document["model_list"]
            self.assertEqual(2, len(routes), routes)
            by_key = {route["litellm_params"].get("api_key"): route for route in routes}
            self.assertIn("young-router-auth:provider-auth-one", by_key)
            # A parked account contributes nothing: its deployment would fail
            # every request it was handed.
            self.assertNotIn("young-router-auth:provider-auth-two", by_key)
            self.assertIn("sk-platform", by_key)
            account_route = by_key["young-router-auth:provider-auth-one"]
            self.assertEqual("chatgpt/gpt-5.4", account_route["litellm_params"]["model"])
            # The entry records which account it answers with, because an account
            # is not one of the row's key slots and ``api_key_name`` cannot say it.
            self.assertEqual(
                "provider-auth-one",
                account_route["model_info"]["x-young-router-account-ref"],
            )
            self.assertNotIn(
                "x-young-router-account-ref", by_key["sk-platform"]["model_info"]
            )
            self.assertEqual("openai/gpt-5.4", by_key["sk-platform"]["litellm_params"]["model"])
            self.assertEqual("https://api.openai.com/v1", by_key["sk-platform"]["litellm_params"]["api_base"])
            # The account list is config: a reload serves every account the row
            # owns, so a second sign-in never needs a second provider.
            self.assertEqual(
                ["provider-auth-one", "provider-auth-two"],
                [entry["ref"] for entry in document["providers"]["OpenAI"]["auth_accounts"]],
            )
            first_ids = sorted(route["model_info"]["id"] for route in routes)
            config_api.save_config([provider], path=path)
            second = yaml.safe_load(path.read_text(encoding="utf-8"))["model_list"]
            self.assertEqual(first_ids, sorted(route["model_info"]["id"] for route in second))

    def test_a_credential_route_reads_back_as_the_one_row_it_belongs_to(self) -> None:
        """One model is one row, and every credential's route is the same row.

        A row's routes are one per credential they name, and each entry states
        the row it belongs to.  Read back as rows, a provider's model list
        doubled on each save: each deployment became a row, each row was written
        again, and the document grew without bound until the proxy refused to
        start.  The folded row therefore keeps the row's id, and a second save
        writes exactly the entries the first did.
        """

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text("providers: {}\nmodel_list: []\n", encoding="utf-8")
            provider = {
                "name": "OpenAI",
                "enabled": True,
                "auth_kind": "openai_login",
                "api_base": "",
                "auth_credential_ref": "provider-auth-one",
                "auth_accounts": [
                    {"ref": "provider-auth-one", "label": "", "enabled": True},
                    {"ref": "provider-auth-two", "label": "", "enabled": True},
                ],
                "api_keys": [{"id": "slot-1", "name": "platform", "value": "sk-platform"}],
                "models": [
                    {
                        "model_name": "gpt-5.4",
                        "upstream_model": "gpt-5.4",
                        "litellm_model": "chatgpt/gpt-5.4",
                        "enabled": True,
                        "deployment_id": "abcd1234",
                    }
                ],
            }
            config_api.save_config([provider], path=path)
            first = yaml.safe_load(path.read_text(encoding="utf-8"))["model_list"]
            # One route, one credential: the row's default account.  The key
            # beside the account serves only a route that names it.
            self.assertEqual(1, len(first), first)

            for _ in range(4):
                reloaded = config_load.load_config(path)
                self.assertEqual(1, len(reloaded["providers"][0]["models"]))
                self.assertEqual(
                    "abcd1234",
                    reloaded["providers"][0]["models"][0]["deployment_id"],
                )
                config_api.save_config(reloaded["providers"], path=path)
                again = yaml.safe_load(path.read_text(encoding="utf-8"))["model_list"]
                self.assertEqual(
                    sorted(route["model_info"]["id"] for route in first),
                    sorted(route["model_info"]["id"] for route in again),
                )

    def test_a_legacy_route_reads_back_as_the_account_its_credential_names(
        self,
    ) -> None:
        """A file written before routes named an account still says which one.

        The shape this replaces wrote every route once per credential, so a file
        on disk carries one entry per account with the account stated only in the
        credential itself (``young-router-auth:<ref>``).  Folding those entries
        into one row per model dropped the only record of which account the row
        answers with: the pane then showed the model under no account at all, and
        the next save wrote it with whatever account happened to be first.  The
        read puts the reference back on the row and on the account list, so the
        account the pane shows is the one the file already answered with.
        """

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text(
                "providers:\n"
                "  OpenAI:\n"
                "    x-young-router-provider-auth:\n"
                "      kind: openai_login\n"
                "      credential_ref: provider-auth-one\n"
                "model_list:\n"
                "  - model_name: gpt-5.4\n"
                "    litellm_params:\n"
                "      model: chatgpt/gpt-5.4\n"
                "      api_key: young-router-auth:provider-auth-two\n"
                "    model_info:\n"
                "      provider: OpenAI\n"
                "      id: abcd1234\n",
                encoding="utf-8",
            )
            loaded = config_load.load_config(path)
            provider = loaded["providers"][0]
            self.assertEqual(
                ["provider-auth-one", "provider-auth-two"],
                [entry["ref"] for entry in provider["auth_accounts"]],
            )
            self.assertEqual(1, len(provider["models"]))
            # The entry's own credential decides, not the row's mirrored one:
            # the route answered with the second account, so that is what it says.
            self.assertEqual("provider-auth-two", provider["models"][0]["account_ref"])
            # ...and it is not read back as a key slot: the adapter's reference
            # is not a value any key holds.
            self.assertEqual("", provider["models"][0]["provider_key_id"])
            self.assertEqual("", provider["models"][0]["api_key_name"])

    def test_a_save_error_names_the_model_it_is_about(self) -> None:
        """"Model #N" counts from one, and N is the model that is wrong.

        The writer was handed a counter that was already the model's position
        and added one to it, so the first model was reported as #2 and the user
        was sent to a row that was fine.
        """

        def provider(names: list[str]) -> dict[str, object]:
            return {
                "name": "p",
                "enabled": True,
                "api_base": "https://api.example.test/v1",
                "api_keys": [
                    {"id": "k1", "name": "default", "value": "sk-replace-me", "source": {"kind": "independent"}}
                ],
                "models": [
                    {
                        "model_name": name,
                        "litellm_model": "openai/x",
                        "enabled": True,
                        "model_enabled": True,
                        "provider": "p",
                        "provider_key_id": "k1",
                        "api_key_name": "default",
                    }
                    for name in names
                ],
                "extra": {},
            }

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text("model_list: []\n", encoding="utf-8")
            for names, expected in (([""], "Model #1 "), (["a", "b", ""], "Model #3 ")):
                with self.subTest(names=names):
                    with self.assertRaises(ValueError) as raised:
                        config_api.save_config([provider(names)], path=path)
                    self.assertIn(expected, str(raised.exception))

    def test_a_missing_file_may_be_read_as_an_empty_document(self) -> None:
        """``allow_missing`` answers an empty draft instead of raising.

        It substituted the empty string for the absent file, which parses to
        nothing and is refused as "not a YAML mapping": the flag raised the
        error it exists to avoid, and its only caller swallowed it.
        """

        with tempfile.TemporaryDirectory() as directory:
            absent = Path(directory) / "config.yaml"
            document = config_load.config_document_from_path(absent, allow_missing=True)
            self.assertEqual([], config_load.load_config_document(document)["providers"])
            with self.assertRaises(OSError):
                config_load.config_document_from_path(absent)

    def test_every_account_a_legacy_row_was_written_for_is_read_back(self) -> None:
        """Each per-credential entry names an account; all of them are the provider's.

        Entries after the first are deployments of a row that already exists,
        and the read returned for them before it had looked at their credential.
        With two accounts beyond the mirrored one, the second was never put on
        the provider's list, and the next save wrote the provider without it.
        """

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            entries = "".join(
                "  - model_name: gpt-5.4\n"
                "    litellm_params:\n"
                "      model: chatgpt/gpt-5.4\n"
                f"      api_key: young-router-auth:provider-auth-{name}\n"
                "    model_info:\n"
                "      provider: OpenAI\n"
                f"      id: abcd123{index}\n"
                for index, name in enumerate(("two", "three"))
            )
            path.write_text(
                "providers:\n"
                "  OpenAI:\n"
                "    x-young-router-provider-auth:\n"
                "      kind: openai_login\n"
                "      credential_ref: provider-auth-one\n"
                "model_list:\n" + entries,
                encoding="utf-8",
            )
            provider = config_load.load_config(path)["providers"][0]

            self.assertEqual(
                ["provider-auth-one", "provider-auth-two", "provider-auth-three"],
                [entry["ref"] for entry in provider["auth_accounts"]],
            )
            # Still one row: the entries are its deployments, and it states the
            # account of the entry that opened it.
            self.assertEqual(1, len(provider["models"]))
            self.assertEqual("provider-auth-two", provider["models"][0]["account_ref"])

    def test_a_login_rows_account_list_survives_a_save(self) -> None:
        """The accounts are a field, not an unread extension.

        Loading left the list in the provider's extras bucket, so the writer
        wrote it back as an extension and the *editor* record no longer carried
        it: the next save dropped every account but the mirrored first one, and
        a second sign-in silently replaced the first one's session.
        """

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text(
                textwrap.dedent(
                    """
                providers:
                  OpenAI:
                    auth_accounts:
                      - ref: provider-auth-one
                      - ref: provider-auth-two
                      - ref: provider-auth-parked
                        enabled: false
                    x-young-router-provider-auth:
                      kind: openai_login
                      credential_ref: provider-auth-one
                model_list: []
                """
                ).lstrip(),
                encoding="utf-8",
            )
            loaded = config_load.load_config(path)
            provider = loaded["providers"][0]
            self.assertEqual(
                ["provider-auth-one", "provider-auth-two", "provider-auth-parked"],
                [entry["ref"] for entry in provider["auth_accounts"]],
            )
            self.assertNotIn("auth_accounts", provider["extra"])
            config_api.save_config([provider], path=path)
            saved = yaml.safe_load(path.read_text(encoding="utf-8"))
            self.assertEqual(
                ["provider-auth-one", "provider-auth-two", "provider-auth-parked"],
                [entry["ref"] for entry in saved["providers"]["OpenAI"]["auth_accounts"]],
            )

if __name__ == "__main__":
    unittest.main()
