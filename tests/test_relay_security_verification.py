from unittest import mock
import copy
import io
import json
import time
from pathlib import Path

import pytest

from young_router.core.domains import relay_accounts as relay


def test_eva_uses_its_api_host_for_models_and_preserves_the_browser_origin(tmp_path):
    http = mock.Mock()
    http.rate_limit_remaining.return_value = 0
    http.json.return_value = {"data": [{"id": "fixture-model"}]}
    domain = relay.RelayAccountsDomain(tmp_path, http_client=http)
    account_id = domain.dispatch("account.add", {"type": "newapi", "origin": "https://www.eveapis.com", "label": "Fixture"})["accounts"][0]["id"]
    account = domain._accounts[0]
    assert domain._gateway_catalog(account, "fixture-key") == ["fixture-model"]
    assert http.json.call_args.args == ("https://api.eveapis.com", "/v1/models")
    assert account["origin"] == "https://www.eveapis.com"
    assert domain.provider_station_source({"station_id": account["station_id"]})["api_base"] == "https://api.eveapis.com"
    assert relay._relay_api_base("https://www.eveapis.com/v1") == "https://api.eveapis.com/v1"
    assert relay._relay_api_base("https://relay.example.test/v1") == "https://relay.example.test/v1"


def test_key_cache_failure_keeps_temporary_password_until_a_successful_retry(tmp_path):
    domain = relay.RelayAccountsDomain(tmp_path)
    account_id = domain.dispatch("account.add", {"type": "newapi", "origin": "https://relay.example.test", "label": "Fixture"})["accounts"][0]["id"]
    domain.accept_login_result(account_id, username="fixture", cookie="session=fixture", remember_password=False)
    domain.apply()
    domain.capture_password(account_id, "fixture-temporary-password")
    with mock.patch.object(domain, "cache_login_key_values", side_effect=relay.RelayAccountsError("cache failed")):
        with pytest.raises(relay.RelayAccountsError):
            domain.settle_captured_password(account_id, keep=False)
    assert domain._captured_passwords[account_id] == "fixture-temporary-password"
    assert "fixture-temporary-password" not in domain.storage_path.read_text()
    assert "fixture-temporary-password" not in json.dumps(domain.snapshot())
    with mock.patch.object(domain, "cache_login_key_values"):
        public = domain.settle_captured_password(account_id, keep=False)
    assert account_id not in domain._captured_passwords
    assert public["password_saved"] is False


def test_login_cache_reads_every_unprotected_key_in_sequence(tmp_path):
    http = mock.Mock()
    http.rate_limit_remaining.return_value = 0
    http.json.return_value = {"data": {"items": [{"id": i, "name": f"Key {i}", "key": "***", "status": 1} for i in (7, 8)]}}
    http.post.side_effect = [{"data": {"key": "fixture-7"}}, {"data": {"key": "fixture-8"}}]
    domain = relay.RelayAccountsDomain(tmp_path, http_client=http)
    account_id = domain.dispatch("account.add", {"type": "newapi", "origin": "https://relay.example.test", "label": "Fixture"})["accounts"][0]["id"]
    domain.accept_login_result(account_id, username="fixture", cookie="session=fixture", remember_password=False)
    domain.apply()
    domain.cache_login_key_values(account_id, "fixture-temporary-password")
    assert [call.args[1] for call in http.post.call_args_list] == ["/api/token/7/key", "/api/token/8/key"]
    reloaded = relay.RelayAccountsDomain(tmp_path, http_client=http)
    assert reloaded._accounts[0]["resource_keys"] == {"newapi-7": "sk-fixture-7", "newapi-8": "sk-fixture-8"}
    assert "fixture-temporary-password" not in domain.storage_path.read_text()


