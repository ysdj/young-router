from __future__ import annotations

import json
import tempfile
import textwrap
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from young_router.core.domains._shared import DomainError
from young_router.core.domains.providers_models import ProvidersModelsDomain


EMPTY_CONFIG = """
providers: {}

model_list: []
"""


def wizard_target(token: str, key_name: str) -> str:
    separator = ProvidersModelsDomain._API_KEY_TARGET_SEPARATOR
    return f"{ProvidersModelsDomain._WIZARD_KEY_TARGET_PREFIX}{token}{separator}{key_name}"


class ProviderWizardStagingTests(unittest.TestCase):
    """The wizard stages a provider's key before the provider exists.

    添加向导 may not mint a provider from 下一步: its steps stage the name, the
    key, and the models, and 完成 is the one act that creates them together.
    A key therefore has to be able to wait for the provider it belongs to.
    """

    def test_a_staged_key_is_adopted_by_the_create_it_belongs_to(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text(textwrap.dedent(EMPTY_CONFIG).lstrip(), encoding="utf-8")
            domain = ProvidersModelsDomain(path)

            domain.stage_secret("api_key", wizard_target("wizard-1", "quartz"), "replace-staged-secret")

            # Staging reserves no provider and never exposes the value.
            self.assertEqual([], domain.snapshot()["providers"])
            self.assertNotIn("replace-staged-secret", json.dumps(domain.snapshot()))
            self.assertTrue(domain.secret_present("api_key", wizard_target("wizard-1", "quartz")))

            created = domain.dispatch(
                "provider.add",
                {
                    "provider": {
                        "name": "New Provider",
                        "api_base": "https://example.test/v1",
                        "auth_kind": "api_key",
                        "enabled": True,
                        "models": [],
                        "create_default_api_key": True,
                        "initial_api_key_name": "quartz",
                    },
                    "pending_api_key": "wizard-1",
                },
            )
            provider = created["providers"][0]
            self.assertEqual("New Provider", provider["name"])
            self.assertEqual([("quartz", True)], [(key["name"], key["configured"]) for key in provider["key_states"]])
            # The token is one-time: the value it filed belongs to that create.
            self.assertFalse(domain.secret_present("api_key", wizard_target("wizard-1", "quartz")))
            self.assertNotIn("replace-staged-secret", json.dumps(created))

            domain.apply()
            written = path.read_text(encoding="utf-8")
            self.assertIn("replace-staged-secret", written)

    def test_the_create_takes_the_value_the_user_named_last(self) -> None:
        # The staged key carries the wizard's placeholder name; the key the
        # provider gets is the name the wizard's own field held at 完成.
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text(textwrap.dedent(EMPTY_CONFIG).lstrip(), encoding="utf-8")
            domain = ProvidersModelsDomain(path)

            domain.stage_secret("api_key", wizard_target("wizard-2", "quartz"), "replace-renamed-secret")
            created = domain.dispatch(
                "provider.add",
                {
                    "provider": {
                        "name": "New Provider",
                        "api_base": "https://example.test/v1",
                        "auth_kind": "api_key",
                        "models": [],
                        "create_default_api_key": True,
                        "initial_api_key_name": "renamed",
                    },
                    "pending_api_key": "wizard-2",
                },
            )

            provider = created["providers"][0]
            self.assertEqual(["renamed"], [key["name"] for key in provider["key_states"]])
            self.assertTrue(provider["key_states"][0]["configured"])

    def test_finishing_a_wizard_reuses_a_provider_that_appeared_at_the_same_address(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text(textwrap.dedent(EMPTY_CONFIG).lstrip(), encoding="utf-8")
            domain = ProvidersModelsDomain(path)
            target = wizard_target("wizard-reuse", "initial")
            domain.stage_secret("api_key", target, "fixture-wizard-key")
            existing = domain.dispatch("provider.add", {"provider": {
                "name": "Gateway", "api_base": "https://gateway.example/v1",
                "api_keys": [{"name": "older", "value": "fixture-original-key"}],
            }})["operation_summary"]["provider_id"]
            proposed = {
                "name": "gateway", "api_base": "other.example", "auth_kind": "api_key",
                "create_default_api_key": True, "initial_api_key_name": "new-key", "models": [],
            }
            action = {"provider": proposed, "pending_api_key": "wizard-reuse", "reuse_same_provider": True}
            with self.assertRaisesRegex(DomainError, "already exists"):
                domain.dispatch("provider.add", action)
            self.assertTrue(domain.secret_present("api_key", target))

            proposed["api_base"] = "gateway.example"
            finished = domain.dispatch("provider.add", action)
            self.assertEqual(existing, finished["operation_summary"]["provider_id"])
            self.assertEqual(1, len(finished["providers"]))
            keys = [(row["name"], row["configured"]) for row in finished["providers"][0]["key_states"]]
            self.assertEqual([("older", True), ("new-key", True)], keys)
            self.assertFalse(domain.secret_present("api_key", target))
            self.assertNotIn("fixture-wizard-key", json.dumps(finished))

            domain.apply()
            loaded = ProvidersModelsDomain(path)
            self.assertEqual("fixture-original-key", loaded.trusted_secret_value("api_key", "Gateway\x1folder"))
            self.assertEqual("fixture-wizard-key", loaded.trusted_secret_value("api_key", "Gateway\x1fnew-key"))

    def test_the_model_lookup_uses_the_same_address_spelling_as_saved_providers(self) -> None:
        self.assertEqual("https://gateway.example/v1/models", ProvidersModelsDomain._model_endpoint("gateway.example"))
        self.assertEqual("https://gateway.example/prefix/v1/models", ProvidersModelsDomain._model_endpoint("gateway.example/prefix/v1"))

    def test_a_create_without_its_staged_key_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text(textwrap.dedent(EMPTY_CONFIG).lstrip(), encoding="utf-8")
            domain = ProvidersModelsDomain(path)

            with self.assertRaises(DomainError):
                domain.dispatch(
                    "provider.add",
                    {
                        "provider": {
                            "name": "New Provider",
                            "api_base": "https://example.test/v1",
                            "auth_kind": "api_key",
                            "models": [],
                            "create_default_api_key": True,
                            "initial_api_key_name": "quartz",
                        },
                        "pending_api_key": "wizard-missing",
                    },
                )
            self.assertEqual([], domain.snapshot()["providers"])

    def test_a_discarded_draft_takes_the_staged_keys_with_it(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text(textwrap.dedent(EMPTY_CONFIG).lstrip(), encoding="utf-8")
            domain = ProvidersModelsDomain(path)

            domain.stage_secret("api_key", wizard_target("wizard-3", "quartz"), "replace-discarded-secret")
            domain.dispatch("cancel", {})
            self.assertFalse(domain.secret_present("api_key", wizard_target("wizard-3", "quartz")))

            domain.stage_secret("api_key", wizard_target("wizard-4", "quartz"), "replace-discarded-secret")
            domain.dispatch("provider.discard_pending_key", {"pending_api_key": "wizard-4"})
            self.assertFalse(domain.secret_present("api_key", wizard_target("wizard-4", "quartz")))

    def test_a_pending_listing_reads_the_staged_key_and_creates_nothing(self) -> None:
        requests: list[tuple[str, str]] = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                requests.append((self.path, self.headers.get("Authorization", "")))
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
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "config.yaml"
                path.write_text(textwrap.dedent(EMPTY_CONFIG).lstrip(), encoding="utf-8")
                domain = ProvidersModelsDomain(path)
                domain.stage_secret("api_key", wizard_target("wizard-5", "quartz"), "replace-staged-secret")

                fetched = domain.dispatch(
                    "providers.fetch_models",
                    {
                        "pending_provider": {
                            "pending_api_key": "wizard-5",
                            "name": "New Provider",
                            "api_base": f"http://127.0.0.1:{port}/v1",
                            "api_key_name": "quartz",
                        }
                    },
                )["operation_summary"]

                self.assertTrue(fetched["available"])
                self.assertEqual(["model-a"], fetched["models"])
                self.assertEqual(["/v1/models"], [path for path, _ in requests])
                self.assertEqual(["Bearer replace-staged-secret"], [header for _, header in requests])
                self.assertNotIn("replace-staged-secret", json.dumps(fetched))
                # A listing is a read: it leaves no provider and keeps the
                # staged key for the create that follows it.
                self.assertEqual([], domain.snapshot()["providers"])
                self.assertTrue(domain.secret_present("api_key", wizard_target("wizard-5", "quartz")))

                with self.assertRaises(DomainError):
                    domain.dispatch(
                        "providers.fetch_models",
                        {
                            "pending_provider": {
                                "pending_api_key": "wizard-missing",
                                "name": "New Provider",
                                "api_base": f"http://127.0.0.1:{port}/v1",
                                "api_key_name": "quartz",
                            }
                        },
                    )
        finally:
            server.shutdown()

    def test_an_anthropic_root_lists_with_its_own_header_and_keeps_its_path(self) -> None:
        """A provider published at ``/anthropic`` is not an OpenAI base.

        MiniMax documents ``https://api.minimax.cn/anthropic`` for Messages and
        ``GET /anthropic/v1/models`` for the roster, authenticated with
        ``X-Api-Key``.  The wizard previously sent ``Authorization: Bearer``
        (the OpenAI header), so 获取模型 answered unavailable for a key that
        worked; and the base was normalized to ``/anthropic/v1``, which is not
        the address the service names.  Both facts belong to the address.
        """

        requests: list[tuple[str, str, str]] = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                requests.append((
                    self.path,
                    self.headers.get("X-Api-Key", ""),
                    self.headers.get("Authorization", ""),
                ))
                body = json.dumps({
                    "data": [
                        {"id": "MiniMax-M4", "type": "model"},
                        {"id": "MiniMax-M3.1-Flash", "type": "model"},
                    ],
                    "has_more": False,
                }).encode("utf-8")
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
            base = f"http://127.0.0.1:{port}/anthropic"
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "config.yaml"
                path.write_text(textwrap.dedent(EMPTY_CONFIG).lstrip(), encoding="utf-8")
                domain = ProvidersModelsDomain(path)
                target = wizard_target("wizard-anthropic", "quartz")
                domain.stage_secret("api_key", target, "replace-anthropic-secret")

                fetched = domain.dispatch(
                    "providers.fetch_models",
                    {
                        "pending_provider": {
                            "pending_api_key": "wizard-anthropic",
                            "name": "minimax",
                            "api_base": base,
                            "api_key_name": "quartz",
                        }
                    },
                )["operation_summary"]
                self.assertTrue(fetched["available"])
                self.assertEqual(["MiniMax-M4", "MiniMax-M3.1-Flash"], fetched["models"])
                self.assertEqual(
                    [("/anthropic/v1/models", "replace-anthropic-secret", "")],
                    requests,
                )

                created = domain.dispatch(
                    "provider.add",
                    {
                        "provider": {
                            "name": "minimax",
                            "api_base": base,
                            "auth_kind": "api_key",
                            "enabled": True,
                            "models": [],
                            "create_default_api_key": True,
                            "initial_api_key_name": "quartz",
                        },
                        "pending_api_key": "wizard-anthropic",
                    },
                )
                created_id = created["providers"][0]["id"]
                added = domain.dispatch(
                    "model.add_many",
                    {
                        "provider_id": created_id,
                        "models": [{
                            "name": "minimax-m4",
                            "upstream_model": "MiniMax-M4",
                            "imported": True,
                            "imported_name_case": "lower",
                            "api_key_name": "quartz",
                            "enabled": True,
                            "order": 0,
                        }],
                    },
                )
                model = added["providers"][0]["models"][0]
                # The address names the wire, so the row that names no wire
                # starts on Messages instead of probing Chat first.
                self.assertEqual("anthropic", model["upstream_url_surface"])
                self.assertEqual("fixed", model["upstream_protocol_mode"])
                self.assertEqual("anthropic/MiniMax-M4", model["litellm_model"])

                domain.apply()
                written = path.read_text(encoding="utf-8")
                self.assertIn(f'"{base}"', written)
                self.assertNotIn(f"{base}/v1", written)
                self.assertIn("model: anthropic/MiniMax-M4", written)
        finally:
            server.shutdown()

    def test_the_wizard_sequence_stages_then_creates_the_whole_provider(self) -> None:
        """Stage the key, list models, create once, then add the models.

        This is the order 添加向导 runs after 完成: nothing exists while the
        steps are being filled in, and the create carries the staged key.
        """

        requests: list[tuple[str, str]] = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                requests.append((self.path, self.headers.get("Authorization", "")))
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
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "config.yaml"
                path.write_text(textwrap.dedent(EMPTY_CONFIG).lstrip(), encoding="utf-8")
                domain = ProvidersModelsDomain(path)
                target = wizard_target("wizard-6", "quartz")
                base = f"http://127.0.0.1:{port}/v1"

                domain.stage_secret("api_key", target, "replace-staged-secret")
                self.assertEqual([], domain.snapshot()["providers"])
                self.assertEqual(
                    "replace-staged-secret",
                    domain.trusted_secret_value("api_key", target),
                )

                fetched = domain.dispatch(
                    "providers.fetch_models",
                    {"pending_provider": {"pending_api_key": "wizard-6", "name": "Staged", "api_base": base, "api_key_name": "quartz"}},
                )["operation_summary"]
                self.assertEqual(["model-a"], fetched["models"])
                self.assertEqual([], domain.snapshot()["providers"])

                created = domain.dispatch(
                    "provider.add",
                    {
                        "provider": {
                            "name": "Staged",
                            "api_base": base,
                            "auth_kind": "api_key",
                            "enabled": True,
                            "models": [],
                            "create_default_api_key": True,
                            "initial_api_key_name": "quartz",
                        },
                        "pending_api_key": "wizard-6",
                    },
                )
                created_id = created["providers"][0]["id"]
                added = domain.dispatch(
                    "model.add_many",
                    {
                        "provider_id": created_id,
                        "models": [{"name": "model-a", "upstream_model": "model-a", "api_key_name": "quartz", "enabled": True, "order": 1}],
                    },
                )
                self.assertEqual(["model-a"], [model["name"] for model in added["providers"][0]["models"]])
                # Applying the finished record is what writes it: the provider,
                # its key, and the model reach the config together.
                domain.apply()

                written = path.read_text(encoding="utf-8")
                self.assertIn("replace-staged-secret", written)
                self.assertIn("model-a", written)
                # The key the wizard staged is the provider's own key, and no
                # empty second slot was created beside it.
                provider = ProvidersModelsDomain(path).snapshot()["providers"][0]
                self.assertEqual(["quartz"], [key["name"] for key in provider["key_states"]])
        finally:
            server.shutdown()

    def test_a_provided_key_becomes_the_slot_its_routes_name(self) -> None:
        """A station resource is not a key name.

        The provided-key step lists a station's resources by their station
        labels ("Pro分组"), and a route filed on that label names a provider key
        Core does not carry: the draft is refused at Apply with
        `model_provider_key_missing`, after the wizard window has already
        closed.  Core stages the slot from the source and answers with the id
        and the (deduped) name, and those are what the routes name.
        """

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text(textwrap.dedent(EMPTY_CONFIG).lstrip(), encoding="utf-8")
            domain = ProvidersModelsDomain(path)
            provider_id = domain.dispatch(
                "provider.add",
                {
                    "provider": {
                        "name": "station-vendor",
                        "api_base": "https://station.example.test",
                        "auth_kind": "api_key",
                        "enabled": True,
                        "models": [],
                    }
                },
            )["providers"][0]["id"]
            source = {
                "kind": "relay",
                "station_id": "station-a",
                "account_id": "account-a",
                "resource_id": "resource-a",
            }
            imported = domain.dispatch(
                "provider.import_relay_key",
                {"provider_id": provider_id, "api_key_name": "Pro分组", "source": source},
            )["operation_summary"]
            self.assertTrue(imported["slot_id"])
            self.assertEqual("Pro分组", imported["api_key_name"])

            added = domain.dispatch(
                "model.add_many",
                {
                    "provider_id": provider_id,
                    "models": [
                        {
                            "name": "glm-5.3",
                            "upstream_model": "glm-5.3",
                            "api_key_name": imported["api_key_name"],
                            "provider_key_id": imported["slot_id"],
                            "imported": True,
                            "imported_name_case": "lower",
                            "enabled": True,
                        }
                    ],
                },
            )
            model = added["providers"][0]["models"][0]
            self.assertEqual(imported["api_key_name"], model["api_key_name"])
            self.assertEqual(imported["slot_id"], model["provider_key_id"])
            # What the wizard finishes with: the relay credential is
            # materialized by Apply, so the finished record is the preflight
            # answer, and it is a record Apply can write.
            self.assertEqual({"valid": True, "errors": []}, domain.validate_relay_preflight())

    def test_a_route_naming_a_station_label_is_refused_by_name(self) -> None:
        """The refusal names the key and the model it is about.

        A sentence that says only "the selected key is unavailable" beside a
        position inside the provider leaves the reader comparing nothing: the
        label the wizard filed is what has to be shown for the row to be
        fixable.
        """

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text(textwrap.dedent(EMPTY_CONFIG).lstrip(), encoding="utf-8")
            domain = ProvidersModelsDomain(path)
            provider_id = domain.dispatch(
                "provider.add",
                {
                    "provider": {
                        "name": "station-vendor",
                        "api_base": "https://station.example.test",
                        "auth_kind": "api_key",
                        "enabled": True,
                        "models": [],
                    }
                },
            )["providers"][0]["id"]
            domain.dispatch(
                "model.add_many",
                {
                    "provider_id": provider_id,
                    "models": [
                        {
                            "name": "glm-5.3",
                            "upstream_model": "glm-5.3",
                            "api_key_name": "Pro分组",
                            "enabled": True,
                        }
                    ],
                },
            )
            validation = domain.validate()
            self.assertFalse(validation["valid"])
            issue = validation["issues"][0]
            self.assertEqual("model_provider_key_missing", issue["code"])
            self.assertEqual("providers_models.station-vendor.models[1]", issue["path"])
            self.assertEqual("Pro分组", issue["key"])
            self.assertEqual("glm-5.3", issue["model"])

    def test_a_provider_target_still_needs_a_provider(self) -> None:
        # Only the wizard's own prefix files a waiting key; a typo stays an
        # invalid secret instead of a value nothing will ever adopt.
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text(textwrap.dedent(EMPTY_CONFIG).lstrip(), encoding="utf-8")
            domain = ProvidersModelsDomain(path)

            with self.assertRaises(DomainError):
                domain.stage_secret("api_key", "missing-provider\x1fkey", "replace-orphan-secret")
            with self.assertRaises(DomainError):
                domain.stage_secret("api_key", "__wizard_provider__\x1fkey", "replace-orphan-secret")

    def test_adopting_a_staged_key_names_its_token_never_its_target(self) -> None:
        """``pending_api_key`` is the token the target filed, not the target.

        The wizard stages a value through a target namespaced by the wizard
        prefix, and Core files it under the bare token that target carried.
        Every action that adopts, lists, or drops the staged value therefore
        addresses that token: echoing the target back reads as an unknown
        token and is refused, which is the shape a caller must not send.
        """

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text(textwrap.dedent(EMPTY_CONFIG).lstrip(), encoding="utf-8")
            domain = ProvidersModelsDomain(path)
            target = wizard_target("wizard-7", "quartz")
            domain.stage_secret("api_key", target, "replace-staged-secret")

            with self.assertRaises(DomainError):
                domain.dispatch(
                    "provider.add",
                    {
                        "provider": {
                            "name": "Staged",
                            "api_base": "https://example.test/v1",
                            "auth_kind": "api_key",
                            "enabled": True,
                            "models": [],
                            "create_default_api_key": True,
                            "initial_api_key_name": "quartz",
                        },
                        "pending_api_key": target,
                    },
                )
            # The refusal left both the draft and the staged value alone, so
            # the same create succeeds once it names the token Core filed.
            self.assertEqual([], domain.snapshot()["providers"])
            self.assertTrue(domain.secret_present("api_key", target))
            created = domain.dispatch(
                "provider.add",
                {
                    "provider": {
                        "name": "Staged",
                        "api_base": "https://example.test/v1",
                        "auth_kind": "api_key",
                        "enabled": True,
                        "models": [],
                        "create_default_api_key": True,
                        "initial_api_key_name": "quartz",
                    },
                    "pending_api_key": "wizard-7",
                },
            )
            provider = created["providers"][0]
            self.assertEqual([("quartz", True)], [(key["name"], key["configured"]) for key in provider["key_states"]])

    def test_a_refused_create_keeps_the_staged_key_for_the_retry(self) -> None:
        """A create Core refuses must not swallow the wizard's credential.

        The staged value used to be taken before the validations that can
        refuse the create, so a duplicate name (the wizard's own retry after a
        partial attempt) consumed the secret and left 完成 permanently unable
        to report anything but "the staged API key is unavailable".
        """

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text(textwrap.dedent(EMPTY_CONFIG).lstrip(), encoding="utf-8")
            domain = ProvidersModelsDomain(path)
            domain.dispatch(
                "provider.add",
                {
                    "provider": {
                        "name": "Staged",
                        "api_base": "https://example.test/v1",
                        "auth_kind": "api_key",
                        "enabled": True,
                        "models": [],
                    }
                },
            )
            target = wizard_target("wizard-9", "quartz")
            domain.stage_secret("api_key", target, "replace-staged-secret")
            create = {
                "provider": {
                    "name": "Staged",
                    "api_base": "https://example.test/v1",
                    "auth_kind": "api_key",
                    "enabled": True,
                    "models": [],
                    "create_default_api_key": True,
                    "initial_api_key_name": "quartz",
                },
                "pending_api_key": "wizard-9",
            }

            # The duplicate name is refused, and the staged key survives it.
            with self.assertRaises(DomainError):
                domain.dispatch("provider.add", create)
            self.assertEqual(1, len(domain.snapshot()["providers"]))
            self.assertTrue(domain.secret_present("api_key", target))

            # Once the conflict is gone, the retry adopts that same value.
            create["provider"]["name"] = "Staged Again"
            retried = domain.dispatch("provider.add", create)
            provider = retried["providers"][1]
            self.assertEqual([("quartz", True)], [(key["name"], key["configured"]) for key in provider["key_states"]])
            # The token was one-time after all: the value is gone from the
            # staging area and only lives on the provider it was adopted by.
            self.assertFalse(domain.secret_present("api_key", target))

    def test_a_discard_names_its_token_too(self) -> None:
        """A wizard dismissal drops the staged value by the same token."""

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text(textwrap.dedent(EMPTY_CONFIG).lstrip(), encoding="utf-8")
            domain = ProvidersModelsDomain(path)
            target = wizard_target("wizard-8", "quartz")
            domain.stage_secret("api_key", target, "replace-discarded-secret")

            domain.dispatch("provider.discard_pending_key", {"pending_api_key": target})
            self.assertTrue(domain.secret_present("api_key", target))

            domain.dispatch("provider.discard_pending_key", {"pending_api_key": "wizard-8"})
            self.assertFalse(domain.secret_present("api_key", target))

    def test_a_dropped_listing_connection_is_retried_instead_of_reported_unreachable(self) -> None:
        """An edge that drops a fresh TLS connection must not read as unreachable.

        The same edge that resets a probe's connection resets a ``/v1/models``
        read, and a listing that answered on its second attempt is the same
        answer as one that answered on its first: pressing 获取模型 twice must
        not be how a user learns their provider is fine.  Only the transport is
        retried — an HTTP status is the upstream's verdict and is reported as
        such on the first answer.
        """

        attempts: list[int] = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                attempts.append(1)
                if len(attempts) == 1:
                    # A dropped connection, exactly as a relay edge drops one.
                    self.close_connection = True
                    self.wfile.close()
                    return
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
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "config.yaml"
                path.write_text(textwrap.dedent(EMPTY_CONFIG).lstrip(), encoding="utf-8")
                domain = ProvidersModelsDomain(path)
                domain.stage_secret("api_key", wizard_target("wizard-9", "quartz"), "replace-staged-secret")

                fetched = domain.dispatch(
                    "providers.fetch_models",
                    {
                        "pending_provider": {
                            "pending_api_key": "wizard-9",
                            "name": "Flaky Edge",
                            "api_base": f"http://127.0.0.1:{port}/v1",
                            "api_key_name": "quartz",
                        }
                    },
                )["operation_summary"]

                self.assertTrue(fetched["available"], fetched.get("detail"))
                self.assertEqual(["model-a"], fetched["models"])
                self.assertEqual(2, len(attempts))
        finally:
            server.shutdown()

    def test_a_refused_listing_is_a_verdict_and_is_not_retried(self) -> None:
        """An HTTP status is the upstream's answer, not a lost connection."""

        attempts: list[int] = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                attempts.append(1)
                body = json.dumps({"error": {"message": "refused"}}).encode("utf-8")
                self.send_response(401)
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
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "config.yaml"
                path.write_text(textwrap.dedent(EMPTY_CONFIG).lstrip(), encoding="utf-8")
                domain = ProvidersModelsDomain(path)
                domain.stage_secret("api_key", wizard_target("wizard-10", "quartz"), "replace-staged-secret")

                fetched = domain.dispatch(
                    "providers.fetch_models",
                    {
                        "pending_provider": {
                            "pending_api_key": "wizard-10",
                            "name": "Refusing",
                            "api_base": f"http://127.0.0.1:{port}/v1",
                            "api_key_name": "quartz",
                        }
                    },
                )["operation_summary"]

                self.assertFalse(fetched["available"])
                self.assertEqual("The provider model endpoint rejected the request", fetched["detail"])
                self.assertEqual(1, len(attempts))
        finally:
            server.shutdown()

    def test_a_listing_that_states_a_window_is_remembered_for_its_route(self) -> None:
        """An upstream that publishes a window in its own listing is read once.

        ``/v1/models`` is the one place an ordinary provider states how many
        tokens each model accepts, and it answers with the same document that
        names the models.  A route added from that answer reports the number
        the listing stated, and a listing that states none leaves the route
        without one instead of writing a zero.
        """

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                body = json.dumps({
                    "object": "list",
                    "data": [
                        {"id": "wide-model", "context_length": 1_048_576},
                        {"id": "narrow-model", "limit": {"context": 200_000}},
                        {"id": "silent-model"},
                    ],
                }).encode("utf-8")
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
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "config.yaml"
                path.write_text(textwrap.dedent(EMPTY_CONFIG).lstrip(), encoding="utf-8")
                domain = ProvidersModelsDomain(path)
                provider = domain.dispatch(
                    "provider.add",
                    {
                        "provider": {
                            "name": "Listing Provider",
                            "api_base": f"http://127.0.0.1:{port}/v1",
                            "api_keys": [{"name": "default", "value": "replace-listing-secret"}],
                            "models": [],
                        }
                    },
                )["providers"][0]
                provider_id = provider["id"]

                fetched = domain.dispatch(
                    "providers.fetch_models",
                    {"provider_id": provider_id, "api_key_name": "default"},
                )["operation_summary"]
                self.assertTrue(fetched["available"], fetched.get("detail"))
                self.assertEqual(
                    {"wide-model": 1_048_576, "narrow-model": 200_000},
                    fetched["model_windows"],
                )

                added = domain.dispatch(
                    "model.add_many",
                    {
                        "provider_id": provider_id,
                        "models": [
                            {"name": "wide-model", "upstream_model": "wide-model"},
                            {"name": "silent-model", "upstream_model": "silent-model"},
                        ],
                    },
                )
                windows = {
                    model["upstream_model"]: model["upstream_context_window"]
                    for model in added["providers"][0]["models"]
                }
                self.assertEqual(
                    {"wide-model": 1_048_576, "silent-model": None},
                    windows,
                )
        finally:
            server.shutdown()


if __name__ == "__main__":
    unittest.main()
