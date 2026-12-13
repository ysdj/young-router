from concurrent.futures import ThreadPoolExecutor, TimeoutError
from contextlib import contextmanager
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
import time
from urllib.parse import urlsplit
from unittest import mock

import pytest

from young_router.core.domains.relay_accounts import RelayAccountsDomain
from young_router.core.domains.providers_models import ProvidersModelsDomain
from young_router.core.domains.webdav import WebDAVSettingsDomain
from young_router.core.operations import OnlineUsageReader
from young_router.core.persistence import PersistenceError
from young_router.core import relay_maintenance
from young_router.core.scheduled_tasks import RELAY_LOGIN
from young_router.core.service import CoreError, CoreStore
from young_router.webdav import core as webdav_core


@contextmanager
def station(*, probe=(401, {}), refresh=(401, {}), login_status=200, accept_new_token=True, first_login=None, first_refresh=None):
    calls = []

    class Station(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def answer(self, status, payload, *, cookie=""):
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            if cookie:
                self.send_header("Set-Cookie", cookie)
            self.end_headers()
            self.wfile.write(payload if isinstance(payload, bytes) else json.dumps(payload).encode())

        def do_GET(self):
            calls.append(("GET", self.path))
            live = accept_new_token and self.headers.get("Authorization") == "Bearer fixture-live"
            if self.path in {"/api/user/self", "/api/v1/auth/me"}:
                if live:
                    self.answer(200, {"success": True, "data": {"id": 7, "username": "fixture"}})
                else:
                    self.answer(*probe)
            elif self.path == "/api/user/models":
                self.answer(200, {"success": True, "data": []})
            elif self.path.startswith("/api/token/?"):
                if live:
                    self.answer(200, {"success": True, "data": {"items": []}})
                else:
                    self.answer(401, {})
            elif self.path.startswith("/api/v1/usage?"):
                if live:
                    self.answer(200, {"code": 0, "data": {"items": [{"model": "test-model"}]}})
                else:
                    self.answer(*probe)
            else:
                self.answer(404, {})

        def do_POST(self):
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            calls.append(("POST", self.path))
            if self.path == "/api/user/auth/refresh":
                if first_refresh and calls.count(("POST", self.path)) == 1:
                    first_refresh()
                if self.headers.get("Authorization") or "new_api_refresh=fixture-old" not in self.headers.get("Cookie", ""):
                    self.answer(400, {})
                else:
                    self.answer(*refresh, cookie="new_api_refresh=fixture-rotated; HttpOnly; Path=/" if refresh[0] == 200 else "")
            elif self.path == "/api/v1/auth/refresh":
                if json.loads(body) != {"refresh_token": "fixture-refresh"} or self.headers.get("X-User-UI-Request") != "1":
                    self.answer(400, {})
                else:
                    self.answer(*refresh)
            elif self.path in {"/api/user/login", "/api/v1/auth/login"}:
                if first_login and calls.count(("POST", "/api/user/login")) == 1:
                    first_login()
                status = login_status() if callable(login_status) else login_status
                if status == 409:
                    self.answer(409, {"code": "AUTH_SESSION_LIMIT", "success": False})
                else:
                    self.answer(200, {"success": True, "data": {"username": "fixture", "id": 7, "access_token": "fixture-live"}})
            else:
                self.answer(404, {})

    with ThreadingHTTPServer(("127.0.0.1", 0), Station) as http:
        worker = threading.Thread(target=http.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        worker.start()
        try:
            yield f"http://127.0.0.1:{http.server_port}", calls
        finally:
            http.shutdown()
            worker.join()


def saved_account(root, origin, *, account_type="newapi", cookie="session=fixture-old", refresh_token=""):
    relay = RelayAccountsDomain(root)
    core = CoreStore(domains=[relay])
    account = {"account_id": "fixture-account", "account_type": account_type, "label": "Relay", "origin": origin}
    core.accept_relay_login(
        **account, username="fixture", cookie=cookie, access_token="fixture-old",
        refresh_token=refresh_token, password="fixture-password", remember_password=True, user_id="7", pending_account=True,
    )
    relay._session_recheck_seconds = lambda: 0
    return core, relay, account


@contextmanager
def dav_server(*, lock_status=200, phantom_lock=False, bare_lock_token=False, before_lock=None, reject_claim=None, claim_write_pending=False, bundle_readable=None, conditional_writes=True, move_writes=True, old_artifacts=None):
    files = {}
    tokens = {}
    etags = {}
    modified = {}
    etag_counter = [0]
    guard = threading.Lock()
    calls = []
    for name, data in (old_artifacts or {}).items():
        files[f"/dav/{name}"] = data
        modified[f"/dav/{name}"] = time.time() - 3 * 60 * 60

    def next_etag():
        etag_counter[0] += 1
        return f'"fixture-{etag_counter[0]}"'

    class DAV(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def answer(self, status, data=b"", **headers):
            calls.append((self.command, self.path, status))
            self.send_response(status)
            for key, value in headers.items():
                self.send_header(key, value)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)

        def do_LOCK(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            if before_lock:
                before_lock()
            with guard:
                if lock_status != 200:
                    self.answer(lock_status)
                elif phantom_lock:
                    # Some sync servers return a token without excluding any other writer.
                    # They still create the locked resource, which is what the
                    # claim path has to clean up after it takes over.
                    files.setdefault(self.path, b"")
                    token = f"opaquelocktoken:fixture-{len(calls)}"
                    self.answer(200, **{"Lock-Token": token if bare_lock_token else f"<{token}>"})
                elif self.path in tokens:
                    self.answer(423)
                else:
                    token = f"<opaquelocktoken:fixture-{len(calls)}>"
                    tokens[self.path] = token
                    files.setdefault(self.path, b"")
                    self.answer(200, **{"Lock-Token": token})

        def do_UNLOCK(self):
            with guard:
                if not phantom_lock:
                    assert tokens.pop(self.path) == self.headers["Lock-Token"]
                self.answer(204)

        def do_PUT(self):
            data = self.rfile.read(int(self.headers["Content-Length"]))
            with guard:
                token = tokens.get(self.path)
                if "If-None-Match" in self.headers:
                    if conditional_writes and (self.headers["If-None-Match"] != "*" or self.path in files):
                        self.answer(412)
                    else:
                        files[self.path] = data
                        modified[self.path] = time.time()
                        etags[self.path] = next_etag()
                        self.answer(201, **{"ETag": etags[self.path]})
                elif "If-Match" in self.headers:
                    if conditional_writes and (self.path not in files or self.headers["If-Match"] != etags.get(self.path)):
                        self.answer(412)
                    elif claim_write_pending and self.path.endswith(".claim.json"):
                        self.answer(202)
                    else:
                        files[self.path] = data
                        modified[self.path] = time.time()
                        etags[self.path] = next_etag()
                        self.answer(204, **{"ETag": etags[self.path]})
                elif token and claim_write_pending:
                    self.answer(202)
                elif not phantom_lock and len(self.path.rsplit(".young-router-login-", 1)[-1].removesuffix(".json")) == 64 and ".young-router-login-" in self.path and (
                    not token or self.headers.get("If") != f"({token})" or (reject_claim and reject_claim())
                ):
                    self.answer(412)
                else:
                    files[self.path] = data
                    modified[self.path] = time.time()
                    self.answer(201)

        def do_MOVE(self):
            if not move_writes:
                self.answer(405)
                return
            destination_parts = urlsplit(self.headers["Destination"])
            destination = destination_parts.path + (f"?{destination_parts.query}" if destination_parts.query else "")
            with guard:
                if self.headers.get("Overwrite") == "F" and destination in files:
                    self.answer(409)
                elif self.path not in files:
                    self.answer(404)
                else:
                    existed = destination in files
                    files[destination] = files.pop(self.path)
                    modified[destination] = modified.pop(self.path, time.time())
                    etags.pop(self.path, None)
                    etags[destination] = next_etag()
                    self.answer(204 if existed else 201)

        def do_GET(self):
            with guard:
                if bundle_readable and self.path.endswith("/" + webdav_core.DEFAULT_REMOTE_NAME) and not bundle_readable():
                    self.answer(403)
                elif self.path in files:
                    headers = {"ETag": etags[self.path]} if self.path in etags else {}
                    self.answer(200, files[self.path], **headers)
                else:
                    self.answer(404)

        do_HEAD = do_GET

        def do_PROPFIND(self):
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            with guard:
                prefix = urlsplit(self.path).path.rstrip("/") + "/"
                rows = []
                for path in files:
                    if not path.startswith(prefix):
                        continue
                    stamp = modified.get(path, time.time())
                    rows.append(
                        "<d:response><d:href>" + path + "</d:href><d:propstat><d:prop>"
                        "<d:getlastmodified>" + formatdate(stamp, usegmt=True) + "</d:getlastmodified>"
                        "<d:resourcetype/></d:prop><d:status>HTTP/1.1 200 OK</d:status>"
                        "</d:propstat></d:response>"
                    )
                body = (
                    '<?xml version="1.0" encoding="utf-8"?>'
                    '<d:multistatus xmlns:d="DAV:">' + "".join(rows) + "</d:multistatus>"
                ).encode()
                self.answer(207, body, **{"Content-Type": "application/xml; charset=utf-8"})

        def do_DELETE(self):
            with guard:
                if "If-Match" in self.headers and self.headers["If-Match"] != etags.get(self.path):
                    self.answer(412)
                else:
                    files.pop(self.path, None)
                    etags.pop(self.path, None)
                    self.answer(204)

        def do_MKCOL(self):
            self.answer(405)

    with ThreadingHTTPServer(("127.0.0.1", 0), DAV) as http:
        worker = threading.Thread(target=http.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        worker.start()
        try:
            yield f"http://127.0.0.1:{http.server_port}/dav/", files, calls
        finally:
            http.shutdown()
            worker.join()


def dav_core(root, origin, *, direct_bundle=False):
    config = root / "config.yaml"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text("providers: {}\nmodel_list: []\n", encoding="utf-8")
    relay = RelayAccountsDomain(storage_path=webdav_core.relay_accounts_path(config))
    relay._session_recheck_seconds = lambda: 0
    webdav = WebDAVSettingsDomain(
        root / "webdav.json", enabled_path=root / "webdav.enabled", status_path=root / "webdav-status.json",
        state_path=root / "webdav-state.json", conflict_path=root / "webdav-conflict.json", config_path=config,
    )
    # The remote file is named by the app.  ``direct_bundle`` names that same
    # file by URL instead of by its collection, so both spellings are tested.
    webdav.dispatch("patch", {
        "url": origin + (webdav_core.DEFAULT_REMOTE_NAME if direct_bundle else ""),
        "enabled": True,
    })
    webdav.apply()
    return CoreStore(domains=[relay, webdav, ProvidersModelsDomain(config)]), relay


def test_confirmed_logout_after_an_unknown_check_posts_once_and_saves(tmp_path):
    with station() as (origin, calls), dav_server() as (dav, _, dav_calls):
        core, relay = dav_core(tmp_path, dav)
        account = dict(account_id="fixture-account", account_type="newapi", label="Relay", origin=origin)
        core.accept_relay_login(
            **account, pending_account=True, username="fixture", access_token="fixture-old",
            password="fixture-password", remember_password=True, user_id="7",
        )
        # Model a loaded account whose remembered password survived without a session.
        document = json.loads(relay.storage_path.read_bytes())
        document["accounts"][0].update(session={}, session_issued_at="", login_status="signed_out", login_observed_at="")
        relay.storage_path.write_text(json.dumps(document), encoding="utf-8")
        core, relay = dav_core(tmp_path, dav)
        relay._session_recheck_seconds = lambda: 60

        assert core.restore_relay_session(**account, login_status="unknown")["login_status"] == "signed_out"
        assert relay.snapshot()["accounts"][0]["login_observed_seconds_ago"] is None
        assert calls == []
        assert not any(method == "LOCK" for method, _, _ in dav_calls)

        relay.set_login_status(account["account_id"], "signed_out")
        for _ in range(2):
            assert core.restore_relay_session(**account, login_status="unknown")["login_status"] == "signed_in"
        core, relay = dav_core(tmp_path, dav)
        assert core.restore_relay_session(**account, login_status="unknown")["login_status"] == "signed_in"
        assert json.loads(relay.storage_path.read_bytes())["accounts"][0]["session"]["access_token"] == "fixture-live"
        assert [call for call in calls if call[0] == "POST"] == [("POST", "/api/user/login")]
        assert sum(method == "LOCK" for method, _, _ in dav_calls) == 2


def test_unconfigured_webdav_marker_does_not_block_local_password_recovery(tmp_path):
    """An empty WebDAV form leaves relay recovery local-only.

    A stale enable marker is not proof that this installation participates in
    shared recovery. The saved password may still restore the account without
    contacting a sync service.
    """
    with station() as (origin, calls):
        config = tmp_path / "config.yaml"
        config.write_text("providers: {}\nmodel_list: []\n", encoding="utf-8")
        relay = RelayAccountsDomain(
            storage_path=webdav_core.relay_accounts_path(config),
        )
        webdav = WebDAVSettingsDomain(
            tmp_path / "webdav.json",
            enabled_path=tmp_path / "webdav.enabled",
            config_path=config,
            state_path=tmp_path / "webdav-state.json",
            status_path=tmp_path / "webdav-status.json",
            conflict_path=tmp_path / "webdav-conflict.json",
        )
        core = CoreStore(domains=[relay, webdav, ProvidersModelsDomain(config)])
        # Model a stale marker left behind after WebDAV was cleared.
        (tmp_path / "webdav.enabled").write_text("1\n", encoding="utf-8")
        account = dict(account_id="fixture-account", account_type="newapi", label="Relay", origin=origin)
        core.accept_relay_login(
            **account,
            pending_account=True,
            username="fixture",
            cookie="session=fixture-old",
            password="fixture-password",
            remember_password=True,
            user_id="7",
        )
        relay._session_recheck_seconds = lambda: 0

        restored = core.restore_relay_session(**account, login_status="unknown")

        assert restored["login_status"] == "signed_in"
        assert calls.count(("POST", "/api/user/login")) == 1


def test_manual_relay_login_does_not_require_webdav_coordination(tmp_path):
    """A user supplied session is accepted locally even when WebDAV is on."""
    with station() as (origin, _calls):
        config = tmp_path / "config.yaml"
        config.write_text("providers: {}\nmodel_list: []\n", encoding="utf-8")
        relay = RelayAccountsDomain(storage_path=webdav_core.relay_accounts_path(config))
        webdav = WebDAVSettingsDomain(
            tmp_path / "webdav.json",
            enabled_path=tmp_path / "webdav.enabled",
            config_path=config,
            state_path=tmp_path / "webdav-state.json",
            status_path=tmp_path / "webdav-status.json",
            conflict_path=tmp_path / "webdav-conflict.json",
        )
        webdav.dispatch("patch", {"url": "http://127.0.0.1:1/dav/", "enabled": True})
        webdav.apply()
        core = CoreStore(domains=[relay, webdav, ProvidersModelsDomain(config)])

        result = core.accept_relay_login(
            account_id="fixture-account",
            account_type="newapi",
            label="Relay",
            origin=origin,
            username="fixture",
            access_token="fixture-live",
            pending_account=True,
        )

        assert result["login_status"] == "signed_in"


def test_automatic_password_login_publishes_signing_in_before_signed_in(tmp_path):
    posting = threading.Event()
    finish_post = threading.Event()

    def hold_login():
        posting.set()
        finish_post.wait(timeout=5)

    with station(first_login=hold_login) as (origin, calls):
        core, _relay, account = saved_account(tmp_path, origin)
        events = []
        core.subscribe(events.append)

        with ThreadPoolExecutor(max_workers=1) as executor:
            restoring = executor.submit(core.restore_relay_session, **account, login_status="unknown")
            assert posting.wait(timeout=5)
            progress = [event for event in events if event.get("event") == "job"]
            assert [(event["state"], event.get("result")) for event in progress] == [
                ("running", None),
            ]
            finish_post.set()
            assert restoring.result(timeout=5)["login_status"] == "signed_in"

        progress = [event for event in events if event.get("event") == "job"]
        assert [event["state"] for event in progress] == ["running", "done"]
        assert progress[-1]["result"]["login_status"] == "signed_in"
        assert calls.count(("POST", "/api/user/login")) == 1


@pytest.mark.parametrize("background", [False, True])
def test_station_rejection_proves_expiry_even_with_an_unobserved_signed_out_label(tmp_path, background):
    with station() as (origin, calls):
        _, relay, account = saved_account(tmp_path, origin)
        document = json.loads(relay.storage_path.read_bytes())
        document["accounts"][0].update(login_status="signed_out", login_observed_at="")
        relay.storage_path.write_text(json.dumps(document), encoding="utf-8")
        relay = RelayAccountsDomain(tmp_path)
        core = CoreStore(domains=[relay])

        if background:
            core.relay_maintenance()._run_due(RELAY_LOGIN, [account["account_id"]])
            assert relay.snapshot()["accounts"][0]["login_status"] == "signed_in"
        assert core.restore_relay_session(**account, login_status="unknown")["login_status"] == "signed_in"
        assert json.loads(relay.storage_path.read_bytes())["accounts"][0]["session"]["access_token"] == "fixture-live"
        assert calls.count(("POST", "/api/user/login")) == 1


@pytest.mark.parametrize("probe,refresh,has_refresh", [
    ((403, {"message": "Forbidden"}), (401, {}), False),
    ((401, {"message": "New-Api-User does not match"}), (401, {}), False),
    ((401, b"<html>Gateway authentication page</html>"), (401, {}), False),
    ((200, {"success": False, "message": "未登录：未提供 New-Api-User"}), (401, {}), False),
    ((200, {"success": False, "data": {"username": "fixture"}}), (401, {}), False),
    ((200, {"success": True, "message": "unexpected response"}), (401, {}), False),
    ((401, {}), (503, {}), True),
])
def test_inconclusive_probe_never_posts_a_password(tmp_path, probe, refresh, has_refresh):
    with station(probe=probe, refresh=refresh) as (origin, calls):
        core, relay, account = saved_account(tmp_path, origin, cookie="new_api_refresh=fixture-old" if has_refresh else "session=fixture-old")
        before = relay.storage_path.read_bytes()
        core.restore_relay_session(**account, login_status="unknown")
        core.relay_maintenance()._run_due(RELAY_LOGIN, [account["account_id"]])
        assert ("POST", "/api/user/login") not in calls
        assert relay.storage_path.read_bytes() == before


def test_resource_endpoint_rejection_with_an_unavailable_profile_never_posts_a_password(tmp_path):
    from young_router.core.domains.relay_accounts import RelayAccountsError, RelaySessionRejectedError

    class InconclusiveProfileClient:
        def __init__(self):
            self.password_posts = 0

        def json(self, _origin, path, *, headers):
            del headers
            if path == "/api/user/self":
                raise RelayAccountsError("The profile could not be read")
            if path == "/api/user/models" or path.startswith("/api/token/"):
                raise RelaySessionRejectedError()
            raise RelayAccountsError("The resource could not be read")

        def password_login(self, *_args):
            self.password_posts += 1
            raise AssertionError("an unanswered profile cannot authorize a password POST")

    client = InconclusiveProfileClient()
    relay = RelayAccountsDomain(tmp_path, http_client=client)
    account_id = relay.dispatch("account.add", {
        "type": "newapi", "label": "Relay", "origin": "https://relay.example.test", "remember_password": True,
    })["accounts"][0]["id"]
    relay.accept_login_result(
        account_id, username="fixture", cookie="session=fixture-session", access_token="fixture-token",
        password="fixture-password",
    )
    relay.apply()

    refreshed = relay.refresh_resources(account_id)

    stored = json.loads(relay.storage_path.read_bytes())["accounts"][0]
    assert refreshed["resource_status"] == "unavailable"
    assert refreshed["login_status"] == "signed_in"
    assert client.password_posts == 0
    assert stored["session"]["access_token"] == "fixture-token"


def test_rechecks_rotate_and_persist_the_session_without_a_password(tmp_path):
    refresh = (200, {"success": True, "data": {"access_token": "fixture-live"}})
    with station(refresh=refresh) as (origin, calls):
        core, relay, account = saved_account(tmp_path, origin, cookie="new_api_refresh=fixture-old")
        with ThreadPoolExecutor(max_workers=4) as executor:
            futures = [executor.submit(core.restore_relay_session, **account, login_status="unknown") for _ in range(4)]
            assert all(future.result()["login_status"] == "signed_in" for future in futures)
        assert [call for call in calls if call[0] == "POST"] == [("POST", "/api/user/auth/refresh")]
        restarted = RelayAccountsDomain(tmp_path)
        assert restarted.restore_saved_session(account["account_id"])["login_status"] == "signed_in"
        saved = json.loads(restarted.trusted_secret_value("session", account["account_id"]))
        assert saved["cookie"] == "new_api_refresh=fixture-rotated"
        assert saved["access_token"] == "fixture-live"


def test_sub2api_usage_and_pane_share_one_rotation_and_persist_the_token_pair(tmp_path):
    refresh = (200, {"code": 0, "data": {"access_token": "fixture-live", "refresh_token": "fixture-rotated"}})
    with station(refresh=refresh) as (origin, calls):
        core, relay, account = saved_account(tmp_path, origin, account_type="sub2api", cookie="", refresh_token="fixture-refresh")
        config = tmp_path / "config.yaml"
        config.write_text("providers: {}\nmodel_list: []\n", encoding="utf-8")
        usage = OnlineUsageReader(config, relay)
        source = usage.sources()[0]["id"]
        with ThreadPoolExecutor(max_workers=2) as executor:
            usage_result = executor.submit(usage.refresh, source)
            pane = executor.submit(core.restore_relay_session, **account, login_status="unknown")
            assert pane.result(timeout=5)["login_status"] == "signed_in"
            records, reason, _, _ = usage_result.result(timeout=5)
        assert not reason
        assert [row["model"] for row in records] == ["test-model"]
        assert [call for call in calls if call[0] == "POST"] == [("POST", "/api/v1/auth/refresh")]
        fresh = RelayAccountsDomain(tmp_path)
        saved = json.loads(fresh.trusted_secret_value("session", account["account_id"]))
        assert (saved["access_token"], saved["refresh_token"]) == ("fixture-live", "fixture-rotated")


def test_concurrent_recovery_posts_once_and_saves_while_an_edit_is_staged(tmp_path):
    with station() as (origin, calls):
        core, relay, account = saved_account(tmp_path, origin)
        core.dispatch({"domain": "relay_accounts", "type": "station.add", "payload": {
            "name": "Unapplied", "type": "newapi", "origin": "https://draft.example.test",
        }})
        with ThreadPoolExecutor(max_workers=4) as executor:
            maintenance = executor.submit(core.relay_maintenance()._run_due, RELAY_LOGIN, [account["account_id"]])
            checks = [executor.submit(core.restore_relay_session, **account, login_status="unknown") for _ in range(3)]
            assert all(check.result()["login_status"] == "signed_in" for check in checks)
            maintenance.result()
        restarted = RelayAccountsDomain(tmp_path)
        assert restarted.restore_saved_session(account["account_id"])["login_status"] == "signed_in"
        assert calls.count(("POST", "/api/user/login")) == 1
        assert not json.loads(restarted.storage_path.read_bytes())["accounts"][0]["auto_login_unconfirmed"]
        assert len(restarted.snapshot()["stations"]) == 1
        assert core.snapshot()["drafts"]["relay_accounts"]["dirty"]


@pytest.mark.parametrize("use_refresh", [False, True])
@pytest.mark.parametrize("lock_status,conditional_writes", [(200, True), (405, True), (405, False)])
def test_webdav_lease_blocks_a_second_core_until_it_can_reuse_the_session(tmp_path, use_refresh, lock_status, conditional_writes):
    posting = threading.Event()
    release = threading.Event()

    def hold_login():
        posting.set()
        release.wait(timeout=5)

    station_settings = {
        "first_refresh": hold_login,
        "refresh": (200, {"success": True, "data": {"access_token": "fixture-live"}}),
    } if use_refresh else {"first_login": hold_login}
    with station(**station_settings) as (origin, calls), dav_server(
        lock_status=lock_status, conditional_writes=conditional_writes,
    ) as (dav, files, dav_calls):
        first, first_relay = dav_core(tmp_path / "first", dav)
        second, second_relay = dav_core(tmp_path / "second", dav, direct_bundle=True)
        account = dict(account_id="shared-account", account_type="newapi", label="Relay", origin=origin)
        first.accept_relay_login(
            **account, pending_account=True, username="fixture",
            cookie="new_api_refresh=fixture-old" if use_refresh else "session=fixture-old",
            password="fixture-password", remember_password=True, user_id="7",
        )
        first.run_automatic_webdav_sync()
        second.run_automatic_webdav_sync()
        with ThreadPoolExecutor(max_workers=2) as executor:
            recovering = executor.submit(first.restore_relay_session, **account, login_status="unknown")
            try:
                assert posting.wait(timeout=5)
                assert second.restore_relay_session(**account, login_status="unknown")["login_status"] == "expired"
                assert second_relay.snapshot()["accounts"][0]["login_failure"] == "sync_waiting"
            finally:
                release.set()
            assert recovering.result(timeout=5)["login_status"] == "signed_in"
        if lock_status == 200:
            assert any(method == "LOCK" and status == 423 for method, _, status in dav_calls)
        elif conditional_writes:
            assert any(method == "PUT" and status == 412 for method, _, status in dav_calls)
        else:
            assert any(method == "MOVE" and status == 409 for method, _, status in dav_calls)
        # The lease is gone, the old bundle is still on the server, and this
        # peer restarts. The shared attempt record still prevents a second POST.
        second, second_relay = dav_core(tmp_path / "second", dav, direct_bundle=True)
        after_restart = second.restore_relay_session(**account, login_status="unknown")["login_status"]
        assert after_restart in {"expired", "signed_in"}
        # Until the session is published, the record is what tells a peer that
        # this attempt already happened.
        coordination = next(value for path, value in files.items() if "young-router-login-" in path)
        coordination_record = json.loads(coordination)
        if lock_status == 200:
            assert set(coordination_record) == {"at", "state", "retry_at"}
        else:
            assert set(coordination_record) == {"owner", "expires_at", "at", "state", "retry_at"}
        first.run_automatic_webdav_sync()
        if lock_status == 200:
            # The LOCK record is the durable cross-device marker itself; a
            # claim-based server removes its claim once the session is shared.
            assert any("young-router-login-" in path for path in files)
        else:
            # The sync published the session, so the claim has no reader left
            # and is removed instead of living in the collection forever.
            assert not any("young-router-login-" in path for path in files)
        assert second.restore_relay_session(**account, login_status="unknown")["login_status"] == "signed_in"
        endpoint = "/api/user/auth/refresh" if use_refresh else "/api/user/login"
        assert [call for call in calls if call[0] == "POST"] == [("POST", endpoint)]
        for relay in (first_relay, second_relay):
            assert json.loads(relay.storage_path.read_bytes())["accounts"][0]["session"]["access_token"] == "fixture-live"


@pytest.mark.parametrize("lock_status,phantom_lock", [(405, False), (200, True)])
@pytest.mark.parametrize("cookie", ["session=fixture-old", "new_api_refresh=fixture-old"])
def test_webdav_without_a_valid_lock_still_tries_saved_password_once(tmp_path, lock_status, phantom_lock, cookie):
    with station() as (origin, calls), dav_server(lock_status=lock_status, phantom_lock=phantom_lock) as (dav, _, dav_calls):
        core, relay = dav_core(tmp_path, dav)
        account = dict(account_id="fixture-account", account_type="newapi", label="Relay", origin=origin)
        core.accept_relay_login(
            **account, pending_account=True, username="fixture", cookie=cookie,
            password="fixture-password", remember_password=True,
        )
        assert core.restore_relay_session(**account, login_status="unknown")["login_status"] == "signed_in"
        assert [call for call in calls if call == ("POST", "/api/user/login")] == [("POST", "/api/user/login")]
        assert relay.snapshot()["accounts"][0]["login_status"] == "signed_in"
        assert any(method == "PUT" and status == 201 and ".claim.json" in path for method, path, status in dav_calls)
        assert not any(".probe-" in path for _, path, _ in dav_calls)


def test_unverified_webdav_conditionals_and_moves_do_not_authorize_a_password_post(tmp_path):
    with station() as (origin, calls), dav_server(
        lock_status=405, conditional_writes=False, move_writes=False,
    ) as (dav, _, dav_calls):
        core, relay = dav_core(tmp_path, dav)
        account = dict(account_id="fixture-account", account_type="newapi", label="Relay", origin=origin)
        core.accept_relay_login(
            **account, pending_account=True, username="fixture", cookie="session=fixture-old",
            password="fixture-password", remember_password=True,
        )

        assert core.restore_relay_session(**account, login_status="unknown")["login_status"] == "expired"
        assert not any(method == "POST" and path == "/api/user/login" for method, path in calls)
        assert relay.snapshot()["accounts"][0]["login_failure"] == "sync_unavailable"
        assert not any(method == "PUT" and path.endswith(".claim.json") for method, path, _ in dav_calls)


@pytest.mark.parametrize("lock_status,bare_lock_token", [(405, False), (200, True)])
def test_webdav_atomic_move_claim_restores_login_once(tmp_path, lock_status, bare_lock_token):
    with station() as (origin, calls), dav_server(
        lock_status=lock_status,
        phantom_lock=lock_status == 200,
        bare_lock_token=bare_lock_token,
        conditional_writes=False,
    ) as (dav, files, dav_calls):
        core, relay = dav_core(tmp_path, dav)
        account = dict(account_id="fixture-account", account_type="newapi", label="Relay", origin=origin)
        core.accept_relay_login(
            **account, pending_account=True, username="fixture", cookie="session=fixture-old",
            password="fixture-password", remember_password=True,
        )

        assert core.restore_relay_session(**account, login_status="unknown")["login_status"] == "signed_in"
        claim_path = next(path for path in files if path.endswith(".claim.json"))
        claim = json.loads(files[claim_path])
        assert claim["state"] == "pending"
        assert claim["at"]
        assert calls.count(("POST", "/api/user/login")) == 1
        assert any(method == "MOVE" and status == 201 for method, _, status in dav_calls)
        assert not any(".young-router-login-probe-" in path for path in files)
        assert not any(".young-router-login-owner-" in path for path in files)
        assert not any(
            path.startswith("/dav/.young-router-login-") and path.endswith(".json")
            and not path.endswith(".claim.json") for path in files
        )


def test_move_claim_keeps_the_attempt_marker_after_an_expired_lease(tmp_path):
    with dav_server(lock_status=405, conditional_writes=False) as (dav, files, _):
        settings = webdav_core.Settings(url=dav + "fixture.json?token=fixture")
        client = webdav_core.WebDAVClient(settings)
        first = client.acquire_login_lease("move-restart")
        first.write_attempt("2026-01-01T00:00:00.000000Z", "pending")
        first.release()

        second = client.acquire_login_lease("move-restart")
        try:
            assert second.move_claim
            assert second.read_attempt() == {
                "at": "2026-01-01T00:00:00.000000Z", "state": "pending", "retry_at": 0,
            }
        finally:
            second.release()


@pytest.mark.parametrize("lock_status,accept_peer", [(405, True), (405, False), (200, True)])
def test_readable_peer_session_needs_no_lock_and_is_saved_only_after_verification(tmp_path, lock_status, accept_peer):
    with station(accept_new_token=accept_peer) as (origin, calls), dav_server(lock_status=lock_status) as (dav, _, dav_calls):
        first, _ = dav_core(tmp_path / "first", dav)
        second, relay = dav_core(tmp_path / "second", dav, direct_bundle=True)
        account = dict(account_id="shared-account", account_type="newapi", label="Relay", origin=origin)
        first.accept_relay_login(
            **account, pending_account=True, username="fixture", cookie="session=fixture-old",
            remember_password=False, user_id="7",
        )
        first.run_automatic_webdav_sync()
        second.run_automatic_webdav_sync()
        first.accept_relay_login(**account, username="fixture", access_token="fixture-live", user_id="7")
        first.run_automatic_webdav_sync()

        result = second.restore_relay_session(**account, login_status="unknown")

        assert result["login_status"] == ("signed_in" if accept_peer else "expired")
        row = json.loads(relay.storage_path.read_bytes())["accounts"][0]
        assert row["session"]["access_token"] == ("fixture-live" if accept_peer else "")
        assert row["session"]["cookie"] == ("" if accept_peer else "session=fixture-old")
        assert not any(method == "LOCK" for method, _, _ in dav_calls)
        assert [call for call in calls if call[0] == "POST"] == []


def test_recovery_rechecks_the_bundle_after_acquiring_the_lease(tmp_path):
    first = None

    def publish_before_lock():
        first.run_automatic_webdav_sync()

    with station() as (origin, calls), dav_server(before_lock=publish_before_lock) as (dav, _, _):
        first, _ = dav_core(tmp_path / "first", dav)
        second, relay = dav_core(tmp_path / "second", dav)
        account = dict(account_id="shared-account", account_type="newapi", label="Relay", origin=origin)
        first.accept_relay_login(
            **account, pending_account=True, username="fixture", cookie="session=fixture-old",
            password="fixture-password", remember_password=True, user_id="7",
        )
        first.run_automatic_webdav_sync()
        second.run_automatic_webdav_sync()
        first.accept_relay_login(**account, username="fixture", access_token="fixture-live", user_id="7")

        assert second.restore_relay_session(**account, login_status="unknown")["login_status"] == "signed_in"
        assert json.loads(relay.storage_path.read_bytes())["accounts"][0]["session"]["access_token"] == "fixture-live"
        assert [call for call in calls if call[0] == "POST"] == []


def test_lease_lost_after_a_rejected_refresh_cannot_authorize_password_login(tmp_path):
    with station() as (origin, calls), dav_server(reject_claim=lambda: ("POST", "/api/user/auth/refresh") in calls) as (dav, _, _):
        core, relay = dav_core(tmp_path, dav)
        account = dict(account_id="shared-account", account_type="newapi", label="Relay", origin=origin)
        core.accept_relay_login(
            **account, pending_account=True, username="fixture", cookie="new_api_refresh=fixture-old",
            password="fixture-password", remember_password=True, user_id="7",
        )

        assert core.restore_relay_session(**account, login_status="unknown")["login_status"] == "expired"
        assert [call for call in calls if call[0] == "POST"] == [("POST", "/api/user/auth/refresh")]
        assert json.loads(relay.storage_path.read_bytes())["accounts"][0]["session"]["cookie"] == "new_api_refresh=fixture-old"


def test_accepted_but_unsaved_login_claim_never_authorizes_a_station_post(tmp_path):
    with station() as (origin, calls), dav_server(claim_write_pending=True) as (dav, _, dav_calls):
        core, relay = dav_core(tmp_path, dav)
        account = dict(account_id="shared-account", account_type="newapi", label="Relay", origin=origin)
        core.accept_relay_login(
            **account, pending_account=True, username="fixture", cookie="new_api_refresh=fixture-old",
            password="fixture-password", remember_password=True, user_id="7",
        )

        core.relay_maintenance()._run_due(RELAY_LOGIN, [account["account_id"]])

        assert [(method, status) for method, _, status in dav_calls if method in {"LOCK", "PUT", "UNLOCK"}] == [
            ("LOCK", 200), ("LOCK", 423), ("PUT", 202), ("UNLOCK", 204),
        ]
        assert [call for call in calls if call[0] == "POST"] == []
        assert relay.snapshot()["accounts"][0]["login_failure"] == "sync_unavailable"
        assert json.loads(relay.storage_path.read_bytes())["accounts"][0]["session"]["cookie"] == "new_api_refresh=fixture-old"
        task = next(row for row in core.log_view("scheduled-tasks")["log"]["records"] if row["id"] == RELAY_LOGIN)
        assert task["history"][0]["issues"][0]["message"] == "WebDAV did not finish saving the login record"


def test_waiting_core_checks_for_the_session_without_an_open_pane(tmp_path, monkeypatch):
    monkeypatch.setattr(relay_maintenance, "SHARED_LOGIN_RECHECK_SECONDS", 0.02)
    with station() as (origin, calls), dav_server() as (dav, _, _):
        first, _ = dav_core(tmp_path / "first", dav)
        second, relay = dav_core(tmp_path / "second", dav)
        account = dict(account_id="shared-account", account_type="newapi", label="Relay", origin=origin)
        first.accept_relay_login(
            **account, pending_account=True, username="fixture", cookie="session=fixture-old",
            password="fixture-password", remember_password=True, user_id="7",
        )
        first.run_automatic_webdav_sync()
        second.run_automatic_webdav_sync()
        first.restore_relay_session(**account, login_status="unknown")
        assert second.restore_relay_session(**account, login_status="unknown")["login_status"] == "expired"
        assert relay.snapshot()["accounts"][0]["login_failure"] == "sync_waiting"

        maintenance = second.relay_maintenance()
        maintenance.start()
        try:
            first.run_automatic_webdav_sync()
            deadline = time.monotonic() + 5
            def signed_in():
                accounts = second.snapshot()["domains"]["relay_accounts"]["accounts"]
                return bool(accounts) and accounts[0]["login_status"] == "signed_in"

            while not signed_in() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert signed_in()
        finally:
            maintenance.stop()
        assert json.loads(relay.storage_path.read_bytes())["accounts"][0]["session"]["access_token"] == "fixture-live"
        assert [call for call in calls if call[0] == "POST"] == [("POST", "/api/user/login")]


def test_background_recovers_from_webdav_read_failure_without_treating_absence_as_logout(tmp_path):
    readable = False
    with station() as (origin, calls), dav_server(bundle_readable=lambda: readable) as (dav, _, dav_calls):
        first, relay = dav_core(tmp_path / "first", dav)
        account = dict(account_id="shared-account", account_type="newapi", label="Relay", origin=origin)
        first.accept_relay_login(
            **account, pending_account=True, username="fixture", access_token="fixture-old",
            password="fixture-password", remember_password=True,
        )
        document = json.loads(relay.storage_path.read_bytes())
        document["accounts"][0].update(session={}, session_issued_at="", login_status="signed_out", login_observed_at="")
        relay.storage_path.write_text(json.dumps(document), encoding="utf-8")
        first, relay = dav_core(tmp_path / "first", dav)
        assert first.restore_relay_session(**account, login_status="unknown")["login_status"] == "signed_out"
        assert relay.snapshot()["accounts"][0]["login_failure"] == "sync_unavailable"

        readable = True
        accounts = first._relay_maintenance_accounts()[RELAY_LOGIN]
        assert accounts == [account["account_id"]]
        first.relay_maintenance()._run_due(RELAY_LOGIN, accounts)
        assert relay.snapshot()["accounts"][0]["login_observed_seconds_ago"] is None

        second, _ = dav_core(tmp_path / "second", dav)
        second.accept_relay_login(**account, pending_account=True, username="fixture", access_token="fixture-live")
        second.run_automatic_webdav_sync()
        first.relay_maintenance()._run_due(RELAY_LOGIN, accounts)
        assert relay.snapshot()["accounts"][0]["login_status"] == "signed_in"
        assert json.loads(relay.storage_path.read_bytes())["accounts"][0]["session"]["access_token"] == "fixture-live"
        assert not any(method == "LOCK" for method, _, _ in dav_calls)
        assert not any(method == "POST" for method, _ in calls)


@pytest.mark.parametrize("with_webdav", [False, True])
def test_user_can_retry_a_session_limit_once_after_a_slot_is_freed(tmp_path, with_webdav):
    capped = True
    with station(login_status=lambda: 409 if capped else 200) as (origin, calls), dav_server() as (dav, _, _):
        if with_webdav:
            core, relay = dav_core(tmp_path, dav)
            account = dict(account_id="fixture-account", account_type="newapi", label="Relay", origin=origin)
            core.accept_relay_login(
                **account, pending_account=True, username="fixture", cookie="session=fixture-old",
                password="fixture-password", remember_password=True,
            )
        else:
            core, relay, account = saved_account(tmp_path, origin)
        assert core.restore_relay_session(**account, login_status="unknown")["login_status"] == "expired"
        before = relay.snapshot()["accounts"][0]
        assert before["login_failure"] == "session_limit"
        assert before["login_failure_at"]

        capped = False
        core.restore_relay_session(**account, login_status="unknown")
        assert calls.count(("POST", "/api/user/login")) == 1
        retry = {"domain": "relay_accounts", "type": "session.retry", "payload": {
            "id": account["account_id"], "type": account["account_type"], "label": account["label"],
            "origin": origin, "refused_at": before["login_failure_at"],
        }}
        assert core.dispatch(retry)["action_summary"]["login_status"] == "signed_in"
        core.dispatch(retry)
        assert calls.count(("POST", "/api/user/login")) == 2
        after = json.loads(relay.storage_path.read_bytes())["accounts"][0]
        assert after["session"]["access_token"] == "fixture-live"
        assert not after["session_limit_at"]


def test_resource_recovery_and_pane_share_the_in_flight_password_post(tmp_path):
    posting = threading.Event()
    finish_post = threading.Event()
    checking = threading.Event()

    def hold_first_post():
        posting.set()
        finish_post.wait(timeout=5)

    with station(first_login=hold_first_post) as (origin, calls):
        core, _, account = saved_account(tmp_path, origin)

        def check():
            checking.set()
            return core.restore_relay_session(**account, login_status="unknown")

        with ThreadPoolExecutor(max_workers=2) as executor:
            resources = executor.submit(core.refresh_relay_resources, account["account_id"], revision=None)
            try:
                assert posting.wait(timeout=5)
                pane = executor.submit(check)
                assert checking.wait(timeout=5)
                with pytest.raises(TimeoutError):
                    pane.result(timeout=0.2)
            finally:
                finish_post.set()
            assert resources.result(timeout=5)["resource_status"] == "ready"
            assert pane.result(timeout=5)["login_status"] == "signed_in"
        assert calls.count(("POST", "/api/user/login")) == 1


def test_a_failed_session_write_retries_the_write_instead_of_logging_in_again(tmp_path):
    with station() as (origin, calls):
        core, relay, account = saved_account(tmp_path, origin)
        original_write = relay._store.write

        def reject_new_session(document):
            if document["accounts"][0]["session"]["access_token"] == "fixture-live":
                raise PersistenceError("fixture write failure")
            original_write(document)

        with mock.patch.object(relay._store, "write", side_effect=reject_new_session):
            with pytest.raises(CoreError, match="fixture write failure"):
                core.restore_relay_session(**account, login_status="unknown")
            assert relay.snapshot()["accounts"][0]["login_status"] == "unknown"
        assert core.restore_relay_session(**account, login_status="unknown")["login_status"] == "signed_in"
        assert calls.count(("POST", "/api/user/login")) == 1
        assert RelayAccountsDomain(tmp_path).restore_saved_session(account["account_id"])["login_status"] == "signed_in"


def test_retrying_the_manual_form_after_a_local_write_failure_does_not_post_again(tmp_path):
    with station() as (origin, calls):
        core, relay, account = saved_account(tmp_path, origin)
        login = dict(account, username="fixture", password="fixture-password")
        with mock.patch.object(relay._store, "write", side_effect=PersistenceError("fixture write failure")):
            with pytest.raises(CoreError, match="fixture write failure"):
                core.accept_relay_login(**login)
        core.accept_relay_login(**login)
        assert calls.count(("POST", "/api/user/login")) == 1
        saved = json.loads(relay.storage_path.read_bytes())["accounts"][0]
        assert saved["session"]["access_token"] == "fixture-live"


@pytest.mark.parametrize("login_status, failure", [(200, "session_unconfirmed"), (409, "session_limit")])
def test_recovery_refusal_survives_repeated_checks_and_core_restart(tmp_path, login_status, failure):
    with station(login_status=login_status, accept_new_token=False) as (origin, calls):
        core, relay, account = saved_account(tmp_path, origin)
        for _ in range(3):
            core.restore_relay_session(**account, login_status="unknown")
        observed = relay.snapshot()["accounts"][0]
        assert observed["login_status"] == "expired"
        assert observed["login_failure"] == failure
        saved = json.loads(relay.storage_path.read_bytes())["accounts"][0]
        assert bool(saved["session_limit_at"]) == (login_status == 409)
        assert saved["auto_login_unconfirmed"] == (login_status == 200)
        restarted = RelayAccountsDomain(tmp_path)
        core = CoreStore(domains=[restarted])
        core.restore_relay_session(**account, login_status="unknown")
        core.relay_maintenance()._run_due(RELAY_LOGIN, [account["account_id"]])
        assert restarted.snapshot()["accounts"][0]["login_failure"] == failure
        assert calls.count(("POST", "/api/user/login")) == 1


def test_settings_rollback_keeps_a_session_issued_during_apply(tmp_path):
    with station() as (origin, calls):
        _, relay, account = saved_account(tmp_path, origin)
        checkpoint = relay.transaction_checkpoint()
        assert relay.restore_saved_password(account["account_id"])["login_status"] == "signed_in"
        # The coordinator restores the settings document before the adapter.
        relay.storage_path.write_bytes(checkpoint["baseline_bytes"])
        relay.restore_apply_transaction(checkpoint)
        assert RelayAccountsDomain(tmp_path).restore_saved_session(account["account_id"])["login_status"] == "signed_in"
        assert calls.count(("POST", "/api/user/login")) == 1


def _shared_login_identity(origin):
    from young_router.core.domains.relay_accounts import _station_origin_key, _username_key

    return "\0".join((_station_origin_key(origin), "newapi", _username_key("fixture")))


def _write_shared_attempt(dav, origin, at, *, retry_at=0):
    """Write a peer's recovery declaration without a live station call."""

    client = webdav_core.WebDAVClient(webdav_core.Settings(url=dav))
    lease = client.acquire_login_lease(_shared_login_identity(origin))
    try:
        lease.write_attempt(at, "pending", retry_at=retry_at)
    finally:
        lease.release()


def _age_the_saved_session(relay, root, dav, *, hours=1):
    """Make the saved session older than an attempt that is about to expire."""

    document = json.loads(relay.storage_path.read_bytes())
    issued = time.time() - hours * 60 * 60
    document["accounts"][0]["session_issued_at"] = (
        time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(issued)) + ".000000Z"
    )
    relay.storage_path.write_text(json.dumps(document), encoding="utf-8")
    return dav_core(root, dav)


def test_a_pending_declaration_expires_and_an_abandoned_login_recovers(tmp_path):
    with station() as (origin, calls), dav_server() as (dav, files, dav_calls):
        core, relay = dav_core(tmp_path, dav)
        account = dict(account_id="shared-account", account_type="newapi", label="Relay", origin=origin)
        core.accept_relay_login(
            **account, pending_account=True, username="fixture", access_token="fixture-old",
            password="fixture-password", remember_password=True, user_id="7",
        )
        # The previous attempt minted nothing: its Core is gone and no session
        # ever arrived.  Its declaration carries the attempt window, not a live
        # holder (the lease is released), so waiting on it forever was the loop.
        core, relay = _age_the_saved_session(relay, tmp_path, dav)
        stale_at = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(time.time() - 10 * 60)) + ".000000Z"
        _write_shared_attempt(dav, origin, stale_at, retry_at=0)

        assert core.restore_relay_session(**account, login_status="unknown")["login_status"] == "signed_in"
        assert [call for call in calls if call[0] == "POST"] == [("POST", "/api/user/login")]
        record_path = next(path for path in files if ".young-router-login-" in path and "probe" not in path)
        record = json.loads(files[record_path])
        assert record["state"] == "pending"
        assert record["retry_at"] > time.time()

        # The saved session is now in the local document.  The next successful
        # sync publishes it, which is the point at which the claim that guarded
        # the attempt has no reader left.
        core.run_automatic_webdav_sync()
        assert not any(
            ".young-router-login-" in path and path.endswith(".claim.json") for path in files
        )
        assert relay.pending_login_claim_identities() == {}


def test_a_fresh_pending_declaration_still_withholds_the_password_post(tmp_path):
    with station() as (origin, calls), dav_server() as (dav, files, dav_calls):
        core, relay = dav_core(tmp_path, dav)
        account = dict(account_id="shared-account", account_type="newapi", label="Relay", origin=origin)
        core.accept_relay_login(
            **account, pending_account=True, username="fixture", access_token="fixture-old",
            password="fixture-password", remember_password=True, user_id="7",
        )
        core, relay = _age_the_saved_session(relay, tmp_path, dav)
        stale_at = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(time.time() - 10 * 60)) + ".000000Z"
        _write_shared_attempt(dav, origin, stale_at, retry_at=int(time.time()) + 300)

        assert core.restore_relay_session(**account, login_status="unknown")["login_status"] == "expired"
        assert not any(call[0] == "POST" for call in calls)
        assert relay.snapshot()["accounts"][0]["login_failure"] == "sync_waiting"

        # The same declaration becomes retryable once its window is over; the
        # next check may ask the station again.
        core, relay = _age_the_saved_session(relay, tmp_path, dav)
        _write_shared_attempt(dav, origin, stale_at, retry_at=0)
        assert core.restore_relay_session(**account, login_status="unknown")["login_status"] == "signed_in"
        assert [call for call in calls if call[0] == "POST"] == [("POST", "/api/user/login")]


def test_an_unavailable_sync_server_gets_a_bounded_fast_recheck(tmp_path):
    with station() as (origin, calls), dav_server(
        lock_status=405, conditional_writes=False, move_writes=False,
    ) as (dav, _, _):
        core, relay = dav_core(tmp_path, dav)
        account = dict(account_id="shared-account", account_type="newapi", label="Relay", origin=origin)
        core.accept_relay_login(
            **account, pending_account=True, username="fixture", cookie="session=fixture-old",
            password="fixture-password", remember_password=True, user_id="7",
        )

        core.restore_relay_session(**account, login_status="unknown")
        assert relay.snapshot()["accounts"][0]["login_failure"] == "sync_unavailable"
        assert relay.waiting_for_shared_login_ids() == [account["account_id"]]
        first_seen = relay._login_failure_at[account["account_id"]]

        # A repeated failure is the same server fact, so it does not restart the
        # fast window; after that window the ordinary sweep owns the retry.
        core.restore_relay_session(**account, login_status="unknown")
        assert relay._login_failure_at[account["account_id"]] == first_seen
        relay._login_failure_at[account["account_id"]] = first_seen - relay.SHARED_LOGIN_RETRY_SECONDS - 1
        assert relay.waiting_for_shared_login_ids() == []


def test_a_lease_acquisition_sweeps_stale_probe_and_owner_files(tmp_path, monkeypatch):
    # The first sweep is due even on a machine with less than one hour of uptime.
    monkeypatch.setattr(webdav_core, "_LOGIN_ARTIFACT_SWEEP_SECONDS", time.monotonic() + 3600)
    stale = {
        ".young-router-login-probe-old.json": b'{"probe": "first"}',
        ".young-router-login-probe-old-a.json": b"{}",
        ".young-router-login-probe-old-target.json": b"{}",
        ".young-router-login-owner-old.json": b"{}",
    }
    with dav_server(lock_status=405, old_artifacts=stale) as (dav, files, calls):
        # A file another machine's probe just created has no stale stamp and
        # must survive the sweep.
        files["/dav/.young-router-login-probe-fresh.json"] = b"{}"
        files[f"/dav/{webdav_core.DEFAULT_REMOTE_NAME}"] = b'{"accounts": []}'
        # The sweep is throttled per process and collection; a port this test
        # reused from another one must not carry its timestamp here.
        webdav_core._LOGIN_ARTIFACT_SWEEPS.clear()
        client = webdav_core.WebDAVClient(
            webdav_core.Settings(url=dav, username="sweep-fixture"),
        )

        lease = client.acquire_login_lease("sweep-account")
        lease.release()

        names = {path.rsplit("/", 1)[-1] for path in files}
        client._sweep_login_artifacts()
        assert sum(method == "PROPFIND" for method, _, _ in calls) == 1, calls
        assert not names.intersection(stale), (names, calls)
        assert ".young-router-login-probe-fresh.json" in names
        assert webdav_core.DEFAULT_REMOTE_NAME in names


def test_a_blocked_sync_server_carries_its_wait_through_the_sync_failure(tmp_path, monkeypatch):
    from young_router.webdav import operations as webdav_operations

    with station() as (origin, calls), dav_server() as (dav, _, _):
        core, relay = dav_core(tmp_path, dav)
        blocked = webdav_core.WebDAVBlockedError(
            "GET", dav + "fixture.json", 503, "Service Unavailable", b"",
            retry_after=webdav_core.WEBDAV_BLOCK_RETRY_SECONDS,
        )
        monkeypatch.setattr(
            webdav_operations, "read_remote_snapshot",
            lambda *args, **kwargs: (_ for _ in ()).throw(blocked),
        )

        with pytest.raises(CoreError) as raised:
            core.run_automatic_webdav_sync()
        assert raised.value.retry_after >= webdav_core.WEBDAV_BLOCK_RETRY_SECONDS - 1


def test_a_blocked_sync_host_is_not_rechecked_every_minute(tmp_path, monkeypatch):
    with station() as (origin, calls), dav_server() as (dav, _, _):
        core, relay = dav_core(tmp_path, dav)
        account = dict(account_id="shared-account", account_type="newapi", label="Relay", origin=origin)
        core.accept_relay_login(
            **account, pending_account=True, username="fixture", cookie="session=fixture-old",
            password="fixture-password", remember_password=True, user_id="7",
        )
        blocked = webdav_core.WebDAVBlockedError(
            "GET", dav + "fixture.json", 503, "Service Unavailable", b"",
            retry_after=webdav_core.WEBDAV_BLOCK_RETRY_SECONDS,
        )
        monkeypatch.setattr(webdav_core.WebDAVClient, "read_relay_document", lambda self: (_ for _ in ()).throw(blocked))

        core.restore_relay_session(**account, login_status="unknown")

        assert relay.snapshot()["accounts"][0]["login_failure"] == "sync_unavailable"
        assert relay.waiting_for_shared_login_ids() == []


def test_a_login_claim_is_discarded_only_after_its_lease_is_released(tmp_path):
    with dav_server(lock_status=405) as (dav, files, _):
        settings = webdav_core.Settings(url=dav)
        client = webdav_core.WebDAVClient(settings)
        claim_path = urlsplit(webdav_core.login_lease_claim_url(settings, "claim-cleanup")).path
        lease = client.acquire_login_lease("claim-cleanup")
        try:
            assert client.discard_login_lease("claim-cleanup") is False
            assert claim_path in files
        finally:
            lease.release()

        assert client.discard_login_lease("claim-cleanup") is True
        assert claim_path not in files
