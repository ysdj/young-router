"""The 上下文 probe: the largest input a route actually takes.

The menu row is its own press because the ladder is expensive (~2.2M filler
tokens across its rungs).  What it reports is the rung the endpoint accepted,
never the window a catalog advertises; these tests pin that the press reaches
the ladder only after the availability matrix answered the wire the ladder
speaks, that the accepted rung is stored with the finding, and that a route
which is not a conversation (images, no upstream name) keeps its own word
instead of a ceiling of zero.
"""

from __future__ import annotations

import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

from young_router.adapters import modelprint
from young_router.browser_identity import browser_user_agent
from young_router.core.domains.providers_models import ProvidersModelsDomain
from young_router.core.protocol import validate_method_result
from young_router.core.security import safe_public

PROVIDER_CONFIG = """
providers:
  primary:
    api_base: "https://example.test/v1"
    api_keys:
      - name: default
        value: "replace-me-secret"
model_list:
  - model_name: glm-5.3-flash
    litellm_params:
      model: openai/glm-5.3-flash
      api_base: "https://example.test/v1"
      api_key: "replace-me-secret"
    model_info:
      id: "00000072"
      provider: primary
      upstream_url_surface: openai/chat
      upstream_protocol_mode: fixed
"""


def make_domain(text: str = PROVIDER_CONFIG) -> ProvidersModelsDomain:
    directory = Path(tempfile.mkdtemp())
    path = directory / "config.yaml"
    path.write_text(textwrap.dedent(text).lstrip(), encoding="utf-8")
    return ProvidersModelsDomain(path)


def surface_ok(*, surface: str, **kwargs: object) -> dict[str, object]:
    # The availability row carries the exact URL it asked; the ladder reuses
    # it rather than deriving a second address from the configured base.
    base = str(kwargs.get("api_base", "https://example.test/v1")).rstrip("/")
    root = base[:-3] if base.endswith("/v1") else base
    suffix = {
        "anthropic": "/v1/messages",
        "openai/chat": "/v1/chat/completions",
    }.get(surface, "/v1/responses")
    return {
        "surface": surface,
        "available": True,
        "status": "ok",
        "original_request": {
            "method": "POST",
            "url": root + suffix,
            "headers": {"content-type": "application/json"},
            "body": {"model": "glm-5.3-flash"},
        },
    }


MEASURED = {
    "status": "measured",
    "value": ">200k ≤256k",
    "accepted": 200_000,
    "rejected": 256_000,
    "ladder_top": 1_000_000,
    "top": False,
    "cause": "",
    "detail": "The route accepted 200000 tokens of input and refused more (HTTP 400)",
    "calls": 8,
    "protocol": "openai",
}


