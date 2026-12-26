from __future__ import annotations

import os
import unittest
from unittest import mock

from young_router.api_base import (
    api_base_for_surface,
    apply_surface_api_base,
    canonical_base_url,
    infer_api_surface,
    is_unversioned_anthropic_messages_endpoint,
    normalize_configured_api_base,
    service_root,
)


class APIBaseTests(unittest.TestCase):
    def test_canonical_base_url_groups_configured_and_surface_endpoint_spellings(self) -> None:
        expected = "https://api.example.test"
        for source in (
            "https://api.example.test",
            "api.example.test",
            "https://api.example.test/",
            "https://api.example.test/v1",
            "https://api.example.test/v1/",
            "https://api.example.test/v1/chat/completions",
            "https://api.example.test/v1/responses",
            "https://api.example.test/v1/messages",
            "https://api.example.test/v1/models",
            "https://api.example.test/anthropic",
            "https://api.example.test/anthropic/v1/messages",
            "https://api.example.test/openai/v1",
            "HTTPS://API.EXAMPLE.TEST:443/V1",
        ):
            with self.subTest(source=source):
                self.assertEqual(canonical_base_url(source), expected)

        self.assertEqual(
            canonical_base_url("https://api.example.test/gateway/v1"),
            "https://api.example.test/gateway",
        )
        self.assertEqual(
            canonical_base_url("https://api.example.test/gateway/v1/messages"),
            "https://api.example.test/gateway",
        )
        self.assertEqual(
            canonical_base_url("http://127.0.0.1:8080/v1"),
            "http://127.0.0.1:8080",
        )
        self.assertEqual(
            canonical_base_url("http://[::1]:8080/v1"),
            "http://[::1]:8080",
        )
        self.assertEqual(
            canonical_base_url("https://api.example.test:8443/v1"),
            "https://api.example.test:8443",
        )
        self.assertEqual(
            canonical_base_url("https://user:pass@api.example.test/v1"),
            "https://api.example.test",
        )
        self.assertEqual(
            canonical_base_url("os.environ/UNSET_BASE_URL"),
            "os.environ/UNSET_BASE_URL",
        )
        with mock.patch.dict(
            os.environ, {"YOUNG_ROUTER_TEST_RESOLVED_BASE": "http://127.0.0.1:9090/v1"}
        ):
            self.assertEqual(
                canonical_base_url("os.environ/YOUNG_ROUTER_TEST_RESOLVED_BASE"),
                "http://127.0.0.1:9090",
            )
        self.assertEqual(canonical_base_url(""), "")
        self.assertEqual(canonical_base_url(None), "")

    def test_normalize_configured_api_base_accepts_root_version_and_full_endpoint_forms(self) -> None:
        cases = {
            "https://api.example.test": "https://api.example.test/v1",
            "api.example.test": "https://api.example.test/v1",
            "https://api.example.test/": "https://api.example.test/v1",
            "https://api.example.test/v1": "https://api.example.test/v1",
            "https://api.example.test/v1/": "https://api.example.test/v1",
            "https://api.example.test/v1/chat/completions": "https://api.example.test/v1/chat/completions",
            "https://api.example.test/chat/completions/": "https://api.example.test/chat/completions",
            "https://api.example.test/v1/responses": "https://api.example.test/v1/responses",
            "https://api.example.test/v1/messages/": "https://api.example.test/v1/messages",
            "https://api.example.test/messages": "https://api.example.test/messages",
            "https://api.example.test/v1/completions": "https://api.example.test/v1/completions",
            "https://api.example.test/v1/images/generations": "https://api.example.test/v1/images/generations",
            "https://api.example.test/gateway/v1/messages": "https://api.example.test/gateway/v1/messages",
        }
        for source, expected in cases.items():
            with self.subTest(source=source):
                self.assertEqual(normalize_configured_api_base(source), expected)

    def test_surface_base_removes_any_supplied_endpoint_without_duplicate_suffixes(self) -> None:
        cases = (
            ("https://api.example.test", "https://api.example.test/v1"),
            ("api.example.test", "https://api.example.test/v1"),
            ("https://api.example.test/v1", "https://api.example.test/v1"),
            ("https://api.example.test/v1/chat/completions", "https://api.example.test/v1"),
            ("https://api.example.test/chat/completions", "https://api.example.test"),
            ("https://api.example.test/v1/messages", "https://api.example.test/v1"),
            ("https://api.example.test/messages", "https://api.example.test"),
            ("https://api.example.test/v1/responses", "https://api.example.test/v1"),
            ("https://api.example.test/v1/completions", "https://api.example.test/v1"),
        )
        for surface in ("openai/responses", "openai/chat"):
            for source, expected in cases:
                with self.subTest(surface=surface, source=source):
                    self.assertEqual(api_base_for_surface(source, surface), expected)

    def test_anthropic_surface_uses_the_complete_messages_endpoint_once(self) -> None:
        cases = {
            "https://api.example.test": "https://api.example.test/v1/messages",
            "api.example.test": "https://api.example.test/v1/messages",
            "https://api.example.test/": "https://api.example.test/v1/messages",
            "https://api.example.test/v1": "https://api.example.test/v1/messages",
            "https://api.example.test/v1/": "https://api.example.test/v1/messages",
            "https://api.example.test/v1/messages": "https://api.example.test/v1/messages",
            "https://api.example.test/v1/chat/completions": "https://api.example.test/v1/messages",
            "https://api.example.test/messages": "https://api.example.test/messages",
            "https://api.example.test/gateway/v1/messages": "https://api.example.test/gateway/v1/messages",
        }
        for source, expected in cases.items():
            with self.subTest(source=source):
                self.assertEqual(api_base_for_surface(source, "anthropic"), expected)

    def test_documented_services_mount_messages_on_their_own_root(self) -> None:
        """DeepSeek's Messages root is `/anthropic`, not its OpenAI base.

        Every one of these spellings is the OpenAI base of the same service,
        so all of them must resolve to the one Messages endpoint the service
        documents.  Building it from the OpenAI base sent the request to
        `https://api.deepseek.com/v1/messages`, which answers 404.
        """

        expected = "https://api.deepseek.com/anthropic/v1/messages"
        for source in (
            "https://api.deepseek.com",
            "api.deepseek.com",
            "https://api.deepseek.com/",
            "https://api.deepseek.com/v1",
            "https://api.deepseek.com/v1/",
            "https://api.deepseek.com/v1/chat/completions",
            "https://api.deepseek.com/chat/completions",
            "https://api.deepseek.com/v1/messages",
            "https://api.deepseek.com/messages",
            "https://api.deepseek.com/anthropic",
            "https://api.deepseek.com/anthropic/v1",
            "https://api.deepseek.com/anthropic/v1/messages",
        ):
            with self.subTest(source=source):
                self.assertEqual(api_base_for_surface(source, "anthropic"), expected)

    def test_minimax_reaches_each_wire_from_whichever_official_base_is_configured(self) -> None:
        """Either MiniMax base reaches all three wires, and neither is a prefix.

        MiniMax publishes its OpenAI wires at ``https://api.minimax.cn/v1`` and
        its Messages wire at ``https://api.minimax.cn/anthropic`` -- the China
        station's spelling; the global station splits the same way on
        ``api.minimax.io``, and ``api.minimaxi.com`` is the host LiteLLM's own
        MiniMax adapter names.  Measured live (2026-12-11): ``/v1/messages``
        and ``/anthropic/v1/chat/completions`` both answer 404, while
        ``/v1/chat/completions``, ``/v1/responses`` and
        ``/anthropic/v1/messages`` exist.  A route is therefore served at the
        wire's own root, not at whichever official base the user typed.
        """

        hosts = ("api.minimax.cn", "api.minimax.io", "api.minimaxi.com")
        paths = (
            "",
            "/",
            "/v1",
            "/v1/",
            "/v1/chat/completions",
            "/v1/responses",
            "/v1/models",
            "/v1/messages",
            "/models",
            "/messages",
            "/anthropic",
            "/anthropic/",
            "/anthropic/v1",
            "/anthropic/v1/messages",
            "/anthropic/v1/models",
        )
        for host in hosts:
            for path in paths:
                source = f"https://{host}{path}"
                with self.subTest(source=source):
                    self.assertEqual(
                        f"https://{host}/anthropic/v1/messages",
                        api_base_for_surface(source, "anthropic"),
                    )
                    for surface in ("openai/chat", "openai/responses"):
                        self.assertEqual(
                            f"https://{host}/v1",
                            api_base_for_surface(source, surface),
                        )

    def test_minimax_base_spellings_are_stored_as_the_user_named_them(self) -> None:
        """The configured base keeps its shape; each wire is resolved per turn."""

        self.assertEqual(
            "https://api.minimax.cn/anthropic",
            normalize_configured_api_base("https://api.minimax.cn/anthropic"),
        )
        self.assertEqual(
            "https://api.minimax.cn/anthropic/v1/models",
            f"{service_root('https://api.minimax.cn/anthropic')}/v1/models",
        )
        self.assertEqual(
            "https://api.minimax.cn/anthropic/v1/models",
            f"{service_root('https://api.minimax.cn/anthropic/v1')}/v1/models",
        )
        self.assertEqual(
            "https://api.minimax.cn/v1",
            normalize_configured_api_base("https://api.minimax.cn/v1"),
        )
        self.assertEqual(
            "https://api.minimax.cn/v1/models",
            f"{service_root('https://api.minimax.cn/v1')}/v1/models",
        )
        self.assertEqual(
            "https://api.minimax.cn/openai",
            normalize_configured_api_base("https://api.minimax.cn/openai"),
        )

    def test_the_base_url_names_the_wire_when_it_states_one(self) -> None:
        cases = {
            "https://api.minimax.cn/anthropic": "anthropic",
            "https://api.minimax.cn/anthropic/v1": "anthropic",
            "https://api.minimax.cn/anthropic/v1/messages": "anthropic",
            "https://api.example.test/messages": "anthropic",
            "https://api.example.test/v1/responses": "openai/responses",
            "https://api.example.test/responses": "openai/responses",
            "https://api.minimax.cn/v1": None,
            "https://api.minimax.cn/openai": None,
            "https://api.example.test/gateway": None,
        }
        for source, expected in cases.items():
            with self.subTest(source=source):
                self.assertEqual(infer_api_surface(source), expected)

    def test_documented_messages_root_leaves_the_openai_wires_on_the_openai_base(self) -> None:
        for surface in ("openai/chat", "openai/responses"):
            with self.subTest(surface=surface):
                self.assertEqual(
                    api_base_for_surface("https://api.deepseek.com", surface),
                    "https://api.deepseek.com/v1",
                )
                self.assertEqual(
                    api_base_for_surface("https://api.deepseek.com/v1", surface),
                    "https://api.deepseek.com/v1",
                )

    def test_documented_messages_root_is_matched_on_the_exact_host(self) -> None:
        """A lookalike host is a different service and keeps its own shape."""

        cases = {
            "https://api.deepseek.com.example.test": "https://api.deepseek.com.example.test/v1/messages",
            "https://api.deepseek.com.example.test/v1": "https://api.deepseek.com.example.test/v1/messages",
            "https://notapi.deepseek.com": "https://notapi.deepseek.com/v1/messages",
            "https://api.deepseek.company": "https://api.deepseek.company/v1/messages",
            "https://api.minimax.cn.example.test": "https://api.minimax.cn.example.test/v1/messages",
            "https://api.minimax.cn.example.test/v1": "https://api.minimax.cn.example.test/v1/messages",
            "https://notapi.minimax.io": "https://notapi.minimax.io/v1/messages",
            "https://api.minimax.company": "https://api.minimax.company/v1/messages",
        }
        for source, expected in cases.items():
            with self.subTest(source=source):
                self.assertEqual(api_base_for_surface(source, "anthropic"), expected)

    def test_a_lookalike_anthropic_base_is_not_mapped_back_to_a_v1_root(self) -> None:
        """The reverse mapping is as host-exact as the sibling itself."""

        cases = {
            "https://api.minimax.cn.example.test/anthropic": "https://api.minimax.cn.example.test/anthropic/v1",
            "https://api.minimax.cn.example.test/anthropic/v1": "https://api.minimax.cn.example.test/anthropic/v1",
            "https://api.deepseek.com.example.test/anthropic": "https://api.deepseek.com.example.test/anthropic/v1",
            "https://notapi.minimax.io/anthropic/v1": "https://notapi.minimax.io/anthropic/v1",
        }
        for source, expected in cases.items():
            with self.subTest(source=source):
                for surface in ("openai/chat", "openai/responses"):
                    self.assertEqual(expected, api_base_for_surface(source, surface))

    def test_documented_messages_root_keeps_a_configured_path(self) -> None:
        """A user-supplied path stays the service root it already named."""

        self.assertEqual(
            api_base_for_surface("https://api.deepseek.com/beta", "anthropic"),
            "https://api.deepseek.com/beta/v1/messages",
        )
        self.assertEqual(
            api_base_for_surface("https://api.minimax.cn/beta", "openai/chat"),
            "https://api.minimax.cn/beta/v1",
        )

    def test_documented_messages_root_reaches_request_and_metadata_together(self) -> None:
        request = {
            "litellm_params": {"api_base": "https://api.deepseek.com/v1"},
            "litellm_metadata": {"api_base": "https://api.deepseek.com/v1"},
        }

        self.assertTrue(apply_surface_api_base(request, "anthropic"))
        self.assertEqual(
            request["litellm_params"]["api_base"],
            "https://api.deepseek.com/anthropic/v1/messages",
        )
        self.assertEqual(
            request["api_base"],
            "https://api.deepseek.com/anthropic/v1/messages",
        )
        self.assertEqual(
            request["litellm_metadata"]["api_base"],
            "https://api.deepseek.com/anthropic/v1/messages",
        )

    def test_a_documented_messages_base_reaches_the_openai_wire_too(self) -> None:
        """A route configured with MiniMax's Messages base answers Chat on /v1.

        MiniMax does not mount Chat or Responses under ``/anthropic``, so the
        request adapter must resolve the OpenAI wire from the documented table
        instead of appending its endpoint to the configured path.
        """

        request = {
            "litellm_params": {"api_base": "https://api.minimax.cn/anthropic/v1"},
            "litellm_metadata": {"api_base": "https://api.minimax.cn/anthropic/v1"},
        }

        self.assertTrue(apply_surface_api_base(request, "openai/chat"))
        self.assertEqual(request["litellm_params"]["api_base"], "https://api.minimax.cn/v1")
        self.assertEqual(request["api_base"], "https://api.minimax.cn/v1")
        self.assertEqual(request["litellm_metadata"]["api_base"], "https://api.minimax.cn/v1")

        self.assertTrue(apply_surface_api_base(request, "anthropic"))
        self.assertEqual(
            request["litellm_params"]["api_base"],
            "https://api.minimax.cn/anthropic/v1/messages",
        )
        self.assertEqual(
            request["api_base"], "https://api.minimax.cn/anthropic/v1/messages"
        )
        self.assertEqual(
            request["litellm_metadata"]["api_base"],
            "https://api.minimax.cn/anthropic/v1/messages",
        )

    def test_unversioned_anthropic_messages_endpoint_is_detected(self) -> None:
        self.assertTrue(
            is_unversioned_anthropic_messages_endpoint("https://api.example.test/messages")
        )
        self.assertTrue(
            is_unversioned_anthropic_messages_endpoint("https://api.example.test/gateway/messages")
        )
        self.assertFalse(
            is_unversioned_anthropic_messages_endpoint("https://api.example.test/v1/messages")
        )

    def test_surface_base_changes_selected_request_and_metadata_together(self) -> None:
        request = {
            "litellm_params": {"api_base": "https://api.example.test/v1/messages"},
            "litellm_metadata": {"api_base": "https://api.example.test/v1/messages"},
        }

        self.assertTrue(apply_surface_api_base(request, "openai/responses"))
        self.assertEqual(request["litellm_params"]["api_base"], "https://api.example.test/v1")
        self.assertEqual(request["api_base"], "https://api.example.test/v1")
        self.assertEqual(request["litellm_metadata"]["api_base"], "https://api.example.test/v1")

        self.assertTrue(apply_surface_api_base(request, "anthropic"))
        self.assertEqual(request["litellm_params"]["api_base"], "https://api.example.test/v1/messages")
        self.assertEqual(request["api_base"], "https://api.example.test/v1/messages")
        self.assertEqual(request["litellm_metadata"]["api_base"], "https://api.example.test/v1/messages")

    def test_surface_base_republishes_a_canonical_configured_v1_base(self) -> None:
        request = {"litellm_params": {"api_base": "https://api.example.test/v1"}}

        self.assertTrue(apply_surface_api_base(request, "openai/responses"))
        self.assertEqual(request["api_base"], "https://api.example.test/v1")

    def test_gateway_path_names_are_not_mistaken_for_complete_endpoints(self) -> None:
        for path in ("model", "chat", "response", "tenant/model"):
            with self.subTest(path=path):
                source = f"https://api.example.test/{path}"
                self.assertEqual(normalize_configured_api_base(source), f"{source}/v1")

    def test_service_root_strips_versions_and_known_endpoints(self) -> None:
        cases = {
            "https://api.example.test": "https://api.example.test",
            "https://api.example.test/v1": "https://api.example.test",
            "https://api.example.test/gateway/v1/models": "https://api.example.test/gateway",
            "https://api.example.test/api/v1/responses": "https://api.example.test/api",
            "https://api.example.test/messages": "https://api.example.test",
        }
        for source, expected in cases.items():
            with self.subTest(source=source):
                self.assertEqual(service_root(source), expected)

    def test_service_root_rejects_non_http_and_embedded_credentials(self) -> None:
        self.assertIsNone(service_root("api.example.test/v1"))
        self.assertIsNone(service_root("file:///tmp/api"))
        self.assertIsNone(service_root("https://user:password@api.example.test/v1"))



if __name__ == "__main__":
    unittest.main()
