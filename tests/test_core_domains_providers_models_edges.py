"""Edge cases in the providers and models domain."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from young_router.core.domains import DomainError
from young_router.core.domains.providers_models import ProvidersModelsDomain, _route_key_renamed
from young_router.core.provider_auth import ProviderAuthManager


def _domain(**kwargs):
    directory = tempfile.TemporaryDirectory()
    root = Path(directory.name)
    config = root / "config.yaml"
    config.write_text("providers: {}\nmodel_list: []\n", encoding="utf-8")
    return directory, ProvidersModelsDomain(
        config, auth_manager=ProviderAuthManager(root), **kwargs
    )


class KiloOnlyRuntime:
    """A lane whose only channel is Kilo, with a window and a picker group."""

    def models(self, provider="our-free-model", *, refresh=False):
        return {
            "available": True,
            "detail": "",
            "models": [{"id": "kilo-auto/free", "context_window": 131_072}],
            "routes": {"kilo-group": ["kilo-auto/free"]},
            "channels": {"kilo-auto/free": "kilo"},
            "status": {"provider": provider, "state": "ready", "detail": "", "modelCount": 1},
        }


class ProviderEditorTests(unittest.TestCase):
    def test_provider_and_key_edits_keep_their_ids_across_apply_and_rename(self) -> None:
        directory, domain = _domain()
        with directory:
            provider_id = domain.dispatch(
                "provider.add",
                {"provider": {"name": "before", "api_base": "https://example.test/v1", "models": [], "enabled": True}},
            )["providers"][0]["editor_id"]
            domain.apply()

            domain.dispatch("provider.patch", {"provider_id": provider_id, "changes": {"name": "after"}})
            self.assertEqual(provider_id, domain.snapshot()["providers"][0]["editor_id"])
            domain.apply()
            self.assertEqual(provider_id, domain.snapshot()["providers"][0]["editor_id"])

            domain.dispatch("provider.key_add", {"provider_id": provider_id, "name": "key-1"})
            self.assertTrue(domain.validate()["valid"])
            domain.apply()
            provider = domain.snapshot()["providers"][0]
            key_id = provider["key_states"][0]["id"]
            self.assertEqual(provider_id, provider["editor_id"])

            target = f"{provider_id}\x1fid\x1f{key_id}"
            model_id = domain.dispatch(
                "model.add",
                {
                    "provider_id": provider_id,
                    "model": {
                        "name": "chat",
                        "upstream_model": "chat",
                        "provider_key_id": key_id,
                        "api_key_name": "key-1",
                        "enabled": True,
                    },
                },
            )["providers"][0]["models"][-1]["editor_id"]
            validation = domain.validate()
            self.assertFalse(validation["valid"])
            self.assertEqual("api_key_value_required", validation["issues"][0]["code"])
            domain.stage_secret("api_key", target, "test-key-material")
            self.assertTrue(domain.secret_present("api_key", target))
            self.assertEqual("test-key-material", domain.trusted_secret_value("api_key", target))
            self.assertTrue(domain.validate()["valid"])
            domain.dispatch("provider.key_patch", {"provider_id": provider_id, "old_name": "key-1", "name": "renamed-key"})
            self.assertEqual("renamed-key", domain.snapshot()["providers"][0]["models"][0]["api_key_name"])
            domain.apply()
            self.assertEqual(model_id, domain.snapshot()["providers"][0]["models"][0]["editor_id"])
            self.assertEqual(provider_id, domain.snapshot()["providers"][0]["editor_id"])

    def test_transaction_restore_rebinds_editor_ids_to_the_restored_draft(self) -> None:
        directory, domain = _domain()
        with directory:
            provider_id = domain.dispatch(
                "provider.add",
                {"provider": {"name": "before", "api_base": "https://example.test/v1", "models": [], "enabled": True}},
            )["providers"][0]["editor_id"]
            checkpoint = domain.transaction_checkpoint()
            domain.dispatch("provider.patch", {"provider_id": provider_id, "changes": {"name": "temporary"}})
            domain.restore_transaction(checkpoint)
            restored_id = domain.snapshot()["providers"][0]["editor_id"]
            self.assertEqual(provider_id, restored_id)
            domain.dispatch("provider.key_add", {"provider_id": restored_id, "name": "first"})


class ProviderLogoutAllTests(unittest.TestCase):
    def test_signing_every_account_out_detaches_their_routes(self) -> None:
        directory, domain = _domain()
        with directory:
            provider_id = domain.dispatch(
                "service_provider.add", {"kind": "openai_login"}
            )["providers"][0]["id"]
            account_ref = domain._provider_accounts(domain._draft["providers"][0])[0]["ref"]
            domain.dispatch(
                "model.add",
                {
                    "provider_id": provider_id,
                    "model": {
                        "name": "account-route",
                        "upstream_model": "account-route",
                        "account_ref": account_ref,
                        "enabled": True,
                    },
                },
            )
            self.assertEqual(account_ref, domain.draft_state()["providers"][0]["models"][0]["account_ref"])
            domain.dispatch(
                "service_provider.auth_logout", {"provider_id": provider_id}
            )
            model = domain.draft_state()["providers"][0]["models"][0]
            self.assertNotIn("account_ref", model)


class OurFreeModelChannelProjectionTests(unittest.TestCase):
    def test_a_kilo_only_row_reports_its_channel_window_and_group(self) -> None:
        directory, domain = _domain(our_free_model=KiloOnlyRuntime())
        with directory:
            provider = domain.dispatch(
                "service_provider.add",
                {"kind": "our_free_model_login", "channel": "kilo", "name": "Kilo"},
            )["providers"][0]
            route = provider["models"][0]
            self.assertEqual(131_072, route["upstream_context_window"])
            self.assertEqual("kilo-group", route["lane_source"])


class ModelBatchDeleteTests(unittest.TestCase):
    def test_delete_many_removes_the_selected_rows_and_refuses_partial_matches(self) -> None:
        directory, domain = _domain()
        with directory:
            provider_id = domain.dispatch(
                "provider.add",
                {"provider": {"name": "batch", "api_base": "https://example.test/v1", "models": []}},
            )["providers"][0]["editor_id"]
            domain.dispatch(
                "model.add_many",
                {
                    "provider_id": provider_id,
                    "models": [
                        {"name": "one", "upstream_model": "one"},
                        {"name": "two", "upstream_model": "two"},
                        {"name": "three", "upstream_model": "three"},
                    ],
                },
            )
            rows = domain.snapshot()["providers"][0]["models"]
            ids = [row["editor_id"] for row in rows]
            summary = domain.dispatch(
                "model.delete_many",
                {"provider_id": provider_id, "model_ids": [ids[2], ids[0], ids[2]]},
            )["operation_summary"]
            self.assertEqual(
                {"operation": "model_delete_many", "deleted_models": 2},
                summary,
            )
            self.assertEqual(
                ["two"],
                [row["model_name"] for row in domain.snapshot()["providers"][0]["models"]],
            )
            # One stale id must refuse the whole request rather than leave the
            # other selected rows deleted behind a partial confirmation.
            with self.assertRaises(DomainError):
                domain.dispatch(
                    "model.delete_many",
                    {"provider_id": provider_id, "model_ids": [ids[1], "missing"]},
                )
            self.assertEqual(
                ["two"],
                [row["model_name"] for row in domain.snapshot()["providers"][0]["models"]],
            )
            with self.assertRaises(DomainError):
                domain.dispatch(
                    "model.delete_many",
                    {"provider_id": provider_id, "model_ids": []},
                )
            self.assertTrue(domain.validate()["valid"])
            domain.apply()
            reloaded = ProvidersModelsDomain(domain.config_path)
            self.assertEqual(
                ["two"],
                [row["model_name"] for row in reloaded.snapshot()["providers"][0]["models"]],
            )


class RouteKeyRenameTests(unittest.TestCase):
    def test_a_rename_keeps_a_slashed_model_and_the_segment_separators(self) -> None:
        route_key = "model=openrouter/free / provider=openrouter / upstream=openai/vendor-chat"
        self.assertEqual(
            "model=openrouter/slow / provider=openrouter / upstream=openai/vendor-chat",
            _route_key_renamed(route_key, "openrouter/slow"),
        )


class SafeProviderExtraTests(unittest.TestCase):
    def test_a_malformed_litellm_extra_does_not_break_the_row(self) -> None:
        directory, domain = _domain()
        with directory:
            provider = domain._safe_provider(
                {
                    "name": "edge",
                    "auth_kind": "api_key",
                    "models": [
                        {
                            "model_name": "route",
                            "litellm_model": "openai/route",
                            "litellm_extra": ["rpm=1"],
                        }
                    ],
                },
                0,
            )
        self.assertEqual({}, provider["models"][0]["litellm_extra"])