def test_session_only_login_caches_protected_keys_without_saving_password(tmp_path):
    http = mock.Mock()
    http.rate_limit_remaining.return_value = 0
    def json_reply(origin, path, **kwargs):
        if path.startswith("/api/token/"):
            return {"data": {"items": [{"id": i, "name": f"Key {i}", "key": "***", "status": 1} for i in (7, 8)]}}
        if path.startswith("/api/verify/methods"):
            return {"data": {"scope": "api_key.read_secret", "password_encryption_enabled": False,
                             "methods": [{"method": "password", "available": True}]}}
        raise AssertionError(path)
    http.json.side_effect = json_reply
    http.post.side_effect = [relay.RelayVerificationRequiredError(), {"data": {
        "proof_token": "fixture-proof", "scope": "api_key.read_secret", "method": "password", "expires_at": time.time() + 60,
    }}, {"data": {"keys": {"7": "fixture-7"}}}, {"data": {"keys": {"8": "fixture-8"}}}]
    domain = relay.RelayAccountsDomain(tmp_path, http_client=http)
    account_id = domain.dispatch("account.add", {"type": "newapi", "origin": "https://relay.example.test", "label": "Fixture"})["accounts"][0]["id"]
    domain.accept_login_result(account_id, username="fixture", cookie="session=fixture", remember_password=False)
    domain.apply()
    domain.capture_password(account_id, "fixture-discarded-password")
    public = domain.settle_captured_password(account_id, keep=False)
    assert public["password_saved"] is False
    assert public["remember_password"] is False
    stored = domain.storage_path.read_text()
    assert "fixture-discarded-password" not in stored
    assert "fixture-discarded-password" not in json.dumps(domain.snapshot())
    assert "fixture-7" not in json.dumps(domain.snapshot())
    assert account_id not in domain._captured_passwords
    reloaded = relay.RelayAccountsDomain(tmp_path, http_client=http)
    assert reloaded._accounts[0]["resource_keys"] == {"newapi-7": "sk-fixture-7", "newapi-8": "sk-fixture-8"}
    calls = http.post.call_args_list
    assert calls[1].kwargs["body"]["context"] == {"token_ids": [7, 8]}
    assert calls[2].kwargs["body"] == {"ids": [7]}
    assert calls[3].kwargs["body"] == {"ids": [8]}
    assert len(calls) == 4
    http.password_login.assert_not_called()


def test_selected_key_uses_saved_password_for_scoped_verification(tmp_path):
    http = mock.Mock()
    http.json.return_value = {"data": {
        "scope": "api_key.read_secret", "password_encryption_enabled": False,
        "methods": [{"method": "password", "available": True}],
    }}
    http.post.side_effect = [relay.RelayVerificationRequiredError(), {"data": {
        "proof_token": "fixture-proof", "scope": "api_key.read_secret", "method": "password",
        "expires_at": int(time.time()) + 60,
    }}, {"data": {"keys": {"7": "fixture-key"}}}]
    domain = relay.RelayAccountsDomain(tmp_path, http_client=http)
    account = {"origin": "https://relay.example.test", "remember_password": True,
               "username": "fixture", "password": "fixture-password"}
    assert domain._newapi_key_payload(account, 7, {"Cookie": "fixture-session"}) == {"key": "fixture-key"}
    calls = http.post.call_args_list
    assert [call.args[1] for call in calls] == ["/api/token/7/key", "/api/verify", "/api/token/batch/keys"]
    assert calls[1].kwargs["body"] == {
        "method": "password", "scope": "api_key.read_secret", "context": {"token_ids": [7]},
        "password": "fixture-password",
    }
    assert calls[2].kwargs["headers"]["X-Security-Proof"] == "fixture-proof"
    assert calls[2].kwargs["body"] == {"ids": [7]}
    http.password_login.assert_not_called()


@pytest.mark.parametrize("saved,available,encrypted", [(False, True, False), (True, False, False), (True, True, True)])
def test_unsupported_verification_never_submits_saved_password(tmp_path, saved, available, encrypted):
    http = mock.Mock()
    http.post.side_effect = relay.RelayVerificationRequiredError()
    http.json.return_value = {"data": {"scope": "api_key.read_secret", "password_encryption_enabled": encrypted,
                                     "methods": [{"method": "password", "available": available}]}}
    domain = relay.RelayAccountsDomain(tmp_path, http_client=http)
    with pytest.raises(relay.RelayVerificationRequiredError):
        domain._newapi_key_payload({"origin": "https://relay.example.test", "remember_password": saved,
                                   "username": "fixture", "password": "fixture"}, 7, {})
    assert http.post.call_count == 1
    http.password_login.assert_not_called()


