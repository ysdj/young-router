from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

from hook_test_utils import *

from young_router import runtime_store


def _deployment(deployment_id: str, order: float = 0.1) -> dict:
    return {
        "model_name": "default-chat",
        "litellm_params": {
            "model": "openai/vendor-chat",
            "api_base": f"https://{deployment_id}.example.test/v1",
            "order": order,
        },
        "model_info": {
            "id": deployment_id,
            "provider": "unknown-provider",
            "api_key_name": "r-cheap",
        },
        "default_params": {"model": "openai/vendor-chat"},
    }


class SessionAffinityIdTests(HookTestCase):
    def test_extracts_first_session_like_id(self) -> None:
        hooks, _ = load_hook_module()
        request = {
            "proxy_server_request": {"headers": {"session_id": "sess-123"}},
            "input": "hi",
        }
        self.assertEqual(
            hooks._request_session_affinity_id(request),
            "sess-123",
        )
        metadata_request = {
            "litellm_metadata": {"thread_id": "thread-abc"},
        }
        self.assertEqual(
            hooks._request_session_affinity_id(metadata_request),
            "thread-abc",
        )
        self.assertIsNone(hooks._request_session_affinity_id({"model": "m"}))
        self.assertIsNone(hooks._request_session_affinity_id(None))

    def test_prompt_cache_key_is_a_fallback_session_id(self) -> None:
        hooks, _ = load_hook_module()
        self.assertEqual(
            "pi-thread-1",
            hooks._request_session_affinity_id({"prompt_cache_key": "pi-thread-1"}),
        )


