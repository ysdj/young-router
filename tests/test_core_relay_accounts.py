from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import os
import ssl
from pathlib import Path
import tempfile
import threading
import time
import re
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from young_router.api_base import isolated_http_opener, trust_context
from young_router.core.domains import relay_accounts
from young_router.core.domains.providers_models import ProvidersModelsDomain
from young_router.core.domains.relay_accounts import (
    DETECTION_TIMEOUT_SECONDS,
    RelayAccountsDomain,
    RelayAccountsError,
    RelayHTTPClient,
    RelayTransportError,
    RelayLoginBackoffError,
    RelayPasswordRejectedError,
    RelaySessionLimitError,
    RelaySessionRejectedError,
)
from young_router.core.protocol import validate_method_result
from young_router.core.scheduled_tasks import RELAY_LOGIN
from young_router.core.service import CoreError, CoreStore, RevisionConflict


class FakeRelayHTTPClient:
    def __init__(
        self,
        responses: dict[str, object],
        *,
        probes: dict[str, object] | None = None,
        errors: dict[str, Exception] | None = None,
        password_login_result: dict[str, str] | Exception | None = None,
    ):
        self.responses = responses
        self.probe_responses = dict(probes or {})
        self.errors = dict(errors or {})
        self.password_login_result = password_login_result
        self.requests: list[tuple[str, str, dict[str, str]]] = []
        self.post_requests: list[tuple[str, str, dict[str, str]]] = []
        self.probes: list[tuple[str, str]] = []
        self.password_logins: list[tuple[str, str, str, str]] = []
        self.put_bodies: dict[str, list[dict[str, object]]] = {}

    def json(self, origin: str, path: str, *, headers: dict[str, str]) -> object:
        self.requests.append((origin, path, dict(headers)))
        if path in self.errors:
            raise self.errors[path]
        # A fixture is the answer.  The defaults below are only for paths a test
        # does not mention: reading them first handed every test an empty group
        # catalog even when it had just stated one -- the group a key is filed
        # under is exactly what these reads are about.
        if path in self.responses:
            return self.responses[path]
        # Older dashboard fixtures express a station-wide list. Treat that as
        # the answer every test key receives from its own gateway endpoint;
        # tests for key-specific behavior state /v1/models explicitly.
        if path == "/v1/models":
            if "/api/user/models" in self.responses:
                return self.responses["/api/user/models"]
            raise RelayAccountsError("Fixture has no gateway catalog")
        # Group selection is optional metadata on older relay deployments, so a
        # fixture that never mentions it means "this station has none".
        if path == "/api/user/self/groups":
            return {"data": {}}
        if path == "/api/v1/groups/available":
            return {"data": []}
        if path == "/api/v1/groups/rates":
            return {"data": {}}
        raise AssertionError(f"unexpected relay path: {path}")

    def post(self, origin: str, path: str, *, headers: dict[str, str]) -> object:
        self.post_requests.append((origin, path, dict(headers)))
        key_match = re.fullmatch(r"/api/token/(\d+)/key", path)
        if key_match and path not in self.responses:
            self.requests.append((origin, path, dict(headers)))
            return {"data": {"key": f"sk-replace-token-{key_match.group(1)}"}}
        return self.json(origin, path, headers=headers)

    def put(
        self,
        origin: str,
        path: str,
        *,
        headers: dict[str, str],
        body: dict[str, object] | None = None,
    ) -> object:
        del origin, headers
        # A station that accepted a mutation answers with what it now serves.
        renames = self.put_bodies.setdefault(path, [])
        renames.append(dict(body or {}))
        return {"success": True}

    def delete(self, origin: str, path: str, *, headers: dict[str, str]) -> object:
        del origin, path, headers
        return {"success": True}

    def probe(self, origin: str, path: str) -> tuple[int, object | None]:
        self.probes.append((origin, path))
        result = self.probe_responses.get(path)
        if result is None:
            raise AssertionError(f"unexpected relay probe path: {path}")
        if isinstance(result, Exception):
            raise result
        if not isinstance(result, tuple) or len(result) != 2:
            raise AssertionError("invalid relay probe response")
        return result

    def password_login(self, origin: str, account_type: str, username: str, password: str) -> dict[str, str]:
        self.password_logins.append((origin, account_type, username, password))
        if isinstance(self.password_login_result, Exception):
            raise self.password_login_result
        if self.password_login_result is None:
            raise AssertionError("unexpected relay password login")
        return dict(self.password_login_result)


class AgedCatalogGateway(FakeRelayHTTPClient):
    """A sub2api station whose own ``/v1/models`` is the only catalog it states.

    Its channel page answers no groups at all -- every deployment this app has
    synced does -- so each key's own gateway list is the one producer of that
    key's models.  ``served`` is what the station serves now; a test moves it to
    stand for a catalog that changed between two reads.
    """

    # Set by the test that builds the fixture; a tuple keeps the class default
    # immutable.
    served: tuple[str, ...] = ()

    def json(self, origin: str, path: str, *, headers: dict[str, str]) -> object:
        if path == "/v1/models":
            self.requests.append((origin, path, dict(headers)))
            return {"object": "list", "data": [{"id": name} for name in self.served]}
        return super().json(origin, path, headers=headers)


