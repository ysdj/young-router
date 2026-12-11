from __future__ import annotations

from hook_test_utils import *

from young_router import runtime_store


def _request(
    *,
    call_type: str = "anthropic_messages",
    deployment_id: str = "fingerprint-deployment",
    route_key: str = "model=claude-opus-5-5 / provider=flux-code / key=claude",
) -> dict:
    return {
        "call_type": call_type,
        "model": "claude-opus-5-5",
        "max_tokens": 64,
        "messages": [{"role": "user", "content": "Reply OK"}],
        "model_info": {"id": deployment_id, "route_key": route_key},
    }


def _gate_error(message: str) -> Exception:
    error = Exception(message)
    error.status_code = 503
    return error


class ClientFingerprintMemoryTests(HookTestCase):
    def _state_path(self, hooks) -> Path:
        directory = tempfile.mkdtemp(prefix="client-fingerprint-")
        state_path = Path(directory) / "deployment-cooldowns.json"
        self.set_env(hooks._DEPLOYMENT_COOLDOWN_FILE_ENV, str(state_path))
        self.addCleanup(
            lambda: [
                module.clear()
                for module in (
                    hooks._client_fingerprint_module._MARKS,
                    hooks._PROTOCOL_FALLBACKS,
                )
                if hasattr(module, "clear")
            ]
        )
        return state_path

    async def test_only_a_client_gate_counts_as_one(self) -> None:
        hooks, _ = load_hook_module()
        self._state_path(hooks)

        gate = _gate_error(
            '{"error":{"message":"No available accounts: this group only allows '
            'Claude Code clients","type":"api_error"},"type":"error"}'
        )
        self.assertTrue(hooks._client_fingerprint_module.demands_client_identity(gate))

        # The same sentence carries a capacity answer; only the client clause
        # says the verdict is about who called, not about what is available.
        self.assertFalse(
            hooks._client_fingerprint_module.demands_client_identity(
                _gate_error('{"error":{"message":"No available accounts","type":"api_error"}}')
            )
        )
        self.assertFalse(
            hooks._client_fingerprint_module.demands_client_identity(
                _gate_error("invalid_request_error: messages: too many tokens")
            )
        )

    async def test_a_gate_is_remembered_for_the_route_for_the_configured_window(self) -> None:
        hooks, _ = load_hook_module()
        state_path = self._state_path(hooks)

        request = _request()
        self.assertTrue(
            hooks._client_fingerprint_module.remember(
                _gate_error("this group only allows Claude Code clients"), request
            )
        )
        marks = hooks._client_fingerprint_module._MARKS
        self.assertEqual(["id:fingerprint-deployment"], list(marks))
        state = marks["id:fingerprint-deployment"]
        self.assertEqual("claude-code", state["profile"])
        self.assertAlmostEqual(state["expires_at"] - state["detected_at"], 600.0, delta=2.0)

        payload = runtime_store.read_document(state_path)
        self.assertIn("client_fingerprint", payload)
        self.assertIn("id:fingerprint-deployment", payload["client_fingerprint"])

    async def test_later_attempts_carry_the_marks_the_caller_did_not_send(self) -> None:
        hooks, _ = load_hook_module()
        self._state_path(hooks)
        module = hooks._client_fingerprint_module

        request = _request()
        self.assertTrue(module.remember(_gate_error("only allows Claude Code clients"), request))

        marked = module.with_marks(request, anthropic_wire=True)
        self.assertIsNotNone(marked)
        assert marked is not None
        headers = marked["extra_headers"]
        self.assertEqual("claude-cli/2.1.309 (external, cli)", headers["User-Agent"])
        self.assertEqual("cli", headers["x-app"])
        self.assertIn("claude-code-20250219", headers["anthropic-beta"])
        self.assertTrue(marked["system"][0]["text"].startswith("x-anthropic-billing-header:"))
        self.assertTrue(json.loads(marked["metadata"]["user_id"])["device_id"])

        # The caller's own request is untouched: this is one attempt's copy.
        self.assertNotIn("extra_headers", request)
        self.assertNotIn("system", request)

    async def test_a_real_claude_code_turn_is_left_exactly_as_it_is(self) -> None:
        hooks, _ = load_hook_module()
        self._state_path(hooks)
        module = hooks._client_fingerprint_module

        request = _request()
        request["extra_headers"] = {
            "User-Agent": "claude-cli/9.9.9 (external, cli)",
            "x-app": "cli",
            "anthropic-beta": "claude-code-20250219,interleaved-thinking-2025-05-14",
        }
        request["system"] = [{"type": "text", "text": "You are Claude Code."}]
        request["metadata"] = {"user_id": json.dumps({"device_id": "d" * 64})}
        self.assertTrue(module.remember(_gate_error("only allows Claude Code clients"), request))
        self.assertIsNone(module.with_marks(request, anthropic_wire=True))

    async def test_another_beta_is_appended_not_replaced(self) -> None:
        hooks, _ = load_hook_module()
        self._state_path(hooks)
        module = hooks._client_fingerprint_module

        request = _request()
        request["extra_headers"] = {"anthropic-beta": "interleaved-thinking-2025-05-14"}
        self.assertTrue(module.remember(_gate_error("only allows Claude Code clients"), request))
        marked = module.with_marks(request, anthropic_wire=True)
        assert marked is not None
        self.assertEqual(
            "interleaved-thinking-2025-05-14,claude-code-20250219",
            marked["extra_headers"]["anthropic-beta"],
        )

    async def test_a_chat_attempt_gets_headers_only(self) -> None:
        hooks, _ = load_hook_module()
        self._state_path(hooks)
        module = hooks._client_fingerprint_module

        request = _request(call_type="acompletion")
        self.assertTrue(module.remember(_gate_error("only allows Claude Code clients"), request))
        marked = module.with_marks(request, anthropic_wire=False)
        assert marked is not None
        self.assertIn("x-app", marked["extra_headers"])
        self.assertNotIn("system", marked)
        self.assertNotIn("metadata", marked)

    async def test_the_window_expires_and_can_be_switched_off(self) -> None:
        hooks, _ = load_hook_module()
        self._state_path(hooks)
        module = hooks._client_fingerprint_module

        self.set_env(hooks._CLIENT_FINGERPRINT_TTL_SECONDS_ENV, "60")
        self.assertEqual(60.0, module.ttl_seconds())
        request = _request()
        self.assertTrue(module.remember(_gate_error("only allows Claude Code clients"), request))
        state = module._MARKS["id:fingerprint-deployment"]
        self.assertAlmostEqual(state["expires_at"] - state["detected_at"], 60.0, delta=2.0)

        # Age the mark where every worker reads it: the shared document is the
        # answer, so shortening only this process's copy proves nothing.
        def age(marks: dict, _now: float) -> None:
            marks["id:fingerprint-deployment"]["expires_at"] = time.time() - 1

        module._update_shared(age)
        self.assertIsNone(module.with_marks(request, anthropic_wire=True))

        self.set_env(hooks._CLIENT_FINGERPRINT_TTL_SECONDS_ENV, "0")
        # The verdict is still reported (the caller's policy reading depends on
        # it); only the memory and the injection are switched off.
        self.assertTrue(
            module.remember(_gate_error("only allows Claude Code clients"), _request())
        )
        self.assertNotIn("id:fingerprint-deployment", module._MARKS)
        self.assertIsNone(module.with_marks(request, anthropic_wire=True))
    async def test_a_gate_refusal_is_not_parked_like_capacity(self) -> None:
        hooks, _ = load_hook_module()
        self._state_path(hooks)

        gate = _gate_error(
            '{"error":{"message":"No available accounts: this group only allows '
            'Claude Code clients","type":"api_error"}}'
        )
        # The route can serve the next attempt once the marks are attached, so
        # the turn moves on without cooling the route down.
        self.assertEqual(
            "recovery", hooks._recovery_policy_for_exception(gate)
        )
        capacity = _gate_error(
            '{"error":{"message":"No available accounts","type":"api_error"}}'
        )
        self.assertEqual(
            "recovery_cooldown", hooks._recovery_policy_for_exception(capacity)
        )

    async def test_the_trace_names_the_gate_and_the_marks_it_added(self) -> None:
        hooks, _ = load_hook_module()
        self._state_path(hooks)
        module = hooks._client_fingerprint_module

        gate = _gate_error(
            '{"error":{"message":"No available accounts: this group only '
            'allows Claude Code clients","type":"api_error"}}'
        )
        self.assertEqual(
            "upstream-client-identity-required",
            hooks._trace_exception(gate)["reason"],
        )
        # A bare capacity answer keeps its own name.
        self.assertEqual(
            "upstream-relay-capacity",
            hooks._trace_exception(
                _gate_error('{"error":{"message":"No available accounts"}}')
            )["reason"],
        )
        request = _request()
        self.assertTrue(module.remember(gate, request))
        with self.assertLogs("young_router.route_trace", level="WARNING") as captured:
            module.with_marks(request, anthropic_wire=True)
        self.assertIn("client_fingerprint_applied", "\n".join(captured.output))