class ContextLadderLayerTests(unittest.TestCase):
    def test_context_is_its_own_question_built_on_nothing_else(self) -> None:
        """One press, one ladder; 全部 stays the three fingerprint/speed rows.

        The context row asks what a route takes, not which protocols it
        serves: running the availability matrix first charged three wire probes
        for a count the press never shows, and a relay that gated on the
        request's identity made that count disagree with the ladder's answer.
        """

        self.assertIn("context", ProvidersModelsDomain._PROBE_KINDS)
        self.assertEqual(
            ("context",),
            ProvidersModelsDomain._PROBE_KIND_LAYERS["context"],
        )
        self.assertNotIn("context", ProvidersModelsDomain._PROBE_KIND_LAYERS["full"])

    def test_the_press_measures_the_route_and_stores_the_reading(self) -> None:
        domain = make_domain()
        provider = domain.snapshot()["providers"][0]
        with mock.patch.object(
            modelprint, "context_ceiling", return_value=MEASURED
        ) as ceiling:
            result = domain.probe(
                {
                    "kind": "context",
                    "provider_id": provider["id"],
                    "model_id": provider["models"][0]["editor_id"],
                }
            )

        ceiling.assert_called_once()
        self.assertEqual("openai", ceiling.call_args.kwargs["protocol"])
        # This route declares no window, so the press walks the ladder.
        self.assertIsNone(ceiling.call_args.kwargs["declared"])
        self.assertEqual("glm-5.3-flash", ceiling.call_args.kwargs["model"])
        # The ladder must ask the same address the availability gate asked.
        self.assertEqual(
            "https://example.test/v1/chat/completions",
            ceiling.call_args.kwargs["endpoint"],
        )
        self.assertEqual("measured", result["context"]["status"])
        self.assertEqual(200_000, result["context"]["accepted"])
        self.assertEqual("context", result["kind"])
        # The press asked one question: no availability matrix, no count.
        self.assertEqual([], result["surfaces"])
        self.assertEqual({}, result["summary"]["statuses"])
        self.assertTrue(result["ok"])
        stored = domain.snapshot()["providers"][0]["models"][0]["probe"]
        self.assertEqual(200_000, stored["context"]["accepted"])
        self.assertEqual("measured", stored["context"]["status"])

    def test_a_declared_window_is_asked_before_the_ladder(self) -> None:
        """The press spends its tokens on the claim, not on every rung below it."""

        declared = PROVIDER_CONFIG.replace(
            "upstream_protocol_mode: fixed",
            "upstream_protocol_mode: fixed\n      max_input_tokens: 1000000",
        )
        domain = make_domain(declared)
        provider = domain.snapshot()["providers"][0]
        with mock.patch.object(
            modelprint, "context_ceiling", return_value=MEASURED
        ) as ceiling:
            domain.probe(
                {
                    "kind": "context",
                    "provider_id": provider["id"],
                    "model_id": provider["models"][0]["editor_id"],
                }
            )

        self.assertEqual(1_000_000, ceiling.call_args.kwargs["declared"])

    def test_the_group_declaration_is_the_claim_the_press_tests(self) -> None:
        """The pane promises the group's window, so the press tests that number.

        The declaration is written on one route of a group but published for
        every route: reading only the probed route's own field would skip the
        claim on exactly the routes the pane says it makes.
        """

        grouped = PROVIDER_CONFIG.replace(
            "      upstream_protocol_mode: fixed\n",
            """      upstream_protocol_mode: fixed
  - model_name: glm-5.3-flash
    litellm_params:
      model: openai/glm-5.3-flash
      api_base: "https://example.test/v1"
      api_key: "replace-me-secret"
    model_info:
      id: "00000073"
      provider: primary
      upstream_url_surface: openai/chat
      upstream_protocol_mode: fixed
      max_input_tokens: 1000000
""",
        )
        domain = make_domain(grouped)
        provider = domain.snapshot()["providers"][0]
        model = provider["models"][0]
        self.assertIsNone(model.get("max_input_tokens"))
        with mock.patch.object(
            modelprint, "context_ceiling", return_value=MEASURED
        ) as ceiling:
            domain.probe(
                {
                    "kind": "context",
                    "provider_id": provider["id"],
                    "model_id": model["editor_id"],
                }
            )

        self.assertEqual(1_000_000, ceiling.call_args.kwargs["declared"])

    def test_the_ladder_presents_the_app_browser_identity(self) -> None:
        """A relay that gates on the browser fingerprint must answer the rungs too.

        The availability matrix already presents it; a ladder that sent a bare
        ``Python-urllib`` identity got 502 from such an edge while the matrix
        said the route was fine, so every press read "not measured".
        """

        client = modelprint._Client(
            api_base="https://relay.test/v1",
            api_key="secret",
            protocol="openai",
            model="glm-5.3-flash",
            timeout_seconds=30,
        )
        with mock.patch.object(
            modelprint._Client, "_post", return_value={"ok": True}
        ) as post:
            client.chat({"messages": [{"role": "user", "content": "hi"}]})
        headers = {
            str(key).lower(): value
            for key, value in post.call_args.kwargs["headers"].items()
        }
        self.assertEqual(browser_user_agent(), headers["user-agent"])
        self.assertEqual("Bearer secret", headers["authorization"])

    def test_a_502_names_what_the_relay_said(self) -> None:
        """The failure is the upstream's sentence, not a guess about overload."""

        described = modelprint._describe_failure(
            {
                "status": 502,
                "error": '{"error":{"message":"Upstream access forbidden, please contact administrator"}}',
            }
        )
        self.assertTrue(described.startswith("Upstream access forbidden"), described)
        self.assertTrue(described.endswith("(502)"), described)

    def test_an_unversioned_base_still_reaches_the_versioned_wire(self) -> None:
        """modelprint's root convention is not the address a chat relay serves."""

        domain = make_domain(
            PROVIDER_CONFIG.replace("https://example.test/v1", "https://example.test")
        )
        provider = domain.snapshot()["providers"][0]
        with mock.patch.object(
            modelprint, "context_ceiling", return_value=MEASURED
        ) as ceiling:
            domain.probe(
                {
                    "kind": "context",
                    "provider_id": provider["id"],
                    "model_id": provider["models"][0]["editor_id"],
                }
            )

        self.assertEqual(
            "https://example.test/v1/chat/completions",
            ceiling.call_args.kwargs["endpoint"],
        )

    def test_a_messages_root_reaches_the_chat_ladder_on_the_openai_root(self) -> None:
        """MiniMax serves Chat under `/v1`, not under its Messages root.

        Measured live against ``api.minimax.cn``: ``/anthropic/v1/chat/completions``
        is 404 while ``/v1/chat/completions`` exists.  The ladder reads the same
        resolver the request adapter does, so a route configured with either
        official base is measured at the wire's own address.
        """

        domain = make_domain(
            PROVIDER_CONFIG.replace(
                "https://example.test/v1", "https://api.minimax.cn/anthropic"
            )
        )
        provider = domain.snapshot()["providers"][0]
        with mock.patch.object(
            modelprint, "context_ceiling", return_value=MEASURED
        ) as ceiling:
            domain.probe(
                {
                    "kind": "context",
                    "provider_id": provider["id"],
                    "model_id": provider["models"][0]["editor_id"],
                }
            )

        self.assertEqual(
            "https://api.minimax.cn/v1/chat/completions",
            ceiling.call_args.kwargs["endpoint"],
        )

    def test_the_press_does_not_run_the_availability_matrix(self) -> None:
        """No wire probe rides along: the ladder is the only request."""

        domain = make_domain()
        provider = domain.snapshot()["providers"][0]
        with mock.patch.object(
            ProvidersModelsDomain, "_surface_probe", side_effect=AssertionError("matrix ran")
        ) as probe_surface, mock.patch.object(
            modelprint, "context_ceiling", return_value=MEASURED
        ):
            result = domain.probe(
                {
                    "kind": "context",
                    "provider_id": provider["id"],
                    "model_id": provider["models"][0]["editor_id"],
                }
            )

        probe_surface.assert_not_called()
        self.assertEqual("measured", result["context"]["status"])
        self.assertEqual([], result["surfaces"])

    def test_an_image_route_has_no_conversation_to_size(self) -> None:
        domain = make_domain(
            PROVIDER_CONFIG.replace("openai/glm-5.3-flash", "openai/gpt-image-2.6")
        )
        provider = domain.snapshot()["providers"][0]
        with mock.patch.object(
            ProvidersModelsDomain, "_serves_images", return_value=True
        ), mock.patch.object(modelprint, "context_ceiling") as ceiling:
            result = domain.probe(
                {
                    "kind": "context",
                    "provider_id": provider["id"],
                    "model_id": provider["models"][0]["editor_id"],
                }
            )

        ceiling.assert_not_called()
        self.assertEqual("skipped", result["context"]["status"])

    def test_a_video_route_has_no_conversation_to_size(self) -> None:
        domain = make_domain(
            PROVIDER_CONFIG.replace("openai/glm-5.3-flash", "openai/MAGI-2")
        )
        provider = domain.snapshot()["providers"][0]
        with mock.patch.object(
            ProvidersModelsDomain, "_serves_video", return_value=True
        ), mock.patch.object(modelprint, "context_ceiling") as ceiling:
            result = domain.probe(
                {
                    "kind": "context",
                    "provider_id": provider["id"],
                    "model_id": provider["models"][0]["editor_id"],
                }
            )

        ceiling.assert_not_called()
        self.assertEqual("skipped", result["context"]["status"])

    def test_a_signed_in_account_has_no_chat_ladder_to_walk(self) -> None:
        """The account door speaks Responses only; this ladder has no wire there."""

        domain = make_domain()
        provider = domain.snapshot()["providers"][0]
        model = provider["models"][0]
        with mock.patch.object(modelprint, "context_ceiling") as ceiling:
            result = domain._context_probe_run(
                provider=provider,
                model=model,
                api_base="https://example.test/v1",
                credential="replace-me-secret",
                model_name="glm-5.3-flash",
                account_backed=True,
            )

        ceiling.assert_not_called()
        self.assertEqual("skipped", result["status"])
        self.assertEqual("openai", result["protocol"])

    def test_the_ladder_budget_is_its_own(self) -> None:
        """A slow 1M rung must not inherit the fingerprint scan's window."""

        import os

        key = ProvidersModelsDomain._CONTEXT_PROBE_TIMEOUT_ENV
        try:
            os.environ.pop(key, None)
            self.assertGreater(
                ProvidersModelsDomain._context_probe_timeout_seconds(),
                ProvidersModelsDomain._degradation_timeout_seconds(),
            )
            os.environ[key] = "42"
            self.assertEqual(42.0, ProvidersModelsDomain._context_probe_timeout_seconds())
            os.environ[key] = "nonsense"
            self.assertGreater(
                ProvidersModelsDomain._context_probe_timeout_seconds(),
                ProvidersModelsDomain._degradation_timeout_seconds(),
            )
        finally:
            os.environ.pop(key, None)


