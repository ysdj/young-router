from __future__ import annotations

import json
import tempfile
import unittest

from young_router.core.domains.relay_accounts import (
    CREATE_BANNED_SECONDS,
    MAX_CREATES_PER_APPLY,
    MAX_CREATE_RECONCILES,
    MAX_OPERATION_SENDS,
    RelayAccountsDomain,
    RelayAccountsError,
    RelayOperationRefusedError,
)
from young_router.core.service import CoreStore


class RelayMutationHTTPClient:
    def __init__(self, responses: dict[str, object]) -> None:
        self.responses = responses
        self.calls: list[tuple[str, str, str, dict[str, str], dict[str, object] | None]] = []

    def json(self, origin: str, path: str, *, headers: dict[str, str]) -> object:
        if path == "/v1/models" and path not in self.responses:
            raise RelayAccountsError("Fixture has no gateway catalog")
        if path not in self.responses:
            raise AssertionError(f"unexpected relay path: {path}")
        return self.responses[path]

    def post(
        self,
        origin: str,
        path: str,
        *,
        headers: dict[str, str],
        body: dict[str, object] | None = None,
    ) -> object:
        self.calls.append(("POST", path, origin, dict(headers), dict(body) if body is not None else None))
        return {"success": True, "data": {"key": "replace-generated-secret"}}

    def put(
        self,
        origin: str,
        path: str,
        *,
        headers: dict[str, str],
        body: dict[str, object] | None = None,
    ) -> object:
        self.calls.append(("PUT", path, origin, dict(headers), dict(body) if body is not None else None))
        return {"success": True}

    def delete(self, origin: str, path: str, *, headers: dict[str, str]) -> object:
        self.calls.append(("DELETE", path, origin, dict(headers), None))
        return {"success": True}


