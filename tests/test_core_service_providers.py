from __future__ import annotations

from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from young_router.core.domains import DomainError
from young_router.core.domains.providers_models import ProvidersModelsDomain
from young_router.core.domains.relay_accounts import RelayAccountsDomain
from young_router.core.persistence import atomic_write_json
from young_router.core.provider_auth import ProviderAuthManager
from young_router.core.service import CoreError, CoreStore


class ServiceProviderBoundaryTests(unittest.TestCase):
    def _domain(self):
        directory = tempfile.TemporaryDirectory()
        root = Path(directory.name)
        config = root / "config.yaml"
        config.write_text("providers: {}\nmodel_list: []\n", encoding="utf-8")
        return directory, ProvidersModelsDomain(
            config, auth_manager=ProviderAuthManager(root)
        )

    def test_a_providers_type_is_never_retargeted_in_place(self) -> None:
        """A type is what a provider *is*, so no patch changes it.

        A provider's type owns its account contract, its address, its key slot,
        and every route's protocol surface.  The pane therefore states it
        read-only, and Core refuses a patch that asks for a different one
        instead of rewiring a live provider half-way — a refused patch must
        leave the document exactly as it was.  The two refusals are separate
        facts: the editor may not touch an account-backed provider at all, and
        no surface may retarget a key provider.
        """

        directory, domain = self._domain()
        with directory:
            with self.assertRaisesRegex(DomainError, "Service Provider Management"):
                domain.dispatch(
                    "provider.add",
                    {"provider": {"name": "OpenAI", "auth_kind": "openai_login"}},
                )

            snapshot = domain.dispatch(
                "provider.add",
                {
                    "provider": {
                        "name": "Custom",
                        "api_base": "https://api.example.test/v1",
                        "create_default_api_key": True,
                        "models": [
                            {"name": "m1", "upstream_model": "m1", "enabled": True, "order": 1}
                        ],
                    }
                },
            )
            provider_id = snapshot["providers"][0]["id"]
            for requested in ("openai_login", "workbuddy_login", "workbuddy_global_login"):
                with self.assertRaisesRegex(DomainError, "type is fixed"):
                    domain.dispatch(
                        "provider.patch",
                        {"provider_id": provider_id, "changes": {"auth_kind": requested}},
                    )
            # The refusal is not partial: the address, the key slot, and every
            # route stay exactly as the create wrote them.
            provider = domain.snapshot()["providers"][0]
            self.assertEqual(provider["auth_kind"], "api_key")
            self.assertEqual(provider["api_base"], "https://api.example.test/v1")
            self.assertEqual(provider["api_key_names"], ["default"])
            self.assertIs(provider["enabled"], True)
            self.assertEqual(provider["models"][0]["upstream_protocol_mode"], "fallback")
            # A type outside the contract is refused as an unavailable type, so
            # a misspelling is never read as a real one.
            with self.assertRaisesRegex(DomainError, "login type is unavailable"):
                domain.dispatch(
                    "provider.patch",
                    {"provider_id": provider_id, "changes": {"auth_kind": "bogus_login"}},
                )
            # Naming the type the provider already holds is a no-op, not a
            # retarget: the same patch from any client stays idempotent.
            unchanged = domain.dispatch(
                "provider.patch",
                {"provider_id": provider_id, "changes": {"auth_kind": "api_key"}},
            )["providers"][0]
            self.assertEqual(unchanged["auth_kind"], "api_key")
            self.assertEqual(unchanged["api_base"], "https://api.example.test/v1")
            self.assertEqual(unchanged["api_key_names"], ["default"])

    def test_the_service_surface_states_a_type_and_never_switches_it(self) -> None:
        """The account side is the same fact from the other end.

        ``service_provider.patch`` owns a login provider's name and enabled
        state; its type is stated there too, and a patch that asks for another
        one is refused rather than performed.  That is what makes the pane's
        read-only type row honest: there is no action behind it at all.
        """

        directory, domain = self._domain()
        with directory:
            added = domain.dispatch("service_provider.add", {"kind": "openai_login"})
            provider_id = added["providers"][0]["id"]
            for requested in ("workbuddy_login", "api_key"):
                with self.assertRaisesRegex(DomainError, "type is fixed"):
                    domain.dispatch(
                        "service_provider.patch",
                        {"provider_id": provider_id, "provider": {"auth_kind": requested}},
                    )
            provider = domain.snapshot()["providers"][0]
            self.assertEqual(provider["auth_kind"], "openai_login")
            self.assertEqual(provider["api_key_names"], [])
            # The name and the enabled state are still the service surface's
            # own edits, and stating the type it already holds changes nothing.
            renamed = domain.dispatch(
                "service_provider.patch",
                {"provider_id": provider_id, "provider": {"name": "OpenAI 2", "auth_kind": "openai_login"}},
            )["providers"][0]
            self.assertEqual(renamed["name"], "OpenAI 2")
            self.assertEqual(renamed["auth_kind"], "openai_login")

    def test_api_key_provider_names_are_unique_case_insensitively(self) -> None:
        directory, domain = self._domain()
        with directory:
            domain.dispatch(
                "provider.add",
                {
                    "provider": {
                        "name": "Atlas",
                        "api_base": "https://atlas.example/v1",
                        "models": [],
                    }
                },
            )
            with self.assertRaisesRegex(DomainError, "already exists"):
                domain.dispatch(
                    "provider.add",
                    {
                        "provider": {
                            "name": " atlas ",
                            "api_base": "https://other.example.test/v1",
                            "models": [],
                        }
                    },
                )
            self.assertEqual(1, len(domain.snapshot()["providers"]))

            second = domain.dispatch(
                "provider.add",
                {
                    "provider": {
                        "name": "Other",
                        "api_base": "https://other.example.test/v1",
                        "models": [],
                    }
                },
            )
            before_names = [item["name"] for item in domain.snapshot()["providers"]]
            with self.assertRaisesRegex(DomainError, "already exists"):
                domain.dispatch(
                    "provider.patch",
                    {
                        "provider_id": second["providers"][1]["id"],
                        "changes": {"name": "ATLAS"},
                    },
                )
            self.assertEqual(before_names, [item["name"] for item in domain.snapshot()["providers"]])

    def test_relay_station_name_collision_is_case_insensitive(self) -> None:
        directory, domain = self._domain()
        with directory:
            domain.dispatch(
                "provider.add",
                {
                    "provider": {
                        "name": "Atlas",
                        "api_base": "https://atlas.example/v1",
                        "models": [],
                    }
                },
            )
            second = domain.dispatch(
                "provider.add",
                {
                    "provider": {
                        "name": "Other",
                        "api_base": "https://other.example.test/v1",
                        "models": [],
                    }
                },
            )
            with self.assertRaisesRegex(DomainError, "already exists"):
                domain.dispatch(
                    "provider.select_relay_station",
                    {
                        "provider_id": second["providers"][1]["id"],
                        "source": {
                            "station_id": "station-atlas",
                            "name": "ATLAS",
                            "api_base": "https://relay.example.test/v1",
                        },
                    },
                )
            self.assertEqual("Atlas", domain.snapshot()["providers"][0]["name"])
            self.assertEqual("Other", domain.snapshot()["providers"][1]["name"])

    def _relay_core(self):
        directory = tempfile.TemporaryDirectory()
        root = Path(directory.name)
        config = root / "config.yaml"
        config.write_text("providers: {}\nmodel_list: []\n", encoding="utf-8")
        providers = ProvidersModelsDomain(config, auth_manager=ProviderAuthManager(root))
        relay = RelayAccountsDomain(root)
        core = CoreStore(domains=[relay, providers])
        relay.dispatch(
            "account.add",
            {"type": "sub2api", "label": "account", "origin": "https://atlas.example", "station_name": "atlas"},
        )
        station_id = relay.snapshot()["stations"][0]["id"]
        return directory, providers, relay, core, station_id

    def test_station_binding_keeps_a_new_provider_staged_until_apply(self) -> None:
        """A binding must not certify the provider add that preceded it.

        The wizard stages a new provider and then binds it to the station in a
        second dispatch.  The binding changes only hidden source metadata, so it
        was treated as cosmetic and the whole draft was marked clean.  The
        provider was never applied; the wizard closed and the station account
        the native sign-in had already stored was left without a provider row.
        """

        directory, providers, _relay, core, station_id = self._relay_core()
        with directory:
            core.dispatch(
                {
                    "domain": "providers_models",
                    "type": "provider.add",
                    "payload": {
                        "provider": {
                            "name": "atlas",
                            "api_base": "https://atlas.example/v1",
                            "models": [],
                        }
                    },
                },
                expected_revision=core.revision,
            )
            provider_id = providers.snapshot()["providers"][0]["id"]
            result = core.dispatch(
                {
                    "domain": "providers_models",
                    "type": "provider.select_relay_station",
                    "payload": {"provider_id": provider_id, "station_id": station_id},
                },
                expected_revision=core.revision,
            )
            provider = providers.draft_state()["providers"][0]
            self.assertEqual("https://atlas.example/v1", provider["api_base"])
            self.assertEqual("relay", provider["provider_type"])
            self.assertEqual(station_id, provider["relay_station_id"])
            self.assertTrue(core.snapshot()["drafts"]["providers_models"]["dirty"])
            self.assertEqual(core.revision, result["revision"])

            applied = core.apply(domains=["providers_models"], revision=core.revision)
            self.assertEqual("applied", applied["status"])
            self.assertIn("atlas", providers.config_path.read_text(encoding="utf-8"))

    def test_station_binding_of_an_applied_provider_stays_clean(self) -> None:
        """A binding that only writes source metadata stays clean when nothing
        else in the provider draft is waiting to be written."""

        directory, providers, _relay, core, station_id = self._relay_core()
        with directory:
            added = core.dispatch(
                {
                    "domain": "providers_models",
                    "type": "provider.add",
                    "payload": {
                        "provider": {
                            "name": "atlas",
                            "api_base": "https://atlas.example/v1",
                            "models": [],
                        }
                    },
                },
                expected_revision=core.revision,
            )
            provider_id = providers.snapshot()["providers"][0]["id"]
            core.apply(domains=["providers_models"], revision=core.revision)
            result = core.dispatch(
                {
                    "domain": "providers_models",
                    "type": "provider.select_relay_station",
                    "payload": {"provider_id": provider_id, "station_id": station_id},
                },
                expected_revision=core.revision,
            )
            provider = providers.draft_state()["providers"][0]
            self.assertEqual("https://atlas.example/v1", provider["api_base"])
            self.assertEqual(station_id, provider["relay_station_id"])
            self.assertFalse(core.snapshot()["drafts"]["providers_models"]["dirty"])
            self.assertEqual(core.revision, result["revision"])

    def test_station_update_rewrites_bound_provider_base_from_station_source(self) -> None:
        directory, providers, relay, core, station_id = self._relay_core()
        with directory:
            added = providers.dispatch(
                "provider.add",
                {
                    "provider": {
                        "name": "atlas",
                        "api_base": "https://atlas.example/v1",
                        "models": [],
                    }
                },
            )
            provider_id = added["providers"][0]["id"]
            core.dispatch(
                {
                    "domain": "providers_models",
                    "type": "provider.select_relay_station",
                    "payload": {"provider_id": provider_id, "station_id": station_id},
                },
                expected_revision=core.revision,
            )
            # Simulate a pre-migration provider projection that still carries
            # the www alias while its station already owns the bare origin.
            providers._draft["providers"][0]["api_base"] = "https://www.atlas.example/v1"
            result = core.dispatch(
                {
                    "domain": "relay_accounts",
                    "type": "station.update",
                    "payload": {"id": station_id, "origin": "https://atlas.example"},
                },
                expected_revision=core.revision,
            )

            self.assertEqual(core.revision, result["revision"])
            self.assertEqual("https://atlas.example/v1", providers.draft_state()["providers"][0]["api_base"])

    def test_reselecting_the_same_station_is_a_no_op(self) -> None:
        directory, providers, _relay, core, station_id = self._relay_core()
        with directory:
            added = providers.dispatch(
                "provider.add",
                {
                    "provider": {
                        "name": "atlas",
                        "api_base": "https://atlas.example/v1",
                        "models": [],
                        "create_default_api_key": True,
                    }
                },
            )
            provider_id = added["providers"][0]["id"]
            first = core.dispatch(
                {
                    "domain": "providers_models",
                    "type": "provider.select_relay_station",
                    "payload": {"provider_id": provider_id, "station_id": station_id},
                },
                expected_revision=core.revision,
            )
            before = providers.draft_state()["providers"][0]
            second = core.dispatch(
                {
                    "domain": "providers_models",
                    "type": "provider.select_relay_station",
                    "payload": {"provider_id": provider_id, "station_id": station_id},
                },
                expected_revision=first["revision"],
            )
            self.assertEqual(before, providers.draft_state()["providers"][0])
            self.assertFalse(core.snapshot()["drafts"]["providers_models"]["dirty"])

    def test_station_binding_canonicalizes_the_www_alias_and_stays_substantive(self) -> None:
        """A relay provider keeps its API surface while adopting the bare station URL."""

        directory, providers, _relay, core, station_id = self._relay_core()
        with directory:
            added = providers.dispatch(
                "provider.add",
                {
                    "provider": {
                        "name": "atlas-www",
                        "api_base": "https://www.atlas.example/v1",
                        "models": [],
                        "create_default_api_key": True,
                    }
                },
            )
            provider_id = added["providers"][0]["id"]
            core.dispatch(
                {
                    "domain": "providers_models",
                    "type": "provider.select_relay_station",
                    "payload": {"provider_id": provider_id, "station_id": station_id},
                },
                expected_revision=core.revision,
            )
            provider = providers.draft_state()["providers"][0]
            self.assertEqual("https://atlas.example/v1", provider["api_base"])
            self.assertEqual("atlas", provider["name"])
            self.assertTrue(core.snapshot()["drafts"]["providers_models"]["dirty"])

    def test_service_provider_defaults_name_and_model(self) -> None:
        """An OpenAI row starts empty; its models come from the account.

        The roster an account may call is the account's own fact, and the pane's
        获取模型 reads exactly that.  A model invented at create time was a route
        the user never asked for — a name this build happened to ship with,
        listed until they noticed and deleted it.  A service that *does* state a
        default (Claude's one device login) keeps it.
        """

        directory, domain = self._domain()
        with directory:
            snapshot = domain.dispatch("service_provider.add", {"kind": "openai_login"})
            provider = snapshot["providers"][0]
            self.assertEqual("OpenAI", provider["name"])
            self.assertEqual("openai_login", provider["auth_kind"])
            self.assertEqual([], provider["models"])
            self.assertEqual(1, len(snapshot["providers"][0]["accounts"]))

            with self.assertRaisesRegex(DomainError, "already exists"):
                domain.dispatch("service_provider.add", {"kind": "openai_login"})
            # Claude's device login is not a service this build runs, so the
            # create refuses it instead of minting a row nothing can sign in to.
            with self.assertRaisesRegex(DomainError, "login type is unavailable"):
                domain.dispatch("service_provider.add", {"kind": "claude_login"})

    def test_multiple_same_kind_accounts_have_distinct_refs(self) -> None:
        directory, domain = self._domain()
        with directory:
            first = domain.dispatch(
                "service_provider.add", {"kind": "openai_login", "name": "OpenAI One"}
            )
            second = domain.dispatch(
                "service_provider.add", {"kind": "openai_login", "name": "OpenAI Two"}
            )
            providers = domain.draft_state()["providers"]
            self.assertEqual(2, len(providers))
            first_ref = domain._provider_auth_state(providers[0])["credential_ref"]
            second_ref = domain._provider_auth_state(providers[1])["credential_ref"]
            self.assertNotEqual(first_ref, second_ref)
            self.assertTrue(providers[0]["enabled"])
            # Accounts are independent routes, not one shared slot.
            self.assertTrue(providers[1]["enabled"])
            self.assertFalse(first["providers"][0]["auth_active"])
            self.assertFalse(second["providers"][1]["auth_active"])

    def test_auth_actions_use_selected_provider_ref(self) -> None:
        directory = tempfile.TemporaryDirectory()
        root = Path(directory.name)
        config = root / "config.yaml"
        config.write_text("providers: {}\nmodel_list: []\n", encoding="utf-8")
        manager = Mock()
        manager.status.return_value = {"status": "signed_out", "configured": False}
        domain = ProvidersModelsDomain(config, auth_manager=manager)
        try:
            domain.dispatch("service_provider.add", {"kind": "openai_login", "name": "OpenAI One"})
            domain.dispatch("service_provider.add", {"kind": "openai_login", "name": "OpenAI Two"})
            providers = domain.draft_state()["providers"]
            first_id = domain.snapshot()["providers"][0]["id"]
            second_id = domain.snapshot()["providers"][1]["id"]
            domain.dispatch("service_provider.auth_status", {"provider_id": first_id})
            domain.dispatch("service_provider.auth_status", {"provider_id": second_id})
            refs = [call.args[1] for call in manager.status.call_args_list]
            first_ref = domain._provider_auth_state(providers[0])["credential_ref"]
            second_ref = domain._provider_auth_state(providers[1])["credential_ref"]
            self.assertIn(first_ref, refs)
            self.assertIn(second_ref, refs)
            self.assertNotEqual(first_ref, second_ref)
        finally:
            directory.cleanup()

    def test_auth_status_poll_does_not_advance_core_revision_when_draft_is_unchanged(self) -> None:
        """A poll that learns nothing is not a staged change.

        An OpenAI row records which of its accounts is serving, so its poll
        *is* a draft write once an account answers.  A row with no account
        answers the state question with the state it is in — nothing is signed
        in — and writes nothing: polling it can never advance the revision.
        """

        directory, domain = self._domain()
        with directory:
            domain.dispatch("service_provider.add", {"kind": "openai_login"})
            # Signing out ends the row's one account, which is the state a
            # never-signed-in row is in as well.
            domain.dispatch("service_provider.auth_logout", {"provider_id": domain.snapshot()["providers"][0]["id"]})
            provider = domain.snapshot()["providers"][0]
            provider_id = provider["id"]
            core = CoreStore(domains=[domain])
            before = core.revision
            domain_before = domain.revision
            first = core.dispatch(
                {
                    "domain": "providers_models",
                    "type": "service_provider.auth_status",
                    "payload": {"provider_id": provider_id},
                },
                expected_revision=before,
            )
            second = core.dispatch(
                {
                    "domain": "providers_models",
                    "type": "service_provider.auth_status",
                    "payload": {"provider_id": provider_id},
                },
                expected_revision=first["revision"],
            )
            self.assertEqual(before, first["revision"])
            self.assertEqual(before, second["revision"])
            self.assertEqual(domain_before, domain.revision)

    def test_auth_status_poll_advances_revision_when_it_changes_runtime_routing(self) -> None:
        directory = tempfile.TemporaryDirectory()
        root = Path(directory.name)
        config = root / "config.yaml"
        config.write_text("providers: {}\nmodel_list: []\n", encoding="utf-8")
        manager = Mock()
        manager.status.return_value = {"status": "signed_out", "configured": False}
        domain = ProvidersModelsDomain(config, auth_manager=manager)
        with directory:
            domain.dispatch("service_provider.add", {"kind": "openai_login"})
            provider_id = domain.snapshot()["providers"][0]["id"]
            self.assertTrue(domain.draft_state()["providers"][0]["enabled"])
            core = CoreStore(domains=[domain])
            before = core.revision
            result = core.dispatch(
                {
                    "domain": "providers_models",
                    "type": "service_provider.auth_status",
                    "payload": {"provider_id": provider_id},
                },
                expected_revision=before,
            )
            self.assertGreater(result["revision"], before)
            # The row is the service, not the account: it stays as the user left
            # it, and the account it reads is the thing that stops serving — its
            # own deployment is what leaves the config.
            self.assertTrue(domain.draft_state()["providers"][0]["enabled"])
            accounts = domain.snapshot()["providers"][0]["accounts"]
            self.assertEqual(1, len(accounts))
            self.assertFalse(accounts[0]["serving"])

    def test_a_workbuddy_read_answers_with_its_own_action_summary(self) -> None:
        """The catalog read a rate row asks for travels back with that read.

        A live read stages nothing but still advances Core's shared revision,
        and the provider pane's own account read runs alongside the model
        pane's catalog read.  The catalog must therefore come back on the
        dispatch that asked for it: reading the shared slot afterwards returns
        whichever read landed last, and a rate row that receives an account
        document builds no rate at all — the 倍率 row then reads 无 for the
        whole cache interval.
        """

        directory, domain = self._domain()
        with directory:
            models = [
                {
                    "id": "glm-5.3",
                    "name": "GLM-5.3",
                    "billing": {"credits": "x0.79 credits", "free": False},
                }
            ]
            catalog_summary = {
                "operation": "workbuddy_models",
                "provider": "workbuddy",
                "display_name": "WorkBuddy",
                "available": True,
                "models": models,
            }
            status_summary = {
                "operation": "workbuddy_status",
                "available": True,
                "detail": "",
                "providers": {"workbuddy": {"state": "signed-in"}},
            }

            def dispatch_operation(action: str, data):  # type: ignore[no-untyped-def]
                summary = (
                    catalog_summary if action == "workbuddy_models" else status_summary
                )
                # The account read running in the other window lands in the
                # shared slot before this dispatch returns; only the returned
                # answer carries the catalog.
                domain._last_operation = status_summary
                return {"operation_summary": summary}

            core = CoreStore(domains=[domain])
            with patch.object(domain, "dispatch", side_effect=dispatch_operation):
                fetched = core.dispatch(
                    {
                        "domain": "providers_models",
                        "type": "workbuddy_models",
                        "payload": {"provider": "workbuddy"},
                    },
                    expected_revision=core.revision,
                )
            self.assertEqual(catalog_summary, fetched.get("action_summary"))

    def test_a_workbuddy_account_read_answers_with_its_own_summary(self) -> None:
        """Every WorkBuddy read names itself, not just the catalog one."""

        directory, domain = self._domain()
        with directory:
            core = CoreStore(domains=[domain])
            result = core.dispatch(
                {
                    "domain": "providers_models",
                    "type": "workbuddy_status",
                    "payload": {"refresh": True},
                },
                expected_revision=core.revision,
            )
            summary = result.get("action_summary")
            self.assertIsInstance(summary, dict)
            self.assertEqual("workbuddy_status", summary["operation"])
            self.assertEqual(
                domain._last_operation,
                core.snapshot()["action_summaries"]["providers_models"]["operation_summary"],
            )

    def test_dispatch_returns_only_the_current_model_fetch_summary(self) -> None:
        directory, domain = self._domain()
        with directory:
            added = domain.dispatch(
                "provider.add",
                {
                    "provider": {
                        "name": "OpenRouter",
                        "api_base": "https://openrouter.ai/api/v1",
                        "create_default_api_key": True,
                    }
                },
            )
            provider_id = added["providers"][0]["id"]
            summary = {
                "operation": "fetch_models",
                "provider_id": provider_id,
                "protocols": ["openai-models-v1"],
                "api_key_name": "default",
                "available": True,
                "detail": "Provider model list fetched",
                "models": ["model-a"],
                "model_count": 1,
            }
            core = CoreStore(domains=[domain])
            with patch.object(domain, "_fetch_provider_models", return_value=summary):
                fetched = core.dispatch(
                    {
                        "domain": "providers_models",
                        "type": "providers.fetch_models",
                        "payload": {"provider_id": provider_id},
                    },
                    expected_revision=core.revision,
                )
            self.assertEqual(summary, fetched["action_summary"])

            edited = core.dispatch(
                {
                    "domain": "providers_models",
                    "type": "model.add",
                    "payload": {
                        "provider_id": provider_id,
                        "model": {"name": "model-b", "upstream_model": "model-b"},
                    },
                },
                expected_revision=core.revision,
            )
            self.assertNotIn("action_summary", edited)

    def test_openai_activation_switches_active_slot_and_delete_isolated(self) -> None:
        directory, domain = self._domain()
        with directory:
            domain.dispatch(
                "service_provider.add",
                {"kind": "openai_login", "name": "OpenAI One"},
            )
            domain.dispatch(
                "service_provider.add",
                {"kind": "openai_login", "name": "OpenAI Two"},
            )
            providers = domain.draft_state()["providers"]
            first_ref = domain._provider_auth_state(providers[0])["credential_ref"]
            second_ref = domain._provider_auth_state(providers[1])["credential_ref"]
            manager = domain._auth_manager()
            for ref in (first_ref, second_ref):
                auth_file = manager._secure_chatgpt_auth_file(ref, create=True)
                atomic_write_json(
                    auth_file,
                    {"access_token": f"token-{ref}", "expires_at": 4102444800},
                )
            ids = [provider["id"] for provider in domain.snapshot()["providers"]]

            result = domain.dispatch("service_provider.auth_activate", {"provider_id": ids[0]})
            self.assertEqual(first_ref, manager.active_openai_ref())
            active = domain.snapshot()["providers"]
            self.assertTrue(active[0]["auth_active"])
            self.assertFalse(active[1]["auth_active"])
            # Selecting an account is a preference, not a slot: both signed-in
            # accounts stay enabled, because each one is its own deployment.
            self.assertTrue(domain.draft_state()["providers"][0]["enabled"])
            self.assertTrue(domain.draft_state()["providers"][1]["enabled"])
            self.assertNotIn("requires_restart", result["operation_summary"])

            domain.dispatch("service_provider.activate", {"provider_id": ids[1]})
            self.assertEqual(second_ref, manager.active_openai_ref())
            active = domain.snapshot()["providers"]
            self.assertFalse(active[0]["auth_active"])
            self.assertTrue(active[1]["auth_active"])
            self.assertTrue(domain.draft_state()["providers"][0]["enabled"])
            self.assertTrue(domain.draft_state()["providers"][1]["enabled"])

            core = CoreStore(domains=[domain])
            core.apply("providers_models")
            delete = {
                "domain": "providers_models",
                "type": "service_provider.delete",
                "payload": {"provider_id": ids[1]},
            }
            before = domain.config_path.read_bytes()
            with patch("young_router.config.api._commit_rendered", side_effect=PermissionError("read-only config")):
                with self.assertRaises(CoreError):
                    core.dispatch(delete)
            self.assertEqual(before, domain.config_path.read_bytes())
            self.assertEqual(second_ref, manager.active_openai_ref())
            self.assertEqual("signed_in", manager.status("openai_login", second_ref)["status"])
            self.assertEqual(2, len(core.snapshot()["domains"]["providers_models"]["providers"]))

            deleted = core.dispatch(delete)
            self.assertTrue(deleted["action_summary"]["applied"])
            self.assertEqual("", manager.active_openai_ref())
            self.assertEqual("signed_in", manager.status("openai_login", first_ref)["status"])
            self.assertEqual(1, len(domain.snapshot()["providers"]))

    def test_openai_activation_rejects_unsigned_account(self) -> None:
        directory, domain = self._domain()
        with directory:
            domain.dispatch(
                "service_provider.add",
                {"kind": "openai_login", "name": "OpenAI"},
            )
            provider_id = domain.snapshot()["providers"][0]["id"]
            with self.assertRaisesRegex(DomainError, "could not be activated"):
                domain.dispatch("service_provider.activate", {"provider_id": provider_id})

    def test_openai_logout_disables_selected_account_only(self) -> None:
        directory, domain = self._domain()
        with directory:
            domain.dispatch("service_provider.add", {"kind": "openai_login", "name": "One"})
            domain.dispatch("service_provider.add", {"kind": "openai_login", "name": "Two"})
            providers = domain.draft_state()["providers"]
            first_ref = domain._provider_auth_state(providers[0])["credential_ref"]
            second_ref = domain._provider_auth_state(providers[1])["credential_ref"]
            manager = domain._auth_manager()
            for ref in (first_ref, second_ref):
                atomic_write_json(
                    manager._secure_chatgpt_auth_file(ref, create=True),
                    {"access_token": f"token-{ref}", "expires_at": 4102444800},
                )
            first_id = domain.snapshot()["providers"][0]["id"]
            domain.dispatch("service_provider.activate", {"provider_id": first_id})
            domain.dispatch("service_provider.auth_logout", {"provider_id": first_id})
            self.assertEqual("", manager.active_openai_ref())
            self.assertEqual("signed_in", manager.status("openai_login", second_ref)["status"])

            # A later login auto-selects the first account again; its status
            # poll restores the only enabled runtime route in the draft.
            atomic_write_json(
                manager._secure_chatgpt_auth_file(first_ref, create=True),
                {"access_token": f"token-{first_ref}", "expires_at": 4102444800},
            )
            manager.activate("openai_login", first_ref)
            domain.dispatch("service_provider.auth_status", {"provider_id": first_id})
            # A signed-out account is parked; a signed-in poll leaves its
            # siblings exactly as the user left them, because they are separate
            # deployments rather than one shared runtime slot.
            self.assertTrue(domain.draft_state()["providers"][0]["enabled"])
            self.assertTrue(domain.draft_state()["providers"][1]["enabled"])

    def test_a_new_model_never_claims_a_provider_key_by_itself(self) -> None:
        directory, domain = self._domain()
        with directory:
            config = Path(directory.name) / "config.yaml"
            added = domain.dispatch(
                "provider.add",
                {
                    "provider": {
                        "name": "novai",
                        "api_base": "https://novai.test/v1",
                        "create_default_api_key": True,
                        "initial_api_key_name": "x",
                        "models": [],
                    }
                },
            )
            provider_id = added["providers"][0]["id"]
            domain.dispatch(
                "provider.patch",
                {
                    "provider_id": provider_id,
                    "changes": {"api_keys": [{"name": "x", "value": "test-secret-placeholder"}]},
                },
            )
            domain.dispatch(
                "model.add",
                {
                    "provider_id": provider_id,
                    "model": {"name": "novai-model", "upstream_model": "novai-model", "enabled": True, "order": 0},
                },
            )

            model = domain.snapshot()["providers"][0]["models"][0]
            # The editor must not pick a key for the user: a model that was
            # never bound stays unbound.
            self.assertEqual("", model["provider_key_id"])
            self.assertEqual("", model["api_key_name"])

            domain.apply()
            # Materialization still routes the model through the provider's
            # default key, so an unbound draft keeps working at runtime.
            document = config.read_text(encoding="utf-8")
            self.assertIn("api_key: *novai_api_key_x", document)
            self.assertIn("api_key_name: x", document)

            # Binding a key explicitly still sticks, and going back to the
            # default drops the model's own binding again.
            bound = domain.dispatch(
                "model.patch",
                {
                    "provider_id": provider_id,
                    "model_id": model["editor_id"],
                    "changes": {"api_key_name": "x"},
                },
            )["providers"][0]["models"][0]
            self.assertEqual("x", bound["api_key_name"])

            unbound = domain.dispatch(
                "model.patch",
                {
                    "provider_id": provider_id,
                    "model_id": model["editor_id"],
                    "changes": {"provider_key_id": "", "api_key_name": ""},
                },
            )["providers"][0]["models"][0]
            self.assertEqual("", unbound["provider_key_id"])
            self.assertEqual("", unbound["api_key_name"])

    def test_validation_names_an_enabled_model_without_a_public_name(self) -> None:
        directory, domain = self._domain()
        with directory:
            added = domain.dispatch(
                "provider.add",
                {
                    "provider": {
                        "name": "Example",
                        "api_base": "https://example.test/v1",
                        "create_default_api_key": True,
                        "models": [
                            {"model_name": "model-one", "litellm_model": "model-one"},
                            {"model_name": "", "litellm_model": "", "enabled": True, "order": 0},
                            {"model_name": "", "litellm_model": "", "enabled": False},
                        ],
                    }
                },
            )
            domain.dispatch(
                "provider.patch",
                {
                    "provider_id": added["providers"][0]["id"],
                    "changes": {"api_keys": [{"name": "default", "value": "test-secret-placeholder"}]},
                },
            )

            # The shared pane needs the provider and the row: the validation
            # result names both instead of reporting one opaque failure, and an
            # entry that never materializes a route stays out of the result.
            validation = domain.validate()
            self.assertFalse(validation["valid"])
            self.assertEqual(
                ["model_name_required"],
                [issue["code"] for issue in validation["issues"]],
            )
            # The path survives the shared issue sanitizer, which drops any
            # location that is not a plain identifier.
            self.assertEqual("providers_models.Example.models[2]", validation["issues"][0]["path"])

            blank_model_id = domain.snapshot()["providers"][0]["models"][1]["editor_id"]
            domain.dispatch(
                "model.patch",
                {
                    "provider_id": added["providers"][0]["id"],
                    "model_id": blank_model_id,
                    "changes": {"name": "model-two"},
                },
            )
            self.assertTrue(domain.validate()["valid"])

    def test_validation_does_not_require_a_key_for_a_disabled_route(self) -> None:
        directory, domain = self._domain()
        with directory:
            added = domain.dispatch(
                "provider.add",
                {
                    "provider": {
                        "name": "image-provider",
                        "api_base": "https://image.example.test/v1",
                        "api_keys": [
                            {"name": "chat", "value": "test-chat-secret"},
                            {"name": "image", "value": ""},
                        ],
                        "models": [],
                    }
                },
            )
            provider_id = added["providers"][0]["id"]
            domain.dispatch(
                "model.add",
                {
                    "provider_id": provider_id,
                    "model": {
                        "name": "chat",
                        "upstream_model": "chat",
                        "api_key_name": "chat",
                        "enabled": True,
                    },
                },
            )
            domain.dispatch(
                "model.add",
                {
                    "provider_id": provider_id,
                    "model": {
                        "name": "image",
                        "upstream_model": "image",
                        "api_key_name": "image",
                        "enabled": False,
                    },
                },
            )

            # A route created from the routes pane is deliberately disabled
            # until its upstream is filled in. Its inherited empty key must not
            # block the unrelated live route from being saved.
            self.assertTrue(domain.validate()["valid"])

            image_id = domain.snapshot()["providers"][0]["models"][1]["editor_id"]
            domain.dispatch(
                "model.patch",
                {
                    "provider_id": provider_id,
                    "model_id": image_id,
                    "changes": {"model_enabled": True},
                },
            )
            validation = domain.validate()
            self.assertFalse(validation["valid"])
            self.assertEqual(
                ["api_key_value_required"],
                [issue["code"] for issue in validation["issues"]],
            )

    def test_an_unreferenced_new_key_can_be_added_before_its_value_is_entered(self) -> None:
        directory, domain = self._domain()
        with directory:
            added = domain.dispatch(
                "provider.add",
                {
                    "provider": {
                        "name": "pending-provider",
                        "api_base": "https://pending.example.test/v1",
                        "models": [],
                    }
                },
            )
            provider_id = added["providers"][0]["id"]
            domain.dispatch(
                "provider.key_add",
                {"provider_id": provider_id, "name": "pending"},
            )

            # Adding a slot is a valid first step. It is rejected only after
            # an enabled route starts depending on a key with no value.
            self.assertTrue(domain.validate()["valid"])
            domain.apply()
            self.assertEqual(["pending"], domain.snapshot()["providers"][0]["api_key_names"])

    def test_validation_issue_paths_survive_the_shared_sanitizer(self) -> None:
        # A rejected Apply shows the location from this path; the shared
        # sanitizer keeps it only while it reads as a plain identifier.
        from young_router.core.service import _safe_issue_path

        self.assertEqual(
            "providers_models.Example.models[2]",
            _safe_issue_path("providers_models.Example.models[2]"),
        )
        self.assertEqual("configuration", _safe_issue_path("/Users/example/config.yaml"))
        self.assertEqual("configuration", _safe_issue_path("Example / #2"))

    def test_a_stale_slot_id_heals_through_the_key_name(self) -> None:
        directory, domain = self._domain()
        with directory:
            added = domain.dispatch(
                "provider.add",
                {
                    "provider": {
                        "name": "novai",
                        "api_base": "https://novai.test/v1",
                        "create_default_api_key": True,
                        "initial_api_key_name": "x",
                        "models": [],
                    }
                },
            )
            provider_id = added["providers"][0]["id"]
            domain.dispatch(
                "provider.patch",
                {
                    "provider_id": provider_id,
                    "changes": {"api_keys": [{"name": "x", "value": "test-secret-placeholder"}]},
                },
            )
            domain.dispatch(
                "model.add",
                {"provider_id": provider_id, "model": {"model_name": "m", "litellm_model": "m"}},
            )
            provider = domain._draft["providers"][0]
            key_id = domain._provider_api_keys(provider)[0]["id"]
            # A slot id can move while the model keeps the key name; the binding
            # must heal through the name instead of dropping to "no key".
            provider["models"][0]["provider_key_id"] = "provider-slot-00000000000000000000000000000000"
            provider["models"][0]["api_key_name"] = "x"

            domain._normalize_provider_model_bindings(domain._draft["providers"])

            model = domain.snapshot()["providers"][0]["models"][0]
            self.assertEqual(key_id, model["provider_key_id"])
            self.assertEqual("x", model["api_key_name"])

    def test_editor_ids_survive_a_failed_apply(self) -> None:
        # A rejected Apply rolls the draft back from a deep copy.  The editor
        # ids are the pane's handles: regenerating them stranded every
        # provider-scoped action (deleting a new model answered "The selected
        # provider is unavailable").
        import tempfile as _tempfile
        from pathlib import Path as _Path

        from young_router.core.service import CoreStore

        with _tempfile.TemporaryDirectory() as directory:
            config = _Path(directory) / "config.yaml"
            config.write_text("providers: {}\nmodel_list: []\n", encoding="utf-8")
            domain = ProvidersModelsDomain(config, auth_manager=ProviderAuthManager(_Path(directory)))
            core = CoreStore(domains=[domain])

            def provider() -> dict:
                return core.snapshot()["domains"]["providers_models"]["providers"][0]

            core.dispatch(
                {
                    "domain": "providers_models",
                    "type": "provider.add",
                    "payload": {
                        "provider": {
                            "name": "novai",
                            "api_base": "https://novai.test/v1",
                            "create_default_api_key": True,
                            "initial_api_key_name": "x",
                            "models": [],
                        }
                    },
                },
                expected_revision=core.revision,
            )
            provider_id = provider()["id"]
            core.stage_secret(
                "providers_models",
                "api_key",
                f"{provider_id}\u001fx",
                "test-secret-placeholder",
                revision=core.revision,
            )
            core.dispatch(
                {
                    "domain": "providers_models",
                    "type": "model.add",
                    "payload": {"provider_id": provider_id, "model": {"name": "", "upstream_model": "", "enabled": True, "order": 0}},
                },
                expected_revision=core.revision,
            )
            before_editor = provider()["editor_id"]
            model_id = provider()["models"][0]["id"]

            with self.assertRaises(Exception):
                core.apply(domains=["providers_models"], revision=core.revision)

            self.assertEqual(before_editor, provider()["editor_id"])
            core.dispatch(
                {
                    "domain": "providers_models",
                    "type": "model.delete",
                    "payload": {"provider_id": before_editor, "model_id": model_id},
                },
                expected_revision=core.revision,
            )
            self.assertEqual([], provider()["models"])

    def test_an_empty_key_slot_is_kept_until_a_live_route_uses_it(self) -> None:
        """An empty slot survives Apply without becoming a login credential."""

        directory, domain = self._domain()
        with directory:
            provider_id = domain.dispatch(
                "service_provider.add", {"kind": "openai_login"}
            )["providers"][0]["id"]
            manager = domain._auth_manager()
            ref = domain._provider_accounts(domain._draft["providers"][0])[0]["ref"]
            atomic_write_json(
                manager._secure_chatgpt_auth_file(ref, create=True),
                {"access_token": "synthetic-access-token", "expires_at": 4102444800},
            )
            # A row created empty answers on its account alone: nothing it owns
            # names a key, so adding one leaves that key unreferenced.
            self.assertEqual([], domain.draft_state()["providers"][0]["models"])

            domain.dispatch("provider.key_add", {"provider_id": provider_id, "name": "key-1"})
            validation = domain.validate()
            self.assertTrue(validation["valid"])
            domain.apply()
            names = domain.snapshot()["providers"][0]["api_key_names"]
            self.assertEqual(["key-1"], names)

            # Once a live route uses it, a value becomes mandatory.
            key_id = domain.snapshot()["providers"][0]["key_states"][0]["id"]
            domain.dispatch(
                "model.add",
                {"provider_id": provider_id, "model": {"name": "test-route", "upstream_model": "test-route", "api_key_name": "key-1", "provider_key_id": key_id, "enabled": True}},
            )
            self.assertEqual("api_key_value_required", domain.validate()["issues"][0]["code"])
            domain.stage_secret(
                "api_key", f"{provider_id}\u001fkey-1", "sk-replace-placeholder"
            )
            self.assertTrue(domain.validate()["valid"], domain.validate())
            domain.apply()
            reloaded = ProvidersModelsDomain(domain.config_path).snapshot()["providers"][0]
            self.assertEqual(["key-1"], reloaded["api_key_names"])

    def test_a_key_a_route_names_but_does_not_use_keeps_its_saved_choice(self) -> None:
        """A disabled route can keep its choice before the key is filled in."""

        directory, domain = self._domain()
        with directory:
            provider_id = domain.dispatch(
                "provider.add",
                {
                    "provider": {
                        "name": "parked",
                        "api_base": "https://parked.example.test/v1",
                        "create_default_api_key": True,
                    }
                },
            )["providers"][0]["id"]
            domain.dispatch("provider.key_add", {"provider_id": provider_id, "name": "spare"})
            domain.stage_secret("api_key", f"{provider_id}\u001fdefault", "sk-replace-default")
            domain.dispatch(
                "model.add",
                {
                    "provider_id": provider_id,
                    "model": {
                        "name": "parked-model",
                        "upstream_model": "parked-model",
                        "api_key_name": "spare",
                        "enabled": False,
                    },
                },
            )
            self.assertTrue(domain.validate()["valid"], domain.validate())

    def test_a_custom_key_beside_an_account_is_a_key_of_that_row(self) -> None:
        """One OpenAI row owns its accounts *and* the keys beside them.

        An account is not the only credential a service row answers with: the
        config writer already emits one deployment per credential, a signing-in
        account and a plain key included.  The pane therefore offers ＋ on that
        row, and ＋ must work there — a key list whose only visible action is
        refused by Core is a button that does nothing, which is what the pane
        showed before this.  The account's own credential is still out of reach:
        what is refused now is a slot whose value Core minted, not every slot on
        a login row.
        """

        directory, domain = self._domain()
        with directory:
            provider_id = domain.dispatch(
                "service_provider.add", {"kind": "openai_login"}
            )["providers"][0]["id"]
            manager = domain._auth_manager()
            ref = domain._provider_accounts(domain._draft["providers"][0])[0]["ref"]
            atomic_write_json(
                manager._secure_chatgpt_auth_file(ref, create=True),
                {"access_token": "synthetic-access-token", "expires_at": 4102444800},
            )

            added = domain.dispatch(
                "provider.key_add", {"provider_id": provider_id, "name": "platform"}
            )
            self.assertEqual(["platform"], added["providers"][0]["api_key_names"])
            domain.stage_secret(
                "api_key",
                f"{provider_id}\u001fplatform",
                "sk-replace-platform-placeholder",
            )
            self.assertTrue(domain.validate()["valid"], domain.validate())
            domain.apply()

            saved = ProvidersModelsDomain(domain.config_path).snapshot()["providers"][0]
            self.assertEqual(["platform"], saved["api_key_names"])
            self.assertEqual(1, len(saved["accounts"]))
            # A row created empty invents no model: its first rows arrive
            # through 获取模型, which asks the account or key the user picked.
            self.assertEqual([], saved["models"])

    def test_a_custom_key_can_join_a_provider_with_a_relay_key(self) -> None:
        """A relay slot does not own the provider's other key slots.

        The provider pane adds a custom key through the same ``provider.key_add``
        action whether the relay is the only credential or one of several.  The
        independent slot must remain valid beside a station-backed slot and
        survive an apply/reload with its value.
        """

        directory, domain = self._domain()
        with directory:
            provider_id = domain.dispatch(
                "provider.add",
                {
                    "provider": {
                        "name": "relay-with-custom",
                        "enabled": True,
                        "api_base": "https://relay.example.test/v1",
                        "api_keys": [
                            {
                                "id": "slot-relay",
                                "name": "default",
                                "value": "",
                                "source": {
                                    "kind": "relay",
                                    "station_id": "station-1",
                                    "account_id": "account-1",
                                    "resource_id": "resource-1",
                                },
                            }
                        ],
                        "models": [],
                    }
                },
            )["providers"][0]["id"]

            added = domain.dispatch(
                "provider.key_add", {"provider_id": provider_id, "name": "custom"}
            )
            sources = {
                key["name"]: key["source"]["kind"]
                for key in added["providers"][0]["key_states"]
            }
            self.assertEqual({"default": "relay", "custom": "independent"}, sources)

            domain.stage_secret(
                "api_key", f"{provider_id}\x1fcustom", "sk-replace-custom-key"
            )
            self.assertTrue(domain.validate()["valid"], domain.validate())
            self.assertTrue(domain.apply()["applied"])

            saved = ProvidersModelsDomain(domain.config_path).snapshot()["providers"][0]
            saved_sources = {
                key["name"]: (key["configured"], key["source"]["kind"])
                for key in saved["key_states"]
            }
            self.assertEqual(
                {
                    "default": (False, "relay"),
                    "custom": (True, "independent"),
                },
                saved_sources,
            )

    def test_a_credential_route_never_borrows_the_rows_base_or_its_account(
        self,
    ) -> None:
        """A key route speaks the plain wire at the service's own address.

        The account-backed row stores no base — its adapter owns the address —
        so a key beside it must not inherit one, and the key's route must not
        carry the account's reference.  Both were the same mistake: a shared
        scope copied the row's fields onto every credential, so the key answered
        with the account's credential and the account's routes moved to the
        platform endpoint on the next save.
        """

        from young_router.config import api as config_api

        directory, domain = self._domain()
        with directory:
            provider_id = domain.dispatch(
                "service_provider.add", {"kind": "openai_login"}
            )["providers"][0]["id"]
            manager = domain._auth_manager()
            ref = domain._provider_accounts(domain._draft["providers"][0])[0]["ref"]
            atomic_write_json(
                manager._secure_chatgpt_auth_file(ref, create=True),
                {"access_token": "synthetic-access-token", "expires_at": 4102444800},
            )
            domain.dispatch(
                "provider.key_add", {"provider_id": provider_id, "name": "platform"}
            )
            domain.stage_secret(
                "api_key",
                f"{provider_id}\u001fplatform",
                "sk-replace-platform-placeholder",
            )
            domain.apply()

            domain = ProvidersModelsDomain(domain.config_path)
            provider = domain.draft_state()["providers"][0]
            self.assertEqual("", provider.get("api_base"))
            scopes = {
                credential_id: scoped
                for scoped, credential_id in config_api._credential_scopes(provider)
            }
            self.assertEqual(2, len(scopes))
            self.assertEqual("", scopes[ref]["api_base"])
            self.assertEqual("openai_login", scopes[ref]["auth_kind"])
            key_scope = next(
                scoped for credential_id, scoped in scopes.items() if credential_id != ref
            )
            self.assertEqual("api_key", key_scope["auth_kind"])
            self.assertEqual("", key_scope["auth_credential_ref"])
            self.assertEqual("https://api.openai.com/v1", key_scope["api_base"])

    def test_a_route_answers_with_the_one_account_it_names(self) -> None:
        """One route, one credential: an account or a key, never both.

        A row's routes used to answer with every credential it owned, so the
        pane listed each model under all of the row's accounts and keys at once
        and could not say which one it belonged to.  A route now names the
        credential it answers with — ``account_ref`` for an account, the key
        slot for a key — and Core projects the account it resolves to, so the
        list files every route in exactly one group.
        """

        directory, domain = self._domain()
        with directory:
            provider_id = domain.dispatch(
                "service_provider.add", {"kind": "openai_login"}
            )["providers"][0]["id"]
            manager = domain._auth_manager()
            provider = domain._draft["providers"][0]
            first_ref = domain._provider_accounts(provider)[0]["ref"]
            atomic_write_json(
                manager._secure_chatgpt_auth_file(first_ref, create=True),
                {"access_token": "synthetic-first", "expires_at": 4102444800},
            )
            # A second account, signed in as well: two routes may each name one.
            started = domain.dispatch(
                "service_provider.auth_start", {"provider_id": provider_id}
            )
            second_ref = started["operation_summary"]["account_ref"]
            self.assertNotEqual(first_ref, second_ref)
            atomic_write_json(
                manager._secure_chatgpt_auth_file(second_ref, create=True),
                {"access_token": "synthetic-second", "expires_at": 4102444800},
            )

            domain.dispatch(
                "model.add",
                {
                    "provider_id": provider_id,
                    "model": {
                        "name": "first-model",
                        "upstream_model": "first-model",
                        "account_ref": first_ref,
                        "enabled": True,
                    },
                },
            )
            domain.dispatch(
                "model.add",
                {
                    "provider_id": provider_id,
                    "model": {
                        "name": "second-model",
                        "upstream_model": "second-model",
                        "account_ref": second_ref,
                        "enabled": True,
                    },
                },
            )

            models = {
                entry["model_name"]: entry
                for entry in domain.snapshot()["providers"][0]["models"]
            }
            self.assertEqual(first_ref, models["first-model"]["account_ref"])
            self.assertEqual(second_ref, models["second-model"]["account_ref"])
            # The key column of either route states no key: an account is not a
            # key slot, and a route answers with one thing.
            for entry in models.values():
                self.assertEqual("", entry["provider_key_id"])

            # A route that names an account the row no longer owns is refused,
            # rather than written as a deployment nothing can authenticate.
            with self.assertRaisesRegex(DomainError, "account is unavailable"):
                domain.dispatch(
                    "model.patch",
                    {
                        "provider_id": provider_id,
                        "model_id": models["first-model"]["editor_id"],
                        "changes": {"account_ref": "provider-auth-unknown"},
                    },
                )

    def test_a_key_route_states_no_account_and_a_login_row_needs_a_credential(
        self,
    ) -> None:
        """A key route answers with its key; a credential-less row is an error.

        A route that names a custom key must not also carry an account — one
        deployment answers with one credential, and the two fields would
        disagree the moment either changed.  A route that names neither has
        nothing to answer as, so Apply refuses it instead of silently writing no
        route while the pane still lists the model.
        """

        directory, domain = self._domain()
        with directory:
            provider_id = domain.dispatch(
                "service_provider.add", {"kind": "openai_login"}
            )["providers"][0]["id"]
            manager = domain._auth_manager()
            provider = domain._draft["providers"][0]
            ref = domain._provider_accounts(provider)[0]["ref"]
            atomic_write_json(
                manager._secure_chatgpt_auth_file(ref, create=True),
                {"access_token": "synthetic-access-token", "expires_at": 4102444800},
            )
            domain.dispatch(
                "provider.key_add", {"provider_id": provider_id, "name": "platform"}
            )
            domain.stage_secret(
                "api_key",
                f"{provider_id}\u001fplatform",
                "sk-replace-platform-placeholder",
            )
            key = domain._provider_api_keys(domain._draft["providers"][0])[0]

            added = domain.dispatch(
                "model.add",
                {
                    "provider_id": provider_id,
                    "model": {
                        "name": "keyed",
                        "upstream_model": "keyed",
                        "provider_key_id": key["id"],
                        "api_key_name": key["name"],
                        "account_ref": ref,
                        "enabled": True,
                    },
                },
            )
            model = added["providers"][0]["models"][0]
            # The key wins: an account reference beside it is dropped, because
            # one deployment answers with one credential.
            self.assertEqual("", model["account_ref"])
            self.assertEqual(key["id"], model["provider_key_id"])

            # Clearing the key falls back to the row's default account, because
            # a route that names no credential answers with that account — the
            # same reading a document written before routes could name one has.
            cleared = domain.dispatch(
                "model.patch",
                {
                    "provider_id": provider_id,
                    "model_id": model["editor_id"],
                    "changes": {"provider_key_id": "", "api_key_name": ""},
                },
            )
            fallback = cleared["providers"][0]["models"][0]
            self.assertEqual("", fallback["provider_key_id"])
            self.assertEqual(ref, fallback["account_ref"])

            # A row with no account and no key serves nothing, so its routes are
            # refused rather than written as deployments nothing can authenticate.
            domain.dispatch(
                "service_provider.auth_logout", {"provider_id": provider_id}
            )
            validation = domain.validate()
            self.assertFalse(validation["valid"])
            self.assertEqual("model_credential_required", validation["issues"][0]["code"])

    def test_signing_one_account_out_moves_its_routes_to_the_row_default(
        self,
    ) -> None:
        """Removing an account keeps its routes answering.

        A route names the account it answers with, so signing that account out
        would leave the route naming a credential the row no longer owns — and a
        login-backed row writes no route it cannot authenticate.  The routes move
        to the row's own default, which is the same choice a route that names
        nothing already means.
        """

        directory, domain = self._domain()
        with directory:
            provider_id = domain.dispatch(
                "service_provider.add", {"kind": "openai_login"}
            )["providers"][0]["id"]
            manager = domain._auth_manager()
            provider = domain._draft["providers"][0]
            first_ref = domain._provider_accounts(provider)[0]["ref"]
            atomic_write_json(
                manager._secure_chatgpt_auth_file(first_ref, create=True),
                {"access_token": "synthetic-first", "expires_at": 4102444800},
            )
            started = domain.dispatch(
                "service_provider.auth_start", {"provider_id": provider_id}
            )
            second_ref = started["operation_summary"]["account_ref"]
            atomic_write_json(
                manager._secure_chatgpt_auth_file(second_ref, create=True),
                {"access_token": "synthetic-second", "expires_at": 4102444800},
            )
            added = domain.dispatch(
                "model.add",
                {
                    "provider_id": provider_id,
                    "model": {
                        "name": "second-only",
                        "upstream_model": "second-only",
                        "account_ref": second_ref,
                        "enabled": True,
                    },
                },
            )
            model_id = added["providers"][0]["models"][0]["editor_id"]

            domain.dispatch(
                "service_provider.auth_logout",
                {"provider_id": provider_id, "account_ref": second_ref},
            )
            model = domain.draft_state()["providers"][0]["models"][0]
            self.assertEqual(first_ref, model["account_ref"])
            self.assertTrue(domain.validate()["valid"], domain.validate())
            # The route the pane shows is the route the document writes.
            snapshot = domain.snapshot()["providers"][0]["models"][0]
            self.assertEqual(first_ref, snapshot["account_ref"])
            self.assertEqual(model_id, snapshot["editor_id"])

    def test_several_enabled_openai_accounts_are_several_routes(self) -> None:
        """The single-slot rule existed for one process-global token directory.

        Each route now states its own account credential (see
        ``config/dump.py`` and the proxy's account patch), so two signed-in
        accounts are two deployments of the same model group and the router
        spreads requests across them.
        """

        directory, domain = self._domain()
        with directory:
            domain.dispatch("service_provider.add", {"kind": "openai_login", "name": "One"})
            domain.dispatch("service_provider.add", {"kind": "openai_login", "name": "Two"})
            manager = domain._auth_manager()
            for provider in domain._draft["providers"]:
                provider["enabled"] = True
                ref = domain._provider_auth_state(provider)["credential_ref"]
                atomic_write_json(
                    manager._secure_chatgpt_auth_file(ref, create=True),
                    {"access_token": f"token-{ref}", "expires_at": 4102444800},
                )
            validation = domain.validate()
            self.assertTrue(validation["valid"], validation)
            refs = [
                domain._provider_auth_state(provider)["credential_ref"]
                for provider in domain.draft_state()["providers"]
            ]
            self.assertEqual(2, len(set(refs)))

    def test_existing_login_provider_is_readable_but_normal_patch_is_blocked(self) -> None:
        directory, domain = self._domain()
        with directory:
            domain._draft["providers"].append(
                {
                    "name": "Legacy OpenAI",
                    "api_base": "",
                    "auth_kind": "openai_login",
                    "auth_credential_ref": "chatgpt-account",
                    "extra": {
                        "x-young-router-provider-auth": {
                            "kind": "openai_login",
                            "credential_ref": "chatgpt-account",
                        }
                    },
                    "models": [],
                }
            )
            provider = domain.snapshot()["providers"][0]
            self.assertEqual("openai_login", provider["auth_kind"])
            with self.assertRaisesRegex(DomainError, "Service Provider Management"):
                domain.dispatch(
                    "provider.patch",
                    {
                        "provider_id": provider["id"],
                        "changes": {"name": "Renamed"},
                    },
                )
            domain.dispatch(
                "service_provider.patch",
                {
                    "provider_id": provider["id"],
                    "changes": {"name": "Renamed"},
                },
            )
            self.assertEqual("Renamed", domain.snapshot()["providers"][0]["name"])

    def test_a_new_claude_route_is_pinned_to_the_wire_it_serves(self) -> None:
        """A key provider's Claude route starts pinned to Messages.

        A relay channel that mounts Messages refuses the Responses shape for a
        Claude model, so a route left on ``fallback`` first pays that refusal on
        every request before the alternate surface is tried.  The mode therefore
        follows the route's own surface for a plain-key provider, while a route
        the user already decided keeps its choice.  A family with no native wire
        of its own -- here a Qwen model -- still follows the client.
        """

        directory, domain = self._domain()
        with directory:
            provider_id = domain.dispatch(
                "provider.add",
                {
                    "provider": {
                        "name": "Claude Channel",
                        "api_base": "https://api.example.test/v1",
                        "create_default_api_key": True,
                    }
                },
            )["providers"][0]["id"]

            snapshot = domain.dispatch(
                "model.add",
                {
                    "provider_id": provider_id,
                    "model": {
                        "name": "claude-opus-5-5",
                        "upstream_model": "anthropic/claude-opus-5-5",
                        "enabled": True,
                        "order": 0,
                    },
                },
            )
            claude_route = snapshot["providers"][0]["models"][0]
            self.assertEqual("anthropic", claude_route["upstream_url_surface"])
            self.assertEqual("fixed", claude_route["upstream_protocol_mode"])

            # A route of another family on the same provider still follows the
            # client: Chat is the wire every relay answers, and nothing about
            # this model makes one protocol its own.
            snapshot = domain.dispatch(
                "model.add",
                {
                    "provider_id": provider_id,
                    "model": {
                        "name": "qwen-compatible",
                        "upstream_model": "openai/qwen3.8-max",
                        "enabled": True,
                        "order": 1,
                    },
                },
            )
            models = {
                model["model_name"]: model
                for model in snapshot["providers"][0]["models"]
            }
            self.assertEqual("openai/chat", models["qwen-compatible"]["upstream_url_surface"])
            self.assertEqual("fallback", models["qwen-compatible"]["upstream_protocol_mode"])
            self.assertEqual("fixed", models["claude-opus-5-5"]["upstream_protocol_mode"])

            # The user's own choice survives every later edit of the group.
            claude_id = models["claude-opus-5-5"]["editor_id"]
            domain.dispatch(
                "model.patch",
                {
                    "provider_id": provider_id,
                    "model_id": claude_id,
                    "changes": {"upstream_protocol_mode": "fallback"},
                },
            )
            snapshot = domain.dispatch(
                "model.add",
                {
                    "provider_id": provider_id,
                    "model": {
                        "name": "another-claude",
                        "upstream_model": "anthropic/claude-sonnet-4-5",
                        "enabled": True,
                        "order": 2,
                    },
                },
            )
            models = {
                model["model_name"]: model
                for model in snapshot["providers"][0]["models"]
            }
            self.assertEqual("fallback", models["claude-opus-5-5"]["upstream_protocol_mode"])
            self.assertEqual("fixed", models["another-claude"]["upstream_protocol_mode"])

    def test_a_new_gpt_route_is_pinned_to_responses(self) -> None:
        """A GPT route starts pinned to Responses, its native wire.

        Responses is the wire this family was built for; left on ``fallback``,
        every request first gets bridged to Chat and its reasoning summary comes
        back aggregated.  The pin is the same decision a Claude route makes, and
        a probe that finds Responses unsupported rewrites the surface -- the
        route then keeps that answer pinned instead of re-trying a wire the
        station already refused.  An Images model is not in this family: it
        answers neither chat wire, so it keeps the Chat inference.
        """

        directory, domain = self._domain()
        with directory:
            provider_id = domain.dispatch(
                "provider.add",
                {
                    "provider": {
                        "name": "OpenAI Channel",
                        "api_base": "https://api.example.test/v1",
                        "create_default_api_key": True,
                    }
                },
            )["providers"][0]["id"]

            snapshot = domain.dispatch(
                "model.add",
                {
                    "provider_id": provider_id,
                    "model": {
                        "name": "gpt-5",
                        "upstream_model": "openai/gpt-5",
                        "enabled": True,
                        "order": 0,
                    },
                },
            )
            route = snapshot["providers"][0]["models"][0]
            self.assertEqual("openai/responses", route["upstream_url_surface"])
            self.assertEqual("fixed", route["upstream_protocol_mode"])

            snapshot = domain.dispatch(
                "model.add",
                {
                    "provider_id": provider_id,
                    "model": {
                        "name": "gpt-image-2",
                        "upstream_model": "openai/gpt-image-2",
                        "enabled": True,
                        "order": 1,
                    },
                },
            )
            models = {
                model["model_name"]: model
                for model in snapshot["providers"][0]["models"]
            }
            self.assertEqual("openai/chat", models["gpt-image-2"]["upstream_url_surface"])
            self.assertEqual("fallback", models["gpt-image-2"]["upstream_protocol_mode"])

            # The user's own choice survives every later edit of the group.
            gpt_id = models["gpt-5"]["editor_id"]
            domain.dispatch(
                "model.patch",
                {
                    "provider_id": provider_id,
                    "model_id": gpt_id,
                    "changes": {"upstream_protocol_mode": "fallback"},
                },
            )
            snapshot = domain.dispatch(
                "model.add",
                {
                    "provider_id": provider_id,
                    "model": {
                        "name": "gpt-5.1",
                        "upstream_model": "openai/gpt-5.1",
                        "enabled": True,
                        "order": 2,
                    },
                },
            )
            models = {
                model["model_name"]: model
                for model in snapshot["providers"][0]["models"]
            }
            self.assertEqual("fallback", models["gpt-5"]["upstream_protocol_mode"])
            self.assertEqual("fixed", models["gpt-5.1"]["upstream_protocol_mode"])
            self.assertEqual("openai/responses", models["gpt-5.1"]["upstream_url_surface"])