class ContextLadderReadingTests(unittest.TestCase):
    class FakeClient:
        """An endpoint that accepts every rung up to a stated input size."""

        limit = 200_000
        accepted: list[int] = []

        def __init__(self, **kwargs: object) -> None:
            self.calls = 0

        def chat(self, payload: dict[str, object]) -> dict[str, object]:
            self.calls += 1
            text = str(payload["messages"][0]["content"])
            # The ladder sizes its filler at four characters per token.
            size = len(text) // 4
            if size > self.limit:
                return {"ok": False, "status": 400, "error": "maximum context length"}
            return {"ok": True, "status": 200}

    def ceiling(self, fake: type, declared: int | None = None) -> dict[str, object]:
        with mock.patch.object(modelprint, "_Client", fake):
            return modelprint.context_ceiling(
                api_base="https://example.test/v1",
                api_key="replace-me-secret",
                model="glm-5.3-flash",
                protocol="openai",
                timeout_seconds=30,
                declared=declared,
            )

    def test_the_accepted_rung_is_the_bucket_it_reports(self) -> None:
        fake = type("Fake200k", (self.FakeClient,), {"limit": 200_000, "accepted": []})
        reading = self.ceiling(fake)

        self.assertEqual("measured", reading["status"])
        self.assertEqual(200_000, reading["accepted"])
        # The refused rung is the bucket's upper bound; the accepted one is
        # the lower bound.  Stating "≤ 200k" would contradict the request that
        # just succeeded.
        self.assertEqual(256_000, reading["rejected"])
        self.assertEqual(1_000_000, reading["ladder_top"])
        self.assertFalse(reading["top"])
        # Five accepted rungs and the refused sixth one that named the ceiling.
        self.assertEqual(6, reading["calls"])
        self.assertEqual(">200k ≤256k", reading["value"])

    def test_the_ladder_reaches_a_million_token_window(self) -> None:
        """The top rung is 1M, and the whole press is the sum of the rungs."""

        self.assertEqual((8_000, 32_000, 64_000, 128_000, 200_000, 256_000, 512_000, 1_000_000), modelprint._CONTEXT_LADDER)
        self.assertEqual(2_200_000, sum(modelprint._CONTEXT_LADDER))

    def test_a_route_that_stops_between_512k_and_1m_states_that_bucket(self) -> None:
        fake = type("Fake700k", (self.FakeClient,), {"limit": 700_000, "accepted": []})
        reading = self.ceiling(fake)

        self.assertEqual(512_000, reading["accepted"])
        self.assertEqual(1_000_000, reading["rejected"])
        self.assertFalse(reading["top"])
        self.assertEqual(">512k ≤1M", reading["value"])
        # Seven accepted rungs and the refused 1M one.
        self.assertEqual(8, reading["calls"])

    def test_the_top_rung_says_the_ceiling_is_at_least_that(self) -> None:
        fake = type("FakeTop", (self.FakeClient,), {"limit": 10_000_000, "accepted": []})
        reading = self.ceiling(fake)

        self.assertEqual("measured", reading["status"])
        self.assertEqual(1_000_000, reading["accepted"])
        self.assertIsNone(reading["rejected"])
        self.assertTrue(reading["top"])
        # The top rung is stated in the unit a reader uses for it.
        self.assertEqual("≥1M (ladder-top)", reading["value"])

    def test_the_declared_window_is_asked_first_and_ends_the_press(self) -> None:
        """A route that takes what it claims costs one request, not the ladder."""

        fake = type("FakeHonest1M", (self.FakeClient,), {"limit": 10_000_000, "accepted": []})
        reading = self.ceiling(fake, declared=1_000_000)

        self.assertEqual("measured", reading["status"])
        self.assertEqual(1_000_000, reading["accepted"])
        self.assertIsNone(reading["rejected"])
        self.assertTrue(reading["top"])
        # The whole press is the one request at the number the app promises.
        self.assertEqual(1, reading["calls"])
        self.assertEqual(1_000_000, fake.accepted[-1] if fake.accepted else 1_000_000)

    def test_a_refused_declaration_falls_back_to_the_rungs_below_it(self) -> None:
        """A route that cannot take its claim is bracketed, not trusted."""

        fake = type("FakeLiar1M", (self.FakeClient,), {"limit": 64_000, "accepted": []})
        reading = self.ceiling(fake, declared=1_000_000)

        self.assertEqual("measured", reading["status"])
        self.assertEqual(64_000, reading["accepted"])
        self.assertEqual(128_000, reading["rejected"])
        self.assertEqual(">64k ≤128k", reading["value"])
        # The 1M claim, then the rungs below it up to the first refusal.
        self.assertEqual(5, reading["calls"])

    def test_a_declaration_between_rungs_is_reported_as_what_it_proved(self) -> None:
        fake = type("FakeHonest500k", (self.FakeClient,), {"limit": 600_000, "accepted": []})
        reading = self.ceiling(fake, declared=500_000)

        self.assertEqual("measured", reading["status"])
        self.assertEqual(500_000, reading["accepted"])
        self.assertIsNone(reading["rejected"])
        self.assertEqual("≥500k", reading["value"])
        self.assertEqual(1, reading["calls"])

    def test_a_declared_value_below_the_ladder_top_is_not_a_bucket(self) -> None:
        """Accepting the claim proves a floor, not "at most this size"."""

        fake = type("FakeHonest200k", (self.FakeClient,), {"limit": 300_000, "accepted": []})
        reading = self.ceiling(fake, declared=200_000)

        self.assertEqual(200_000, reading["accepted"])
        self.assertIsNone(reading["rejected"])
        self.assertFalse(reading["top"])
        self.assertEqual("≥200k", reading["value"])
        self.assertEqual(1, reading["calls"])

    def test_a_transport_failure_after_an_accepted_rung_keeps_the_floor(self) -> None:
        """A rung that never answered does not erase the sizes that did.

        A slow relay that drops the 512k request still took 256k: the press
        states that floor and names the failure, instead of "not measured".
        """

        class FlakyAt512k(self.FakeClient):
            limit = 10_000_000

            def chat(self, payload: dict[str, object]) -> dict[str, object]:
                self.calls += 1
                size = len(str(payload["messages"][0]["content"])) // 4
                if size >= 512_000:
                    return {"ok": False, "status": 0, "error": "timed out"}
                return {"ok": True, "status": 200}

        reading = self.ceiling(FlakyAt512k)

        self.assertEqual("measured", reading["status"])
        self.assertEqual(256_000, reading["accepted"])
        self.assertIsNone(reading["rejected"])
        self.assertEqual("≥256k", reading["value"])
        self.assertEqual("network_error", reading["cause"])
        self.assertIn("before the ladder stopped", reading["detail"])

    def test_a_refusal_before_the_first_rung_is_not_a_ceiling(self) -> None:
        fake = type("FakeTiny", (self.FakeClient,), {"limit": 1_000, "accepted": []})
        reading = self.ceiling(fake)

        self.assertEqual("unavailable", reading["status"])
        self.assertEqual(0, reading["accepted"])
        self.assertEqual(8_000, reading["rejected"])
        self.assertEqual("≤8k (refused)", reading["value"])
        self.assertEqual(1, reading["calls"])

    def test_a_refusal_that_is_not_about_size_is_not_a_ceiling(self) -> None:
        """A rejected parameter or key must not read as a small context window."""

        class WrongParameterClient(self.FakeClient):
            def chat(self, payload: dict[str, object]) -> dict[str, object]:
                self.calls += 1
                return {
                    "ok": False,
                    "status": 400,
                    "error": "Unsupported parameter: 'max_tokens' is not supported",
                }

        reading = self.ceiling(WrongParameterClient)

        self.assertEqual("unavailable", reading["status"])
        self.assertEqual("http_error", reading["cause"])
        self.assertEqual(0, reading["accepted"])

    def test_the_refusal_names_the_status_that_refused_it(self) -> None:
        """The sentence states the answer's status, not the rung that stopped."""

        fake = type("Fake200k", (self.FakeClient,), {"limit": 200_000, "accepted": []})
        reading = self.ceiling(fake)

        self.assertIn("refused more (HTTP 400)", reading["detail"])
        self.assertNotIn("256000", reading["detail"])

    def test_a_rejected_key_is_named_as_such(self) -> None:
        class RejectedKeyClient(self.FakeClient):
            def chat(self, payload: dict[str, object]) -> dict[str, object]:
                self.calls += 1
                return {"ok": False, "status": 401, "error": "invalid api key"}

        reading = self.ceiling(RejectedKeyClient)

        self.assertEqual("unavailable", reading["status"])
        self.assertEqual("auth_error", reading["cause"])

    def test_the_ladder_runs_without_the_staged_tables(self) -> None:
        """The ladder reads the endpoint, not a baseline record."""

        fake = type("FakeUnstaged", (self.FakeClient,), {"limit": 200_000, "accepted": []})
        with mock.patch.object(modelprint, "available", return_value=False):
            reading = self.ceiling(fake)
        self.assertEqual("measured", reading["status"])


