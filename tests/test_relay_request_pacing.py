from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
import time
from unittest import mock

import pytest

from young_router.core.domains import relay_accounts as relay
from young_router.core.relay_maintenance import RELAY_GROUP_BATCH_RETRY_SECONDS, RelayMaintenance
from young_router.core.scheduled_tasks import RELAY_GROUPS, ScheduledTasks, TaskResult


@pytest.fixture
def station():
    calls = []
    settings = {"status": 200, "payload": {"data": []}, "headers": {}}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            calls.append((self.path, time.monotonic()))
            time.sleep(0.015)
            payload = json.dumps(settings["payload"]).encode()
            self.send_response(settings["status"])
            for key, value in settings["headers"].items():
                self.send_header(key, value)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        do_POST = do_GET
        do_PUT = do_GET
        do_DELETE = do_GET

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", calls, settings
    finally:
        server.shutdown()
        server.server_close()
        thread.join(2)


def test_requests_for_one_origin_are_serial_and_have_random_gaps(station):
    origin, calls, _ = station
    client = relay.RelayHTTPClient()
    with mock.patch.object(relay.random, "uniform", side_effect=[0.04, 0.08, 0.04, 0.08]):
        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = [pool.submit(getattr(client, method), origin, f"/api/{method}", headers={})
                       for method in ("json", "post", "put", "delete")]
            for future in futures:
                future.result(3)
    gaps = [right[1] - left[1] for left, right in zip(calls, calls[1:])]
    assert len(calls) == 4
    assert gaps[0] >= 0.05 and gaps[1] >= 0.09 and gaps[2] >= 0.05


@pytest.mark.parametrize("status,payload", [(429, {}), (200, {"success": False, "message": "请求过于频繁"})])
def test_rate_limit_stops_already_queued_requests_and_every_entry_point(station, status, payload):
    origin, calls, settings = station
    settings.update(status=status, payload=payload, headers={"Retry-After": "30"})
    client = relay.RelayHTTPClient()
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(client.json, origin, f"/api/{index}", headers={}) for index in range(4)]
        for future in futures:
            with pytest.raises(relay.RelayRateLimitedError):
                future.result(2)
    assert len(calls) == 1
    for method in (client.json, client.post, client.put, client.delete):
        with pytest.raises(relay.RelayRateLimitedError):
            method(origin, "/api/retry", headers={})
    with pytest.raises(relay.RelayRateLimitedError):
        client.probe(origin, "/api/status")
    with pytest.raises(relay.RelayRateLimitedError):
        client.password_login(origin, "newapi", "fixture", "fixture")
    assert len(calls) == 1
    assert client.rate_limit_remaining(origin) > 29


def test_retry_after_http_date_and_body_choose_the_longest_window():
    future = datetime.now(timezone.utc) + timedelta(seconds=120)
    delay = relay._retry_after_seconds({"retry_after": 3}, {"Retry-After": format_datetime(future)})
    assert 118 <= delay <= 120


def test_cooldown_survives_domain_restart_and_stops_requests(station, tmp_path):
    origin, calls, settings = station
    settings.update(status=429, headers={"Retry-After": "300"})
    first = relay.RelayAccountsDomain(tmp_path)
    with pytest.raises(relay.RelayRateLimitedError):
        first._http.json(origin, "/api/metadata", headers={})
    second = relay.RelayAccountsDomain(tmp_path)
    assert second._http.rate_limit_remaining(origin) > 299
    for method in (second._http.json, second._http.post):
        with pytest.raises(relay.RelayRateLimitedError):
            method(origin, "/api/verify", headers={})
    assert len(calls) == 1


@pytest.mark.parametrize("retry_after", [0, 300])
def test_group_queue_continues_one_key_later_without_a_user_refresh(retry_after):
    calls = []

    def run(task_id, account_id, _cancelled):
        calls.append((task_id, account_id))
        return TaskResult("partial", {"pending_operations": 2, "retry_after_seconds": retry_after})

    maintenance = RelayMaintenance(tasks=ScheduledTasks(), accounts=lambda: {RELAY_GROUPS: ["fixture"]},
                                   waiting_for_peer=lambda: [], run=run)
    before = time.monotonic()
    maintenance._run_due(RELAY_GROUPS, ["fixture"])
    assert calls == [(RELAY_GROUPS, "fixture")]
    assert maintenance._group_requests["fixture"] >= before + max(RELAY_GROUP_BATCH_RETRY_SECONDS, retry_after)
    maintenance.request_grouping("fixture", delay=2)
    assert maintenance._group_requests["fixture"] >= before + max(RELAY_GROUP_BATCH_RETRY_SECONDS, retry_after)
