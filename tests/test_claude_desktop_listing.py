"""Claude Desktop's own /v1/models view.

The desktop app's discovery request is the one client that needs the alias
rows; every other caller keeps the canonical public names.  These tests pin
both halves: the source check and the rows it publishes.
"""

from __future__ import annotations

import unittest
from unittest import mock

from young_router.claude_aliases import claude_desktop_alias, resolve_alias
from young_router.proxy import claude_desktop_listing


DESKTOP_HEADERS = {
    "anthropic-version": "2023-06-01",
    "user-agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Claude/4.16336.0 Chrome/144.0.0.0 Safari/537.36 "
        "Electron/44.9.3"
    ),
}


def _response(*ids: str) -> dict[str, object]:
    rows = [
        {
            "type": "model",
            "id": model_id,
            "display_name": model_id,
            "created_at": "2023-02-28T18:56:42Z",
            "max_input_tokens": 1_000_000 if "1m" in model_id else None,
            "max_tokens": 8192,
        }
        for model_id in ids
    ]
    return {
        "data": rows,
        "has_more": False,
        "first_id": rows[0]["id"] if rows else None,
        "last_id": rows[-1]["id"] if rows else None,
    }


class ClaudeDesktopSourceTests(unittest.TestCase):
    def test_electron_discovery_is_the_desktop_app(self) -> None:
        self.assertTrue(claude_desktop_listing.is_claude_desktop_client(DESKTOP_HEADERS))

    def test_the_explicit_header_is_enough(self) -> None:
        self.assertTrue(
            claude_desktop_listing.is_claude_desktop_client(
                {"x-young-router-client": "claude-desktop"}
            )
        )

    def test_claude_code_is_not_the_desktop_app(self) -> None:
        for agent in ("claude-code/2.1.309", "claude-cli/2.1.309"):
            with self.subTest(agent=agent):
                headers = {**DESKTOP_HEADERS, "user-agent": agent}
                self.assertFalse(claude_desktop_listing.is_claude_desktop_client(headers))
                self.assertTrue(claude_desktop_listing.is_claude_code_client(headers))
                self.assertTrue(claude_desktop_listing.is_claude_listing_client(headers))

    def test_the_explicit_gateway_header_is_claude_code(self) -> None:
        self.assertTrue(
            claude_desktop_listing.is_claude_code_client(
                {"x-gateway-client": "claude-code"}
            )
        )
        self.assertTrue(
            claude_desktop_listing.is_claude_listing_client(
                {"x-gateway-client": "claude-code"}
            )
        )

    def test_a_non_anthropic_or_non_electron_caller_is_not_the_desktop_app(self) -> None:
        self.assertFalse(
            claude_desktop_listing.is_claude_desktop_client(
                {"user-agent": DESKTOP_HEADERS["user-agent"]}
            )
        )
        self.assertFalse(
            claude_desktop_listing.is_claude_desktop_client(
                {"anthropic-version": "2023-06-01", "user-agent": "curl/8.0"}
            )
        )
        self.assertFalse(claude_desktop_listing.is_claude_desktop_client({}))


