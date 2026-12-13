"""Publishing a commit is not part of the commit.

A write path used to project the whole store and fan the event out inside its
own mutation lane, so an edit's response was timed by a cold projection plus
one copy per open window.  These tests pin the two halves of the split: the
response no longer projects, and a burst of revisions is one event carrying the
last of them.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
import tempfile
import threading
import time
from typing import Any
import unittest
from unittest import mock

from young_router.core.domains.providers_models import ProvidersModelsDomain
from young_router.core.domains.relay_accounts import RelayAccountsDomain
from young_router.core.emitter import MAX_WINDOW_SECONDS, CoalescingEmitter
from young_router.core.ipc import MAX_EVENTS, CoreIPCClient, CoreIPCServer
from young_router.core.service import CoreStore, MemoryDomain


def _wait_for_events(core: CoreStore, events: list[dict[str, object]], count: int, timeout: float = 5.0) -> None:
    """Let the emitter publish until ``events`` holds ``count`` of them."""

    deadline = time.monotonic() + timeout
    while len(events) < count and time.monotonic() < deadline:
        core._emitter.flush()
        time.sleep(0.005)
    if len(events) < count:
        raise AssertionError(f"the store published {len(events)} events, expected {count}")


def _dispatch_provider_add(core: CoreStore) -> dict[str, object]:
    return core.dispatch(
        {
            "domain": "providers_models",
            "type": "provider.add",
            "payload": {
                "provider": {
                    "name": "primary",
                    "api_base": "https://example.test/v1",
                    "models": [
                        {
                            "model_name": "public-route",
                            "litellm_model": "openai/upstream-route",
                        }
                    ],
                }
            },
        }
    )


def _apply_patch(client: dict[str, Any], event: dict[str, Any]) -> dict[str, Any]:
    """Apply one patch to a window's copy, the way a window does.

    Only the whole-domain ``replace`` fallback is reduced here.  It is the one
    op shape whose reconstruction is a plain assignment, which is what lets the
    guard test compare the patched copy with the store's own projection exactly
    instead of approximately.
    """

    applied = copy.deepcopy(client)
    for op in event["ops"]:
        if op.get("kind") != "replace":
            raise AssertionError(f"this guard cannot reduce a {op.get('kind')} op")
        applied["domains"][op["domain"]] = copy.deepcopy(op.get("value"))
    for field in ("service", "drafts", "disk", "action_summaries"):
        if field in event:
            applied[field] = copy.deepcopy(event[field])
    applied["revision"] = event["revision"]
    # A patch describes state, and the state it leaves behind is its revision:
    # the projection a window then holds is exactly this one.
    applied["projected_revision"] = event["revision"]
    return applied


class PatchEventShapeTests(unittest.TestCase):
    def test_a_patch_can_carry_fields_beside_a_domain_rows(self) -> None:
        """A fields-only patch is a change, and no row op has to stand in."""

        from young_router.core.protocol import ProtocolError, make_patch_event

        event = make_patch_event(
            4,
            5,
            ["providers_models"],
            [],
            {"domain_fields": {"providers_models": {"model_contexts": {"route-a": {"context_window": 1000}}}}},
        )
        self.assertEqual(
            {"providers_models": {"model_contexts": {"route-a": {"context_window": 1000}}}},
            event["domain_fields"],
        )
        self.assertEqual([], event["ops"])
        with self.assertRaises(ProtocolError):
            make_patch_event(4, 5, [], [], None)


class CoreEmitTests(unittest.TestCase):
    def _baseline(self) -> tuple[CoreStore, list[dict[str, Any]]]:
        """A subscribed store whose first event is the full state."""

        core = CoreStore(domains=[MemoryDomain("runtime", {"choice": "system"})])
        events: list[dict[str, Any]] = []
        unsubscribe = core.subscribe(events.append)
        self.addCleanup(unsubscribe)
        core._emit()
        self.assertEqual("snapshot", events[0]["event"])
        return core, events

    def test_emit_outside_mutation_lane(self) -> None:
        """A slow publish never reaches the dispatch that asked for it.

        ``_emit`` is the thing that projects ten domains and encodes a
        snapshot for every window; 50 ms stands in for the hundreds of
        milliseconds a real installation measured.  Dispatch answers with its
        own revision, and the publish it asked for happens somewhere else.
        """

        core = CoreStore(domains=[MemoryDomain("runtime", {"choice": "system"})])
        core.snapshot()
        published = threading.Event()
        publisher_threads: list[threading.Thread] = []

        def slow_emit(snapshot: object | None = None) -> None:
            time.sleep(0.05)
            publisher_threads.append(threading.current_thread())
            published.set()

        with mock.patch.object(core, "_emit", slow_emit):
            started = time.perf_counter()
            answer = core.dispatch(
                {"domain": "runtime", "type": "set", "payload": {"choice": "en"}}
            )
            elapsed = time.perf_counter() - started
            self.assertLess(elapsed, 0.1, "dispatch waited for its own event to be published")
            self.assertIn("revision", answer)
            self.assertTrue(published.wait(2.0), "the commit never published its event")
            self.assertIsNot(publisher_threads[-1], threading.current_thread())

    def test_emit_coalesces_burst(self) -> None:
        """Three revisions inside one window are one event."""

        core = CoreStore(domains=[MemoryDomain("runtime", {"choice": "system"})])
        events: list[dict[str, object]] = []
        unsubscribe = core.subscribe(events.append)
        self.addCleanup(unsubscribe)

        core._request_emit()
        core._request_emit()
        core._request_emit()
        core._emitter.flush()

        self.assertEqual(1, len(events), "the burst produced one event per revision")
        # The window thread wakes after a flush that already answered the
        # request; it must not publish the same revision a second time.
        time.sleep(0.1)
        self.assertEqual(1, len(events))
        self.assertEqual(core.revision, events[0]["revision"])

    def test_dispatch_response_does_not_project(self) -> None:
        """The response carries a revision, not a rebuilt projection."""

        core = CoreStore(domains=[MemoryDomain("runtime", {"choice": "system"})])
        # What a window does before it edits: the store holds a projection, so
        # the mutation scope has nothing to publish on its own.
        core.snapshot()
        events: list[dict[str, object]] = []
        unsubscribe = core.subscribe(events.append)
        self.addCleanup(unsubscribe)

        with mock.patch.object(
            core, "_project_domains", side_effect=core._project_domains
        ) as project:
            core.dispatch({"domain": "runtime", "type": "set", "payload": {"choice": "en"}})
            self.assertEqual(0, project.call_count, "the dispatch response projected the store")

    def test_patch_contains_upsert(self) -> None:
        """An added provider travels as its own row, not as the projection.

        This is the payload a window pays for an ``add``: the first event is
        still the full state (a subscription starts from nothing), and every
        event after it names only what moved.
        """

        with tempfile.TemporaryDirectory() as directory:
            core = CoreStore(domains=[ProvidersModelsDomain(Path(directory) / "config.yaml")])
            events: list[dict[str, object]] = []
            unsubscribe = core.subscribe(events.append)
            self.addCleanup(unsubscribe)

            core._emit()
            self.assertEqual("snapshot", events[0]["event"])

            _dispatch_provider_add(core)
            _wait_for_events(core, events, 2)

            event = events[-1]
            self.assertEqual("patch", event["event"])
            self.assertEqual(["providers_models"], event["domains"])
            upserts = [op for op in event["ops"] if op["kind"] == "upsert"]
            provider_upserts = [op for op in upserts if str(op.get("id", "")).startswith("provider:")]
            self.assertEqual(1, len(provider_upserts), f"the added provider was not named: {event['ops']}")
            self.assertEqual("provider:primary", provider_upserts[0]["id"])
            self.assertEqual("primary", provider_upserts[0]["value"]["name"])
            self.assertEqual(1, len(upserts))
            self.assertEqual("public-route", provider_upserts[0]["value"]["models"][0]["model_name"])
            # The action summary beside them is the answer to the action, not
            # the domain's projection (see ``test_patch_stays_small_at_scale``),
            # so the patch is the rows plus the envelope.
            payload = json.dumps(event, separators=(",", ":")).encode("utf-8")
            ops = json.dumps(event["ops"], separators=(",", ":")).encode("utf-8")
            self.assertLess(len(ops), 4 * 1024, f"the add ops are {len(ops)} bytes")
            self.assertLess(len(payload), 6 * 1024, f"the add patch is {len(payload)} bytes")

    def test_a_model_add_carries_the_context_entry_beside_the_row(self) -> None:
        """The registry table is keyed by name, so no entity op can name it.

        A window that applied only the row ops kept the table it had, and a
        model Core had just added drew 无 for its public context until some
        unrelated read replaced the whole state.  The entry travels beside the
        row, and it is the one entry that changed rather than the table.
        """

        with tempfile.TemporaryDirectory() as directory:
            core = CoreStore(domains=[ProvidersModelsDomain(Path(directory) / "config.yaml")])
            events: list[dict[str, object]] = []
            unsubscribe = core.subscribe(events.append)
            self.addCleanup(unsubscribe)
            core._emit()
            _dispatch_provider_add(core)
            _wait_for_events(core, events, 2)

            core.dispatch(
                {
                    "domain": "providers_models",
                    "type": "model.add",
                    "payload": {
                        "provider_id": "primary",
                        "model": {"name": "added-route", "upstream_model": "openai/added-route"},
                    },
                }
            )
            _wait_for_events(core, events, 3)
            event = events[-1]
            self.assertEqual("patch", event["event"])
            fields = event["domain_fields"]["providers_models"]
            self.assertEqual({"added-route"}, set(fields["model_contexts"]))
            self.assertEqual(500000, fields["model_contexts"]["added-route"]["context_window"])
            self.assertLess(
                len(json.dumps(fields["model_contexts"], separators=(",", ":")).encode("utf-8")),
                512,
                "the table was carried whole instead of the entry that moved",
            )

    def test_patch_stays_small_at_scale(self) -> None:
        """An add carries the rows it moved, not a second copy of the domain.

        A domain's dispatch answers with its whole projection, and storing
        that verbatim put the projection into ``action_summaries`` too.  At
        fourteen providers one ``provider.add`` patch measured 24.7 KB, of
        which 21.9 KB was that slot, so the incremental channel had become
        nearly as expensive as a snapshot.  The slot now keeps only the keys a
        client reads, and this is the ceiling that keeps it that way.
        """

        with tempfile.TemporaryDirectory() as directory:
            core = CoreStore(domains=[ProvidersModelsDomain(Path(directory) / "config.yaml")])
            events: list[dict[str, object]] = []
            unsubscribe = core.subscribe(events.append)
            self.addCleanup(unsubscribe)
            core._emit()

            for index in range(14):
                core.dispatch(
                    {
                        "domain": "providers_models",
                        "type": "provider.add",
                        "payload": {
                            "provider": {
                                "name": f"provider-{index:02d}",
                                "api_base": f"https://provider-{index:02d}.example.test/v1",
                                "models": [
                                    {
                                        "model_name": f"public-route-{index:02d}",
                                        "litellm_model": f"openai/upstream-route-{index:02d}",
                                    }
                                ],
                            }
                        },
                    }
                )
                _wait_for_events(core, events, index + 2)

            event = events[-1]
            self.assertEqual("patch", event["event"])
            # The wizard needs the new editor id. Each add changes that id,
            # but its summary must never carry another copy of the row.
            for added in (events[1], event):
                self.assertEqual("patch", added["event"])
                row, = added["ops"]
                self.assertEqual(
                    {"providers_models": {"operation_summary": {
                        "operation": "provider_add", "provider_id": row["value"]["editor_id"],
                    }}},
                    added["action_summaries"],
                )
            payload = json.dumps(event, separators=(",", ":")).encode("utf-8")
            self.assertLess(len(payload), 4 * 1024, f"the add patch is {len(payload)} bytes at 14 providers")

    def test_action_summary_keeps_operation_summary(self) -> None:
        """The named operation a pane reads survives the trim.

        ``providers_models`` actions that answer a question put it in
        ``operation_summary``; a window reads that sub-object, never the
        projection the trim removed.
        """

        class ModelListResponse:
            status = 200

            def read(self, _limit: int) -> bytes:
                return b'{"data":[{"id":"model-a"}]}'

            def __enter__(self) -> "ModelListResponse":
                return self

            def __exit__(self, _type: object, _value: object, _traceback: object) -> bool:
                return False

        class ModelListOpener:
            def open(self, _request: object, *, timeout: float) -> ModelListResponse:
                del timeout
                return ModelListResponse()

        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.yaml"
            config.write_text(
                "providers:\n"
                "  openrouter:\n"
                "    api_base: https://openrouter.ai/api/v1\n"
                "    api_keys:\n"
                "      - name: r\n"
                "        value: synthetic-openrouter-key\n"
                "model_list: []\n",
                encoding="utf-8",
            )
            providers = ProvidersModelsDomain(config)
            core = CoreStore(domains=[providers])
            provider_id = providers.snapshot()["providers"][0]["id"]
            with mock.patch(
                "young_router.core.domains.providers_models.isolated_http_opener",
                return_value=ModelListOpener(),
            ):
                staged = core.dispatch(
                    {
                        "domain": "providers_models",
                        "type": "providers.fetch_models",
                        "payload": {"provider_id": provider_id, "api_key_name": "r"},
                    },
                    expected_revision=core.revision,
                )

            summary = core._last_actions["providers_models"]["operation_summary"]
            self.assertEqual(staged["action_summary"], summary)
            self.assertEqual("fetch_models", summary["operation"])
            self.assertEqual(["model-a"], summary["models"])
            # The slot is the answer, not a second projection.
            self.assertEqual({"operation_summary"}, set(core._last_actions["providers_models"]))
            self.assertNotIn("providers", core.snapshot()["action_summaries"]["providers_models"])

    def test_action_summary_keeps_relay_fields(self) -> None:
        """A relay detection still reads from the shared slot.

        The detection answer names no operation, so the trim has to keep the
        type (and the confidence that belongs to it) by name rather than
        assuming every relay action answers with ``operation_summary``.
        """

        class ProbeClient:
            def probe(self, _origin: str, _path: str) -> tuple[int, dict[str, object]]:
                return 200, {"success": True, "data": {"system_name": "TKEN"}}

        with tempfile.TemporaryDirectory() as directory:
            core = CoreStore(domains=[RelayAccountsDomain(directory, http_client=ProbeClient())])
            staged = core.dispatch(
                {
                    "domain": "relay_accounts",
                    "type": "account.detect_type",
                    "payload": {"origin": "https://relay.example.test"},
                },
                expected_revision=core.revision,
            )

            self.assertEqual("newapi", staged["action_summary"]["detected_type"])
            slot = core.snapshot()["action_summaries"]["relay_accounts"]
            self.assertEqual("newapi", slot["detected_type"])
            self.assertEqual("high", slot["confidence"])
            self.assertNotIn("accounts", slot)
            self.assertNotIn("stations", slot)

    def test_deleting_a_provider_does_not_remove_a_siblings_identical_model_id(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            domain = ProvidersModelsDomain(Path(directory) / "config.yaml")
            first = {"id": "first", "models": [{"id": "same", "provider": "first"}]}
            other = {"id": "other", "models": [{"id": "same", "provider": "other"}]}
            before = {"providers": [first, other]}
            changes = domain.diff(before, {"providers": [other]})
            self.assertEqual([("remove", "provider:first")], [(op.kind, op.id) for op in changes])
            emptied = {**first, "models": []}
            changes = domain.diff(before, {"providers": [emptied, other]})
            self.assertEqual([("upsert", "provider:first", emptied)], [(op.kind, op.id, op.value) for op in changes])

    def test_patch_contains_remove(self) -> None:
        """A deleted row is named, so no window keeps drawing it."""

        with tempfile.TemporaryDirectory() as directory:
            core = CoreStore(domains=[ProvidersModelsDomain(Path(directory) / "config.yaml")])
            events: list[dict[str, object]] = []
            unsubscribe = core.subscribe(events.append)
            self.addCleanup(unsubscribe)

            core._emit()
            _dispatch_provider_add(core)
            _wait_for_events(core, events, 2)
            core.dispatch(
                {
                    "domain": "providers_models",
                    "type": "provider.delete",
                    "payload": {"provider_id": "primary"},
                }
            )
            _wait_for_events(core, events, 3)

            event = events[-1]
            self.assertEqual("patch", event["event"])
            removed = [op for op in event["ops"] if op["kind"] == "remove"]
            self.assertIn("provider:primary", [op.get("id") for op in removed])
            self.assertNotIn("value", removed[0], "a removed row still carried a value")

    def test_patch_carries_changed_drafts(self) -> None:
        """A staged edit travels with the dirty flag that stages it.

        The pane decides whether to auto-apply, flush on close, or ask before
        discarding on ``snapshot.drafts``.  A patch that described only the
        domain left that flag at ``dirty: false``, so a window closed over
        unsaved changes without a word.
        """

        core, events = self._baseline()
        self.assertIs(False, events[0]["snapshot"]["drafts"]["runtime"]["dirty"])

        core.dispatch({"domain": "runtime", "type": "set", "payload": {"choice": "en"}})
        _wait_for_events(core, events, 2)

        event = events[-1]
        self.assertEqual("patch", event["event"])
        self.assertIn("drafts", event, "the patch left the staged draft out")
        self.assertEqual(core.snapshot()["drafts"], event["drafts"])
        self.assertIs(True, event["drafts"]["runtime"]["dirty"])

    def test_patch_omits_unchanged_top_level(self) -> None:
        """A field that did not move is absent, not restated.

        Carrying every top-level field on every patch would make each event a
        snapshot with ops attached, which is the size this channel exists to
        avoid.
        """

        core, events = self._baseline()
        core.dispatch({"domain": "runtime", "type": "set", "payload": {"choice": "en"}})
        _wait_for_events(core, events, 2)
        # The draft is already staged and its baseline already recorded, so this
        # second edit moves the domain's own state and nothing about staging.
        core.dispatch({"domain": "runtime", "type": "set", "payload": {"choice": "zh"}})
        _wait_for_events(core, events, 3)

        event = events[-1]
        self.assertEqual("patch", event["event"])
        self.assertIn("drafts", events[-2], "the first edit staged nothing")
        self.assertNotIn("drafts", event, "an unchanged draft was carried anyway")
        self.assertNotIn("disk", event)
        self.assertNotIn("service", event)

    def test_patch_client_state_matches_snapshot(self) -> None:
        """The guard: a window that applies the patch holds the real state.

        One dispatch at a time, the patched copy must equal the projection the
        store answers with, every top-level field included.  Asserting the ops
        alone let a patch omit ``drafts`` and ``action_summaries`` while the
        suite stayed green, so the reader believed a state the store had left.
        """

        core, events = self._baseline()
        client = copy.deepcopy(events[0]["snapshot"])
        for choice in ("en", "zh"):
            core.dispatch({"domain": "runtime", "type": "set", "payload": {"choice": choice}})
            _wait_for_events(core, events, len(events) + 1)
            event = events[-1]
            self.assertEqual("patch", event["event"])
            client = _apply_patch(client, event)
            self.assertEqual(core.snapshot(), client, f"the patched copy diverged after {choice}")

        # An Apply is the other shape: it moves the draft back to clean and
        # leaves the action summary alone, so one event has to carry the first
        # and omit the second.
        core.apply(domain="runtime", revision=core.revision)
        _wait_for_events(core, events, len(events) + 1)
        event = events[-1]
        self.assertEqual("patch", event["event"])
        self.assertIn("drafts", event)
        self.assertNotIn("action_summaries", event, "an unchanged action summary was carried anyway")
        client = _apply_patch(client, event)
        self.assertEqual(core.snapshot(), client, "the patched copy diverged after the Apply")
        self.assertIs(False, client["drafts"]["runtime"]["dirty"])

    def test_a_patch_published_from_a_lagging_view_names_the_projection(self) -> None:
        """A patch is labelled by the state its ops describe, not by the head.

        The emitter can run while another thread holds the projection lane, so
        the state it publishes is the last committed projection under a newer
        head.  Labelling that diff with the head told a window its copy was at a
        revision the ops had never reached; the next patch then chained from
        that label.  The event's ``revision`` is the projection's, and the head
        stays in the snapshot's own ``revision``.
        """

        core, events = self._baseline()
        committed = core.revision
        with mock.patch.object(core._emitter, "request", lambda: None):
            core.dispatch({"domain": "runtime", "type": "set", "payload": {"choice": "en"}})
            changed = core.snapshot()
            self.assertEqual(changed["revision"], changed["projected_revision"])
            projection = changed["revision"]
            # A live projection advances the head without a new assembly.
            core._advance_projection_revision()
            head = core.revision
            self.assertLess(projection, head)

            entered = threading.Event()
            release = threading.Event()

            def hold_projection() -> None:
                with core._projection_scope():
                    entered.set()
                    release.wait(10.0)

            holder = threading.Thread(target=hold_projection, name="foreign-projection", daemon=True)
            holder.start()
            self.assertTrue(entered.wait(2.0), "the projection lane was never held")
            try:
                core._emit()
            finally:
                release.set()
                holder.join(timeout=5.0)

        self.assertEqual(1, len(events) - 1, "the held projection published no event")
        event = events[-1]
        self.assertEqual("patch", event["event"])
        self.assertEqual(committed, event["base_revision"])
        self.assertEqual(projection, event["revision"], "the patch was labelled with the head")
        self.assertLess(event["revision"], head)

    def test_patch_carries_service_row_when_it_moves(self) -> None:
        """The service row moves without a revision, so a patch cannot skip it.

        A restart publishes ``starting``/``running`` outside the revision the
        windows key on.  When the next patch arrives it is the only event that
        can carry the row, and a menu bar left on 启动中 is what its absence
        looks like.
        """

        core, events = self._baseline()
        core._set_service_from_result({"state": "running", "port": 4001}, increment=False)
        core.dispatch({"domain": "runtime", "type": "set", "payload": {"choice": "en"}})
        _wait_for_events(core, events, 2)

        event = events[-1]
        self.assertEqual("patch", event["event"])
        self.assertIn("service", event, "the patch left the moved service row out")
        self.assertEqual(core.snapshot()["service"], event["service"])
        self.assertEqual({"state": "running", "port": 4001}, event["service"])

    def test_patch_base_revision_chain(self) -> None:
        """Each patch starts where the previous one ended."""

        core = CoreStore(domains=[MemoryDomain("runtime", {"choice": "system"})])
        events: list[dict[str, object]] = []
        unsubscribe = core.subscribe(events.append)
        self.addCleanup(unsubscribe)

        core._emit()
        for choice in ("en", "zh"):
            core.dispatch({"domain": "runtime", "type": "set", "payload": {"choice": choice}})
            _wait_for_events(core, events, len(events) + 1)

        snapshot, first, second = events[0], events[1], events[2]
        self.assertEqual("snapshot", snapshot["event"])
        self.assertEqual(snapshot["revision"], first["base_revision"])
        self.assertEqual(first["revision"], second["base_revision"])
        self.assertEqual(core.revision, second["revision"])

    def test_overflow_resync(self) -> None:
        """A queue that cannot hold an event answers with a resync marker.

        Dropping the oldest event silently left a window applying patches on a
        revision it never reached.  The queue now refuses the event, marks the
        subscription, and the next read of it answers ``resync`` so the window
        can read the whole state instead.
        """

        core = CoreStore(domains=[MemoryDomain("runtime", {"choice": "system"})])
        server = CoreIPCServer(core)
        endpoint = server.start()
        self.addCleanup(server.stop)
        client = CoreIPCClient(endpoint, server.bootstrap_token)
        self.addCleanup(client.close)
        session = client._session_token
        subscription_id = server._new_subscription(session)
        queued = {"protocol_version": 1, "event": "patch", "revision": 0, "ops": []}
        for _ in range(MAX_EVENTS):
            server._publish(queued)
        with server._lock:
            subscription = server._subscriptions[subscription_id]
        self.assertEqual(MAX_EVENTS, subscription.queue.qsize())

        # The queue is full: the new patch is refused, not swapped in for the
        # oldest one, and the subscription is marked for a full read.
        server._publish(queued)
        self.assertEqual(MAX_EVENTS, subscription.queue.qsize(), "a queued event was dropped")
        self.assertTrue(subscription.needs_resync)

        event = server.next_event(subscription_id, session_token=session, timeout=0)
        assert event is not None
        self.assertEqual("resync", event["event"])
        self.assertEqual(core.revision, event["revision"])
        self.assertFalse(subscription.needs_resync)
        self.assertEqual(0, subscription.queue.qsize(), "stale events survived the resync")

        # The subscription is usable again after the read it was owed.
        server._publish({**queued, "event": "snapshot"})
        following = server.next_event(subscription_id, session_token=session, timeout=0)
        assert following is not None
        self.assertEqual("snapshot", following["event"])

    def test_job_survives_state_queue_overflow(self) -> None:
        """A probe result remains readable when patch delivery needs resync."""

        core = CoreStore(domains=[MemoryDomain("runtime", {"choice": "system"})])
        server = CoreIPCServer(core)
        endpoint = server.start()
        self.addCleanup(server.stop)
        client = CoreIPCClient(endpoint, server.bootstrap_token)
        self.addCleanup(client.close)
        session = client._session_token
        subscription_id = server._new_subscription(session)
        patch = {"protocol_version": 1, "event": "patch", "revision": 0, "ops": []}
        for _ in range(MAX_EVENTS):
            server._publish(patch)
        server._publish({
            "protocol_version": 1,
            "event": "job",
            "job_id": "probe-1",
            "state": "done",
            "revision": 1,
        })
        server._publish(patch)

        event = server.next_event(subscription_id, session_token=session, timeout=0)
        self.assertIsNotNone(event)
        self.assertEqual("job", event["event"])
        self.assertEqual("probe-1", event["job_id"])
        self.assertTrue(server._subscriptions[subscription_id].needs_resync)


class CoalescingEmitterTests(unittest.TestCase):
    def test_the_window_is_capped(self) -> None:
        """A caller may slow publishing down, but not past the ceiling."""

        emitter = CoalescingEmitter(lambda: None, window_seconds=5.0)
        self.assertEqual(MAX_WINDOW_SECONDS, emitter._window)
        self.addCleanup(emitter.stop)
        with self.assertRaises(ValueError):
            CoalescingEmitter(lambda: None, window_seconds=-0.001)

    def test_stop_publishes_what_the_last_request_left_pending(self) -> None:
        """A quit that lands right after a commit still sends that commit."""

        sent: list[int] = []
        emitter = CoalescingEmitter(lambda: sent.append(1), window_seconds=30.0)
        emitter.request()
        emitter.stop()
        self.assertEqual([1], sent)

        # A stopped emitter publishes nothing on its own, and does not restart.
        emitter.request()
        time.sleep(0.05)
        self.assertEqual([1], sent)


class FailedPublishTests(unittest.TestCase):
    """An event whose send raised is still owed to the next reader.

    The emitter claims a burst before it sends it, which is what keeps two
    publishers from splitting one burst in half.  Claiming it *instead* of
    sending it -- what happened when the send raised -- lost the event with
    nothing anywhere stating it, so every window kept the state from before a
    commit that had already landed.
    """

    def test_a_send_that_raised_is_published_by_the_next_request(self) -> None:
        from young_router.core.emitter import CoalescingEmitter

        attempts: list[int] = []

        def send() -> None:
            attempts.append(1)
            if len(attempts) == 1:
                raise RuntimeError("the projection failed")

        emitter = CoalescingEmitter(send)
        self.addCleanup(emitter.stop)
        emitter.request()
        emitter.flush()
        self.assertEqual(1, len(attempts))
        # No new request arrives: the batch the failed send claimed is still
        # owed, and the next flush publishes it.
        emitter.flush()
        self.assertEqual(2, len(attempts))



if __name__ == "__main__":
    unittest.main()