class SessionAffinityRecordingTests(HookTestCase):
    def test_only_explicitly_rejected_signed_items_are_skipped_on_the_same_route(self):
        hooks, _ = load_hook_module()
        replay = hooks._responses_request_module
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "session-deployment-affinity.json"
            self.set_env(hooks._SESSION_DEPLOYMENT_AFFINITY_FILE_ENV, str(path))
            signed = {"type": "reasoning", "id": "old", "encrypted_content": "opaque"}
            kept = [
                {"type": "function_call", "call_id": "c", "name": "read", "arguments": "{}"},
                {"type": "function_call_output", "call_id": "c", "output": "ok"},
                {**signed, "id": "current"}, {**signed, "id": "boundary"},
                {"type": "reasoning", "id": "plain", "summary": []},
            ]
            request = {
                "model": "public", "model_info": {"id": "dep-a"},
                "proxy_server_request": {"headers": {"session-id": "test"}},
                "input": [signed, *kept],
            }
            change = {"type": "reasoning", "id": "old", "action": "removed", "reason": "organization_mismatch"}
            response = {"input_transformations": [
                change, {**change, "id": "boundary", "reason": "turn_boundary"},
                {**change, "id": "plain"}, {**change, "id": "absent"},
                {**change, "id": "current", "action": "kept"},
            ]}
            self.assertIsNone(replay._without_rejected_reasoning(request))
            replay._record_reasoning_replay(request, response)
            attempt = {**request, "model": "upstream", "metadata": {"model_group": "public"}}
            hooks._record_session_deployment_affinity(attempt)
            self.assertEqual(kept, replay._without_rejected_reasoning(attempt)["input"])
            self.assertEqual([signed, *kept], request["input"])
            self.assertEqual(["old"], next(iter(runtime_store.read_document(path).values()))["rejected_reasoning"])
            for change in ({"model": "other"}, {"model_info": {"id": "dep-b"}},
                           {"proxy_server_request": {"headers": {"session-id": "other"}}}):
                self.assertIsNone(replay._without_rejected_reasoning({**request, **change}))

    def test_record_and_lookup_via_shared_file(self) -> None:
        hooks, _ = load_hook_module()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "session-deployment-affinity.json"
            self.set_env(hooks._SESSION_DEPLOYMENT_AFFINITY_FILE_ENV, str(path))

            request = {
                "proxy_server_request": {"headers": {"session_id": "sess-123"}},
                "model_info": {"id": "dep-a"},
                "metadata": {"model_group": "default-chat"},
            }
            hooks._record_session_deployment_affinity(request)

            self.assertTrue(runtime_store.has_document(path))
            payload = runtime_store.read_document(path)
            self.assertEqual(len(payload), 1)
            entry = next(iter(payload.values()))
            self.assertEqual(entry["deployment_id"], "dep-a")

            self.assertEqual(
                hooks._session_affinity_entry(request, "default-chat").get("deployment_id"),
                "dep-a",
            )

    def test_record_skips_without_session_or_deployment(self) -> None:
        hooks, _ = load_hook_module()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "session-deployment-affinity.json"
            self.set_env(hooks._SESSION_DEPLOYMENT_AFFINITY_FILE_ENV, str(path))

            hooks._record_session_deployment_affinity(
                {"model_info": {"id": "dep-a"}, "metadata": {"model_group": "g"}}
            )
            hooks._record_session_deployment_affinity(
                {"proxy_server_request": {"headers": {"session_id": "s"}}, "metadata": {"model_group": "g"}}
            )
            self.assertFalse(path.exists())

    def test_lookup_is_scoped_to_model_group(self) -> None:
        hooks, _ = load_hook_module()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "session-deployment-affinity.json"
            self.set_env(hooks._SESSION_DEPLOYMENT_AFFINITY_FILE_ENV, str(path))

            request = {
                "proxy_server_request": {"headers": {"session_id": "sess-123"}},
                "model_info": {"id": "dep-a"},
                "metadata": {"model_group": "default-chat"},
            }
            hooks._record_session_deployment_affinity(request)

            self.assertIsNone(
                hooks._session_affinity_entry(request, "other-model").get("deployment_id")
            )

    def test_pruning_drops_stale_entries(self) -> None:
        hooks, _ = load_hook_module()
        now = 1000.0
        entries = {
            "old": {"deployment_id": "dep-old", "updated_at": now - hooks._SESSION_DEPLOYMENT_AFFINITY_TTL_SECONDS - 1},
            "fresh": {"deployment_id": "dep-fresh", "updated_at": now - 10},
        }
        pruned = hooks._prune_session_affinity_entries(entries, now)
        self.assertEqual(set(pruned), {"fresh"})

        cap = hooks._SESSION_DEPLOYMENT_AFFINITY_MAX_ENTRIES
        capped = {
            f"k{i}": {"deployment_id": f"dep-{i}", "updated_at": float(i)}
            for i in range(cap + 10)
        }
        pruned = hooks._prune_session_affinity_entries(capped, now)
        self.assertEqual(len(pruned), cap)
        self.assertIn(f"k{cap + 9}", pruned)
        self.assertNotIn("k0", pruned)

        # A timestamp that cannot be a time reads as 0 instead of raising out
        # of every read and write, which used to poison the whole map.
        poisoned = {
            "broken": {"deployment_id": "dep-broken", "updated_at": "not-a-time"},
            "none": {"deployment_id": "dep-none", "updated_at": None},
            "fresh": {"deployment_id": "dep-fresh", "updated_at": now - 10},
        }
        pruned = hooks._prune_session_affinity_entries(poisoned, now)
        self.assertEqual(set(pruned), {"fresh"})