class ClaudeDesktopMiddlewareTests(unittest.TestCase):
    def _run_flags(self, *, path: str, headers: dict[str, str]) -> tuple[bool, bool]:
        seen: list[tuple[bool, bool]] = []

        async def app(scope, receive, send) -> None:  # type: ignore[no-untyped-def]
            seen.append(
                (
                    claude_desktop_listing._VIEW_ACTIVE.get(),
                    claude_desktop_listing._GENERATION_FILTER_ACTIVE.get(),
                )
            )

        middleware = claude_desktop_listing._DesktopListingMiddleware(app)
        scope = {
            "type": "http",
            "path": path,
            "headers": [
                (name.encode("latin-1"), value.encode("latin-1"))
                for name, value in headers.items()
            ],
        }

        import asyncio

        asyncio.run(middleware(scope, None, None))
        return seen[0]

    def _run(self, *, path: str, headers: dict[str, str]) -> bool:
        return self._run_flags(path=path, headers=headers)[0]

    def test_the_desktop_request_is_marked_for_the_builder(self) -> None:
        self.assertTrue(self._run(path="/v1/models", headers=DESKTOP_HEADERS))
        self.assertTrue(
            self._run_flags(path="/v1/models", headers=DESKTOP_HEADERS)[1]
        )

    def test_claude_code_is_marked_for_the_generation_filter(self) -> None:
        headers = {**DESKTOP_HEADERS, "user-agent": "claude-code/2.1.309"}
        view, filtered = self._run_flags(path="/v1/models", headers=headers)
        self.assertFalse(view)
        self.assertTrue(filtered)

    def test_another_path_is_not_marked(self) -> None:
        self.assertFalse(self._run(path="/v1/messages", headers=DESKTOP_HEADERS))

    def test_another_client_is_not_marked(self) -> None:
        self.assertFalse(
            self._run(path="/v1/models", headers={**DESKTOP_HEADERS, "user-agent": "curl/8.0"})
        )


