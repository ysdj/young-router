from __future__ import annotations

from unittest import mock

from hook_test_utils import HookTestCase, load_hook_module


class AntigravityPreCallHookTests(HookTestCase):
    """The hook must hand back the rewritten body, not the original replay."""

    async def test_a_reasoning_suffix_reaches_deployment_selection_as_a_route(self) -> None:
        namespace, _ = load_hook_module()
        hook = namespace.YoungRouterHook()
        with mock.patch.object(
            namespace._antigravity_module,
            "_router_public_names",
            return_value=["chat-model"],
        ):
            rewritten = await hook.async_pre_call_hook(
                {},
                None,
                {
                    "model": "chat-model:high",
                    "messages": [{"role": "user", "content": "hi"}],
                },
                None,
            )
        self.assertIsInstance(rewritten, dict)
        self.assertEqual(rewritten["model"], "chat-model")
        self.assertEqual(rewritten["reasoning_effort"], "high")

    async def test_a_plain_model_is_not_rewritten(self) -> None:
        namespace, _ = load_hook_module()
        hook = namespace.YoungRouterHook()
        with mock.patch.object(
            namespace._antigravity_module,
            "_router_public_names",
            return_value=["chat-model"],
        ):
            rewritten = await hook.async_pre_call_hook(
                {},
                None,
                {
                    "model": "chat-model",
                    "messages": [{"role": "user", "content": "hi"}],
                },
                None,
            )
        self.assertIsNone(rewritten)
