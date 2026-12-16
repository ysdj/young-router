from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import unittest
from unittest import mock

from young_router.proxy import agent_listing


class AgentModelListFilterTests(unittest.TestCase):
    def test_agent_user_agents_are_recognised_and_plain_clients_are_not(self) -> None:
        for user_agent in (
            "codex_cli_rs/0.159.3",
            "Codex Desktop/0.142.3",
            "DSH Connect/1.0",
            "claude-cli/2.1.309 (external, cli)",
            "claude-code/2.1.309",
            "antigravity/2.38.0 (aidev_client; auth_method=gateway)",
            "opencode/0.15.0",
            "pi/0.9.0",
        ):
            with self.subTest(user_agent=user_agent):
                self.assertTrue(
                    agent_listing.is_agent_client({"user-agent": user_agent})
                )
        for headers in (
            {"user-agent": "curl/8.7.1"},
            {"user-agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) Safari/605.1.15"},
            {},
        ):
            with self.subTest(headers=headers):
                self.assertFalse(agent_listing.is_agent_client(headers))
        self.assertTrue(
            agent_listing.is_agent_client({"originator": "codex_cli_rs"})
        )
        self.assertTrue(
            agent_listing.is_agent_client({"x-gateway-client": "claude-code"})
        )

    def test_generator_rows_are_removed_from_every_list_shape(self) -> None:
        response = {
            "object": "list",
            "data": [
                {"id": "chat-model", "object": "model"},
                {"id": "img", "object": "model", "mode": "image_generation"},
                {"id": "vid", "object": "model", "mode": "video_generation"},
            ],
            "first_id": "chat-model",
            "last_id": "vid",
        }
        filtered, changed = agent_listing.filter_model_list_payload(response)
        self.assertTrue(changed)
        self.assertEqual(["chat-model"], [row["id"] for row in filtered["data"]])
        self.assertEqual("chat-model", filtered["first_id"])
        self.assertEqual("chat-model", filtered["last_id"])

        codex = {
            "models": [
                {"slug": "chat-model"},
                {"slug": "img", "mode": "image_generation"},
            ]
        }
        filtered, changed = agent_listing.filter_model_list_payload(codex)
        self.assertTrue(changed)
        self.assertEqual(["chat-model"], [row["slug"] for row in filtered["models"]])

        selector = {
            "model_selector_config": [
                {
                    "id": "cc",
                    "models": [
                        {"id": "chat-model"},
                        {"id": "vid", "mode": "video_generation"},
                    ],
                }
            ]
        }
        filtered, changed = agent_listing.filter_model_list_payload(selector)
        self.assertTrue(changed)
        self.assertEqual(
            ["chat-model"],
            [row["id"] for row in filtered["model_selector_config"][0]["models"]],
        )

    def test_middleware_filters_only_agent_list_requests_and_obeys_switch(self) -> None:
        payload = {
            "object": "list",
            "data": [
                {"id": "chat-model", "object": "model"},
                {"id": "img", "object": "model", "mode": "image_generation"},
                {"id": "vid", "object": "model", "mode": "video_generation"},
            ],
        }
        body = json.dumps(payload).encode("utf-8")

        async def fake_app(scope, receive, send):
            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"content-length", str(len(body)).encode("latin-1")),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": body})

        def run(scope):
            sent: list[dict[str, object]] = []

            async def receive():
                return {"type": "http.request", "body": b"", "more_body": False}

            async def send(message):
                sent.append(message)

            asyncio.run(agent_listing.AgentModelListMiddleware(fake_app)(scope, receive, send))
            start = next(m for m in sent if m["type"] == "http.response.start")
            response = b"".join(
                m.get("body", b"") for m in sent if m["type"] == "http.response.body"
            )
            return start, json.loads(response)

        scope = {
            "type": "http",
            "method": "GET",
            "path": "/v1/models",
            "headers": [(b"user-agent", b"codex_cli_rs/0.159.3")],
        }
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("YOUNG_ROUTER_AGENT_MODEL_LIST_HIDE_GENERATION", None)
            start, filtered = run(scope)
        self.assertEqual(["chat-model"], [row["id"] for row in filtered["data"]])
        self.assertEqual(
            len(json.dumps(filtered, separators=(",", ":")).encode("utf-8")),
            int(
                dict(
                    (name.decode(), value.decode())
                    for name, value in start["headers"]
                )["content-length"]
            ),
        )

        with mock.patch.dict(
            os.environ,
            {"YOUNG_ROUTER_AGENT_MODEL_LIST_HIDE_GENERATION": "0"},
        ):
            _start, unfiltered = run(scope)
        self.assertEqual(
            ["chat-model", "img", "vid"],
            [row["id"] for row in unfiltered["data"]],
        )

        browser = {**scope, "headers": [(b"user-agent", b"curl/8.7.1")]}
        _start, visible = run(browser)
        self.assertEqual(
            ["chat-model", "img", "vid"],
            [row["id"] for row in visible["data"]],
        )

        dsh = {**scope, "headers": [(b"user-agent", b"DSH Connect/1.0")]}
        _start, dsh_filtered = run(dsh)
        self.assertEqual(["chat-model"], [row["id"] for row in dsh_filtered["data"]])

    def test_runtime_setting_defaults_on_and_is_exported(self) -> None:
        from young_router.core.runtime_settings_schema import (
            AGENT_MODEL_LIST_HIDE_GENERATION_KEY,
            RUNTIME_SETTINGS_SCHEMA,
        )

        row = next(
            item
            for item in RUNTIME_SETTINGS_SCHEMA
            if item["key"] == AGENT_MODEL_LIST_HIDE_GENERATION_KEY
        )
        self.assertEqual("bool", row["kind"])
        self.assertEqual("1", row["default"])
        self.assertTrue(agent_listing.agent_model_list_filter_enabled())

    def test_claude_and_antigravity_filters_obey_the_same_switch(self) -> None:
        from young_router.proxy import antigravity, claude_desktop_listing

        response = {
            "data": [
                {"id": "chat-model", "type": "model"},
                {"id": "img", "type": "model", "mode": "image_generation"},
            ]
        }
        with mock.patch.dict(
            os.environ,
            {"YOUNG_ROUTER_AGENT_MODEL_LIST_HIDE_GENERATION": "0"},
        ):
            desktop = claude_desktop_listing.desktop_model_rows(response)["data"]
            names = antigravity._catalog_names(response["data"])
        self.assertEqual(
            ["chat-model", "img"],
            [row["display_name"] for row in desktop],
        )
        self.assertEqual(["chat-model", "img"], names)


if __name__ == "__main__":
    unittest.main()