class ClaudeDesktopRowsTests(unittest.TestCase):
    def setUp(self) -> None:
        patcher = mock.patch.object(
            claude_desktop_listing,
            "_route_is_generation",
            side_effect=lambda name: name.startswith(
                ("gpt-image-", "sora-", "veo-")
            ),
        )
        self.addCleanup(patcher.stop)
        patcher.start()
        # Discovery rows state the window this app publishes for a route, so the
        # tests that do not care about it read the same numbers a published
        # route would (nothing) instead of this machine's catalog cache.
        self.windows: dict[str, int] = {}
        window_patcher = mock.patch.object(
            claude_desktop_listing,
            "_public_context_window",
            side_effect=lambda name: self.windows.get(name),
        )
        self.addCleanup(window_patcher.stop)
        window_patcher.start()

    def test_a_third_party_route_is_published_under_its_alias(self) -> None:
        rows = claude_desktop_listing.desktop_model_rows(
            _response("deepseek-v4.1-flash")
        )["data"]
        self.assertEqual(
            [
                {
                    "type": "model",
                    "id": claude_desktop_alias("deepseek-v4.1-flash"),
                    "display_name": "deepseek-v4.1-flash",
                    "created_at": "2023-02-28T18:56:42Z",
                    "max_input_tokens": None,
                    "max_tokens": 8192,
                }
            ],
            rows,
        )
        self.assertTrue(rows[0]["id"].startswith("claude-mythos-"))

    def test_a_one_million_route_keeps_its_context_window(self) -> None:
        # The app reads max_input_tokens to know a route is 1M; dropping it made
        # every alias assume 200k.
        self.windows["gemini-3.8-flash"] = 1_000_000
        response = _response("gemini-3.8-flash")
        response["data"][0]["max_input_tokens"] = 200_000
        rows = claude_desktop_listing.desktop_model_rows(response)["data"]
        self.assertEqual(1_000_000, rows[0]["max_input_tokens"])

    def test_a_one_million_route_is_published_as_one_suffixed_row(self) -> None:
        # A row whose max_input_tokens reads 1M becomes two picker entries in
        # Claude Desktop ("<name>" and "<name> 1M"), and the standard one
        # reports the client's 200k default.  The client's own suffix states the
        # same fact in the name: one row, resolved at 1M, and this app already
        # strips the suffix back to the public route when a turn names it.
        self.windows["kimi-k3.1-pro"] = 1_000_000
        rows = claude_desktop_listing.desktop_model_rows(_response("kimi-k3.1-pro"))["data"]
        self.assertEqual(1, len(rows))
        self.assertEqual(f"{claude_desktop_alias('kimi-k3.1-pro')}[1m]", rows[0]["id"])
        self.assertEqual("kimi-k3.1-pro", resolve_alias(rows[0]["id"], ["kimi-k3.1-pro"]))

    def test_a_window_below_one_million_keeps_the_bare_alias(self) -> None:
        self.windows["gpt-6.1-sol"] = 500_000
        rows = claude_desktop_listing.desktop_model_rows(_response("gpt-6.1-sol"))["data"]
        self.assertEqual(claude_desktop_alias("gpt-6.1-sol"), rows[0]["id"])

    def test_a_window_above_the_ceiling_is_published_as_one_million(self) -> None:
        # The client has one large-window spelling and its per-model setting
        # accepts 100k..1M, so 1,048,576 is stated as exactly 1M: a second way to
        # spell the same ceiling would only move the number the picker reports.
        self.windows["gemini-3.8-flash"] = 1_048_576
        rows = claude_desktop_listing.desktop_model_rows(_response("gemini-3.8-flash"))["data"]
        self.assertEqual(1_000_000, rows[0]["max_input_tokens"])
        self.assertEqual(
            f"{claude_desktop_alias('gemini-3.8-flash')}[1m]", rows[0]["id"]
        )

    def test_the_listings_advertised_window_is_never_the_published_one(self) -> None:
        # The listing's own number is the upstream's reading.  Stating it here
        # turned routes that are not 1M into 1M rows whose only picker entry
        # answered ``Invalid model name``.
        for advertised in (1_048_576, 1_050_000, 1_000_000):
            with self.subTest(advertised=advertised):
                self.windows.pop("gemini-3.8-flash", None)
                response = _response("gemini-3.8-flash")
                response["data"][0]["max_input_tokens"] = advertised
                rows = claude_desktop_listing.desktop_model_rows(response)["data"]
                self.assertIsNone(rows[0]["max_input_tokens"])

    def test_a_window_below_one_million_is_published_as_it_is(self) -> None:
        self.windows["gpt-6.1-sol"] = 500_000
        rows = claude_desktop_listing.desktop_model_rows(_response("gpt-6.1-sol"))["data"]
        self.assertEqual(500_000, rows[0]["max_input_tokens"])

    def test_a_missing_registry_keeps_an_arbitrary_submillion_listing_window(self) -> None:
        response = _response("gpt-6.1-sol")
        response["data"][0]["max_input_tokens"] = 262_144
        rows = claude_desktop_listing.desktop_model_rows(response)["data"]
        self.assertEqual(262_144, rows[0]["max_input_tokens"])

        # Below 1M the number is what the picker reports, and the app offers no
        # 1M variant from it.
        self.windows["gpt-5.4"] = 272_000
        rows = claude_desktop_listing.desktop_model_rows(_response("gpt-5.4"))["data"]
        self.assertEqual(272_000, rows[0]["max_input_tokens"])

    def test_the_view_can_be_checked_without_a_catalog_cache(self) -> None:
        rows = claude_desktop_listing.desktop_model_rows(
            _response("gemini-3.8-flash"),
            public_window=lambda name: 1_000_000,
        )["data"]
        self.assertEqual(1_000_000, rows[0]["max_input_tokens"])

    def test_an_unresolvable_window_states_nothing(self) -> None:
        def broken(name: str) -> int:
            raise RuntimeError("registry unavailable")

        rows = claude_desktop_listing.desktop_model_rows(
            _response("gemini-3.8-flash"), public_window=broken
        )["data"]
        self.assertIsNone(rows[0]["max_input_tokens"])

    def test_a_claude_shaped_route_keeps_its_own_id(self) -> None:
        rows = claude_desktop_listing.desktop_model_rows(_response("claude-opus-5-5"))["data"]
        self.assertEqual("claude-opus-5-5", rows[0]["id"])
        self.assertEqual("claude-opus-5-5", rows[0]["display_name"])

    def test_a_claude_shaped_route_keeps_its_own_metadata(self) -> None:
        # This app does not alias it, so the row is the router's own and its
        # window is whatever the canonical listing said -- stated at the one
        # ceiling the client accepts when it is at or above 1M.
        response = _response("claude-opus-5-5")
        response["data"][0]["max_input_tokens"] = 1_048_576
        rows = claude_desktop_listing.desktop_model_rows(response)["data"]
        self.assertEqual(1_000_000, rows[0]["max_input_tokens"])

    def test_a_claude_shaped_one_million_route_is_one_suffixed_row(self) -> None:
        # The picker answers a Claude-shaped row it already knows with two
        # entries -- ``Opus 5.5`` and ``Opus 5.5 1M`` -- and both name this
        # router's one route.  Stating the window in the name instead keeps it
        # one row, exactly as for an alias row, and the profile preference that
        # would collapse the pair only exists on the machine running the client.
        response = _response("claude-opus-5-5")
        response["data"][0]["max_input_tokens"] = 1_000_000
        rows = claude_desktop_listing.desktop_model_rows(response)["data"]
        self.assertEqual(1, len(rows))
        self.assertEqual("claude-opus-5-5[1m]", rows[0]["id"])
        self.assertEqual("claude-opus-5-5", rows[0]["display_name"])
        self.assertEqual(
            "claude-opus-5-5", resolve_alias(rows[0]["id"], ["claude-opus-5-5"])
        )

    def test_a_claude_shaped_row_is_never_suffixed_twice(self) -> None:
        # A router can publish the client's own spelling as the public name.
        response = _response("claude-opus-5-5")
        response["data"][0]["id"] = "claude-opus-5-5[1m]"
        response["data"][0]["display_name"] = "claude-opus-5-5[1m]"
        response["data"][0]["max_input_tokens"] = 1_000_000
        rows = claude_desktop_listing.desktop_model_rows(response)["data"]
        self.assertEqual("claude-opus-5-5[1m]", rows[0]["id"])

    def test_a_claude_shaped_route_below_one_million_keeps_its_bare_id(self) -> None:
        response = _response("claude-opus-5-5")
        response["data"][0]["max_input_tokens"] = 200_000
        rows = claude_desktop_listing.desktop_model_rows(response)["data"]
        self.assertEqual("claude-opus-5-5", rows[0]["id"])
        self.assertEqual(200_000, rows[0]["max_input_tokens"])

    def test_an_image_generator_is_never_listed(self) -> None:
        rows = claude_desktop_listing.desktop_model_rows(
            _response("gpt-image-2.5-flare", "deepseek-v4.1-flash")
        )["data"]
        self.assertEqual(["deepseek-v4.1-flash"], [row["display_name"] for row in rows])

    def test_a_video_generator_is_never_listed(self) -> None:
        rows = claude_desktop_listing.desktop_model_rows(
            _response("sora-2", "veo-3.1-generate-preview", "deepseek-v4.1-flash")
        )["data"]
        self.assertEqual(["deepseek-v4.1-flash"], [row["display_name"] for row in rows])

    def test_a_row_stating_video_mode_is_dropped_without_a_catalog_answer(self) -> None:
        response = _response("vendor-video-cog", "deepseek-v4.1-flash")
        response["data"][0]["mode"] = "video_generation"
        with mock.patch.object(
            claude_desktop_listing, "_route_is_generation", return_value=False
        ):
            rows = claude_desktop_listing.desktop_model_rows(response)["data"]
        self.assertEqual(["deepseek-v4.1-flash"], [row["display_name"] for row in rows])

    def test_the_view_is_sorted_by_the_display_name(self) -> None:
        rows = claude_desktop_listing.desktop_model_rows(
            _response("grok-4.7", "claude-opus-5-5", "deepseek-v4.1-flash")
        )["data"]
        self.assertEqual(
            ["claude-opus-5-5", "deepseek-v4.1-flash", "grok-4.7"],
            [row["display_name"] for row in rows],
        )

    def test_first_and_last_follow_the_rows(self) -> None:
        response = claude_desktop_listing.desktop_model_rows(
            _response("grok-4.7", "deepseek-v4.1-flash")
        )
        self.assertEqual(response["data"][0]["id"], response["first_id"])
        self.assertEqual(response["data"][-1]["id"], response["last_id"])
        self.assertNotEqual(response["first_id"], response["last_id"])


