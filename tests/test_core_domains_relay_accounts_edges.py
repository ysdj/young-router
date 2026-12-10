from __future__ import annotations

import io
import json
import tempfile
import unittest
import urllib.error
from typing import get_args, get_type_hints

from young_router.core.domains.relay_accounts import (
    RelayAccountsDomain,
    RelayAccountsError,
    RelayHTTPClient,
    RelayLoginIdentityError,
    RelayPasswordRejectedError,
)


class EmptySub2APIClient:
    def json(self, origin: str, path: str, *, headers: dict[str, str]) -> object:
        del origin, headers
        if path == "/api/v1/user/profile":
            return {"data": {"balance": 1.0}}
        if path.startswith("/api/v1/keys"):
            return {"data": {"items": []}}
        if path == "/api/v1/groups/available":
            return {"data": []}
        if path == "/api/v1/groups/rates":
            return {"data": {}}
        if path == "/api/v1/channels/available":
            return {"data": []}
        raise AssertionError(f"unexpected relay path: {path}")


class ValidSessionClient:
    def json(self, origin: str, path: str, *, headers: dict[str, str]) -> object:
        del origin, headers
        if path == "/api/user/self":
            return {"success": True, "data": {"id": 7, "username": "person"}}
        raise AssertionError(f"unexpected relay path: {path}")


class _StoredCatalogClient:
    def __init__(self) -> None:
        self.model_reads: list[str] = []

    def json(self, origin: str, path: str, *, headers: dict[str, str]) -> object:
        del origin
        if path.startswith("/api/v1/keys"):
            return {
                "code": 0,
                "data": {
                    "items": [
                        {"id": 4, "name": "Plus", "status": "active", "key": "sk-replace-plus", "group_id": 70}
                    ]
                },
            }
        if path == "/api/v1/channels/available":
            return {
                "code": 0,
                "data": [
                    {
                        "name": "plus",
                        "platforms": [
                            {
                                "platform": "openai",
                                "groups": [{"id": 21, "name": "Plus"}],
                                "supported_models": [{"name": "page-model"}],
                            }
                        ],
                    }
                ],
            }
        if path == "/v1/models":
            self.model_reads.append(headers.get("Authorization", ""))
            return {"object": "list", "data": [{"id": "own-model"}]}
        raise AssertionError(f"unexpected relay path: {path}")