class SessionAffinityFilterTests(HookTestCase):
    def _request(self) -> dict:
        return {
            "proxy_server_request": {"headers": {"session_id": "sess-123"}},
            "model": "default-chat",
            "stream": True,
        }

    def test_repeated_rejection_of_own_output_yields_to_a_healthy_responses_peer(self):
        hooks, _ = load_hook_module()
        replay = hooks._responses_request_module
        with tempfile.TemporaryDirectory() as directory:
            self.set_env(hooks._SESSION_DEPLOYMENT_AFFINITY_FILE_ENV, str(Path(directory) / "state.json"))
            first, peer = _deployment("first", 0), _deployment("peer", 1)
            for route in (first, peer):
                route["model_info"]["upstream_url_surface"] = "openai/responses"
            request = {**self._request(), "model_info": first["model_info"], "input": []}
            def choose(routes):
                return hooks._with_session_deployment_affinity(routes, request, "default-chat")[0]

            for i in range(3):
                item = {"type": "reasoning", "id": f"r{i}", "encrypted_content": "opaque"}
                response = {"output": [item], "input_transformations": [{
                    "type": "reasoning", "id": f"r{i-1}", "action": "removed", "reason": "end_user_mismatch",
                }]}
                replay._record_reasoning_replay(request, response)
                hooks._record_session_deployment_affinity(request)
                request["input"].append(item)
                self.assertEqual([first if i < 2 else peer], choose([first, peer]))
            self.assertEqual([first], choose([first]))
            self.assertEqual([first], choose([first, _deployment("chat", 1)]))
            request["model_info"] = peer["model_info"]
            self.assertIsNone(replay._without_rejected_reasoning(request))
            hooks._record_session_deployment_affinity(request)
            self.assertEqual([peer], choose([first, peer]))

    def test_narrows_candidates_to_sticky_deployment(self) -> None:
        hooks, _ = load_hook_module()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "session-deployment-affinity.json"
            self.set_env(hooks._SESSION_DEPLOYMENT_AFFINITY_FILE_ENV, str(path))
            hooks._record_session_deployment_affinity(
                {
                    "proxy_server_request": {"headers": {"session_id": "sess-123"}},
                    "model_info": {"id": "dep-b"},
                    "metadata": {"model_group": "default-chat"},
                }
            )

            candidates, sticky, applied = hooks._with_session_deployment_affinity(
                [_deployment("dep-a"), _deployment("dep-b"), _deployment("dep-c")],
                self._request(),
                "default-chat",
            )
            self.assertTrue(applied)
            self.assertEqual(sticky, "dep-b")
            self.assertEqual(len(candidates), 1)
            self.assertEqual(candidates[0]["model_info"]["id"], "dep-b")

    def test_higher_order_sticky_deployment_does_not_hide_lowest_order(self) -> None:
        hooks, _ = load_hook_module()
        with tempfile.TemporaryDirectory() as directory:
            self.set_env(
                hooks._SESSION_DEPLOYMENT_AFFINITY_FILE_ENV,
                str(Path(directory) / "session-deployment-affinity.json"),
            )
            hooks._record_session_deployment_affinity(
                {
                    "proxy_server_request": {"headers": {"session_id": "sess-123"}},
                    "model_info": {"id": "dep-sticky"},
                    "metadata": {"model_group": "default-chat"},
                }
            )
            candidates = [
                _deployment("dep-sticky", order=2),
                _deployment("dep-preferred", order=1),
            ]

            unchanged, sticky, applied = hooks._with_session_deployment_affinity(
                candidates,
                self._request(),
                "default-chat",
            )
            self.assertFalse(applied)
            self.assertEqual(sticky, "dep-sticky")
            self.assertEqual(unchanged, candidates)

    def test_cache_bound_replay_keeps_a_higher_order_sticky_deployment(self) -> None:
        hooks, _ = load_hook_module()
        with tempfile.TemporaryDirectory() as directory:
            self.set_env(
                hooks._SESSION_DEPLOYMENT_AFFINITY_FILE_ENV,
                str(Path(directory) / "session-deployment-affinity.json"),
            )
            hooks._record_session_deployment_affinity(
                {
                    "proxy_server_request": {"headers": {"session_id": "sess-123"}},
                    "model_info": {"id": "dep-sticky"},
                    "metadata": {"model_group": "default-chat"},
                }
            )
            request = self._request()
            request["prompt_cache_key"] = "sess-123"
            candidates, sticky, applied = hooks._with_session_deployment_affinity(
                [_deployment("dep-sticky", order=2), _deployment("dep-preferred", order=1)],
                request,
                "default-chat",
            )
            self.assertTrue(applied)
            self.assertEqual(sticky, "dep-sticky")
            self.assertEqual([candidates[0]["model_info"]["id"]], ["dep-sticky"])

    def test_a_signed_replay_follows_the_same_affinity_rule(self) -> None:
        """Affinity never reads the replay: cache is the only question it asks.

        Whether the body carries ``encrypted_content`` is a fact about the
        bytes, and a route that cannot decrypt it is answered by repairing the
        replay (``_strip_unreadable_encrypted_replay``), not by steering turns
        onto whichever route happened to sign them.
        """

        hooks, _ = load_hook_module()
        with tempfile.TemporaryDirectory() as directory:
            self.set_env(
                hooks._SESSION_DEPLOYMENT_AFFINITY_FILE_ENV,
                str(Path(directory) / "session-deployment-affinity.json"),
            )
            hooks._record_session_deployment_affinity(
                {
                    "proxy_server_request": {"headers": {"session_id": "sess-123"}},
                    "model_info": {"id": "dep-sticky"},
                    "metadata": {"model_group": "default-chat"},
                }
            )
            candidates = [
                _deployment("dep-sticky", order=2),
                _deployment("dep-preferred", order=1),
            ]
            request = self._request()
            request["input"] = [
                {"type": "reasoning", "encrypted_content": "gAAAA-signed"},
            ]

            unchanged, sticky, applied = hooks._with_session_deployment_affinity(
                candidates,
                request,
                "default-chat",
            )

            self.assertFalse(applied)
            self.assertEqual(sticky, "dep-sticky")
            self.assertEqual(unchanged, candidates)

    def test_a_chat_shaped_signed_replay_reads_no_content_either(self) -> None:
        hooks, _ = load_hook_module()
        with tempfile.TemporaryDirectory() as directory:
            self.set_env(
                hooks._SESSION_DEPLOYMENT_AFFINITY_FILE_ENV,
                str(Path(directory) / "session-deployment-affinity.json"),
            )
            hooks._record_session_deployment_affinity(
                {
                    "proxy_server_request": {"headers": {"session_id": "sess-123"}},
                    "model_info": {"id": "dep-sticky"},
                    "metadata": {"model_group": "default-chat"},
                }
            )
            request = self._request()
            request["messages"] = [
                {
                    "role": "user",
                    "content": [
                        {"type": "encrypted_content", "encrypted_content": "gAAAA-signed"}
                    ],
                }
            ]

            unchanged, sticky, applied = hooks._with_session_deployment_affinity(
                [
                    _deployment("dep-sticky", order=2),
                    _deployment("dep-preferred", order=1),
                ],
                request,
                "default-chat",
            )

            self.assertFalse(applied)
            self.assertEqual(sticky, "dep-sticky")
            self.assertEqual(len(unchanged), 2)

    def test_no_sticky_or_absent_sticky_keeps_candidates(self) -> None:
        hooks, _ = load_hook_module()
        with tempfile.TemporaryDirectory() as directory:
            self.set_env(
                hooks._SESSION_DEPLOYMENT_AFFINITY_FILE_ENV,
                str(Path(directory) / "session-deployment-affinity.json"),
            )
            original = [_deployment("dep-a"), _deployment("dep-b")]

            candidates, sticky, applied = hooks._with_session_deployment_affinity(
                original,
                self._request(),
                "default-chat",
            )
            self.assertFalse(applied)
            self.assertIsNone(sticky)
            self.assertEqual(candidates, original)

            hooks._record_session_deployment_affinity(
                {
                    "proxy_server_request": {"headers": {"session_id": "sess-123"}},
                    "model_info": {"id": "dep-gone"},
                    "metadata": {"model_group": "default-chat"},
                }
            )
            candidates, sticky, applied = hooks._with_session_deployment_affinity(
                original,
                self._request(),
                "default-chat",
            )
            self.assertFalse(applied)
            self.assertEqual(sticky, "dep-gone")
            self.assertEqual(candidates, original)

    def test_disabled_env_disables_narrowing(self) -> None:
        hooks, _ = load_hook_module()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "session-deployment-affinity.json"
            self.set_env(hooks._SESSION_DEPLOYMENT_AFFINITY_FILE_ENV, str(path))
            self.set_env(hooks._SESSION_DEPLOYMENT_AFFINITY_ENV, "0")
            hooks._record_session_deployment_affinity(
                {
                    "proxy_server_request": {"headers": {"session_id": "sess-123"}},
                    "model_info": {"id": "dep-b"},
                    "metadata": {"model_group": "default-chat"},
                }
            )

            candidates, sticky, applied = hooks._with_session_deployment_affinity(
                [_deployment("dep-a"), _deployment("dep-b")],
                self._request(),
                "default-chat",
            )
            self.assertFalse(applied)
            self.assertIsNone(sticky)
            self.assertEqual(len(candidates), 2)

    def test_single_candidate_is_unchanged(self) -> None:
        hooks, _ = load_hook_module()
        with tempfile.TemporaryDirectory() as directory:
            self.set_env(
                hooks._SESSION_DEPLOYMENT_AFFINITY_FILE_ENV,
                str(Path(directory) / "session-deployment-affinity.json"),
            )
            solo = _deployment("dep-a")
            hooks._record_session_deployment_affinity(
                {
                    "proxy_server_request": {"headers": {"session_id": "sess-123"}},
                    "model_info": {"id": "dep-a"},
                    "metadata": {"model_group": "default-chat"},
                }
            )
            candidates, sticky, applied = hooks._with_session_deployment_affinity(
                [solo],
                self._request(),
                "default-chat",
            )
            # A single candidate is returned untouched even when it is the
            # session's sticky deployment; claiming affinity applied would make
            # callers think it picked between routes.
            self.assertFalse(applied)
            self.assertIsNone(sticky)
            self.assertEqual(candidates, [solo])

            # Prove the recorded affinity is live: it does narrow a list that
            # actually offers a choice.
            narrowed, sticky, applied = hooks._with_session_deployment_affinity(
                [_deployment("dep-a"), _deployment("dep-b")],
                self._request(),
                "default-chat",
            )
            self.assertTrue(applied)
            self.assertEqual(sticky, "dep-a")
            self.assertEqual(len(narrowed), 1)
            self.assertEqual(narrowed[0]["model_info"]["id"], "dep-a")