class ClaudeCodeSelectorTests(unittest.TestCase):
    def test_selector_carries_the_published_window_and_behavior_model(self) -> None:
        payload = claude_desktop_listing.claude_code_model_selector_payload(
            "cc",
            _response("gpt-6.2-astra", "gpt-image-2"),
            public_window=lambda name: 500_000 if name == "gpt-6.2-astra" else None,
            behavior_for=lambda name, window: "claude-opus-4-8",
        )
        self.assertEqual(
            {
                "model_selector_config": [
                    {
                        "id": "cc",
                        "models": [
                            {
                                "id": "gpt-6.2-astra",
                                "name": "gpt-6.2-astra",
                                "section": "main",
                                "runtime": {"max_input_tokens": 500_000},
                                "behaves_as": "claude-opus-4-8",
                            }
                        ],
                    }
                ]
            },
            payload,
        )

    def test_selector_keeps_real_claude_ids_without_a_substitute(self) -> None:
        payload = claude_desktop_listing.claude_code_model_selector_payload(
            "ccd",
            _response("claude-opus-5-5"),
            public_window=lambda name: 1_000_000,
            behavior_for=lambda name, window: None,
        )
        row = payload["model_selector_config"][0]["models"][0]
        self.assertEqual("claude-opus-5-5", row["id"])
        self.assertEqual("main", row["section"])
        self.assertEqual({"max_input_tokens": 1_000_000}, row["runtime"])
        self.assertNotIn("behaves_as", row)

    def test_selector_rejects_an_unknown_surface(self) -> None:
        with self.assertRaises(ValueError):
            claude_desktop_listing.claude_code_model_selector_payload("bad", {"data": []})

    def test_selector_route_registration_is_idempotent(self) -> None:
        from types import SimpleNamespace
        from litellm.proxy._types import UserAPIKeyAuth

        class App:
            def __init__(self) -> None:
                self.middlewares = []
                self.routes = []

            def add_middleware(self, middleware) -> None:
                self.middlewares.append(middleware)

            def add_api_route(self, path, endpoint, **kwargs) -> None:
                self.routes.append((path, endpoint, kwargs))

        app = App()
        fixture = SimpleNamespace(user_api_key_auth=lambda: None, UserAPIKeyAuth=UserAPIKeyAuth)
        with mock.patch("litellm.proxy.proxy_server", fixture, create=True):
            claude_desktop_listing.register(app)
            claude_desktop_listing.register(app)
        self.assertEqual(1, len(app.middlewares))
        self.assertEqual(1, len(app.routes))
        self.assertEqual("/api/model_selector/{surface}", app.routes[0][0])
        self.assertEqual({"GET"}, set(app.routes[0][2]["methods"]))