class RelayAccountEdgeTests(unittest.TestCase):
    def test_a_zero_key_answer_keeps_a_staged_create_preview(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            domain = RelayAccountsDomain(directory, http_client=EmptySub2APIClient())
            account = domain.dispatch(
                "account.add",
                {"type": "sub2api", "label": "Relay", "origin": "https://relay.example.test"},
            )["accounts"][0]
            domain.accept_login_result(account["id"], username="person", cookie="session=fixture")
            domain.create_api_key(account["id"], "Draft")

            refreshed = domain.refresh_resources(account["id"])

            self.assertEqual("no_api_keys", refreshed["resource_error"])
            self.assertEqual(["Draft"], [resource["name"] for resource in refreshed["resources"]])

    def test_restoring_without_a_password_keeps_a_session_only_login(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            domain = RelayAccountsDomain(directory, http_client=ValidSessionClient())
            account = domain.dispatch(
                "account.add",
                {"type": "newapi", "label": "Relay", "origin": "https://relay.example.test"},
            )["accounts"][0]
            domain.accept_login_result(
                account["id"],
                username="person",
                cookie="session=fixture",
                remember_password=False,
            )

            restored = domain.restore_saved_password(account["id"])

            self.assertEqual("signed_in", restored["login_status"])
            self.assertTrue(domain.secret_present("session", account["id"]))

    def test_remembered_session_is_present_after_a_restart(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            domain = RelayAccountsDomain(directory)
            account = domain.dispatch(
                "account.add",
                {"type": "newapi", "label": "Relay", "origin": "https://relay.example.test"},
            )["accounts"][0]
            domain.accept_login_result(
                account["id"],
                username="person",
                cookie="session=fixture",
                password="secret",
                remember_password=True,
            )
            domain.apply()

            restored = RelayAccountsDomain(directory)

            self.assertTrue(restored.secret_present("session", account["id"]))

    def test_create_metadata_skips_values_the_key_already_has(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            calls = []

            class Client:
                def put(self, *args: object, **kwargs: object) -> object:
                    calls.append((args, kwargs))
                    return {"success": True}

            domain = RelayAccountsDomain(directory, http_client=Client())
            account = {
                "id": "account-1",
                "type": "sub2api",
                "origin": "https://relay.example.test",
                "session": {"cookie": "session=fixture"},
                "resources": [{"id": "sub2api-4", "name": "Key", "group_id": "3", "enabled": False}],
            }
            operation = {"resource_id": "sub2api-4", "changes": {"group_id": "3", "enabled": False}}

            self.assertFalse(domain._apply_create_metadata(account, operation))
            self.assertEqual([], calls)

    def test_moving_the_last_account_tombstones_the_empty_station(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            domain = RelayAccountsDomain(directory)
            first = domain.dispatch(
                "account.add",
                {"type": "newapi", "label": "One", "origin": "https://one.example.test"},
            )["accounts"][0]
            second = domain.dispatch(
                "account.add",
                {"type": "newapi", "label": "Two", "origin": "https://two.example.test"},
            )["accounts"][1]
            old_station_id = first["station_id"]

            domain.dispatch("account.update", {"id": first["id"], "station_id": second["station_id"]})

            removed = domain.transaction_checkpoint()["removed_stations"]
            self.assertIn(old_station_id, [row["id"] for row in removed])

    def test_merging_a_station_tombstones_the_absorbed_one(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            domain = RelayAccountsDomain(directory)
            first = domain.dispatch(
                "account.add",
                {"type": "newapi", "label": "One", "origin": "https://one.example.test"},
            )["accounts"][0]
            domain.dispatch(
                "account.add",
                {"type": "newapi", "label": "Two", "origin": "https://two.example.test"},
            )
            absorbed_id = first["station_id"]

            domain.dispatch(
                "station.update",
                {"id": absorbed_id, "name": "Merged", "origin": "https://two.example.test"},
            )

            removed = domain.transaction_checkpoint()["removed_stations"]
            self.assertIn(absorbed_id, [row["id"] for row in removed])

    def test_decode_storage_annotation_names_all_six_results(self) -> None:
        hints = get_type_hints(RelayAccountsDomain._decode_storage)
        self.assertEqual(6, len(get_args(hints["return"])))

    def test_an_apply_read_re_reads_a_key_with_a_stored_catalog(self) -> None:
        client = _StoredCatalogClient()
        with tempfile.TemporaryDirectory() as directory:
            domain = RelayAccountsDomain(directory, http_client=client)
            account = {
                "id": "account-1",
                "type": "sub2api",
                "origin": "https://relay.example.test",
                "session": {"cookie": "session=fixture"},
                "resources": [
                    {"id": "sub2api-4", "name": "Plus", "enabled": True, "models": ["own-model"]}
                ],
            }

            resources = domain._sub2api_resources(account, for_apply=True)

        self.assertEqual(["own-model"], resources[0]["models"])
        self.assertEqual(["Bearer sk-replace-plus"], client.model_reads)


class _SetCookieHeaders:
    def __init__(self, values: list[str]) -> None:
        self._values = values

    def get_all(self, _name: str) -> list[str]:
        return self._values


class _LoginResponse:
    status = 200

    def __init__(self, set_cookie: list[str]) -> None:
        self.headers = _SetCookieHeaders(set_cookie)

    def getcode(self) -> int:
        return self.status

    def read(self, _limit: int) -> bytes:
        return b'{"data": {"user": {"email": "person@example.test"}}}'

    def __enter__(self) -> "_LoginResponse":
        return self

    def __exit__(self, *_args: object) -> None:
        return None


class _LoginOpener:
    def __init__(self, set_cookie: list[str]) -> None:
        self._set_cookie = set_cookie

    def open(self, _request: object, timeout: float | None = None) -> _LoginResponse:
        del timeout
        return _LoginResponse(self._set_cookie)


class _RecordingOpener:
    """An opener that answers with one canned HTTP error, and keeps the body."""

    def __init__(self, status: int, body: bytes) -> None:
        self._status = status
        self._body = body
        self.requests: list[object] = []

    def open(self, request: object, timeout: float | None = None) -> object:
        del timeout
        self.requests.append(request)
        raise urllib.error.HTTPError(
            "https://relay.example.test", self._status, "refused", _SetCookieHeaders([]), io.BytesIO(self._body)
        )


class RelayLoginIdentityTests(unittest.TestCase):
    """sub2api signs in by email, and says so when it is given a name.

    Measured on ai.api-server.cc (2026-12-10): `{"email":"riveryang6"}` answers
    400 "Key: 'LoginRequest.Email' Error:Field validation for 'Email' failed on
    the 'email' tag", while the same person's address signs in.  Reporting that
    as "the username or password is invalid" sent the user to retype a password
    the station had never read, so the refusal is its own type and the form says
    what the station will accept.
    """

    _REFUSAL = (
        b'{"code":400,"message":"Invalid request: Key: \'LoginRequest.Email\' Error:'
        b'Field validation for \'Email\' failed on the \'email\' tag"}'
    )

    def test_a_bare_account_name_is_reported_as_needing_an_address(self) -> None:
        opener = _RecordingOpener(400, self._REFUSAL)
        with self.assertRaises(RelayLoginIdentityError):
            RelayHTTPClient(opener=opener).password_login(
                "https://relay.example.test", "sub2api", "riveryang6", "replace-password"
            )

    def test_the_identity_refusal_is_not_a_credential_verdict(self) -> None:
        # The distinction is what the caller acts on: a rejected password backs
        # off, while this is answered by typing an address.
        opener = _RecordingOpener(400, self._REFUSAL)
        with self.assertRaises(RelayLoginIdentityError) as caught:
            RelayHTTPClient(opener=opener).password_login(
                "https://relay.example.test", "sub2api", "riveryang6", "replace-password"
            )
        self.assertNotIsInstance(caught.exception, RelayPasswordRejectedError)

    def test_an_address_is_sent_as_the_email_field(self) -> None:
        opener = _RecordingOpener(400, b'{"code":"something-else","message":"no"}')
        with self.assertRaises(RelayAccountsError):
            RelayHTTPClient(opener=opener).password_login(
                "https://relay.example.test", "sub2api", "person@example.test", "replace-password"
            )
        body = json.loads(opener.requests[0].data.decode("utf-8"))
        self.assertEqual({"email": "person@example.test", "password": "replace-password"}, body)

    def test_a_plain_wrong_password_is_still_a_credential_verdict(self) -> None:
        # The email rule must not swallow the ordinary refusal: 401 with no
        # field sentence is about the credential and keeps backing off.
        opener = _RecordingOpener(401, b'{"code":"AUTH_INVALID_CREDENTIALS","message":"invalid"}')
        with self.assertRaises(RelayPasswordRejectedError):
            RelayHTTPClient(opener=opener).password_login(
                "https://relay.example.test", "sub2api", "person@example.test", "wrong-password"
            )


class RelayLoginCookieTests(unittest.TestCase):
    def test_a_header_the_cookie_parser_rejects_keeps_the_parsed_cookies(self) -> None:
        # "$Bogus" is an attribute SimpleCookie.load answers with CookieError.
        opener = _LoginOpener(["session=keep; Path=/", "legacy=1; $Bogus=2"])

        result = RelayHTTPClient(opener=opener).password_login(
            "https://relay.example.test", "newapi", "person@example.test", "replace-password"
        )

        self.assertEqual("session=keep", result["cookie"])