class RelayApiKeyDomainTests(unittest.TestCase):
    def test_auto_group_apply_persists_each_new_key_catalog_and_refreshes_after_edits(self) -> None:
        """A grouped key is usable immediately and after Core restarts."""

        class CatalogStation(RelayMutationHTTPClient):
            def __init__(self) -> None:
                super().__init__({})
                self.groups = [
                    {"id": 7, "name": "Alpha", "rate_multiplier": 1.0},
                    {"id": 8, "name": "Beta", "rate_multiplier": 1.0},
                ]
                self.keys: list[dict[str, object]] = []

            def json(self, origin: str, path: str, *, headers: dict[str, str]) -> object:
                self.calls.append(("GET", path, origin, dict(headers), None))
                if path == "/api/v1/user/profile":
                    return {"data": {"balance": 4.5}}
                if path.startswith("/api/v1/keys"):
                    return {"data": {"items": [dict(item) for item in self.keys]}}
                if path == "/api/v1/groups/available":
                    return {"data": [dict(group) for group in self.groups]}
                if path == "/api/v1/groups/rates":
                    return {"data": {}}
                if path == "/v1/models":
                    key = headers.get("Authorization", "").removeprefix("Bearer ")
                    current = next((item for item in self.keys if item.get("key") == key), None)
                    group_id = current.get("group_id") if current else None
                    return {
                        "object": "list",
                        "data": [{"id": f"model-{group_id}"}] if group_id else [],
                    }
                raise AssertionError(f"unexpected relay path: {path}")

            def post(
                self,
                origin: str,
                path: str,
                *,
                headers: dict[str, str],
                body: dict[str, object] | None = None,
            ) -> object:
                self.calls.append(("POST", path, origin, dict(headers), dict(body) if body is not None else None))
                if path != "/api/v1/keys":
                    raise AssertionError(f"unexpected relay path: {path}")
                body = dict(body or {})
                key_id = f"key-{len(self.keys) + 7}"
                group_id = body.get("group_id")
                self.keys.append(
                    {
                        "id": key_id,
                        "name": body.get("name", key_id),
                        "status": "active",
                        "key": f"sk-{key_id}",
                        "group_id": group_id,
                        "group": {"name": str(group_id)},
                    }
                )
                return {"data": {"id": key_id}}

            def put(
                self,
                origin: str,
                path: str,
                *,
                headers: dict[str, str],
                body: dict[str, object] | None = None,
            ) -> object:
                self.calls.append(("PUT", path, origin, dict(headers), dict(body) if body is not None else None))
                key_id = path.rsplit("/", 1)[-1]
                current = next(item for item in self.keys if str(item.get("id")) == key_id)
                for field in ("name", "group_id", "status"):
                    if body and field in body:
                        current[field] = body[field]
                if body and "group_id" in body:
                    current["group"] = {"name": str(body["group_id"])}
                return {"success": True}

        client = CatalogStation()
        with tempfile.TemporaryDirectory() as directory:
            domain = RelayAccountsDomain(directory, http_client=client)
            account = domain.dispatch(
                "account.add",
                {"type": "sub2api", "label": "Relay", "origin": "https://relay.example.test"},
            )["accounts"][0]
            domain.accept_login_result(account["id"], username="person@example.test", cookie="session=fixture")
            domain.refresh_resources(account["id"])
            domain.dispatch("api_key.set_auto_grouping", {"account_id": account["id"], "enabled": True})

            keys_before_apply = sum(
                call[0] == "GET" and call[1].startswith("/api/v1/keys")
                for call in client.calls
            )
            applied = domain.apply()
            self.assertEqual("applied", applied["status"], applied["issues"])
            self.assertEqual(0, applied["pending_operations"])
            keys_after_apply = sum(
                call[0] == "GET" and call[1].startswith("/api/v1/keys")
                for call in client.calls
            )
            self.assertEqual(1, keys_after_apply - keys_before_apply)
            resources = domain.snapshot()["accounts"][0]["resources"]
            self.assertEqual(
                {"Alpha": ["model-7"], "Beta": ["model-8"]},
                {resource["name"]: resource["models"] for resource in resources},
            )
            self.assertTrue(all(resource["models_observed_at"] for resource in resources))
            self.assertEqual(2, len([call for call in client.calls if call[1] == "/v1/models"]))

            reopened = RelayAccountsDomain(directory, http_client=client)
            persisted = reopened.snapshot()["accounts"][0]["resources"]
            self.assertEqual(
                {"Alpha": ["model-7"], "Beta": ["model-8"]},
                {resource["name"]: resource["models"] for resource in persisted},
            )
            account_id = reopened.snapshot()["accounts"][0]["id"]

            reopened.dispatch("api_key.set_auto_grouping", {"account_id": account_id, "enabled": False})
            reopened.dispatch(
                "api_key.set_group",
                {"account_id": account_id, "resource_id": "sub2api-key-7", "group_id": "8"},
            )
            staged = next(
                resource for resource in reopened.snapshot()["accounts"][0]["resources"]
                if resource["id"] == "sub2api-key-7"
            )
            # A staged group move drops the old group's list at once: the row
            # names group 8 and cannot carry group 7's answer under it.
            self.assertEqual("8", staged["group_id"])
            self.assertEqual([], staged["models"])
            self.assertEqual("", staged["models_group_id"])
            # A listing that lands after the move was staged is still the
            # station answering for group 7.  Recording it on the group-8 row
            # would stamp the old list fresh and stop Apply from reading the
            # new group.
            old_source = reopened.binding_source(
                {
                    "station_id": reopened.snapshot()["accounts"][0]["station_id"],
                    "account_id": account_id,
                    "resource_id": "sub2api-key-7",
                }
            )
            self.assertEqual("7", old_source["group_id"])
            self.assertFalse(reopened.record_key_catalog(old_source, ["model-7"]))
            still_staged = next(
                resource for resource in reopened.snapshot()["accounts"][0]["resources"]
                if resource["id"] == "sub2api-key-7"
            )
            self.assertEqual([], still_staged["models"])
            reopened.apply()
            moved = next(
                resource for resource in reopened.snapshot()["accounts"][0]["resources"]
                if resource["id"] == "sub2api-key-7"
            )
            self.assertEqual(["model-8"], moved["models"])
            self.assertEqual("8", moved["models_group_id"])
            self.assertTrue(moved["models_observed_at"])

            reopened.dispatch(
                "api_key.set_enabled",
                {"account_id": account_id, "resource_id": "sub2api-key-7", "enabled": False},
            )
            reopened.apply()
            reopened.dispatch(
                "api_key.set_enabled",
                {"account_id": account_id, "resource_id": "sub2api-key-7", "enabled": True},
            )
            before_enable = len([call for call in client.calls if call[1] == "/v1/models"])
            reopened.apply()
            after_enable = next(
                resource for resource in reopened.snapshot()["accounts"][0]["resources"]
                if resource["id"] == "sub2api-key-7"
            )
            self.assertEqual(["model-8"], after_enable["models"])
            self.assertGreater(
                len([call for call in client.calls if call[1] == "/v1/models"]),
                before_enable,
            )

    def test_newapi_key_crud_is_authenticated_and_secret_free(self) -> None:
        token = {
            "id": 7,
            "name": "old-name",
            "status": 1,
            "key": "replace-secret",
            "expired_time": -1,
            "remain_quota": 0,
            "unlimited_quota": True,
            "model_limits_enabled": False,
            "model_limits": "",
            "allow_ips": "",
            "group": "default",
            "cross_group_retry": False,
        }
        client = RelayMutationHTTPClient(
            {
                "/api/user/models": {"data": ["gpt-test"]},
                "/api/user/self/groups": {"data": {"default": {"ratio": 1}, "premium": {"ratio": 2}}},
                "/api/token/?p=1&size=100": {"data": {"items": [token]}},
                "/api/token/7": {"data": token},
            }
        )
        with tempfile.TemporaryDirectory() as directory:
            domain = RelayAccountsDomain(directory, http_client=client)
            account = domain.dispatch(
                "account.add",
                {"type": "newapi", "label": "Relay", "origin": "https://relay.example.test"},
            )["accounts"][0]
            domain.accept_login_result(account["id"], username="person", cookie="session=fixture")
            refreshed = domain.refresh_resources(account["id"])
            self.assertEqual("newapi-7", refreshed["resources"][0]["id"])
            self.assertTrue(refreshed["resources"][0]["enabled"])
            self.assertEqual(
                [
                    {"id": "default", "name": "default", "multiplier": 1.0},
                    {"id": "premium", "name": "premium", "multiplier": 2.0},
                ],
                refreshed["groups"],
            )
            self.assertNotIn("replace-secret", json.dumps(domain.snapshot()))

            # The refresh above is where the station's key values are read and
            # cached, so the staging below is measured from there: every edit
            # stages locally and reaches the station only through Apply.
            staged_from = len(client.calls)
            domain.dispatch("api_key.update", {"account_id": account["id"], "resource_id": "newapi-7", "name": "renamed"})
            domain.dispatch("api_key.set_group", {"account_id": account["id"], "resource_id": "newapi-7", "group_id": "premium"})
            domain.dispatch("api_key.set_enabled", {"account_id": account["id"], "resource_id": "newapi-7", "enabled": False})
            domain.dispatch("api_key.create", {"account_id": account["id"], "name": "new-key"})
            self.assertEqual(staged_from, len(client.calls))
            prepared = domain.prepare_apply()
            self.assertTrue(prepared["ready"])
            domain.execute_pending_operations(prepared, phase="non_destructive")
            domain.reconcile_apply(prepared, phase="non_destructive")
            # The refresh already spent the key-value read, so Apply is the
            # first thing after it that writes to the station.
            create = next(call for call in client.calls[staged_from:] if call[0] == "POST")
            self.assertEqual("/api/token/", create[1])
            self.assertEqual({"name": "new-key", "unlimited_quota": True}, create[4])
            self.assertIn(
                ("PUT", "/api/token/?status_only=true", "https://relay.example.test", {"Cookie": "session=fixture"}, {"id": 7, "status": 2}),
                client.calls,
            )
            self.assertFalse(domain.snapshot()["accounts"][0]["resources"][0]["enabled"])

            domain.dispatch("api_key.delete", {"account_id": account["id"], "resource_id": "newapi-7", "dependency_policy": "delete_models"})
            domain.execute_pending_operations(domain.prepare_apply(), phase="destructive")
            self.assertEqual("DELETE", client.calls[-1][0])
            self.assertEqual("/api/token/7", client.calls[-1][1])
            self.assertNotIn("replace-generated-secret", json.dumps(domain.snapshot()))

    def test_sub2api_key_crud_uses_key_ids_and_never_returns_key_values(self) -> None:
        client = RelayMutationHTTPClient(
            {
                "/api/v1/user/profile": {"data": {"balance": 4.5}},
                "/api/v1/keys?page=1&page_size=100": {
                    "data": {"items": [{"id": "key-one", "name": "old-name", "status": "active", "key": "replace-secret", "group_id": 2, "group": {"name": "Balanced"}}]}
                },
                "/api/v1/groups/available": {"data": [{"id": 2, "name": "Balanced", "rate_multiplier": 1.25}, {"id": 3, "name": "Fast", "rate_multiplier": 2}]},
                "/api/v1/groups/rates": {"data": {"3": 1.5}},
                "/api/v1/channels/available": {"data": [{"platforms": [{"supported_models": ["model-test"]}]}]},
            }
        )
        with tempfile.TemporaryDirectory() as directory:
            domain = RelayAccountsDomain(directory, http_client=client)
            account = domain.dispatch(
                "account.add",
                {"type": "sub2api", "label": "Relay", "origin": "https://relay.example.test"},
            )["accounts"][0]
            domain.accept_login_result(account["id"], username="person@example.test", cookie="session=fixture")
            refreshed = domain.refresh_resources(account["id"])
            self.assertEqual(
                [
                    {"id": "2", "name": "Balanced", "multiplier": 1.25},
                    {"id": "3", "name": "Fast", "multiplier": 1.5},
                ],
                refreshed["groups"],
            )

            domain.dispatch("api_key.set_enabled", {"account_id": account["id"], "resource_id": "sub2api-key-one", "enabled": False})
            domain.dispatch("api_key.update", {"account_id": account["id"], "resource_id": "sub2api-key-one", "name": "renamed"})
            domain.dispatch("api_key.set_group", {"account_id": account["id"], "resource_id": "sub2api-key-one", "group_id": "3"})
            domain.dispatch("api_key.create", {"account_id": account["id"]})
            self.assertEqual([], client.calls)
            domain.execute_pending_operations(domain.prepare_apply(), phase="non_destructive")
            domain.reconcile_apply(phase="non_destructive")
            self.assertEqual("POST", client.calls[0][0])
            self.assertEqual("/api/v1/keys", client.calls[0][1])
            self.assertEqual({"name": "API 2"}, client.calls[0][4])
            self.assertIn({"status": "inactive"}, [call[4] for call in client.calls])
            self.assertIn({"name": "renamed"}, [call[4] for call in client.calls])
            self.assertIn({"group_id": 3}, [call[4] for call in client.calls])
            self.assertFalse(domain.snapshot()["accounts"][0]["resources"][0]["enabled"])

            domain.dispatch("api_key.delete", {"account_id": account["id"], "resource_id": "sub2api-key-one", "dependency_policy": "delete_models"})
            domain.execute_pending_operations(domain.prepare_apply(), phase="destructive")
            self.assertEqual("DELETE", client.calls[-1][0])
            self.assertEqual("/api/v1/keys/key-one", client.calls[-1][1])
            self.assertNotIn("replace-secret", json.dumps(domain.snapshot()))

    def test_auto_grouping_keeps_first_existing_key_and_deletes_group_duplicates(self) -> None:
        client = RelayMutationHTTPClient(
            {
                "/api/v1/user/profile": {"data": {"balance": 4.5}},
                "/api/v1/keys?page=1&page_size=100": {
                    "data": {
                        "items": [
                            {
                                "id": "key-first",
                                "name": "old-first",
                                "status": "inactive",
                                "key": "replace-first",
                                "group_id": 2,
                                "group": {"name": "Balanced"},
                            },
                            {
                                "id": "key-duplicate",
                                "name": "duplicate",
                                "status": "active",
                                "key": "replace-duplicate",
                                "group_id": 2,
                                "group": {"name": "Balanced"},
                            },
                            {
                                "id": "key-fast",
                                "name": "Fast",
                                "status": "active",
                                "key": "replace-fast",
                                "group_id": 3,
                                "group": {"name": "Fast"},
                            },
                            {
                                "id": "key-stale",
                                "name": "old-invalid-group",
                                "status": "active",
                                "key": "replace-stale",
                                "group_id": 99,
                                "group": {"name": "Removed"},
                            },
                            {
                                "id": "key-ungrouped",
                                "name": "old-ungrouped",
                                "status": "active",
                                "key": "replace-ungrouped",
                            },
                        ]
                    }
                },
                "/api/v1/groups/available": {
                    "data": [
                        {"id": 2, "name": "Balanced", "rate_multiplier": 1.25},
                        {"id": 3, "name": "Fast", "rate_multiplier": 2},
                    ]
                },
                "/api/v1/groups/rates": {"data": {"3": 1.5}},
                "/api/v1/channels/available": {"data": [{"platforms": [{"supported_models": ["model-test"]}]}]},
            }
        )
        with tempfile.TemporaryDirectory() as directory:
            domain = RelayAccountsDomain(directory, http_client=client)
            account = domain.dispatch(
                "account.add",
                {"type": "sub2api", "label": "Relay", "origin": "https://relay.example.test"},
            )["accounts"][0]
            domain.accept_login_result(account["id"], username="person@example.test", cookie="session=fixture")
            domain.refresh_resources(account["id"])
            before_toggle = domain.snapshot()["accounts"][0]

            snapshot = domain.dispatch(
                "api_key.set_auto_grouping",
                {"account_id": account["id"], "enabled": True},
            )
            resources = snapshot["accounts"][0]["resources"]
            first = next(item for item in resources if item["id"] == "sub2api-key-first")
            duplicate = next(item for item in resources if item["id"] == "sub2api-key-duplicate")
            stale = next(item for item in resources if item["id"] == "sub2api-key-stale")
            self.assertEqual("Balanced", first["name"])
            self.assertTrue(first["enabled"])
            self.assertEqual("duplicate", duplicate["name"])
            self.assertEqual("old-invalid-group", stale["name"])

            prepared = domain.prepare_apply()
            self.assertEqual(
                ["sub2api-key-duplicate", "sub2api-key-stale", "sub2api-key-ungrouped"],
                sorted(operation["resource_id"] for operation in prepared["destructive"]),
            )
            self.assertNotIn("api_key_create", [operation["kind"] for operation in prepared["operations"]])
            # Turning the layout on *is* an alignment, so it reports the keys it
            # retires together with the policy that governs them.  Reporting
            # only the switch left every retired key's provider slot and routes
            # in the document while the station call removed their credential.
            self.assertEqual("delete_models", snapshot["last_action"]["dependency_policy"])
            self.assertEqual(
                ["sub2api-key-duplicate", "sub2api-key-stale", "sub2api-key-ungrouped"],
                sorted(row["resource_id"] for row in snapshot["last_action"]["resources"]),
            )

            restored = domain.dispatch(
                "api_key.set_auto_grouping",
                {"account_id": account["id"], "enabled": False},
            )["accounts"][0]
            self.assertFalse(restored["auto_grouping"])
            self.assertEqual(before_toggle["resources"], restored["resources"])
            self.assertEqual(before_toggle["groups"], restored["groups"])
            self.assertEqual(0, restored["pending_operation_count"])
            self.assertEqual([], client.calls)

            snapshot = domain.dispatch(
                "api_key.set_auto_grouping",
                {"account_id": account["id"], "enabled": True},
            )

            # The periodic alignment pass is idempotent while Apply is still
            # pending; it must not enqueue another delete for the same key, and
            # it must not report the previous pass's retirements as its own.
            again = domain.dispatch(
                "api_key.auto_group_align",
                {"account_id": account["id"]},
            )
            self.assertNotIn("resources", again["last_action"])
            self.assertEqual("api_key_auto_group_align", again["last_action"]["kind"])
            prepared_again = domain.prepare_apply()
            self.assertEqual(
                ["sub2api-key-duplicate", "sub2api-key-stale", "sub2api-key-ungrouped"],
                sorted(operation["resource_id"] for operation in prepared_again["destructive"]),
            )

            # The stale key is remote-deleted only when Apply enters its
            # destructive phase; alignment itself only stages the operation.
            domain.execute_pending_operations(prepared_again, phase="destructive")
            self.assertIn(
                ("DELETE", "/api/v1/keys/key-stale", "https://relay.example.test", {"Cookie": "session=fixture"}, None),
                client.calls,
            )
            self.assertIn(
                ("DELETE", "/api/v1/keys/key-ungrouped", "https://relay.example.test", {"Cookie": "session=fixture"}, None),
                client.calls,
            )

    def test_disabling_auto_grouping_keeps_another_accounts_staged_work(self) -> None:
        # The journal is one store-wide list.  Turning the layout off for one
        # account restores that account's rows; a second account's staged
        # create made while the switch was on is not this switch's to drop.
        client = RelayMutationHTTPClient(
            {
                "/api/v1/user/profile": {"data": {"balance": 4.5}},
                "/api/v1/keys?page=1&page_size=100": {
                    "data": {"items": [{"id": "key-one", "name": "old", "status": "active", "key": "replace-secret", "group_id": 2, "group": {"name": "Balanced"}}]}
                },
                "/api/v1/groups/available": {"data": [{"id": 2, "name": "Balanced", "rate_multiplier": 1.25}]},
                "/api/v1/groups/rates": {"data": {}},
                "/api/v1/channels/available": {"data": [{"platforms": [{"supported_models": ["model-test"]}]}]},
            }
        )
        with tempfile.TemporaryDirectory() as directory:
            domain = RelayAccountsDomain(directory, http_client=client)
            first = domain.dispatch(
                "account.add",
                {"type": "sub2api", "label": "First", "origin": "https://first.example.test"},
            )["accounts"][0]
            second = domain.dispatch(
                "account.add",
                {"type": "sub2api", "label": "Second", "origin": "https://second.example.test"},
            )["accounts"][-1]
            for account in (first, second):
                domain.accept_login_result(account["id"], username="person@example.test", cookie="session=fixture")
                domain.refresh_resources(account["id"])
            domain.dispatch("api_key.set_auto_grouping", {"account_id": first["id"], "enabled": True})
            domain.dispatch("api_key.create", {"account_id": second["id"], "name": "Second key"})
            self.assertIn(
                "api_key_create",
                [operation["kind"] for operation in domain.prepare_apply()["operations"]],
            )

            domain.dispatch("api_key.set_auto_grouping", {"account_id": first["id"], "enabled": False})

            prepared = domain.prepare_apply()
            self.assertEqual(
                ["api_key_create"],
                [operation["kind"] for operation in prepared["operations"]],
            )
            self.assertEqual(1, len(prepared["operations"]))

    def test_auto_grouping_rehomes_a_key_whose_group_was_renamed(self) -> None:
        """A renamed group is a re-homed key, not a deleted and recreated one.

        On a New API station a group's identifier *is* its name, so renaming a
        group leaves every key that served it naming a group the station no
        longer offers.  Reading that as "this key's group is gone" and answering
        with a delete plus a create stages the layout the user asked for while
        destroying the key: the resource id is the identity a provider slot
        binds, so the slot is left pointing at a key the station no longer
        serves — the pane reads a dangling key, its routes never get the group's
        multiplier, and the credential the station issued for that group is
        thrown away for a new one.
        """

        client = RelayMutationHTTPClient(
            {
                "/api/user/models": {"data": ["gpt-test"]},
                "/api/user/self/groups": {
                    "data": {
                        "Claude Max（禁蒸馏）": {"ratio": 1.05},
                        "福利国模": {"ratio": 0.1},
                    }
                },
                "/api/token/?p=1&size=100": {
                    "data": {
                        "items": [
                            {"id": 1, "name": "Claude Max", "status": 1, "key": "replace-renamed", "group": "Claude Max"},
                            {"id": 2, "name": "福利国模", "status": 1, "key": "replace-kept", "group": "福利国模"},
                            {"id": 3, "name": "retired", "status": 1, "key": "replace-retired", "group": "已下线"},
                        ]
                    }
                },
                "/api/user/self": {"data": {"quota": 500_000}},
                "/api/status": {"data": {"quota_per_unit": 500_000}},
            }
        )
        with tempfile.TemporaryDirectory() as directory:
            domain = RelayAccountsDomain(directory, http_client=client)
            account = domain.dispatch(
                "account.add",
                {"type": "newapi", "label": "Relay", "origin": "https://relay.example.test"},
            )["accounts"][0]
            domain.accept_login_result(account["id"], username="person", access_token="replace-token")
            domain.refresh_resources(account["id"])

            aligned = domain.dispatch(
                "api_key.set_auto_grouping",
                {"account_id": account["id"], "enabled": True},
            )["accounts"][0]

            # The group's key is the same key: its id survives, and it now
            # serves the group under the group's own name.
            rehomed = next(item for item in aligned["resources"] if item["id"] == "newapi-1")
            self.assertEqual("Claude Max（禁蒸馏）", rehomed["name"])
            self.assertEqual("Claude Max（禁蒸馏）", rehomed["group_id"])
            # No key was created for it.
            self.assertFalse(any(
                resource["id"].startswith("pending-") for resource in aligned["resources"]
            ))
            prepared = domain.prepare_apply()
            self.assertNotIn("api_key_create", [operation["kind"] for operation in prepared["operations"]])
            self.assertEqual(
                {"api_key_set_group", "api_key_update"},
                {
                    operation["kind"]
                    for operation in prepared["operations"]
                    if operation["resource_id"] == "newapi-1"
                },
            )
            # A group no key of its own was renamed into keeps its key, and the
            # one key that really is under a group the station dropped is the
            # only thing retired.
            self.assertIn("newapi-2", [resource["id"] for resource in aligned["resources"]])
            self.assertEqual(
                ["newapi-3"],
                sorted(operation["resource_id"] for operation in prepared["destructive"]),
            )

    def test_auto_grouping_disable_after_apply_keeps_the_applied_grouping(self) -> None:
        client = RelayMutationHTTPClient(
            {
                "/api/v1/user/profile": {"data": {"balance": 4.5}},
                "/api/v1/keys?page=1&page_size=100": {
                    "data": {
                        "items": [
                            {
                                "id": "key-one",
                                "name": "Balanced",
                                "status": "active",
                                "key": "replace-key",
                                "group_id": 2,
                                "group": {"name": "Balanced"},
                            }
                        ]
                    }
                },
                "/api/v1/groups/available": {
                    "data": [{"id": 2, "name": "Balanced", "rate_multiplier": 1.25}]
                },
                "/api/v1/groups/rates": {"data": {}},
                "/api/v1/channels/available": {"data": [{"platforms": []}]},
                "/v1/models": {"data": {"data": []}},
            }
        )
        with tempfile.TemporaryDirectory() as directory:
            domain = RelayAccountsDomain(directory, http_client=client)
            account = domain.dispatch(
                "account.add",
                {"type": "sub2api", "label": "Relay", "origin": "https://relay.example.test"},
            )["accounts"][0]
            domain.accept_login_result(account["id"], username="person@example.test", cookie="session=fixture")
            domain.refresh_resources(account["id"])

            domain.dispatch(
                "api_key.set_auto_grouping",
                {"account_id": account["id"], "enabled": True},
            )
            domain.apply()
            applied = domain.snapshot()["accounts"][0]
            self.assertTrue(applied["auto_grouping"])

            disabled = domain.dispatch(
                "api_key.set_auto_grouping",
                {"account_id": account["id"], "enabled": False},
            )["accounts"][0]
            self.assertFalse(disabled["auto_grouping"])
            self.assertEqual(applied["resources"], disabled["resources"])
            self.assertEqual(applied["groups"], disabled["groups"])

    def test_auto_grouping_survives_a_refresh_after_a_new_upstream_group(self) -> None:
        """A group the station just added is synced, not wedged by the sheet's own read.

                自动分组 stages two kinds of work around a new upstream group: a
        create for the group that owns no key yet, and a retirement for every
        key whose group the station dropped.  The pane reads the station again
        before it ever applies — the mount probe, 刷新, the alignment interval,
        and 分组管理 opening all do — and that read used to erase the draft row a
        staged create had added while hiding the retired one.  Alignment then saw
        the group as still unowned and staged a *second* create for it on every
        pass, and the retirement's target was gone from the account while the
        journal still had to call the station for it, so Apply refused the whole
        draft with ``resource_unavailable``.  Nothing about that refusal can be
        fixed from the pane: the switch stays on, the new group's key is never
        created, and the key of the dropped group is never retired.
        """

        class Station(RelayMutationHTTPClient):
            def __init__(self) -> None:
                super().__init__({})
                self.keys = [
                    {"id": "key-keep", "name": "Balanced", "status": "active", "key": "replace-keep", "group_id": 2, "group": {"name": "Balanced"}},
                    {"id": "key-dead", "name": "Removed", "status": "active", "key": "replace-dead", "group_id": 99, "group": {"name": "Removed"}},
                ]
                self.groups = [{"id": 2, "name": "Balanced", "rate_multiplier": 1.0}]

            def json(self, origin: str, path: str, *, headers: dict[str, str]) -> object:
                if path == "/api/v1/user/profile":
                    return {"data": {"balance": 4.5}}
                if path.startswith("/api/v1/keys"):
                    return {"data": {"items": [dict(item) for item in self.keys]}}
                if path == "/api/v1/groups/available":
                    return {"data": [dict(item) for item in self.groups]}
                if path == "/api/v1/groups/rates":
                    return {"data": {}}
                return super().json(origin, path, headers=headers)

            def post(self, origin: str, path: str, *, headers: dict[str, str], body: dict[str, object] | None = None) -> object:
                payload = super().post(origin, path, headers=headers, body=body)
                # A real station answers a create with the row it just made, and
                # lists it from then on; reconciliation reads that back.
                created = {"id": "key-new", "name": str((body or {}).get("name", "")), "status": "active", "key": "replace-new", "group_id": None}
                self.keys.append(created)
                return {"success": True, "data": {"id": "key-new"}}

            def delete(self, origin: str, path: str, *, headers: dict[str, str]) -> object:
                payload = super().delete(origin, path, headers=headers)
                removed = path.rsplit("/", 1)[-1]
                self.keys = [item for item in self.keys if str(item["id"]) != removed]
                return payload

            def put(self, origin: str, path: str, *, headers: dict[str, str], body: dict[str, object] | None = None) -> object:
                payload = super().put(origin, path, headers=headers, body=body)
                # The create's own metadata (its group, then its name) lands on
                # the row the station just made, and reconciliation reads it back.
                target = path.rsplit("/", 1)[-1]
                for item in self.keys:
                    if str(item["id"]) != target:
                        continue
                    for field in ("name", "group_id", "status"):
                        if body and field in body:
                            item[field] = body[field]
                return payload

        client = Station()
        with tempfile.TemporaryDirectory() as directory:
            domain = RelayAccountsDomain(directory, http_client=client)
            account = domain.dispatch(
                "account.add",
                {"type": "sub2api", "label": "Relay", "origin": "https://relay.example.test"},
            )["accounts"][0]
            domain.accept_login_result(account["id"], username="person@example.test", cookie="session=fixture")
            domain.refresh_resources(account["id"])
            domain.dispatch(
                "api_key.set_auto_grouping",
                {"account_id": account["id"], "enabled": True},
            )

            # The station adds a group.  Every read from here is the pane's own.
            client.groups.append({"id": 9, "name": "NewGroup", "rate_multiplier": 0.5})

            def align() -> list[str]:
                domain.refresh_resources(account["id"])
                snapshot = domain.dispatch(
                    "api_key.auto_group_align",
                    {"account_id": account["id"]},
                )["accounts"][0]
                return [resource["name"] for resource in snapshot["resources"]]

            self.assertEqual(["Balanced", "NewGroup"], align())
            # A second pass is a derivation, not an accumulation: the group owns
            # the key the first pass staged, so no second create is filed for it.
            self.assertEqual(["Balanced", "NewGroup"], align())
            self.assertEqual(
                ["NewGroup"],
                [
                    operation["changes"]["name"]
                    for operation in domain._pending_operations
                    if operation["kind"] == "api_key_create"
                ],
            )
            # The retired key is hidden from the sheet, and Apply still stages,
            # performs, and reconciles its deletion by the id the journal holds.
            prepared = domain.prepare_apply()
            self.assertTrue(prepared["ready"], prepared["issues"])
            self.assertEqual(
                ["sub2api-key-dead"],
                [operation["resource_id"] for operation in prepared["destructive"]],
            )
            applied = domain.apply()
            self.assertEqual("applied", applied["status"], applied["issues"])
            self.assertIn(
                ("DELETE", "/api/v1/keys/key-dead", "https://relay.example.test", {"Cookie": "session=fixture"}, None),
                client.calls,
            )
            # The create states the group it is minted for.  A sub2api create
            # that named only the key left every automatically-grouped key filed
            # under 无分组 on the station (measured on ai.api-server.cc,
            # 2026-12-10: fourteen creates, fourteen ungrouped keys), so the
            # one-key-per-group layout was never reached.
            self.assertIn(
                ("POST", "/api/v1/keys", "https://relay.example.test", {"Cookie": "session=fixture"}, {"name": "NewGroup", "group_id": 9}),
                client.calls,
            )

    def test_auto_grouping_without_station_groups_keeps_every_key(self) -> None:
        """An unknown group list is not a layout, so nothing is staged to delete."""

        client = RelayMutationHTTPClient(
            {
                "/api/v1/user/profile": {"data": {"balance": 4.5}},
                "/api/v1/keys?page=1&page_size=100": {
                    "data": {
                        "items": [
                            {
                                "id": "key-ungrouped",
                                "name": "old-ungrouped",
                                "status": "active",
                                "key": "replace-ungrouped",
                            }
                        ]
                    }
                },
                "/api/v1/groups/available": {"data": []},
                "/api/v1/groups/rates": {"data": {}},
                "/api/v1/channels/available": {"data": [{"platforms": [{"supported_models": ["model-test"]}]}]},
            }
        )
        with tempfile.TemporaryDirectory() as directory:
            domain = RelayAccountsDomain(directory, http_client=client)
            account = domain.dispatch(
                "account.add",
                {"type": "sub2api", "label": "Relay", "origin": "https://relay.example.test"},
            )["accounts"][0]
            domain.accept_login_result(account["id"], username="person@example.test", cookie="session=fixture")
            domain.refresh_resources(account["id"])
            self.assertEqual([], domain.snapshot()["accounts"][0]["groups"])

            snapshot = domain.dispatch(
                "api_key.set_auto_grouping",
                {"account_id": account["id"], "enabled": True},
            )["accounts"][0]
            # The switch still applies, but a key list without groups keeps
            # every key instead of reading the missing groups as "ungrouped".
            self.assertTrue(snapshot["auto_grouping"])
            self.assertEqual(["sub2api-key-ungrouped"], [resource["id"] for resource in snapshot["resources"]])
            self.assertEqual([], domain.prepare_apply()["destructive"])
            self.assertEqual([], client.calls)

            aligned = domain.dispatch("api_key.auto_group_align", {"account_id": account["id"]})["accounts"][0]
            self.assertEqual(["sub2api-key-ungrouped"], [resource["id"] for resource in aligned["resources"]])
            self.assertEqual([], domain.prepare_apply()["destructive"])

    def test_disabled_keys_remain_visible_but_cannot_be_imported(self) -> None:
        client = RelayMutationHTTPClient(
            {
                "/api/user/models": {"data": ["gpt-test"]},
                "/api/user/self/groups": {"data": {"default": {"ratio": 1}}},
                "/api/token/?p=1&size=100": {
                    "data": {"items": [{"id": 7, "name": "disabled-key", "status": 2, "key": "replace-secret"}]}
                },
            }
        )
        with tempfile.TemporaryDirectory() as directory:
            domain = RelayAccountsDomain(directory, http_client=client)
            account = domain.dispatch(
                "account.add",
                {"type": "newapi", "label": "Relay", "origin": "https://relay.example.test"},
            )["accounts"][0]
            domain.accept_login_result(account["id"], username="person", cookie="session=fixture")

            refreshed = domain.refresh_resources(account["id"])

            self.assertEqual("ready", refreshed["resource_status"])
            self.assertEqual([False], [item["enabled"] for item in refreshed["resources"]])
            # The refusal comes before any provider is consulted, so the
            # placeholder stands in for a providers domain that must not be
            # reached at all.
            with self.assertRaisesRegex(RelayAccountsError, "Enable the selected relay API resource"):
                domain.import_resources(account["id"], ["newapi-7"], object())
            self.assertEqual(
                "sk-replace-generated-secret",
                domain.trusted_secret_value("api_key", f"{account['id']}:newapi-7"),
            )
            self.assertNotIn("replace-generated-secret", json.dumps(domain.snapshot()))

    def test_plaintext_relay_key_read_uses_the_native_only_capability_contract(self) -> None:
        client = RelayMutationHTTPClient(
            {
                "/api/user/models": {"data": ["gpt-test"]},
                "/api/user/self/groups": {"data": {"default": {"ratio": 1}}},
                "/api/token/?p=1&size=100": {
                    "data": {"items": [{"id": 7, "name": "visible-key", "status": 1, "key": "replace-secret"}]}
                },
            }
        )
        with tempfile.TemporaryDirectory() as directory:
            domain = RelayAccountsDomain(directory, http_client=client)
            account = domain.dispatch(
                "account.add",
                {"type": "newapi", "label": "Relay", "origin": "https://relay.example.test"},
            )["accounts"][0]
            domain.accept_login_result(account["id"], username="person", cookie="session=fixture")
            domain.refresh_resources(account["id"])
            core = CoreStore(domains=[domain])
            target = f"{account['id']}:newapi-7"

            descriptor = core.trusted_secret_descriptor("relay_accounts", "api_key", target)
            self.assertTrue(descriptor["present"])
            self.assertEqual(
                "sk-replace-generated-secret",
                core.trusted_secret_value("relay_accounts", "api_key", target, revision=int(descriptor["revision"])),
            )
            self.assertNotIn("replace-generated-secret", json.dumps(core.snapshot()))
    def test_a_newapi_key_for_a_group_is_created_in_that_group(self) -> None:
        """The create request states the group, or the key lands ungrouped.

        A New API token carries its group as a plain top-level field, and the
        station's own column defaults to the empty string when the create omits
        it.  A key created for a group without that field is therefore filed
        under no group at all — which is exactly the key that never shows up
        under the group it was created for after 自动分组 relayouts the account.
        """

        token = {
            "id": 7,
            "name": "old-name",
            "status": 1,
            "key": "replace-secret",
            "expired_time": -1,
            "remain_quota": 0,
            "unlimited_quota": True,
            "model_limits_enabled": False,
            "model_limits": "",
            "allow_ips": "",
            "group": "default",
            "cross_group_retry": False,
        }
        client = RelayMutationHTTPClient(
            {
                "/api/user/models": {"data": ["gpt-test"]},
                "/api/user/self/groups": {"data": {"default": {"ratio": 1}, "premium": {"ratio": 2}}},
                "/api/token/?p=1&size=100": {"data": {"items": [token]}},
                "/api/token/7": {"data": token},
            }
        )
        with tempfile.TemporaryDirectory() as directory:
            domain = RelayAccountsDomain(directory, http_client=client)
            account = domain.dispatch(
                "account.add",
                {"type": "newapi", "label": "Relay", "origin": "https://relay.example.test"},
            )["accounts"][0]
            domain.accept_login_result(account["id"], username="person", cookie="session=fixture")
            domain.refresh_resources(account["id"])

            # The refresh is where the station's key values are read and
            # cached; creating a key stages locally and reaches the station
            # only through Apply.
            staged_from = len(client.calls)
            domain.dispatch(
                "api_key.create",
                {"account_id": account["id"], "name": "premium", "group_id": "premium", "enabled": True},
            )
            self.assertEqual(staged_from, len(client.calls))
            prepared = domain.prepare_apply()
            self.assertTrue(prepared["ready"])
            domain.execute_pending_operations(prepared, phase="non_destructive")

            create = next(call for call in client.calls if call[0] == "POST" and call[1] == "/api/token/")
            self.assertEqual(
                {"name": "premium", "unlimited_quota": True, "group": "premium"},
                create[4],
            )
            # The station's own automatic grouping is the user's own
            # configuration: this app creates an ordinary grouped key and never
            # writes the candidate list or the cross-group retry flag, so the
            # body stays pinned to exactly these three fields.


    def test_auto_grouping_does_not_refill_a_group_whose_key_is_being_retired(self) -> None:
        """A retirement is not an empty group.

        The sheet hides a key the moment its retirement is staged, so a later
        station read shows that key's group with no resource naming it.  That
        is the state alignment used to read as "this group has no key" and fill
        with a fresh create: one cleanup pass then produced two keys for the
        group, the next pass retired one of them and created a third, and the
        provider slots bound to each generation were left behind.  The staged
        delete now carries the group it frees, and alignment waits for Apply
        instead of minting a replacement beside it.
        """

        class Station(RelayMutationHTTPClient):
            def __init__(self) -> None:
                super().__init__({})
                self.keys = [
                    {"id": "key-one", "name": "One", "status": "active", "key": "replace-one", "group_id": 1, "group": {"name": "One"}},
                    {"id": "key-two", "name": "Two", "status": "active", "key": "replace-two", "group_id": 2, "group": {"name": "Two"}},
                ]
                self.groups = [
                    {"id": 1, "name": "One", "rate_multiplier": 1.0},
                    {"id": 2, "name": "Two", "rate_multiplier": 2.0},
                ]

            def json(self, origin: str, path: str, *, headers: dict[str, str]) -> object:
                if path == "/api/v1/user/profile":
                    return {"data": {"balance": 4.5}}
                if path.startswith("/api/v1/keys"):
                    return {"data": {"items": [dict(item) for item in self.keys]}}
                if path == "/api/v1/groups/available":
                    return {"data": [dict(item) for item in self.groups]}
                if path == "/api/v1/groups/rates":
                    return {"data": {}}
                return super().json(origin, path, headers=headers)

            def post(
                self,
                origin: str,
                path: str,
                *,
                headers: dict[str, str],
                body: dict[str, object] | None = None,
            ) -> object:
                payload = super().post(origin, path, headers=headers, body=body)
                created = {
                    "id": f"key-new-{len(self.keys)}",
                    "name": str((body or {}).get("name", "")),
                    "status": "active",
                    "key": "replace-new",
                    "group_id": None,
                }
                self.keys.append(created)
                return {"success": True, "data": {"id": created["id"]}}

            def put(
                self,
                origin: str,
                path: str,
                *,
                headers: dict[str, str],
                body: dict[str, object] | None = None,
            ) -> object:
                payload = super().put(origin, path, headers=headers, body=body)
                target = path.rsplit("/", 1)[-1]
                for item in self.keys:
                    if str(item["id"]) != target:
                        continue
                    for field in ("name", "group_id", "status"):
                        if body and field in body:
                            item[field] = body[field]
                return payload

            def delete(self, origin: str, path: str, *, headers: dict[str, str]) -> object:
                payload = super().delete(origin, path, headers=headers)
                removed = path.rsplit("/", 1)[-1]
                self.keys = [item for item in self.keys if str(item["id"]) != removed]
                return payload

        client = Station()
        with tempfile.TemporaryDirectory() as directory:
            domain = RelayAccountsDomain(directory, http_client=client)
            account = domain.dispatch(
                "account.add",
                {"type": "sub2api", "label": "Relay", "origin": "https://relay.example.test"},
            )["accounts"][0]
            domain.accept_login_result(account["id"], username="person@example.test", cookie="session=fixture")
            domain.refresh_resources(account["id"])

            domain.dispatch(
                "api_key.delete",
                {"account_id": account["id"], "resource_id": "sub2api-key-two", "dependency_policy": "delete_models"},
            )
            removal = next(
                operation
                for operation in domain._pending_operations
                if operation["kind"] == "api_key_delete"
            )
            # The group travels with the retirement: once the refresh hides the
            # row, this is the only durable record of what the delete frees.
            self.assertEqual("2", removal["changes"]["group_id"])

            # The read the pane pays for on 刷新 / mount hides the retired row.
            refreshed = domain.refresh_resources(account["id"])
            self.assertEqual(
                ["sub2api-key-one"],
                [resource["id"] for resource in refreshed["resources"]],
            )

            aligned = domain.dispatch(
                "api_key.set_auto_grouping",
                {"account_id": account["id"], "enabled": True},
            )["accounts"][0]
            self.assertEqual([], [
                operation
                for operation in domain._pending_operations
                if operation["kind"] == "api_key_create"
            ])
            # Alignment is a derivation, not an accumulation: the periodic pass
            # after another read stages nothing new either.
            domain.refresh_resources(account["id"])
            domain.dispatch("api_key.auto_group_align", {"account_id": account["id"]})
            self.assertEqual([], [
                operation
                for operation in domain._pending_operations
                if operation["kind"] == "api_key_create"
            ])
            self.assertIn(
                "sub2api-key-two",
                [operation["resource_id"] for operation in domain.prepare_apply()["destructive"]],
            )

            applied = domain.apply()
            self.assertEqual("applied", applied["status"], applied["issues"])
            # The retirement landed, so the group is genuinely empty now and the
            # standing layout fills it with exactly one key.
            domain.refresh_resources(account["id"])
            refilled = domain.dispatch(
                "api_key.auto_group_align",
                {"account_id": account["id"]},
            )["accounts"][0]
            creates = [
                operation
                for operation in domain._pending_operations
                if operation["kind"] == "api_key_create"
            ]
            self.assertEqual(1, len(creates))
            self.assertEqual("2", creates[0]["changes"]["group_id"])
            self.assertEqual(
                ["One", "Two"],
                sorted(resource["name"] for resource in refilled["resources"]),
            )



    def test_a_create_names_the_group_it_is_minted_for(self) -> None:
        """A sub2api create states its group, because the layout is made of it.

        The station's own console posts `{name, group_id}` to `/api/v1/keys`.
        A create that named only the key left every key 自动分组 minted filed
        under 无分组: measured on ai.api-server.cc (2026-12-10), the layout
        created fourteen keys named after their groups and the station listed
        all fourteen as ungrouped, so the one-key-per-group layout was never
        reached and each key's own `/v1/models` answered with the station's
        union instead of its group's catalog.
        """

        client = RelayMutationHTTPClient(
            {
                "/api/v1/user/profile": {"data": {"balance": 4.5}},
                "/api/v1/keys?page=1&page_size=100": {"data": {"items": []}},
                "/api/v1/groups/available": {"data": [{"id": 7, "name": "kimi", "rate_multiplier": 0.43}]},
                "/api/v1/groups/rates": {"data": {}},
                "/api/v1/channels/available": {"data": [{"platforms": []}]},
            }
        )
        with tempfile.TemporaryDirectory() as directory:
            domain = RelayAccountsDomain(directory, http_client=client)
            account = domain.dispatch(
                "account.add",
                {"type": "sub2api", "label": "Relay", "origin": "https://relay.example.test"},
            )["accounts"][0]
            domain.accept_login_result(account["id"], username="person@example.test", cookie="session=fixture")
            domain.refresh_resources(account["id"])
            domain.dispatch(
                "api_key.set_auto_grouping",
                {"account_id": account["id"], "enabled": True},
            )
            domain.apply()
            posts = [call for call in client.calls if call[0] == "POST" and call[1] == "/api/v1/keys"]
            self.assertEqual(1, len(posts))
            self.assertEqual({"name": "kimi", "group_id": 7}, posts[0][4])

    def test_a_refused_create_is_not_minted_again_on_every_pass(self) -> None:
        """One refusal is one journal row, not one new key per pass.

        A station that is rate limiting (ai.api-server.cc answers
        `429 API_KEY_CREATE_RATE_LIMITED` / `403 API_KEY_CREATE_BANNED` once an
        account has made too many) turns the staged create into a row awaiting
        reconciliation.  Every later alignment pass reads the group as still
        unowned — the publish never landed, so the station reports nothing —
        and used to mint another key for it.  Measured on that station
        (2026-12-10), one sign-in with 自动分组 on left sixty-one journal rows
        for twenty-four groups, fourteen of them holding four pending creates
        for the same group.
        """

        class Station(RelayMutationHTTPClient):
            """Two groups, no keys, and a create endpoint that refuses."""

            def __init__(self) -> None:
                super().__init__({})
                self.posts = 0

            def json(self, origin: str, path: str, *, headers: dict[str, str]) -> object:
                if path == "/api/v1/user/profile":
                    return {"data": {"balance": 4.5}}
                if path.startswith("/api/v1/keys"):
                    return {"data": {"items": []}}
                if path == "/api/v1/groups/available":
                    return {"data": [
                        {"id": 1, "name": "One", "rate_multiplier": 1.0},
                        {"id": 2, "name": "Two", "rate_multiplier": 2.0},
                    ]}
                if path == "/api/v1/groups/rates":
                    return {"data": {}}
                if path == "/api/v1/channels/available":
                    return {"data": [{"platforms": []}]}
                raise AssertionError(f"unexpected relay path: {path}")

            def post(self, origin: str, path: str, *, headers: dict[str, str], body: dict[str, object] | None = None) -> object:
                self.posts += 1
                raise RelayAccountsError("Relay request was rejected")

        client = Station()
        with tempfile.TemporaryDirectory() as directory:
            domain = RelayAccountsDomain(directory, http_client=client)
            account = domain.dispatch(
                "account.add",
                {"type": "sub2api", "label": "Relay", "origin": "https://relay.example.test"},
            )["accounts"][0]
            domain.accept_login_result(account["id"], username="person@example.test", cookie="session=fixture")
            domain.refresh_resources(account["id"])
            domain.dispatch(
                "api_key.set_auto_grouping",
                {"account_id": account["id"], "enabled": True},
            )

            def creates() -> list[str]:
                return sorted(
                    operation["changes"]["name"]
                    for operation in domain._pending_operations
                    if operation["kind"] == "api_key_create"
                )

            self.assertEqual(["One", "Two"], creates())
            # The station refuses, so its key list still reports nothing; the
            # read the pane pays for, the interval's alignment, and the switch
            # being saved again must not answer that with a second key per group.
            for _ in range(3):
                domain.apply()
                domain.refresh_resources(account["id"])
                domain.dispatch("api_key.auto_group_align", {"account_id": account["id"]})
                domain.dispatch("api_key.set_auto_grouping", {"account_id": account["id"], "enabled": True})
                self.assertEqual(["One", "Two"], creates())

    def test_one_pass_does_not_spend_the_stations_whole_create_budget(self) -> None:
        """A first layout sends a small serial batch, not one POST per group.

        A station mints keys under a budget of its own: the upstream limit is 60
        per hour, and a sub2api fork bans the account once its own count is
        spent.  One pass used to send every staged create, so a first automatic
        layout of twenty-four groups fired twenty-four POSTs in a couple of
        seconds — measured on ai.api-server.cc (2026-12-10) as ten keys in
        fourteen seconds, then 429 `API_KEY_CREATE_RATE_LIMITED`, then
        `API_KEY_CREATE_BANNED`. The serial batch stays below that observed
        threshold and leaves remaining creates staged for a later pass.
        """

        group_count = MAX_CREATES_PER_APPLY * 3
        groups = [{"id": index + 1, "name": f"G{index + 1}", "rate_multiplier": 1.0} for index in range(group_count)]

        class Station(RelayMutationHTTPClient):
            """Every group exists, none has a key, and creates are counted."""

            def __init__(self) -> None:
                super().__init__({})
                self.created: list[str] = []

            def json(self, origin: str, path: str, *, headers: dict[str, str]) -> object:
                if path == "/api/v1/user/profile":
                    return {"data": {"balance": 4.5}}
                if path.startswith("/api/v1/keys"):
                    return {"data": {"items": []}}
                if path == "/api/v1/groups/available":
                    return {"data": groups}
                if path == "/api/v1/groups/rates":
                    return {"data": {}}
                if path == "/api/v1/channels/available":
                    return {"data": [{"platforms": []}]}
                raise AssertionError(f"unexpected relay path: {path}")

            def post(self, origin: str, path: str, *, headers: dict[str, str], body: dict[str, object] | None = None) -> object:
                if path == "/api/v1/keys":
                    self.created.append(str((body or {}).get("name", "")))
                    return {"data": {"id": 1000 + len(self.created)}}
                return {"success": True}

        client = Station()
        with tempfile.TemporaryDirectory() as directory:
            domain = RelayAccountsDomain(directory, http_client=client)
            account = domain.dispatch(
                "account.add",
                {"type": "sub2api", "label": "Relay", "origin": "https://relay.example.test"},
            )["accounts"][0]
            domain.accept_login_result(account["id"], username="person@example.test", cookie="session=fixture")
            domain.refresh_resources(account["id"])
            domain.dispatch("api_key.set_auto_grouping", {"account_id": account["id"], "enabled": True})
            domain.dispatch("api_key.auto_group_align", {"account_id": account["id"]})

            domain.apply()
            # One pass sends the serial ceiling and no more; the rest stay staged.
            self.assertEqual(MAX_CREATES_PER_APPLY, len(client.created), client.created)
            staged = [
                operation for operation in domain._pending_operations
                if operation["kind"] == "api_key_create" and operation["state"] == "staged"
            ]
            self.assertEqual(group_count - MAX_CREATES_PER_APPLY, len(staged))

    def test_a_create_the_station_refuses_stops_the_batch(self) -> None:
        """A rate limit or a ban ends the pass instead of spending the budget.

        The station answered, and said no.  Sending the remaining creates meets
        the same refusal, and a fork counts every one of those attempts against
        the account — which is how one refusal became 61 journaled creates and
        the ban that followed.  The batch therefore stops at the first refusal,
        keeps the rest staged, and reports the station's own reason.
        """

        groups = [{"id": index + 1, "name": f"G{index + 1}", "rate_multiplier": 1.0} for index in range(4)]

        class Station(RelayMutationHTTPClient):
            """A station whose create endpoint answers 429, then a ban."""

            def __init__(self, code: str) -> None:
                super().__init__({})
                self.code = code
                self.attempts = 0

            def json(self, origin: str, path: str, *, headers: dict[str, str]) -> object:
                if path == "/api/v1/user/profile":
                    return {"data": {"balance": 4.5}}
                if path.startswith("/api/v1/keys"):
                    return {"data": {"items": []}}
                if path == "/api/v1/groups/available":
                    return {"data": groups}
                if path == "/api/v1/groups/rates":
                    return {"data": {}}
                if path == "/api/v1/channels/available":
                    return {"data": [{"platforms": []}]}
                raise AssertionError(f"unexpected relay path: {path}")

            def post(self, origin: str, path: str, *, headers: dict[str, str], body: dict[str, object] | None = None) -> object:
                if path == "/api/v1/keys":
                    self.attempts += 1
                    raise RelayOperationRefusedError(self.code, retry_after=30.0 if self.code.endswith("RATE_LIMITED") else 0.0)
                return {"success": True}

        for code, issue_code in (
            ("API_KEY_CREATE_RATE_LIMITED", "relay_create_rate_limited"),
            ("API_KEY_CREATE_BANNED", "relay_create_banned"),
        ):
            client = Station(code)
            with tempfile.TemporaryDirectory() as directory:
                domain = RelayAccountsDomain(directory, http_client=client)
                account = domain.dispatch(
                    "account.add",
                    {"type": "sub2api", "label": "Relay", "origin": "https://relay.example.test"},
                )["accounts"][0]
                domain.accept_login_result(account["id"], username="person@example.test", cookie="session=fixture")
                domain.refresh_resources(account["id"])
                domain.dispatch("api_key.set_auto_grouping", {"account_id": account["id"], "enabled": True})
                domain.dispatch("api_key.auto_group_align", {"account_id": account["id"]})

                result = domain.apply()
                # Exactly one POST: the refusal ended the batch.
                self.assertEqual(1, client.attempts, f"{code} kept sending")
                self.assertIn(issue_code, [issue["code"] for issue in result.get("issues", [])])
                # Nothing was created.  The creates the batch never reached are
                # still staged, because the pass stopped before them; the one
                # the station refused is finished, because a refusal is an
                # answer and there is nothing about it left to reconcile.
                # Neither is `local_pending`: that state means "the station may
                # have made it", and the station said it did not.
                staged = [
                    operation for operation in domain._pending_operations
                    if operation["kind"] == "api_key_create" and operation["state"] == "staged"
                ]
                refused_entry = [
                    operation for operation in domain._pending_operations
                    if operation["kind"] == "api_key_create" and operation["state"] == "failed"
                ]
                # Every create this batch owned is finished, not just the one
                # that met the refusal: the rest ask the same station the same
                # question and would get the same answer.  They have already
                # left the journal, because `apply()` finalizes a failed
                # operation -- which is the whole point of calling it failed.
                self.assertEqual([], staged, f"{code} kept creates staged after a refusal")
                self.assertEqual([], refused_entry, f"{code} kept a refusal in the journal")
                self.assertEqual(
                    [],
                    [operation for operation in domain._pending_operations
                     if operation["kind"] == "api_key_create"
                     and operation["state"] not in {"staged", "failed"}],
                    f"{code} left a create marked as possibly-created",
                )
                # The account now waits, so the next unattended pass does not
                # walk back into the same refusal.
                self.assertGreater(domain.create_refusal_seconds(account["id"]), 0)
                # A ban has no window, so it is stamped far past a rate limit.
                expected = CREATE_BANNED_SECONDS if code.endswith("BANNED") else 30.0
                self.assertAlmostEqual(expected, domain.create_refusal_seconds(account["id"]), delta=5.0)

    def test_a_second_pass_respects_the_stations_refusal_window(self) -> None:
        """The unattended alignment does not re-ask inside the stated window."""

        groups = [{"id": index + 1, "name": f"G{index + 1}", "rate_multiplier": 1.0} for index in range(3)]

        class Station(RelayMutationHTTPClient):
            def __init__(self) -> None:
                super().__init__({})
                self.attempts = 0

            def json(self, origin: str, path: str, *, headers: dict[str, str]) -> object:
                if path == "/api/v1/user/profile":
                    return {"data": {"balance": 4.5}}
                if path.startswith("/api/v1/keys"):
                    return {"data": {"items": []}}
                if path == "/api/v1/groups/available":
                    return {"data": groups}
                if path == "/api/v1/groups/rates":
                    return {"data": {}}
                if path == "/api/v1/channels/available":
                    return {"data": [{"platforms": []}]}
                raise AssertionError(f"unexpected relay path: {path}")

            def post(self, origin: str, path: str, *, headers: dict[str, str], body: dict[str, object] | None = None) -> object:
                if path == "/api/v1/keys":
                    self.attempts += 1
                    raise RelayOperationRefusedError("API_KEY_CREATE_RATE_LIMITED", retry_after=600.0)
                return {"success": True}

        client = Station()
        with tempfile.TemporaryDirectory() as directory:
            domain = RelayAccountsDomain(directory, http_client=client)
            account = domain.dispatch(
                "account.add",
                {"type": "sub2api", "label": "Relay", "origin": "https://relay.example.test"},
            )["accounts"][0]
            domain.accept_login_result(account["id"], username="person@example.test", cookie="session=fixture")
            domain.refresh_resources(account["id"])
            domain.dispatch("api_key.set_auto_grouping", {"account_id": account["id"], "enabled": True})
            domain.dispatch("api_key.auto_group_align", {"account_id": account["id"]})

            domain.apply()
            self.assertEqual(1, client.attempts)
            # The thirty-minute alignment runs again inside the stated window.
            domain.dispatch("api_key.auto_group_align", {"account_id": account["id"]})
            domain.apply()
            self.assertEqual(1, client.attempts, "the refusal window was ignored")
            # A person asking again clears the wait, so a lifted ban is not
            # waited out on a guess this app made.
            domain.clear_create_refusal(account["id"])
            self.assertEqual(0.0, domain.create_refusal_seconds(account["id"]))

    def test_a_create_the_station_never_takes_is_given_up_on(self) -> None:
        """A journal that never drains is not caution, it is a stuck app.

        A create whose response was lost may have landed, so it waits for a read
        to say.  A station that refuses to accept the same create again and
        again is a different answer, and this one has an end: after a few sends
        the operation is finished, reported once, and leaves the journal.
        Measured on ai.api-server.cc (2026-12-10) as eighty entries that
        survived every later Apply and blocked unrelated edits.
        """

        class Station(RelayMutationHTTPClient):
            def __init__(self) -> None:
                super().__init__({})
                self.attempts = 0

            def json(self, origin: str, path: str, *, headers: dict[str, str]) -> object:
                if path == "/api/v1/user/profile":
                    return {"data": {"balance": 4.5}}
                if path.startswith("/api/v1/keys"):
                    return {"data": {"items": []}}
                if path == "/api/v1/groups/available":
                    return {"data": [{"id": 1, "name": "One", "rate_multiplier": 1.0}]}
                if path == "/api/v1/groups/rates":
                    return {"data": {}}
                if path == "/api/v1/channels/available":
                    return {"data": [{"platforms": []}]}
                raise AssertionError(f"unexpected relay path: {path}")

            def post(self, origin: str, path: str, *, headers: dict[str, str], body: dict[str, object] | None = None) -> object:
                if path == "/api/v1/keys":
                    self.attempts += 1
                    raise RelayAccountsError("Relay request was rejected")
                return {"success": True}

        client = Station()
        with tempfile.TemporaryDirectory() as directory:
            domain = RelayAccountsDomain(directory, http_client=client)
            account = domain.dispatch(
                "account.add",
                {"type": "sub2api", "label": "Relay", "origin": "https://relay.example.test"},
            )["accounts"][0]
            domain.accept_login_result(account["id"], username="person@example.test", cookie="session=fixture")
            domain.refresh_resources(account["id"])
            domain.dispatch("api_key.set_auto_grouping", {"account_id": account["id"], "enabled": True})

            entries = [
                operation for operation in domain._pending_operations
                if operation["kind"] == "api_key_create"
            ]
            self.assertEqual(1, len(entries))

            # Each pass may try; the journal must never grow, and it must end.
            for _ in range(MAX_OPERATION_SENDS + 2):
                domain.apply()
                self.assertLessEqual(
                    len([o for o in domain._pending_operations if o["kind"] == "api_key_create"]),
                    1,
                    "one group's create became more than one entry",
                )

            # The station refused it repeatedly, so it is finished and gone.
            self.assertEqual(
                [],
                [o for o in domain._pending_operations if o["kind"] == "api_key_create"],
                "a create the station never accepted stayed in the journal",
            )
            # And the station was not asked forever: the pass stopped trying.
            self.assertLessEqual(client.attempts, MAX_OPERATION_SENDS + MAX_CREATE_RECONCILES)

    def test_the_journal_drains_after_the_station_refuses(self) -> None:
        """A refused batch leaves no entry behind once it has been reported.

        The whole point of writing an operation off is that it stops taking up
        room.  A pass that reports a failure but never reaches its own finalize
        is a journal that grows and can never shrink: measured on
        ai.api-server.cc (2026-12-10), eighty entries survived six consecutive
        Applies because each one raised before the finalize that would have
        removed them.
        """

        groups = [{"id": index + 1, "name": f"G{index + 1}", "rate_multiplier": 1.0} for index in range(3)]

        class Station(RelayMutationHTTPClient):
            def __init__(self) -> None:
                super().__init__({})
                self.posts = 0

            def json(self, origin: str, path: str, *, headers: dict[str, str]) -> object:
                if path == "/api/v1/user/profile":
                    return {"data": {"balance": 4.5}}
                if path.startswith("/api/v1/keys"):
                    return {"data": {"items": []}}
                if path == "/api/v1/groups/available":
                    return {"data": groups}
                if path == "/api/v1/groups/rates":
                    return {"data": {}}
                if path == "/api/v1/channels/available":
                    return {"data": [{"platforms": []}]}
                raise AssertionError(f"unexpected relay path: {path}")

            def post(self, origin: str, path: str, *, headers: dict[str, str], body: dict[str, object] | None = None) -> object:
                if path == "/api/v1/keys":
                    self.posts += 1
                    raise RelayOperationRefusedError("API_KEY_CREATE_BANNED")
                return {"success": True}

        client = Station()
        with tempfile.TemporaryDirectory() as directory:
            domain = RelayAccountsDomain(directory, http_client=client)
            account = domain.dispatch(
                "account.add",
                {"type": "sub2api", "label": "Relay", "origin": "https://relay.example.test"},
            )["accounts"][0]
            domain.accept_login_result(account["id"], username="person@example.test", cookie="session=fixture")
            domain.refresh_resources(account["id"])
            domain.dispatch("api_key.set_auto_grouping", {"account_id": account["id"], "enabled": True})

            stored = [o for o in domain._pending_operations if o["kind"] == "api_key_create"]
            self.assertEqual(3, len(stored))

            # Every pass reports the refusal; none of them may leave new work.
            domain.apply()
            first = len(domain._pending_operations)
            self.assertLess(first, 3, "the refusal was retained instead of reported")
            for _ in range(3):
                domain.apply()
                self.assertLessEqual(
                    len(domain._pending_operations), first, "the journal grew across passes"
                )
            # And it can reach zero: nothing here can ever be completed.
            self.assertEqual([], list(domain._pending_operations), "the journal never drained")

if __name__ == "__main__":
    unittest.main()