class RuntimeOwnedStateRootTests(unittest.TestCase):
    """A domain and Core must name the same state directories.

    A bare domain is built with the configuration document, which lives inside
    the runtime directory.  Passing that directory as the *root* put every
    state file one level too deep -- ``.litellm-runtime/.litellm-runtime/
    provider-auth`` -- while Core's own instance wrote the real one, so a
    signed-in account, a WorkBuddy catalog and an Our Free Model worker each
    had two homes and the pane read whichever it happened to create.
    """

    def test_a_bare_domain_resolves_the_state_core_writes(self) -> None:
        from young_router.adapters.our_free_model import OurFreeModelRuntime
        from young_router.adapters.workbuddy import WorkBuddyRuntime

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runtime = root / ".litellm-runtime"
            runtime.mkdir()
            config = runtime / "config.yaml"
            config.write_text("providers: {}\nmodel_list: []\n", encoding="utf-8")

            domain = ProvidersModelsDomain(
                config, auth_manager=None, workbuddy=None, our_free_model=None
            )

            self.assertEqual(ProviderAuthManager(root).root, domain._auth_manager().root)
            self.assertEqual(WorkBuddyRuntime(root).root, domain._workbuddy().root)
            self.assertEqual(
                OurFreeModelRuntime(root).root,
                domain._our_free_model_runtime().root,
            )
            # One runtime directory, never a nested copy of it.
            for adapter_root in (
                domain._auth_manager().root,
                domain._workbuddy().root,
                domain._our_free_model_runtime().root,
            ):
                self.assertEqual(1, str(adapter_root).count(".litellm-runtime"))


if __name__ == "__main__":
    unittest.main()