class HookFilterSessionAffinityTests(HookTestCase):
    async def test_filter_deployments_applies_affinity_last(self) -> None:
        hooks, _ = load_hook_module()
        hook = hooks.YoungRouterHook()
        with tempfile.TemporaryDirectory() as directory:
            self.set_env(
                hooks._SESSION_DEPLOYMENT_AFFINITY_FILE_ENV,
                str(Path(directory) / "session-deployment-affinity.json"),
            )
            request_kwargs = {
                "proxy_server_request": {"headers": {"session_id": "sess-123"}},
                "model": "default-chat",
                "stream": True,
                "input": "hi",
            }
            hooks._record_session_deployment_affinity(
                {
                    "proxy_server_request": {"headers": {"session_id": "sess-123"}},
                    "model_info": {"id": "dep-b"},
                    "metadata": {"model_group": "default-chat"},
                }
            )

            filtered = await hook.async_filter_deployments(
                model="default-chat",
                healthy_deployments=[_deployment("dep-a"), _deployment("dep-b")],
                messages=None,
                request_kwargs=request_kwargs,
            )
            self.assertEqual(len(filtered), 1)
            self.assertEqual(filtered[0]["model_info"]["id"], "dep-b")

    async def test_filter_deployments_leaves_order_for_litellm_to_apply(self) -> None:
        hooks, _ = load_hook_module()
        hook = hooks.YoungRouterHook()
        with tempfile.TemporaryDirectory() as directory:
            self.set_env(
                hooks._SESSION_DEPLOYMENT_AFFINITY_FILE_ENV,
                str(Path(directory) / "session-deployment-affinity.json"),
            )
            request_kwargs = {
                "proxy_server_request": {"headers": {"session_id": "sess-123"}},
                "model": "default-chat",
                "stream": True,
                "input": "hi",
            }
            hooks._record_session_deployment_affinity(
                {
                    "proxy_server_request": {"headers": {"session_id": "sess-123"}},
                    "model_info": {"id": "dep-sticky"},
                    "metadata": {"model_group": "default-chat"},
                }
            )
            candidates = [
                _deployment("dep-sticky", order=2),
                _deployment("dep-preferred", order=1),
            ]

            filtered = await hook.async_filter_deployments(
                model="default-chat",
                healthy_deployments=candidates,
                messages=None,
                request_kwargs=request_kwargs,
            )
            self.assertEqual(filtered, candidates)

    async def test_sticky_deployment_in_cooldown_falls_back_to_peer(self) -> None:
        """Affinity never forces a cooled deployment: the peer wins instead."""

        hooks, _ = load_hook_module()
        hook = hooks.YoungRouterHook()
        self.set_env(hooks._DEPLOYMENT_COOLDOWN_FAILURES_ENV, "1")
        self.set_env(hooks._DEPLOYMENT_COOLDOWN_SECONDS_ENV, "300")
        with tempfile.TemporaryDirectory() as directory:
            self.set_env(
                hooks._DEPLOYMENT_COOLDOWN_FILE_ENV,
                str(Path(directory) / "deployment-cooldowns.json"),
            )
            self.set_env(
                hooks._SESSION_DEPLOYMENT_AFFINITY_FILE_ENV,
                str(Path(directory) / "session-deployment-affinity.json"),
            )
            session_headers = {"headers": {"session_id": "sess-123"}}

            # The session is sticky on dep-b, then dep-b starts failing.
            hooks._record_session_deployment_affinity(
                {
                    "proxy_server_request": session_headers,
                    "model_info": {"id": "dep-b"},
                    "metadata": {"model_group": "default-chat"},
                }
            )
            failure = RuntimeError("upstream peer failure")
            failure.status_code = 503
            hooks._mark_exception_for_deployment_failover(
                failure,
                {
                    "proxy_server_request": session_headers,
                    "model": "default-chat",
                    "litellm_params": _deployment("dep-b")["litellm_params"],
                    "model_info": {"id": "dep-b"},
                },
            )

            filtered = await hook.async_filter_deployments(
                model="default-chat",
                healthy_deployments=[_deployment("dep-a"), _deployment("dep-b")],
                messages=None,
                request_kwargs={
                    "proxy_server_request": session_headers,
                    "model": "default-chat",
                    "stream": True,
                    "input": "hi",
                },
            )
            self.assertEqual(len(filtered), 1)
            self.assertEqual(filtered[0]["model_info"]["id"], "dep-a")

            # Once the peer serves the session, affinity re-points to it, so
            # the next request sticks to the new warm cache, not the dead one.
            hooks._record_deployment_success_for_cooldown(
                {
                    "proxy_server_request": session_headers,
                    "model_info": {"id": "dep-a"},
                    "metadata": {"model_group": "default-chat"},
                }
            )
            candidates, sticky, applied = hooks._with_session_deployment_affinity(
                [_deployment("dep-a"), _deployment("dep-b")],
                {
                    "proxy_server_request": session_headers,
                    "model": "default-chat",
                    "stream": True,
                },
                "default-chat",
            )
            self.assertTrue(applied)
            self.assertEqual(sticky, "dep-a")
            self.assertEqual(len(candidates), 1)
            self.assertEqual(candidates[0]["model_info"]["id"], "dep-a")

    def test_route_failure_clears_affinity_before_cooldown_threshold(self) -> None:
        """One transient failure must release a conversation from its dead route."""

        hooks, _ = load_hook_module()
        self.set_env(hooks._DEPLOYMENT_COOLDOWN_FAILURES_ENV, "5")
        with tempfile.TemporaryDirectory() as directory:
            self.set_env(
                hooks._SESSION_DEPLOYMENT_AFFINITY_FILE_ENV,
                str(Path(directory) / "session-deployment-affinity.json"),
            )
            self.set_env(
                hooks._DEPLOYMENT_COOLDOWN_FILE_ENV,
                str(Path(directory) / "deployment-cooldowns.json"),
            )
            headers = {"headers": {"session_id": "sess-123"}}
            hooks._record_session_deployment_affinity(
                {
                    "proxy_server_request": headers,
                    "model_info": {"id": "dep-b"},
                    "metadata": {"model_group": "default-chat"},
                }
            )

            failure = RuntimeError("upstream returned 503")
            failure.status_code = 503
            hooks._mark_exception_for_deployment_failover(
                failure,
                {
                    "proxy_server_request": headers,
                    "model": "default-chat",
                    "litellm_params": _deployment("dep-b")["litellm_params"],
                    "model_info": {"id": "dep-b"},
                },
            )

            self.assertIsNone(
                hooks._session_affinity_entry(
                    {"proxy_server_request": headers}, "default-chat"
                ).get("deployment_id")
            )

    async def test_filter_deployments_without_affinity_keeps_all(self) -> None:
        hooks, _ = load_hook_module()
        hook = hooks.YoungRouterHook()
        with tempfile.TemporaryDirectory() as directory:
            self.set_env(
                hooks._SESSION_DEPLOYMENT_AFFINITY_FILE_ENV,
                str(Path(directory) / "session-deployment-affinity.json"),
            )
            filtered = await hook.async_filter_deployments(
                model="default-chat",
                healthy_deployments=[_deployment("dep-a"), _deployment("dep-b")],
                messages=None,
                request_kwargs={
                    "proxy_server_request": {"headers": {"session_id": "sess-new"}},
                    "model": "default-chat",
                    "stream": True,
                },
            )
            self.assertEqual(len(filtered), 2)

    async def test_success_recording_updates_affinity(self) -> None:
        hooks, _ = load_hook_module()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "session-deployment-affinity.json"
            self.set_env(hooks._SESSION_DEPLOYMENT_AFFINITY_FILE_ENV, str(path))

            hooks._record_deployment_success_for_cooldown(
                {
                    "proxy_server_request": {"headers": {"session_id": "sess-123"}},
                    "model_info": {"id": "dep-b"},
                    "metadata": {"model_group": "default-chat"},
                }
            )
            payload = runtime_store.read_document(path)
            entry = next(iter(payload.values()))
            self.assertEqual(entry["deployment_id"], "dep-b")


class AffinityTransientStateResetTests(HookTestCase):
    def test_reset_transient_routing_state_keeps_affinity_file(self) -> None:
        from young_router.core.operations import CoreServiceController

        with tempfile.TemporaryDirectory() as directory:
            controller = CoreServiceController(directory)
            affinity_path = controller.paths.affinity
            affinity_path.parent.mkdir(parents=True, exist_ok=True)
            affinity_path.write_text("{}", encoding="utf-8")

            controller.reset_transient_routing_state()
            self.assertTrue(affinity_path.exists())

    def test_runtime_env_exports_affinity_file(self) -> None:
        from young_router.core.operations import CoreServiceController

        with tempfile.TemporaryDirectory() as directory:
            controller = CoreServiceController(directory)
            environment = controller._runtime_env()
            self.assertEqual(
                str(controller.paths.affinity),
                environment["YOUNG_ROUTER_SESSION_DEPLOYMENT_AFFINITY_FILE"],
            )