class ClaudeDesktopListingPatchTests(unittest.TestCase):
    def setUp(self) -> None:
        from litellm.llms.anthropic import common_utils

        self.module = common_utils
        claude_desktop_listing.install_patch()
        # The patch runs the same view, so it resolves the same windows; this
        # machine's cache is not part of the test.
        for attribute, value in (
            ("_public_context_window", lambda name: None),
        ):
            patcher = mock.patch.object(claude_desktop_listing, attribute, side_effect=value)
            self.addCleanup(patcher.stop)
            patcher.start()

    def tearDown(self) -> None:
        claude_desktop_listing._VIEW_ACTIVE.set(False)
        claude_desktop_listing._GENERATION_FILTER_ACTIVE.set(False)

    def test_the_canonical_listing_is_unchanged_without_the_marker(self) -> None:
        rows = self.module.create_anthropic_model_list_response(
            [
                {"id": "deepseek-v4.1-flash", "object": "model"},
                {"id": "gpt-image-2", "object": "model", "mode": "image_generation"},
                {"id": "sora-2", "object": "model", "mode": "video_generation"},
            ]
        )["data"]
        self.assertEqual(
            ["deepseek-v4.1-flash", "gpt-image-2", "sora-2"],
            [row["id"] for row in rows],
        )

    def test_a_claude_code_listing_drops_generators_and_keeps_ids(self) -> None:
        token = claude_desktop_listing._GENERATION_FILTER_ACTIVE.set(True)
        try:
            rows = self.module.create_anthropic_model_list_response(
                [
                    {"id": "deepseek-v4.1-flash", "object": "model"},
                    {
                        "id": "gpt-image-2",
                        "object": "model",
                        "mode": "image_generation",
                    },
                    {
                        "id": "sora-2",
                        "object": "model",
                        "mode": "video_generation",
                    },
                ]
            )["data"]
        finally:
            claude_desktop_listing._GENERATION_FILTER_ACTIVE.reset(token)
        # Claude Code keeps the router's public id: the alias view belongs to
        # Claude Desktop alone.
        self.assertEqual(["deepseek-v4.1-flash"], [row["id"] for row in rows])

    def test_a_desktop_listing_drops_a_video_route(self) -> None:
        view_token = claude_desktop_listing._VIEW_ACTIVE.set(True)
        filter_token = claude_desktop_listing._GENERATION_FILTER_ACTIVE.set(True)
        try:
            with mock.patch.object(
                claude_desktop_listing, "_route_is_generation", return_value=False
            ):
                rows = self.module.create_anthropic_model_list_response(
                    [
                        {"id": "deepseek-v4.1-flash", "object": "model"},
                        {
                            "id": "sora-2",
                            "object": "model",
                            "mode": "video_generation",
                        },
                    ]
                )["data"]
        finally:
            claude_desktop_listing._GENERATION_FILTER_ACTIVE.reset(filter_token)
            claude_desktop_listing._VIEW_ACTIVE.reset(view_token)
        self.assertEqual(
            [claude_desktop_alias("deepseek-v4.1-flash")], [row["id"] for row in rows]
        )

    def test_the_desktop_view_never_reads_the_canonical_capabilities(self) -> None:
        # Claude Desktop derives its effort ladder from the alias family; the
        # Anthropic capabilities block belongs to the canonical listing and
        # must not even be resolved for this view.
        token = claude_desktop_listing._VIEW_ACTIVE.set(True)
        try:
            with mock.patch.object(
                claude_desktop_listing,
                "_published_effort_levels",
                side_effect=AssertionError("desktop view resolved capabilities"),
            ), mock.patch.object(
                claude_desktop_listing, "_route_is_generation", return_value=False
            ):
                rows = self.module.create_anthropic_model_list_response(
                    [{"id": "grok-4.7", "object": "model"}]
                )["data"]
        finally:
            claude_desktop_listing._VIEW_ACTIVE.reset(token)
        self.assertNotIn("capabilities", rows[0])

    def test_the_code_view_never_reads_the_canonical_capabilities(self) -> None:
        # Claude Code's view keeps LiteLLM's compatibility ids and carries no
        # canonical picker metadata; the capabilities block is equally out of
        # scope and must not be resolved for it.
        token = claude_desktop_listing._CODE_VIEW_ACTIVE.set(True)
        try:
            with mock.patch.object(
                claude_desktop_listing,
                "_published_effort_levels",
                side_effect=AssertionError("code view resolved capabilities"),
            ):
                rows = self.module.create_anthropic_model_list_response(
                    [{"id": "grok-4.7", "object": "model"}]
                )["data"]
        finally:
            claude_desktop_listing._CODE_VIEW_ACTIVE.reset(token)
        self.assertNotIn("capabilities", rows[0])

    def test_the_marker_publishes_the_desktop_view(self) -> None:
        token = claude_desktop_listing._VIEW_ACTIVE.set(True)
        try:
            with mock.patch.object(
                claude_desktop_listing, "_route_is_generation", return_value=False
            ):
                rows = self.module.create_anthropic_model_list_response(
                    [{"id": "deepseek-v4.1-flash", "object": "model"}]
                )["data"]
        finally:
            claude_desktop_listing._VIEW_ACTIVE.reset(token)
        self.assertEqual(
            [claude_desktop_alias("deepseek-v4.1-flash")], [row["id"] for row in rows]
        )
        self.assertEqual(["deepseek-v4.1-flash"], [row["display_name"] for row in rows])