def test_failed_metadata_read_cannot_reconcile_uncertain_creates(tmp_path):
    domain = relay.RelayAccountsDomain(tmp_path)
    domain._pending_operations = [{"kind": "api_key_create", "state": "local_pending", "account_id": "fixture"}]
    with mock.patch.object(domain, "_refresh_resources_for_apply", return_value={"resource_status": "unavailable"}), \
         mock.patch.object(domain, "_operation_account") as account:
        result = domain.reconcile_apply()
    account.assert_not_called()
    assert "reconciles" not in domain._pending_operations[0]
    assert result["issues"][0]["code"] == "refresh_failed"



def test_detection_accepts_status_announcements_larger_than_64_kib():
    response = io.BytesIO(json.dumps({"success": True, "data": {"notice": "x" * 104_000}}).encode())
    response.status = 200
    response.geturl = lambda: "https://relay.example.test/api/status"
    client = relay.RelayHTTPClient(opener=mock.Mock(open=mock.Mock(return_value=response)))
    status, payload = client.probe("https://relay.example.test", "/api/status")
    assert relay._is_newapi_status(status, payload)


def test_detection_preserves_www_request_host_and_never_probes_bare_alias(tmp_path):
    opener = mock.Mock()

    def respond(request, timeout):
        assert request.full_url == "https://www.relay.example.test/api/status"
        response = io.BytesIO(b'{"success":true,"data":{}}')
        response.status = 200
        response.geturl = lambda: request.full_url
        return response

    opener.open.side_effect = respond
    domain = relay.RelayAccountsDomain(tmp_path, http_client=relay.RelayHTTPClient(opener=opener))
    assert domain.detect_type("https://www.relay.example.test/login") == {"detected_type": "newapi", "confidence": "high"}
    assert opener.open.call_count == 1
    assert relay._origin_key("https://www.relay.example.test") != relay._origin_key("https://relay.example.test")
    assert relay._station_origin_key("https://www.relay.example.test") == relay._station_origin_key("https://relay.example.test")


@pytest.mark.parametrize("change", ["observation", "origin", "session", "removal"])
def test_key_read_keeps_observations_and_rejects_replaced_identity(tmp_path, change):
    http = mock.Mock()
    http.rate_limit_remaining.return_value = 0
    domain = relay.RelayAccountsDomain(tmp_path, http_client=http)
    account_id = domain.dispatch("account.add", {"type": "newapi", "label": "Fixture", "origin": "https://relay.example.test"})["accounts"][0]["id"]
    domain.accept_login_result(account_id, username="fixture", cookie="session=fixture")
    account = domain._accounts[0]
    resource = {"id": "newapi-7", "name": "Fixture", "api_base": "https://relay.example.test/v1",
                "enabled": True, "key_hint": "configured", "group_id": "", "group_name": "", "models": []}
    account["resources"] = [resource]

    def read(*args, **kwargs):
        updated = copy.deepcopy(account)
        updated["last_updated_at"] = "2026-12-20T07:30:00Z"
        if change == "origin": updated["origin"] = "https://changed.example.test"
        if change == "session": domain._session_secrets[account_id] = {"cookie": "session=replaced"}
        if change == "removal": updated["resources"] = []
        domain._accounts[0] = updated
        return {"data": {"key": "fixture-key"}}

    http.post.side_effect = read
    if change == "observation":
        assert domain._read_key_once(account, resource) == "sk-fixture-key"
        assert domain._accounts[0]["resource_keys"]["newapi-7"] == "sk-fixture-key"
    else:
        with pytest.raises(relay._RelayReadSuperseded):
            domain._read_key_once(account, resource)