class RelayAccountsDomainTests(unittest.TestCase):
    @staticmethod
    def _remembered_relay_package() -> dict[str, object]:
        return {
            "domain": "relay_accounts",
            "storage": {
                "version": 3,
                "stations": [
                    {
                        "id": "station-transfer",
                        "name": "Transfer Station",
                        "origin": "https://relay.example.test",
                        "type": "sub2api",
                    }
                ],
                "accounts": [
                    {
                        "id": "account-transfer",
                        "station_id": "station-transfer",
                        "type": "sub2api",
                        "label": "Transfer Account",
                        "origin": "https://relay.example.test",
                        "username": "account-a@example.test",
                        "login_status": "signed_in",
                        "remember_password": True,
                        "password": "replace-package-password",
                        "session": {
                            "cookie": "session=replace-package-cookie",
                            "access_token": "replace-package-token",
                            "refresh_token": "",
                        },
                        "balance": None,
                        "last_updated_at": "",
                        "resource_status": "idle",
                        "resource_error": "none",
                        "resources": [],
                        "groups": [],
                    }
                ],
                "pending_credential_cleanups": [],
            },
        }

    def test_a_late_resource_refresh_cannot_restore_a_deleted_account(self) -> None:
        """A slow station answer is discarded after the account is removed."""

        class BlockingStation(FakeRelayHTTPClient):
            def __init__(self) -> None:
                super().__init__({
                    "/api/v1/keys?page=1&page_size=100": {
                        "data": {"items": [{"id": 4, "key": "sk-old", "status": "active", "group_id": "g"}]}
                    },
                    "/api/v1/channels/available": {"data": []},
                })
                self.entered = threading.Event()
                self.release = threading.Event()

            def json(self, origin: str, path: str, *, headers: dict[str, str]) -> object:
                if path == "/api/v1/keys?page=1&page_size=100":
                    self.entered.set()
                    self.release.wait(5.0)
                return super().json(origin, path, headers=headers)

        with tempfile.TemporaryDirectory() as directory, ThreadPoolExecutor(2) as pool:
            station = BlockingStation()
            domain = RelayAccountsDomain(directory, http_client=station)
            account_id = domain.dispatch("add", {
                "type": "sub2api", "label": "Relay", "origin": "https://relay.example.test",
            })["accounts"][0]["id"]
            domain.accept_login_result(account_id, username="user", cookie="session=old", user_id="u")
            domain.apply()
            core = CoreStore(domains=[domain])

            def delete_account() -> dict:
                staged = core.dispatch({"domain": "relay_accounts", "type": "account_delete", "payload": {
                    "account_id": account_id, "dependency_policy": "detach",
                }})
                return core.apply("relay_accounts", revision=staged["revision"])

            refreshing = pool.submit(core.refresh_relay_resources, account_id, revision=core.revision)
            try:
                self.assertTrue(station.entered.wait(2), "the resource read never started")
                self.assertTrue(pool.submit(delete_account).result(2)["applied"])
                self.assertEqual([], json.loads(domain.storage_path.read_text(encoding="utf-8"))["accounts"])
                self.assertFalse(refreshing.done())
            finally:
                station.release.set()
            self.assertEqual("skipped", refreshing.result(2)["resource_status"])
            self.assertEqual([], RelayAccountsDomain(directory).snapshot()["accounts"])

    def test_signing_in_the_same_account_twice_keeps_one_row(self) -> None:
        """Adding a station asks for a login before the identity is known.

        So the duplicate can only be recognised once the station answers with a
        username — and measured on lv, pressing add twice on one station left two
        rows with the same address, one 已登录 and one 未登录, each claiming a
        different balance. A re-login belongs on the row the person has been
        using, not beside it.
        """

        with tempfile.TemporaryDirectory() as directory:
            relay = RelayAccountsDomain(directory)
            core = CoreStore(domains=[relay])
            core.accept_relay_login(
                account_id="pending-one",
                account_type="newapi",
                label="sisct2",
                origin="https://relay-one.example.test",
                username="account-a@example.test",
                cookie="session=first",
                pending_account=True,
            )
            core.accept_relay_login(
                account_id="pending-two",
                account_type="newapi",
                label="sisct2",
                origin="https://relay-one.example.test",
                username="account-a@example.test",
                cookie="session=second",
                pending_account=True,
            )
            accounts = core.snapshot()["domains"]["relay_accounts"]["accounts"]
            self.assertEqual(1, len(accounts))
            self.assertEqual("pending-one", accounts[0]["id"])
            self.assertEqual("signed_in", accounts[0]["login_status"])

    def test_same_address_on_a_different_station_is_another_account(self) -> None:
        """The identity is the pair: the address alone does not make it the same."""

        with tempfile.TemporaryDirectory() as directory:
            relay = RelayAccountsDomain(directory)
            core = CoreStore(domains=[relay])
            for index, origin in enumerate(("https://relay-one.example.test", "https://relay-two.example.test")):
                core.accept_relay_login(
                    account_id=f"pending-{index}",
                    account_type="newapi",
                    label=f"station-{index}",
                    origin=origin,
                    username="account-a@example.test",
                    cookie="session=x",
                    pending_account=True,
                )
            accounts = core.snapshot()["domains"]["relay_accounts"]["accounts"]
            self.assertEqual(2, len(accounts))

    def test_trusted_package_export_stages_private_relay_state_until_apply(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            relay = RelayAccountsDomain(directory)
            storage = relay.storage_path
            before = storage.read_bytes()
            core = CoreStore(domains=[relay])

            imported = core.import_package(
                package={
                    "format": "young-router-core-package",
                    "version": 1,
                    "sections": {"relay_accounts": self._remembered_relay_package()},
                },
                sections=["relay_accounts"],
                revision=core.revision,
            )

            self.assertEqual(["relay_accounts"], imported["draft_domains"])
            self.assertEqual(before, storage.read_bytes())
            safe_snapshot = json.dumps(core.snapshot())
            self.assertNotIn("replace-package-password", safe_snapshot)
            self.assertNotIn("replace-package-cookie", safe_snapshot)
            trusted = relay.export(include_sensitive=True)
            self.assertIn("replace-package-password", json.dumps(trusted))

            core.apply("relay_accounts", revision=core.revision)
            persisted = storage.read_text(encoding="utf-8")
            self.assertIn("replace-package-password", persisted)
            self.assertIn("replace-package-cookie", persisted)
            self.assertFalse(core.snapshot()["drafts"]["relay_accounts"]["dirty"])

    def test_failed_multisection_import_restores_relay_transaction_without_writing(self) -> None:
        class FailingImportDomain:
            name = "runtime"

            def __init__(self) -> None:
                self.revision = 0

            def draft_state(self) -> object:
                return {"value": "saved"}

            def snapshot(self) -> dict[str, object]:
                return {"domain": self.name, "revision": self.revision}

            def dispatch(self, _action: str, _payload: object = None) -> dict[str, object]:
                return self.snapshot()

            def import_package(self, _payload: object) -> None:
                raise ValueError("synthetic failure")

        with tempfile.TemporaryDirectory() as directory:
            relay = RelayAccountsDomain(directory)
            before_file = relay.storage_path.read_bytes()
            before_checkpoint = relay.transaction_checkpoint()
            core = CoreStore(domains=[relay, FailingImportDomain()])

            with self.assertRaises(CoreError):
                core.import_package(
                    package={
                        "format": "young-router-core-package",
                        "version": 1,
                        "sections": {
                            "relay_accounts": self._remembered_relay_package(),
                            "runtime": {"value": "fails"},
                        },
                    },
                    sections=["relay_accounts", "runtime"],
                    revision=core.revision,
                )

            self.assertEqual(before_file, relay.storage_path.read_bytes())
            self.assertEqual(before_checkpoint, relay.transaction_checkpoint())

    def test_newapi_balance_uses_the_station_quota_unit(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            fake = FakeRelayHTTPClient(
                {
                    "/api/user/models": {"data": ["gpt-test"]},
                    "/api/token/?p=1&size=100": {
                        "data": {"items": [{"id": 1, "name": "default", "status": 1, "key": "masked"}]}
                    },
                    "/api/user/self": {"data": {"quota": 1_250_000}},
                    "/api/status": {"data": {"quota_per_unit": 500_000}},
                }
            )
            domain = RelayAccountsDomain(directory, http_client=fake)
            account = domain.dispatch(
                "account.add",
                {
                    "type": "newapi",
                    "label": "New API",
                    "origin": "https://relay.example.test",
                },
            )["accounts"][0]
            domain.accept_login_result(
                account["id"], username="person", access_token="replace-token"
            )

            refreshed = domain.refresh_resources(account["id"])

            self.assertEqual(2.5, refreshed["balance"])

    def test_a_newapi_key_reports_its_own_groups_models(self) -> None:
        """Each New API key's own gateway endpoint defines its models."""

        class PerGroupRelay(FakeRelayHTTPClient):
            union = ["claude-opus-5", "gpt-5.5", "gpt-image-2.5"]
            by_group = {
                "claude-kiro": ["claude-opus-5"],
                "gpt-plus": ["gpt-5.5"],
                "gpt-image-2.5": ["gpt-image-2.5"],
            }

            def json(self, origin: str, path: str, *, headers: dict[str, str]) -> object:
                self.requests.append((origin, path, dict(headers)))
                if path == "/v1/models":
                    key = headers.get("Authorization", "")
                    key_id = key.rsplit("-", 1)[-1]
                    token_id = {"1": "claude-kiro", "2": "gpt-plus", "3": "gpt-image-2.5", "4": "claude-kiro"}.get(key_id, "")
                    return {"data": list(self.by_group.get(token_id, []))}
                if path == "/api/user/self/groups":
                    return {"data": {group: {"ratio": 1} for group in self.by_group}}
                if path not in self.responses:
                    raise AssertionError(f"unexpected relay path: {path}")
                return self.responses[path]

        with tempfile.TemporaryDirectory() as directory:
            fake = PerGroupRelay(
                {
                    "/api/token/?p=1&size=100": {
                        "data": {
                            "items": [
                                {"id": 1, "name": "claude", "status": 1, "key": "masked-1", "group": "claude-kiro"},
                                {"id": 2, "name": "plus", "status": 1, "key": "masked-2", "group": "gpt-plus"},
                                {"id": 3, "name": "image", "status": 1, "key": "masked-3", "group": "gpt-image-2.5"},
                                {"id": 4, "name": "claude-two", "status": 1, "key": "masked-4", "group": "claude-kiro"},
                            ]
                        }
                    },
                    "/api/user/self": {"data": {"quota": 1_000_000}},
                    "/api/status": {"data": {"quota_per_unit": 500_000}},
                }
            )
            domain = RelayAccountsDomain(directory, http_client=fake)
            account = domain.dispatch(
                "account.add",
                {"type": "newapi", "label": "New API", "origin": "https://relay.example.test"},
            )["accounts"][0]
            domain.accept_login_result(account["id"], username="person", access_token="replace-token")

            resources = domain.refresh_resources(account["id"])["resources"]
            by_name = {resource["name"]: resource["models"] for resource in resources}
            self.assertEqual(["claude-opus-5"], by_name["claude"])
            self.assertEqual(["gpt-5.5"], by_name["plus"])
            self.assertEqual(["gpt-image-2.5"], by_name["image"])
            # The catalog is read once per key, even when several keys share a group.
            self.assertEqual(4, len([path for _origin, path, _headers in fake.requests if path == "/v1/models"]))

    def test_newapi_refresh_reuses_the_key_catalog_until_explicitly_refreshed(self) -> None:

        with tempfile.TemporaryDirectory() as directory:
            fake = FakeRelayHTTPClient(
                {
                    "/v1/models": {"data": [{"id": "model-a"}]},
                    "/api/token/?p=1&size=100": {
                        "data": {"items": [{"id": 1, "name": "default", "status": 1, "key": "masked", "group": "default"}]}
                    },
                    "/api/user/self": {"data": {"quota": 1_000_000}},
                    "/api/status": {"data": {"quota_per_unit": 500_000}},
                }
            )
            domain = RelayAccountsDomain(directory, http_client=fake)
            account = domain.dispatch(
                "account.add",
                {"type": "newapi", "label": "New API", "origin": "https://relay.example.test"},
            )["accounts"][0]
            domain.accept_login_result(account["id"], username="person", access_token="replace-token")

            first = domain.refresh_resources(account["id"])["resources"][0]
            fake.responses["/v1/models"] = {"data": [{"id": "model-b"}]}
            reused = domain.refresh_resources(account["id"])["resources"][0]
            fresh = domain.refresh_resources(account["id"], force=True)["resources"][0]

            self.assertEqual(["model-a"], first["models"])
            self.assertEqual(first["models"], reused["models"])
            self.assertEqual(first["models_observed_at"], reused["models_observed_at"])
            self.assertEqual(["model-b"], fresh["models"])
            self.assertEqual(2, sum(path == "/v1/models" for _, path, _ in fake.requests))

    def test_newapi_keys_only_refresh_keeps_a_stored_catalog_past_its_window(self) -> None:
        """A reconciliation read must not empty 分组管理's 模型列表.

        Background grouping, Apply reconciliation and login key caching read
        only the key page (``keys_only``).  They never ask the station about a
        key's models, so an aged stored answer is still the only answer this
        account has -- dropping it left 分组管理 empty while 获取模型 on the
        same key could still list the station's live roster.
        """

        with tempfile.TemporaryDirectory() as directory:
            fake = FakeRelayHTTPClient(
                {
                    "/v1/models": {"data": [{"id": "model-a"}]},
                    "/api/token/?p=1&size=100": {
                        "data": {"items": [{"id": 1, "name": "default", "status": 1, "key": "masked", "group": "default"}]}
                    },
                    "/api/user/self": {"data": {"quota": 1_000_000}},
                    "/api/status": {"data": {"quota_per_unit": 500_000}},
                }
            )
            domain = RelayAccountsDomain(directory, http_client=fake)
            account = domain.dispatch(
                "account.add",
                {"type": "newapi", "label": "New API", "origin": "https://relay.example.test"},
            )["accounts"][0]
            domain.accept_login_result(account["id"], username="person", access_token="replace-token")
            first = domain.refresh_resources(account["id"])["resources"][0]
            self.assertEqual(["model-a"], first["models"])
            domain.apply()
            storage = Path(directory) / ".litellm-runtime" / "relay-accounts.json"
            document = json.loads(storage.read_text(encoding="utf-8"))
            for resource in document["accounts"][0]["resources"]:
                resource["models_observed_at"] = "2020-01-01T00:00:00Z"
            storage.write_text(json.dumps(document), encoding="utf-8")
            reopened = RelayAccountsDomain(directory, http_client=fake)
            before_models = len([path for _, path, _ in fake.requests if path == "/v1/models"])

            kept = reopened.refresh_resources(account["id"], keys_only=True)["resources"][0]

            self.assertEqual(["model-a"], kept["models"])
            self.assertEqual("2020-01-01T00:00:00Z", kept["models_observed_at"])
            self.assertEqual(before_models, len([path for _, path, _ in fake.requests if path == "/v1/models"]))
            # The next ordinary read still re-asks the key, since the kept
            # confirmation is past KEY_CATALOG_REUSE_SECONDS.
            fake.responses["/v1/models"] = {"data": [{"id": "model-b"}]}
            refreshed = reopened.refresh_resources(account["id"])["resources"][0]
            self.assertEqual(["model-b"], refreshed["models"])
            self.assertNotEqual("2020-01-01T00:00:00Z", refreshed["models_observed_at"])

    def test_a_newapi_group_that_serves_nothing_stops_inventing_the_union(self) -> None:
        """A group the station answers empty for serves nothing at all.

        The scoped read is an *answer*: ``{"data": []}`` says New API found no
        channel for that group.  It used to be indistinguishable from the read
        failing, because both answered ``[]`` and the caller fell back to
        ``stored_list or models``.  So a key in a group the station serves
        nothing for kept reporting the whole station's union — 分组管理 showed
        30 models beside that group, and 获取模型 on the very same key answered
        ``{"data": []}`` from its own ``/v1/models`` and said 供应商未返回模型.
        One of the two panes was reading a list nobody had given it.
        """

        class ServedAndEmptyRelay(FakeRelayHTTPClient):
            def json(self, origin: str, path: str, *, headers: dict[str, str]) -> object:
                if path == "/v1/models":
                    self.requests.append((origin, path, dict(headers)))
                    key_id = headers.get("Authorization", "").rsplit("-", 1)[-1]
                    return {"data": ["station-model-a"] if key_id == "1" else [], "success": True}
                return super().json(origin, path, headers=headers)

        with tempfile.TemporaryDirectory() as directory:
            fake = ServedAndEmptyRelay(
                {
                    "/api/user/models": {"data": ["station-model-a", "station-model-b"]},
                    "/api/token/?p=1&size=100": {
                        "data": {
                            "items": [
                                {"id": 1, "name": "served", "status": 1, "key": "masked-1", "group": "served"},
                                {"id": 2, "name": "empty", "status": 1, "key": "masked-2", "group": "empty"},
                            ]
                        }
                    },
                    "/api/user/self": {"data": {"quota": 1_000_000}},
                    "/api/status": {"data": {"quota_per_unit": 500_000}},
                }
            )
            domain = RelayAccountsDomain(directory, http_client=fake)
            account = domain.dispatch(
                "account.add",
                {"type": "newapi", "label": "New API", "origin": "https://relay.example.test"},
            )["accounts"][0]
            domain.accept_login_result(account["id"], username="person", access_token="replace-token")

            resources = domain.refresh_resources(account["id"])["resources"]
            by_name = {resource["name"]: resource["models"] for resource in resources}
            self.assertEqual(["station-model-a"], by_name["served"])
            self.assertEqual([], by_name["empty"])

    def test_a_newapi_group_read_that_learned_nothing_falls_back_to_the_union(self) -> None:
        """An unreadable group is not an empty one, and it says so differently.

        The other half of the rule above: a transport failure, a rejected
        session, a fork that refuses ``?group=``, or a 200 whose body is not a
        model list at all learned nothing about the group, so the key keeps the
        account's own union catalog.  Only an *answer* of no models may empty
        the row.
        """

        class OneGroupStallsRelay(FakeRelayHTTPClient):
            def json(self, origin: str, path: str, *, headers: dict[str, str]) -> object:
                if path == "/v1/models":
                    self.requests.append((origin, path, dict(headers)))
                    key_id = headers.get("Authorization", "").rsplit("-", 1)[-1]
                    if key_id == "1":
                        return {"data": ["station-model-a"], "success": True}
                    if key_id == "2":
                        raise RelayAccountsError("Relay is unavailable")
                    return {"detail": "model catalog is temporarily unavailable"}
                return super().json(origin, path, headers=headers)

        with tempfile.TemporaryDirectory() as directory:
            fake = OneGroupStallsRelay(
                {
                    "/api/token/?p=1&size=100": {
                        "data": {
                            "items": [
                                {"id": 1, "name": "served", "status": 1, "key": "masked-1", "group": "served"},
                                {"id": 2, "name": "stalled", "status": 1, "key": "masked-2", "group": "stalled"},
                                {"id": 3, "name": "unrecognised", "status": 1, "key": "masked-3", "group": "unrecognised"},
                            ]
                        }
                    },
                    "/api/user/self": {"data": {"quota": 1_000_000}},
                    "/api/status": {"data": {"quota_per_unit": 500_000}},
                }
            )
            domain = RelayAccountsDomain(directory, http_client=fake)
            account = domain.dispatch(
                "account.add",
                {"type": "newapi", "label": "New API", "origin": "https://relay.example.test"},
            )["accounts"][0]
            domain.accept_login_result(account["id"], username="person", access_token="replace-token")

            resources = domain.refresh_resources(account["id"])["resources"]
            by_name = {resource["name"]: resource["models"] for resource in resources}
            # A direct key answer is kept...
            self.assertEqual(["station-model-a"], by_name["served"])
            # ...while a dropped or unrecognised reply never becomes a catalog.
            self.assertEqual([], by_name["stalled"])
            self.assertEqual([], by_name["unrecognised"])

    def test_sub2api_balance_comes_from_the_user_profile(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            fake = FakeRelayHTTPClient(
                {
                    "/api/v1/user/profile": {"data": {"balance": 8.75}},
                    "/api/v1/keys?page=1&page_size=100": {
                        "data": {"items": [{"id": "key-1", "name": "default", "status": "active", "key": "sk-test"}]}
                    },
                    "/api/v1/channels/available": {
                        "data": [{"platforms": [{"supported_models": ["model-test"]}]}]
                    },
                }
            )
            domain = RelayAccountsDomain(directory, http_client=fake)
            account = domain.dispatch(
                "account.add",
                {
                    "type": "sub2api",
                    "label": "Sub2API",
                    "origin": "https://relay.example.test",
                },
            )["accounts"][0]
            domain.accept_login_result(
                account["id"], username="account-a@example.test", access_token="replace-token"
            )

            refreshed = domain.refresh_resources(account["id"])

            self.assertEqual(8.75, refreshed["balance"])

    def test_a_forced_refresh_re_reads_the_balance_the_entry_just_stated(self) -> None:
        """A person pressing 刷新 is asking the station, not the entry.

        The pane's mount probe and the refresh behind it read the same profile,
        so a short reuse window answers the second one.  That window is not the
        answer to the 刷新 control: a user who presses it within the window
        redrew the number the entry had just read instead of the one the
        station was holding now.  ``force`` is that control's own read.
        """

        with tempfile.TemporaryDirectory() as directory:
            fake = FakeRelayHTTPClient(
                {
                    "/api/v1/user/profile": {"data": {"balance": 8.75}},
                    "/api/v1/keys?page=1&page_size=100": {
                        "data": {"items": [{"id": "key-1", "name": "default", "status": "active", "key": "sk-test"}]}
                    },
                    "/api/v1/channels/available": {
                        "data": [{"platforms": [{"supported_models": ["model-test"]}]}]
                    },
                }
            )
            domain = RelayAccountsDomain(directory, http_client=fake)
            account = domain.dispatch(
                "account.add",
                {
                    "type": "sub2api",
                    "label": "Sub2API",
                    "origin": "https://relay.example.test",
                },
            )["accounts"][0]
            domain.accept_login_result(
                account["id"], username="account-a@example.test", access_token="replace-token"
            )
            first = domain.refresh_resources(account["id"])
            self.assertEqual(8.75, first["balance"])
            self.assertTrue(first["balance_observed_at"])

            # The station states a new number, but an implicit read inside the
            # window answers what the entry already observed.
            fake.responses["/api/v1/user/profile"] = {"data": {"balance": 3.25}}
            with mock.patch.object(relay_accounts, "_utc_now_iso", return_value="2026-11-19T00:00:00Z"):
                cached = domain.refresh_resources(account["id"])
            self.assertEqual(8.75, cached["balance"])
            self.assertEqual(first["balance_observed_at"], cached["balance_observed_at"])
            profile_reads = [
                path for _origin, path, _headers in fake.requests if path == "/api/v1/user/profile"
            ]
            self.assertEqual(1, len(profile_reads), "an implicit read left the reuse window")

            forced = domain.refresh_resources(account["id"], force=True)
            self.assertEqual(3.25, forced["balance"])
            self.assertEqual(
                2,
                len([path for _origin, path, _headers in fake.requests if path == "/api/v1/user/profile"]),
                "the forced read was answered by the entry instead of the station",
            )

    def test_background_balance_is_durable_without_applying_relay_drafts(self) -> None:
        profile = "/api/v1/user/profile"
        with tempfile.TemporaryDirectory() as directory:
            fake = FakeRelayHTTPClient({profile: {"data": {"balance": -2.5}}})
            relay = RelayAccountsDomain(directory, http_client=fake)
            relay.dispatch("account.add", {
                "id": "account-one", "type": "sub2api", "label": "Original",
                "origin": "https://relay.example.test",
            })
            account_id = relay.snapshot()["accounts"][0]["id"]
            relay.accept_login_result(account_id, username="person", access_token="replace-token")
            relay.apply()
            core = CoreStore(domains=[relay])
            self.addCleanup(core.shutdown)

            edit = core.dispatch({
                "domain": "relay_accounts", "type": "account.update",
                "payload": {"id": account_id, "label": "Draft"},
            })
            result = core.run_automatic_relay_balance_refresh([account_id], lambda: False)
            self.assertEqual("succeeded", result[account_id].outcome)
            self.assertEqual([profile], [path for _, path, _ in fake.requests])
            stored = RelayAccountsDomain(directory).snapshot()["accounts"][0]
            self.assertEqual("Original", stored["label"])
            self.assertEqual(-2.5, stored["balance"])
            self.assertTrue(stored["balance_observed_at"])
            current = core.snapshot()
            self.assertGreater(current["revision"], edit["revision"])
            self.assertTrue(current["drafts"]["relay_accounts"]["dirty"])
            self.assertEqual("Draft", current["domains"]["relay_accounts"]["accounts"][0]["label"])
            # Live readings move the view, so the original edit remains valid.
            self.assertTrue(core.apply("relay_accounts", revision=edit["revision"])["applied"])

            fake.errors[profile] = RelayTransportError()
            result = core.run_automatic_relay_balance_refresh([account_id], lambda: False)
            self.assertEqual("failed", result[account_id].outcome)
            self.assertEqual("Relay is unavailable", result[account_id].detail["message"])
            reloaded = RelayAccountsDomain(directory)
            stored = reloaded.snapshot()["accounts"][0]
            self.assertEqual(-2.5, stored["balance"])
            self.assertEqual("", stored["balance_observed_at"])
            self.assertEqual("signed_in", stored["login_status"])
            self.assertTrue(reloaded.secret_present("session", account_id))
            self.assertEqual(2, len(fake.requests))

            fake.errors.clear()
            fake.responses[profile] = {"code": 503, "data": {"balance": -99}}
            result = core.run_automatic_relay_balance_refresh([account_id], lambda: False)
            self.assertEqual("failed", result[account_id].outcome)
            self.assertEqual("Relay account balance is unavailable", result[account_id].detail["message"])
            self.assertEqual(-2.5, relay.snapshot()["accounts"][0]["balance"])
            self.assertEqual("", relay.snapshot()["accounts"][0]["balance_observed_at"])

    def test_group_batch_apply_queues_the_next_serial_batch(self) -> None:
        from young_router.core.domains.relay_accounts import MAX_CREATES_PER_APPLY
        from young_router.core.relay_maintenance import RELAY_GROUP_BATCH_RETRY_SECONDS

        group_count = MAX_CREATES_PER_APPLY + 1
        groups = [{"id": index + 1, "name": f"Group {index + 1}"} for index in range(group_count)]
        keys_path = "/api/v1/keys?page=1&page_size=100"
        class Station(FakeRelayHTTPClient):
            def __init__(self):
                super().__init__({"/api/v1/groups/available": {"data": groups}})
                self.keys = []

            def json(self, origin, path, *, headers):
                if path == keys_path:
                    self.requests.append((origin, path, dict(headers)))
                    return {"data": {"items": [dict(item) for item in self.keys]}}
                return super().json(origin, path, headers=headers)

            def post(self, origin, path, *, headers, body=None):
                if path != "/api/v1/keys":
                    return super().post(origin, path, headers=headers)
                self.post_requests.append((origin, path, dict(headers)))
                key_id = f"created-{len(self.keys) + 1}"
                group_id = (body or {}).get("group_id")
                self.keys.append({
                    "id": key_id, "name": (body or {}).get("name", key_id),
                    "status": "active", "key": f"sk-{key_id}",
                    "group_id": group_id, "group": {"name": str(group_id)},
                })
                return {"data": {"id": key_id}}

        fake = Station()
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.yaml"
            config.write_text("providers: {}\nmodel_list: []\n", encoding="utf-8")
            relay = RelayAccountsDomain(directory, http_client=fake)
            account_id = relay.dispatch("account.add", {
                "type": "sub2api", "label": "Relay", "origin": "https://relay.example.test",
            })["accounts"][0]["id"]
            relay.accept_login_result(account_id, username="person", access_token="replace-token")
            relay.refresh_resources(account_id)
            relay.apply()
            core = CoreStore(domains=[ProvidersModelsDomain(config), relay])
            self.addCleanup(core.shutdown)
            relay.set_auto_grouping(account_id, True)

            class Maintenance:
                def __init__(self):
                    self.requests = []

                def request_grouping(self, account_id, *, delay=0):
                    self.requests.append((account_id, delay))

                def kick(self):
                    pass

                def stop(self):
                    pass

            maintenance = Maintenance()
            core._relay_maintenance = maintenance
            result = core.apply("relay_accounts", revision=core.revision)
            self.assertEqual("partial", result["status"])
            self.assertEqual(1, result["pending_operations"])
            self.assertEqual(MAX_CREATES_PER_APPLY, len(fake.post_requests))
            self.assertEqual([(account_id, RELAY_GROUP_BATCH_RETRY_SECONDS)], maintenance.requests)

    def test_group_poll_recovers_a_lost_create_response_after_core_restart(self) -> None:
        from young_router.core.scheduled_tasks import RELAY_GROUPS

        keys_path = "/api/v1/keys?page=1&page_size=100"

        class Station(FakeRelayHTTPClient):
            def post(self, origin, path, *, headers, body=None):
                self.post_requests.append((origin, path, dict(headers)))
                raise RelayTransportError()

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fake = Station({
                keys_path: {"data": {"items": []}},
                "/api/v1/channels/available": {"data": []},
                "/api/v1/groups/available": {"data": [{"id": 7, "name": "Group"}]},
            })
            config = root / "config.yaml"
            config.write_text("providers: {}\nmodel_list: []\n", encoding="utf-8")
            relay = RelayAccountsDomain(root, http_client=fake)
            account_id = relay.dispatch("account.add", {
                "type": "sub2api", "label": "Relay", "origin": "https://relay.example.test",
            })["accounts"][0]["id"]
            relay.accept_login_result(account_id, username="person", access_token="replace-token")
            relay.set_auto_grouping(account_id, True)
            relay.apply()
            core = CoreStore(domains=[ProvidersModelsDomain(config), relay])
            try:
                outcome = core._run_relay_maintenance(RELAY_GROUPS, account_id, lambda: False)
                self.assertEqual("failed", outcome.outcome)
                self.assertEqual(1, outcome.detail["pending_operations"])
                self.assertEqual(1, relay.snapshot()["pending_operation_count"])
                edit = core.dispatch({"domain": "relay_accounts", "type": "account.update", "payload": {
                    "id": account_id, "label": "Unsaved edit",
                }})
                self.assertEqual("skipped", core._run_relay_maintenance(RELAY_GROUPS, account_id, lambda: False).outcome)
                self.assertEqual(edit["revision"], core.revision)
            finally:
                core.shutdown()

            # The key exists, although the station lost its POST response.
            fake.responses[keys_path] = {"data": {"items": [{
                "id": 42, "name": "Group", "group_id": 7, "status": "active", "key": "replace-key",
            }]}}
            relay = RelayAccountsDomain(root, http_client=fake)
            core = CoreStore(domains=[ProvidersModelsDomain(config), relay])
            try:
                self.assertEqual("succeeded", core._run_relay_maintenance(RELAY_GROUPS, account_id, lambda: False).outcome)
                self.assertEqual(0, relay.snapshot()["pending_operation_count"])
                self.assertEqual(1, len(fake.post_requests))
                self.assertEqual("Relay", relay.snapshot()["accounts"][0]["label"])
            finally:
                core.shutdown()

    def test_failed_balance_read_cannot_erase_another_account_during_a_removal(self) -> None:
        profile = "/api/v1/user/profile"
        began = threading.Event()
        release = threading.Event()

        class Station(FakeRelayHTTPClient):
            def json(self, origin, path, *, headers):
                if path == profile and origin == "https://a.example.test":
                    began.set()
                    if not release.wait(2):
                        raise AssertionError("Balance read was held across a relay edit")
                    raise RelayTransportError()
                return super().json(origin, path, headers=headers)

        with tempfile.TemporaryDirectory() as directory:
            relay = RelayAccountsDomain(directory, http_client=Station({profile: {"data": {"balance": -1}}}))
            ids = []
            for host in ("a", "b"):
                relay.dispatch("account.add", {"type": "sub2api", "label": host, "origin": f"https://{host}.example.test"})
                account_id = relay.snapshot()["accounts"][-1]["id"]
                ids.append(account_id)
                relay.accept_login_result(account_id, username="person", access_token="replace-token")
            relay.apply()
            core = CoreStore(domains=[relay])
            self.addCleanup(core.shutdown)
            core.run_automatic_relay_balance_refresh(ids[1:], lambda: False)
            before = relay.snapshot()["accounts"][1]["balance_observed_at"]
            results = []
            thread = threading.Thread(target=lambda: results.append(core.run_automatic_relay_balance_refresh(ids[:1], lambda: False)))
            thread.start()
            try:
                self.assertTrue(began.wait(1))
                core.dispatch({"domain": "relay_accounts", "type": "account.delete", "payload": {"id": ids[0]}})
            finally:
                release.set()
                thread.join(3)
            self.assertEqual([{}], results)
            survivor = relay.snapshot()["accounts"][0]
            self.assertEqual(ids[1], survivor["id"])
            self.assertEqual(before, survivor["balance_observed_at"])

    def test_relay_key_read_keeps_the_rest_of_the_station_key_list(self) -> None:
        """One station answer caches every key, so the next key is a cache hit.

        The group manager reveals one key at a time through Core's plaintext
        lease and a sub2api key list arrives whole.  A Core that just started
        holds the account's resources but none of their keys, so the first read
        fetches the list and every other key of that account is served from
        what it kept.
        """

        key_path = "/api/v1/keys?page=1&page_size=100"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fake = FakeRelayHTTPClient(
                {
                    "/api/v1/user/profile": {"data": {"balance": 8.75}},
                    key_path: {
                        "data": {
                            "items": [
                                {"id": "11", "name": "alpha", "status": "active", "key": "sk-replace-alpha"},
                                {"id": "12", "name": "beta", "status": "active", "key": "sk-replace-beta"},
                            ]
                        }
                    },
                    "/api/v1/channels/available": {
                        "data": [{"platforms": [{"supported_models": ["model-test"]}]}]
                    },
                }
            )
            domain = RelayAccountsDomain(root, http_client=fake)
            account_id = domain.dispatch(
                "account.add",
                {"type": "sub2api", "label": "Sub2API", "origin": "https://relay.example.test"},
            )["accounts"][0]["id"]
            domain.accept_login_result(
                account_id,
                username="account-a@example.test",
                access_token="replace-token",
                remember_password=True,
            )
            resources = domain.refresh_resources(account_id)["resources"]
            domain.apply()
            self.assertEqual(["sub2api-11", "sub2api-12"], [resource["id"] for resource in resources])

            # A reloaded Core has the resources but not their keys: the first
            # read fetches the list once, the second key is answered from it.
            reloaded = RelayAccountsDomain(root, http_client=fake)
            list_reads = lambda: [path for _, path, _ in fake.requests if path == key_path]
            before = len(list_reads())
            self.assertEqual(
                "sk-replace-alpha",
                reloaded.trusted_secret_value("api_key", f"{account_id}:sub2api-11"),
            )
            self.assertEqual(before + 1, len(list_reads()))
            self.assertEqual(
                "sk-replace-beta",
                reloaded.trusted_secret_value("api_key", f"{account_id}:sub2api-12"),
            )
            self.assertEqual(before + 1, len(list_reads()))

    def test_a_key_read_survives_the_session_it_was_read_with(self) -> None:
        """未登录 must not turn a key this app already holds into a refusal.

        Measured against the reported flow: an account whose dashboard session
        had lapsed could no longer be asked for its key values, so 获取模型 and
        every route that already carried that key turned into an upstream
        rejection -- while the value had been read and used a minute earlier.
        The value now stays with the account (private storage, never a
        snapshot) and answers while the station cannot be asked.  The station
        *saying* the key is gone is the one answer that must not be papered
        over with it.
        """

        key_path = "/api/v1/keys?page=1&page_size=100"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fake = FakeRelayHTTPClient(
                {
                    "/api/v1/user/profile": {"data": {"balance": 8.75}},
                    key_path: {
                        "data": {
                            "items": [
                                {"id": "11", "name": "alpha", "status": "active", "key": "sk-replace-alpha"},
                            ]
                        }
                    },
                    "/api/v1/channels/available": {
                        "data": [{"platforms": [{"supported_models": ["model-test"]}]}]
                    },
                }
            )
            domain = RelayAccountsDomain(root, http_client=fake)
            account_id = domain.dispatch(
                "account.add",
                {"type": "sub2api", "label": "Sub2API", "origin": "https://relay.example.test"},
            )["accounts"][0]["id"]
            domain.accept_login_result(
                account_id,
                username="account-a@example.test",
                access_token="replace-token",
                remember_password=True,
            )
            domain.refresh_resources(account_id)
            domain.apply()

            class Unreachable:
                def json(self, origin: str, path: str, *, headers: dict[str, str]) -> object:
                    raise RelayTransportError()

            # A Core that just restarted has no in-process key cache, and this
            # station answers nothing at all: the value it read before is the
            # credential the account has.
            reloaded = RelayAccountsDomain(root, http_client=Unreachable())
            self.assertEqual(
                "sk-replace-alpha",
                reloaded.trusted_secret_value("api_key", f"{account_id}:sub2api-11"),
            )

            class Dropped:
                def json(self, origin: str, path: str, *, headers: dict[str, str]) -> object:
                    if path == key_path:
                        return {"data": {"items": []}}
                    return {"data": {"balance": 8.75}}

            # The station answered, and this key is not on it: a value this app
            # still held is the residue of a credential nobody can revoke, so
            # it must not answer for a slot the station no longer serves.
            dropped = RelayAccountsDomain(root, http_client=Dropped())
            with self.assertRaises(RelayAccountsError):
                dropped.trusted_secret_value("api_key", f"{account_id}:sub2api-11")
            # And it is gone from the document, not only from this answer.
            after = RelayAccountsDomain(root, http_client=Unreachable())
            with self.assertRaises(RelayAccountsError):
                after.trusted_secret_value("api_key", f"{account_id}:sub2api-11")

    def test_a_label_stored_without_a_key_id_is_only_repaired_when_it_is_unique(self) -> None:
        """Two same-named station keys never answer for one another.

        A resource whose stored id came from a label (an older answer without key
        ids) is repaired by that label while it is unique.  Duplicate labels are
        legal on the station, and reading "the first one" would materialize
        another key's credential onto this slot.
        """

        key_path = "/api/v1/keys?page=1&page_size=100"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fake = FakeRelayHTTPClient(
                {
                    "/api/v1/user/profile": {"data": {"balance": 8.75}},
                    key_path: {
                        "data": {
                            "items": [
                                {"id": "11", "name": "alpha", "status": "active", "key": "sk-replace-alpha-one"},
                                {"id": "12", "name": "alpha", "status": "active", "key": "sk-replace-alpha-two"},
                            ]
                        }
                    },
                    "/api/v1/channels/available": {
                        "data": [{"platforms": [{"supported_models": ["model-test"]}]}]
                    },
                }
            )
            domain = RelayAccountsDomain(root, http_client=fake)
            account_id = domain.dispatch(
                "account.add",
                {"type": "sub2api", "label": "Sub2API", "origin": "https://relay.example.test"},
            )["accounts"][0]["id"]
            domain.accept_login_result(
                account_id,
                username="account-a@example.test",
                access_token="replace-token",
                remember_password=True,
            )
            resources = domain.refresh_resources(account_id)["resources"]
            self.assertEqual(["sub2api-11", "sub2api-12"], [resource["id"] for resource in resources])
            domain.apply()

            # An older document named this resource after the station label.
            state_path = domain.storage_path
            state = json.loads(state_path.read_text(encoding="utf-8"))
            account = next(item for item in state["accounts"] if item["id"] == account_id)
            account["resources"][0]["id"] = "sub2api-alpha"
            account["resources"][0]["name"] = "alpha"
            state_path.write_text(json.dumps(state), encoding="utf-8")

            reloaded = RelayAccountsDomain(root, http_client=fake)
            # The resource is known; its key is not, which is a key problem and
            # not a resource problem — and never one of the two "alpha" keys.
            with self.assertRaisesRegex(RelayAccountsError, "API key is unavailable"):
                reloaded.trusted_secret_value("api_key", f"{account_id}:sub2api-alpha")

            # A key the station identifies by its own id still reads normally.
            self.assertEqual(
                "sk-replace-alpha-two",
                reloaded.trusted_secret_value("api_key", f"{account_id}:sub2api-12"),
            )

    def test_a_station_that_names_keys_by_key_id_still_reads_the_stored_slot(self) -> None:
        """The stored resource id is derived the same way on both sides.

        The resource list derives an id from ``id`` or ``key_id``, while the
        read used to compare only ``id``: a station that names its keys with
        ``key_id`` produced ids this lookup could never match.
        """

        key_path = "/api/v1/keys?page=1&page_size=100"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fake = FakeRelayHTTPClient(
                {
                    "/api/v1/user/profile": {"data": {"balance": 8.75}},
                    key_path: {
                        "data": {
                            "items": [
                                {"key_id": "21", "name": "alpha", "status": "active", "key": "sk-replace-key-id"},
                                {"key_id": "22", "name": "beta", "status": "active", "key": "sk-replace-other"},
                            ]
                        }
                    },
                    "/api/v1/channels/available": {
                        "data": [{"platforms": [{"supported_models": ["model-test"]}]}]
                    },
                }
            )
            domain = RelayAccountsDomain(root, http_client=fake)
            account_id = domain.dispatch(
                "account.add",
                {"type": "sub2api", "label": "Sub2API", "origin": "https://relay.example.test"},
            )["accounts"][0]["id"]
            domain.accept_login_result(
                account_id,
                username="account-a@example.test",
                access_token="replace-token",
                remember_password=True,
            )
            resources = domain.refresh_resources(account_id)["resources"]
            self.assertEqual(["sub2api-21", "sub2api-22"], [resource["id"] for resource in resources])

            # The slot's own key answers, and it is not the other key's value.
            self.assertEqual(
                "sk-replace-key-id",
                domain.trusted_secret_value("api_key", f"{account_id}:sub2api-21"),
            )

    def test_a_lost_key_is_refused_instead_of_adopting_the_only_remaining_one(self) -> None:
        """A station with one unrelated key does not answer for a lost slot.

        The last-resort fallback returned the only key in the list whenever the
        stored id and label matched nothing, materializing a credential onto a
        slot that never held it.
        """

        key_path = "/api/v1/keys?page=1&page_size=100"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fake = FakeRelayHTTPClient(
                {
                    "/api/v1/user/profile": {"data": {"balance": 8.75}},
                    key_path: {
                        "data": {
                            "items": [
                                {"id": "31", "name": "replacement", "status": "active", "key": "sk-replace-unrelated"},
                            ]
                        }
                    },
                    "/api/v1/channels/available": {
                        "data": [{"platforms": [{"supported_models": ["model-test"]}]}]
                    },
                }
            )
            domain = RelayAccountsDomain(root, http_client=fake)
            account_id = domain.dispatch(
                "account.add",
                {"type": "sub2api", "label": "Sub2API", "origin": "https://relay.example.test"},
            )["accounts"][0]["id"]
            domain.accept_login_result(
                account_id,
                username="account-a@example.test",
                access_token="replace-token",
                remember_password=True,
            )
            domain.refresh_resources(account_id)
            domain.apply()

            # A slot the station no longer carries, with one unrelated key left.
            state_path = domain.storage_path
            state = json.loads(state_path.read_text(encoding="utf-8"))
            account = next(item for item in state["accounts"] if item["id"] == account_id)
            account["resources"] = [{"id": "sub2api-99", "name": "deleted-key", "group_id": "", "enabled": True}]
            state_path.write_text(json.dumps(state), encoding="utf-8")

            reloaded = RelayAccountsDomain(root, http_client=fake)
            with self.assertRaisesRegex(RelayAccountsError, "API key is unavailable"):
                reloaded.trusted_secret_value("api_key", f"{account_id}:sub2api-99")

    def test_type_detection_classifies_public_station_signatures_without_staging(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            fake = FakeRelayHTTPClient(
                {},
                probes={
                    "/api/status": (
                        200,
                        {
                            "success": True,
                            "data": {"private": "replace-private-value"},
                            "message": "ok",
                        },
                    )
                },
            )
            domain = RelayAccountsDomain(directory, http_client=fake)
            before_revision = domain.revision

            result = domain.dispatch("account.detect_type", {"origin": "https://relay.example.test"})

            self.assertEqual({"detected_type": "newapi", "confidence": "high"}, result)
            self.assertEqual(before_revision, domain.revision)
            self.assertEqual(
                [("https://relay.example.test", "/api/status")],
                fake.probes,
            )
            self.assertNotIn("replace-private-value", json.dumps(result))

    def test_a_detection_answers_on_its_own_dispatch_not_only_in_the_shared_slot(self) -> None:
        """The wizard reads the dispatch's answer; the slot is shared.

        Measured on lv: the pane's own relay refresh replaced
        ``action_summaries.relay_accounts`` between the detection and the
        snapshot the wizard reads behind it, so a station that had just answered
        ``/api/status`` was reported as 无法识别中转站类别.
        """

        with tempfile.TemporaryDirectory() as directory:
            fake = FakeRelayHTTPClient(
                {},
                probes={"/api/status": (200, {"success": True, "data": {"system_name": "TKEN"}})},
            )
            relay = RelayAccountsDomain(directory, http_client=fake)
            core = CoreStore(domains=[relay])
            core.snapshot()

            answer = core.dispatch(
                {
                    "domain": "relay_accounts",
                    "type": "account.detect_type",
                    "payload": {"origin": "https://pawuvo.example.test"},
                },
                expected_revision=core.revision,
            )

            self.assertEqual(
                {"detected_type": "newapi", "confidence": "high"},
                answer.get("action_summary"),
            )
            # The shared slot still renders it for the pane that only polls.
            self.assertEqual(
                "newapi",
                core.snapshot()["action_summaries"]["relay_accounts"]["detected_type"],
            )

    def test_type_detection_classifies_sub2api_from_unauthenticated_key_envelope(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            fake = FakeRelayHTTPClient(
                {},
                probes={
                    "/api/status": (404, {"message": "not found"}),
                    "/api/v1/keys?page=1&page_size=1": (
                        401,
                        {"code": "UNAUTHORIZED", "message": "sign in"},
                    ),
                },
            )
            domain = RelayAccountsDomain(directory, http_client=fake)

            result = domain.dispatch("detect_type", {"origin": "https://relay.example.test"})

            self.assertEqual({"detected_type": "sub2api", "confidence": "high"}, result)
            self.assertEqual(
                [
                    ("https://relay.example.test", "/api/status"),
                    ("https://relay.example.test", "/api/v1/keys?page=1&page_size=1"),
                ],
                fake.probes,
            )

    def test_type_detection_is_secret_free_read_only_core_action(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            fake = FakeRelayHTTPClient(
                {},
                probes={
                    "/api/status": (
                        200,
                        {
                            "success": True,
                            "data": {"cookie": "replace-cookie-value"},
                            "message": "ok",
                        },
                    )
                },
            )
            relay = RelayAccountsDomain(directory, http_client=fake)
            core = CoreStore(domains=[relay])

            core.dispatch(
                {
                    "domain": "relay_accounts",
                    "type": "account.detect_type",
                    "payload": {"origin": "https://relay.example.test"},
                }
            )

            snapshot = core.snapshot()
            self.assertEqual(
                {"detected_type": "newapi", "confidence": "high"},
                snapshot["action_summaries"]["relay_accounts"],
            )
            self.assertFalse(snapshot["drafts"]["relay_accounts"]["dirty"])
            self.assertNotIn("replace-cookie-value", json.dumps(snapshot))
            self.assertNotIn("relay.example.test", json.dumps(snapshot))

    def test_type_detection_rejects_invalid_or_secret_bearing_inputs(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            domain = RelayAccountsDomain(directory, http_client=FakeRelayHTTPClient({}))
            for payload in (
                {"origin": "https://relay.example.test?token=replace-token"},
                {"origin": "https://relay.example.test", "cookie": "replace-cookie"},
                {"origin": "https://relay.example.test", "label": "extra"},
            ):
                with self.subTest(payload=payload), self.assertRaises(RelayAccountsError):
                    domain.dispatch("account.detect_type", payload)

    def test_probe_uses_a_bounded_unauthenticated_same_origin_request(self) -> None:
        class Response:
            status = 200

            def __init__(self, url: str):
                self.url = url
                self.closed = False

            def geturl(self) -> str:
                return self.url

            def read(self, _limit: int) -> bytes:
                return b'{"success":true}'

            def close(self) -> None:
                self.closed = True

        class Opener:
            def __init__(self, response: Response):
                self.response = response
                self.request: object | None = None
                self.timeout: float | None = None

            def open(self, request: object, timeout: float) -> Response:
                self.request = request
                self.timeout = timeout
                return self.response

        response = Response("https://relay.example.test/api/status")
        opener = Opener(response)
        client = RelayHTTPClient(opener=opener)

        status, payload = client.probe("https://relay.example.test", "/api/status")

        self.assertEqual(200, status)
        self.assertEqual({"success": True}, payload)
        self.assertEqual(DETECTION_TIMEOUT_SECONDS, opener.timeout)
        request = opener.request
        self.assertIsNotNone(request)
        self.assertEqual("GET", request.get_method())  # type: ignore[union-attr]
        self.assertEqual("https://relay.example.test/api/status", request.full_url)  # type: ignore[union-attr]
        self.assertIsNone(request.get_header("Cookie"))  # type: ignore[union-attr]
        self.assertIsNone(request.get_header("Authorization"))  # type: ignore[union-attr]
        self.assertTrue(response.closed)

        redirected = Response("https://other.example.test/api/status")
        redirected_client = RelayHTTPClient(opener=Opener(redirected))
        self.assertEqual((0, None), redirected_client.probe("https://relay.example.test", "/api/status"))
        self.assertTrue(redirected.closed)

    def test_newapi_key_request_uses_authenticated_post(self) -> None:
        class Response:
            status = 200

            def getcode(self) -> int:
                return self.status

            def read(self, _limit: int) -> bytes:
                return b'{"success":true,"data":{"key":"replace-key"}}'

            def __enter__(self) -> "Response":
                return self

            def __exit__(self, *_args: object) -> None:
                return None

        class Opener:
            def __init__(self) -> None:
                self.request: object | None = None

            def open(self, request: object, timeout: float) -> Response:
                del timeout
                self.request = request
                return Response()

        opener = Opener()
        client = RelayHTTPClient(opener=opener)

        self.assertEqual(
            {"success": True, "data": {"key": "replace-key"}},
            client.post(
                "https://relay.example.test",
                "/api/token/7/key",
                headers={"Authorization": "Bearer replace-dashboard-token"},
            ),
        )
        request = opener.request
        self.assertIsNotNone(request)
        self.assertEqual("POST", request.get_method())  # type: ignore[union-attr]
        self.assertEqual("https://relay.example.test/api/token/7/key", request.full_url)  # type: ignore[union-attr]
        self.assertEqual("Bearer replace-dashboard-token", request.get_header("Authorization"))  # type: ignore[union-attr]

    def test_core_login_transaction_signs_in_without_loading_resources_or_staging_provider_models(self) -> None:
        fake = FakeRelayHTTPClient(
            {
                "/api/user/models": {"success": True, "data": ["model-a"]},
                "/api/token/?p=1&size=100": {
                    "success": True,
                    "data": {"items": [{"id": 7, "status": 1}]},
                },
                "/api/token/7/key": {"success": True, "data": {"key": "replace-relay-key"}},
            }
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            relay = RelayAccountsDomain(root, http_client=fake)
            account = relay.dispatch(
                "add",
                {"type": "newapi", "label": "Relay", "origin": "https://relay.example.test"},
            )["accounts"][0]
            providers = ProvidersModelsDomain(root / "config.yaml")
            core = CoreStore(
                metadata_path=root / ".litellm-runtime" / "core-state.json",
                domains=[relay, providers],
            )

            result = core.accept_relay_login(
                account_id=account["id"],
                account_type="newapi",
                label="Relay",
                origin="https://relay.example.test",
                username="sample-user",
                cookie="session=replace-cookie",
                access_token="replace-dashboard-token",
            )

            # Exactly the four fields both native bridges accept: a fifth one
            # made every native sign-in answer 无法保存登录状态。 after the
            # station had already accepted the session.
            self.assertEqual(
                {"revision": 1, "login_status": "signed_in", "username": "sample-user"},
                result,
            )
            snapshot = core.snapshot()
            relay_account = snapshot["domains"]["relay_accounts"]["accounts"][0]
            self.assertEqual("signed_in", relay_account["login_status"])
            self.assertEqual("sample-user", relay_account["username"])
            self.assertFalse(snapshot["drafts"]["providers_models"]["dirty"])
            self.assertEqual([], snapshot["providers_models"]["providers"])
            resources = relay_account["resources"]
            self.assertEqual([], resources)
            self.assertEqual("idle", relay_account["resource_status"])
            self.assertNotIn("replace-cookie", json.dumps(snapshot))
            self.assertNotIn("replace-dashboard-token", json.dumps(snapshot))
            self.assertNotIn("replace-relay-key", json.dumps(result))

            persisted_json = "\n".join(path.read_text() for path in root.rglob("*.json"))
            for secret in (
                "replace-cookie",
                "replace-dashboard-token",
                "replace-relay-key",
            ):
                self.assertNotIn(secret, persisted_json)

            refreshed = core.refresh_relay_resources(account["id"], revision=core.revision)
            self.assertEqual("ready", refreshed["resource_status"])
            refreshed_snapshot = core.snapshot()["domains"]["relay_accounts"]["accounts"][0]
            self.assertEqual(["model-a"], refreshed_snapshot["resources"][0]["models"])

    def test_core_login_transaction_keeps_the_session_without_staging_provider_models(self) -> None:
        fake = FakeRelayHTTPClient({})
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            relay = RelayAccountsDomain(root, http_client=fake)
            account = relay.dispatch(
                "add",
                {"type": "newapi", "label": "Relay", "origin": "https://relay.example.test"},
            )["accounts"][0]
            providers = ProvidersModelsDomain(root / "config.yaml")
            core = CoreStore(
                metadata_path=root / ".litellm-runtime" / "core-state.json",
                domains=[relay, providers],
            )
            result = core.accept_relay_login(
                account_id=account["id"],
                account_type="newapi",
                label="Relay",
                origin="https://relay.example.test",
                username="sample-user",
                cookie="session=replace-cookie",
                access_token="replace-dashboard-token",
            )

            self.assertEqual("signed_in", result["login_status"])
            self.assertTrue(relay.secret_present("session", account["id"]))
            self.assertFalse(providers.snapshot()["providers"])

    def test_core_relay_resource_dispatch_reports_its_status_in_the_action_summary(self) -> None:
        """Refresh and import answer in the dispatch envelope, not their projection.

        The dispatch result is a revision plus an optional action summary.
        Returning the relay projection itself (account_id/resource_status/...)
        adds fields the IPC contract rejects, so every caller of
        `resources.refresh` sees a protocol error instead of a resource status.
        """

        fake = FakeRelayHTTPClient(
            {
                "/api/user/models": {"success": True, "data": ["model-a"]},
                "/api/token/?p=1&size=100": {
                    "success": True,
                    "data": {"items": [{"id": 7, "status": 1}]},
                },
                "/api/token/7/key": {"success": True, "data": {"key": "replace-relay-key"}},
            }
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            relay = RelayAccountsDomain(root, http_client=fake)
            account = relay.dispatch(
                "add",
                {"type": "newapi", "label": "Relay", "origin": "https://relay.example.test"},
            )["accounts"][0]
            providers = ProvidersModelsDomain(root / "config.yaml")
            core = CoreStore(
                metadata_path=root / ".litellm-runtime" / "core-state.json",
                domains=[relay, providers],
            )
            core.accept_relay_login(
                account_id=account["id"],
                account_type="newapi",
                label="Relay",
                origin="https://relay.example.test",
                username="sample-user",
                cookie="session=replace-cookie",
                access_token="replace-dashboard-token",
            )

            refreshed = core.dispatch(
                {"domain": "relay_accounts", "type": "resources.refresh", "payload": {"account_id": account["id"]}},
                expected_revision=core.revision,
            )
            validate_method_result("dispatch", refreshed)
            self.assertEqual(
                {"account_id", "resource_status", "resource_count"},
                set(refreshed["action_summary"]),
            )
            self.assertEqual("ready", refreshed["action_summary"]["resource_status"])
            self.assertEqual(core.revision, refreshed["revision"])

            resources = core.snapshot()["domains"]["relay_accounts"]["accounts"][0]["resources"]
            imported = core.dispatch(
                {
                    "domain": "relay_accounts",
                    "type": "resources.import",
                    "payload": {"account_id": account["id"], "resource_ids": [resources[0]["id"]]},
                },
                expected_revision=core.revision,
            )
            validate_method_result("dispatch", imported)
            self.assertEqual(
                {"imported", "import_mode", "resource_count", "model_count"},
                set(imported["action_summary"]),
            )
            self.assertTrue(imported["action_summary"]["imported"])

    def test_core_relay_resource_transients_check_the_callers_revision(self) -> None:
        """A stale refresh or import conflicts instead of being accepted.

        Both actions run outside the ordinary dispatch path, and hard-coding
        the store's own revision skipped the guard the contract advertises:
        a window holding an old revision could still stage an import against
        a draft it never saw.
        """

        fake = FakeRelayHTTPClient(
            {
                "/api/user/models": {"success": True, "data": ["model-a"]},
                "/api/token/?p=1&size=100": {
                    "success": True,
                    "data": {"items": [{"id": 7, "status": 1}]},
                },
                "/api/token/7/key": {"success": True, "data": {"key": "replace-relay-key"}},
            }
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            relay = RelayAccountsDomain(root, http_client=fake)
            account = relay.dispatch(
                "add",
                {"type": "newapi", "label": "Relay", "origin": "https://relay.example.test"},
            )["accounts"][0]
            providers = ProvidersModelsDomain(root / "config.yaml")
            core = CoreStore(
                metadata_path=root / ".litellm-runtime" / "core-state.json",
                domains=[relay, providers],
            )
            core.accept_relay_login(
                account_id=account["id"],
                account_type="newapi",
                label="Relay",
                origin="https://relay.example.test",
                username="sample-user",
                cookie="session=replace-cookie",
                access_token="replace-dashboard-token",
            )

            core.dispatch(
                {"domain": "relay_accounts", "type": "resources.refresh", "payload": {"account_id": account["id"]}},
                expected_revision=core.revision,
            )
            stale = core.revision - 1
            resources = core.snapshot()["domains"]["relay_accounts"]["accounts"][0]["resources"]

            with self.assertRaises(RevisionConflict):
                core.dispatch(
                    {"domain": "relay_accounts", "type": "resources.refresh", "payload": {"account_id": account["id"]}},
                    expected_revision=stale,
                )
            with self.assertRaises(RevisionConflict):
                core.dispatch(
                    {
                        "domain": "relay_accounts",
                        "type": "resources.import",
                        "payload": {"account_id": account["id"], "resource_ids": [resources[0]["id"]]},
                    },
                    expected_revision=stale,
                )
            # The current revision still passes both, so the guard is a
            # comparison and not a blanket refusal.
            core.dispatch(
                {"domain": "relay_accounts", "type": "resources.refresh", "payload": {"account_id": account["id"]}},
                expected_revision=core.revision,
            )
            imported = core.dispatch(
                {
                    "domain": "relay_accounts",
                    "type": "resources.import",
                    "payload": {"account_id": account["id"], "resource_ids": [resources[0]["id"]]},
                },
                expected_revision=core.revision,
            )
            self.assertTrue(imported["action_summary"]["imported"])

    def test_a_completed_login_reaches_disk_without_an_apply(self) -> None:
        """A sign-in is a fact, not a draft: it survives a Core restart.

        The host calls Core only after the sign-in page is done and the
        post-login question has been answered, so nothing about a completed
        login is left for the user to confirm.  Treating the account shell as a
        staged draft made every later ``_persist`` return early, so the account
        and its session lived only in memory — a station that had just been
        signed in could not be found on disk at all, and a restart lost it.
        """

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            relay = RelayAccountsDomain(root, http_client=FakeRelayHTTPClient({}))
            core = CoreStore(domains=[relay])
            account_id = "login-nimbus-0123456789abcdef0123"

            core.accept_relay_login(
                account_id=account_id,
                account_type="newapi",
                label="nimbus",
                origin="https://relay.example.test",
                username="account-a@example.test",
                access_token="replace-token",
                password="replace-password",
                user_id="2411",
                station_name="nimbus",
                station_type="newapi",
                station_origin="https://relay.example.test",
                remember_password=True,
                pending_account=True,
            )

            storage = root / ".litellm-runtime" / "relay-accounts.json"
            persisted = json.loads(storage.read_text(encoding="utf-8"))
            self.assertEqual([account_id], [item["id"] for item in persisted["accounts"]])
            self.assertEqual("2411", persisted["accounts"][0]["user_id"])
            self.assertTrue(persisted["accounts"][0]["session"]["access_token"])

            # The proof: a fresh Core reads the account back.
            reloaded = RelayAccountsDomain(root, http_client=FakeRelayHTTPClient({}))
            self.assertEqual(
                ["nimbus"],
                [account["label"] for account in reloaded.snapshot()["accounts"]],
            )

    def test_a_users_own_relay_edit_still_waits_for_apply(self) -> None:
        """The completed-login write must not let an ordinary draft through.

        A login persists because it is finished work; the panes' own relay CRUD
        is the draft that waits for Apply.  Those are different writers, and this
        pins that the second one still holds its edit back — a draft reaching
        disk on a login would be the far worse bug.
        """

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            relay = RelayAccountsDomain(root, http_client=FakeRelayHTTPClient({}))
            relay.dispatch(
                "account.add",
                {"type": "newapi", "label": "manual", "origin": "https://relay.example.test"},
            )
            storage = root / ".litellm-runtime" / "relay-accounts.json"
            self.assertNotEqual({}, relay.draft_state())
            self.assertEqual([], json.loads(storage.read_text(encoding="utf-8"))["accounts"])

            reloaded = RelayAccountsDomain(root, http_client=FakeRelayHTTPClient({}))
            self.assertEqual([], reloaded.snapshot()["accounts"])

    def test_core_pending_login_creates_account_without_reserving_cancelled_slot(self) -> None:
        fake = FakeRelayHTTPClient(
            {
                "/api/user/models": {"success": True, "data": []},
                "/api/token/?p=1&size=100": {
                    "success": True,
                    "data": {"items": [{"id": 7, "status": 1}]},
                },
                "/api/token/7/key": {"success": True, "data": {"key": "replace-relay-key"}},
            }
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            relay = RelayAccountsDomain(root, http_client=fake)
            providers = ProvidersModelsDomain(root / "config.yaml")
            core = CoreStore(
                metadata_path=root / ".litellm-runtime" / "core-state.json",
                domains=[relay, providers],
            )

            # A cancelled pending flow never reaches Core, so no slot exists.
            self.assertEqual([], relay.snapshot()["accounts"])

            result = core.accept_relay_login(
                account_id="pending0123456789abcdef0123456789ab",
                account_type="newapi",
                label="https://relay.example.test",
                origin="https://relay.example.test",
                username="sample-user",
                cookie="session=replace-cookie",
                access_token="replace-dashboard-token",
                station_name="Relay",
                station_type="newapi",
                remember_password=True,
                pending_account=True,
            )

            self.assertEqual("signed_in", result["login_status"])
            self.assertEqual("sample-user", result["username"])
            snapshot = core.snapshot()
            accounts = snapshot["domains"]["relay_accounts"]["accounts"]
            self.assertEqual(1, len(accounts))
            account = accounts[0]
            self.assertEqual("pending0123456789abcdef0123456789ab", account["id"])
            self.assertEqual("signed_in", account["login_status"])
            self.assertEqual("sample-user", account["username"])
            self.assertTrue(account["remember_password"])
            stations = snapshot["domains"]["relay_accounts"]["stations"]
            self.assertEqual(1, len(stations))
            self.assertEqual(stations[0]["id"], account["station_id"])
            self.assertTrue(relay.secret_present("session", account["id"]))
            # The login is a completed fact: the account, its station, and the
            # session the post-login answer chose to remember are on disk, so a
            # Core restart keeps a station the user just signed in to.
            persisted = json.loads(
                (root / ".litellm-runtime" / "relay-accounts.json").read_text(encoding="utf-8")
            )
            self.assertEqual(
                ["pending0123456789abcdef0123456789ab"],
                [item["id"] for item in persisted["accounts"]],
            )
            self.assertEqual(
                "session=replace-cookie",
                persisted["accounts"][0]["session"]["cookie"],
            )
            # A station API key is never written: it stays in Core's
            # process-local cache and crosses the boundary only through the
            # one-shot plaintext lease.
            persisted_json = "\n".join(path.read_text() for path in root.rglob("*.json"))
            self.assertNotIn("replace-relay-key", persisted_json)

    def test_core_login_accept_without_pending_flag_still_rejects_unknown_account(self) -> None:
        fake = FakeRelayHTTPClient({})
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            relay = RelayAccountsDomain(root, http_client=fake)
            providers = ProvidersModelsDomain(root / "config.yaml")
            core = CoreStore(
                metadata_path=root / ".litellm-runtime" / "core-state.json",
                domains=[relay, providers],
            )
            with self.assertRaises(CoreError):
                core.accept_relay_login(
                    account_id="unknown0123456789abcdef0123456789ab",
                    account_type="newapi",
                    label="https://relay.example.test",
                    origin="https://relay.example.test",
                    username="sample-user",
                    cookie="session=replace-cookie",
                    pending_account=False,
                )
            self.assertEqual([], core.snapshot()["domains"]["relay_accounts"]["accounts"])

    def test_resource_refresh_is_explicit_and_revision_checked(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            relay = RelayAccountsDomain(root)
            account = relay.dispatch(
                "account.add",
                {"type": "newapi", "label": "Relay", "origin": "https://relay.example.test"},
            )["accounts"][0]
            providers = ProvidersModelsDomain(root / "config.yaml")
            core = CoreStore(domains=[relay, providers])
            core.accept_relay_login(
                account_id=account["id"],
                account_type="newapi",
                label="Relay",
                origin="https://relay.example.test",
                username="sample-user",
                cookie="session=replace-cookie",
            )
            with self.assertRaises(CoreError) as raised:
                core.refresh_relay_resources(account["id"], revision=core.revision - 1)
            self.assertEqual("revision_conflict", raised.exception.code)

    def test_accept_login_result_applies_the_post_login_remember_choice(self) -> None:
        """The host prompt's tri-state decision flows into the stored flags."""

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            domain = RelayAccountsDomain(root)
            remembered = domain.dispatch(
                "account.add",
                {
                    "type": "newapi",
                    "label": "Relay One",
                    "origin": "https://relay.example.test",
                    "remember_password": True,
                },
            )["accounts"][0]
            domain.accept_login_result(
                remembered["id"],
                username="sample-user",
                cookie="session=replace-cookie",
                access_token="replace-access-token",
                password="replace-password",
            )

            # "仅记住登录态": retire the saved password and persisted session.
            session_only = domain.accept_login_result(
                remembered["id"],
                username="sample-user",
                cookie="session=replaced-session-cookie",
                remember_password=False,
            )
            self.assertEqual("signed_in", session_only["login_status"])
            self.assertFalse(session_only["remember_password"])
            self.assertFalse(session_only["password_saved"])

            # "记住密码": adopt saving later, on an account that never saved.
            sessionless = domain.dispatch(
                "account.add",
                {
                    "type": "newapi",
                    "label": "Relay Two",
                    "origin": "https://relay.example.test",
                },
            )["accounts"][0]
            domain.accept_login_result(
                sessionless["id"],
                username="sample-user",
                cookie="session=replace-cookie",
                remember_password=True,
            )
            updated = domain.accept_login_result(
                sessionless["id"],
                username="sample-user",
                cookie="session=replace-cookie",
                password="replace-password",
            )
            self.assertTrue(updated["remember_password"])
            self.assertTrue(updated["password_saved"])

            # Absent decision: an existing preference stands.
            untouched = domain.accept_login_result(
                sessionless["id"],
                username="sample-user",
                cookie="session=replace-cookie",
            )
            self.assertTrue(untouched["remember_password"])
            self.assertTrue(untouched["password_saved"])

            # "记住密码并自动分组" carries the second half of the prompt's
            # answer: the switch is stored with the sign-in, so the resource
            # read that follows can stage the one-key-per-group layout.
            auto_grouped = domain.accept_login_result(
                sessionless["id"],
                username="sample-user",
                cookie="session=replace-cookie",
                auto_grouping=True,
            )
            self.assertTrue(auto_grouped["auto_grouping"])
            # An absent choice keeps an existing switch; an explicit False is
            # the only thing that turns it off.
            kept = domain.accept_login_result(
                sessionless["id"],
                username="sample-user",
                cookie="session=replace-cookie",
            )
            self.assertTrue(kept["auto_grouping"])
            off = domain.accept_login_result(
                sessionless["id"],
                username="sample-user",
                cookie="session=replace-cookie",
                auto_grouping=False,
            )
            self.assertFalse(off["auto_grouping"])

    def test_remembered_password_is_only_readable_when_the_account_keeps_it(self) -> None:
        """The sign-in page fills back only a password the user chose to keep.

        Core holds the remembered password for the host's own browser sign-in,
        and it is handed out through the same one-time native lease as a key.
        An account that keeps only its session — or that never saved a password
        — answers nothing, so the page is typed instead of silently reusing a
        credential the user retired.
        """

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            domain = RelayAccountsDomain(root)

            remembered = domain.dispatch(
                "account.add",
                {
                    "type": "newapi",
                    "label": "Remembered",
                    "origin": "https://relay.example.test",
                    "remember_password": True,
                },
            )["accounts"][0]
            domain.accept_login_result(
                remembered["id"],
                username="sample-user",
                cookie="session=replace-cookie",
                password="replace-password",
            )
            domain.apply()
            # Survives a reload: the password is Core's, not this process's.
            reloaded = RelayAccountsDomain(root)
            self.assertTrue(reloaded.secret_present("password", remembered["id"]))
            self.assertEqual(
                "replace-password",
                reloaded.trusted_secret_value("password", remembered["id"]),
            )

            # "仅记住登录态" retires the password, so the page is typed again.
            domain.accept_login_result(
                remembered["id"],
                username="sample-user",
                cookie="session=replace-cookie",
                remember_password=False,
            )
            self.assertFalse(domain.secret_present("password", remembered["id"]))
            with self.assertRaises(RelayAccountsError):
                domain.trusted_secret_value("password", remembered["id"])

            # An account that never saved a password has none to fill.
            session_only = domain.dispatch(
                "account.add",
                {
                    "type": "newapi",
                    "label": "Session Only",
                    "origin": "https://relay.example.test",
                },
            )["accounts"][0]
            domain.accept_login_result(
                session_only["id"],
                username="sample-user",
                cookie="session=replace-cookie",
            )
            self.assertFalse(domain.secret_present("password", session_only["id"]))
            with self.assertRaises(RelayAccountsError):
                domain.trusted_secret_value("password", session_only["id"])

            # A target that is not one of this domain's accounts is refused, so
            # a host cannot turn the lease into a read of something else.
            with self.assertRaises(RelayAccountsError):
                domain.trusted_secret_value("password", "not-an-account")

    def test_account_snapshot_redacts_remembered_credentials_while_private_file_retains_them(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            domain = RelayAccountsDomain(root)
            account = domain.dispatch(
                "account.add",
                {
                    "type": "newapi",
                    "label": "Relay One",
                    "origin": "https://relay.example.test",
                    "username": "draft-user",
                    "remember_password": True,
                },
            )["accounts"][0]
            logged_in = domain.accept_login_result(
                account["id"],
                username="sample-user",
                cookie="session=replace-cookie",
                access_token="replace-access-token",
                password="replace-password",
            )
            domain.apply()

            self.assertEqual("signed_in", logged_in["login_status"])
            self.assertTrue(logged_in["remember_password"])
            snapshot_text = json.dumps(domain.snapshot())
            self.assertNotIn("replace-cookie", snapshot_text)
            self.assertNotIn("replace-access-token", snapshot_text)
            self.assertNotIn("replace-password", snapshot_text)
            self.assertNotIn("secrets", snapshot_text)

            storage = root / ".litellm-runtime" / "relay-accounts.json"
            self.assertEqual(0o600, os.stat(storage).st_mode & 0o777)
            private_text = storage.read_text(encoding="utf-8")
            self.assertIn("replace-cookie", private_text)
            self.assertIn("replace-access-token", private_text)
            self.assertIn("replace-password", private_text)
            reloaded = RelayAccountsDomain(root)
            reloaded_account = reloaded.snapshot()["accounts"][0]
            # The login the stored session proves is durable, and the snapshot
            # stays secret-free either way: nothing about the credentials
            # crosses IPC because a state survived a restart.
            self.assertEqual("signed_in", reloaded_account["login_status"])
            self.assertNotIn("replace-cookie", json.dumps(reloaded.snapshot()))
            self.assertNotIn("replace-password", json.dumps(reloaded.snapshot()))
            self.assertEqual("sample-user", reloaded_account["username"])
            self.assertTrue(reloaded_account["remember_password"])
            self.assertTrue(reloaded_account["password_saved"])

    def test_remembered_session_restores_without_opening_the_browser(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            domain = RelayAccountsDomain(root)
            account = domain.dispatch(
                "account.add",
                {
                    "type": "sub2api",
                    "label": "Relay Session",
                    "origin": "https://relay.example.test",
                    "remember_password": True,
                },
            )["accounts"][0]
            domain.accept_login_result(
                account["id"],
                username="account-a@example.test",
                cookie="session=remembered-cookie",
                access_token="remembered-token",
            )
            domain.apply()

            fake = FakeRelayHTTPClient({"/api/v1/auth/me": {"data": {"email": "account-a@example.test"}}})
            restored_domain = RelayAccountsDomain(root, http_client=fake)
            restored = restored_domain.restore_saved_session(account["id"])

            self.assertIsNotNone(restored)
            self.assertEqual("signed_in", restored["login_status"])
            self.assertTrue(restored_domain.secret_present("session", account["id"]))
            self.assertEqual(
                [
                    (
                        "https://relay.example.test",
                        "/api/v1/auth/me",
                        {
                            "Cookie": "session=remembered-cookie",
                            "Authorization": "Bearer remembered-token",
                        },
                    )
                ],
                fake.requests,
            )

    def test_session_only_login_is_verified_after_reload(self) -> None:
        for account_type, path in (
            ("newapi", "/api/user/self"),
            ("sub2api", "/api/v1/auth/me"),
        ):
            with self.subTest(account_type=account_type), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                domain = RelayAccountsDomain(root)
                account_id = domain.dispatch(
                    "account.add",
                    {"type": account_type, "label": "Relay", "origin": "https://relay.example.test"},
                )["accounts"][0]["id"]
                domain.accept_login_result(
                    account_id,
                    username="sample-user",
                    cookie="session=session-only-cookie",
                    remember_password=False,
                    remember_session=True,
                )
                domain.apply()

                fake = FakeRelayHTTPClient({path: {"data": {"username": "sample-user"}}})
                reloaded = RelayAccountsDomain(root, http_client=fake)
                self.assertFalse(reloaded.snapshot()["accounts"][0]["remember_password"])
                self.assertTrue(reloaded.snapshot()["accounts"][0]["remember_session"])
                self.assertEqual({}, reloaded._session_secrets)

                restored = reloaded.restore_saved_session(account_id)

                self.assertIsNotNone(restored)
                self.assertEqual("signed_in", restored["login_status"])
                self.assertEqual(
                    [("https://relay.example.test", path, {"Cookie": "session=session-only-cookie"})],
                    fake.requests,
                )
                self.assertEqual([], fake.password_logins)

    def test_session_only_reload_records_a_401_probe_as_expired(self) -> None:
        import urllib.error

        class UnauthorizedOpener:
            def __init__(self) -> None:
                self.paths: list[str] = []

            def open(self, request: object, timeout: float) -> object:
                del timeout
                url = request.full_url  # type: ignore[attr-defined]
                self.paths.append(url.split(".test", 1)[-1])
                raise urllib.error.HTTPError(url, 401, "Unauthorized", {}, None)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            domain = RelayAccountsDomain(root)
            account_id = domain.dispatch(
                "account.add",
                {"type": "newapi", "label": "Relay", "origin": "https://relay.example.test"},
            )["accounts"][0]["id"]
            domain.accept_login_result(
                account_id,
                username="sample-user",
                cookie="session=session-only-cookie",
                remember_password=False,
                remember_session=True,
            )
            domain.apply()
            opener = UnauthorizedOpener()
            reloaded = RelayAccountsDomain(root, http_client=RelayHTTPClient(opener=opener))
            self.assertEqual("signed_in", reloaded.snapshot()["accounts"][0]["login_status"])
            core = CoreStore(domains=[reloaded])

            with mock.patch.object(reloaded, "_session_recheck_seconds", return_value=0):
                restored = core.restore_relay_session(
                    account_id=account_id,
                    account_type="newapi",
                    label="Relay",
                    origin="https://relay.example.test",
                    login_status="unknown",
                )

            self.assertEqual(["/api/user/self"], opener.paths)
            self.assertEqual("expired", restored["login_status"])
            self.assertEqual("expired", core.snapshot()["domains"]["relay_accounts"]["accounts"][0]["login_status"])
            self.assertEqual("expired", RelayAccountsDomain(root).snapshot()["accounts"][0]["login_status"])

    def test_session_only_resource_renewal_verifies_the_saved_cookie(self) -> None:
        key_path = "/api/token/?p=1&size=100"

        class RecoveringStation(FakeRelayHTTPClient):
            def __init__(self, *, expired: bool) -> None:
                super().__init__(
                    {
                        "/api/user/self": {"data": {"username": "sample-user"}},
                        key_path: {"data": {"items": [{"id": 7, "name": "known-key", "status": 1}]}},
                    },
                    errors={"/api/user/self": RelaySessionRejectedError()} if expired else {},
                )
                self.key_reads = 0

            def json(self, origin: str, path: str, *, headers: dict[str, str]) -> object:
                if path == key_path:
                    self.key_reads += 1
                    if self.key_reads == 1:
                        self.requests.append((origin, path, dict(headers)))
                        raise RelaySessionRejectedError()
                return super().json(origin, path, headers=headers)

        for expired in (False, True):
            with self.subTest(expired=expired), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                domain = RelayAccountsDomain(root)
                account_id = domain.dispatch(
                    "account.add",
                    {"type": "newapi", "label": "Relay", "origin": "https://relay.example.test"},
                )["accounts"][0]["id"]
                domain.accept_login_result(
                    account_id,
                    username="sample-user",
                    cookie="session=session-only-cookie",
                    remember_password=False,
                    remember_session=True,
                )
                domain.apply()
                station = RecoveringStation(expired=expired)
                reloaded = RelayAccountsDomain(root, http_client=station)

                refreshed = reloaded.refresh_resources(account_id, keys_only=True)

                self.assertEqual([], station.password_logins)
                self.assertEqual(
                    [key_path, "/api/user/self"] + ([] if expired else [key_path]),
                    [path for _, path, _ in station.requests],
                )
                self.assertEqual("expired" if expired else "signed_in", refreshed["login_status"])
                self.assertEqual("login_expired" if expired else "none", refreshed["resource_error"])
                self.assertEqual(
                    "expired" if expired else "signed_in",
                    RelayAccountsDomain(root).snapshot()["accounts"][0]["login_status"],
                )

    def test_account_delete_persists_secret_free_credential_cleanup_until_confirmed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            domain = RelayAccountsDomain(root)
            account = domain.dispatch(
                "account.add",
                {
                    "type": "newapi",
                    "label": "Relay One",
                    "origin": "https://relay.example.test",
                },
            )["accounts"][0]
            domain.accept_login_result(
                account["id"],
                username="sample-user",
                cookie="session=replace-cookie",
                access_token="replace-access-token",
            )
            domain.apply()

            before_delete = (root / ".litellm-runtime" / "relay-accounts.json").read_bytes()
            deleted = domain.dispatch("account.delete", {"id": account["id"]})
            self.assertEqual([], deleted["accounts"])
            self.assertEqual(
                [
                    {
                        "account_id": account["id"],
                        "label": "Relay One",
                        "kind": "credentials",
                    }
                ],
                deleted["pending_cleanups"],
            )
            self.assertEqual(before_delete, (root / ".litellm-runtime" / "relay-accounts.json").read_bytes())
            domain.apply()
            persisted = (root / ".litellm-runtime" / "relay-accounts.json").read_text()
            self.assertNotIn("replace-cookie", persisted)
            self.assertNotIn("replace-access-token", persisted)

            reloaded = RelayAccountsDomain(root)
            self.assertEqual(deleted["pending_cleanups"], reloaded.snapshot()["pending_cleanups"])
            confirmed = reloaded.dispatch(
                "credential_cleanup_confirm",
                {"id": account["id"], "kind": "credentials"},
            )
            self.assertEqual([], confirmed["pending_cleanups"])
            self.assertEqual([], RelayAccountsDomain(root).snapshot()["pending_cleanups"])

    def test_removing_a_draft_only_account_cancels_out_to_a_clean_draft(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            domain = RelayAccountsDomain(Path(directory))
            core = CoreStore(domains=[domain])

            def relay_dirty() -> bool:
                return core.snapshot()["drafts"]["relay_accounts"]["dirty"]

            self.assertFalse(relay_dirty())
            account = core.dispatch(
                {
                    "domain": "relay_accounts",
                    "type": "account.add",
                    "payload": {"type": "newapi", "label": "Relay Draft", "origin": "https://relay.example.test"},
                }
            )
            self.assertTrue(relay_dirty())
            account_id = core.snapshot()["domains"]["relay_accounts"]["accounts"][0]["id"]
            core.dispatch({"domain": "relay_accounts", "type": "account.delete", "payload": {"id": account_id}})
            # The add was undone before Apply, so the draft must be clean again:
            # closing the relay window must not ask to discard changes that
            # never effectively existed.
            self.assertFalse(relay_dirty())
            snapshot = core.snapshot()["domains"]["relay_accounts"]
            self.assertEqual([], snapshot["accounts"])
            self.assertEqual([], snapshot["stations"])

            # A persisted account is still a real deletion and must stage.
            applied = core.dispatch(
                {
                    "domain": "relay_accounts",
                    "type": "account.add",
                    "payload": {"type": "newapi", "label": "Relay Kept", "origin": "https://relay.example.test"},
                }
            )
            kept_id = core.snapshot()["domains"]["relay_accounts"]["accounts"][0]["id"]
            core.apply("relay_accounts", revision=core.revision)
            self.assertFalse(relay_dirty())
            core.dispatch({"domain": "relay_accounts", "type": "account.delete", "payload": {"id": kept_id}})
            self.assertTrue(relay_dirty())
            self.assertEqual([], domain.snapshot()["accounts"])

    def test_disabling_password_remember_clears_the_private_file_on_apply(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            domain = RelayAccountsDomain(root)
            account = domain.dispatch(
                "account.add",
                {
                    "type": "sub2api",
                    "label": "Relay Password",
                    "origin": "https://relay.example.test",
                    "remember_password": True,
                },
            )["accounts"][0]
            domain.accept_login_result(
                account["id"],
                username="account-a@example.test",
                access_token="replace-access-token",
                password="replace-password",
            )
            domain.apply()

            disabled = domain.dispatch(
                "account.update",
                {"id": account["id"], "remember_password": False},
            )
            self.assertFalse(disabled["accounts"][0]["remember_password"])
            self.assertFalse(disabled["accounts"][0]["password_saved"])
            self.assertEqual([], disabled["pending_cleanups"])
            persisted = (root / ".litellm-runtime" / "relay-accounts.json").read_text()
            self.assertIn("replace-password", persisted)
            self.assertIn("replace-access-token", persisted)
            domain.apply()
            persisted = (root / ".litellm-runtime" / "relay-accounts.json").read_text()
            self.assertNotIn("replace-password", persisted)
            self.assertIn("replace-access-token", persisted)
            restarted = RelayAccountsDomain(root)
            self.assertTrue(restarted.secret_present("session", account["id"]))
            self.assertFalse(restarted.secret_present("password", account["id"]))
            self.assertEqual([], restarted.snapshot()["pending_cleanups"])

    def test_remembered_password_is_private_and_restores_without_a_browser_window(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            domain = RelayAccountsDomain(root)
            account = domain.dispatch(
                "account.add",
                {
                    "type": "sub2api",
                    "label": "Relay Password",
                    "origin": "https://relay.example.test",
                    "remember_password": True,
                },
            )["accounts"][0]
            accepted = domain.accept_login_result(
                account["id"],
                username="account-a@example.test",
                access_token="replace-access-token",
                password="replace-password",
            )
            domain.apply()
            self.assertTrue(accepted["password_saved"])
            self.assertNotIn("password", accepted)

            storage = root / ".litellm-runtime" / "relay-accounts.json"
            self.assertEqual(0o600, storage.stat().st_mode & 0o777)
            self.assertIn("replace-password", storage.read_text(encoding="utf-8"))

            fake = FakeRelayHTTPClient(
                {},
                errors={"/api/v1/auth/me": RelaySessionRejectedError()},
                password_login_result={
                    "username": "account-a@example.test",
                    "cookie": "",
                    "access_token": "replace-new-token",
                    "refresh_token": "replace-refresh-token",
                },
            )
            restored_domain = RelayAccountsDomain(root, http_client=fake)
            restored = restored_domain.restore_saved_password(account["id"])
            self.assertEqual("signed_in", restored["login_status"])
            self.assertTrue(restored["password_saved"])
            self.assertEqual(
                [("https://relay.example.test", "sub2api", "account-a@example.test", "replace-password")],
                fake.password_logins,
            )

    def test_a_page_signs_in_with_a_password_instead_of_a_browser_cookie(self) -> None:
        """The browser host has no WebKit, so Core posts the station's own form.

        A cookie another tab minted is unreadable from the page, and the
        station's login page cannot run under this app's origin.  What the page
        can do is send the account and password the person typed; Core performs
        the login over HTTP and the session still crosses the one verified
        boundary.  Pending is the add flow: the account shell exists only
        because this attempt succeeded.
        """

        fake = FakeRelayHTTPClient(
            {},
            password_login_result={
                "username": "account-a@example.test",
                "cookie": "session=replace-page-cookie",
                "access_token": "replace-page-token",
                "refresh_token": "",
                "user_id": "2411",
            },
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            relay = RelayAccountsDomain(root, http_client=fake)
            core = CoreStore(domains=[relay])
            account_id = "login-page-0123456789abcdef0123"

            result = core.accept_relay_login(
                account_id=account_id,
                account_type="newapi",
                label="Page Station",
                origin="https://relay.example.test",
                username="account-a@example.test",
                password="replace-page-password",
                station_name="Page Station",
                station_type="newapi",
                station_origin="https://relay.example.test",
                remember_password=True,
                pending_account=True,
            )

            self.assertEqual("signed_in", result["login_status"])
            self.assertEqual(
                [("https://relay.example.test", "newapi", "account-a@example.test", "replace-page-password")],
                fake.password_logins,
            )
            account = core.snapshot()["domains"]["relay_accounts"]["accounts"][0]
            self.assertEqual("signed_in", account["login_status"])
            self.assertTrue(account["remember_password"])
            self.assertTrue(account["password_saved"])
            persisted = json.loads(
                (root / ".litellm-runtime" / "relay-accounts.json").read_text(encoding="utf-8")
            )
            self.assertEqual([account_id], [item["id"] for item in persisted["accounts"]])
            self.assertEqual("2411", persisted["accounts"][0]["user_id"])
            self.assertIn("replace-page-cookie", persisted["accounts"][0]["session"]["cookie"])

    def test_a_refused_page_sign_in_names_the_reason_and_leaves_nothing(self) -> None:
        """A pending account exists only because its first sign-in worked.

        The page's form has three answers the person can act on differently: a
        rejected credential (retype it), a station at its concurrent-session
        limit (sign out elsewhere, do not retype), and a station that was never
        reached (check the address).  Flattening them into one code is what
        sends someone to retype a password the station never questioned, so the
        code is the answer's own noun and the rollback leaves no half-created
        account behind.
        """

        cases = (
            (RelayAccountsError("Relay username or password is invalid"), "relay_login_rejected"),
            (RelaySessionLimitError(), "relay_session_limit"),
            (RelayTransportError(), "relay_unreachable"),
        )
        for failure, code in cases:
            with self.subTest(code=code):
                fake = FakeRelayHTTPClient({}, password_login_result=failure)
                with tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    relay = RelayAccountsDomain(root, http_client=fake)
                    core = CoreStore(domains=[relay])
                    with self.assertRaises(CoreError) as raised:
                        core.accept_relay_login(
                            account_id="login-page-0123456789abcdef0123",
                            account_type="newapi",
                            label="Page Station",
                            origin="https://relay.example.test",
                            username="account-a@example.test",
                            password="replace-page-password",
                            pending_account=True,
                        )
                    self.assertEqual(code, raised.exception.code)
                    self.assertEqual([], core.snapshot()["domains"]["relay_accounts"]["accounts"])
                    self.assertEqual([], json.loads(
                        (root / ".litellm-runtime" / "relay-accounts.json").read_text(encoding="utf-8")
                    )["accounts"])

    def test_account_delete_supersedes_a_pending_password_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            domain = RelayAccountsDomain(directory)
            account = domain.dispatch(
                "account.add",
                {
                    "type": "newapi",
                    "label": "Relay One",
                    "origin": "https://relay.example.test",
                    "remember_password": True,
                },
            )["accounts"][0]
            domain.dispatch("account.update", {"id": account["id"], "remember_password": False})

            deleted = domain.dispatch("account.delete", {"id": account["id"]})
            self.assertEqual(
                [
                    {
                        "account_id": account["id"],
                        "label": "Relay One",
                        "kind": "credentials",
                    }
                ],
                deleted["pending_cleanups"],
            )

    def test_public_relay_origins_require_https_but_local_loopback_is_allowed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            domain = RelayAccountsDomain(directory)
            for origin in ("http://relay.example.test", "http://192.0.2.8"):
                with self.subTest(origin=origin), self.assertRaisesRegex(RelayAccountsError, "HTTPS"):
                    domain.dispatch("add", {"type": "newapi", "label": "Relay", "origin": origin})
            for origin in ("http://localhost:3000", "http://127.0.0.1:3000", "http://[::1]:3000"):
                with self.subTest(origin=origin):
                    result = domain.dispatch("add", {"type": "newapi", "label": origin, "origin": origin})
                    self.assertEqual(origin, result["accounts"][-1]["origin"])

    def test_relay_origin_add_accepts_host_without_scheme_or_api_base_path(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            domain = RelayAccountsDomain(directory)
            for origin in ("relay.example.test", "relay.example.test/v1", "https://relay.example.test/"):
                with self.subTest(origin=origin):
                    result = domain.dispatch(
                        "account.add",
                        {"type": "newapi", "label": origin, "origin": origin},
                    )
                    self.assertEqual("https://relay.example.test", result["accounts"][-1]["origin"])

    def test_core_restores_a_native_session_without_importing_provider_models(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fake = FakeRelayHTTPClient(
                {
                    "/api/user/models": {"data": ["model-a"]},
                    "/api/token/?p=1&size=100": {
                        "data": {"items": [{"id": 7, "name": "known-key", "status": 1, "key": "replace-key"}]}
                    },
                    "/api/user/self": {"data": {"quota": 1_000_000}},
                    "/api/status": {"data": {"quota_per_unit": 500_000}},
                }
            )
            relay = RelayAccountsDomain(root, http_client=fake)
            account = relay.dispatch(
                "add",
                {"type": "newapi", "label": "Relay", "origin": "https://relay.example.test"},
            )["accounts"][0]
            relay.accept_login_result(
                account["id"],
                username="previous-user",
                cookie="session=previous-cookie",
                access_token="previous-access-token",
            )
            relay.refresh_resources(account["id"])
            relay.apply()
            reloaded = RelayAccountsDomain(root, http_client=fake)
            # The login the stored session backs is durable, so it survives the
            # restart that reads it back.  What must not survive is a claim with
            # no credential behind it, which the test below states.
            self.assertEqual("signed_in", reloaded.snapshot()["accounts"][0]["login_status"])
            self.assertEqual(["newapi-7"], [item["id"] for item in reloaded.snapshot()["accounts"][0]["resources"]])
            providers = ProvidersModelsDomain(root / "config.yaml")
            core = CoreStore(
                metadata_path=root / ".litellm-runtime" / "core-state.json",
                domains=[reloaded, providers],
            )

            result = core.restore_relay_session(
                account_id=account["id"],
                account_type="newapi",
                label="Relay",
                origin="https://relay.example.test",
                login_status="signed_in",
                username="sample-user",
                cookie="session=restored-cookie",
                access_token="restored-access-token",
            )

            restored_snapshot = core.snapshot()
            self.assertEqual(
                ["newapi-7"],
                [item["id"] for item in restored_snapshot["domains"]["relay_accounts"]["accounts"][0]["resources"]],
            )
            core.refresh_relay_resources(account["id"], revision=core.revision)
            snapshot = core.snapshot()
            self.assertEqual("signed_in", result["login_status"])
            self.assertEqual("signed_in", snapshot["domains"]["relay_accounts"]["accounts"][0]["login_status"])
            self.assertFalse(snapshot["drafts"]["providers_models"]["dirty"])
            self.assertEqual([], snapshot["providers_models"]["providers"])
            self.assertTrue(reloaded.secret_present("session", account["id"]))
            snapshot_text = json.dumps(snapshot)
            self.assertNotIn("restored-cookie", snapshot_text)
            self.assertNotIn("restored-access-token", snapshot_text)

    def test_core_restores_a_remembered_cookie_when_native_memory_is_empty(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            relay = RelayAccountsDomain(root)
            account = relay.dispatch(
                "add",
                {
                    "type": "sub2api",
                    "label": "Relay",
                    "origin": "https://relay.example.test",
                    "remember_password": True,
                },
            )["accounts"][0]
            relay.accept_login_result(
                account["id"],
                username="account-a@example.test",
                cookie="session=remembered-cookie",
                password="replace-password",
            )
            relay.apply()
            fake = FakeRelayHTTPClient({"/api/v1/auth/me": {"data": {"email": "account-a@example.test"}}})
            reloaded = RelayAccountsDomain(root, http_client=fake)
            core = CoreStore(
                metadata_path=root / ".litellm-runtime" / "core-state.json",
                domains=[reloaded, ProvidersModelsDomain(root / "config.yaml")],
            )
            public_account = core.snapshot()["domains"]["relay_accounts"]["accounts"][0]
            self.assertIs(public_account["remember_password"], True)
            self.assertIs(public_account["password_saved"], True)

            result = core.restore_relay_session(
                account_id=account["id"],
                account_type="sub2api",
                label="Relay",
                origin="https://relay.example.test",
                login_status="signed_out",
            )

            # A stamp the window still covers answers the check on its own:
            # the login was observed moments ago, so asking again would only
            # repeat it -- and that round trip is what a pane entry used to pay
            # per mount, per machine.
            self.assertEqual("signed_in", result["login_status"])
            self.assertEqual([], fake.password_logins)
            self.assertEqual([], fake.requests)

            # With the window off, the same check is a real probe, and the
            # stored cookie is what answers it: the login Core already holds is
            # asked whether it still works instead of the station being made to
            # mint another session.
            settings = root / "runtime-settings.env"
            settings.write_text("YOUNG_ROUTER_RELAY_SESSION_RECHECK_SECONDS=0\n", encoding="utf-8")
            with mock.patch("young_router.core.domains._shared._default_runtime_settings_path", return_value=settings):
                result = core.restore_relay_session(
                    account_id=account["id"],
                    account_type="sub2api",
                    label="Relay",
                    origin="https://relay.example.test",
                    login_status="signed_out",
                )
            self.assertEqual("signed_in", result["login_status"])
            self.assertEqual([], fake.password_logins)
            self.assertEqual(
                [
                    (
                        "https://relay.example.test",
                        "/api/v1/auth/me",
                        {"Cookie": "session=remembered-cookie"},
                    )
                ],
                fake.requests,
            )

    def test_a_page_host_that_has_not_asked_the_station_states_nothing(self) -> None:
        """``unknown`` is not ``signed_out``: the check must not invent an answer.

        The page host cannot read another origin's cookie, so its restore call
        carries no observation of its own.  It used to say ``signed_out`` --
        the value it happened to mean "please check" -- and Core recorded that
        as a determined 未登录 with a fresh stamp: an answer the station was
        never asked for, and (now that a login state travels) one that was then
        synced to every other machine as if it had been observed.
        """

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fake = FakeRelayHTTPClient({})
            relay = RelayAccountsDomain(root, http_client=fake)
            account = relay.dispatch(
                "add",
                {"type": "newapi", "label": "Relay", "origin": "https://relay.example.test"},
            )["accounts"][0]
            core = CoreStore(
                metadata_path=root / ".litellm-runtime" / "core-state.json",
                domains=[relay, ProvidersModelsDomain(root / "config.yaml")],
            )

            # Nothing to ask: no session, no remembered password.  The answer is
            # the state the account already held, and it was not observed.
            result = core.restore_relay_session(
                account_id=account["id"],
                account_type="newapi",
                label="Relay",
                origin="https://relay.example.test",
                login_status="unknown",
            )
            self.assertEqual("signed_out", result["login_status"])
            untouched = core.snapshot()["domains"]["relay_accounts"]["accounts"][0]
            self.assertIsNone(untouched["login_observed_seconds_ago"])
            self.assertFalse(relay.login_check_is_recent(account["id"]))
            self.assertEqual([], fake.requests)
            self.assertEqual([], fake.password_logins)

            # With a session on hand the same call *is* a check -- but a login
            # this Core just observed answers it: the observation is inside its
            # window, so nothing is asked again.
            relay.accept_login_result(
                account["id"],
                username="sample-user",
                cookie="session=replace-cookie",
                remember_password=True,
            )
            fake.requests.clear()
            result = core.restore_relay_session(
                account_id=account["id"],
                account_type="newapi",
                label="Relay",
                origin="https://relay.example.test",
                login_status="unknown",
            )
            self.assertEqual("signed_in", result["login_status"])
            self.assertEqual([], fake.requests)

            # Once the observation leaves its window the station is asked for
            # real, and the credential Core holds is what answers.
            settings = root / "runtime-settings.env"
            settings.write_text("YOUNG_ROUTER_RELAY_SESSION_RECHECK_SECONDS=0\n", encoding="utf-8")
            fake.responses["/api/user/self"] = {"data": {"username": "sample-user"}}
            with mock.patch("young_router.core.domains._shared._default_runtime_settings_path", return_value=settings):
                result = core.restore_relay_session(
                    account_id=account["id"],
                    account_type="newapi",
                    label="Relay",
                    origin="https://relay.example.test",
                    login_status="unknown",
                )
            self.assertEqual("signed_in", result["login_status"])
            self.assertGreater(len(fake.requests), 0)

    def test_a_remembered_password_signs_in_once_when_the_session_is_refused(self) -> None:
        """A saved login comes back on its own -- once, and only on a refusal.

        未登录 on an account whose password this app holds is a state the app can
        end by itself.  The check asks the stored session first (it mints
        nothing), and only a credential the station *refused* is replaced by a
        sign-in.  One attempt per refusal: once the station has minted a session,
        a later check verifies that session instead of asking for another --
        which is what makes an account at the site's concurrent-session cap
        unable to sign in at all.
        """

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fake = FakeRelayHTTPClient(
                {},
                password_login_result={
                    "username": "account-a@example.test",
                    "cookie": "session=minted-cookie",
                    "access_token": "minted-token",
                    "refresh_token": "",
                    "user_id": "42",
                },
            )
            relay = RelayAccountsDomain(root, http_client=fake)
            account = relay.dispatch(
                "add",
                {
                    "type": "sub2api",
                    "label": "Relay",
                    "origin": "https://relay.example.test",
                    "remember_password": True,
                },
            )["accounts"][0]
            relay.accept_login_result(
                account["id"],
                username="account-a@example.test",
                cookie="session=stale-cookie",
                password="remembered-password",
            )
            core = CoreStore(
                metadata_path=root / ".litellm-runtime" / "core-state.json",
                domains=[relay, ProvidersModelsDomain(root / "config.yaml")],
            )
            # The station refuses the stored session: the probe answers 401,
            # which is the station speaking about the credential.
            fake.errors["/api/v1/auth/me"] = RelaySessionRejectedError()
            settings = root / "runtime-settings.env"
            settings.write_text("YOUNG_ROUTER_RELAY_SESSION_RECHECK_SECONDS=0\n", encoding="utf-8")
            with mock.patch("young_router.core.domains._shared._default_runtime_settings_path", return_value=settings):
                result = core.restore_relay_session(
                    account_id=account["id"],
                    account_type="sub2api",
                    label="Relay",
                    origin="https://relay.example.test",
                    login_status="unknown",
                )
            self.assertEqual("signed_in", result["login_status"])
            self.assertEqual(
                [("https://relay.example.test", "sub2api", "account-a@example.test", "remembered-password")],
                fake.password_logins,
            )
            signed_in = core.snapshot()["domains"]["relay_accounts"]["accounts"][0]
            self.assertEqual("signed_in", signed_in["login_status"])
            self.assertIsNotNone(signed_in["login_observed_seconds_ago"])

            # The session the station minted is what the next check verifies:
            # no second sign-in, because one was never needed.
            fake.errors.clear()
            fake.responses["/api/v1/auth/me"] = {"data": {"email": "account-a@example.test"}}
            fake.requests.clear()
            with mock.patch("young_router.core.domains._shared._default_runtime_settings_path", return_value=settings):
                again = core.restore_relay_session(
                    account_id=account["id"],
                    account_type="sub2api",
                    label="Relay",
                    origin="https://relay.example.test",
                    login_status="unknown",
                )
            self.assertEqual("signed_in", again["login_status"])
            self.assertEqual(1, len(fake.password_logins))

    def test_a_refused_password_is_answered_as_signed_out_with_one_attempt(self) -> None:
        """A station that refuses the sign-in has stated the login.

        The attempt used to end as ``unknown`` -- the state the account held --
        so the pane could never say what the station had just said, and every
        entry asked again.  A refusal is a determined 未登录 (stamped once), and
        the wait it starts is what bounds the retries to one per window.
        """

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fake = FakeRelayHTTPClient(
                {},
                password_login_result=RelayPasswordRejectedError("Relay login was rejected"),
            )
            relay = RelayAccountsDomain(root, http_client=fake)
            account = relay.dispatch(
                "add",
                {
                    "type": "sub2api",
                    "label": "Relay",
                    "origin": "https://relay.example.test",
                    "remember_password": True,
                },
            )["accounts"][0]
            relay.accept_login_result(
                account["id"],
                username="account-a@example.test",
                cookie="session=stale-cookie",
                password="an-old-password",
            )
            core = CoreStore(
                metadata_path=root / ".litellm-runtime" / "core-state.json",
                domains=[relay, ProvidersModelsDomain(root / "config.yaml")],
            )
            fake.errors["/api/v1/auth/me"] = RelaySessionRejectedError()
            settings = root / "runtime-settings.env"
            settings.write_text("YOUNG_ROUTER_RELAY_SESSION_RECHECK_SECONDS=0\n", encoding="utf-8")
            with mock.patch("young_router.core.domains._shared._default_runtime_settings_path", return_value=settings):
                result = core.restore_relay_session(
                    account_id=account["id"],
                    account_type="sub2api",
                    label="Relay",
                    origin="https://relay.example.test",
                    login_status="unknown",
                )
            self.assertEqual("signed_out", result["login_status"])
            self.assertEqual(1, len(fake.password_logins))
            stamped = core.snapshot()["domains"]["relay_accounts"]["accounts"][0]
            self.assertEqual("signed_out", stamped["login_status"])
            self.assertIsNotNone(stamped["login_observed_seconds_ago"])

            # Inside the refusal window nothing is asked again: the wait is the
            # station's own answer to this credential, not a cooldown this app
            # invented.
            fake.requests.clear()
            with mock.patch("young_router.core.domains._shared._default_runtime_settings_path", return_value=settings):
                again = core.restore_relay_session(
                    account_id=account["id"],
                    account_type="sub2api",
                    label="Relay",
                    origin="https://relay.example.test",
                    login_status="unknown",
                )
            self.assertEqual("signed_out", again["login_status"])
            self.assertEqual(1, len(fake.password_logins))

    def test_an_unreachable_station_signs_nothing_in(self) -> None:
        """A dropped connection is not the station saying no.

        The same check that signs in after a refusal must record nothing when
        nothing answered: a timeout is a fact about the network, and treating it
        as 未登录 is what retired a login the user still held.
        """

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fake = FakeRelayHTTPClient({})
            relay = RelayAccountsDomain(root, http_client=fake)
            account = relay.dispatch(
                "add",
                {
                    "type": "sub2api",
                    "label": "Relay",
                    "origin": "https://relay.example.test",
                    "remember_password": True,
                },
            )["accounts"][0]
            relay.accept_login_result(
                account["id"],
                username="account-a@example.test",
                cookie="session=held-cookie",
                password="remembered-password",
            )
            core = CoreStore(
                metadata_path=root / ".litellm-runtime" / "core-state.json",
                domains=[relay, ProvidersModelsDomain(root / "config.yaml")],
            )
            fake.errors["/api/v1/auth/me"] = RelayTransportError()
            settings = root / "runtime-settings.env"
            settings.write_text("YOUNG_ROUTER_RELAY_SESSION_RECHECK_SECONDS=0\n", encoding="utf-8")
            before = core.snapshot()["domains"]["relay_accounts"]["accounts"][0]
            with mock.patch("young_router.core.domains._shared._default_runtime_settings_path", return_value=settings):
                result = core.restore_relay_session(
                    account_id=account["id"],
                    account_type="sub2api",
                    label="Relay",
                    origin="https://relay.example.test",
                    login_status="unknown",
                )
            self.assertEqual("signed_in", result["login_status"])
            self.assertEqual([], fake.password_logins)
            after = core.snapshot()["domains"]["relay_accounts"]["accounts"][0]
            self.assertEqual(before["login_status"], after["login_status"])
            self.assertEqual(before["login_observed_seconds_ago"] is None, after["login_observed_seconds_ago"] is None)

    def test_a_key_the_account_cannot_list_still_answers_with_the_saved_key(self) -> None:
        """未登录 is a state of the login, not of the keys this app holds.

        获取模型 for a station key asks two questions: which key is this (the
        account's own key list), and what does it serve (one gateway read with
        the key).  The first used to be a precondition, so an account whose key
        list was cleared -- or never read because the station could not be asked
        -- refused the listing even though the credential was on disk.  The key
        is the credential; the list is one way to learn it, never the only one.
        """

        with tempfile.TemporaryDirectory() as directory:
            domain = RelayAccountsDomain(directory)
            account_id = domain.dispatch(
                "add",
                {"type": "sub2api", "label": "Sub Relay", "origin": "https://sub.example.test"},
            )["accounts"][0]["id"]
            domain.accept_login_result(account_id, username="sample@example.test", cookie="session=fixture-cookie")
            account = domain.snapshot()["accounts"][0]
            # A key the document carries: no session can list it, and none has to.
            source = {
                "station_id": account["station_id"],
                "account_id": account_id,
                "resource_id": "sub2api-404",
            }
            materials = domain.binding_materials(
                [source],
                slot_credentials={(account_id, "sub2api-404"): "sk-saved-key"},
                catalogs=False,
            )
            self.assertEqual([], materials["issues"])
            self.assertEqual("sk-saved-key", materials["resources"][0]["api_key"])
            self.assertEqual("sub2api-404", materials["resources"][0]["resource_id"])
            # The address is the station the key was minted on: a key that
            # states no base URL still knows where it works.
            self.assertEqual("https://sub.example.test", materials["resources"][0]["api_base"])
            # And the source resolves without the key list, so an import of a
            # key the account cannot enumerate is not refused either.
            resolved = domain.binding_source(source)
            self.assertEqual("sub2api-404", resolved["resource_id"])

    def test_the_post_login_question_keeps_the_password_only_when_asked(self) -> None:
        """记住密码 keeps the typed password; 仅记住登录态 keeps only the login.

        The two answers the native hosts offer.  A page host has no credential
        store of its own, so the session has to live in Core -- and it must
        live there for *both* answers, or "session only" means "sign in again
        next time", which is what exhausts a station's concurrent-session cap.
        """

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            relay = RelayAccountsDomain(root)
            account = relay.dispatch(
                "add",
                {"type": "newapi", "label": "Relay", "origin": "https://relay.example.test"},
            )["accounts"][0]
            relay.accept_login_result(
                account["id"],
                username="sample-user",
                cookie="session=replace-cookie",
                remember_session=True,
            )
            # A session-only login still keeps the session: the login is the
            # floor, not a reward for remembering the password.
            self.assertTrue(relay.secret_present("session", account["id"]))
            self.assertFalse(relay.snapshot()["accounts"][0]["remember_password"])
            self.assertFalse(relay.snapshot()["accounts"][0]["password_saved"])

            # 记住密码: the password the person typed into the station's page is
            # kept, and the login stays.
            relay.capture_password(account["id"], "typed-password")
            kept = relay.settle_captured_password(account["id"], keep=True)
            self.assertTrue(kept["remember_password"])
            self.assertTrue(kept["password_saved"])
            self.assertTrue(relay.secret_present("session", account["id"]))
            self.assertEqual("typed-password", relay.trusted_secret_value("password", account["id"]))

            # 仅记住登录态 on the next sign-in clears the password and keeps the
            # login -- the captured value is spent either way.
            relay.capture_password(account["id"], "another-password")
            with mock.patch.object(relay, "cache_login_key_values") as cache_keys:
                dropped = relay.settle_captured_password(account["id"], keep=False)
            cache_keys.assert_called_once_with(account["id"], "another-password")
            self.assertFalse(dropped["remember_password"])
            self.assertFalse(dropped["password_saved"])
            self.assertTrue(relay.secret_present("session", account["id"]))

            # An account told not to keep its login drops the session too.
            relay.accept_login_result(
                account["id"],
                username="sample-user",
                cookie="session=replace-cookie",
                remember_session=False,
            )
            self.assertFalse(relay.secret_present("session", account["id"]))

    def test_a_proven_session_is_not_signed_out_by_the_hosts_own_probe(self) -> None:
        """A routine session check must not rewrite a verified login.

        The account pane asks the host to restore a saved session on every
        mount, and the host's restore answers from the same session store Core
        already holds.  When that probe failed (a native round trip that timed
        out, a station that answered a public endpoint differently) the account
        was recorded as signed out — even though Core still held the verified
        session, and the row then reported 未登录 until the next authenticated
        read silently repaired it.

        The two observations are kept apart now: a probe cannot sign out a
        session Core can still use, while a station that actually rejected its
        own session is still recorded, and an account with no session at all is
        still signed out by the probe.
        """

        responses = {
            "/api/user/models": {"success": True, "data": ["chat-a"]},
            "/api/token/?p=1&size=100": {
                "success": True,
                "data": {"items": [{"id": 7, "status": 1, "key": "masked"}]},
            },
        }
        fake = FakeRelayHTTPClient(responses)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            relay = RelayAccountsDomain(root, http_client=fake)
            account = relay.dispatch(
                "add",
                {"type": "newapi", "label": "Relay", "origin": "https://relay.example.test"},
            )["accounts"][0]
            providers = ProvidersModelsDomain(root / "config.yaml")
            core = CoreStore(
                metadata_path=root / ".litellm-runtime" / "core-state.json",
                domains=[relay, providers],
            )
            core.accept_relay_login(
                account_id=account["id"],
                account_type="newapi",
                label="Relay",
                origin="https://relay.example.test",
                username="sample-user",
                cookie="session=replace-cookie",
            )
            core.refresh_relay_resources(account["id"], revision=core.revision)

            # The host's probe answers signed_out while Core still holds the
            # verified session.  That is an observation about the probe, not
            # about the login, so the row stays signed in.
            result = core.restore_relay_session(
                account_id=account["id"],
                account_type="newapi",
                label="Relay",
                origin="https://relay.example.test",
                login_status="signed_out",
            )

            self.assertEqual("signed_in", result["login_status"])
            account_snapshot = core.snapshot()["domains"]["relay_accounts"]["accounts"][0]
            self.assertEqual("signed_in", account_snapshot["login_status"])
            self.assertTrue(relay.secret_present("session", account["id"]))
            # The probe states nothing about the station's keys either.
            self.assertEqual(["newapi-7"], [item["id"] for item in account_snapshot["resources"]])
            self.assertEqual("ready", account_snapshot["resource_status"])

            # A station that actually rejected its own session is recorded as
            # that answer, and the credential is *kept*: it is the only thing
            # that can be asked whether the refusal still stands, and asking is
            # what avoids minting one more session on an account whose session
            # count is the thing that runs out.
            result = core.restore_relay_session(
                account_id=account["id"],
                account_type="newapi",
                label="Relay",
                origin="https://relay.example.test",
                login_status="expired",
            )
            self.assertEqual("expired", result["login_status"])
            self.assertTrue(relay.secret_present("session", account["id"]))

            # Nothing is held for an account that reaches Core without a
            # session: a signed-out probe still reads as signed out.
            bare = relay.dispatch(
                "add",
                {"type": "newapi", "label": "Bare", "origin": "https://bare.example.test"},
            )["accounts"][-1]
            result = core.restore_relay_session(
                account_id=bare["id"],
                account_type="newapi",
                label="Bare",
                origin="https://bare.example.test",
                login_status="signed_out",
            )
            self.assertEqual("signed_out", result["login_status"])

    def test_a_mount_that_learns_nothing_leaves_the_shared_revision_alone(self) -> None:
        """A login check that settles on the same status changes nothing.

        The pane restores a saved session on every mount, and the host answers
        from the store Core already holds.  Advancing the shared revision for
        that answer invalidated every open window's snapshot for a fact they
        already had — and a pane that had just read the state then raced its
        own Apply against the background check and reported 更改未生效 over an
        edit that had landed.  The revision moves only when the projection
        does.
        """

        responses = {
            "/api/user/models": {"success": True, "data": ["chat-a"]},
            "/api/token/?p=1&size=100": {
                "success": True,
                "data": {"items": [{"id": 7, "status": 1, "key": "masked"}]},
            },
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            relay = RelayAccountsDomain(root, http_client=FakeRelayHTTPClient(responses))
            account = relay.dispatch(
                "add",
                {"type": "newapi", "label": "Relay", "origin": "https://relay.example.test"},
            )["accounts"][0]
            providers = ProvidersModelsDomain(root / "config.yaml")
            core = CoreStore(
                metadata_path=root / ".litellm-runtime" / "core-state.json",
                domains=[relay, providers],
            )
            core.accept_relay_login(
                account_id=account["id"],
                account_type="newapi",
                label="Relay",
                origin="https://relay.example.test",
                username="sample-user",
                cookie="session=replace-cookie",
            )
            mount = {
                "account_id": account["id"],
                "account_type": "newapi",
                "label": "Relay",
                "origin": "https://relay.example.test",
                "login_status": "signed_in",
                "username": "sample-user",
                "cookie": "session=replace-cookie",
            }
            core.restore_relay_session(**mount)
            settled = core.revision
            # Every later mount of the same account, with the same session.
            core.restore_relay_session(**mount)
            self.assertEqual(settled, core.revision)

    def test_a_recent_signed_out_observation_does_not_skip_the_first_login_attempt(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fake = FakeRelayHTTPClient(
                {},
                errors={"/api/user/self": RelaySessionRejectedError()},
                password_login_result=RelayPasswordRejectedError("Relay username or password is invalid"),
            )
            domain = RelayAccountsDomain(root, http_client=fake)
            account_id = domain.dispatch(
                "add",
                {"type": "newapi", "label": "Relay", "origin": "https://relay.example.test", "remember_password": True},
            )["accounts"][0]["id"]
            domain.accept_login_result(
                account_id,
                username="account-a@example.test",
                cookie="session=replace-cookie",
                password="replace-password",
            )
            core = CoreStore(
                metadata_path=root / ".litellm-runtime" / "core-state.json",
                domains=[domain, ProvidersModelsDomain(root / "config.yaml")],
            )
            domain.set_login_status(account_id, "signed_out")

            def mount() -> tuple[str, int]:
                before = len(fake.requests) + len(fake.password_logins)
                result = core.restore_relay_session(
                    account_id=account_id,
                    account_type="newapi",
                    label="Relay",
                    origin="https://relay.example.test",
                    login_status="signed_out",
                )
                return result["login_status"], len(fake.requests) + len(fake.password_logins) - before

            # The first check is the answer: the station is asked, and refuses.
            status, cost = mount()
            self.assertEqual("signed_out", status)
            self.assertEqual(2, cost)  # One profile GET and one login POST.
            self.assertEqual("rejected", domain.snapshot()["accounts"][0]["login_failure"])

            # Every later mount inside the window settles on that answer and
            # pays nothing at all.
            for _ in range(3):
                status, cost = mount()
                self.assertEqual("signed_out", status)
                self.assertEqual(0, cost)

    def test_background_session_check_recovers_a_determined_logout_once(self) -> None:
        cases = (
            (RelaySessionRejectedError(), None, "signed_in", None, 1),
            (None, None, "signed_in", None, 1),  # Saved password, no stored session.
            (RelaySessionRejectedError(), RelaySessionLimitError(), "expired", "session_limit", 1),
            (RelaySessionRejectedError(), RelayTransportError(), "expired", "unavailable", 1),
            (RelayTransportError(), None, "signed_in", None, 0),
            (RelayAccountsError("Relay request was rejected"), None, "signed_in", None, 0),
        )
        for read_error, login_error, status, failure, posts in cases:
            with self.subTest(read_error=read_error, login_error=login_error), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                http = FakeRelayHTTPClient(
                    {},
                    errors={"/api/user/self": read_error} if read_error else {},
                    password_login_result=login_error or {"username": "sample-user", "cookie": "session=renewed"},
                )
                relay = RelayAccountsDomain(root, http_client=http)
                account_id = relay.dispatch(
                    "add", {"type": "newapi", "label": "Relay", "origin": "https://relay.example.test"}
                )["accounts"][0]["id"]
                with mock.patch.object(relay_accounts, "_utc_now_iso", return_value="2000-01-01T00:00:00Z"):
                    relay.accept_login_result(
                        account_id, username="sample-user", cookie="session=old", password="sample-password",
                        remember_password=True, remember_session=read_error is not None,
                    )
                    if read_error is None:
                        relay.set_login_status(account_id, "signed_out")
                relay.apply()
                core = CoreStore(domains=[relay])

                # Run the same batch the timer uses, with no settings pane open.
                maintenance = core.relay_maintenance()
                accounts = core._relay_maintenance_accounts()[RELAY_LOGIN]
                self.assertEqual([account_id], accounts)
                maintenance._run_due(RELAY_LOGIN, accounts)
                row = core.snapshot()["domains"]["relay_accounts"]["accounts"][0]
                self.assertEqual((status, failure), (row["login_status"], row.get("login_failure")))
                self.assertEqual(posts, len(http.password_logins))
                # Password-only mode permits a sign-in but does not retain the
                # session across restarts.
                persisted_status = status if read_error is not None else "unknown"
                self.assertEqual(persisted_status, RelayAccountsDomain(root).snapshot()["accounts"][0]["login_status"])
                task = next(r for r in core.log_view("scheduled-tasks")["log"]["records"] if r["id"] == RELAY_LOGIN)
                run = task["history"][0]
                if login_error or not posts:
                    self.assertEqual("failed", run["outcome"])
                    self.assertEqual("restore_login" if login_error else "check_session", run["issues"][0]["phase"])
                else:
                    self.assertEqual("succeeded", run["outcome"])

                if login_error:
                    core.restore_relay_session(
                        account_id=account_id, account_type="newapi", label="Relay",
                        origin="https://relay.example.test", login_status="unknown",
                    )
                    self.assertEqual(1, len(http.password_logins))

    def test_a_fresh_login_observation_answers_the_panes_own_recheck(self) -> None:
        """One station round trip answers every check inside the window.

        The account pane re-checks its station session on every mount, so
        without a window each entry re-probed the site.  Core keeps the
        observation instead: a login it determined inside the window answers
        the next check -- 已登录 from the session it holds, and 未登录 from the
        refusal it recorded.  A login it cannot vouch for (a restart, an
        expired one, or an account no check has ever answered for) always gets
        a real probe.  The window is a runtime threshold, and 0 turns the
        short-circuit off.
        """

        responses = {
            "/api/user/models": {"success": True, "data": ["chat-a"]},
            "/api/token/?p=1&size=100": {
                "success": True,
                "data": {"items": [{"id": 7, "status": 1, "key": "masked"}]},
            },
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            settings = root / "runtime-settings.env"
            domain = RelayAccountsDomain(root, http_client=FakeRelayHTTPClient(responses))
            account_id = domain.dispatch(
                "add",
                {"type": "newapi", "label": "Relay", "origin": "https://relay.example.test"},
            )["accounts"][0]["id"]

            # Nothing observed yet: a check is not reused.
            self.assertFalse(domain.login_check_is_recent(account_id))
            # The pane reads the window from the relay projection, so both sides
            # apply one number.
            self.assertIsInstance(domain.snapshot()["session_recheck_seconds"], float)

            domain.accept_login_result(account_id, username="sample-user", cookie="session=replace-cookie")

            self.assertTrue(domain.login_check_is_recent(account_id))
            account = domain.snapshot()["accounts"][0]
            # The pane ages the observation itself, so it can decide before it
            # asks the host for anything.
            self.assertIsInstance(account["login_observed_seconds_ago"], float)
            self.assertLess(account["login_observed_seconds_ago"], 5.0)

            # A recorded rejection is a fresh observation too, and it retires
            # the session the window was describing.
            domain.set_login_status(account_id, "expired")
            self.assertFalse(domain.login_check_is_recent(account_id))

            # A window of 0 re-checks on every mount by definition.
            domain.accept_login_result(account_id, username="sample-user", cookie="session=replace-cookie")
            settings.write_text(
                "YOUNG_ROUTER_RELAY_SESSION_RECHECK_SECONDS=0\n",
                encoding="utf-8",
            )
            with mock.patch("young_router.core.domains._shared._default_runtime_settings_path", return_value=settings):
                self.assertFalse(domain.login_check_is_recent(account_id))
                settings.write_text(
                    "YOUNG_ROUTER_RELAY_SESSION_RECHECK_SECONDS=600\n",
                    encoding="utf-8",
                )
                self.assertTrue(domain.login_check_is_recent(account_id))

            # A stored observation older than the window is probed again.
            domain.apply()
            stored = root / ".litellm-runtime" / "relay-accounts.json"
            aged = json.loads(stored.read_text(encoding="utf-8"))
            aged["accounts"][0]["login_status"] = "signed_out"
            aged["accounts"][0]["login_observed_at"] = "2000-01-01T00:00:00Z"
            stored.write_text(json.dumps(aged), encoding="utf-8")
            domain.reload()
            with mock.patch("young_router.core.domains._shared._default_runtime_settings_path", return_value=settings):
                self.assertFalse(domain.login_check_is_recent(account_id))

    def test_a_working_cookie_is_never_replaced_by_a_sign_in(self) -> None:
        """Probe the stored session first; only a refusal may start a sign-in.

        Signing in is the one-way step: it asks the station to mint another
        session, and an account at the site's concurrent-session cap can then
        never sign in again -- including from a password nobody changed.  So the
        stored cookie is always *asked* whether it still works, and a session the
        station still accepts is reused.  Any other order -- renewing from the
        remembered password whenever the recorded observation says ``expired`` --
        is what made every pane entry consume one more session.
        """

        class ProbingStation:
            """The cookie works; the password form is capped."""

            def __init__(self) -> None:
                self.calls: list[tuple[str, str]] = []

            def json(self, origin: str, path: str, *, headers: dict[str, str]) -> object:
                self.calls.append(("GET", path))
                return {"data": {"username": "sample-user", "id": 80}}

            def post(self, origin: str, path: str, *, headers: dict[str, str], body: object = None) -> object:
                self.calls.append(("POST", path))
                return {"data": {"key": "sk-replace-value"}}

            def password_login(self, origin: str, account_type: str, username: str, password: str) -> object:
                self.calls.append(("POST", "/api/user/login"))
                raise RelaySessionLimitError()

        with tempfile.TemporaryDirectory() as directory:
            station = ProbingStation()
            domain = RelayAccountsDomain(directory, http_client=station)
            account_id = domain.dispatch(
                "add",
                {"type": "newapi", "label": "Relay", "origin": "https://relay.example.test", "remember_password": True},
            )["accounts"][0]["id"]
            domain.accept_login_result(
                account_id,
                username="sample-user",
                cookie="session=replace-cookie",
                password="replace-password",
            )
            # The recorded observation alone must not force a sign-in: an
            # ``expired`` note is this app's own last word, and the cookie is
            # the thing that actually knows.
            domain.set_login_status(account_id, "expired")
            station.calls.clear()

            self.assertTrue(domain._renew_remembered_session(account_id))
            self.assertEqual([("GET", "/api/user/self")], station.calls)
            self.assertEqual([], [path for method, path in station.calls if path == "/api/user/login"])
            self.assertEqual("signed_in", domain.snapshot()["accounts"][0]["login_status"])

    def test_an_application_level_refusal_does_not_mint_another_session(self) -> None:
        """A 200 whose body refuses the session is not permission to sign in again.

        New API forks answer an expired or not-yet-accepted session with HTTP
        200 and ``{"success": false, "message": "未登录或登录已过期"}`` instead of a
        401, and which shape a deployment returns varies by route and by fork.
        Reading that body as a plain dead session made every pane entry mint one
        more station session until the account hit the site's concurrent-session
        cap, where even a correct password is refused.  A refusal is stated in
        either shape; only a read this app could not make says nothing.
        """

        import io
        import urllib.error

        class Response:
            status = 200

            def __init__(self, body: bytes) -> None:
                self.body = body

            def getcode(self) -> int:
                return self.status

            def read(self, _limit: int) -> bytes:
                return self.body

            def __enter__(self) -> "Response":
                return self

            def __exit__(self, *_args: object) -> None:
                return None

        class Opener:
            def __init__(self) -> None:
                self.paths: list[str] = []

            def open(self, request: object, timeout: float) -> Response:
                del timeout
                url = request.full_url  # type: ignore[attr-defined]
                self.paths.append(url.split(".test")[-1])
                if url.endswith("/api/user/login"):
                    # Even a correct password is refused once the cap is full,
                    # so a spurious sign-in is a session nobody can get back.
                    raise urllib.error.HTTPError(
                        url,
                        409,
                        "Conflict",
                        {},
                        io.BytesIO(json.dumps({"success": False, "code": "AUTH_SESSION_LIMIT"}).encode()),
                    )
                return Response(
                    json.dumps({"success": False, "message": "未登录或登录已过期", "data": None}).encode()
                )

        with tempfile.TemporaryDirectory() as directory:
            opener = Opener()
            domain = RelayAccountsDomain(directory, http_client=RelayHTTPClient(opener=opener))
            account_id = domain.dispatch(
                "add",
                {"type": "newapi", "label": "Relay", "origin": "https://relay.example.test", "remember_password": True},
            )["accounts"][0]["id"]
            domain.accept_login_result(
                account_id,
                username="sample-user",
                cookie="session=replace-cookie",
                password="replace-password",
                user_id=80,
            )
            domain.apply()

            # The probe is the answer, and the probe alone: the station was
            # asked once about the session it already holds, and no sign-in is
            # sent on the strength of that answer.
            self.assertIsNone(domain.restore_saved_session(account_id))
            self.assertEqual(["/api/user/self"], opener.paths)

            # A refusal the station actually stated is what permits a sign-in,
            # so the key read's renewal spends exactly one -- and the cap it
            # then hits is the answer that stops the loop, not a raised error
            # for a caller that asked for the key list.
            result = domain.refresh_resources(account_id)
            self.assertEqual(1, opener.paths.count("/api/user/login"))
            self.assertEqual("login_expired", result["resource_error"])
            self.assertEqual("expired", result["login_status"])

            # The cap's own wait is now in force: every later entry and every
            # later read is answered from the session on hand, and none of them
            # asks the station to mint another one.
            for _ in range(3):
                self.assertIsNone(domain.restore_saved_session(account_id))
                result = domain.refresh_resources(account_id)
                self.assertEqual("login_expired", result["resource_error"])
            self.assertEqual(1, opener.paths.count("/api/user/login"))
            # The refused session is not replaced: only the observation is,
            # and the credential stays on hand for the station to answer again.
            self.assertEqual("expired", domain.snapshot()["accounts"][0]["login_status"])
            self.assertTrue(domain._has_session_credentials(domain._accounts[domain._index(account_id)]))

    def test_a_non_login_envelope_failure_is_not_an_expired_session(self) -> None:
        """A ``success: false`` about something else is not a refused session.

        The envelope classification exists to catch a login refusal that arrives
        with a 200 status; widening it to every failed envelope would retire
        sessions over a missing permission or an unknown route, which is the
        same bug in the opposite direction.
        """

        from young_router.core.domains.relay_accounts import _payload_refuses_session

        self.assertTrue(
            _payload_refuses_session({"success": False, "message": "未登录或登录已过期", "data": None})
        )
        self.assertTrue(_payload_refuses_session({"success": False, "message": "Session expired"}))
        self.assertFalse(_payload_refuses_session({"success": False, "message": "无权访问", "data": None}))
        self.assertFalse(_payload_refuses_session({"success": False, "message": "permission denied"}))
        self.assertFalse(_payload_refuses_session({"success": True, "data": {"username": "u"}}))
        self.assertFalse(_payload_refuses_session({"data": None}))

    def test_one_session_probe_states_the_login_and_the_balance(self) -> None:
        """The read that proves a session is the read the balance comes from.

        A New API session probe and its account balance are one answer, and the
        entry used to pay for it twice: once to learn 已登录, then again behind a
        key-list refresh that had to finish before the pane could show a number
        it already had.  Both are settled in the single write the probe makes,
        and the refresh behind it asks only what the probe did not.
        """

        fake = FakeRelayHTTPClient(
            {
                "/api/user/self": {"data": {"username": "sample-user", "id": 80, "quota": 1_500_000}},
                "/api/status": {"data": {"quota_per_unit": 500_000}},
                "/api/user/models": {"data": ["model-a"]},
                "/api/token/?p=1&size=100": {
                    "data": {"items": [{"id": 7, "name": "known-key", "status": 1, "key": "replace-key"}]}
                },
            }
        )
        with tempfile.TemporaryDirectory() as directory:
            domain = RelayAccountsDomain(directory, http_client=fake)
            account_id = domain.dispatch(
                "add",
                {"type": "newapi", "label": "Relay", "origin": "https://relay.example.test", "remember_password": True},
            )["accounts"][0]["id"]
            domain.accept_login_result(
                account_id,
                username="sample-user",
                cookie="session=replace-cookie",
                remember_password=True,
            )
            fake.requests.clear()

            restored = domain.restore_saved_session(account_id)

            self.assertEqual("signed_in", restored["login_status"])
            self.assertEqual(3.0, restored["balance"])
            # One authenticated read, plus the site's own display unit.
            self.assertEqual(["/api/user/self", "/api/status"], [path for _, path, _ in fake.requests])

            fake.requests.clear()
            domain.refresh_resources(account_id)

            paths = [path for _, path, _ in fake.requests]
            self.assertNotIn("/api/user/self", paths)
            self.assertNotIn("/api/status", paths)
            self.assertIn("/api/token/?p=1&size=100", paths)
            self.assertEqual(3.0, domain.snapshot()["accounts"][0]["balance"])

    def test_a_hosts_verified_probe_does_not_state_the_balance(self) -> None:
        """The probe's quota is not the number this app shows.

        The macOS and Windows hosts verify a session themselves and hand Core
        the dashboard quota they read.  Measured live, that number and the
        profile API's answer disagreed by tens of dollars within seconds, and the
        row visibly changed under the user.  A sign-in therefore states the
        login only; the refresh behind it states the money once, from the reader
        every later refresh uses.
        """

        fake = FakeRelayHTTPClient(
            {
                "/api/status": {"data": {"quota_per_unit": 500_000}},
                "/api/user/models": {"data": ["model-a"]},
                "/api/token/?p=1&size=100": {
                    "data": {"items": [{"id": 7, "name": "known-key", "status": 1, "key": "replace-key"}]}
                },
                "/api/user/self": {"data": {"quota": 1_500_000}},
            }
        )
        with tempfile.TemporaryDirectory() as directory:
            domain = RelayAccountsDomain(directory, http_client=fake)
            account_id = domain.dispatch(
                "add",
                {"type": "newapi", "label": "Relay", "origin": "https://relay.example.test", "remember_password": True},
            )["accounts"][0]["id"]

            accepted = domain.accept_login_result(
                account_id,
                username="sample-user",
                cookie="session=replace-cookie",
                remember_password=True,
            )

            self.assertEqual("signed_in", accepted["login_status"])
            self.assertIsNone(accepted["balance"])
            # The two facts belong to one observation: the row never states 已登录
            # with a balance from an earlier session beside it.
            self.assertIsNotNone(accepted["login_observed_seconds_ago"])
            self.assertLess(accepted["login_observed_seconds_ago"], 5.0)
            # Nothing was read to invent a balance: the sign-in answered with
            # the login alone.
            self.assertEqual([], [path for _, path, _ in fake.requests])

            # The refresh behind the sign-in is the one that states the balance.
            fake.requests.clear()
            domain.refresh_resources(account_id)
            self.assertEqual(
                3.0,
                next(a for a in domain.snapshot()["accounts"] if a["id"] == account_id)["balance"],
            )

    def test_an_authenticated_read_is_also_the_login_observation(self) -> None:
        """A station that answered an authenticated read has accepted the session.

        Core holds the session, so the balance read is a login check that was
        already being paid for.  Recording it is what stops the entry from
        probing first and reading afterwards; a read the station dropped or
        refused states nothing and leaves the observation where it was.
        """

        class AnsweringStation(FakeRelayHTTPClient):
            def __init__(self, responses: dict[str, object], **kwargs: object) -> None:
                super().__init__(responses, **kwargs)
                self.balance_answers = True

            def json(self, origin: str, path: str, *, headers: dict[str, str]) -> object:
                if path == "/api/user/self" and not self.balance_answers:
                    self.requests.append((origin, path, dict(headers)))
                    raise RelayAccountsError("Relay account balance is unavailable")
                return super().json(origin, path, headers=headers)

        responses = {
            "/api/user/self": {"data": {"username": "sample-user", "id": 80, "quota": 1_500_000}},
            "/api/status": {"data": {"quota_per_unit": 500_000}},
            "/api/user/models": {"data": ["model-a"]},
            "/api/token/?p=1&size=100": {
                "data": {"items": [{"id": 7, "name": "known-key", "status": 1, "key": "replace-key"}]}
            },
        }
        with tempfile.TemporaryDirectory() as directory:
            station = AnsweringStation(responses)
            domain = RelayAccountsDomain(directory, http_client=station)
            account_id = domain.dispatch(
                "add",
                {"type": "newapi", "label": "Relay", "origin": "https://relay.example.test", "remember_password": True},
            )["accounts"][0]["id"]
            domain.accept_login_result(
                account_id,
                username="sample-user",
                cookie="session=replace-cookie",
                remember_password=True,
            )
            domain.set_login_status(account_id, "expired")

            domain.refresh_resources(account_id)

            account = domain.snapshot()["accounts"][0]
            self.assertEqual("signed_in", account["login_status"])
            self.assertIsNotNone(account["login_observed_seconds_ago"])
            self.assertLess(account["login_observed_seconds_ago"], 5.0)
            self.assertEqual(3.0, account["balance"])

            # The balance read did not answer, so the balance stays what the
            # last real answer said.  The key read did answer, and that is the
            # station accepting the same session: the account is signed in even
            # though the profile summary is stale.
            domain.set_login_status(account_id, "expired")
            station.balance_answers = False
            domain._balance_observations.clear()
            domain.refresh_resources(account_id)

            account = domain.snapshot()["accounts"][0]
            self.assertEqual("signed_in", account["login_status"])
            self.assertEqual(3.0, account["balance"])

    def test_a_refused_sign_in_starts_a_wait_instead_of_repeating(self) -> None:
        """A capped account is asked once, then left alone for the wait.

        One refusal is the station's answer about this moment; asking again a
        second later cannot change it, while every attempt asks for another
        session on an account whose session count is exactly what ran out.  The
        wait is what turns "one pane entry, one login attempt" into a bounded
        number of attempts, and a real sign-in clears it because that is a new
        fact rather than a repeat.
        """

        class CappedStation:

            def __init__(self) -> None:
                self.logins = 0

            def json(self, origin: str, path: str, *, headers: dict[str, str]) -> object:
                raise RelaySessionRejectedError()

            def post(self, origin: str, path: str, *, headers: dict[str, str], body: object = None) -> object:
                raise RelaySessionRejectedError()

            def password_login(self, origin: str, account_type: str, username: str, password: str) -> object:
                self.logins += 1
                raise RelaySessionLimitError()

        with tempfile.TemporaryDirectory() as directory:
            station = CappedStation()
            domain = RelayAccountsDomain(directory, http_client=station)
            account_id = domain.dispatch(
                "add",
                {"type": "newapi", "label": "Relay", "origin": "https://relay.example.test", "remember_password": True},
            )["accounts"][0]["id"]
            domain.accept_login_result(
                account_id,
                username="sample-user",
                cookie="session=replace-cookie",
                password="replace-password",
            )

            with self.assertRaises(RelaySessionLimitError):
                domain.restore_saved_password(account_id)
            self.assertEqual(1, station.logins)
            # Every later attempt inside the wait is held back, never sent.
            for _ in range(5):
                with self.assertRaises(RelayLoginBackoffError):
                    domain.restore_saved_password(account_id)
            self.assertEqual(1, station.logins)
            # The profile proved expiry. The cap explains why renewal failed.
            snapshot = domain.snapshot()["accounts"][0]
            self.assertEqual("expired", snapshot["login_status"])
            self.assertEqual("session_limit", snapshot["login_failure"])

            # A window of 0 asks immediately, which is what the setting means.
            domain.clear_login_refusal(account_id)
            with self.assertRaises(RelaySessionLimitError):
                domain.restore_saved_password(account_id)
            self.assertEqual(2, station.logins)

    def test_manual_prefill_only_releases_fields_to_the_saved_site(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            domain = RelayAccountsDomain(directory, http_client=FakeRelayHTTPClient({}))
            site = {"account_type": "newapi", "origin": "https://relay.example.test"}
            account_id = domain.dispatch(
                "add",
                {
                    "type": "newapi",
                    "label": "Relay",
                    "origin": "https://relay.example.test",
                    "username": "sample-user@example.test",
                    "remember_password": True,
                },
            )["accounts"][0]["id"]
            domain.accept_login_result(
                account_id,
                username="sample-user@example.test",
                cookie="session=replace-cookie",
                password="replace-password",
            )

            domain.set_login_status(account_id, "expired")
            self.assertEqual(
                {"username": "sample-user@example.test", "password": "replace-password", "remember_password": True},
                domain.login_prefill(account_id, **site),
            )
            with self.assertRaises(RelayAccountsError):
                domain.login_prefill(account_id, account_type="newapi", origin="https://other.example.test")
            domain.dispatch(
                "update",
                {"id": account_id, "remember_password": False},
            )
            self.assertEqual("", domain.login_prefill(account_id, **site)["password"])

    def test_a_stored_session_is_asked_before_a_saved_password_is_posted(self) -> None:
        """No sign-in is sent while a cookie on hand still works.

        A sign-in is the one-way step: it asks the station to mint another
        session, and a station caps how many an account may hold at once.  The
        pane's own 去登录 and a Core restart both used to reach a sign-in with a
        perfectly usable session already on disk, so every attempt spent one
        more slot of that cap for an answer the cookie would have given for
        free -- which is how an account reaches the cap without the user
        signing in anywhere else.  The credential on hand is therefore asked
        first, exactly as the automatic renewal path already asked it.
        """

        class WorkingCookieStation:
            """The remembered cookie works; the password form would be capped."""

            def __init__(self) -> None:
                self.logins = 0

            def json(self, origin: str, path: str, *, headers: dict[str, str]) -> object:
                del origin, path, headers
                return {"data": {"username": "sample-user", "id": 80}}

            def password_login(self, origin: str, account_type: str, username: str, password: str) -> object:
                del origin, account_type, username, password
                self.logins += 1
                raise RelaySessionLimitError()

        with tempfile.TemporaryDirectory() as directory:
            station = WorkingCookieStation()
            domain = RelayAccountsDomain(directory, http_client=station)
            account_id = domain.dispatch(
                "add",
                {"type": "newapi", "label": "Relay", "origin": "https://relay.example.test", "remember_password": True},
            )["accounts"][0]["id"]
            domain.accept_login_result(
                account_id,
                username="sample-user",
                cookie="session=replace-cookie",
                password="replace-password",
            )

            restored = domain.restore_saved_password(account_id)

            self.assertEqual("signed_in", restored["login_status"])
            # The station was never asked to mint anything.
            self.assertEqual(0, station.logins)

    def test_no_saved_credential_is_stated_instead_of_posted(self) -> None:
        """An account that remembers no password never fills an empty form.

        A form with an empty password can only be answered as a rejected
        credential, and the app would then hold that station-side rejection for
        an account whose real state is simply "nothing remembered".  It also
        costs the station a login attempt on an account that was never going to
        sign in, which is the traffic that looks like an attack.
        """

        class NothingStoredStation:

            def __init__(self) -> None:
                self.logins = 0

            def json(self, origin: str, path: str, *, headers: dict[str, str]) -> object:
                raise RelayTransportError()

            def password_login(self, origin: str, account_type: str, username: str, password: str) -> object:
                del origin, account_type, username, password
                self.logins += 1
                return {"username": "sample-user", "cookie": "session=new"}

        with tempfile.TemporaryDirectory() as directory:
            station = NothingStoredStation()
            domain = RelayAccountsDomain(directory, http_client=station)
            account_id = domain.dispatch(
                "add",
                {"type": "newapi", "label": "Relay", "origin": "https://relay.example.test", "remember_password": True},
            )["accounts"][0]["id"]

            restored = domain.restore_saved_password(account_id)

            self.assertEqual("signed_out", restored["login_status"])
            self.assertEqual(0, station.logins)

    def test_a_session_cap_refusal_outlasts_the_password_retry_wait(self) -> None:
        """A capped account is not re-asked on the short retry window.

        The session cap is the station saying the account already holds as many
        sessions as it allows -- not that the password is wrong.  Waiting the
        ordinary retry window and asking again is the same request against the
        same full cap: it cannot succeed, and every attempt is one more
        session request on an account the station is already watching.  The
        wait a cap starts therefore outlasts the sessions that caused it, so
        nothing this app does automatically asks again while they live.
        """

        class CappedStation:

            def __init__(self) -> None:
                self.logins = 0

            def json(self, origin: str, path: str, *, headers: dict[str, str]) -> object:
                raise RelaySessionRejectedError()

            def password_login(self, origin: str, account_type: str, username: str, password: str) -> object:
                del origin, account_type, username, password
                self.logins += 1
                raise RelaySessionLimitError()

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            station = CappedStation()
            domain = RelayAccountsDomain(root, http_client=station)
            account_id = domain.dispatch(
                "add",
                {"type": "newapi", "label": "Relay", "origin": "https://relay.example.test", "remember_password": True},
            )["accounts"][0]["id"]
            # A remembered credential is what a sign-in could actually be sent
            # with; without one nothing is posted and nothing is refused.
            domain.accept_login_result(
                account_id,
                username="sample-user",
                cookie="session=replace-cookie",
                password="replace-password",
            )

            with self.assertRaises(RelaySessionLimitError):
                domain.restore_saved_password(account_id)
            self.assertEqual(1, station.logins)

            # The ordinary retry window has passed; a cap that outlives it must
            # still hold this account back.
            domain._login_refusals[account_id] = time.monotonic() - (domain._login_refusal_seconds() + 1)
            with self.assertRaises(RelayLoginBackoffError):
                domain.restore_saved_password(account_id)
            self.assertEqual(1, station.logins)

            # Only its own, longer window releases it.
            domain._login_refusals[account_id] = time.monotonic() - (domain._session_limit_refusal_seconds() + 1)
            with self.assertRaises(RelaySessionLimitError):
                domain.restore_saved_password(account_id)
            self.assertEqual(2, station.logins)

            # A rejected password is still held only for the ordinary window.
            class WrongPasswordStation(CappedStation):
                def password_login(self, origin: str, account_type: str, username: str, password: str) -> object:
                    del origin, account_type, username, password
                    self.logins += 1
                    raise RelayAccountsError("Relay username or password is invalid")

            wrong = WrongPasswordStation()
            other = RelayAccountsDomain(Path(directory) / "other", http_client=wrong)
            other_id = other.dispatch(
                "add",
                {"type": "newapi", "label": "Relay", "origin": "https://relay.example.test", "remember_password": True},
            )["accounts"][0]["id"]
            other.accept_login_result(
                other_id,
                username="sample-user",
                cookie="session=replace-cookie",
                password="replace-password",
            )
            with self.assertRaises(RelayAccountsError):
                other.restore_saved_password(other_id)
            other._login_refusals[other_id] = time.monotonic() - (other._login_refusal_seconds() + 1)
            with self.assertRaises(RelayAccountsError):
                other.restore_saved_password(other_id)
            self.assertEqual(2, wrong.logins)

    def test_a_determined_signed_out_is_settled_instead_of_re_probed(self) -> None:
        """A determined 未登录 answers later checks; a placeholder answers none.

        The pane re-checks its station session on every mount.  While the
        short-circuit covered only ``signed_in``, an account that had actually
        been determined 未登录 was re-probed on every entry: the row flicked
        through 登录中 and back to 未登录 with nothing having changed, and each
        entry paid a station round trip to re-learn the same answer.

        The word alone is therefore not the test -- the observation is.  An
        account created but never checked carries ``signed_out`` as a
        placeholder with no stamp, and that is exactly the case a mount must
        probe.  ``expired`` is excluded as well: it is the station rejecting its
        own session, and re-authenticating with the remembered password is how
        such an account comes back, so answering from the observation would
        freeze it out of its own recovery.
        """

        responses = {
            "/api/user/models": {"success": True, "data": ["chat-a"]},
            "/api/token/?p=1&size=100": {
                "success": True,
                "data": {"items": [{"id": 7, "status": 1, "key": "masked"}]},
            },
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            domain = RelayAccountsDomain(root, http_client=FakeRelayHTTPClient(responses))
            account_id = domain.dispatch(
                "add",
                {"type": "newapi", "label": "Relay", "origin": "https://relay.example.test"},
            )["accounts"][0]["id"]

            # The placeholder: an account that exists but was never checked
            # carries 未登录 and no observation, so a mount still probes it.
            placeholder = domain.snapshot()["accounts"][0]
            self.assertEqual("signed_out", placeholder["login_status"])
            self.assertIsNone(placeholder["login_observed_seconds_ago"])
            self.assertFalse(domain.login_check_is_recent(account_id))

            # The determined answer: the station was asked and refused.
            domain.set_login_status(account_id, "signed_out")
            self.assertTrue(domain.login_check_is_recent(account_id))
            determined = domain.snapshot()["accounts"][0]
            self.assertEqual("signed_out", determined["login_status"])
            self.assertLess(determined["login_observed_seconds_ago"], 5.0)

            # An account with no credentials left to try is a determination
            # too: there is nothing to authenticate with, so there is nothing
            # for a probe to discover.
            self.assertEqual(
                "signed_out",
                domain.recent_login_check_answer(account_id)["login_status"],
            )

            # An expired login is a fresh observation that never short-circuits:
            # the recovery it enables is the remembered password, and freezing
            # the row would prevent that recovery from ever being attempted.
            domain.accept_login_result(
                account_id,
                username="sample-user",
                cookie="session=replace-cookie",
                remember_password=True,
                password="replace-password",
            )
            domain.set_login_status(account_id, "expired")
            self.assertFalse(domain.login_check_is_recent(account_id))
            self.assertIsNone(domain.recent_login_check_answer(account_id))

            # A signed-out observation alone does not say recovery was tried.
            domain.set_login_status(account_id, "signed_out")
            self.assertFalse(domain.login_check_is_recent(account_id))
            domain._note_login_refusal(account_id)
            self.assertTrue(domain.login_check_is_recent(account_id))
            settings = root / "runtime-settings.env"
            settings.write_text("YOUNG_ROUTER_RELAY_SESSION_RECHECK_SECONDS=0\n", encoding="utf-8")
            with mock.patch("young_router.core.domains._shared._default_runtime_settings_path", return_value=settings):
                self.assertFalse(domain.login_check_is_recent(account_id))
                self.assertIsNone(domain.recent_login_check_answer(account_id))

            # The observation survives a restart, but a refusal wait is local
            # to the Core that attempted the sign-in.
            domain.apply()
            reloaded = RelayAccountsDomain(root, http_client=FakeRelayHTTPClient(responses))
            self.assertLess(reloaded.snapshot()["accounts"][0]["login_observed_seconds_ago"], 5.0)
            self.assertFalse(reloaded.login_check_is_recent(account_id))

            # An old observation is not a claim: the window is measured from
            # the stamp, so a stamp that has aged out asks for a real check
            # exactly as a fresh process did before.
            storage = root / ".litellm-runtime" / "relay-accounts.json"
            stored = json.loads(storage.read_text(encoding="utf-8"))
            stored["accounts"][0]["login_observed_at"] = "2026-01-02T03:04:05Z"
            storage.write_text(json.dumps(stored), encoding="utf-8")
            aged = RelayAccountsDomain(root, http_client=FakeRelayHTTPClient(responses))
            self.assertFalse(aged.login_check_is_recent(account_id))
            self.assertIsNone(aged.recent_login_check_answer(account_id))

    def test_a_login_a_credential_still_backs_survives_a_restart(self) -> None:
        """The stored login is the account's state, not this process's claim.

        A restart used to drop every ``signed_in`` to ``unknown`` and every
        stamp with it, so the first mount re-probed a station nothing had
        questioned -- and a machine that only ever reads the store (the
        gateway, a second desktop) had no way to learn a login the other
        machine had just completed.  What survives is a login a credential
        still backs; a claim with nothing behind it is not a state anything can
        act on, and the next read would have to prove it anyway.
        """

        responses = {
            "/api/user/models": {"success": True, "data": ["chat-a"]},
            "/api/token/?p=1&size=100": {
                "success": True,
                "data": {"items": [{"id": 7, "status": 1, "key": "masked"}]},
            },
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            original = RelayAccountsDomain(root, http_client=FakeRelayHTTPClient(responses))
            account_id = original.dispatch(
                "add",
                {"type": "newapi", "label": "Relay", "origin": "https://relay.example.test"},
            )["accounts"][0]["id"]
            original.accept_login_result(
                account_id,
                username="sample-user",
                cookie="session=replace-cookie",
                remember_password=True,
            )
            self.assertTrue(original.login_check_is_recent(account_id))
            original.apply()

            reloaded = RelayAccountsDomain(root, http_client=FakeRelayHTTPClient(responses))
            account = reloaded.snapshot()["accounts"][0]
            self.assertEqual("signed_in", account["login_status"])
            self.assertLess(account["login_observed_seconds_ago"], 5.0)
            self.assertTrue(reloaded.login_check_is_recent(account_id))

            # The claim the session does not back is the one that falls back:
            # nothing can act on 已登录 beside an empty session, and Core asks
            # the station instead of drawing a state it cannot prove.
            storage = root / ".litellm-runtime" / "relay-accounts.json"
            stored = json.loads(storage.read_text(encoding="utf-8"))
            stored["accounts"][0]["session"] = {}
            storage.write_text(json.dumps(stored), encoding="utf-8")
            unbacked = RelayAccountsDomain(root, http_client=FakeRelayHTTPClient(responses))
            self.assertEqual("unknown", unbacked.snapshot()["accounts"][0]["login_status"])
            self.assertFalse(unbacked.login_check_is_recent(account_id))

    def test_core_records_expired_native_session_without_retaining_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            relay = RelayAccountsDomain(root)
            account = relay.dispatch(
                "add",
                {"type": "sub2api", "label": "Relay", "origin": "https://relay.example.test"},
            )["accounts"][0]
            providers = ProvidersModelsDomain(root / "config.yaml")
            core = CoreStore(
                metadata_path=root / ".litellm-runtime" / "core-state.json",
                domains=[relay, providers],
            )

            result = core.restore_relay_session(
                account_id=account["id"],
                account_type="sub2api",
                label="Relay",
                origin="https://relay.example.test",
                login_status="expired",
            )

            snapshot = core.snapshot()
            self.assertEqual("expired", result["login_status"])
            self.assertEqual("expired", snapshot["domains"]["relay_accounts"]["accounts"][0]["login_status"])
            self.assertFalse(relay.secret_present("session", account["id"]))
            self.assertFalse(snapshot["drafts"]["providers_models"]["dirty"])

    def test_core_keeps_cached_relay_keys_when_a_session_check_fails(self) -> None:
        """A session check never hides the station's cached API keys.

        The observation it carries is reconciled against the session Core
        holds (see ``settle_login_status``), so the key facts below hold for
        both of that reconciliation's outcomes: whichever login state the
        account ends up with, the verified key list and its ready resource
        state are untouched, and local keys keep loading.
        """

        responses = {
            "/api/user/models": {"success": True, "data": ["chat-a"]},
            "/api/token/?p=1&size=100": {
                "success": True,
                "data": {"items": [{"id": 7, "status": 1, "key": "masked"}]},
            },
        }
        fake = FakeRelayHTTPClient(responses)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            domain = RelayAccountsDomain(root, http_client=fake)
            account_id = domain.dispatch(
                "add",
                {"type": "newapi", "label": "Relay", "origin": "https://relay.example.test"},
            )["accounts"][0]["id"]
            domain.accept_login_result(account_id, username="sample-user", cookie="session=replace-cookie")
            resources = domain.refresh_resources(account_id)["resources"]
            self.assertTrue(resources)

            providers = ProvidersModelsDomain(root / "config.yaml")
            core = CoreStore(
                metadata_path=root / ".litellm-runtime" / "core-state.json",
                domains=[domain, providers],
            )

            result = core.restore_relay_session(
                account_id=account_id,
                account_type="newapi",
                label="Relay",
                origin="https://relay.example.test",
                login_status="signed_out",
            )

            self.assertIn(result["login_status"], {"signed_in", "signed_out"})
            # The probe's own observation, whatever it settled on, is the only
            # thing it may change: it never downgrades or hides the verified key
            # list, so local keys keep loading.
            self.assertTrue(domain.secret_present("session", account_id))
            account = core.snapshot()["domains"]["relay_accounts"]["accounts"][0]
            self.assertEqual(
                [resource["id"] for resource in resources],
                [item["id"] for item in account["resources"]],
            )
            self.assertEqual("ready", account["resource_status"])
            self.assertEqual("none", account["resource_error"])

    def test_a_session_check_without_a_locally_held_session_still_signs_out(self) -> None:
        """A probe is authority over an account Core has no session for.

        Reconciliation holds a verified session against the host's own probe;
        an account Core cannot authenticate with is exactly the case the
        signed-out observation is for, and it must still be recorded.
        """

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            domain = RelayAccountsDomain(root)
            account = domain.dispatch(
                "add",
                {"type": "newapi", "label": "Relay", "origin": "https://relay.example.test"},
            )["accounts"][0]
            providers = ProvidersModelsDomain(root / "config.yaml")
            core = CoreStore(
                metadata_path=root / ".litellm-runtime" / "core-state.json",
                domains=[domain, providers],
            )

            result = core.restore_relay_session(
                account_id=account["id"],
                account_type="newapi",
                label="Relay",
                origin="https://relay.example.test",
                login_status="signed_out",
            )

            self.assertEqual("signed_out", result["login_status"])
            self.assertEqual(
                "signed_out",
                core.snapshot()["domains"]["relay_accounts"]["accounts"][0]["login_status"],
            )
            self.assertEqual(
                "none",
                core.snapshot()["domains"]["relay_accounts"]["accounts"][0]["resource_error"],
            )

    def test_an_unreachable_station_never_records_a_login_observation(self) -> None:
        """A network failure is not evidence that the user logged out.

        The pane asks the host to restore the saved session on every mount, and
        that check reads the station.  A dropped connection or a timeout was
        answered as if the station had rejected the session, so one offline
        moment recorded the account as signed out and retired the local session
        with it — canceling a login state the user never lost.  The check now
        distinguishes the two: only an answer the station actually gave may
        change the observation, and a read that never reached it changes
        nothing and says so.
        """

        class OfflineClient(FakeRelayHTTPClient):
            def json(self, origin: str, path: str, *, headers: dict[str, str]) -> object:
                self.requests.append((origin, path, dict(headers)))
                raise RelayTransportError()

            def password_login(self, origin: str, account_type: str, username: str, password: str) -> dict[str, str]:
                self.password_logins.append((origin, account_type, username, password))
                raise RelayTransportError()

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fake = OfflineClient({}, password_login_result=RelayTransportError())
            domain = RelayAccountsDomain(root, http_client=fake)
            account = domain.dispatch(
                "add",
                {"type": "sub2api", "label": "Relay", "origin": "https://relay.example.test", "remember_password": True},
            )["accounts"][0]
            domain.accept_login_result(
                account["id"],
                username="account-a@example.test",
                access_token="replace-access-token",
                password="replace-password",
            )
            domain.apply()
            stored = root / ".litellm-runtime" / "relay-accounts.json"
            before = json.loads(stored.read_text(encoding="utf-8"))

            reloaded = RelayAccountsDomain(root, http_client=fake)
            core = CoreStore(
                metadata_path=root / ".litellm-runtime" / "core-state.json",
                domains=[reloaded, ProvidersModelsDomain(root / "config.yaml")],
            )

            # The window is off, so this check is a real station round trip:
            # a fresh observation would answer it without touching the site.
            settings = root / "runtime-settings.env"
            settings.write_text("YOUNG_ROUTER_RELAY_SESSION_RECHECK_SECONDS=0\n", encoding="utf-8")
            with mock.patch("young_router.core.domains._shared._default_runtime_settings_path", return_value=settings):
                with self.assertRaises(CoreError) as caught:
                    core.restore_relay_session(
                        account_id=account["id"],
                        account_type="sub2api",
                        label="Relay",
                        origin="https://relay.example.test",
                        login_status="signed_out",
                    )

            # The caller is told the check did not happen, and the login it
            # would have overwritten is exactly as it was — on the account and
            # in the durable document the next restart reads.
            self.assertEqual("relay_restore_unavailable", caught.exception.code)
            # The login the session proves is what the account still says: a
            # round trip that never reached the station observed nothing, so
            # nothing about the account moved -- neither the state nor the
            # stamp the durable document carries.
            observed = core.snapshot()["domains"]["relay_accounts"]["accounts"][0]
            self.assertEqual("signed_in", observed["login_status"])
            self.assertEqual(before, json.loads(stored.read_text(encoding="utf-8")))

            # A station that answers and refuses the credentials is the other
            # case, and it is still recorded: an unreachable station is the
            # only outcome this rule covers.
            class RefusingClient(OfflineClient):
                def json(self, origin: str, path: str, *, headers: dict[str, str]) -> object:
                    self.requests.append((origin, path, dict(headers)))
                    raise RelaySessionRejectedError()

                def password_login(self, origin: str, account_type: str, username: str, password: str) -> dict[str, str]:
                    self.password_logins.append((origin, account_type, username, password))
                    raise RelayPasswordRejectedError("Relay username or password is invalid")

            refusing = RelayAccountsDomain(root, http_client=RefusingClient({}, password_login_result=RelayAccountsError("Relay is unavailable")))
            refusing_core = CoreStore(
                metadata_path=root / ".litellm-runtime" / "core-state.json",
                domains=[refusing, ProvidersModelsDomain(root / "config.yaml")],
            )
            with mock.patch("young_router.core.domains._shared._default_runtime_settings_path", return_value=settings):
                refused = refusing_core.restore_relay_session(
                    account_id=account["id"],
                    account_type="sub2api",
                    label="Relay",
                    origin="https://relay.example.test",
                    login_status="signed_out",
                )
            self.assertEqual("signed_out", refused["login_status"])

    def test_local_relay_keys_stay_loadable_and_refreshable_while_signed_out(self) -> None:
        """A remembered session is a local credential, not a login gate.

        The account reads signed out after a failed session check, yet its
        cached keys stay listed and readable, and the station can still be
        refreshed without a fresh browser sign-in.
        """

        responses = {
            "/api/user/models": {"success": True, "data": ["chat-a"]},
            "/api/token/?p=1&size=100": {
                "success": True,
                "data": {"items": [{"id": 7, "status": 1, "key": "masked"}]},
            },
            "/api/token/7/key": {"success": True, "data": {"key": "replace-relay-key"}},
        }
        fake = FakeRelayHTTPClient(responses)
        with tempfile.TemporaryDirectory() as directory:
            domain = RelayAccountsDomain(Path(directory), http_client=fake)
            account_id = domain.dispatch(
                "add",
                {"type": "newapi", "label": "Relay", "origin": "https://relay.example.test"},
            )["accounts"][0]["id"]
            domain.accept_login_result(
                account_id,
                username="sample-user",
                cookie="session=replace-cookie",
                remember_password=True,
            )
            resources = domain.refresh_resources(account_id)["resources"]
            self.assertTrue(resources)
            resource_id = resources[0]["id"]

            domain.set_login_status(account_id, "signed_out")
            account = domain.snapshot()["accounts"][0]
            self.assertEqual("signed_out", account["login_status"])
            self.assertEqual([resource_id], [item["id"] for item in account["resources"]])
            self.assertEqual("ready", account["resource_status"])
            # The native plaintext lease reads the locally known key without a
            # fresh sign-in, and a refresh may still read the station.
            self.assertEqual(
                "sk-replace-relay-key",
                domain.trusted_secret_value("api_key", f"{account_id}:{resource_id}"),
            )
            self.assertEqual("ready", domain.refresh_resources(account_id)["resource_status"])

    def test_ordinary_dispatch_rejects_credentials_and_core_has_no_password_surface(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            domain = RelayAccountsDomain(directory)
            account_id = domain.dispatch(
                "add",
                {"type": "sub2api", "label": "Relay", "origin": "https://relay.example.test"},
            )["accounts"][0]["id"]

            for payload in (
                {"id": account_id, "password": "replace-password"},
                {"id": account_id, "nested": {"cookie": "replace-cookie"}},
                {"id": account_id, "access_token": "replace-token"},
            ):
                with self.assertRaisesRegex(RelayAccountsError, "trusted native"):
                    domain.dispatch("update", payload)

            with self.assertRaisesRegex(RelayAccountsError, "unavailable"):
                domain.stage_secret("password", account_id, "replace-password")
            self.assertFalse(hasattr(domain, "saved_password"))
            self.assertNotIn("replace-password", (Path(directory) / ".litellm-runtime" / "relay-accounts.json").read_text())

    def test_newapi_import_stages_provider_models_and_keeps_key_private(self) -> None:
        responses = {
            "/api/user/models": {"success": True, "data": ["chat-a", "Chat-B", "chat-a"]},
            "/api/token/?p=1&size=100": {
                "success": True,
                "data": {"items": [{"id": 7, "status": 1, "key": "masked"}]},
            },
            "/api/token/7/key": {"success": True, "data": {"key": "replace-relay-key"}},
        }
        fake = FakeRelayHTTPClient(responses)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            domain = RelayAccountsDomain(root, http_client=fake)
            account_id = domain.dispatch(
                "add",
                {"type": "newapi", "label": "Relay", "origin": "https://relay.example.test"},
            )["accounts"][0]["id"]
            domain.accept_login_result(
                account_id,
                username="sample-user",
                cookie="session=replace-cookie",
                access_token="replace-dashboard-token",
            )
            providers = ProvidersModelsDomain(root / "config.yaml")

            resources = domain.refresh_resources(account_id)["resources"]
            refreshed_account = domain.snapshot()["accounts"][0]
            self.assertEqual("ready", refreshed_account["resource_status"])
            self.assertEqual("none", refreshed_account["resource_error"])
            result = domain.import_resources(account_id, [resource["id"] for resource in resources], providers, mode="independent")

            self.assertTrue(result["imported"])
            self.assertEqual(2, result["model_count"])
            public = providers.snapshot()["providers"][0]
            self.assertTrue(public["api_key_configured"])
            # The station spelled one model in title case, and the independent
            # import files the name a client types in lower case while the wire
            # keeps the station's own id.
            self.assertEqual(["chat-a", "chat-b"], [model["model_name"] for model in public["models"]])
            self.assertNotIn("replace-relay-key", json.dumps(result))
            private = providers.export(include_sensitive=True)["providers"][0]
            self.assertEqual("sk-replace-relay-key", private["api_key"])
            self.assertEqual("openai/chat-a", private["models"][0]["litellm_model"])
            self.assertEqual("openai/Chat-B", private["models"][1]["litellm_model"])
            self.assertEqual(["/api/token/7/key"], [path for _, path, _ in fake.post_requests])
            self.assertTrue(all(headers["Authorization"] == "Bearer replace-dashboard-token" for _, path, headers in fake.requests if path != "/v1/models"))
            self.assertTrue(all(headers["Cookie"] == "session=replace-cookie" for _, path, headers in fake.requests if path != "/v1/models"))
            self.assertEqual(
                [{"Authorization": "Bearer sk-replace-relay-key"}],
                [headers for _, path, headers in fake.requests if path == "/v1/models"],
            )

    def test_resource_refresh_exposes_actionable_failure_reason(self) -> None:
        cases = (
            (
                "no_api_keys",
                {
                    "/api/user/models": {"success": True, "data": ["model-a"]},
                    "/api/token/?p=1&size=100": {"success": True, "data": {"items": []}},
                },
                {},
            ),
            (
                "no_models",
                {
                    "/v1/models": {"object": "list", "data": []},
                    "/api/token/?p=1&size=100": {"success": True, "data": {"items": [{"id": 7, "status": 1}]}},
                },
                {},
            ),
            (
                "login_expired",
                {},
                {
                    "/api/token/?p=1&size=100": RelaySessionRejectedError(),
                    "/api/user/self/groups": RelaySessionRejectedError(),
                    "/api/user/self": RelaySessionRejectedError(),
                },
            ),
        )
        for resource_error, responses, errors in cases:
            with self.subTest(resource_error=resource_error), tempfile.TemporaryDirectory() as directory:
                fake = FakeRelayHTTPClient(responses, errors=errors)
                domain = RelayAccountsDomain(directory, http_client=fake)
                account_id = domain.dispatch(
                    "add",
                    {"type": "newapi", "label": "Relay", "origin": "https://relay.example.test"},
                )["accounts"][0]["id"]
                domain.accept_login_result(account_id, username="sample-user", cookie="session=replace-cookie")

                result = domain.refresh_resources(account_id)

                # An empty key list or a key list whose models are empty is a
                # successful read: the station answered, there is simply
                # nothing to show.  Only a refused or unreachable read is
                # ``unavailable``; calling the empty answers unavailable made
                # the panes report a failed refresh over a station that had
                # just said it has no keys.
                self.assertEqual(
                    "ready" if resource_error in ("no_api_keys", "no_models") else "unavailable",
                    result["resource_status"],
                )
                self.assertEqual(resource_error, result["resource_error"])
                self.assertEqual("expired" if resource_error == "login_expired" else "signed_in", result["login_status"])
                if resource_error == "no_models":
                    self.assertEqual(["newapi-7"], [item["id"] for item in result["resources"]])
                else:
                    self.assertEqual([], result["resources"])
                # A station that refuses the session is a fact about the
                # session, never about the credential: the stored cookie is
                # kept so the next read can probe whether it still works.  It
                # used to be destroyed here, which left nothing to probe and
                # made every later entry ask the station to mint a brand-new
                # session -- one more session per pane entry, on an account
                # whose concurrent-session count is what runs out.
                self.assertTrue(domain.secret_present("session", account_id))

    def test_failed_refresh_preserves_last_known_resources(self) -> None:
        fake = FakeRelayHTTPClient(
            {
                "/api/user/models": {"success": True, "data": ["model-a"]},
                "/api/token/?p=1&size=100": {
                    "success": True,
                    "data": {"items": [{"id": 7, "name": "known-key", "status": 1, "key": "replace-key"}]},
                },
            }
        )
        with tempfile.TemporaryDirectory() as directory:
            domain = RelayAccountsDomain(directory, http_client=fake)
            account_id = domain.dispatch(
                "add",
                {"type": "newapi", "label": "Relay", "origin": "https://relay.example.test"},
            )["accounts"][0]["id"]
            domain.accept_login_result(account_id, username="sample-user", cookie="session=replace-cookie")
            first = domain.refresh_resources(account_id)
            self.assertEqual(["newapi-7"], [item["id"] for item in first["resources"]])

            fake.errors["/api/token/?p=1&size=100"] = RelayAccountsError("Relay is unavailable")
            second = domain.refresh_resources(account_id, force=True)

            self.assertEqual("unavailable", second["resource_status"])
            self.assertEqual("unavailable", second["resource_error"])
            self.assertEqual(["newapi-7"], [item["id"] for item in second["resources"]])

    def test_an_expired_remembered_session_is_renewed_from_the_saved_password(self) -> None:
        """An aged-out station session is re-authenticated, not read as a dead key.

        A sub2api session lives about two days while the app can stay open for
        longer.  Every authenticated read — the group manager's key list, and
        the Apply that materializes a linked route — shares that session, so a
        rejected read used to end as `login_expired` and the Apply then reported
        the linked key as unavailable, discarding the one credential that could
        mint a new session.  The remembered password is that credential.
        """

        class ExpiringSessionClient(FakeRelayHTTPClient):
            def __init__(self) -> None:
                super().__init__(
                    {
                        "/api/v1/keys?page=1&page_size=100": {
                            "code": 0,
                            "data": {"items": [{"id": 4, "name": "Plus", "status": "active", "key": "sk-replace-plus-key", "group_id": 21}]},
                        },
                        "/api/v1/channels/available": {"code": 0, "data": []},
                        "/api/v1/user/profile": {"code": 0, "data": {"balance": 1.0}},
                        "/v1/models": {"object": "list", "data": [{"id": "model-a"}]},
                    },
                    password_login_result={
                        "username": "account-a@example.test",
                        "cookie": "",
                        "access_token": "replace-renewed-token",
                        "refresh_token": "replace-renewed-refresh",
                    },
                )
                self.expired = False

            def json(self, origin: str, path: str, *, headers: dict[str, str]) -> object:
                # Only the authenticated dashboard read fails, and a fresh
                # sign-in is exactly what a station accepts again.
                if self.expired and path in {"/api/v1/keys?page=1&page_size=100", "/api/v1/auth/me"}:
                    self.requests.append((origin, path, dict(headers)))
                    raise RelaySessionRejectedError()
                return super().json(origin, path, headers=headers)

            def password_login(self, origin: str, account_type: str, username: str, password: str) -> dict[str, str]:
                result = super().password_login(origin, account_type, username, password)
                self.expired = False
                return result

        with tempfile.TemporaryDirectory() as directory:
            fake = ExpiringSessionClient()
            domain = RelayAccountsDomain(directory, http_client=fake)
            account = domain.dispatch(
                "add",
                {"type": "sub2api", "label": "Sub Relay", "origin": "https://sub.example.test", "remember_password": True},
            )["accounts"][0]
            domain.accept_login_result(
                account["id"],
                username="account-a@example.test",
                access_token="replace-stale-token",
                refresh_token="replace-stale-refresh",
                password="replace-password",
            )
            domain.apply()

            # The stored session ages out on the station side.
            fake.expired = True
            result = domain.refresh_resources(account["id"])

            self.assertEqual("ready", result["resource_status"])
            self.assertEqual("none", result["resource_error"])
            self.assertEqual("signed_in", result["login_status"])
            self.assertEqual(["sub2api-4"], [resource["id"] for resource in result["resources"]])
            # The saved password is what minted the new session, on the same
            # site and for the same account — never a guessed replacement.
            self.assertEqual(
                [("https://sub.example.test", "sub2api", "account-a@example.test", "replace-password")],
                fake.password_logins,
            )
            # The renewed session replaced the stale one on disk.
            persisted = json.loads(
                (Path(directory) / ".litellm-runtime" / "relay-accounts.json").read_text(encoding="utf-8")
            )
            self.assertEqual("replace-renewed-token", persisted["accounts"][0]["session"]["access_token"])
            self.assertNotIn("replace-stale-token", json.dumps(persisted))

    def test_a_renewal_is_attempted_once_and_skipped_without_a_saved_password(self) -> None:
        """A station that rejects the renewed session is the account's real answer.

        The renewal is bounded to one attempt per read, and an account that
        never saved its password has nothing to renew from: the expired
        observation stands and no login is attempted.
        """

        class AlwaysExpiredClient(FakeRelayHTTPClient):
            def json(self, origin: str, path: str, *, headers: dict[str, str]) -> object:
                if path in {"/api/v1/keys?page=1&page_size=100", "/api/v1/auth/me"}:
                    self.requests.append((origin, path, dict(headers)))
                    raise RelaySessionRejectedError()
                return super().json(origin, path, headers=headers)

        with tempfile.TemporaryDirectory() as directory:
            fake = AlwaysExpiredClient({}, password_login_result=RelayPasswordRejectedError("Relay username or password is invalid"))
            domain = RelayAccountsDomain(directory, http_client=fake)
            account = domain.dispatch(
                "add",
                {"type": "sub2api", "label": "Sub Relay", "origin": "https://sub.example.test", "remember_password": True},
            )["accounts"][0]
            domain.accept_login_result(
                account["id"],
                username="account-a@example.test",
                access_token="replace-stale-token",
                password="replace-password",
            )
            domain.apply()

            result = domain.refresh_resources(account["id"])

            self.assertEqual("login_expired", result["resource_error"])
            self.assertEqual(1, len(fake.password_logins))
            # A renewal the station refused is the account's real answer: the
            # read is not sent again, so there is no renewal loop.
            self.assertEqual(
                1,
                len([path for _, path, _ in fake.requests if path == "/api/v1/keys?page=1&page_size=100"]),
            )

        with tempfile.TemporaryDirectory() as directory:
            fake = AlwaysExpiredClient({})
            domain = RelayAccountsDomain(directory, http_client=fake)
            account = domain.dispatch(
                "add",
                {"type": "sub2api", "label": "Sub Relay", "origin": "https://sub.example.test", "remember_password": False},
            )["accounts"][0]
            domain.accept_login_result(account["id"], username="account-a@example.test", access_token="replace-stale-token")

            result = domain.refresh_resources(account["id"])

            self.assertEqual("login_expired", result["resource_error"])
            self.assertEqual([], fake.password_logins)

    def test_staging_a_new_browser_session_clears_old_resource_selection(self) -> None:
        fake = FakeRelayHTTPClient(
            {
                "/api/user/models": {"success": True, "data": ["model-a"]},
                "/api/token/?p=1&size=100": {"success": True, "data": {"items": [{"id": 7, "status": 1}]}},
            }
        )
        with tempfile.TemporaryDirectory() as directory:
            domain = RelayAccountsDomain(directory, http_client=fake)
            account_id = domain.dispatch(
                "add",
                {"type": "newapi", "label": "Relay", "origin": "https://relay.example.test"},
            )["accounts"][0]["id"]
            domain.accept_login_result(account_id, username="first-user", cookie="session=first-cookie")
            domain.refresh_resources(account_id)
            self.assertEqual("ready", domain.snapshot()["accounts"][0]["resource_status"])

            domain.stage_secret("session", account_id, json.dumps({"username": "second-user", "cookie": "session=second-cookie"}))

            account = domain.snapshot()["accounts"][0]
            self.assertEqual("second-user", account["username"])
            self.assertEqual("signed_in", account["login_status"])
            self.assertEqual("idle", account["resource_status"])
            self.assertEqual("none", account["resource_error"])
            self.assertEqual([], account["resources"])

    def test_sub2api_import_uses_the_keys_gateway_models(self) -> None:
        fake = FakeRelayHTTPClient(
            {
                "/v1/models": {"object": "list", "data": [{"id": "model-a"}, {"id": "model-b"}]},
                "/api/v1/keys?page=1&page_size=100": {
                    "code": 0,
                    "data": {"items": [{"id": 4, "status": "active", "key": "sk-replace-sub-key"}]},
                },
                "/api/v1/channels/available": {
                    "code": 0,
                    "data": [
                        {
                            "name": "channel",
                            "platforms": [
                                {
                                    "platform": "openai",
                                    "supported_models": [{"name": "model-a"}, {"name": "model-b"}],
                                }
                            ],
                        }
                    ],
                },
            }
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            domain = RelayAccountsDomain(root, http_client=fake)
            account_id = domain.dispatch(
                "add",
                {"type": "sub2api", "label": "Sub Relay", "origin": "https://sub.example.test"},
            )["accounts"][0]["id"]
            domain.accept_login_result(
                account_id,
                username="sample@example.test",
                access_token="replace-access-token",
            )
            providers = ProvidersModelsDomain(root / "config.yaml")

            resources = domain.refresh_resources(account_id)["resources"]
            result = domain.import_resources(
                account_id,
                [resource["id"] for resource in resources],
                providers,
                mode="independent",
            )

            self.assertEqual(2, result["model_count"])
            self.assertEqual(
                ["model-a", "model-b"],
                [model["model_name"] for model in providers.snapshot()["providers"][0]["models"]],
            )
            # Dashboard reads keep the session token; only the key's own catalog
            # probe authenticates with that key.
            self.assertTrue(all(headers == {"Authorization": "Bearer replace-access-token"} for _, path, headers in fake.requests if path != "/v1/models"))
            self.assertEqual(
                [{"Authorization": "Bearer sk-replace-sub-key"}],
                [headers for _, path, headers in fake.requests if path == "/v1/models"],
            )

    def test_sub2api_import_discovers_models_from_each_gateway_key_when_channels_are_unavailable(self) -> None:
        fake = FakeRelayHTTPClient(
            {
                "/api/v1/keys?page=1&page_size=100": {
                    "code": 0,
                    "data": {
                        "items": [
                            {"id": 4, "name": "OpenAI", "status": "active", "key": "sk-replace-openai-key"},
                            {"id": 5, "name": "Other", "status": "active", "key": "sk-replace-other-key"},
                        ]
                    },
                },
                "/v1/models": {
                    "object": "list",
                    "data": [{"id": "gateway-model"}],
                },
            },
            errors={"/api/v1/channels/available": RelaySessionRejectedError()},
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            domain = RelayAccountsDomain(root, http_client=fake)
            account_id = domain.dispatch(
                "add",
                {"type": "sub2api", "label": "Sub Relay", "origin": "https://sub.example.test"},
            )["accounts"][0]["id"]
            domain.accept_login_result(
                account_id,
                username="sample@example.test",
                access_token="replace-dashboard-token",
            )
            providers = ProvidersModelsDomain(root / "config.yaml")

            resources = domain.refresh_resources(account_id)["resources"]
            result = domain.import_resources(account_id, [resource["id"] for resource in resources], providers, mode="independent")

            self.assertEqual(2, result["model_count"])
            self.assertEqual(
                ["gateway-model", "gateway-model"],
                [model["model_name"] for model in providers.snapshot()["providers"][0]["models"]],
            )
            gateway_requests = [
                headers for _, path, headers in fake.requests if path == "/v1/models"
            ]
            self.assertEqual(
                [
                    {"Authorization": "Bearer sk-replace-openai-key"},
                    {"Authorization": "Bearer sk-replace-other-key"},
                ],
                gateway_requests,
            )
            dashboard_requests = [
                headers for _, path, headers in fake.requests if path.startswith("/api/v1/")
            ]
            self.assertTrue(all(headers == {"Authorization": "Bearer replace-dashboard-token"} for headers in dashboard_requests))

    def test_sub2api_gateway_model_fallback_skips_disabled_keys(self) -> None:
        fake = FakeRelayHTTPClient(
            {
                "/api/v1/keys?page=1&page_size=100": {
                    "code": 0,
                    "data": {
                        "items": [
                            {"id": 4, "name": "Active", "status": "active", "key": "sk-replace-active-key"},
                            {"id": 5, "name": "Disabled", "status": "disabled", "key": "sk-replace-disabled-key"},
                        ]
                    },
                },
                "/v1/models": {
                    "object": "list",
                    "data": [{"id": "gateway-model"}],
                },
            },
            errors={"/api/v1/channels/available": RelayAccountsError("Channel catalog unavailable")},
        )
        with tempfile.TemporaryDirectory() as directory:
            domain = RelayAccountsDomain(directory, http_client=fake)
            account_id = domain.dispatch(
                "add",
                {"type": "sub2api", "label": "Sub Relay", "origin": "https://sub.example.test"},
            )["accounts"][0]["id"]
            domain.accept_login_result(
                account_id,
                username="sample@example.test",
                access_token="replace-dashboard-token",
            )

            resources = domain.refresh_resources(account_id)["resources"]

            self.assertEqual(2, len(resources))
            self.assertEqual(
                [{"Authorization": "Bearer sk-replace-active-key"}],
                [headers for _, path, headers in fake.requests if path == "/v1/models"],
            )

    def test_sub2api_linked_material_and_group_manager_share_the_keys_catalog(self) -> None:
        """A key's own answer supplies both the pane and linked materials."""

        fake = FakeRelayHTTPClient(
            {
                "/api/v1/keys?page=1&page_size=100": {
                    "code": 0,
                    "data": {
                        "items": [
                            {"id": 4, "name": "Plus", "status": "active", "key": "sk-replace-plus-key", "group_id": 21},
                        ]
                    },
                },
                "/api/v1/channels/available": {
                    "code": 0,
                    "data": [
                        {
                            "name": "plus",
                            "platforms": [
                                {
                                    "platform": "anthropic",
                                    "groups": [{"id": 21, "name": "Plus分组"}],
                                    "supported_models": [{"name": "model-a"}],
                                }
                            ],
                        }
                    ],
                },
                "/v1/models": {
                    "object": "list",
                    "data": [{"id": "model-a"}, {"id": "model-b"}],
                },
            }
        )
        with tempfile.TemporaryDirectory() as directory:
            domain = RelayAccountsDomain(directory, http_client=fake)
            account_id = domain.dispatch(
                "add",
                {"type": "sub2api", "label": "Sub Relay", "origin": "https://sub.example.test"},
            )["accounts"][0]["id"]
            domain.accept_login_result(account_id, username="sample@example.test", cookie="session=replace-cookie")

            resources = domain.refresh_resources(account_id)["resources"]

            self.assertEqual([["model-a", "model-b"]], [resource["models"] for resource in resources])
            self.assertEqual(["/v1/models"], [path for _, path, _ in fake.requests if path == "/v1/models"])
            fake.requests.clear()

            account = domain.snapshot()["accounts"][0]
            materials = domain.binding_materials(
                [
                    {
                        "station_id": account["station_id"],
                        "account_id": account_id,
                        "resource_id": resources[0]["id"],
                    }
                ]
            )

            self.assertEqual([], materials["issues"])
            self.assertEqual(["model-a", "model-b"], materials["resources"][0]["models"])
            self.assertEqual(["model-a", "model-b"], materials["resources"][0]["source_models"])
            # The gateway read is authenticated by the key it is about.
            self.assertEqual(
                [{"Authorization": "Bearer sk-replace-plus-key"}],
                [headers for _, path, headers in fake.requests if path == "/v1/models"],
            )
            self.assertEqual(
                [["model-a", "model-b"]],
                [resource["models"] for resource in domain.snapshot()["accounts"][0]["resources"]],
            )

    def test_a_cached_key_still_materializes_when_the_station_session_expires(self) -> None:
        """An apply-time refresh must not throw away the key it already holds.

        Model management is decoupled from relay sign-in: the only thing a
        binding needs from the relay is the key value, and a key this Core
        already read is cached data.  An apply-time refresh clears that cache
        before reading the station, so a session that ages out used to leave the
        index empty and report the key as unavailable — while the same key's own
        gateway catalog (authenticated by the key, not the session) was still
        answering.  The read is now an improvement, not a precondition.
        """

        class ExpiringStation:
            def __init__(self) -> None:
                self.alive = True
                self.calls: list[str] = []

            def json(self, origin: str, path: str, *, headers: dict[str, str]) -> object:
                del origin
                self.calls.append(path)
                if path == "/v1/models" and headers.get("Authorization", "").endswith("sk-replace-plus-key"):
                    return {"object": "list", "data": [{"id": "model-a"}, {"id": "model-b"}]}
                if not self.alive:
                    raise RelaySessionRejectedError()
                if path == "/api/v1/keys?page=1&page_size=100":
                    return {
                        "code": 0,
                        "data": {"items": [{"id": 4, "name": "Plus", "status": "active", "key": "sk-replace-plus-key", "group_id": 21}]},
                    }
                if path == "/api/v1/channels/available":
                    return {"code": 0, "data": []}
                if path == "/api/v1/user/profile":
                    return {"code": 0, "data": {"balance": 1.0}}
                if path == "/api/v1/groups/available":
                    return {"code": 0, "data": [{"id": 21, "name": "Plus"}]}
                if path == "/api/v1/groups/rates":
                    return {"code": 0, "data": {"21": 1.25}}
                raise AssertionError(f"unexpected GET {path}")

            def post(self, *_: object, **__: object) -> object:
                raise AssertionError("unexpected POST")

            def password_login(self, *_: object, **__: object) -> dict[str, str]:
                raise RelayAccountsError("Relay username or password is invalid")

        with tempfile.TemporaryDirectory() as directory:
            fake = ExpiringStation()
            domain = RelayAccountsDomain(directory, http_client=fake)
            account_id = domain.dispatch(
                "add",
                {"type": "sub2api", "label": "Sub Relay", "origin": "https://sub.example.test"},
            )["accounts"][0]["id"]
            domain.accept_login_result(account_id, username="sample@example.test", access_token="replace-token")

            # The ordinary read is what caches the key value.
            resources = domain.refresh_resources(account_id)["resources"]
            self.assertEqual("sk-replace-plus-key", domain.trusted_secret_value("api_key", f"{account_id}:{resources[0]['id']}"))
            source = {
                "station_id": domain.snapshot()["accounts"][0]["station_id"],
                "account_id": account_id,
                "resource_id": resources[0]["id"],
            }

            # The session then expires while the relay itself stays reachable.
            fake.alive = False
            fake.calls.clear()
            materials = domain.binding_materials([source], refresh=True)

            self.assertEqual([], materials["issues"])
            self.assertEqual(1, len(materials["resources"]))
            self.assertEqual("sk-replace-plus-key", materials["resources"][0]["api_key"])
            # The key's own catalog still answered, and the station's dashboard
            # endpoints were only asked, never made into a precondition.
            self.assertEqual(["model-a", "model-b"], materials["resources"][0]["models"])

    def test_a_persisted_slot_value_resolves_a_key_on_a_fresh_core(self) -> None:
        """The durable half of "a key this Core already holds".

        ``_resource_secret_cache`` is process-local, so a Core that just started
        has none of it — while the credential itself is safely on the provider
        key slot, where the last successful materialization wrote it.  A station
        that cannot be read must not turn such a key into an unavailable one,
        and it must not cost the resource its own catalog either: the linked
        model is judged against the models the resource already reports.
        """

        class DeadStation:
            def json(self, origin: str, path: str, *, headers: dict[str, str]) -> object:
                del origin, path, headers
                raise RelaySessionRejectedError()

            def post(self, *_: object, **__: object) -> object:
                raise RelaySessionRejectedError()

            def password_login(self, *_: object, **__: object) -> dict[str, str]:
                raise RelayAccountsError("Relay username or password is invalid")

        with tempfile.TemporaryDirectory() as directory:
            domain = RelayAccountsDomain(directory, http_client=DeadStation())
            account = domain.dispatch(
                "add",
                {"type": "sub2api", "label": "Sub Relay", "origin": "https://sub.example.test"},
            )["accounts"][0]
            domain._accounts[0]["resources"] = [
                {
                    "id": "sub2api-4",
                    "name": "Plus",
                    "enabled": True,
                    "api_base": "https://sub.example.test/v1",
                    "models": ["model-a", "model-b"],
                }
            ]
            self.assertEqual({}, domain._resource_secret_cache)

            materials = domain.binding_materials(
                [{"station_id": account["station_id"], "account_id": account["id"], "resource_id": "sub2api-4"}],
                refresh=True,
                slot_credentials={(account["id"], "sub2api-4"): "sk-persisted-on-the-slot"},
            )

            self.assertEqual([], materials["issues"])
            self.assertEqual(1, len(materials["resources"]))
            self.assertEqual("sk-persisted-on-the-slot", materials["resources"][0]["api_key"])
            # The resource keeps its own catalog, so a model this group serves
            # is judged against it instead of against an empty list.
            self.assertEqual(["model-a", "model-b"], materials["resources"][0]["models"])

    def test_a_key_the_station_stopped_serving_is_refused_though_its_value_is_cached(self) -> None:
        """The fallback stops where the station's own answer starts.

        Every other refusal here means "nobody could read this", and the
        document's own value answers it.  A successful read is the opposite: the
        station listed the account's keys and this one is not among them, so the
        credential on the slot is the residue of a key the user cannot revoke.
        Reusing it keeps a dead route linked and reports success while every
        request fails upstream, so the source stays unresolved.
        """

        fake = FakeRelayHTTPClient(
            {
                "/api/v1/keys?page=1&page_size=100": {
                    "code": 0,
                    "data": {
                        "items": [
                            {"id": 4, "name": "Plus", "status": "active", "key": "sk-replace-plus-key", "group_id": 21},
                        ]
                    },
                },
                "/api/v1/channels/available": {"code": 0, "data": []},
            }
        )
        with tempfile.TemporaryDirectory() as directory:
            domain = RelayAccountsDomain(directory, http_client=fake)
            account_id = domain.dispatch(
                "add",
                {"type": "sub2api", "label": "Sub Relay", "origin": "https://sub.example.test"},
            )["accounts"][0]["id"]
            domain.accept_login_result(account_id, username="sample@example.test", cookie="session=replace-cookie")
            resources = domain.refresh_resources(account_id)["resources"]
            account = domain.snapshot()["accounts"][0]
            # The value this account's *live* key had, kept where a fresh Core
            # would find it: on the provider key slot.
            live = domain.trusted_secret_value("api_key", f"{account_id}:{resources[0]['id']}")

            # The station now lists no such key: `sub2api-9` was never on it.
            materials = domain.binding_materials(
                [
                    {
                        "station_id": account["station_id"],
                        "account_id": account_id,
                        "resource_id": "sub2api-9",
                    }
                ],
                refresh=True,
                slot_credentials={(account_id, "sub2api-9"): live},
            )

            self.assertEqual([], materials["resources"])
            # The read succeeded and the station's list does not contain this
            # key: that is the precise answer, not "nobody could read it".  The
            # distinction used to be hidden because a key list with no models
            # was reported as an unavailable read.
            self.assertIn("resource_removed", {item["code"] for item in materials["issues"]})

            # The live key is unaffected: an absence is about one source.
            resolved = domain.binding_materials(
                [
                    {
                        "station_id": account["station_id"],
                        "account_id": account_id,
                        "resource_id": resources[0]["id"],
                    }
                ],
                refresh=True,
            )
            self.assertEqual([], resolved["issues"])
            self.assertEqual(live, resolved["resources"][0]["api_key"])

    def test_a_key_with_no_cached_value_is_still_unresolved_when_the_session_expires(self) -> None:
        """The fallback stops where the app's own data does.

        A Core that never read this key has nothing to materialize from, so the
        station's refusal remains the row's real cause instead of being hidden
        by the decoupling.
        """

        class DeadStation:
            def json(self, origin: str, path: str, *, headers: dict[str, str]) -> object:
                del origin, path, headers
                raise RelaySessionRejectedError()

            def post(self, *_: object, **__: object) -> object:
                raise RelaySessionRejectedError()

            def password_login(self, *_: object, **__: object) -> dict[str, str]:
                raise RelayAccountsError("Relay username or password is invalid")

        with tempfile.TemporaryDirectory() as directory:
            domain = RelayAccountsDomain(directory, http_client=DeadStation())
            account = domain.dispatch(
                "add",
                {"type": "sub2api", "label": "Sub Relay", "origin": "https://sub.example.test"},
            )["accounts"][0]
            domain._accounts[0]["resources"] = [
                {"id": "sub2api-4", "name": "Plus", "enabled": True, "models": ["model-a"]}
            ]

            materials = domain.binding_materials(
                [{"station_id": account["station_id"], "account_id": account["id"], "resource_id": "sub2api-4"}],
                refresh=True,
            )

            self.assertEqual([], materials["resources"])
            self.assertEqual(
                {"resource_key_unavailable", "refresh_failed"},
                {item["code"] for item in materials["issues"]},
            )

    def test_sub2api_linked_material_keeps_a_recent_key_answer_when_a_read_fails(self) -> None:
        """A failed read preserves the key's recent answer and its timestamp."""

        fake = FakeRelayHTTPClient(
            {
                "/api/v1/keys?page=1&page_size=100": {
                    "code": 0,
                    "data": {
                        "items": [
                            {"id": 4, "name": "Plus", "status": "active", "key": "sk-replace-plus-key", "group_id": 21},
                        ]
                    },
                },
                "/api/v1/channels/available": {
                    "code": 0,
                    "data": [
                        {
                            "name": "plus",
                            "platforms": [
                                {
                                    "platform": "anthropic",
                                    "groups": [{"id": 21, "name": "Plus分组"}],
                                    "supported_models": [{"name": "model-a"}],
                                }
                            ],
                        }
                    ],
                },
                "/v1/models": {"data": [{"id": "model-own"}]},
            },
        )
        with tempfile.TemporaryDirectory() as directory:
            domain = RelayAccountsDomain(directory, http_client=fake)
            account_id = domain.dispatch(
                "add",
                {"type": "sub2api", "label": "Sub Relay", "origin": "https://sub.example.test"},
            )["accounts"][0]["id"]
            domain.accept_login_result(account_id, username="sample@example.test", cookie="session=replace-cookie")
            resources = domain.refresh_resources(account_id)["resources"]
            account = domain.snapshot()["accounts"][0]
            observed = resources[0]["models_observed_at"]
            fake.errors["/v1/models"] = RelayAccountsError("Gateway catalog rejected the key")

            materials = domain.binding_materials(
                [
                    {
                        "station_id": account["station_id"],
                        "account_id": account_id,
                        "resource_id": resources[0]["id"],
                    }
                ]
            )

            self.assertEqual([], materials["issues"])
            self.assertEqual(["model-own"], materials["resources"][0]["models"])
            self.assertEqual(observed, domain.snapshot()["accounts"][0]["resources"][0]["models_observed_at"])

    def test_a_key_named_after_a_group_is_still_ungrouped(self) -> None:
        """A name is not a membership.

        wawapii answers seven keys with ``group_id: null`` whose names are the
        names of seven groups it also lists.  Reading that name as "this key is
        in that group" invented the ratio beside it (1.3x for a key with no
        group), and the key it invented a group for serves no model at all --
        the station routes a key by its group, and these have none.  The key
        stays ungrouped, and the model step says which fact that is.
        """

        fake = FakeRelayHTTPClient(
            {
                "/api/v1/keys?page=1&page_size=100": {
                    "code": 0,
                    "data": {
                        "items": [
                            {"id": 4, "name": "Cursor", "status": "active", "key": "sk-replace-a", "group_id": None},
                            {"id": 5, "name": "Plus", "status": "active", "key": "sk-replace-b", "group_id": 21},
                        ]
                    },
                },
                "/api/v1/groups/available": {
                    "code": 0,
                    "data": [{"id": 101, "name": "Cursor"}, {"id": 21, "name": "Plus"}],
                },
                "/api/v1/groups/rates": {"code": 0, "data": {"101": 0.45, "21": 1.0}},
                "/api/v1/channels/available": {"code": 0, "data": []},
                "/v1/models": {"data": [{"id": "model-a"}]},
            }
        )
        with tempfile.TemporaryDirectory() as directory:
            domain = RelayAccountsDomain(directory, http_client=fake)
            account_id = domain.dispatch(
                "add",
                {"type": "sub2api", "label": "Sub Relay", "origin": "https://sub.example.test"},
            )["accounts"][0]["id"]
            domain.accept_login_result(account_id, username="sample@example.test", cookie="session=replace-cookie")
            resources = domain.refresh_resources(account_id)["resources"]

            by_name = {resource["name"]: resource for resource in resources}
            self.assertEqual("", by_name["Cursor"]["group_id"])
            self.assertEqual("", by_name["Cursor"]["group_name"])
            self.assertEqual("21", by_name["Plus"]["group_id"])

    def test_sub2api_channel_page_cannot_replace_each_keys_answer(self) -> None:
        """Each key is read even when the channel page describes its group."""

        class PerKeyGateway(FakeRelayHTTPClient):
            def json(self, origin: str, path: str, *, headers: dict[str, str]) -> object:
                if path == "/v1/models":
                    self.requests.append((origin, path, dict(headers)))
                    model = "model-plus" if headers["Authorization"].endswith("plus-key") else "model-pro"
                    return {"data": [{"id": model}]}
                return super().json(origin, path, headers=headers)

        fake = PerKeyGateway(
            {
                "/api/v1/keys?page=1&page_size=100": {
                    "code": 0,
                    "data": {
                        "items": [
                            {"id": 4, "name": "Plus", "status": "active", "key": "sk-replace-plus-key", "group_id": 21},
                            {"id": 5, "name": "Pro", "status": "active", "key": "sk-replace-pro-key", "group_id": 22},
                        ]
                    },
                },
                "/api/v1/channels/available": {
                    "code": 0,
                    "data": [
                        {
                            "name": "plus",
                            "platforms": [
                                {
                                    "platform": "openai",
                                    "groups": [{"id": 21, "name": "Plus分组"}],
                                    "supported_models": [{"name": "model-a"}, {"name": "model-b"}],
                                }
                            ],
                        },
                        {
                            "name": "pro",
                            "platforms": [
                                {
                                    "platform": "anthropic",
                                    "groups": [{"id": 22, "name": "Pro分组"}],
                                    "supported_models": [{"name": "model-b"}, {"name": "model-c"}],
                                }
                            ],
                        },
                    ],
                },
            }
        )
        with tempfile.TemporaryDirectory() as directory:
            domain = RelayAccountsDomain(directory, http_client=fake)
            account_id = domain.dispatch(
                "add",
                {"type": "sub2api", "label": "Sub Relay", "origin": "https://sub.example.test"},
            )["accounts"][0]["id"]
            domain.accept_login_result(account_id, username="sample@example.test", cookie="session=replace-cookie")

            resources = domain.refresh_resources(account_id)["resources"]

            self.assertEqual([["model-plus"], ["model-pro"]], [resource["models"] for resource in resources])
            self.assertEqual(2, len([path for _, path, _ in fake.requests if path == "/v1/models"]))
            self.assertEqual([], [path for _, path, _ in fake.requests if path == "/api/v1/channels/available"])
            self.assertEqual(
                1,
                len([path for _, path, _ in fake.requests if path == "/api/v1/keys?page=1&page_size=100"]),
            )

    def test_sub2api_keeps_a_stored_group_list_instead_of_reading_the_key_again(self) -> None:
        """A group the channel page omits is read once, then served from the key.

        Opening the group manager reloads the station facts; the models must not
        cost a request per key on every open.
        """

        fake = FakeRelayHTTPClient(
            {
                "/api/v1/keys?page=1&page_size=100": {
                    "code": 0,
                    "data": {"items": [{"id": 7, "name": "Fallback", "status": "active", "key": "sk-replace-fallback-key", "group_id": 70}]},
                },
                "/api/v1/channels/available": {
                    "code": 0,
                    "data": [
                        {
                            "name": "plus",
                            "platforms": [
                                {
                                    "platform": "openai",
                                    "groups": [{"id": 21, "name": "Plus分组"}],
                                    "supported_models": [{"name": "model-plus"}],
                                }
                            ],
                        }
                    ],
                },
                "/v1/models": {"object": "list", "data": [{"id": "model-own"}]},
            }
        )
        with tempfile.TemporaryDirectory() as directory:
            domain = RelayAccountsDomain(directory, http_client=fake)
            account_id = domain.dispatch(
                "add",
                {"type": "sub2api", "label": "Sub Relay", "origin": "https://sub.example.test"},
            )["accounts"][0]["id"]
            domain.accept_login_result(account_id, username="sample@example.test", cookie="session=replace-cookie")

            first = domain.refresh_resources(account_id)["resources"]
            self.assertEqual([["model-own"]], [resource["models"] for resource in first])
            self.assertEqual(1, len([path for _, path, _ in fake.requests if path == "/v1/models"]))

            second = domain.refresh_resources(account_id)["resources"]

            self.assertEqual([["model-own"]], [resource["models"] for resource in second])
            self.assertEqual(1, len([path for _, path, _ in fake.requests if path == "/v1/models"]))

    def test_sub2api_an_answered_page_with_no_groups_does_not_re_read_every_key(self) -> None:
        """A station that serves `data: []` keeps the catalogs it already reported.

        Several deployments protect the dashboard-only channel catalog and
        answer an empty list to everyone else.  That answer used to read as "no
        group answered", so every refresh — including the one the pane used to
        run in front of 获取模型 — sent one `/v1/models` per key: 19 requests on a
        19-key account, all to relearn what the account already stored.  An
        answer is an answer even when it describes nothing.
        """

        fake = FakeRelayHTTPClient(
            {
                "/api/v1/keys?page=1&page_size=100": {
                    "code": 0,
                    "data": {
                        "items": [
                            {"id": 7, "name": "Fallback", "status": "active", "key": "sk-replace-fallback-key", "group_id": 70},
                            {"id": 8, "name": "Other", "status": "active", "key": "sk-replace-other-key", "group_id": 71},
                        ]
                    },
                },
                "/api/v1/channels/available": {"code": 0, "data": []},
                "/v1/models": {"object": "list", "data": [{"id": "model-own"}]},
            }
        )
        with tempfile.TemporaryDirectory() as directory:
            domain = RelayAccountsDomain(directory, http_client=fake)
            account_id = domain.dispatch(
                "add",
                {"type": "sub2api", "label": "Sub Relay", "origin": "https://sub.example.test"},
            )["accounts"][0]["id"]
            domain.accept_login_result(account_id, username="sample@example.test", cookie="session=replace-cookie")

            first = domain.refresh_resources(account_id)["resources"]
            self.assertEqual([["model-own"], ["model-own"]], [resource["models"] for resource in first])
            self.assertEqual(2, len([path for _, path, _ in fake.requests if path == "/v1/models"]))

            second = domain.refresh_resources(account_id)["resources"]

            self.assertEqual([["model-own"], ["model-own"]], [resource["models"] for resource in second])
            self.assertEqual(2, len([path for _, path, _ in fake.requests if path == "/v1/models"]))

    def _sub2api_aged_catalog_domain(
        self, directory: str, served: list[str], *, page: object | None = None
    ) -> tuple[RelayAccountsDomain, "AgedCatalogGateway", str]:
        fixture = AgedCatalogGateway(
            {
                "/api/v1/keys?page=1&page_size=100": {
                    "code": 0,
                    "data": {
                        "items": [
                            {"id": 7, "name": "Fallback", "status": "active", "key": "sk-replace-fallback-key", "group_id": 70}
                        ]
                    },
                },
                # The deployment's channel page describes no key (the ordinary
                # sub2api answer) unless a test states another group's catalog.
                "/api/v1/channels/available": page if page is not None else {"code": 0, "data": []},
            }
        )
        fixture.served = list(served)
        domain = RelayAccountsDomain(directory, http_client=fixture)
        account_id = domain.dispatch(
            "add",
            {"type": "sub2api", "label": "Sub Relay", "origin": "https://sub.example.test"},
        )["accounts"][0]["id"]
        domain.accept_login_result(account_id, username="sample@example.test", cookie="session=replace-cookie")
        # Commit the account itself, so the rows this test edits below are the
        # ones Core would reload; a draft stays in memory by design.
        domain.apply()
        return domain, fixture, account_id

    def test_a_groups_declared_models_cannot_override_an_empty_key_answer(self) -> None:
        """An empty gateway catalog is authoritative for this key."""

        fake = FakeRelayHTTPClient(
            {
                "/api/v1/keys?page=1&page_size=100": {
                    "code": 0,
                    "data": {
                        "items": [
                            {"id": 4, "name": "Gemini", "status": "active", "key": "sk-replace-gemini", "group_id": 19},
                        ]
                    },
                },
                "/api/v1/channels/available": {"code": 0, "data": []},
                "/api/v1/groups/available": {
                    "code": 0,
                    "data": [
                        {
                            "id": 19,
                            "name": "Gemini",
                            "rate_multiplier": 0.65,
                            "models_list_config": {
                                "enabled": True,
                                "models": ["gemini-4-argon", "gemini-4-carbon"],
                            },
                        },
                        # A group that switched its list off states no catalog.
                        {
                            "id": 20,
                            "name": "Off",
                            "rate_multiplier": 1.0,
                            "models_list_config": {"enabled": False, "models": ["declared-but-off"]},
                        },
                    ],
                },
                "/api/v1/groups/rates": {"code": 0, "data": {}},
                # The station's own gateway answered the same key with nothing.
                "/v1/models": {"object": "list", "data": []},
            }
        )
        with tempfile.TemporaryDirectory() as directory:
            domain = RelayAccountsDomain(directory, http_client=fake)
            account_id = domain.dispatch(
                "add",
                {"type": "sub2api", "label": "Sub Relay", "origin": "https://sub.example.test"},
            )["accounts"][0]["id"]
            domain.accept_login_result(account_id, username="sample@example.test", cookie="session=replace-cookie")

            refreshed = domain.refresh_resources(account_id, force=True)
            self.assertEqual([], refreshed["resources"][0]["models"])
            self.assertTrue(refreshed["resources"][0]["models_observed_at"])
            self.assertEqual("no_models", refreshed["resource_error"])
            groups = {group["id"]: group for group in refreshed["groups"]}  # noqa: E501
            self.assertNotIn("models", groups["19"])
            self.assertNotIn("models", groups["20"])

    def test_sub2api_a_catalog_ages_out_instead_of_standing_forever(self) -> None:
        """The station's key is re-asked once the stored confirmation ages out.

        Every sub2api deployment this app has synced answers
        ``/api/v1/channels/available`` with ``{"code":0,"data":[]}``, so the
        key's own ``/v1/models`` is the only producer of its catalog.  Serving
        the stored list forever let 分组管理 keep a model the key had stopped
        serving -- the station answered ``model_not_found`` for it -- while
        获取模型 on that same key listed the ones it did.  The list now stands
        for ``KEY_CATALOG_REUSE_SECONDS`` and is then read again.
        """

        with tempfile.TemporaryDirectory() as directory:
            domain, fixture, account_id = self._sub2api_aged_catalog_domain(directory, ["model-a"])

            first = domain.refresh_resources(account_id)["resources"]
            self.assertEqual([["model-a"]], [resource["models"] for resource in first])
            self.assertEqual(1, len([path for _, path, _ in fixture.requests if path == "/v1/models"]))
            # The answer is stamped, so the pane can tell a confirmation from a
            # memory it inherited.
            self.assertTrue(first[0]["models_observed_at"])

            # A second open moments later is answered from that window.
            domain.refresh_resources(account_id)
            self.assertEqual(1, len([path for _, path, _ in fixture.requests if path == "/v1/models"]))

            # The station moved and the confirmation is old: the next open asks
            # the key instead of serving the memory.
            fixture.served = ["model-a", "model-b"]
            storage = Path(directory) / ".litellm-runtime" / "relay-accounts.json"
            document = json.loads(storage.read_text(encoding="utf-8"))
            for resource in document["accounts"][0]["resources"]:
                resource["models_observed_at"] = "2020-01-01T00:00:00Z"
            storage.write_text(json.dumps(document), encoding="utf-8")
            reopened = RelayAccountsDomain(directory, http_client=fixture)

            third = reopened.refresh_resources(account_id)["resources"]

            self.assertEqual([["model-a", "model-b"]], [resource["models"] for resource in third])
            self.assertEqual(2, len([path for _, path, _ in fixture.requests if path == "/v1/models"]))

    def test_sub2api_a_row_without_a_confirmation_is_read_again(self) -> None:
        """A catalog an older build stored is a memory, not an answer.

        Rows written before ``models_observed_at`` existed cannot say when the
        station last spoke about them, so the first refresh after an upgrade
        asks the key -- which is also how a station that changed its roster in
        the meantime stops being reported from that stale file.
        """

        with tempfile.TemporaryDirectory() as directory:
            domain, fixture, account_id = self._sub2api_aged_catalog_domain(directory, ["model-a"])
            domain.refresh_resources(account_id)
            self.assertEqual(1, len([path for _, path, _ in fixture.requests if path == "/v1/models"]))

            storage = Path(directory) / ".litellm-runtime" / "relay-accounts.json"
            document = json.loads(storage.read_text(encoding="utf-8"))
            for resource in document["accounts"][0]["resources"]:
                resource.pop("models_observed_at", None)
            storage.write_text(json.dumps(document), encoding="utf-8")
            fixture.served = ["model-own"]
            reopened = RelayAccountsDomain(directory, http_client=fixture)

            resources = reopened.refresh_resources(account_id)["resources"]

            self.assertEqual([["model-own"]], [resource["models"] for resource in resources])
            self.assertEqual(2, len([path for _, path, _ in fixture.requests if path == "/v1/models"]))

    def test_sub2api_a_forced_refresh_asks_every_key_again(self) -> None:
        """刷新 is the person asking the station, so no window answers it."""

        with tempfile.TemporaryDirectory() as directory:
            domain, fixture, account_id = self._sub2api_aged_catalog_domain(directory, ["model-a"])
            domain.refresh_resources(account_id)
            self.assertEqual(1, len([path for _, path, _ in fixture.requests if path == "/v1/models"]))

            fixture.served = ["model-a", "model-b"]
            forced = domain.refresh_resources(account_id, force=True)["resources"]

            self.assertEqual([["model-a", "model-b"]], [resource["models"] for resource in forced])
            self.assertEqual(2, len([path for _, path, _ in fixture.requests if path == "/v1/models"]))

    def test_sub2api_keys_only_refresh_keeps_a_stored_catalog_past_its_window(self) -> None:
        """A key-page-only refresh leaves an aged sub2api catalog in place."""

        with tempfile.TemporaryDirectory() as directory:
            domain, fixture, account_id = self._sub2api_aged_catalog_domain(directory, ["model-a"])
            first = domain.refresh_resources(account_id)["resources"][0]
            self.assertEqual(["model-a"], first["models"])
            domain.apply()
            storage = Path(directory) / ".litellm-runtime" / "relay-accounts.json"
            document = json.loads(storage.read_text(encoding="utf-8"))
            for resource in document["accounts"][0]["resources"]:
                resource["models_observed_at"] = "2020-01-01T00:00:00Z"
            storage.write_text(json.dumps(document), encoding="utf-8")
            reopened = RelayAccountsDomain(directory, http_client=fixture)
            before_models = len([path for _, path, _ in fixture.requests if path == "/v1/models"])

            kept = reopened.refresh_resources(account_id, keys_only=True)["resources"][0]

            self.assertEqual(["model-a"], kept["models"])
            self.assertEqual("2020-01-01T00:00:00Z", kept["models_observed_at"])
            self.assertEqual(before_models, len([path for _, path, _ in fixture.requests if path == "/v1/models"]))

    def test_selected_key_catalog_resolves_a_key_whose_value_is_not_cached(self) -> None:
        """分组管理's selected-key read resolves a key like 获取模型 does.

        A key list read only carries token metadata; the key's value may not
        be cached yet.  Answering unavailable here while 获取模型 can still
        resolve the key and list its models made the two panes disagree for
        the same key.
        """

        with tempfile.TemporaryDirectory() as directory:
            fake = FakeRelayHTTPClient(
                {
                    "/v1/models": {"data": [{"id": "model-a"}]},
                    "/api/token/?p=1&size=100": {
                        "data": {"items": [{"id": 1, "name": "default", "status": 1, "key": "masked", "group": "default"}]}
                    },
                    "/api/user/self": {"data": {"quota": 1_000_000}},
                    "/api/status": {"data": {"quota_per_unit": 500_000}},
                }
            )
            domain = RelayAccountsDomain(directory, http_client=fake)
            account = domain.dispatch(
                "account.add",
                {"type": "newapi", "label": "New API", "origin": "https://relay.example.test"},
            )["accounts"][0]
            domain.accept_login_result(account["id"], username="person", access_token="replace-token")
            domain.refresh_resources(account["id"], keys_only=True)
            domain.apply()
            self.assertFalse(any(path == "/api/token/1/key" for _, path, _ in fake.requests))

            models = domain.selected_key_catalog(f"{account['id']}:newapi-1")

            self.assertEqual(["model-a"], models)
            self.assertTrue(any(path == "/api/token/1/key" for _, path, _ in fake.requests))
            row = domain.snapshot()["accounts"][0]["resources"][0]
            self.assertEqual(["model-a"], row["models"])
            self.assertTrue(row["models_observed_at"])

    def test_a_catalog_without_its_groups_confirmation_is_read_again(self) -> None:
        """A catalog stamped under another group cannot stand for this group.

        Old rows carry no group marker at all, and a race could record a
        listing the station answered for the key's previous group.  Either way
        the models are not an answer for the group the row now names; the next
        refresh asks the key again instead of painting the stale list.
        """

        with tempfile.TemporaryDirectory() as directory:
            domain, fixture, account_id = self._sub2api_aged_catalog_domain(directory, ["model-a"])
            domain.refresh_resources(account_id)
            storage = Path(directory) / ".litellm-runtime" / "relay-accounts.json"
            document = json.loads(storage.read_text(encoding="utf-8"))
            resource = document["accounts"][0]["resources"][0]
            resource["models"] = ["stale-from-old-group"]
            resource["models_group_id"] = "69"
            resource["models_observed_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            storage.write_text(json.dumps(document), encoding="utf-8")
            fixture.served = ["model-b"]
            reopened = RelayAccountsDomain(directory, http_client=fixture)

            refreshed = reopened.refresh_resources(account_id)["resources"][0]

            self.assertEqual(["model-b"], refreshed["models"])
            self.assertEqual("70", refreshed["models_group_id"])
            self.assertEqual(2, len([path for _, path, _ in fixture.requests if path == "/v1/models"]))

    def test_a_listing_restamps_the_row_without_moving_a_revision(self) -> None:
        """Recording the same roster is a confirmation, not an edit.

        The row the sheet paints takes the moment of the answer either way, so a
        listing that agrees with what is stored still proves the key is current.
        Its models did not change, so the relay store's own revision stays put --
        an observation is not a settings write.
        """

        with tempfile.TemporaryDirectory() as directory:
            domain, _fixture, account_id = self._sub2api_aged_catalog_domain(directory, ["model-a"])
            domain.refresh_resources(account_id)
            account = domain.snapshot()["accounts"][0]
            source = {
                "station_id": account["station_id"],
                "account_id": account_id,
                "resource_id": account["resources"][0]["id"],
            }
            before = domain.revision

            self.assertTrue(domain.record_key_catalog(source, ["model-a"]))
            self.assertEqual(before, domain.revision)
            self.assertTrue(domain.snapshot()["accounts"][0]["resources"][0]["models_observed_at"])

            self.assertTrue(domain.record_key_catalog(source, ["model-a", "model-b"]))
            self.assertGreater(domain.revision, before)
            self.assertEqual(
                ["model-a", "model-b"],
                domain.snapshot()["accounts"][0]["resources"][0]["models"],
            )
            # A source that names no row this account carries writes nothing.
            self.assertFalse(
                domain.record_key_catalog({**source, "resource_id": "sub2api-999"}, ["model-c"])
            )

    def test_sub2api_an_answered_empty_catalog_survives_the_next_refresh(self) -> None:
        """A key that answered "nothing" keeps that answer on the next open.

        The row is read once and stamped, so the next refresh reuses it.  That
        reuse used to be a hole: ``stored_list or models`` read the stored empty
        list as "no information" and substituted the page's whole catalog, so
        the same key that had just answered ``{"data": []}`` inherited models
        it does not serve.
        """

        with tempfile.TemporaryDirectory() as directory:
            domain, fixture, account_id = self._sub2api_aged_catalog_domain(
                directory,
                [],
                # The page serves one *other* group, so the deployment's catalog
                # is non-empty and this key is not described by it.
                page={
                    "code": 0,
                    "data": [
                        {
                            "name": "other",
                            "platforms": [
                                {
                                    "platform": "openai",
                                    "groups": [{"id": 43, "name": "Other"}],
                                    "supported_models": [{"name": "union-model"}],
                                }
                            ],
                        }
                    ],
                },
            )
            first = domain.refresh_resources(account_id)["resources"]
            self.assertEqual([[]], [resource["models"] for resource in first])
            self.assertEqual(1, len([path for _, path, _ in fixture.requests if path == "/v1/models"]))

            second = domain.refresh_resources(account_id)["resources"]

            # The empty answer stands for the whole window: it is not a page
            # catalog's turn to fill the row just because the key is not read.
            self.assertEqual([[]], [resource["models"] for resource in second])
            self.assertEqual(1, len([path for _, path, _ in fixture.requests if path == "/v1/models"]))

    def test_binding_materials_reads_only_the_keys_it_resolves(self) -> None:
        """One binding on a 19-key account is one key's catalog, read once.

        The Apply-time read used to list every key's own gateway catalog, and
        then the resolution read the key it was actually judging a second time:
        one newly bound key cost 25 requests on a 19-key account, all inside the
        store lock.  A source the caller names is exactly what the read is for.
        """

        fake = FakeRelayHTTPClient(
            {
                "/api/v1/keys?page=1&page_size=100": {
                    "code": 0,
                    "data": {
                        "items": [
                            {"id": 4, "name": "Alpha", "status": "active", "key": "sk-replace-alpha-key", "group_id": 70},
                            {"id": 5, "name": "Beta", "status": "active", "key": "sk-replace-beta-key", "group_id": 71},
                            {"id": 6, "name": "Gamma", "status": "active", "key": "sk-replace-gamma-key", "group_id": 72},
                        ]
                    },
                },
                "/api/v1/channels/available": {"code": 0, "data": []},
                "/v1/models": {"object": "list", "data": [{"id": "model-own"}]},
            }
        )
        with tempfile.TemporaryDirectory() as directory:
            domain = RelayAccountsDomain(directory, http_client=fake)
            account_id = domain.dispatch(
                "add",
                {"type": "sub2api", "label": "Sub Relay", "origin": "https://sub.example.test"},
            )["accounts"][0]["id"]
            domain.accept_login_result(account_id, username="sample@example.test", cookie="session=replace-cookie")
            domain.refresh_resources(account_id)
            account = domain.snapshot()["accounts"][0]
            fake.requests.clear()

            materials = domain.binding_materials(
                [
                    {
                        "station_id": account["station_id"],
                        "account_id": account_id,
                        "resource_id": "sub2api-5",
                    }
                ],
                refresh=True,
                slot_credentials={},
            )

            self.assertEqual([], materials["issues"])
            self.assertEqual("sk-replace-beta-key", materials["resources"][0]["api_key"])
            self.assertEqual(["model-own"], materials["resources"][0]["models"])
            model_reads = [
                headers.get("Authorization", "")
                for _, path, headers in fake.requests
                if path == "/v1/models"
            ]
            # The one key this Apply names, once: not every key, and not the
            # same key twice (the account read already answered for it).
            self.assertEqual(["Bearer sk-replace-beta-key"], model_reads)

    def test_a_failed_catalog_read_is_not_mistaken_for_the_answer(self) -> None:
        """A gateway read that learned nothing is retried, not trusted.

        The account keeps the key's stored list when its own catalog read fails,
        so a resolution that treated every named key as answered would mark that
        stale list authoritative and skip the one retry that could still answer.
        """

        class FlakyGatewayClient(FakeRelayHTTPClient):
            def __init__(self, responses: dict[str, object]) -> None:
                super().__init__(responses)
                self.gateway_attempts = 0
                self.fail_next_gateway = False
                self.gateway_models = ["model-old"]

            def json(self, origin: str, path: str, *, headers: dict[str, str]) -> object:
                if path != "/v1/models":
                    return super().json(origin, path, headers=headers)
                self.requests.append((origin, path, dict(headers)))
                self.gateway_attempts += 1
                if self.fail_next_gateway:
                    self.fail_next_gateway = False
                    raise RelayAccountsError("Gateway catalog unavailable")
                return {"object": "list", "data": [{"id": name} for name in self.gateway_models]}

        fake = FlakyGatewayClient(
            {
                "/api/v1/keys?page=1&page_size=100": {
                    "code": 0,
                    "data": {
                        "items": [
                            {"id": 4, "name": "Alpha", "status": "active", "key": "sk-replace-alpha-key", "group_id": 70},
                        ]
                    },
                },
                "/api/v1/channels/available": {"code": 0, "data": []},
            }
        )
        with tempfile.TemporaryDirectory() as directory:
            domain = RelayAccountsDomain(directory, http_client=fake)
            account_id = domain.dispatch(
                "add",
                {"type": "sub2api", "label": "Sub Relay", "origin": "https://sub.example.test"},
            )["accounts"][0]["id"]
            domain.accept_login_result(account_id, username="sample@example.test", cookie="session=replace-cookie")
            domain.refresh_resources(account_id)
            account = domain.snapshot()["accounts"][0]
            self.assertEqual(["model-old"], account["resources"][0]["models"])

            fake.gateway_attempts = 0
            fake.fail_next_gateway = True
            fake.gateway_models = ["model-new"]
            materials = domain.binding_materials(
                [
                    {
                        "station_id": account["station_id"],
                        "account_id": account_id,
                        "resource_id": "sub2api-4",
                    }
                ],
                refresh=True,
                slot_credentials={},
            )

            # The refresh's read failed and left the stored list; the
            # resolution then asked the key itself, which answered.
            self.assertEqual(2, fake.gateway_attempts)
            self.assertEqual([], materials["issues"])
            self.assertIn("model-new", materials["resources"][0]["models"])

    def test_a_key_the_station_stopped_listing_is_removed_without_a_refresh(self) -> None:
        """The lazy key read states the same verdict a full refresh did.

        The credential a resolving read needs comes from the key itself (one
        page), so the account-wide refresh is not what establishes that a key is
        gone.  When the station's answer omits it, the value still sitting on a
        slot or in this process's cache must not resolve the binding.
        """

        fake = FakeRelayHTTPClient(
            {
                "/api/v1/keys?page=1&page_size=100": {
                    "code": 0,
                    "data": {
                        "items": [
                            {"id": 4, "name": "Alpha", "status": "active", "key": "sk-replace-alpha-key", "group_id": 70},
                        ]
                    },
                },
                "/api/v1/channels/available": {"code": 0, "data": []},
                "/v1/models": {"object": "list", "data": [{"id": "model-own"}]},
            }
        )
        with tempfile.TemporaryDirectory() as directory:
            domain = RelayAccountsDomain(directory, http_client=fake)
            account_id = domain.dispatch(
                "add",
                {"type": "sub2api", "label": "Sub Relay", "origin": "https://sub.example.test"},
            )["accounts"][0]["id"]
            domain.accept_login_result(account_id, username="sample@example.test", cookie="session=replace-cookie")
            domain.refresh_resources(account_id)
            account = domain.snapshot()["accounts"][0]
            # The station stops listing the key the account still remembers.
            fake.responses["/api/v1/keys?page=1&page_size=100"] = {
                "code": 0,
                "data": {
                    "items": [
                        {"id": 5, "name": "Beta", "status": "active", "key": "sk-replace-beta-key", "group_id": 71},
                    ]
                },
            }

            materials = domain.binding_materials(
                [
                    {
                        "station_id": account["station_id"],
                        "account_id": account_id,
                        "resource_id": "sub2api-4",
                    }
                ],
                slot_credentials={},
            )

            self.assertEqual([], materials["resources"])
            self.assertIn("resource_removed", {item["code"] for item in materials["issues"]})

    def test_newapi_a_single_binding_reads_only_its_own_key_catalog(self) -> None:
        """Resolving one binding reads that key's gateway exactly once."""

        fake = FakeRelayHTTPClient(
            {
                "/api/user/models": {"data": ["model-glm", "model-ds"]},
                "/api/token/?p=1&size=100": {
                    "data": {
                        "items": [
                            {"id": 7, "name": "alpha", "status": 1, "group": "glm"},
                            {"id": 8, "name": "beta", "status": 1, "group": "deepseek"},
                        ]
                    }
                },
                "/api/user/models?group=glm": {"data": ["model-glm"]},
                "/api/user/models?group=deepseek": {"data": ["model-ds"]},
                "/api/token/7/key": {"data": {"key": "sk-replace-alpha"}},
                "/api/token/8/key": {"data": {"key": "sk-replace-beta"}},
                "/api/user/self": {"data": {"quota": 1_250_000}},
                "/api/status": {"data": {"quota_per_unit": 500_000}},
            }
        )
        with tempfile.TemporaryDirectory() as directory:
            domain = RelayAccountsDomain(directory, http_client=fake)
            account_id = domain.dispatch(
                "add",
                {"type": "newapi", "label": "Relay", "origin": "https://relay.example.test"},
            )["accounts"][0]["id"]
            domain.accept_login_result(account_id, username="person", cookie="session=fixture")
            domain.refresh_resources(account_id)
            account = domain.snapshot()["accounts"][0]
            fake.requests.clear()

            materials = domain.binding_materials(
                [
                    {
                        "station_id": account["station_id"],
                        "account_id": account_id,
                        "resource_id": "newapi-7",
                    }
                ],
                refresh=True,
                slot_credentials={},
            )

            self.assertEqual([], materials["issues"])
            self.assertEqual(
                [{"Authorization": "Bearer sk-replace-alpha"}],
                [headers for _, path, headers in fake.requests if path == "/v1/models"],
            )
            self.assertEqual([], [path for _, path, _ in fake.requests if path.startswith("/api/user/models")])

    def test_sub2api_each_key_keeps_its_own_gateway_model_list(self) -> None:
        """A failed key read leaves its catalog unknown."""

        class PerKeyGatewayClient(FakeRelayHTTPClient):
            def json(self, origin: str, path: str, *, headers: dict[str, str]) -> object:
                if path == "/v1/models":
                    self.requests.append((origin, path, dict(headers)))
                    key = headers.get("Authorization", "")
                    if key.endswith("sk-replace-silent-key"):
                        raise RelayAccountsError("Gateway catalog unavailable")
                    suffix = key.rsplit("-", 2)[-2]
                    return {"object": "list", "data": [{"id": f"model-{suffix}"}]}
                return super().json(origin, path, headers=headers)

        fake = PerKeyGatewayClient(
            {
                "/api/v1/keys?page=1&page_size=100": {
                    "code": 0,
                    "data": {
                        "items": [
                            {"id": 4, "name": "Alpha", "status": "active", "key": "sk-replace-alpha-key"},
                            {"id": 5, "name": "Beta", "status": "active", "key": "sk-replace-beta-key"},
                            {"id": 6, "name": "Silent", "status": "active", "key": "sk-replace-silent-key"},
                        ]
                    },
                },
                "/api/v1/channels/available": {
                    "code": 0,
                    "data": [{"name": "channel", "platforms": [{"platform": "openai", "supported_models": [{"name": "union-model"}]}]}],
                },
            }
        )
        with tempfile.TemporaryDirectory() as directory:
            domain = RelayAccountsDomain(directory, http_client=fake)
            account_id = domain.dispatch(
                "add",
                {"type": "sub2api", "label": "Sub Relay", "origin": "https://sub.example.test"},
            )["accounts"][0]["id"]
            domain.accept_login_result(
                account_id,
                username="sample@example.test",
                access_token="replace-dashboard-token",
            )

            resources = domain.refresh_resources(account_id)["resources"]

            self.assertEqual(
                [["model-alpha"], ["model-beta"], []],
                [resource["models"] for resource in resources],
            )
            self.assertEqual("", resources[2]["models_observed_at"])
            self.assertEqual(
                [
                    {"Authorization": "Bearer sk-replace-alpha-key"},
                    {"Authorization": "Bearer sk-replace-beta-key"},
                    {"Authorization": "Bearer sk-replace-silent-key"},
                ],
                sorted(
                    [headers for _, path, headers in fake.requests if path == "/v1/models"],
                    key=lambda headers: headers["Authorization"],
                ),
            )

    def test_sub2api_a_gateway_answering_no_models_does_not_keep_the_union(self) -> None:
        """One key serving nothing is an answer, not a read that failed.

        The row above proves an unreadable gateway falls back to the page's
        catalog, because a failure is not evidence about the key.  The gateway
        *answering* with an empty list is evidence: this key calls nothing, and
        the station says so for every request to it.  Keeping the union there
        made 分组管理 list models beside that key while its own 获取模型 read
        reported 供应商未返回模型 — the same station fact, read twice and
        reported two ways.
        """

        class EmptyGatewayClient(FakeRelayHTTPClient):
            def json(self, origin: str, path: str, *, headers: dict[str, str]) -> object:
                if path == "/v1/models":
                    self.requests.append((origin, path, dict(headers)))
                    if headers.get("Authorization", "").endswith("sk-replace-served-key"):
                        return {"object": "list", "data": [{"id": "model-served"}]}
                    return {"object": "list", "data": []}
                return super().json(origin, path, headers=headers)

        fake = EmptyGatewayClient(
            {
                "/api/v1/keys?page=1&page_size=100": {
                    "code": 0,
                    "data": {
                        "items": [
                            {"id": 4, "name": "Served", "status": "active", "key": "sk-replace-served-key", "group_id": 41},
                            {"id": 5, "name": "Empty", "status": "active", "key": "sk-replace-empty-key", "group_id": 42},
                        ]
                    },
                },
                # The page describes one *other* group, so the deployment's own
                # catalog is non-empty and neither key is described by it.  Both
                # keys are then read directly, which is where the two answers
                # below differ.
                "/api/v1/channels/available": {
                    "code": 0,
                    "data": [
                        {
                            "name": "other",
                            "platforms": [
                                {
                                    "platform": "openai",
                                    "groups": [{"id": 43, "name": "Other"}],
                                    "supported_models": [{"name": "union-model"}],
                                }
                            ],
                        }
                    ],
                },
            }
        )
        with tempfile.TemporaryDirectory() as directory:
            domain = RelayAccountsDomain(directory, http_client=fake)
            account_id = domain.dispatch(
                "add",
                {"type": "sub2api", "label": "Sub Relay", "origin": "https://sub.example.test"},
            )["accounts"][0]["id"]
            domain.accept_login_result(
                account_id,
                username="sample@example.test",
                access_token="replace-dashboard-token",
            )

            resources = domain.refresh_resources(account_id)["resources"]
            by_name = {resource["name"]: resource["models"] for resource in resources}
            self.assertEqual(["model-served"], by_name["Served"])
            self.assertEqual([], by_name["Empty"])

    def test_sub2api_cookie_only_session_can_import_models(self) -> None:
        fake = FakeRelayHTTPClient(
            {
                "/api/v1/keys?page=1&page_size=100": {
                    "code": 0,
                    "data": {"items": [{"id": 4, "status": "active", "key": "sk-replace-sub-key"}]},
                },
                "/api/v1/channels/available": {
                    "code": 0,
                    "data": [{"name": "channel", "platforms": [{"platform": "openai", "supported_models": [{"name": "model-a"}]}]}],
                },
                "/v1/models": {"object": "list", "data": [{"id": "model-a"}]},
            }
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            domain = RelayAccountsDomain(root, http_client=fake)
            account_id = domain.dispatch(
                "add",
                {"type": "sub2api", "label": "Cookie Relay", "origin": "https://sub.example.test"},
            )["accounts"][0]["id"]
            domain.accept_login_result(
                account_id,
                username="sample@example.test",
                cookie="session=replace-cookie",
            )
            providers = ProvidersModelsDomain(root / "config.yaml")

            resources = domain.refresh_resources(account_id)["resources"]
            result = domain.import_resources(
                account_id,
                [resource["id"] for resource in resources],
                providers,
                mode="independent",
            )

            self.assertEqual(1, result["model_count"])
            self.assertTrue(all(headers == {"Cookie": "session=replace-cookie"} for _, path, headers in fake.requests if path != "/v1/models"))
            self.assertEqual(
                [{"Authorization": "Bearer sk-replace-sub-key"}],
                [headers for _, path, headers in fake.requests if path == "/v1/models"],
            )

    def test_sub2api_import_uses_the_selected_key_id_when_names_repeat(self) -> None:
        fake = FakeRelayHTTPClient(
            {
                "/api/v1/keys?page=1&page_size=100": {
                    "code": 0,
                    "data": {
                        "items": [
                            {"id": 4, "name": "Default", "status": "active", "key": "sk-replace-old-key"},
                            {"id": 5, "name": "Default", "status": "active", "key": "sk-replace-selected-key"},
                        ]
                    },
                },
                "/api/v1/channels/available": {
                    "code": 0,
                    "data": [{"name": "channel", "platforms": [{"platform": "openai", "supported_models": [{"name": "model-a"}]}]}],
                },
            }
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            domain = RelayAccountsDomain(root, http_client=fake)
            account_id = domain.dispatch(
                "add",
                {"type": "sub2api", "label": "Sub Relay", "origin": "https://sub.example.test"},
            )["accounts"][0]["id"]
            domain.accept_login_result(
                account_id,
                username="sample@example.test",
                access_token="replace-access-token",
            )
            resources = domain.refresh_resources(account_id)["resources"]
            providers = ProvidersModelsDomain(root / "config.yaml")

            domain.import_resources(account_id, ["sub2api-5"], providers, mode="independent")

            private = providers.export(include_sensitive=True)["providers"][0]
            self.assertEqual("sk-replace-selected-key", private["api_key"])
            self.assertEqual(["Default"], [item["name"] for item in private["api_keys"]])

    def test_selected_resources_are_staged_only_after_explicit_import(self) -> None:
        fake = FakeRelayHTTPClient(
            {
                "/api/user/models": {"success": True, "data": ["model-a", "model-b"]},
                "/api/token/?p=1&size=100": {
                    "success": True,
                    "data": {
                        "items": [
                            {"id": 7, "status": 1, "name": "Primary", "key": "masked-a"},
                            {"id": 8, "status": 1, "name": "Secondary", "key": "masked-b"},
                        ]
                    },
                },
                "/api/token/7/key": {"success": True, "data": {"key": "replace-primary-key"}},
                "/api/token/8/key": {"success": True, "data": {"key": "replace-secondary-key"}},
            }
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            relay = RelayAccountsDomain(root, http_client=fake)
            account = relay.dispatch(
                "account.add",
                {"type": "newapi", "label": "Relay", "origin": "https://relay.example.test"},
            )["accounts"][0]
            providers = ProvidersModelsDomain(root / "config.yaml")
            core = CoreStore(domains=[relay, providers])

            core.accept_relay_login(
                account_id=account["id"],
                account_type="newapi",
                label="Relay",
                origin="https://relay.example.test",
                username="sample-user",
                cookie="session=replace-cookie",
            )
            core.refresh_relay_resources(account["id"], revision=core.revision)
            snapshot = core.snapshot()
            resources = snapshot["domains"]["relay_accounts"]["accounts"][0]["resources"]
            self.assertEqual(["Primary", "Secondary"], [item["name"] for item in resources])
            self.assertNotIn("replace-primary-key", json.dumps(snapshot))
            self.assertNotIn("masked-a", json.dumps(snapshot))
            self.assertFalse(snapshot["drafts"]["providers_models"]["dirty"])

            imported = core.import_relay_resources(account["id"], [resources[1]["id"]], revision=core.revision)

            self.assertTrue(imported["imported"])
            provider = providers.export(include_sensitive=True)["providers"][0]
            self.assertEqual(["Secondary"], [item["name"] for item in provider["api_keys"]])
            self.assertEqual("", provider["api_key"])
            self.assertEqual("relay", provider["api_keys"][0]["source"]["kind"])
            self.assertEqual(account["station_id"], provider["api_keys"][0]["source"]["station_id"])
            self.assertEqual(resources[1]["id"], provider["api_keys"][0]["source"]["resource_id"])
            self.assertEqual(["model-a", "model-b"], [item["model_name"] for item in provider["models"]])
            self.assertTrue(core.snapshot()["drafts"]["providers_models"]["dirty"])


class RelayReadPolicyTests(unittest.TestCase):
    """One station read's bound and the one retry a dropped read is allowed.

    A relay commonly fails by dropping the connection instead of answering, and
    the refresh waits for the slowest read of its round, so a read gets a short
    attempt bound (``READ_TIMEOUT_SECONDS``) with one more attempt after a
    transport failure, while a write is never replayed and a documentary read
    answers from a single short attempt.
    """

    @staticmethod
    def _serve(handler: type[BaseHTTPRequestHandler]) -> tuple[ThreadingHTTPServer, threading.Thread]:
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        # ``serve_forever`` otherwise notices the ``shutdown()`` in every test's
        # cleanup only every 0.5 seconds, which over six servers is most of this
        # class's runtime.
        thread = threading.Thread(
            target=server.serve_forever,
            kwargs={"poll_interval": 0.05},
            daemon=True,
        )
        thread.start()
        return server, thread

    def test_a_read_the_station_drops_is_sent_once_more(self) -> None:
        attempts: list[str] = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                attempts.append(self.path)
                if len(attempts) == 1:
                    # The station drops the first connection without answering,
                    # which is how a flaky relay fails.
                    self.close_connection = True
                    self.connection.close()
                    return
                body = json.dumps({"data": {"ok": True}}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, _format: str, *_args: object) -> None:
                return

        server, thread = self._serve(Handler)
        try:
            origin = f"http://127.0.0.1:{server.server_address[1]}"
            payload = RelayHTTPClient().json(origin, "/api/v1/keys?page=1&page_size=100", headers={})

            self.assertEqual({"data": {"ok": True}}, payload)
            self.assertEqual(["/api/v1/keys?page=1&page_size=100"] * 2, attempts)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_a_read_that_stalls_stops_at_the_read_bound_and_retries(self) -> None:
        attempts: list[str] = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                attempts.append(self.path)
                # Hold the socket open past the read bound: the client waits for
                # the bound, gives up, and resends the read with the next bound.
                time.sleep(0.6)
                self.close_connection = True
                self.connection.close()

            def log_message(self, _format: str, *_args: object) -> None:
                return

        server, thread = self._serve(Handler)
        try:
            origin = f"http://127.0.0.1:{server.server_address[1]}"
            with mock.patch.object(relay_accounts, "READ_ATTEMPT_SECONDS", (0.2, 0.2)), mock.patch.object(
                relay_accounts, "RELAY_REQUEST_INTERVAL_SECONDS", (0.01, 0.02)
            ):
                started = time.monotonic()
                with self.assertRaises(RelayTransportError) as caught:
                    RelayHTTPClient().json(origin, "/api/v1/keys?page=1&page_size=100", headers={})
                elapsed = time.monotonic() - started

            self.assertEqual("Relay is unavailable", str(caught.exception))
            self.assertEqual(2, len(attempts))
            self.assertLess(elapsed, 1.0)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_a_dropped_read_gets_the_next_longer_bound(self) -> None:
        """A station that is merely slow is not lost with the short first bound."""

        attempts: list[str] = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                attempts.append(self.path)
                first_attempt = len(attempts) == 1
                # Both attempts are slow, so the retry only succeeds on the
                # longer bound; reusing the first bound would time it out again.
                time.sleep(0.5)
                if first_attempt:
                    self.close_connection = True
                    self.connection.close()
                    return
                body = json.dumps({"data": {"ok": True}}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, _format: str, *_args: object) -> None:
                return

        server, thread = self._serve(Handler)
        try:
            origin = f"http://127.0.0.1:{server.server_address[1]}"
            with mock.patch.object(relay_accounts, "READ_ATTEMPT_SECONDS", (0.2, 2.0)), mock.patch.object(
                relay_accounts, "RELAY_REQUEST_INTERVAL_SECONDS", (0.01, 0.02)
            ):
                started = time.monotonic()
                payload = RelayHTTPClient().json(origin, "/api/v1/keys?page=1&page_size=100", headers={})
                elapsed = time.monotonic() - started

            self.assertEqual({"data": {"ok": True}}, payload)
            self.assertEqual(2, len(attempts))
            self.assertGreaterEqual(elapsed, 0.7)
            self.assertLess(elapsed, 1.5)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_a_write_is_never_sent_twice(self) -> None:
        attempts: list[str] = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                attempts.append(self.path)
                self.close_connection = True
                self.connection.close()

            def log_message(self, _format: str, *_args: object) -> None:
                return

        server, thread = self._serve(Handler)
        try:
            origin = f"http://127.0.0.1:{server.server_address[1]}"
            with mock.patch.object(relay_accounts, "REQUEST_TIMEOUT_SECONDS", 0.2):
                with self.assertRaises(RelayTransportError):
                    RelayHTTPClient().post(origin, "/api/token/7/key", headers={})

            self.assertEqual(["/api/token/7/key"], attempts)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_a_documentary_read_gets_one_short_attempt(self) -> None:
        """The balance can never hold the round trip that carries the key list."""

        attempts: list[str] = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                attempts.append(self.path)
                time.sleep(0.6)
                self.close_connection = True
                self.connection.close()

            def log_message(self, _format: str, *_args: object) -> None:
                return

        server, thread = self._serve(Handler)
        try:
            origin = f"http://127.0.0.1:{server.server_address[1]}"
            with mock.patch.object(relay_accounts, "OPTIONAL_READ_TIMEOUT_SECONDS", 0.2), mock.patch.object(
                relay_accounts, "READ_ATTEMPT_SECONDS", (5.0, 5.0, 5.0)
            ):
                started = time.monotonic()
                with self.assertRaises(RelayTransportError):
                    RelayHTTPClient().json(origin, "/api/v1/user/profile", headers={})
                elapsed = time.monotonic() - started

            self.assertEqual(["/api/v1/user/profile"], attempts)
            self.assertLess(elapsed, 1.0)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_a_key_gateway_catalog_is_documentary(self) -> None:
        """A key's own model catalog never holds the round trip that carries keys."""

        attempts: list[str] = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                attempts.append(self.path)
                time.sleep(0.6)
                self.close_connection = True
                self.connection.close()

            def log_message(self, _format: str, *_args: object) -> None:
                return

        server, thread = self._serve(Handler)
        try:
            origin = f"http://127.0.0.1:{server.server_address[1]}"
            with mock.patch.object(relay_accounts, "OPTIONAL_READ_TIMEOUT_SECONDS", 0.2), mock.patch.object(
                relay_accounts, "READ_ATTEMPT_SECONDS", (5.0, 5.0, 5.0)
            ):
                started = time.monotonic()
                with self.assertRaises(RelayTransportError):
                    RelayHTTPClient().json(origin, "/v1/models", headers={})
                elapsed = time.monotonic() - started

            self.assertEqual(["/v1/models"], attempts)
            self.assertLess(elapsed, 1.0)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_a_transport_error_keeps_the_message_every_caller_classifies(self) -> None:
        self.assertTrue(issubclass(RelayTransportError, RelayAccountsError))
        self.assertEqual("Relay is unavailable", str(RelayTransportError()))
    def test_a_newapi_fork_account_id_travels_as_the_account_header(self) -> None:
        """A fork that requires ``New-Api-User`` must receive the station's own id.

        New API resolves that header with ``strconv.Atoi`` and compares it to the
        session's user, so without it every dashboard read answers
        ``未提供 New-Api-User`` and an account that is genuinely signed in reads as
        unusable — which is what left 供应商与模型 reporting 登录成功 but 无法加载 API
        资源.  The id is the station's own, captured with the session and sent on
        every authenticated read (refresh, group catalog, key list, and a key
        materialization) rather than guessed from a label or a username.
        """

        with tempfile.TemporaryDirectory() as directory:
            fake = FakeRelayHTTPClient(
                {
                    "/api/user/models": {"data": ["gpt-5.6-sol"]},
                    "/api/token/?p=1&size=100": {
                        "data": {
                            "items": [
                                {"id": 4154, "name": "x-cheap", "status": 1, "key": "sk-replace-key"}
                            ]
                        }
                    },
                    "/api/user/self": {"data": {"quota": 1_250_000}},
                    "/api/status": {"data": {"quota_per_unit": 500_000}},
                    "/api/token/4154/key": {"data": {"key": "sk-replace-key"}},
                }
            )
            domain = RelayAccountsDomain(directory, http_client=fake)
            account = domain.dispatch(
                "account.add",
                {"type": "newapi", "label": "NIMBUS", "origin": "https://relay.example.test"},
            )["accounts"][0]
            domain.accept_login_result(
                account["id"],
                username="riveryang6@example.test",
                access_token="replace-token",
                user_id="2411",
            )

            domain.refresh_resources(account["id"])
            domain.trusted_secret_value("api_key", f"{account['id']}:newapi-4154")

            authenticated = [
                (path, headers) for _, path, headers in fake.requests if path != "/api/status"
            ]
            self.assertTrue(authenticated)
            for path, headers in authenticated:
                self.assertEqual("2411", headers.get("New-Api-User"), path)
                self.assertIn("Authorization", headers)
            # The unauthenticated type probe still carries no account identity.
            self.assertEqual(
                ["/api/status"],
                [path for _, path, headers in fake.requests if not headers.get("New-Api-User")],
            )

    def test_a_station_id_that_is_not_a_decimal_id_is_never_sent(self) -> None:
        """A value the header cannot carry is dropped, never invented.

        ``New-Api-User`` is parsed as a decimal integer, so a username, a UUID,
        or a label would be rejected as a mismatched account.  An account that
        never reported a usable id must therefore send no header at all, which
        is what a stock New API endpoint accepts.
        """

        with tempfile.TemporaryDirectory() as directory:
            fake = FakeRelayHTTPClient(
                {
                    "/api/user/models": {"data": ["gpt-test"]},
                    "/api/token/?p=1&size=100": {
                        "data": {"items": [{"id": 1, "name": "default", "status": 1, "key": "masked"}]}
                    },
                    "/api/user/self": {"data": {"quota": 500_000}},
                    "/api/status": {"data": {"quota_per_unit": 500_000}},
                }
            )
            domain = RelayAccountsDomain(directory, http_client=fake)
            account = domain.dispatch(
                "account.add",
                {"type": "newapi", "label": "New API", "origin": "https://relay.example.test"},
            )["accounts"][0]
            for rejected in ("2411\r\nX-Evil: 1", "riveryang6", "user-2411", "4711abc", ""):
                domain.accept_login_result(
                    account["id"],
                    username="person",
                    access_token="replace-token",
                    user_id=rejected,
                )
                fake.requests.clear()

                domain.refresh_resources(account["id"])

                self.assertNotIn(
                    "New-Api-User",
                    {key for _, path, headers in fake.requests for key in headers},
                    rejected,
                )

    def test_a_sub2api_station_never_receives_the_newapi_account_header(self) -> None:
        """The header belongs to one station family, not to every dashboard read.

        A sub2api deployment authenticates its dashboard API with the session
        cookie alone, and an invented header on its requests would be sent to a
        service that never asked for one.
        """

        with tempfile.TemporaryDirectory() as directory:
            fake = FakeRelayHTTPClient(
                {
                    "/api/v1/user/profile": {"data": {"balance": 8.75}},
                    "/api/v1/keys?page=1&page_size=100": {
                        "data": {"items": [{"id": "11", "name": "alpha", "status": "active", "key": "sk-a"}]}
                    },
                    "/api/v1/channels/available": {
                        "data": [{"platforms": [{"supported_models": ["model-test"]}]}]
                    },
                }
            )
            domain = RelayAccountsDomain(directory, http_client=fake)
            account_id = domain.dispatch(
                "account.add",
                {"type": "sub2api", "label": "Sub2API", "origin": "https://relay.example.test"},
            )["accounts"][0]["id"]
            # Even an id the caller wrongly attaches stays off a sub2api read.
            domain.accept_login_result(
                account_id,
                username="account-a@example.test",
                access_token="replace-token",
                user_id="2411",
            )
            fake.requests.clear()

            domain.refresh_resources(account_id)

            self.assertTrue(fake.requests)
            self.assertEqual(
                [],
                [
                    path
                    for _, path, headers in fake.requests
                    if "New-Api-User" in headers
                ],
            )

    def test_a_refresh_keeps_the_staged_rename_visible(self) -> None:
        """A read must not overwrite the preview of staged work.

        A station read reports the station's own state, and a staged edit has not
        reached it yet.  Folding the read straight over the account therefore
        replaced 自动分组's just-staged renames with the station's old key names,
        and the 分组管理 sheet showed the un-grouped reading again — the switch
        looked like it had done nothing even though every rename was staged and
        Apply wrote them all correctly.
        """

        with tempfile.TemporaryDirectory() as directory:
            fake = FakeRelayHTTPClient(
                {
                    "/api/user/models": {"data": ["gpt-test"]},
                    "/api/token/?p=1&size=100": {
                        "data": {
                            "items": [
                                {"id": 1, "name": "fast", "status": 1, "key": "sk-1", "group": "gpt-pro"},
                                {"id": 2, "name": "pro", "status": 1, "key": "sk-2", "group": "gpt-pro"},
                            ]
                        }
                    },
                    "/api/user/self": {"data": {"quota": 500_000}},
                    "/api/status": {"data": {"quota_per_unit": 500_000}},
                    "/api/user/self/groups": {"data": {"gpt-pro": {"ratio": 1.0}}},
                }
            )
            domain = RelayAccountsDomain(directory, http_client=fake)
            account = domain.dispatch(
                "account.add",
                {"type": "newapi", "label": "NIMBUS", "origin": "https://relay.example.test"},
            )["accounts"][0]
            domain.accept_login_result(account["id"], username="person", access_token="replace-token")
            domain.refresh_resources(account["id"])

            aligned = domain.set_auto_grouping(account["id"], True)
            # 自动分组 owns one key per group: the group's first key is kept and
            # renamed, and the extra key in the same group is staged for
            # deletion.
            self.assertEqual(
                ["gpt-pro", "pro"],
                [resource["name"] for resource in aligned["resources"]],
            )
            self.assertTrue(any(
                operation["kind"] == "api_key_update"
                for operation in domain._pending_operations
            ))
            self.assertTrue(any(
                operation["kind"] == "api_key_delete"
                for operation in domain._pending_operations
            ))

            # The pane's own mount probe (or opening the sheet) reads the
            # station again.  The fixture keeps reporting the original two keys,
            # so a read that simply replaced the account would undo the rename
            # and resurrect the duplicate the layout just retired; the layout
            # must survive it as the one-key-one-group shape it staged.
            refreshed = domain.refresh_resources(account["id"])
            self.assertEqual(
                ["gpt-pro"],
                [resource["name"] for resource in refreshed["resources"]],
            )
            # A second read is equally idempotent.
            again = domain.refresh_resources(account["id"])
            self.assertEqual(
                ["gpt-pro"],
                [resource["name"] for resource in again["resources"]],
            )

    def test_auto_grouping_can_create_keys_when_the_account_has_none(self) -> None:
        """A checked switch must align to the station's groups, not to no keys.

        A no_api_keys read raises from the key-list leg, and the exception path
        used to put the *previous* groups back and discard the group catalog the
        same read had just fetched.  With no keys and no groups, alignment
        returned early; the switch looked on while the station's groups never
        received their one key each.
        """

        with tempfile.TemporaryDirectory() as directory:
            fake = FakeRelayHTTPClient(
                {
                    "/api/user/models": {"data": ["gpt-test"]},
                    "/api/token/?p=1&size=100": {"data": {"items": []}},
                    "/api/user/self/groups": {
                        "data": {"gpt-pro": {"ratio": 1.0}, "claude-kiro": {"ratio": 2.0}}
                    },
                }
            )
            domain = RelayAccountsDomain(directory, http_client=fake)
            account = domain.dispatch(
                "account.add",
                {"type": "newapi", "label": "EMPTY", "origin": "https://relay.example.test"},
            )["accounts"][0]
            domain.accept_login_result(account["id"], username="person", access_token="replace-token")

            refreshed = domain.refresh_resources(account["id"])
            self.assertEqual("no_api_keys", refreshed["resource_error"])
            self.assertEqual([], refreshed["resources"])
            self.assertEqual({"gpt-pro", "claude-kiro"}, {group["id"] for group in refreshed["groups"]})

            aligned = domain.set_auto_grouping(account["id"], True)
            self.assertTrue(aligned["auto_grouping"])
            self.assertEqual(
                {"gpt-pro", "claude-kiro"},
                {resource["group_id"] for resource in aligned["resources"]},
            )
            self.assertEqual(
                {"gpt-pro", "claude-kiro"},
                {resource["name"] for resource in aligned["resources"]},
            )
            self.assertEqual(
                2,
                sum(1 for operation in domain._pending_operations if operation["kind"] == "api_key_create"),
            )

    def test_an_apply_time_read_still_reports_the_station_itself(self) -> None:
        """The read that decides "did my write land?" keeps the station's answer.

        ``reconcile_apply`` compares what the station reports against a staged
        change to decide whether to retire that operation or hand it back for
        another attempt.  A read that painted the staged change onto its own
        answer would make an operation whose write never reached the station look
        applied and silently drop it, so the Apply-time read stays the station's
        own report.
        """

        with tempfile.TemporaryDirectory() as directory:
            fake = FakeRelayHTTPClient(
                {
                    "/api/user/models": {"data": ["gpt-test"]},
                    "/api/token/?p=1&size=100": {
                        "data": {
                            "items": [
                                {"id": 1, "name": "fast", "status": 1, "key": "sk-1", "group": "gpt-pro"},
                            ]
                        }
                    },
                    "/api/user/self": {"data": {"quota": 500_000}},
                    "/api/status": {"data": {"quota_per_unit": 500_000}},
                    "/api/user/self/groups": {"data": {"gpt-pro": {"ratio": 1.0}}},
                }
            )
            domain = RelayAccountsDomain(directory, http_client=fake)
            account = domain.dispatch(
                "account.add",
                {"type": "newapi", "label": "NIMBUS", "origin": "https://relay.example.test"},
            )["accounts"][0]
            domain.accept_login_result(account["id"], username="person", access_token="replace-token")
            domain.refresh_resources(account["id"])
            domain.set_auto_grouping(account["id"], True)

            apply_read = domain.refresh_resources(account["id"], _for_apply=True)
            # The station still names the key ``fast``: the staged rename has not
            # been written, and this read is what proves it.
            self.assertIn("fast", [resource["name"] for resource in apply_read["resources"]])

    def test_a_slim_fork_token_can_still_be_renamed_and_regrouped(self) -> None:
        """A fork that omits token fields must not block the edit it was asked for.

        A New API PUT binds the body into a fresh struct and writes every field
        back, so a field the station did not report is its own zero value rather
        than "leave this alone".  Requiring every field to be present made an
        older or slimmer fork refuse the whole edit, and 自动分组 could then
        never rename or regroup its keys — the switch appeared to do nothing.
        """

        domain = RelayAccountsDomain
        # A fork that serializes only the fields its own UI edits.
        thin = {"id": 1, "name": "fast", "group": "gpt-pro-full", "status": 1}
        payload = domain._newapi_update_payload(thin, {"name": "gpt-pro-full", "group": "gpt-pro-full"})
        self.assertEqual("gpt-pro-full", payload["name"])
        self.assertEqual("gpt-pro-full", payload["group"])
        # The fields it never reported carry their documented binding default,
        # never an invented value.
        self.assertEqual(-1, payload["expired_time"])
        self.assertEqual(0, payload["remain_quota"])
        self.assertFalse(payload["unlimited_quota"])
        self.assertFalse(payload["model_limits_enabled"])
        self.assertEqual("", payload["model_limits"])
        self.assertEqual("", payload["allow_ips"])
        self.assertFalse(payload["cross_group_retry"])

        # A station that states a field with the wrong shape is a broken answer
        # and is still refused: only a genuinely absent field falls back.
        broken = dict(thin, expired_time="soon")
        with self.assertRaises(RelayAccountsError):
            domain._newapi_update_payload(broken, {"name": "x"})
        # ``allow_ips`` is nullable in New API; null means the same as absent.
        for allow_ips in (None, "", "1.2.3.4"):
            nullish = dict(thin, allow_ips=allow_ips)
            self.assertEqual(
                "" if not isinstance(allow_ips, str) else allow_ips,
                domain._newapi_update_payload(nullish, {})["allow_ips"],
            )

    def test_a_provider_slot_reports_the_stations_name_not_the_staged_rename(self) -> None:
        """A staged rename is not a fact about the station's key.

        自动分组 stages one rename per group and the sheet previews it, so the
        account's own row carries the new name until Apply.  A refresh folds
        that preview back over the station's answer, and the provider slot's
        name is resolved from the row it is handed — so a rename the station
        never accepted was written onto the provider slot as though it had, and
        the key then read under a name the station does not serve.  The
        credential's name is the station's, always; the preview belongs to the
        row the sheet draws, and the staged change belongs to the command that
        writes it.
        """

        client = FakeRelayHTTPClient(
            {
                "/api/v1/user/profile": {"data": {"balance": 4.5}},
                "/api/v1/keys?page=1&page_size=100": {
                    "data": {
                        "items": [
                            {
                                "id": "key-one",
                                "name": "pro",
                                "status": "active",
                                "key": "replace-key-one",
                                "group_id": 2,
                                "group": {"name": "Claude Max"},
                            }
                        ]
                    }
                },
                "/api/v1/groups/available": {
                    "data": [{"id": 2, "name": "Claude Max", "rate_multiplier": 1.05}]
                },
                "/api/v1/groups/rates": {"data": {}},
                "/api/v1/channels/available": {
                    "data": [{"platforms": [{"groups": [{"id": 2}], "supported_models": ["claude-sonnet"]}]}]
                },
            }
        )
        with tempfile.TemporaryDirectory() as directory:
            domain = RelayAccountsDomain(directory, http_client=client)
            account = domain.dispatch(
                "account.add",
                {"type": "sub2api", "label": "Relay", "origin": "https://relay.example.test"},
            )["accounts"][0]
            domain.accept_login_result(account["id"], username="account-a@example.test", cookie="session=fixture")
            domain.refresh_resources(account["id"])

            domain.update_api_key(account["id"], "sub2api-key-one", "Claude Max (禁蒸馏)")
            # The preview the sheet draws carries the staged name...
            self.assertEqual(
                "Claude Max (禁蒸馏)",
                domain.snapshot()["accounts"][0]["resources"][0]["name"],
            )
            # ...and the source reads the station's own name, never the preview
            # a staged rename paints over the row.  A provider slot is named
            # after the key it binds, so a slot resolved from the preview would
            # carry a rename the station has not accepted, and the pane would
            # read a dangling key while the routes bound to that slot kept
            # working.
            staged = domain._relay_source(domain._accounts[0], domain._accounts[0]["resources"][0])
            self.assertEqual("pro", staged["name"])
            self.assertEqual("pro", staged["api_key_name"])

            # A read folds the preview back over the station's answer, and the
            # station's own name is still the one it stated — the fold paints
            # the row, never the fact.
            domain.refresh_resources(account["id"])
            refreshed = domain._accounts[0]["resources"][0]
            self.assertEqual("Claude Max (禁蒸馏)", refreshed["name"])
            self.assertEqual("pro", domain._relay_source(domain._accounts[0], refreshed)["name"])

            # Once the station itself serves the new name, that name is the
            # fact, and the slot follows it.
            client.responses["/api/v1/keys?page=1&page_size=100"] = {
                "data": {
                    "items": [
                        {
                            "id": "key-one",
                            "name": "Claude Max (禁蒸馏)",
                            "status": "active",
                            "key": "replace-key-one",
                            "group_id": 2,
                            "group": {"name": "Claude Max"},
                        }
                    ]
                }
            }
            domain.refresh_resources(account["id"])
            accepted = domain._relay_source(
                domain._accounts[0], domain._accounts[0]["resources"][0]
            )
            self.assertEqual("Claude Max (禁蒸馏)", accepted["name"])

    def test_a_remembered_account_id_survives_a_restart_and_a_session_check(self) -> None:
        """The id is durable session material, and it is what the probe sends.

        A Core restart holds no process-local session, so a remembered account
        verifies itself from storage.  That verification read is an ordinary
        authenticated read on a fork that requires the header, and without the
        stored id it would report a healthy session as signed out.
        """

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fake = FakeRelayHTTPClient(
                {
                    "/api/user/models": {"data": ["gpt-test"]},
                    "/api/token/?p=1&size=100": {
                        "data": {"items": [{"id": 1, "name": "default", "status": 1, "key": "masked"}]}
                    },
                    "/api/user/self": {"data": {"quota": 500_000}},
                    "/api/status": {"data": {"quota_per_unit": 500_000}},
                }
            )
            domain = RelayAccountsDomain(root, http_client=fake)
            account_id = domain.dispatch(
                "account.add",
                {"type": "newapi", "label": "New API", "origin": "https://relay.example.test"},
            )["accounts"][0]["id"]
            domain.accept_login_result(
                account_id,
                username="person",
                cookie="session=replace-cookie",
                user_id="2411",
                remember_password=True,
            )
            domain.commit_apply()
            self.assertEqual(
                "2411",
                json.loads(Path(domain.storage_path).read_text(encoding="utf-8"))["accounts"][0]["user_id"],
            )

            reloaded = RelayAccountsDomain(root, http_client=fake)
            fake.requests.clear()
            restored = reloaded.restore_saved_session(account_id)

            self.assertEqual("signed_in", restored["login_status"])
            self.assertEqual(
                ["2411"],
                [
                    headers["New-Api-User"]
                    for _, path, headers in fake.requests
                    if path == "/api/user/self"
                ],
            )



class RelaySessionLeaseTests(unittest.TestCase):
    """The dashboard link reads the session through the one-time native lease.

    A dashboard window is a browser of its own, so the session that makes it a
    dashboard rather than a second sign-in page has to come from Core.  These
    pin the two facts the host depends on: the lease answers the fields the
    console reads, and an account Core holds no login for answers nothing (so
    the window opens at the station's own address instead of failing).
    """

    def test_the_session_lease_states_the_fields_a_console_keeps(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            domain = RelayAccountsDomain(Path(directory), http_client=_NoRelayHTTP())
            domain.dispatch(
                "account.add",
                {"type": "sub2api", "label": "Relay", "origin": "https://relay.example.test"},
            )
            account_id = domain.snapshot()["accounts"][0]["id"]
            domain.accept_login_result(
                account_id,
                username="account-a@example.test",
                access_token="replace-access-token",
                refresh_token="replace-refresh-token",
                user_id="272",
                remember_password=True,
                preserve_resources=True,
            )

            payload = json.loads(domain.trusted_secret_value("session", account_id))

            self.assertEqual(
                {"origin", "type", "username", "user_id", "access_token", "refresh_token", "expires_at"},
                set(payload),
            )
            self.assertEqual("https://relay.example.test", payload["origin"])
            self.assertEqual("sub2api", payload["type"])
            self.assertEqual("account-a@example.test", payload["username"])
            self.assertEqual("272", payload["user_id"])
            self.assertEqual("replace-access-token", payload["access_token"])
            self.assertEqual("replace-refresh-token", payload["refresh_token"])
            # A sub2api console refuses a token it cannot date, so the lease
            # states a future expiry; the console's own refresh extends it.
            self.assertGreater(int(payload["expires_at"]), 1_700_000_000_000)

    def test_an_account_with_no_session_states_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            domain = RelayAccountsDomain(Path(directory), http_client=_NoRelayHTTP())
            domain.dispatch(
                "account.add",
                {"type": "sub2api", "label": "Relay", "origin": "https://relay.example.test"},
            )
            account_id = domain.snapshot()["accounts"][0]["id"]

            with self.assertRaisesRegex(RelayAccountsError, "unavailable"):
                domain.trusted_secret_value("session", account_id)


class _NoRelayHTTP:
    """A station that is never contacted: this lease is local data only."""

    def json(self, *arguments: object, **keywords: object) -> object:
        raise AssertionError("the session lease must not read the station")


class RelayTransportTrustTests(unittest.TestCase):
    def test_the_relay_client_verifies_against_the_current_bundle(self) -> None:
        """A station's certificate is verified against today's roots, not the OS's.

        ``ssl.create_default_context()`` with no argument trusts the bundle the
        interpreter was compiled against.  On macOS that is LibreSSL's
        ``/etc/ssl/cert.pem``, which predates the roots several stations now
        chain to: measured live (2026-11-18), ``https://flux-code.cc`` -- a
        Cloudflare site over ``SSL.com TLS ECC Root CA 2022`` -- verifies in
        ``curl`` and in ``openssl s_client`` and failed here with "unable to get
        local issuer certificate".  The relay client reports that as an
        unreachable station, so for such a station the saved-session probe, the
        remembered-password sign-in, the key list and the model listing all
        failed at once, with no error a person could act on.
        """

        with mock.patch.object(ssl, "create_default_context", wraps=ssl.create_default_context) as spy:
            context = trust_context()
        self.assertEqual(ssl.CERT_REQUIRED, context.verify_mode)
        self.assertTrue(spy.called)
        cafile = spy.call_args.kwargs.get("cafile")
        self.assertGreater(context.cert_store_stats()["x509_ca"], 50)
        # certifi is the current Mozilla store and is what the shipped runtime
        # carries; a machine without it keeps the interpreter's own bundle.
        try:
            import certifi
        except Exception:
            return
        self.assertEqual(certifi.where(), cafile)

    def test_the_credential_bearing_opener_trusts_the_same_store(self) -> None:
        """获取模型 and the probes read through this opener, not the relay client.

        An opener built without an ``HTTPSHandler`` falls back to urllib's own
        default context -- the interpreter's stale bundle -- so a model listing
        against a station whose chain roots in a newer CA failed while the
        relay client (which states its context) reached the same site. That is
        how 获取模型 answered "The provider model endpoint is unavailable" for a
        key the station answered in ``curl``.
        """

        opener = isolated_http_opener()
        contexts = [
            handler._context
            for handler in opener.handlers
            if handler.__class__.__name__ == "HTTPSHandler"
        ]
        self.assertEqual(1, len(contexts))
        self.assertEqual(ssl.CERT_REQUIRED, contexts[0].verify_mode)
        self.assertGreaterEqual(
            contexts[0].cert_store_stats()["x509_ca"],
            trust_context().cert_store_stats()["x509_ca"],
        )

    def test_a_pinned_bundle_still_wins(self) -> None:
        # An installation that pins its own roots through SSL_CERT_FILE keeps
        # them: the app must not quietly override a trust store the machine
        # configured.
        pinned = "/tmp/young-router-pinned-ca.pem"
        with mock.patch.dict("os.environ", {"SSL_CERT_FILE": pinned}):
            with mock.patch.object(ssl, "create_default_context") as spy:
                spy.return_value = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
                trust_context()
        self.assertEqual(pinned, spy.call_args.kwargs.get("cafile"))


if __name__ == "__main__":
    unittest.main()