if __name__ == "__main__":
    unittest.main()


class PublishedWindowTests(unittest.TestCase):
    """The Anthropic shape states the same window the canonical listing does."""

    def setUp(self) -> None:
        self.windows = {"glm-5.4": 1_000_000, "grok-4.7": 500_000, "gpt-image-2.6-flare": 0}
        patcher = mock.patch.object(
            claude_desktop_listing,
            "_public_context_window",
            side_effect=lambda name: self.windows.get(name),
        )
        self.addCleanup(patcher.stop)
        patcher.start()

    def test_a_missing_window_is_filled_from_the_router(self) -> None:
        rows = claude_desktop_listing.with_published_windows(
            _response("glm-5.4", "grok-4.7")
        )["data"]
        self.assertEqual([1_000_000, 500_000], [row["max_input_tokens"] for row in rows])

    def test_a_stated_window_is_left_alone(self) -> None:
        response = _response("glm-5.4")
        response["data"][0]["max_input_tokens"] = 200_000
        rows = claude_desktop_listing.with_published_windows(response)["data"]
        self.assertEqual(200_000, rows[0]["max_input_tokens"])

    def test_a_ceiling_is_stated_as_the_one_million_spelling(self) -> None:
        self.windows["gemini-4-neon"] = 1_048_576
        rows = claude_desktop_listing.with_published_windows(_response("gemini-4-neon"))["data"]
        self.assertEqual(1_000_000, rows[0]["max_input_tokens"])

    def test_a_generator_and_an_unknown_route_stay_empty(self) -> None:
        rows = claude_desktop_listing.with_published_windows(
            _response("gpt-image-2.6-flare", "nobody-knows")
        )["data"]
        self.assertEqual([None, None], [row["max_input_tokens"] for row in rows])

    def test_the_picker_metadata_names_the_same_ids_the_app_writes(self) -> None:
        response = {"data": [
            {"type": "model", "id": "deepseek-v4.1-flash", "max_input_tokens": 1_000_000},
            {"type": "model", "id": "claude-fable-5-2", "max_input_tokens": 1_000_000},
            {"type": "model", "id": "gpt-image-2.6-sunburst", "mode": "image", "max_input_tokens": None},
        ]}
        rows = claude_desktop_listing.with_claude_picker_metadata(response)["data"]
        self.assertEqual("claude-mythos-eb1394[1m]", rows[0]["claude_alias"])
        self.assertEqual("claude-opus-5-5", rows[0]["behaves_as"])
        self.assertEqual("claude-fable-5-2[1m]", rows[1]["claude_alias"])
        self.assertNotIn("behaves_as", rows[1])
        self.assertEqual("image", rows[2]["type"])
        self.assertNotIn("claude_alias", rows[2])