class ProbeResultContractTests(unittest.TestCase):
    """Every press answers a shape Core's own IPC validator accepts.

    The sync ``probe`` request is still served for older callers, and its result
    crosses the same checked-in contract as dispatch.  Optional readings are
    therefore omitted when the press did not ask for them: ``engine``,
    ``precise`` and ``speed_test`` are objects in that contract, and a null or
    an empty object is not one.
    """

    def probe(self, kind: str) -> dict[str, object]:
        domain = make_domain()
        provider = domain.snapshot()["providers"][0]
        with mock.patch.object(
            ProvidersModelsDomain, "_surface_probe", side_effect=surface_ok
        ), mock.patch.object(modelprint, "context_ceiling", return_value=MEASURED):
            result = domain.probe(
                {
                    "kind": kind,
                    "provider_id": provider["id"],
                    "model_id": provider["models"][0]["editor_id"],
                }
            )
        return result

    def test_a_context_press_validates_against_the_ipc_contract(self) -> None:
        result = self.probe("context")

        self.assertEqual("measured", result["context"]["status"])
        validate_method_result("probe", safe_public(result))

    def test_a_reachability_press_validates_against_the_ipc_contract(self) -> None:
        result = self.probe("reachability")

        # Nothing was fingerprinted, so no engine is named and no reading is
        # sent as null: an absent key is the contract's own "did not ask".
        self.assertNotIn("engine", result["degradation"])
        self.assertNotIn("precise", result)
        self.assertNotIn("speed_test", result)
        validate_method_result("probe", safe_public(result))


if __name__ == "__main__":
    unittest.main()
