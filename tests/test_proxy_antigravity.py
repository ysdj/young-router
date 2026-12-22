"""Focused coverage for Antigravity's catalog view and request spelling."""

from __future__ import annotations

import asyncio
import json
import unittest
from unittest import mock

from young_router.core.model_contexts import ContextRecord, ReasoningCapability
from young_router.proxy import antigravity


class _Registry:
    def record_for(self, name: str) -> ContextRecord:
        return ContextRecord(context_window=131_072, max_context_window=131_072)

    def catalog_reasoning_for(self, name: str) -> ReasoningCapability:
        if name == "chat-model":
            return ReasoningCapability(True, ("low", "medium", "high"), "medium")
        return ReasoningCapability(False, ("none",), "none")


class AntigravityRequestRewriteTests(unittest.TestCase):
    def test_a_reasoning_variant_becomes_a_public_name_and_effort(self) -> None:
        with mock.patch.object(
            antigravity,
            "_router_public_names",
            return_value=["chat-model", "other-model"],
        ):
            rewritten = antigravity.rewrite_request_model(
                {"model": "chat-model:high", "messages": []}
            )
        self.assertEqual(rewritten["model"], "chat-model")
        self.assertEqual(rewritten["reasoning_effort"], "high")
        self.assertEqual(rewritten["messages"], [])

    def test_an_explicit_effort_wins_over_the_picker_variant(self) -> None:
        with mock.patch.object(antigravity, "_router_public_names", return_value=["chat-model"]):
            top_level = antigravity.rewrite_request_model(
                {"model": "chat-model:low", "reasoning_effort": "max"}
            )
            nested = antigravity.rewrite_request_model(
                {"model": "chat-model:low", "reasoning": {"effort": "high"}}
            )
        self.assertEqual(top_level["model"], "chat-model")
        self.assertEqual(top_level["reasoning_effort"], "max")
        self.assertEqual(nested["model"], "chat-model")
        self.assertNotIn("reasoning_effort", nested)
        self.assertEqual(nested["reasoning"], {"effort": "high"})

    def test_an_unknown_suffix_is_left_for_the_client_to_repair(self) -> None:
        with mock.patch.object(antigravity, "_router_public_names", return_value=["chat-model"]):
            self.assertIsNone(
                antigravity.rewrite_request_model({"model": "chat-model:ultra"})
            )
            self.assertIsNone(antigravity.rewrite_request_model({"model": "missing:high"}))


class AntigravityCatalogMiddlewareTests(unittest.TestCase):
    async def _run(self, path: str, query: str, rows: list[dict]) -> list[dict]:
        async def app(scope, receive, send):
            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [(b"content-type", b"application/json")],
                }
            )
            await send(
                {
                    "type": "http.response.body",
                    "body": json.dumps({"object": "list", "data": rows}).encode(),
                    "more_body": False,
                }
            )

        messages: list[dict] = []

        async def send(message):
            messages.append(message)

        middleware = antigravity._AntigravityCatalogMiddleware(app)
        await middleware(
            {
                "type": "http",
                "path": path,
                "query_string": query.encode(),
            },
            None,
            send,
        )
        return messages

    def test_the_catalog_is_the_antigravity_envelope(self) -> None:
        with mock.patch(
            "young_router.proxy.reasoning._reasoning_registry",
            return_value=_Registry(),
        ):
            messages = asyncio.run(
                self._run(
                    "/v1/models",
                    "format=antigravity",
                    [
                        {"id": "chat-model", "mode": "chat"},
                        {"id": "image-model", "mode": "image_generation"},
                    ],
                )
            )
        self.assertEqual(messages[0]["status"], 200)
        payload = json.loads(messages[1]["body"])
        self.assertEqual(
            [row["modelId"] for row in payload["list"]],
            ["chat-model:low", "chat-model:medium", "chat-model:high"],
        )
        self.assertTrue(all(row["maxTokens"] == 163_840 for row in payload["list"]))
        self.assertTrue(all(row["maxOutputTokens"] == 32_768 for row in payload["list"]))
        self.assertTrue(
            all(row["maxTokens"] - row["maxOutputTokens"] == 131_072 for row in payload["list"])
        )
        headers = {key.lower(): value for key, value in messages[0]["headers"]}
        self.assertEqual(int(headers[b"content-length"]), len(messages[1]["body"]))

    def test_the_listing_capabilities_win_over_the_registry(self) -> None:
        with mock.patch(
            "young_router.proxy.reasoning._reasoning_registry",
            return_value=_Registry(),
        ):
            messages = asyncio.run(
                self._run(
                    "/v1/models",
                    "format=antigravity",
                    [
                        {
                            "id": "alpha",
                            "mode": "chat",
                            "supported_efforts": ["low", "high"],
                            "context_window": 111_111,
                            "max_output_tokens": 2_222,
                        },
                        {
                            "id": "beta",
                            "mode": "chat",
                            "supported_efforts": ["low", "medium"],
                            "context_window": 333_333,
                            "max_output_tokens": 4_444,
                        },
                    ],
                )
            )
        payload = json.loads(messages[1]["body"])
        self.assertEqual(
            [row["modelId"] for row in payload["list"]],
            ["alpha:low", "alpha:high", "beta:low", "beta:medium"],
        )
        self.assertEqual([row["maxTokens"] for row in payload["list"]], [113_333] * 2 + [337_777] * 2)
        self.assertEqual([row["maxOutputTokens"] for row in payload["list"]], [2_222] * 2 + [4_444] * 2)
        self.assertEqual(
            [row["maxTokens"] - row["maxOutputTokens"] for row in payload["list"]],
            [111_111] * 2 + [333_333] * 2,
        )

    def test_a_large_output_allowance_does_not_shrink_the_route_window(self) -> None:
        with mock.patch(
            "young_router.proxy.reasoning._reasoning_registry",
            return_value=_Registry(),
        ):
            messages = asyncio.run(
                self._run(
                    "/v1/models",
                    "format=antigravity",
                    [
                        {
                            "id": "chat-model",
                            "mode": "chat",
                            "context_window": 500_000,
                            "max_output_tokens": 393_216,
                        },
                    ],
                )
            )
        payload = json.loads(messages[1]["body"])
        row = payload["list"][0]
        self.assertEqual(row["maxTokens"], 893_216)
        self.assertEqual(row["maxOutputTokens"], 393_216)
        self.assertEqual(row["maxTokens"] - row["maxOutputTokens"], 500_000)

    def test_a_plain_listing_is_untouched(self) -> None:
        messages = asyncio.run(
            self._run("/v1/models", "", [{"id": "chat-model", "mode": "chat"}])
        )
        self.assertEqual(
            json.loads(messages[1]["body"]),
            {"object": "list", "data": [{"id": "chat-model", "mode": "chat"}]},
        )


if __name__ == "__main__":
    unittest.main()