class AnthropicCapabilityTests(unittest.TestCase):
    """The canonical Anthropic answer states the route's thinking dial.

    Messages-API clients (MiniMax Code, for one) read ``capabilities.effort``
    and ``capabilities.thinking`` during discovery.  Pi's ``supported_efforts``
    only exists on the OpenAI shape, so without this block those clients see a
    plain chat model and hide the effort control the route actually serves.
    """

    LEVELS = {
        "grok-4.7": ("low", "medium", "high", "xhigh"),
        "claude-opus-5-5": ("none", "low", "medium", "high", "xhigh", "max"),
    }

    def setUp(self) -> None:
        patcher = mock.patch.object(
            claude_desktop_listing,
            "_published_effort_levels",
            side_effect=lambda name: self.LEVELS.get(name, ()),
        )
        self.addCleanup(patcher.stop)
        patcher.start()

    def test_effort_levels_and_the_disabled_step_are_published(self) -> None:
        rows = claude_desktop_listing.with_anthropic_capabilities(
            _response("grok-4.7")
        )["data"]
        capabilities = rows[0]["capabilities"]
        self.assertTrue(capabilities["effort"]["supported"])
        self.assertTrue(capabilities["effort"]["high"]["supported"])
        self.assertFalse(capabilities["effort"]["max"]["supported"])
        self.assertTrue(capabilities["thinking"]["types"]["enabled"]["supported"])
        self.assertFalse(capabilities["thinking"]["types"]["disabled"]["supported"])

    def test_a_disabled_step_is_not_an_extra_effort_key(self) -> None:
        rows = claude_desktop_listing.with_anthropic_capabilities(
            _response("claude-opus-5-5")
        )["data"]
        capabilities = rows[0]["capabilities"]
        self.assertTrue(capabilities["effort"]["none"]["supported"])
        self.assertTrue(capabilities["thinking"]["types"]["disabled"]["supported"])

    def test_a_row_that_states_effort_keeps_its_own_object(self) -> None:
        response = _response("grok-4.7")
        stated = {"effort": {"supported": True, "custom": {"supported": True}}}
        response["data"][0]["capabilities"] = {"effort": stated["effort"]}
        rows = claude_desktop_listing.with_anthropic_capabilities(response)["data"]
        self.assertEqual(stated["effort"], rows[0]["capabilities"]["effort"])

    def test_a_generator_is_not_advertised_as_a_reasoning_model(self) -> None:
        with mock.patch.object(
            claude_desktop_listing, "_listing_row_serves_generation", return_value=True
        ):
            rows = claude_desktop_listing.with_anthropic_capabilities(
                _response("gpt-image-2.6-flare")
            )["data"]
        self.assertNotIn("capabilities", rows[0])

    def test_a_route_without_a_ladder_gets_no_capabilities(self) -> None:
        rows = claude_desktop_listing.with_anthropic_capabilities(
            _response("nobody-knows")
        )["data"]
        self.assertNotIn("capabilities", rows[0])

    def test_the_canonical_listing_carries_the_capability_block(self) -> None:
        from litellm.llms.anthropic import common_utils

        claude_desktop_listing.install_patch()
        with mock.patch.object(
            claude_desktop_listing, "_public_context_window", return_value=None
        ):
            rows = common_utils.create_anthropic_model_list_response(
                [{"id": "grok-4.7", "object": "model"}]
            )["data"]
        self.assertTrue(rows[0]["capabilities"]["effort"]["high"]["supported"])


class PublishedEffortLevelTests(unittest.TestCase):
    def test_codex_only_ultra_is_not_an_anthropic_effort(self) -> None:
        from young_router.core.model_contexts import ReasoningCapability

        registry = mock.Mock()
        registry.catalog_reasoning_for.return_value = ReasoningCapability(
            True, ("none", "low", "ultra"), "low"
        )
        with mock.patch(
            "young_router.proxy.reasoning._reasoning_registry", return_value=registry
        ):
            self.assertEqual(
                ("none", "low"),
                claude_desktop_listing._published_effort_levels("grok-4.7"),
            )
