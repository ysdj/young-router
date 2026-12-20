from __future__ import annotations

import copy
import json
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from unittest.mock import patch

import yaml

from young_router.core.domains.providers_models import ProvidersModelsDomain
from young_router.core.domains.relay_accounts import RelayAccountsDomain, RelayAccountsError, RelaySessionRejectedError
from young_router.core.service import CoreError, CoreStore, _relay_binding_projection, _relay_dependency_sources


class RelayCoordinatorHTTP:
    """A small authenticated relay fixture that records remote writes."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.deleted = False
        self.resource_name = "Primary"
        self.group_name = "default"
        # The models the station's gateway answers for every key.  A test that
        # needs a catalog to have moved sets this before its read.
        self.model_names = ["model-a"]
        self.resource_group = "default"
        self.extra_group = ""
        self.created_ids = 0
        self.created: list[dict[str, object]] = []
        self.lose_next_update_response = False

    def json(self, origin: str, path: str, *, headers: dict[str, str]) -> object:
        del origin, headers
        self.calls.append(("GET", path))
        if path == "/v1/models":
            return {"data": [{"id": name} for name in self.model_names]}
        if path == "/api/user/self/groups":
            # A station renames a group in place: the group it used to offer is
            # simply absent from this answer, while the key that served it still
            # names the old group.  ``extra_group`` lets a case state a second
            # group, so an orphan matches no group at all.
            offered = {self.group_name: {"ratio": 1.25}}
            if self.extra_group:
                offered[self.extra_group] = {"ratio": 0.5}
            return {"data": offered}
        if path == "/api/token/?p=1&size=100":
            items = [] if self.deleted else [
                {
                    "id": 7,
                    "name": self.resource_name,
                    "status": 1,
                    "key": "replace-secret",
                    "group": self.resource_group,
                }
            ]
            # A create answers with the id the station assigned, and the station
            # then lists it: reconciliation matches the created key by name.
            items.extend(self.created)
            return {"data": {"items": items}}
        if path == "/api/token/7":
            return {
                "data": {
                    "id": 7,
                    "name": self.resource_name,
                    "status": 1,
                    "key": "replace-secret",
                    "expired_time": -1,
                    "remain_quota": 0,
                    "unlimited_quota": True,
                    "model_limits_enabled": False,
                    "model_limits": "",
                    "allow_ips": "",
                    "group": self.resource_group,
                    "cross_group_retry": False,
                }
            }
        raise AssertionError(f"unexpected GET {path}")

    def post(
        self,
        origin: str,
        path: str,
        *,
        headers: dict[str, str],
        body: dict[str, object] | None = None,
    ) -> object:
        del origin, headers
        self.calls.append(("POST", path))
        if path == "/api/token/7/key":
            return {"data": {"key": "replace-materialized-key"}}
        if path == "/api/token/" and isinstance(body, dict):
            # A create answers with the id the station assigned, and the station
            # serves the key it just made from then on.
            self.created_ids += 1
            created_id = 1000 + self.created_ids
            self.created.append(
                {
                    "id": created_id,
                    "name": str(body.get("name", "")),
                    "status": 1,
                    "key": "replace-created-secret",
                    "group": str(body.get("group", "")),
                }
            )
            return {"success": True, "data": {"id": created_id}}
        raise AssertionError(f"unexpected POST {path}")

    def put(
        self,
        origin: str,
        path: str,
        *,
        headers: dict[str, str],
        body: dict[str, object] | None = None,
    ) -> object:
        del origin, headers
        self.calls.append(("PUT", path))
        if path == "/api/token/" and isinstance(body, dict) and isinstance(body.get("name"), str):
            self.resource_name = body["name"]
            if isinstance(body.get("group"), str):
                self.resource_group = body["group"]
            if self.lose_next_update_response:
                self.lose_next_update_response = False
                raise TimeoutError("simulated response loss")
        return {"success": True}

    def delete(self, origin: str, path: str, *, headers: dict[str, str]) -> object:
        del origin, headers
        self.calls.append(("DELETE", path))
        if path == "/api/token/7":
            self.deleted = True
        if path.startswith("/api/token/"):
            try:
                removed = int(path.rsplit("/", 1)[-1])
            except ValueError:
                removed = None
            if removed is not None:
                self.created = [item for item in self.created if item.get("id") != removed]
        return {"success": True}


class RelayApplyCoordinatorIntegrationTests(unittest.TestCase):
    def _linked_core(self, root: Path) -> tuple[CoreStore, RelayAccountsDomain, ProvidersModelsDomain, RelayCoordinatorHTTP, str, str]:
        http = RelayCoordinatorHTTP()
        relay = RelayAccountsDomain(root, http_client=http)
        providers = ProvidersModelsDomain(root / "config.yaml")
        core = CoreStore(domains=[relay, providers])
        account = core.dispatch(
            {
                "domain": "relay_accounts",
                "type": "account.add",
                "payload": {
                    "type": "newapi",
                    "label": "Relay",
                    "origin": "https://relay.example.test",
                },
            }
        )
        account_id = account["revision"] and relay.snapshot()["accounts"][0]["id"]
        core.accept_relay_login(
            account_id=account_id,
            account_type="newapi",
            label="Relay",
            origin="https://relay.example.test",
            username="person",
            cookie="session=fixture",
            user_id="37",
        )
        refreshed = core.refresh_relay_resources(account_id, revision=core.revision)
        self.assertEqual("ready", refreshed["resource_status"])
        resource_id = relay.snapshot()["accounts"][0]["resources"][0]["id"]
        imported = core.import_relay_resources(account_id, [resource_id], revision=core.revision)
        self.assertEqual("linked", imported["import_mode"])
        self.assertNotIn("replace-materialized-key", json.dumps(core.snapshot()))
        return core, relay, providers, http, account_id, resource_id

    def test_provider_imports_relay_key_without_secret_and_apply_materializes_it(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            http = RelayCoordinatorHTTP()
            relay = RelayAccountsDomain(root, http_client=http)
            providers = ProvidersModelsDomain(root / "config.yaml")
            core = CoreStore(domains=[relay, providers])
            core.dispatch(
                {
                    "domain": "relay_accounts",
                    "type": "account.add",
                    "payload": {
                        "type": "newapi",
                        "label": "Relay",
                        "origin": "https://relay.example.test",
                    },
                }
            )
            account_id = relay.snapshot()["accounts"][0]["id"]
            core.accept_relay_login(
                account_id=account_id,
                account_type="newapi",
                label="Relay",
                origin="https://relay.example.test",
                username="person",
                cookie="session=fixture",
            )
            core.refresh_relay_resources(account_id, revision=core.revision)
            account = relay.snapshot()["accounts"][0]
            resource_id = account["resources"][0]["id"]
            core.dispatch(
                {
                    "domain": "providers_models",
                    "type": "provider.add",
                    "payload": {
                        "provider": {
                            "name": "provider-a",
                            "enabled": True,
                            "api_base": "",
                            "models": [],
                        }
                    },
                },
                expected_revision=core.revision,
            )
            calls_before_import = list(http.calls)
            imported = core.dispatch(
                {
                    "domain": "providers_models",
                    "type": "provider.import_relay_key",
                    "payload": {
                        "provider_id": "provider-a",
                        "station_id": account["station_id"],
                        "account_id": account_id,
                        "resource_id": resource_id,
                    },
                },
                expected_revision=core.revision,
            )
            self.assertEqual(core.revision, imported["revision"])
            self.assertEqual(calls_before_import, http.calls)
            provider = providers.snapshot()["providers"][0]
            self.assertEqual(1, len(provider["key_states"]))
            slot_id = provider["key_states"][0]["id"]
            self.assertFalse(provider["key_states"][0]["configured"])
            self.assertEqual("relay", provider["key_states"][0]["source"]["kind"])
            self.assertNotIn("replace-materialized-key", json.dumps(core.snapshot()))

            core.dispatch(
                {
                    "domain": "providers_models",
                    "type": "provider.import_relay_key",
                    "payload": {
                        "provider_id": "provider-a",
                        "station_id": account["station_id"],
                        "account_id": account_id,
                        "resource_id": resource_id,
                    },
                },
                expected_revision=core.revision,
            )
            self.assertEqual(
                [slot_id],
                [item["id"] for item in providers.snapshot()["providers"][0]["key_states"]],
            )

            applied = core.apply(domain="providers_models", revision=core.revision)
            self.assertTrue(applied["applied"])
            self.assertEqual("applied", applied["status"])
            self.assertIn("relay_accounts", applied["domains"])
            private = providers.export(include_sensitive=True)["providers"][0]
            self.assertEqual("sk-replace-materialized-key", private["api_keys"][0]["value"])
            self.assertEqual("https://relay.example.test/v1", private["api_base"])
            self.assertNotIn("replace-materialized-key", json.dumps(core.snapshot()))

    def test_a_fetch_for_a_key_the_document_carries_reads_no_station_page(self) -> None:
        """获取模型 is the one listing, not a refresh of every key behind it.

        The pane used to run a resource refresh before the listing — five
        dashboard pages plus, on a station that serves no channel catalog, one
        `/v1/models` per key.  A credential the provider document already
        carries needs none of that: Core resolves it from the slot, and the
        press sends exactly the listing.  A station read here is the regression.
        """

        class ModelListResponse:
            status = 200

            def __enter__(self) -> "ModelListResponse":
                return self

            def __exit__(self, *_: object) -> None:
                return None

            def read(self, _size: int = -1) -> bytes:
                return json.dumps({"object": "list", "data": [{"id": "model-a"}]}).encode("utf-8")

            def getcode(self) -> int:
                return 200

        class ModelListOpener:
            def __init__(self) -> None:
                self.requests: list[Any] = []

            def open(self, request: Any, *, timeout: float) -> ModelListResponse:
                self.requests.append(request)
                return ModelListResponse()

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            core, relay, providers, http, account_id, resource_id = self._linked_core(root)
            core.dispatch(
                {
                    "domain": "providers_models",
                    "type": "provider.add",
                    "payload": {
                        "provider": {
                            "name": "provider-a",
                            "enabled": True,
                            "api_base": "",
                            "models": [],
                        }
                    },
                },
                expected_revision=core.revision,
            )
            core.dispatch(
                {
                    "domain": "providers_models",
                    "type": "provider.import_relay_key",
                    "payload": {
                        "provider_id": "provider-a",
                        "station_id": relay.snapshot()["accounts"][0]["station_id"],
                        "account_id": account_id,
                        "resource_id": resource_id,
                    },
                },
                expected_revision=core.revision,
            )
            applied = core.apply(domain="providers_models", revision=core.revision)
            self.assertTrue(applied["applied"])

            opener = ModelListOpener()
            calls_before_fetch = list(http.calls)
            with patch(
                "young_router.core.domains.providers_models.isolated_http_opener",
                return_value=opener,
            ):
                fetched = core.dispatch(
                    {
                        "domain": "providers_models",
                        "type": "provider.fetch_relay_resource_models",
                        "payload": {
                            "provider_id": "provider-a",
                            "station_id": relay.snapshot()["accounts"][0]["station_id"],
                            "account_id": account_id,
                            "resource_id": resource_id,
                        },
                    },
                    expected_revision=core.revision,
                )

            # The listing asked the gateway once; the station was not read at
            # all, and no key other than the selected one was listed.
            self.assertEqual(calls_before_fetch, http.calls)
            self.assertEqual(1, len(opener.requests))
            self.assertEqual("https://relay.example.test/v1/models", opener.requests[0].full_url)
            self.assertEqual("37", opener.requests[0].get_header("New-api-user"))
            summary = fetched["revision"] and core.snapshot()["action_summaries"]["providers_models"]["operation_summary"]
            self.assertEqual("fetch_models", summary["operation"])
            self.assertEqual(["model-a"], summary["models"])

    def test_a_listing_answer_becomes_the_keys_catalog_for_the_sheet(self) -> None:
        """获取模型's roster and 分组管理's 模型列表 are one answer.

        The chooser asks the key's own ``/v1/models``; the sheet paints the
        catalog the last account refresh stored.  When the station moved its
        roster, the sheet kept listing a model that key no longer served -- the
        key's own listing did not offer it, and the station answered
        ``model_not_found`` for a route imported from that list -- because the
        listing's answer lived only in the chooser.  A listing is the station
        answering for this key, so the row takes it (and the stamp that lets the
        next refresh reuse it).
        """

        class RosterResponse:
            status = 200

            def __init__(self, payload: dict[str, Any]) -> None:
                self._payload = payload

            def __enter__(self) -> "RosterResponse":
                return self

            def __exit__(self, *_: object) -> None:
                return None

            def read(self, _size: int = -1) -> bytes:
                return json.dumps(self._payload).encode("utf-8")

            def getcode(self) -> int:
                return 200

        class RosterOpener:
            def __init__(self, payload: dict[str, Any]) -> None:
                self.payload = payload
                self.requests: list[Any] = []

            def open(self, request: Any, *, timeout: float) -> RosterResponse:
                self.requests.append(request)
                return RosterResponse(self.payload)

        with tempfile.TemporaryDirectory() as directory:
            core, relay, _providers, http, account_id, resource_id = self._linked_core(Path(directory))
            # A provider slot the listing can name, materialized so the key's own
            # catalog is what the dispatch resolves.
            core.dispatch(
                {
                    "domain": "providers_models",
                    "type": "provider.add",
                    "payload": {
                        "provider": {"name": "provider-a", "enabled": True, "api_base": "", "models": []}
                    },
                },
                expected_revision=core.revision,
            )
            core.dispatch(
                {
                    "domain": "providers_models",
                    "type": "provider.import_relay_key",
                    "payload": {
                        "provider_id": "provider-a",
                        "station_id": relay.snapshot()["accounts"][0]["station_id"],
                        "account_id": account_id,
                        "resource_id": resource_id,
                    },
                },
                expected_revision=core.revision,
            )
            self.assertTrue(core.apply(domain="providers_models", revision=core.revision)["applied"])
            calls_before_fetch = list(http.calls)
            revision_before = core.revision
            listing_action = {
                "domain": "providers_models",
                "type": "provider.fetch_relay_resource_models",
                "payload": {
                    "provider_id": "provider-a",
                    "station_id": relay.snapshot()["accounts"][0]["station_id"],
                    "account_id": account_id,
                    "resource_id": resource_id,
                },
            }
            opener = RosterOpener({"object": "list", "data": [{"id": "model-a"}, {"id": "model-b"}]})
            with patch(
                "young_router.core.domains.providers_models.isolated_http_opener",
                return_value=opener,
            ):
                fetched = core.dispatch(listing_action, expected_revision=core.revision)

            # One listing, no station page behind it.
            self.assertEqual(1, len(opener.requests))
            self.assertEqual(calls_before_fetch, http.calls)
            resource = next(
                row for row in relay.snapshot()["accounts"][0]["resources"] if row["id"] == resource_id
            )
            # The sheet's row is what the chooser just read, stamped as an answer.
            self.assertEqual(["model-a", "model-b"], resource["models"])
            self.assertTrue(resource["models_observed_at"])
            self.assertGreater(fetched["revision"], revision_before)
            self.assertEqual(["model-a", "model-b"], fetched["action_summary"]["models"])

            with patch("young_router.core.domains.providers_models.isolated_http_opener", return_value=opener):
                for payload in ({"success": False, "data": []}, {"data": [{"detail": "non-model row"}]}):
                    opener.payload = payload
                    self.assertFalse(core.dispatch(listing_action)["action_summary"]["available"])
                    self.assertEqual(resource, relay.snapshot()["accounts"][0]["resources"][0])
                opener.payload = {"object": "list", "data": []}
                self.assertTrue(core.dispatch(listing_action)["action_summary"]["available"])
            account = relay.snapshot()["accounts"][0]
            self.assertEqual([], account["resources"][0]["models"])
            self.assertTrue(account["resources"][0]["models_observed_at"])
            self.assertEqual("no_models", account["resource_error"])

    def test_one_press_is_one_listing_even_when_the_draft_moved_under_it(self) -> None:
        """A roster read carries no revision, so no rebase can list twice.

        The press names a credential -- a provider id and the station resource --
        not draft content, and the slot it stages is merged into whatever draft
        Core holds.  A revision the pane has not seen therefore cannot change the
        question, yet it used to refuse the read: the pane's own quiet Apply, a
        debounce, or another window moved that revision often enough that one
        press became a conflict, and the UI's rebase then asked the station for
        the same roster again.  Core no longer refuses these reads, so neither a
        caller that still sends a revision nor one that omits it (the pane's own
        envelope) can cost a second `/v1/models`.  A *write* at a stale revision
        still conflicts: the guard itself is unchanged.
        """

        class ModelListResponse:
            status = 200

            def __enter__(self) -> "ModelListResponse":
                return self

            def __exit__(self, *_: object) -> None:
                return None

            def read(self, _size: int = -1) -> bytes:
                return json.dumps({"object": "list", "data": [{"id": "model-a"}]}).encode("utf-8")

            def getcode(self) -> int:
                return 200

        class ModelListOpener:
            def __init__(self) -> None:
                self.requests: list[Any] = []

            def open(self, request: Any, *, timeout: float) -> ModelListResponse:
                self.requests.append(request)
                return ModelListResponse()

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            core, relay, providers, _http, account_id, resource_id = self._linked_core(root)
            account = relay.snapshot()["accounts"][0]
            core.dispatch(
                {
                    "domain": "providers_models",
                    "type": "provider.add",
                    "payload": {
                        "provider": {
                            "name": "provider-a",
                            "enabled": True,
                            "api_base": "https://relay.example.test/v1",
                            "models": [],
                        }
                    },
                },
                expected_revision=core.revision,
            )
            core.dispatch(
                {
                    "domain": "providers_models",
                    "type": "provider.import_relay_key",
                    "payload": {
                        "provider_id": "provider-a",
                        "station_id": account["station_id"],
                        "account_id": account_id,
                        "resource_id": resource_id,
                    },
                },
                expected_revision=core.revision,
            )
            self.assertTrue(core.apply(domain="providers_models", revision=core.revision)["applied"])
            pane_revision = core.revision
            # The write that moves the revision under the press: the pane is
            # still holding the snapshot it read before it.
            provider = providers.snapshot()["providers"][0]
            core.dispatch(
                {
                    "domain": "providers_models",
                    "type": "provider.patch",
                    "payload": {"provider_id": provider["id"], "changes": {"enabled": False}},
                },
                expected_revision=core.revision,
            )
            self.assertGreater(core.revision, pane_revision)
            listing = {
                "domain": "providers_models",
                "type": "provider.fetch_relay_resource_models",
                "payload": {
                    "provider_id": provider["id"],
                    "station_id": account["station_id"],
                    "account_id": account_id,
                    "resource_id": resource_id,
                },
            }
            opener = ModelListOpener()
            with patch(
                "young_router.core.domains.providers_models.isolated_http_opener",
                return_value=opener,
            ):
                # The revision the pane held is stale.  Asking with it lists the
                # roster once, exactly like asking without one: the read never
                # becomes a second request because of a draft that moved.
                stale = core.dispatch(listing, expected_revision=pane_revision)
                self.assertEqual(1, len(opener.requests))
                self.assertEqual("fetch_models", stale["action_summary"]["operation"])
                self.assertEqual(1, stale["action_summary"]["attempts"])
                fetched = core.dispatch(listing)
                # A write at that same stale revision is still refused: what
                # changed is where a read's revision stops mattering, not the
                # guard on what a caller writes.
                with self.assertRaises(CoreError) as refused:
                    core.dispatch(
                        {
                            "domain": "providers_models",
                            "type": "provider.patch",
                            "payload": {"provider_id": provider["id"], "changes": {"enabled": True}},
                        },
                        expected_revision=pane_revision,
                    )
                self.assertEqual("revision_conflict", getattr(refused.exception, "code", ""))
            # Two presses, two listings: the count is the press, not the draft.
            self.assertEqual(2, len(opener.requests))
            summary = fetched["action_summary"]
            self.assertEqual("fetch_models", summary["operation"])
            self.assertEqual(["model-a"], summary["models"])
            self.assertEqual(1, summary["attempts"])

    def test_a_fetch_for_a_slot_with_no_value_reads_one_credential_and_the_listing(self) -> None:
        """A slot waiting for its first Apply costs the one key, not the account.

        The pane used to refresh the whole station before every relay listing,
        and the Apply-side resolver refreshed the whole account to find one
        credential.  A slot that carries no value can be answered by the key it
        names — one token read on New API — and the listing itself is the only
        catalog read this press needs.
        """

        class ModelListResponse:
            status = 200

            def __enter__(self) -> "ModelListResponse":
                return self

            def __exit__(self, *_: object) -> None:
                return None

            def read(self, _size: int = -1) -> bytes:
                return json.dumps({"object": "list", "data": [{"id": "model-a"}]}).encode("utf-8")

            def getcode(self) -> int:
                return 200

        class ModelListOpener:
            def __init__(self) -> None:
                self.requests: list[Any] = []

            def open(self, request: Any, *, timeout: float) -> ModelListResponse:
                self.requests.append(request)
                return ModelListResponse()

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            core, relay, providers, http, account_id, resource_id = self._linked_core(root)
            core.dispatch(
                {
                    "domain": "providers_models",
                    "type": "provider.add",
                    "payload": {
                        "provider": {
                            "name": "provider-a",
                            "enabled": True,
                            "api_base": "https://relay.example.test/v1",
                            "models": [],
                        }
                    },
                },
                expected_revision=core.revision,
            )
            core.dispatch(
                {
                    "domain": "providers_models",
                    "type": "provider.import_relay_key",
                    "payload": {
                        "provider_id": "provider-a",
                        "station_id": relay.snapshot()["accounts"][0]["station_id"],
                        "account_id": account_id,
                        "resource_id": resource_id,
                    },
                },
                expected_revision=core.revision,
            )

            opener = ModelListOpener()
            calls_before_fetch = list(http.calls)
            with patch(
                "young_router.core.domains.providers_models.isolated_http_opener",
                return_value=opener,
            ):
                fetched = core.dispatch(
                    {
                        "domain": "providers_models",
                        "type": "provider.fetch_relay_resource_models",
                        "payload": {
                            "provider_id": "provider-a",
                            "station_id": relay.snapshot()["accounts"][0]["station_id"],
                            "account_id": account_id,
                            "resource_id": resource_id,
                        },
                    },
                    expected_revision=core.revision,
                )

            # The credential is the key's own read, and nothing else about the
            # account is asked: no key list, no group catalog, no balance.
            self.assertEqual(
                [("POST", "/api/token/7/key")],
                http.calls[len(calls_before_fetch):],
            )
            self.assertEqual(1, len(opener.requests))
            summary = fetched["revision"] and core.snapshot()["action_summaries"]["providers_models"]["operation_summary"]
            self.assertEqual(["model-a"], summary["models"])



    def test_model_selects_a_discovered_relay_key_by_matching_base_url(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            http = RelayCoordinatorHTTP()
            relay = RelayAccountsDomain(root, http_client=http)
            providers = ProvidersModelsDomain(root / "config.yaml")
            core = CoreStore(domains=[relay, providers])
            core.dispatch(
                {
                    "domain": "relay_accounts",
                    "type": "account.add",
                    "payload": {
                        "type": "newapi",
                        "label": "Relay",
                        "origin": "https://relay.example.test",
                    },
                }
            )
            account = relay.snapshot()["accounts"][0]
            account_id = account["id"]
            core.accept_relay_login(
                account_id=account_id,
                account_type="newapi",
                label="Relay",
                origin="https://relay.example.test",
                username="person",
                cookie="session=fixture",
            )
            core.refresh_relay_resources(account_id, revision=core.revision)
            account = relay.snapshot()["accounts"][0]
            resource_id = account["resources"][0]["id"]
            core.dispatch(
                {
                    "domain": "providers_models",
                    "type": "provider.add",
                    "payload": {
                        "provider": {
                            "name": "provider-a",
                            "enabled": True,
                            "api_base": "https://relay.example.test/v1",
                            "models": [],
                        }
                    },
                },
                expected_revision=core.revision,
            )
            provider = providers.snapshot()["providers"][0]
            provider_id = provider["id"]
            core.dispatch(
                {
                    "domain": "providers_models",
                    "type": "model.add",
                    "payload": {
                        "provider_id": provider_id,
                        "model": {
                            "name": "public-chat",
                            "upstream_model": "model-a",
                        },
                    },
                },
                expected_revision=core.revision,
            )
            model_id = providers.snapshot()["providers"][0]["models"][0]["id"]
            calls_before_selection = list(http.calls)

            selected = core.dispatch(
                {
                    "domain": "providers_models",
                    "type": "model.select_relay_resource",
                    "payload": {
                        "provider_id": provider_id,
                        "model_id": model_id,
                        "station_id": account["station_id"],
                        "account_id": account_id,
                        "resource_id": resource_id,
                    },
                },
                expected_revision=core.revision,
            )

            self.assertEqual(calls_before_selection, http.calls)
            self.assertEqual(core.revision, selected["revision"])
            self.assertEqual(
                "model_relay_key_selected",
                core.snapshot()["action_summaries"]["providers_models"]["operation_summary"]["operation"],
            )
            provider = providers.snapshot()["providers"][0]
            relay_key = next(key for key in provider["key_states"] if key["source"]["kind"] == "relay")
            self.assertFalse(relay_key["configured"])
            model = provider["models"][0]
            self.assertEqual(relay_key["id"], model["provider_key_id"])
            self.assertEqual("relay_linked", model["catalog_mode"])
            self.assertNotIn("replace-secret", json.dumps(core.snapshot()))

    def test_a_model_edit_resolves_only_the_key_it_touches(self) -> None:
        """One route's stale upstream must not refuse an edit about another row.

        A dependency-only Apply used to hand every linked ProviderKey in the
        document to the relay domain.  Every one of those keys was then
        materialized and judged against its own catalog, so a route the user was
        not editing — a group that dropped an upstream model, a resource whose
        key moved — reported its issue inside this edit's Apply and the whole
        write answered ``relay_binding_failed``: the pane said the change the
        user just made was not applied, and named nothing about it.  The edit's
        own key is now the only one resolved, so the row being added is the row
        being judged.
        """

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            http = RelayCoordinatorHTTP()
            relay = RelayAccountsDomain(root, http_client=http)
            providers = ProvidersModelsDomain(root / "config.yaml")
            core = CoreStore(domains=[relay, providers])
            core.dispatch(
                {
                    "domain": "relay_accounts",
                    "type": "account.add",
                    "payload": {"type": "newapi", "label": "Relay", "origin": "https://relay.example.test"},
                }
            )
            account_id = relay.snapshot()["accounts"][0]["id"]
            core.accept_relay_login(
                account_id=account_id,
                account_type="newapi",
                label="Relay",
                origin="https://relay.example.test",
                username="person",
                cookie="session=fixture",
            )
            core.refresh_relay_resources(account_id, revision=core.revision)
            account = relay.snapshot()["accounts"][0]
            resource_id = account["resources"][0]["id"]
            core.import_relay_resources(account_id, [resource_id], revision=core.revision)
            # The imported route is applied, so it belongs to the document this
            # later edit starts from — that is what makes it "a row the user is
            # not editing" rather than part of the same write.
            core.apply(domain="providers_models", revision=core.revision)
            provider = providers.snapshot()["providers"][0]
            provider_id = provider["editor_id"]
            slot = next(key for key in provider["key_states"] if key["source"]["kind"] == "relay")
            self.assertEqual(1, len(provider["models"]))
            # The station's catalog no longer names the route that was applied
            # earlier: that row is stale, and it is not the row this edit is
            # about.  What the edit adds is a model the catalog does serve.
            http.model_names = ["model-b"]
            calls_before_edit = len(http.calls)

            core.dispatch(
                {
                    "domain": "providers_models",
                    "type": "model.add",
                    "payload": {
                        "provider_id": provider_id,
                        "model": {
                            "name": "model-b",
                            "upstream_model": "model-b",
                            "enabled": True,
                            "order": 0,
                            "api_key_name": slot["name"],
                            "provider_key_id": slot["id"],
                        },
                    },
                },
                expected_revision=core.revision,
            )
            applied = core.apply(domain="providers_models", revision=core.revision)
            self.assertEqual("applied", applied["status"])
            # The linked key this edit named already carries its credential, so
            # the document answers for it: the Apply reads nothing from the
            # station, and a station that is unreachable cannot fail it.
            self.assertEqual(calls_before_edit, len(http.calls))
            self.assertEqual([], providers.snapshot()["binding_issues"])

    def test_a_linked_route_the_relay_cannot_resolve_names_its_own_cause(self) -> None:
        """A binding the relay cannot resolve is not a bare rollback.

        The linked route's upstream model is absent from the key's catalog, so
        materialization refuses the write before any remote mutation.  Core
        reports that cause (``relay_binding_failed``) instead of the generic
        ``apply_failed`` the strip renders as 更改未生效, and the refused draft
        leaves the key unmaterialized.
        """

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            http = RelayCoordinatorHTTP()
            relay = RelayAccountsDomain(root, http_client=http)
            providers = ProvidersModelsDomain(root / "config.yaml")
            core = CoreStore(domains=[relay, providers])
            core.dispatch(
                {
                    "domain": "relay_accounts",
                    "type": "account.add",
                    "payload": {"type": "newapi", "label": "Relay", "origin": "https://relay.example.test"},
                }
            )
            account_id = relay.snapshot()["accounts"][0]["id"]
            core.accept_relay_login(
                account_id=account_id,
                account_type="newapi",
                label="Relay",
                origin="https://relay.example.test",
                username="person",
                cookie="session=fixture",
            )
            core.refresh_relay_resources(account_id, revision=core.revision)
            account = relay.snapshot()["accounts"][0]
            resource_id = account["resources"][0]["id"]
            core.dispatch(
                {
                    "domain": "providers_models",
                    "type": "provider.add",
                    "payload": {"provider": {"name": "provider-a", "enabled": True, "api_base": "https://relay.example.test/v1", "models": []}},
                },
                expected_revision=core.revision,
            )
            provider_id = providers.snapshot()["providers"][0]["id"]
            core.dispatch(
                {
                    "domain": "providers_models",
                    "type": "model.add",
                    "payload": {
                        "provider_id": provider_id,
                        "model": {"name": "public-chat", "upstream_model": "model-not-in-the-catalog"},
                    },
                },
                expected_revision=core.revision,
            )
            model_id = providers.snapshot()["providers"][0]["models"][0]["id"]
            core.dispatch(
                {
                    "domain": "providers_models",
                    "type": "model.select_relay_resource",
                    "payload": {
                        "provider_id": provider_id,
                        "model_id": model_id,
                        "station_id": account["station_id"],
                        "account_id": account_id,
                        "resource_id": resource_id,
                    },
                },
                expected_revision=core.revision,
            )
            config_path = root / "config.yaml"
            self.assertFalse(config_path.exists())

            with self.assertRaises(CoreError) as raised:
                core.apply(domain="providers_models", revision=core.revision)

            self.assertEqual("relay_binding_failed", raised.exception.code)
            # Nothing was written and the refused draft stays staged for repair.
            self.assertFalse(config_path.exists())
            relay_key = next(
                key for key in providers.snapshot()["providers"][0]["key_states"] if key["source"]["kind"] == "relay"
            )
            self.assertFalse(relay_key["configured"])
            model = providers.snapshot()["providers"][0]["models"][0]
            self.assertEqual("relay_linked", model["catalog_mode"])
            # The pane can mark the row that refused the write: the issue the
            # relay reported names its key and the route on it.
            self.assertEqual(
                [{
                    "code": "catalog_model_missing",
                    "provider_key_id": relay_key["id"],
                    "model_id": model["editor_id"],
                    "provider": providers.snapshot()["providers"][0]["editor_id"],
                }],
                providers.snapshot()["binding_issues"],
            )
            # A resolution that worked clears them again.
            providers.record_binding_issues([])
            self.assertEqual([], providers.snapshot()["binding_issues"])

    def test_an_aged_out_station_session_does_not_read_as_a_dead_linked_key(self) -> None:
        """A linked route still applies after its station session ages out.

        Every part of a relay-bound Apply is authenticated by the same dashboard
        session: the resource refresh, the key materialization.  A sub2api
        session lives about two days, so a window that stayed open past that
        used to end with `refresh_failed`/`resource_key_unavailable` and then
        `relay_binding_failed` — the pane reported the linked key as
        unavailable and the route never applied — while the account's remembered
        password could still mint a session.  Core renews that session and
        retries the read instead.
        """

        class Sub2ApiHTTP:
            def __init__(self) -> None:
                self.expired = False
                self.password_logins: list[tuple[str, str, str, str]] = []
                self.calls: list[tuple[str, str]] = []

            def json(self, origin: str, path: str, *, headers: dict[str, str]) -> object:
                del origin
                self.calls.append(("GET", path))
                if self.expired:
                    # The station rejects the stored dashboard session, exactly
                    # as it does once that session ages out.
                    raise RelaySessionRejectedError()
                if path == "/api/v1/keys?page=1&page_size=100":
                    return {
                        "code": 0,
                        "data": {
                            "items": [
                                {"id": 51, "name": "GroupFixture", "status": "active", "key": "replace-linked-key", "group_id": 51},
                            ]
                        },
                    }
                if path == "/api/v1/channels/available":
                    return {"code": 0, "data": []}
                if path == "/api/v1/user/profile":
                    return {"code": 0, "data": {"balance": 1.0}}
                if path == "/api/v1/groups/available":
                    return {"code": 0, "data": [{"id": 51, "name": "GroupFixture"}]}
                if path == "/api/v1/groups/rates":
                    return {"code": 0, "data": {"51": 0.15}}
                if path == "/v1/models":
                    return {"object": "list", "data": [{"id": "claude-opus-5-5"}]}
                raise AssertionError(f"unexpected GET {path}")

            def post(self, origin: str, path: str, *, headers: dict[str, str], body: object = None) -> object:
                del origin, headers, body
                self.calls.append(("POST", path))
                raise AssertionError(f"unexpected POST {path}")

            def password_login(self, origin: str, account_type: str, username: str, password: str) -> dict[str, str]:
                self.password_logins.append((origin, account_type, username, password))
                self.expired = False
                return {
                    "username": username,
                    "cookie": "",
                    "access_token": "replace-renewed-token",
                    "refresh_token": "replace-renewed-refresh",
                }

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            http = Sub2ApiHTTP()
            relay = RelayAccountsDomain(root, http_client=http)
            providers = ProvidersModelsDomain(root / "config.yaml")
            core = CoreStore(domains=[relay, providers])
            core.dispatch(
                {
                    "domain": "relay_accounts",
                    "type": "account.add",
                    "payload": {"type": "sub2api", "label": "Relay", "origin": "https://relay.example.test", "remember_password": True},
                }
            )
            account = relay.snapshot()["accounts"][0]
            core.accept_relay_login(
                account_id=account["id"],
                account_type="sub2api",
                label="Relay",
                origin="https://relay.example.test",
                username="person@example.test",
                access_token="replace-stale-token",
                password="replace-password",
            )
            core.refresh_relay_resources(account["id"], revision=core.revision)
            resource_id = relay.snapshot()["accounts"][0]["resources"][0]["id"]
            self.assertEqual("sub2api-51", resource_id)
            core.import_relay_resources(account["id"], [resource_id], revision=core.revision)

            # The session ages out while the window is still open.
            http.expired = True
            core.dispatch(
                {
                    "domain": "providers_models",
                    "type": "model.add",
                    "payload": {
                        "provider_id": "relay-" + relay.snapshot()["accounts"][0]["station_id"],
                        "model": {"model_name": "claude-opus-5-5", "litellm_model": "anthropic/claude-opus-5-5"},
                    },
                },
                expected_revision=core.revision,
            )
            provider = providers.snapshot()["providers"][0]
            model = next(item for item in provider["models"] if item["model_name"] == "claude-opus-5-5")
            core.dispatch(
                {
                    "domain": "providers_models",
                    "type": "model.select_relay_resource",
                    "payload": {
                        "provider_id": provider["id"],
                        "model_id": model["id"],
                        "station_id": relay.snapshot()["accounts"][0]["station_id"],
                        "account_id": account["id"],
                        "resource_id": resource_id,
                    },
                },
                expected_revision=core.revision,
            )

            applied = core.apply(domain="providers_models", revision=core.revision)

            self.assertEqual("applied", applied["status"])
            self.assertEqual([], providers.snapshot()["binding_issues"])
            self.assertEqual(
                [("https://relay.example.test", "sub2api", "person@example.test", "replace-password")],
                http.password_logins,
            )
            # The renewed session is what wrote the route, and the linked key
            # carries its materialized credential.
            written = (root / "config.yaml").read_text(encoding="utf-8")
            self.assertIn("claude-opus-5-5", written)
            self.assertIn("replace-linked-key", written)
            self.assertEqual("signed_in", relay.snapshot()["accounts"][0]["login_status"])

    def test_fetch_models_uses_the_same_dynamic_relay_key_without_exposing_it(self) -> None:
        class ModelListResponse:
            status = 200

            def __enter__(self) -> "ModelListResponse":
                return self

            def __exit__(self, *_: object) -> None:
                return None

            def getcode(self) -> int:
                return self.status

            def read(self, _: int) -> bytes:
                return b'{"data":[{"id":"model-a"},{"id":"model-b"}]}'

        class ModelListOpener:
            def __init__(self) -> None:
                self.requests: list[Any] = []

            def open(self, request: Any, *, timeout: float) -> ModelListResponse:
                self.requests.append(request)
                if timeout != 5.0:
                    raise AssertionError(f"unexpected timeout {timeout}")
                return ModelListResponse()

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            core, relay, providers, _http, account_id, resource_id = self._linked_core(root)
            account = relay.snapshot()["accounts"][0]
            core.dispatch(
                {
                    "domain": "providers_models",
                    "type": "provider.add",
                    "payload": {
                        "provider": {
                            "name": "provider-a",
                            "enabled": True,
                            "api_base": "https://relay.example.test/v1",
                            "models": [],
                        }
                    },
                },
                expected_revision=core.revision,
            )
            provider_id = providers.snapshot()["providers"][0]["id"]
            opener = ModelListOpener()
            with patch(
                "young_router.core.domains.providers_models.isolated_http_opener",
                return_value=opener,
            ):
                fetched = core.dispatch(
                    {
                        "domain": "providers_models",
                        "type": "provider.fetch_relay_resource_models",
                        "payload": {
                            "provider_id": provider_id,
                            "station_id": account["station_id"],
                            "account_id": account_id,
                            "resource_id": resource_id,
                        },
                    },
                    expected_revision=core.revision,
                )

            summary = core.snapshot()["action_summaries"]["providers_models"]["operation_summary"]
            self.assertEqual("fetch_models", summary["operation"])
            self.assertEqual(["model-a", "model-b"], summary["models"])
            self.assertTrue(summary["slot_id"].startswith("provider-slot-"))
            self.assertEqual(1, len(opener.requests))
            self.assertEqual("https://relay.example.test/v1/models", opener.requests[0].full_url)
            self.assertTrue(opener.requests[0].get_header("Authorization").startswith("Bearer sk-"))
            provider = providers.snapshot()["providers"][0]
            relay_key = next(key for key in provider["key_states"] if key["source"]["kind"] == "relay")
            self.assertEqual(summary["slot_id"], relay_key["id"])
            self.assertFalse(relay_key["configured"])
            self.assertNotIn("replace-secret", json.dumps(fetched))
            self.assertNotIn("replace-secret", json.dumps(core.snapshot()))

    def test_a_fetched_relay_key_survives_a_credential_a_custom_key_shares(self) -> None:
        """The live incident: a station key the user also pasted by hand.

        Fetching models for a relay resource stages that resource's key slot and
        resolves its station credential.  When the same credential already sits
        on a hand-made custom key, reading the applied document back used to drop
        the linked slot as a "duplicate value" — the pane's 获取模型 picker then
        fell back to the provider's first key, and the models the user picked
        from the chooser were filed against *that* slot's credential.  One name is
        one key; one value is not.
        """

        class ModelListResponse:
            status = 200

            def __enter__(self) -> "ModelListResponse":
                return self

            def __exit__(self, *_: object) -> None:
                return None

            def getcode(self) -> int:
                return self.status

            def read(self, _: int) -> bytes:
                return b'{"data":[{"id":"claude-opus-5-5"},{"id":"claude-fable-5"}]}'

        class ModelListOpener:
            def open(self, request: Any, *, timeout: float) -> ModelListResponse:
                del request, timeout
                return ModelListResponse()

        class SharedCredentialHTTP(RelayCoordinatorHTTP):
            """One station key answers the gateway catalog like the fetch does."""

            def json(self, origin: str, path: str, *, headers: dict[str, str]) -> object:
                if path == "/v1/models":
                    return {"data": [{"id": "claude-opus-5-5"}, {"id": "claude-fable-5"}]}
                return super().json(origin, path, headers=headers)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            http = SharedCredentialHTTP()
            relay = RelayAccountsDomain(root, http_client=http)
            providers = ProvidersModelsDomain(root / "config.yaml")
            core = CoreStore(domains=[relay, providers])
            core.dispatch(
                {
                    "domain": "relay_accounts",
                    "type": "account.add",
                    "payload": {
                        "type": "newapi",
                        "label": "Relay",
                        "origin": "https://relay.example.test",
                    },
                }
            )
            account_id = relay.snapshot()["accounts"][0]["id"]
            core.accept_relay_login(
                account_id=account_id,
                account_type="newapi",
                label="Relay",
                origin="https://relay.example.test",
                username="person",
                cookie="session=fixture",
            )
            core.refresh_relay_resources(account_id, revision=core.revision)
            resource_id = relay.snapshot()["accounts"][0]["resources"][0]["id"]

            # The station key the user also pasted by hand: the fixture hands
            # this resource the credential `sk-replace-materialized-key`, the
            # same value the relay materializes onto the linked slot.  A
            # credential only arrives through the native secret path, never as
            # a payload.
            core.dispatch(
                {
                    "domain": "providers_models",
                    "type": "provider.add",
                    "payload": {
                        "provider": {
                            "name": "provider-a",
                            "enabled": True,
                            "api_base": "https://relay.example.test/v1",
                            "models": [],
                        }
                    },
                },
                expected_revision=core.revision,
            )
            provider_id = providers.snapshot()["providers"][0]["id"]
            providers.dispatch("provider.key_add", {"provider_id": provider_id, "name": "hand-made"})
            providers.stage_secret("api_key", f"{provider_id}\x1fhand-made", "sk-replace-materialized-key")
            self.assertTrue(providers.snapshot()["providers"][0]["key_states"][0]["configured"])

            with patch(
                "young_router.core.domains.providers_models.isolated_http_opener",
                return_value=ModelListOpener(),
            ):
                core.dispatch(
                    {
                        "domain": "providers_models",
                        "type": "provider.fetch_relay_resource_models",
                        "payload": {
                            "provider_id": provider_id,
                            "station_id": relay.snapshot()["accounts"][0]["station_id"],
                            "account_id": account_id,
                            "resource_id": resource_id,
                        },
                    },
                    expected_revision=core.revision,
                )
            summary = core.snapshot()["action_summaries"]["providers_models"]["operation_summary"]
            self.assertEqual(["claude-opus-5-5", "claude-fable-5"], summary["models"])

            applied = core.apply(domains=["relay_accounts", "providers_models"], revision=core.revision)
            self.assertEqual("applied", applied["status"])
            # The staged slot is still the key it was: the credential it resolved
            # is shared with "hand-made", and sharing is not duplication.
            staged = next(
                key
                for key in providers.snapshot()["providers"][0]["key_states"]
                if key["id"] == summary["slot_id"]
            )
            self.assertTrue(staged["configured"])
            self.assertEqual("relay", staged["source"]["kind"])

            core.dispatch(
                {
                    "domain": "providers_models",
                    "type": "model.add_many",
                    "payload": {
                        "provider_id": provider_id,
                        "models": [
                            {
                                "name": "claude-opus-5-5",
                                "upstream_model": "claude-opus-5-5",
                                "api_key_name": summary["api_key_name"],
                                "provider_key_id": summary["slot_id"],
                                "enabled": True,
                                "order": 0,
                            }
                        ],
                    },
                },
                expected_revision=core.revision,
            )
            applied = core.apply(domains=["relay_accounts", "providers_models"], revision=core.revision)
            self.assertEqual("applied", applied["status"])

            saved = providers.export(include_sensitive=True)["providers"][0]
            self.assertEqual(
                ["hand-made", summary["api_key_name"]],
                [key["name"] for key in saved["api_keys"]],
            )
            linked = next(model for model in saved["models"] if model["model_name"] == "claude-opus-5-5")
            self.assertEqual(summary["slot_id"], linked["provider_key_id"])
            self.assertEqual(summary["api_key_name"], linked["api_key_name"])
            # The route answers with the linked slot's credential, never the
            # hand-made key that happens to hold the same value.
            written = (root / "config.yaml").read_text(encoding="utf-8")
            self.assertIn("claude-opus-5-5", written)
            self.assertNotIn("replace-secret", json.dumps(core.snapshot()))

    def test_fetch_models_reads_relay_key_after_core_restart(self) -> None:
        """A restarted Core has no in-memory session secrets. Fetching relay
        models must fall back to the persisted session, the same behavior as
        the relay resource refresh path."""

        class RestartHTTP(RelayCoordinatorHTTP):
            def __init__(self) -> None:
                super().__init__()
                self.post_calls: list[tuple[str, str]] = []

            def post(
                self,
                origin: str,
                path: str,
                *,
                headers: dict[str, str],
                body: dict[str, object] | None = None,
            ) -> object:
                self.post_calls.append((origin, path))
                return super().post(origin, path, headers=headers, body=body)

        class ModelListResponse:
            status = 200

            def __enter__(self) -> "ModelListResponse":
                return self

            def __exit__(self, *_: object) -> None:
                return None

            def getcode(self) -> int:
                return self.status

            def read(self, _: int) -> bytes:
                return b'{"data":[{"id":"model-a"},{"id":"model-b"}]}'

        class ModelListOpener:
            def __init__(self) -> None:
                self.requests: list[Any] = []

            def open(self, request: Any, *, timeout: float) -> ModelListResponse:
                self.requests.append(request)
                if timeout != 5.0:
                    raise AssertionError(f"unexpected timeout {timeout}")
                return ModelListResponse()

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            http = RestartHTTP()
            relay = RelayAccountsDomain(root, http_client=http)
            providers = ProvidersModelsDomain(root / "config.yaml")
            core = CoreStore(domains=[relay, providers])
            core.dispatch(
                {
                    "domain": "relay_accounts",
                    "type": "account.add",
                    "payload": {
                        "type": "newapi",
                        "label": "Relay",
                        "origin": "https://relay.example.test",
                        "remember_password": True,
                    },
                }
            )
            account_id = relay.snapshot()["accounts"][0]["id"]
            core.accept_relay_login(
                account_id=account_id,
                account_type="newapi",
                label="Relay",
                origin="https://relay.example.test",
                username="person",
                cookie="session=fixture",
            )
            core.refresh_relay_resources(account_id, revision=core.revision)
            # Persist the account as if a completed Apply had committed the
            # staged login. A Core restart only sees this durable state.
            relay._persist(force=True)
            # Simulate a Core restart: fresh domain instances share only the
            # persisted files. The new relay domain has no in-memory session
            # secrets and no cached resource keys.
            restarted_relay = RelayAccountsDomain(root, http_client=http)
            restarted_providers = ProvidersModelsDomain(root / "config.yaml")
            restarted = CoreStore(domains=[restarted_relay, restarted_providers])
            self.assertEqual({}, restarted_relay._session_secrets)
            account = restarted_relay.snapshot()["accounts"][0]
            resource_id = account["resources"][0]["id"]
            restarted.dispatch(
                {
                    "domain": "providers_models",
                    "type": "provider.add",
                    "payload": {
                        "provider": {
                            "name": "provider-a",
                            "enabled": True,
                            "api_base": "https://relay.example.test/v1",
                            "models": [],
                        }
                    },
                },
                expected_revision=restarted.revision,
            )
            http.post_calls.clear()
            provider_id = restarted_providers.snapshot()["providers"][0]["id"]
            opener = ModelListOpener()
            with patch(
                "young_router.core.domains.providers_models.isolated_http_opener",
                return_value=opener,
            ):
                restarted.dispatch(
                    {
                        "domain": "providers_models",
                        "type": "provider.fetch_relay_resource_models",
                        "payload": {
                            "provider_id": provider_id,
                            "station_id": account["station_id"],
                            "account_id": account_id,
                            "resource_id": resource_id,
                        },
                    },
                    expected_revision=restarted.revision,
                )

            summary = restarted.snapshot()["action_summaries"]["providers_models"]["operation_summary"]
            self.assertEqual("fetch_models", summary["operation"])
            self.assertEqual(["model-a", "model-b"], summary["models"])
            self.assertTrue(summary["available"])
            self.assertEqual(1, len(opener.requests))
            self.assertTrue(opener.requests[0].get_header("Authorization").startswith("Bearer sk-"))
            self.assertEqual([("https://relay.example.test", "/api/token/7/key")], http.post_calls)
            self.assertNotEqual({}, restarted_relay._session_secrets)

    def test_a_logged_out_station_still_lists_models_from_the_slots_key(self) -> None:
        """A linked key's own value is not the station's to withhold.

        The pane's 获取模型 resolved the key by asking the station for it, so an
        account whose dashboard session had expired answered
        ``resource_key_unavailable`` — reported as 「无法解析该 API 密钥」 — even
        though the applied document already persists that exact credential on
        the slot.  Reading the station is what a *link* needs, not what an
        already-linked key needs: the slot resolves it, exactly as an Apply
        does, and the station is still read for a source no slot covers.
        """

        class ModelListResponse:
            status = 200

            def __enter__(self) -> "ModelListResponse":
                return self

            def __exit__(self, *_: object) -> None:
                return None

            def getcode(self) -> int:
                return self.status

            def read(self, _: int) -> bytes:
                return b'{"data":[{"id":"model-a"},{"id":"model-b"}]}'

        class ModelListOpener:
            def __init__(self) -> None:
                self.requests: list[Any] = []

            def open(self, request: Any, *, timeout: float) -> ModelListResponse:
                del timeout
                self.requests.append(request)
                return ModelListResponse()

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            core, relay, providers, http, account_id, resource_id = self._linked_core(root)
            account = relay.snapshot()["accounts"][0]
            # The commit every linked key gets: the Apply resolves the station
            # credential and writes it onto the slot, so the document — not the
            # station — is what holds the key from here on.
            applied = core.apply(domains=["relay_accounts", "providers_models"], revision=core.revision)
            self.assertEqual("applied", applied["status"])
            persisted = providers.relay_slot_credentials()
            self.assertIn((account_id, resource_id), persisted)

            # The station is now unreachable for keys: the dashboard session
            # expired and this Core holds no in-process key cache at all.
            relay.set_login_status(account_id, "expired")
            relay._resource_secret_cache.clear()
            self.assertEqual({}, relay._resource_secret_cache)
            http.calls.clear()

            provider_id = providers.snapshot()["providers"][0]["id"]
            opener = ModelListOpener()
            with patch(
                "young_router.core.domains.providers_models.isolated_http_opener",
                return_value=opener,
            ):
                fetched = core.dispatch(
                    {
                        "domain": "providers_models",
                        "type": "provider.fetch_relay_resource_models",
                        "payload": {
                            "provider_id": provider_id,
                            "station_id": account["station_id"],
                            "account_id": account_id,
                            "resource_id": resource_id,
                        },
                    },
                    expected_revision=core.revision,
                )

            summary = fetched["action_summary"]
            self.assertEqual("fetch_models", summary["operation"])
            self.assertEqual(["model-a", "model-b"], summary["models"])
            # The slot's own persisted credential is what called the gateway.
            self.assertEqual(1, len(opener.requests))
            self.assertEqual(
                f"Bearer {persisted[(account_id, resource_id)]}",
                opener.requests[0].get_header("Authorization"),
            )
            # No secret crossed the response or the snapshot.
            self.assertNotIn("replace-secret", json.dumps(fetched))
            self.assertNotIn("replace-secret", json.dumps(core.snapshot()))

    def test_linked_import_materializes_only_during_coordinated_apply(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            core, relay, providers, http, _account_id, _resource_id = self._linked_core(root)
            provider_state = providers.snapshot()["providers"][0]
            model_state = provider_state["models"][0]
            core.dispatch(
                {
                    "domain": "providers_models",
                    "type": "model.patch",
                    "payload": {
                        "provider_id": provider_state["id"],
                        "model_id": model_state["id"],
                        "changes": {"order_mode": "relay_multiplier"},
                    },
                },
                expected_revision=core.revision,
            )
            private_before = providers.export(include_sensitive=True)
            self.assertEqual("", private_before["providers"][0]["api_key"])
            self.assertNotIn(("DELETE", "/api/token/7"), http.calls)

            result = core.apply(
                domains=["relay_accounts", "providers_models"],
                revision=core.revision,
            )

            self.assertEqual("applied", result["status"])
            self.assertTrue(result["applied"])
            self.assertEqual(0, result["pending_operations"])
            self.assertTrue((root / "config.yaml").exists())
            self.assertTrue(relay.storage_path.exists())
            private_after = providers.export(include_sensitive=True)
            self.assertEqual("sk-replace-materialized-key", private_after["providers"][0]["api_key"])
            model = private_after["providers"][0]["models"][0]
            self.assertEqual("relay_linked", model["catalog_mode"])
            self.assertEqual(1.25, model["effective_order"])
            self.assertNotIn("replace-materialized-key", json.dumps(core.snapshot()))

    def test_remote_key_delete_applies_dependency_policy_before_remote_delete(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            core, _relay, providers, http, account_id, resource_id = self._linked_core(root)
            before = providers.dependency_summary()
            self.assertEqual(1, before["model_count"])

            deleted = core.dispatch(
                {
                    "domain": "relay_accounts",
                    "type": "api_key.delete",
                    "payload": {
                        "account_id": account_id,
                        "resource_id": resource_id,
                        "dependency_policy": "delete_models",
                    },
                },
                expected_revision=core.revision,
            )
            self.assertEqual(core.revision, deleted["revision"])
            self.assertEqual(0, providers.dependency_summary()["model_count"])
            self.assertNotIn(("DELETE", "/api/token/7"), http.calls)

            applied = core.apply(
                domains=["relay_accounts", "providers_models"],
                revision=core.revision,
            )
            self.assertEqual("applied", applied["status"])
            self.assertIn(("DELETE", "/api/token/7"), http.calls)

    def test_a_failed_remote_delete_does_not_make_the_written_model_a_failure(self) -> None:
        """The document is live; only the relay's remote cleanup failed.

        A delete this Apply carried is sent after the local write and the
        reload, so a station that refuses it leaves the model serving exactly as
        the edit asked.  Reporting the whole Apply as failed there made a ＋
        that had landed read as 更改未生效; the truthful answer is the partial
        one, which names the key that did not go away and keeps it journaled.
        """

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            core, _relay, providers, _http, account_id, resource_id = self._linked_core(root)
            core.dispatch(
                {
                    "domain": "relay_accounts",
                    "type": "api_key.delete",
                    "payload": {
                        "account_id": account_id,
                        "resource_id": resource_id,
                        "dependency_policy": "delete_models",
                    },
                },
                expected_revision=core.revision,
            )

            def refuse_destructive(self, prepared=None, *, phase=""):
                if phase == "destructive":
                    raise RelayAccountsError("Relay is unavailable")

            with patch.object(RelayAccountsDomain, "execute_pending_operations", refuse_destructive):
                result = core.apply(
                    domains=["relay_accounts", "providers_models"],
                    revision=core.revision,
                )

            # The local write happened and the model is not described as a
            # failure; the relay's delete is what is still owed.
            self.assertFalse(result["applied"])
            self.assertEqual("partial", result["status"])
            self.assertGreater(result["pending_operations"], 0)
            self.assertTrue((root / "config.yaml").exists())
            # Dirty still names the owed work, but the draft is no longer a
            # person's unapplied edit: the pane's debounced Apply must not read
            # its own partial result as a new edit and retry it forever.
            draft = core.snapshot()["drafts"]["relay_accounts"]
            self.assertTrue(draft["dirty"])
            self.assertFalse(draft["edited"])

    def test_a_pending_backlog_is_not_a_new_edit(self) -> None:
        """A partial Apply leaves work, not an edit for the debounce to repeat.

        Every partial result advances the revision while the relay draft stays
        dirty.  The Providers & Models debounce keys its Apply on what is
        staged, so a dirty-only backlog re-armed it on each pass: the window
        wrote `config.yaml`, restarted the proxy and then met its own rewrite
        as 磁盘上的设置已变化.  The draft has to keep saying "dirty" -- the work
        is still owed -- while saying it is no longer a new edit.
        """

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            core, _relay, _providers, _http, account_id, resource_id = self._linked_core(root)
            core.dispatch(
                {
                    "domain": "relay_accounts",
                    "type": "api_key.delete",
                    "payload": {
                        "account_id": account_id,
                        "resource_id": resource_id,
                        "dependency_policy": "delete_models",
                    },
                },
                expected_revision=core.revision,
            )
            self.assertTrue(core.commit_plan(["relay_accounts"])["drafts"]["relay_accounts"]["edited"])

            def refuse_destructive(self, prepared=None, *, phase=""):
                if phase == "destructive":
                    raise RelayAccountsError("Relay is unavailable")

            with patch.object(RelayAccountsDomain, "execute_pending_operations", refuse_destructive):
                result = core.apply(domains=["relay_accounts", "providers_models"], revision=core.revision)
            self.assertEqual("partial", result["status"])
            backlog = core.snapshot()["drafts"]["relay_accounts"]
            self.assertTrue(backlog["dirty"])
            self.assertFalse(backlog["edited"])

            # The next person's edit is still an edit on the same draft.
            core.dispatch({
                "domain": "relay_accounts",
                "type": "account.add",
                "payload": {"type": "newapi", "label": "Second", "origin": "https://relay-two.example.test"},
            })
            edited = core.snapshot()["drafts"]["relay_accounts"]
            self.assertTrue(edited["dirty"])
            self.assertTrue(edited["edited"])

    def test_response_loss_is_reconciled_without_replaying_the_remote_update(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            core, _relay, _providers, http, account_id, resource_id = self._linked_core(root)
            http.lose_next_update_response = True

            core.dispatch(
                {
                    "domain": "relay_accounts",
                    "type": "api_key.update",
                    "payload": {
                        "account_id": account_id,
                        "resource_id": resource_id,
                        "name": "Renamed",
                    },
                },
                expected_revision=core.revision,
            )
            result = core.apply(
                domains=["relay_accounts", "providers_models"],
                revision=core.revision,
            )

            self.assertTrue(result["applied"])
            self.assertEqual("applied", result["status"])
            self.assertEqual(0, result["pending_operations"])
            self.assertEqual(1, http.calls.count(("PUT", "/api/token/")))

    def test_a_route_toggled_off_and_on_inside_one_batch_still_gets_its_number(self) -> None:
        """The pane's own two clicks must not leave the row unwritable.

        The reported failure: a linked route followed its group's multiplier
        (the pane showed ×1.25 and the switch checked), the user turned the
        switch off and on again inside one edit batch, and the Apply answered
        校验未通过 with 该路由所选中转分组没有可用的倍率 — for a group whose number
        the station states.

        Two clicks end where they started, so the *binding* projection the
        Apply diffs is unchanged while the row's order was cleared by the
        off-on pair.  The Apply therefore read "nothing relay-bound changed",
        took the local path, never resolved the key, and the strict validator
        refused the document for the number it would have written.  The row's
        own order is relay work too, and the Apply has to say so.
        """

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            core, _relay, providers, _http, _account_id, _resource_id = self._linked_core(root)
            provider_state = providers.snapshot()["providers"][0]
            model_state = provider_state["models"][0]
            patch = {
                "domain": "providers_models",
                "type": "model.patch",
                "payload": {
                    "provider_id": provider_state["id"],
                    "model_id": model_state["id"],
                },
            }
            core.dispatch(
                {**patch, "payload": {**patch["payload"], "changes": {"order_mode": "relay_multiplier", "manual_order": 0}}},
                expected_revision=core.revision,
            )
            landed = core.apply(domains=["relay_accounts", "providers_models"], revision=core.revision)
            self.assertEqual("applied", landed["status"])
            self.assertEqual(1.25, providers.snapshot()["providers"][0]["models"][0]["effective_order"])

            # Off, then on again — one edit batch, so the pane's debounced Apply
            # sees a row whose binding equals the applied one.
            core.dispatch(
                {**patch, "payload": {**patch["payload"], "changes": {"order_mode": "manual", "manual_order": 0, "order": 0}}},
                expected_revision=core.revision,
            )
            core.dispatch(
                {**patch, "payload": {**patch["payload"], "changes": {"order_mode": "relay_multiplier", "manual_order": 0}}},
                expected_revision=core.revision,
            )
            row = providers.snapshot()["providers"][0]["models"][0]
            self.assertEqual("relay_multiplier", row["order_mode"])
            self.assertIsNone(row["effective_order"])
            # The domain names the row's key as waiting on the station's number;
            # that answer is what keeps the Apply on the relay path.
            self.assertEqual(
                [row["provider_key_id"]],
                [target["provider_key_id"] for target in providers.relay_resolution_targets()],
            )

            applied = core.apply(domain="providers_models", revision=core.revision)
            self.assertEqual("applied", applied["status"])
            written = (root / "config.yaml").read_text(encoding="utf-8")
            self.assertIn("x-young-router-order-mode: relay_multiplier", written)
            self.assertIn("order: 1.25", written)

    def test_a_linked_key_edit_is_not_gated_by_the_relays_own_backlog(self) -> None:
        """Using a linked key is not the same as doing the relay's work.

        A model edit that binds relay material pulls the relay domain in as a
        *dependency*: the edit needs its key resolved and nothing more.  A
        station whose own unfinished operations keep the relay domain unready
        (a pending key create, a session that needs a sign-in) must therefore
        not refuse that edit — the user's model has nothing to do with the
        backlog, and adding one must not read as 中转站还有待处理的操作.
        """

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            core, relay, providers, _http, account_id, resource_id = self._linked_core(root)
            provider_id = providers.snapshot()["providers"][0]["id"]
            # `model-a` is what the fixture's own key catalog serves.
            core.dispatch(
                {
                    "domain": "providers_models",
                    "type": "model.add",
                    "payload": {
                        "provider_id": provider_id,
                        "model": {"model_name": "model-a", "litellm_model": "openai/model-a"},
                    },
                },
                expected_revision=core.revision,
            )
            model = next(
                item
                for item in providers.snapshot()["providers"][0]["models"]
                if item["model_name"] == "model-a"
            )
            core.dispatch(
                {
                    "domain": "providers_models",
                    "type": "model.select_relay_resource",
                    "payload": {
                        "provider_id": provider_id,
                        "model_id": model["id"],
                        "station_id": relay.snapshot()["accounts"][0]["station_id"],
                        "account_id": account_id,
                        "resource_id": resource_id,
                    },
                },
                expected_revision=core.revision,
            )

            # The relay cannot finish its own work; that backlog is not this
            # edit's business, and the edit still binds relay material.
            with patch.object(
                RelayAccountsDomain, "prepare_apply", return_value={"ready": False, "issues": []}
            ):
                result = core.apply(domain="providers_models", revision=core.revision)

            self.assertTrue(result["applied"])
            self.assertEqual("applied", result["status"])
            self.assertEqual(0, result["pending_operations"])
            # The relay domain took part — it resolved the key this edit binds —
            # but it committed no journal work of its own.
            self.assertIn("relay_accounts", result["domains"])
            written = (root / "config.yaml").read_text(encoding="utf-8")
            self.assertIn("model-a", written)
            # The linked key carries its materialized credential, so the edit
            # really landed instead of being refused.
            self.assertIn("replace-materialized-key", written)

    def test_a_linked_route_following_the_multiplier_resolves_it_on_its_own(self) -> None:
        """Following the multiplier is an edit Core can finish by itself.

        The order a linked route takes in the multiplier mode is the station
        group's own number, so asking for it is relay *dependency* work — the
        same thing a new model on that key already carries.  Without that
        dependency the draft reached the local validator with no multiplier
        materialized, and the pane reported the edit as 校验未通过，更改未生效。
        while the station's number was already in hand.
        """

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            core, _relay, providers, _http, _account_id, _resource_id = self._linked_core(root)

            # The relay cannot finish its own work here; the multiplier this
            # edit needs is not that work.  The first Apply lands the linked key
            # and its route — the state the user edits from — so the edit below
            # is measured against an applied baseline, exactly as the pane's
            # second edit is.
            with patch.object(
                RelayAccountsDomain, "prepare_apply", return_value={"ready": False, "issues": []}
            ):
                landed = core.apply(domain="providers_models", revision=core.revision)
                self.assertEqual("applied", landed["status"])
                provider_state = providers.snapshot()["providers"][0]
                model_state = provider_state["models"][0]
                self.assertEqual("manual", model_state["order_mode"])
                core.dispatch(
                    {
                        "domain": "providers_models",
                        "type": "model.patch",
                        "payload": {
                            "provider_id": provider_state["id"],
                            "model_id": model_state["id"],
                            "changes": {"order_mode": "relay_multiplier", "manual_order": 0},
                        },
                    },
                    expected_revision=core.revision,
                )
                result = core.apply(domain="providers_models", revision=core.revision)

            self.assertTrue(result["applied"])
            self.assertEqual("applied", result["status"])
            self.assertEqual(0, result["pending_operations"])
            self.assertIn("relay_accounts", result["domains"])
            written = (root / "config.yaml").read_text(encoding="utf-8")
            self.assertIn("x-young-router-order-mode: relay_multiplier", written)
            # The fixture's own group reports a 1.25 ratio; that is the order
            # the route follows.
            self.assertIn("order: 1.25", written)

    def test_a_route_waiting_on_its_number_joins_the_resolution_without_moving(self) -> None:
        """The dependency list is not only what the edit changed.

        ``_relay_dependency_sources`` used to answer from the binding projection
        alone, so a route whose order was cleared while its key and mode stayed
        put — two clicks of 跟随倍率 inside one batch — was not resolved by the
        Apply that had to write it.  The domain names those keys separately, and
        they have to join the list here, or the strict validator refuses the
        document for a number the station states.
        """

        def source(resource_id: str) -> dict[str, str]:
            return {
                "station_id": "station-a",
                "account_id": "account-a",
                "resource_id": resource_id,
            }

        rows = [
            {
                "provider_id": "provider-a",
                "provider_key_id": "slot-a",
                "api_key_name": "key-a",
                "source": source("resource-a"),
            },
            {
                "provider_id": "provider-a",
                "provider_key_id": "slot-b",
                "api_key_name": "key-b",
                "source": source("resource-b"),
            },
        ]
        # Every slot already carries the credential this document persisted, so
        # nothing has to ask the station on its own account.
        held = {("account-a", "resource-a"): "sk-a", ("account-a", "resource-b"): "sk-b"}
        unchanged = {
            "providers": [
                {
                    "name": "provider-a",
                    "api_keys": [
                        {
                            "id": "slot-b",
                            "name": "key-b",
                            "value": "sk-b",
                            "source": {"kind": "relay", **source("resource-b")},
                        }
                    ],
                    "models": [
                        {
                            "model_name": "route-b",
                            "provider_key_id": "slot-b",
                            "api_key_name": "key-b",
                            "order_mode": "relay_multiplier",
                        }
                    ],
                }
            ]
        }

        # Unchanged binding: only the row's own missing number needs the relay.
        self.assertEqual(
            [],
            _relay_dependency_sources(
                rows,
                held,
                dependency_baseline=unchanged,
                dependency_draft=unchanged,
            ),
        )
        self.assertEqual(
            [source("resource-b")],
            _relay_dependency_sources(
                rows,
                held,
                dependency_baseline=unchanged,
                dependency_draft=unchanged,
                awaiting_number=[
                    {
                        "provider": "provider-a",
                        "provider_key_id": "slot-b",
                        "api_key_name": "key-b",
                    }
                ],
            ),
        )


class LocalEditBesideARelayBacklogTests(unittest.TestCase):
    """A local provider/model edit must not inherit the relay's backlog.

    The coordination exists for a draft that actually binds relay material.
    Dragging every providers_models edit into the relay transaction made an
    ordinary ＋ (a new model on an independent provider) report the relay's own
    pending key work as a validation failure of that edit.
    """

    def test_projection_ignores_a_local_only_edit_and_keeps_relay_bindings(self) -> None:
        before = {
            "providers": [
                {
                    "name": "independent",
                    "api_keys": [{"name": "primary", "value": "secret", "source": {"kind": "independent"}}],
                    "models": [{"model_name": "one", "api_key_name": "primary"}],
                },
                {
                    "name": "relay",
                    "api_keys": [
                        {
                            "id": "slot-1",
                            "name": "station-key",
                            "value": "",
                            "source": {
                                "kind": "relay",
                                "station_id": "station-1",
                                "account_id": "account-1",
                                "resource_id": "resource-1",
                            },
                        }
                    ],
                    "models": [{"model_name": "linked", "api_key_name": "station-key", "provider_key_id": "slot-1"}],
                },
            ]
        }
        local_edit = copy.deepcopy(before)
        local_edit["providers"][0]["models"].append({"model_name": "新建模型", "api_key_name": ""})
        local_edit["providers"][0]["name"] = "renamed"
        self.assertEqual(
            _relay_binding_projection(before),
            _relay_binding_projection(local_edit),
        )

        relay_key_edit = copy.deepcopy(before)
        relay_key_edit["providers"][1]["api_keys"][0]["source"]["resource_id"] = "resource-2"
        self.assertNotEqual(
            _relay_binding_projection(before),
            _relay_binding_projection(relay_key_edit),
        )

        bound_model = copy.deepcopy(before)
        bound_model["providers"][1]["models"].append(
            {"model_name": "another", "api_key_name": "station-key", "provider_key_id": "slot-1"}
        )
        self.assertNotEqual(
            _relay_binding_projection(before),
            _relay_binding_projection(bound_model),
        )

        # An order the user typed on a linked route is local: the dumper writes
        # it as it stands, so that edit keeps the relay out of its way.
        manual_order_edit = copy.deepcopy(before)
        manual_order_edit["providers"][1]["models"][0]["order_mode"] = "manual"
        manual_order_edit["providers"][1]["models"][0]["order"] = 7
        self.assertEqual(
            _relay_binding_projection(before),
            _relay_binding_projection(manual_order_edit),
        )

        # Following the multiplier is the station group's own number, so the
        # same route asking for it has relay work to do after all.
        follow_multiplier = copy.deepcopy(manual_order_edit)
        follow_multiplier["providers"][1]["models"][0]["order_mode"] = "relay_multiplier"
        self.assertNotEqual(
            _relay_binding_projection(before),
            _relay_binding_projection(follow_multiplier),
        )

        # A stale name is not a binding: a route whose slot is an independent key
        # is local work even when its key name reads like the relay key's, or a
        # renamed key would drag the relay's backlog into an unrelated edit.
        stale_name = copy.deepcopy(before)
        stale_name["providers"][0]["models"].append(
            {"model_name": "local", "api_key_name": "station-key", "provider_key_id": "slot-local"}
        )
        stale_name["providers"][0]["api_keys"].append(
            {"id": "slot-local", "name": "station-key", "value": "secret", "source": {"kind": "independent"}}
        )
        self.assertEqual(
            _relay_binding_projection(before),
            _relay_binding_projection(stale_name),
        )

    def test_a_local_model_edit_applies_while_the_relay_is_not_ready(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            http = RelayCoordinatorHTTP()
            relay = RelayAccountsDomain(root, http_client=http)
            providers = ProvidersModelsDomain(root / "config.yaml")
            core = CoreStore(domains=[relay, providers])
            core.dispatch(
                {
                    "domain": "providers_models",
                    "type": "provider.add",
                    "payload": {
                        "provider": {
                            "name": "independent",
                            "enabled": True,
                            "api_base": "https://api.example.test/v1",
                        }
                    },
                },
                expected_revision=core.revision,
            )
            # The relay cannot finish its own work here; that backlog is not
            # this edit's business.
            with patch.object(RelayAccountsDomain, "prepare_apply", return_value={"ready": False, "issues": []}):
                core.dispatch(
                    {
                        "domain": "providers_models",
                        "type": "model.add",
                        "payload": {
                            "provider_id": "independent",
                            "model": {"name": "新建模型", "upstream_model": "新建模型", "enabled": False, "order": 0},
                        },
                    },
                    expected_revision=core.revision,
                )
                result = core.apply(domains=["providers_models"], revision=core.revision)

            self.assertTrue(result["applied"])
            self.assertEqual("applied", result["status"])
            self.assertEqual(["providers_models"], result["domains"])

    def test_a_provider_edit_leaves_the_relays_backlog_to_the_relay(self) -> None:
        """A provider write is not the relay's journal run.

        The pane applies every dirty section at once, so an edit arrives beside
        a relay draft that is dirty from an earlier attempt.  That backlog — a
        pending key create, a session that needs a sign-in — used to refuse the
        provider write outright, which is how "add a model" came back as
        中转站还有待处理的操作.  It is not a fact about the document being
        written: the keys the document materializes are the ones this Core
        already holds, and the journal stays exactly where it is, retryable
        from the relay's own surface.
        """

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            core, relay, providers, _http, account_id, resource_id = RelayApplyCoordinatorIntegrationTests()._linked_core(root)
            self.assertTrue(providers.dependency_summary()["provider_key_count"] > 0)
            with patch.object(RelayAccountsDomain, "prepare_apply", return_value={"ready": False, "issues": []}):
                result = core.apply(domains=["providers_models", "relay_accounts"], revision=core.revision)

            self.assertTrue(result["applied"], result)
            self.assertEqual("applied", result["status"])
            # The provider document landed; the relay ran no journal work.
            self.assertTrue((root / "config.yaml").exists())
            self.assertEqual(0, result["pending_operations"])
            del account_id, resource_id, relay


class LinkedEditResolvesFromTheKeyItAlreadyHolds(unittest.TestCase):
    """A model edit on a linked key is not a station round trip.

    The credential is on the provider slot, so the edit needs nothing from
    the station; and a row the pane has not finished is never a verdict
    about the key.  A resolution that did read the station still names a
    route the group does not serve.
    """

    def test_a_model_edit_on_a_held_linked_key_reads_nothing_from_the_station(self) -> None:
        """A dependency-only Apply resolves the key the document already holds.

        The linked key's credential is materialized onto its provider slot by the
        first Apply, so a later model edit needs nothing from the station.  Asking
        anyway spent a whole account refresh plus one gateway catalog per key
        inside Core's store lock, and that round trip can outlast the native
        hosts' request budget once a station stalls: the window then reports
        本地 Core 不可用 while Core is still rendering an answer it already had.
        """

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            http = RelayCoordinatorHTTP()
            relay = RelayAccountsDomain(root, http_client=http)
            providers = ProvidersModelsDomain(root / "config.yaml")
            core = CoreStore(domains=[relay, providers])
            account_id = self._linked_provider_core(core, relay)
            provider = providers.snapshot()["providers"][0]
            key = provider["key_states"][0]
            self._add_linked_model(core, providers, "model-a", "model-a")
            core.apply("providers_models", revision=core.revision)
            # The first Apply wrote the key onto its slot; that value is the
            # durable half of what a later edit needs.
            self.assertTrue(providers.relay_slot_credentials())

            key = providers.snapshot()["providers"][0]["key_states"][0]
            self._add_linked_model(core, providers, "model-a", "model-a")
            http.calls.clear()
            result = core.apply("providers_models", revision=core.revision)

            self.assertTrue(result["applied"], result)
            # No station read at all: the answer was already on the slot.
            self.assertEqual([], http.calls)
            del account_id, provider, key

    def test_a_model_edit_lands_though_the_relay_backlog_needs_a_sign_in(self) -> None:
        """Adding a model never waits on a station, logged in or not.

        The key this route answers with is on the provider slot, so the edit
        needs nothing from the station; the relay's journal — a pending create,
        a session that needs a sign-in — is its own work and its own surface.
        Refusing the edit made the ＋ in the model chooser depend on a login it
        never used, and it read as 更改未生效 with the model never written.
        """

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            http = RelayCoordinatorHTTP()
            relay = RelayAccountsDomain(root, http_client=http)
            providers = ProvidersModelsDomain(root / "config.yaml")
            core = CoreStore(domains=[relay, providers])
            self._linked_provider_core(core, relay)
            self._add_linked_model(core, providers, "model-a", "model-a")
            core.apply("providers_models", revision=core.revision)
            # The first Apply wrote the key onto its slot; that value is what a
            # later edit materializes from.
            self.assertTrue(providers.relay_slot_credentials())

            http.calls.clear()
            self._add_linked_model(core, providers, "model-b", "model-b")
            # The relay's own work cannot run here: its journal wants a sign-in.
            with patch.object(
                RelayAccountsDomain,
                "prepare_apply",
                return_value={"ready": False, "issues": [{"code": "login_required"}]},
            ):
                result = core.apply(
                    domains=["providers_models", "relay_accounts"],
                    revision=core.revision,
                )

            self.assertTrue(result["applied"], result)
            self.assertEqual("applied", result["status"])
            # Not one station request: the answer was already on the slot.
            self.assertEqual([], http.calls)
            written = (root / "config.yaml").read_text(encoding="utf-8")
            self.assertIn("model-b", written)

    def test_a_relay_edits_own_apply_does_not_re_read_held_linked_keys(self) -> None:
        """The relay's own Apply reads a held key from the document, not the station.

        A window's relay draft (分组管理's 保存并关闭, 自动分组's own alignment)
        makes ``relay_accounts`` dirty, and the shell's immediate Apply then
        carries *both* domains.  The linked-key resolution used to notice only a
        dependency-only Apply and re-read every key in the document otherwise —
        a dashboard refresh plus one gateway catalog per key, all inside Core's
        store lock.  Because the credential a binding needs is already persisted
        on its slot, the read could not change an answer, and the whole app
        waited tens of seconds for it: a relay edit made the next ＋ in the model
        chooser look frozen.
        """

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            http = RelayCoordinatorHTTP()
            relay = RelayAccountsDomain(root, http_client=http)
            providers = ProvidersModelsDomain(root / "config.yaml")
            core = CoreStore(domains=[relay, providers])
            account_id = self._linked_provider_core(core, relay)
            self._add_linked_model(core, providers, "model-a", "model-a")
            core.apply("providers_models", revision=core.revision)
            # The first Apply materialized the key onto its slot.
            self.assertTrue(providers.relay_slot_credentials())

            # A relay edit leaves its own draft staged for the next Apply.
            core.dispatch(
                {
                    "domain": "relay_accounts",
                    "type": "api_key.auto_group_align",
                    "payload": {"account_id": account_id},
                },
                expected_revision=core.revision,
            )
            self.assertTrue(core.snapshot()["drafts"]["relay_accounts"]["dirty"])

            http.calls.clear()
            result = core.apply(domains=["providers_models", "relay_accounts"], revision=core.revision)

            self.assertTrue(result["applied"], result)
            # The key's own catalog read is the only station traffic this Apply
            # owes; reading the key list again is what made it slow.
            gateway_reads = [call for call in http.calls if call[1] == "/v1/models"]
            self.assertEqual([], gateway_reads, http.calls)

    def test_a_reconciles_read_is_the_key_list_not_the_catalogs(self) -> None:
        """A journal check reads what it needs, and only that.

        ``reconcile_apply`` answers one question — did my write land? — and the
        answer is each key's id, name, group, and enabled flag, all on the key
        page.  It used to call the full pane refresh, which also fetches the
        channel catalog (measured at 10.6s on a real account), the group list,
        the per-group rates, the balance, and one gateway catalog per group the
        channel page omits.  None of that can answer the question, and all of it
        ran inside Core's store lock, so pressing ＋ in the model chooser waited
        for it.
        """

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            http = RelayCoordinatorHTTP()
            relay = RelayAccountsDomain(root, http_client=http)
            providers = ProvidersModelsDomain(root / "config.yaml")
            core = CoreStore(domains=[relay, providers])
            self._linked_provider_core(core, relay)
            self._add_linked_model(core, providers, "model-a", "model-a")
            core.apply("providers_models", revision=core.revision)

            # Stage one relay edit so the journal has work to reconcile.
            core.dispatch(
                {
                    "domain": "relay_accounts",
                    "type": "api_key.update",
                    "payload": {
                        "account_id": relay.snapshot()["accounts"][0]["id"],
                        "resource_id": relay.snapshot()["accounts"][0]["resources"][0]["id"],
                        "name": "Renamed",
                    },
                },
                expected_revision=core.revision,
            )
            http.calls.clear()
            result = core.apply(domains=["relay_accounts"], revision=core.revision)

            self.assertTrue(result["applied"], result)
            # The reconciliation read the token page — this fixture's key list —
            # and did not pay for the catalogs, which answer a different
            # question and are what made a model add wait.
            self.assertIn(("GET", "/api/token/?p=1&size=100"), http.calls)
            catalog_reads = [call for call in http.calls if call[1] == "/v1/models"]
            self.assertEqual([], catalog_reads, [c[1] for c in http.calls])

    def test_an_unfinished_draft_row_does_not_refuse_a_linked_apply(self) -> None:
        """A row the user has not finished is never reported as an error.

        The pane ships the localized placeholder as both the public name and the
        upstream of a ＋ row until the user replaces it, and the shell applies
        that draft immediately.  Judging the placeholder against the key's
        catalog refused the whole commit, so pressing ＋ on a linked key made
        every later edit in that window fail with 中转密钥无法解析.
        """

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            http = RelayCoordinatorHTTP()
            relay = RelayAccountsDomain(root, http_client=http)
            providers = ProvidersModelsDomain(root / "config.yaml")
            core = CoreStore(domains=[relay, providers])
            self._linked_provider_core(core, relay)
            self._add_linked_model(core, providers, "model-a", "model-a")
            core.apply("providers_models", revision=core.revision)

            # The pane's ＋ : the placeholder is both the public name and the upstream.
            self._add_linked_model(core, providers, "新建模型", "新建模型")
            result = core.apply("providers_models", revision=core.revision)

            self.assertTrue(result["applied"], result)
            self.assertIn("新建模型", (root / "config.yaml").read_text(encoding="utf-8"))

    def test_a_linked_route_the_key_does_not_serve_still_names_its_cause(self) -> None:
        """A real claim about the key is still refused.

        Resolving locally must not turn every catalog refusal into a silent
        accept: a resolution that read the station keeps reporting a route whose
        upstream the key does not serve.
        """

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            http = RelayCoordinatorHTTP()
            relay = RelayAccountsDomain(root, http_client=http)
            providers = ProvidersModelsDomain(root / "config.yaml")
            core = CoreStore(domains=[relay, providers])
            self._linked_provider_core(core, relay)
            self._add_linked_model(core, providers, "public-chat", "model-not-in-the-catalog")

            with self.assertRaises(CoreError) as raised:
                core.apply("providers_models", revision=core.revision)
            self.assertEqual("relay_binding_failed", raised.exception.code)
            self.assertEqual(
                {"catalog_model_missing"},
                {item["code"] for item in providers.snapshot()["binding_issues"]},
            )

    def test_a_validation_refusal_survives_the_rollback_that_erased_it(self) -> None:
        """The strip can name the row that refused a rolled-back Apply.

        Core records the refusal on the draft it is about to roll back, and the
        rollback restores the draft the user started from -- which validates
        again.  Asking the restored draft why the write failed answered "valid",
        so the window could only say 校验未通过 with no row marked and nothing
        the user could act on.
        """

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            http = RelayCoordinatorHTTP()
            relay = RelayAccountsDomain(root, http_client=http)
            providers = ProvidersModelsDomain(root / "config.yaml")
            core = CoreStore(domains=[relay, providers])
            self._linked_provider_core(core, relay)
            self._add_linked_model(core, providers, "public-chat", "model-a")
            core.apply("providers_models", revision=core.revision)
            # A name can be cleared in the field before Apply: the row is
            # staged, the preflight refuses to render it, and the rollback
            # restores the name that was there.
            provider = providers.snapshot()["providers"][0]
            core.dispatch(
                {
                    "domain": "providers_models",
                    "type": "model.patch",
                    "payload": {
                        "provider_id": provider["name"],
                        "model_id": provider["models"][-1]["editor_id"],
                        "patch": {"model_name": ""},
                    },
                },
                expected_revision=core.revision,
            )

            with self.assertRaises(CoreError) as raised:
                core.apply("providers_models", revision=core.revision)

            self.assertEqual("provider_model_invalid", raised.exception.code)
            validation = core.snapshot()["drafts"]["providers_models"]["validation"]
            self.assertFalse(validation["valid"])
            self.assertEqual(
                {"model_name_required"},
                {item["code"] for item in validation["issues"]},
            )
            self.assertIn(".models[", validation["issues"][0]["path"])

    def test_a_station_rename_renames_the_provider_slot_that_binds_the_key(self) -> None:
        """A key the station renamed is the same key, under the station's name.

        The station is where a relay key is renamed — its own group page, or a
        group renamed upstream.  A provider slot is named after the key it
        binds, so a slot left on the name a rename replaced is a link that no
        longer points at the key it names: the pane reads a dangling key while
        the routes bound to that slot keep answering, and the group's multiplier
        never reaches the route.  The read that revisits the station is where
        the slot follows it.
        """

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            http = RelayCoordinatorHTTP()
            relay = RelayAccountsDomain(root, http_client=http)
            providers = ProvidersModelsDomain(root / "config.yaml")
            core = CoreStore(domains=[relay, providers])
            self._linked_provider_core(core, relay)
            self._add_linked_model(core, providers, "public-chat", "model-a")
            core.apply("providers_models", revision=core.revision)
            provider = providers.snapshot()["providers"][0]
            slot = provider["key_states"][0]
            self.assertEqual("Primary", slot["name"])
            self.assertEqual("Primary", provider["models"][0]["api_key_name"])

            # The station now serves the key under a new name.  The read that
            # observes it is the relay's own Apply — its refresh revisits the
            # station — and the slot follows what that answer states.
            http.resource_name = "Primary (禁蒸馏)"
            core.dispatch(
                {
                    "domain": "relay_accounts",
                    "type": "api_key.set_enabled",
                    "payload": {
                        "account_id": relay.snapshot()["accounts"][0]["id"],
                        "resource_id": "newapi-7",
                        "enabled": True,
                    },
                },
                expected_revision=core.revision,
            )
            result = core.apply("relay_accounts", revision=core.revision)
            self.assertEqual("applied", result["status"])

            renamed = providers.snapshot()["providers"][0]
            self.assertEqual("Primary (禁蒸馏)", renamed["key_states"][0]["name"])
            # The routes that named the slot follow it, and the key they resolve
            # to is still the one the document holds.
            self.assertEqual("Primary (禁蒸馏)", renamed["models"][0]["api_key_name"])
            self.assertEqual(slot["id"], renamed["models"][0]["provider_key_id"])
            self.assertTrue(renamed["key_states"][0]["configured"])
            self.assertEqual(
                "linked", renamed["models"][0]["binding_health"]["status"]
            )
            written = (root / "config.yaml").read_text(encoding="utf-8")
            self.assertIn("Primary (禁蒸馏)", written)

    def test_a_station_rename_keeps_key_labels_unique(self) -> None:
        """A relay rename cannot make the provider document unloadable.

        The station's display name is authoritative for its linked slot, but a
        provider may already have an independent key with that label.  Keeping
        both labels verbatim makes the config dumper reject the whole Apply;
        the linked slot gets the normal deterministic suffix instead.
        """

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            http = RelayCoordinatorHTTP()
            relay = RelayAccountsDomain(root, http_client=http)
            providers = ProvidersModelsDomain(root / "config.yaml")
            core = CoreStore(domains=[relay, providers])
            self._linked_provider_core(core, relay)
            self._add_linked_model(core, providers, "public-chat", "model-a")
            core.apply("providers_models", revision=core.revision)

            provider = providers._draft["providers"][0]
            provider["api_keys"].append(
                {
                    "id": "provider-slot-independent",
                    "name": "Primary (禁蒸馏)",
                    "value": "sk-independent",
                    "source": {"kind": "independent"},
                }
            )
            providers._sync_primary_api_key(provider, providers._provider_api_keys(provider))

            http.resource_name = "Primary (禁蒸馏)"
            core.dispatch(
                {
                    "domain": "relay_accounts",
                    "type": "api_key.set_enabled",
                    "payload": {
                        "account_id": relay.snapshot()["accounts"][0]["id"],
                        "resource_id": "newapi-7",
                        "enabled": True,
                    },
                },
                expected_revision=core.revision,
            )
            result = core.apply("relay_accounts", revision=core.revision)

            self.assertEqual("applied", result["status"])
            reloaded = ProvidersModelsDomain(root / "config.yaml").snapshot()["providers"][0]
            self.assertEqual(["Primary (禁蒸馏)-2", "Primary (禁蒸馏)"], [key["name"] for key in reloaded["key_states"]])
            self.assertEqual(reloaded["key_states"][0]["id"], reloaded["models"][0]["provider_key_id"])
            self.assertTrue(providers.validate()["valid"])

    def test_route_delete_saves_and_projects_while_relay_key_update_waits(self) -> None:
        with tempfile.TemporaryDirectory() as directory, ThreadPoolExecutor(2) as pool:
            root = Path(directory)
            http = RelayCoordinatorHTTP()
            relay = RelayAccountsDomain(root, http_client=http)
            providers = ProvidersModelsDomain(root / "config.yaml")
            core = CoreStore(domains=[relay, providers])
            self._linked_provider_core(core, relay)
            account_id = relay.snapshot()["accounts"][0]["id"]
            resource_id = "newapi-7"
            core.apply("providers_models", revision=core.revision)
            core.apply("relay_accounts", revision=core.revision)
            provider = providers.snapshot()["providers"][0]
            self.assertEqual(1, len(provider["models"]))
            core.dispatch({"domain": "relay_accounts", "type": "api_key.update", "payload": {
                "account_id": account_id, "resource_id": resource_id, "name": "Renamed",
            }})
            entered, release = threading.Event(), threading.Event()

            original_put = http.put

            def update(*args, **kwargs):
                entered.set()
                self.assertTrue(release.wait(5))
                return original_put(*args, **kwargs)

            def delete_route():
                staged = core.dispatch({"domain": "providers_models", "type": "model.delete", "payload": {
                    "provider_id": provider["editor_id"], "model_id": provider["models"][0]["editor_id"],
                }})
                return core.apply("providers_models", revision=staged["revision"])

            with patch.object(http, "put", side_effect=update):
                pending = pool.submit(core.apply, "relay_accounts", revision=core.revision)
                try:
                    self.assertTrue(entered.wait(2))
                    self.assertTrue(pool.submit(delete_route).result(2)["applied"])
                    self.assertFalse(pending.done())
                    self.assertEqual([], yaml.safe_load((root / "config.yaml").read_text())["model_list"])
                    self.assertFalse(any(
                        row["models"] for row in core.snapshot()["domains"]["providers_models"]["providers"]
                    ))
                finally:
                    release.set()
                self.assertEqual("partial", pending.result(2)["status"])

            self.assertTrue(core.apply("relay_accounts", revision=core.revision)["applied"])
            self.assertEqual([], yaml.safe_load((root / "config.yaml").read_text())["model_list"])
            self.assertEqual([("PUT", "/api/token/")], [call for call in http.calls if call[0] == "PUT"])

    def test_alignment_retires_the_linked_slot_of_a_key_it_deletes(self) -> None:
        """The keys 自动分组 retires take their linked slots and routes with them.

        Alignment is a remote delete like any other, and the coordinator applies
        the dependency policy from what the action *reports*.  Only an explicit
        ``api_key.delete`` reported it, so a key alignment retired was deleted on
        the station while its provider slot and its route stayed in the document
        — the pane listed a dangling key, and the route kept answering with a
        credential the station had already revoked.  A rename is the exception
        and is covered above: a group that still exists adopts its own key.
        """

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            http = RelayCoordinatorHTTP()
            relay = RelayAccountsDomain(root, http_client=http)
            providers = ProvidersModelsDomain(root / "config.yaml")
            core = CoreStore(domains=[relay, providers])
            self._linked_provider_core(core, relay)
            self._add_linked_model(core, providers, "public-chat", "model-a")
            core.apply("providers_models", revision=core.revision)
            provider = providers.snapshot()["providers"][0]
            self.assertTrue(provider["models"])

            account_id = relay.snapshot()["accounts"][0]["id"]
            relay.set_auto_grouping(account_id, True)
            core.apply("relay_accounts", revision=core.revision)

            # The station stops serving the key's group, and the group it does
            # serve carries another name entirely — so there is no successor for
            # this key to be re-homed into and it is genuinely retired.
            http.group_name = "Somewhere else"
            http.extra_group = "A third group"
            http.resource_group = "Retired"
            core.refresh_relay_resources(account_id, revision=core.revision)
            account = relay.snapshot()["accounts"][0]
            self.assertEqual(
                ["A third group", "Somewhere else"],
                sorted(group["id"] for group in account["groups"]),
            )
            self.assertEqual(
                ["Retired"],
                [resource["group_id"] for resource in account["resources"]],
            )

            core.dispatch(
                {
                    "domain": "relay_accounts",
                    "type": "api_key.auto_group_align",
                    "payload": {"account_id": account_id},
                },
                expected_revision=core.revision,
            )
            # Alignment reports the key it retires, with the policy that governs
            # it, so the coordinator releases the slot before the station call.
            details = relay.snapshot()["last_action"]
            self.assertEqual("delete_models", details["dependency_policy"])
            self.assertEqual(
                [{"resource_id": "newapi-7"}],
                [{"resource_id": row["resource_id"]} for row in details["resources"]],
            )

            result = core.apply("relay_accounts", revision=core.revision)
            self.assertEqual("applied", result["status"])
            self.assertEqual(0, result["pending_operations"])

            # The slot is gone with the key, and so is the route that named it:
            # neither can outlive the credential the station revoked.  The row
            # itself stays -- empty, unbilled and deletable -- because retiring
            # a credential is not the same act as deleting the provider.
            rows = providers.snapshot()["providers"]
            self.assertEqual(1, len(rows))
            self.assertEqual([], rows[0]["key_states"])
            self.assertEqual([], rows[0]["models"])
            written = (root / "config.yaml").read_text(encoding="utf-8")
            self.assertNotIn("newapi-7", written)

    def test_turning_auto_grouping_on_releases_the_key_a_dropped_group_leaves(self) -> None:
        """Switching the layout on is alignment, and reports what it retires.

        The switch is the user's instruction to keep one key per group, and Core
        answers it by aligning.  That pass retires the key whose group the
        station dropped — a remote delete like any other — but the switch
        reported only itself, so the coordinator never released the provider
        slot and the routes that named it.  The group then disappeared from the
        layout while its models stayed behind and kept answering with a
        credential the station no longer served.
        """

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            http = RelayCoordinatorHTTP()
            relay = RelayAccountsDomain(root, http_client=http)
            providers = ProvidersModelsDomain(root / "config.yaml")
            core = CoreStore(domains=[relay, providers])
            account_id = self._linked_provider_core(core, relay)
            self._add_linked_model(core, providers, "public-chat", "model-a")
            core.apply("providers_models", revision=core.revision)
            self.assertTrue(providers.snapshot()["providers"][0]["models"])

            # The station stops offering the key's group before the user turns
            # the layout on, so this toggle's alignment is the only act that
            # ever notices the key is no longer part of any group.
            http.group_name = "Somewhere else"
            http.resource_group = "Retired"
            core.refresh_relay_resources(account_id, revision=core.revision)

            core.dispatch(
                {
                    "domain": "relay_accounts",
                    "type": "api_key.set_auto_grouping",
                    "payload": {"account_id": account_id, "enabled": True},
                },
                expected_revision=core.revision,
            )
            details = relay.snapshot()["last_action"]
            self.assertEqual("delete_models", details["dependency_policy"])
            self.assertEqual(
                [{"resource_id": "newapi-7"}],
                [{"resource_id": row["resource_id"]} for row in details["resources"]],
            )
            # The release is staged with the retirement, so the slot and its
            # route are gone before the Apply calls the station; the row stays.
            remaining = providers.snapshot()["providers"]
            self.assertEqual(1, len(remaining))
            self.assertEqual([], remaining[0]["key_states"])
            self.assertEqual([], remaining[0]["models"])

            result = core.apply("relay_accounts", revision=core.revision)
            self.assertEqual("applied", result["status"])
            self.assertIn(("DELETE", "/api/token/7"), http.calls)
            written = (root / "config.yaml").read_text(encoding="utf-8")
            self.assertNotIn("newapi-7", written)
            self.assertNotIn("public-chat", written)

    def test_a_group_removed_with_its_key_clears_its_slot_and_routes_automatically(self) -> None:
        """A key the station dropped with its group neither hides nor lingers.

        The station removed the group and its key, so the next authoritative
        key list no longer carries that resource.  Reading it must remove the
        provider slot and every route bound to it, write the document, and not
        wait for a manual edit — otherwise the key row simply disappeared from
        the pane while its model kept calling the station with the old
        credential.
        """

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            http = RelayCoordinatorHTTP()
            relay = RelayAccountsDomain(root, http_client=http)
            providers = ProvidersModelsDomain(root / "config.yaml")
            core = CoreStore(domains=[relay, providers])
            self._linked_provider_core(core, relay)
            self._add_linked_model(core, providers, "public-chat", "model-a")
            core.apply("providers_models", revision=core.revision)
            account_id = relay.snapshot()["accounts"][0]["id"]
            relay.set_auto_grouping(account_id, True)
            core.apply("relay_accounts", revision=core.revision)
            self.assertTrue(providers.snapshot()["providers"][0]["models"])

            # The station deleted the group and its key together.
            http.group_name = "Somewhere else"
            http.deleted = True
            core.refresh_relay_resources(account_id, revision=core.revision)

            rows = core.snapshot()["domains"]["providers_models"]["providers"]
            self.assertEqual(1, len(rows))
            self.assertEqual([], rows[0]["key_states"])
            self.assertEqual([], rows[0]["models"])
            written = (root / "config.yaml").read_text(encoding="utf-8")
            self.assertNotIn("newapi-7", written)
            self.assertNotIn("public-chat", written)

    def test_an_apply_releases_the_linked_rows_of_a_journaled_delete(self) -> None:
        """The journal, not the call that wrote it, decides what a delete releases.

        A staged delete outlives the dispatch that staged it: a Core that
        restarted, a delete written by an older build that reported no
        dependencies, or an entry point that only reported its own name all
        leave the operation in the journal with its policy.  What executes here
        is that journal entry, so its own recorded policy is what releases the
        linked slots and routes before the station is called.  Without it the
        Apply deleted the key and left the document pointing at it.
        """

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            http = RelayCoordinatorHTTP()
            relay = RelayAccountsDomain(root, http_client=http)
            providers = ProvidersModelsDomain(root / "config.yaml")
            core = CoreStore(domains=[relay, providers])
            account_id = self._linked_provider_core(core, relay)
            self._add_linked_model(core, providers, "public-chat", "model-a")
            core.apply("providers_models", revision=core.revision)
            self.assertTrue(providers.snapshot()["providers"][0]["models"])

            # The durable journal entry alone: no dispatch applied its policy.
            relay.delete_api_key(account_id, "newapi-7", dependency_policy="delete_models")
            self.assertEqual(
                ["newapi-7"],
                [operation["resource_id"] for operation in relay.prepare_apply()["destructive"]],
            )
            self.assertTrue(providers.snapshot()["providers"][0]["models"])

            result = core.apply("relay_accounts", revision=core.revision)
            self.assertEqual("applied", result["status"])
            self.assertIn(("DELETE", "/api/token/7"), http.calls)
            rows = providers.snapshot()["providers"]
            self.assertEqual(1, len(rows))
            self.assertEqual([], rows[0]["key_states"])
            self.assertEqual([], rows[0]["models"])
            self.assertNotIn("newapi-7", (root / "config.yaml").read_text(encoding="utf-8"))

    def _linked_provider_core(self, core: CoreStore, relay: RelayAccountsDomain) -> str:
        """Sign in, refresh, and import the station's one key as a linked provider."""

        core.dispatch(
            {
                "domain": "relay_accounts",
                "type": "account.add",
                "payload": {"type": "newapi", "label": "Relay", "origin": "https://relay.example.test"},
            }
        )
        account_id = relay.snapshot()["accounts"][0]["id"]
        core.accept_relay_login(
            account_id=account_id,
            account_type="newapi",
            label="Relay",
            origin="https://relay.example.test",
            username="person",
            cookie="session=fixture",
        )
        core.refresh_relay_resources(account_id, revision=core.revision)
        resource_id = relay.snapshot()["accounts"][0]["resources"][0]["id"]
        core.import_relay_resources(account_id, [resource_id], revision=core.revision)
        return account_id

    def _add_linked_model(
        self,
        core: CoreStore,
        providers: ProvidersModelsDomain,
        name: str,
        upstream: str,
    ) -> None:
        """Stage one row on the linked key the way the shared pane's ＋ does."""

        provider = providers.snapshot()["providers"][0]
        key = provider["key_states"][0]
        core.dispatch(
            {
                "domain": "providers_models",
                "type": "model.add",
                "payload": {
                    "provider_id": provider["name"],
                    "model": {
                        "name": name,
                        "upstream_model": upstream,
                        "enabled": True,
                        "order": 0,
                        "api_key_name": key["name"],
                        "provider_key_id": key["id"],
                    },
                },
            },
            expected_revision=core.revision,
        )

if __name__ == "__main__":
    unittest.main()
