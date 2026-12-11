"""The Claude battery: the 探测 press measures what the answers say.

The staged fingerprint table names a route from a baseline for that exact
model, and it carries none for a Claude name newer than its last revision -- so
the press that matters most reported a skip.  The battery answers from locally
graded answers instead, and these tests pin the three things that makes it
worth trusting:

* a group that serves Claude Code alone is asked again with the client's own
  marks, because a refusal once read as "0/10" and named a full model weak;
* a harness in front of the model is reported, never treated as a verdict --
  a Quick- or Kiro-backed route serves the same model at full intelligence;
* only the answers decide, so a route that rewrites ``usage`` or says it is
  something else moves nothing.
"""

from __future__ import annotations

import json
import tempfile
import textwrap
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from young_router import claude_client
from young_router.adapters import claude_bench
from young_router.core.domains.providers_models import ProvidersModelsDomain
from young_router.core.protocol import validate_method_result

CLAUDE_CONFIG = """
providers:
  claudehouse:
    api_base: "https://claude.example.test/v1"
    api_keys:
      - name: default
        value: "replace-me-secret"
model_list:
  - model_name: claude-opus-5-5
    litellm_params:
      model: anthropic/claude-opus-5-5
      api_base: "https://claude.example.test/v1"
      api_key: "replace-me-secret"
    model_info:
      id: "00000081"
      provider: claudehouse
      upstream_url_surface: anthropic
      upstream_protocol_mode: fixed
  - model_name: glm-5.3-flash
    litellm_params:
      model: openai/glm-5.3-flash
      api_base: "https://chat.example.test/v1"
      api_key: "replace-me-secret"
    model_info:
      id: "00000082"
      provider: claudehouse
      upstream_url_surface: openai/chat
      upstream_protocol_mode: fixed
"""


def make_domain(text: str = CLAUDE_CONFIG) -> ProvidersModelsDomain:
    directory = Path(tempfile.mkdtemp())
    path = directory / "config.yaml"
    path.write_text(textwrap.dedent(text).lstrip(), encoding="utf-8")
    return ProvidersModelsDomain(path)


#: The answers a full model gives, keyed by a phrase from each question.  The
#: fake upstream reads the question it was asked, so a test states what a route
#: answers rather than which request number to fake.
_ANSWERS: dict[str, str] = {
    "pens at 3 pens": "9.80",
    "smallest integer n > 1": "6",
    "7^2026 mod 13": "4",
    "positive divisors does 3600": "45",
    "books A and B are not next": "72",
    "After a 15% discount": "180",
    "A sequence starts 1, 2, 4, 7": "436",
    "5 machines take 5 minutes": "5",
    "sum is 8": "5/36",
    "define f(n) = n": "610",
    "atomic number 47": "Ag",
    "Berlin Wall fall": "1989",
    "The Magic Flute": "Mozart",
    "capital city of Australia": "Canberra",
}

_WRONG: dict[str, str] = {
    "smallest integer n > 1": "8",
    "7^2026 mod 13": "7",
    "positive divisors does 3600": "30",
    "Berlin Wall fall": "1991",
    "capital city of Australia": "Sydney",
}


class FakeClaude:
    """One Messages wire, with the behaviours a relay actually shows.

    ``gate`` refuses any request that does not look like Claude Code; ``weak``
    answers a few questions wrongly; ``injected`` reports the cache counters a
    harness's own prompt appears in; ``identity`` is what the model says it is.
    """

    def __init__(
        self,
        *,
        gate: bool = False,
        weak: bool = False,
        injected: int = 0,
        identity: str = "I'm Claude, an AI assistant made by Anthropic.",
        status: int = 0,
    ) -> None:
        self.gate = gate
        self.weak = weak
        self.injected = injected
        self.identity = identity
        self.status = status
        self.requests: list[dict[str, object]] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args: object) -> None:  # noqa: D401 - quiet
                return

            def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler
                length = int(self.headers.get("content-length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
                headers = {key.lower(): value for key, value in self.headers.items()}
                outer.requests.append({"body": body, "headers": headers, "path": self.path})
                outer.respond(self, body, headers)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}/v1"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def answer_for(self, prompt: str) -> str:
        table = dict(_ANSWERS)
        if self.weak:
            table.update(_WRONG)
        if "what are you" in prompt.lower():
            return self.identity
        for phrase, value in table.items():
            if phrase in prompt:
                return value
        return "unknown"

    def respond(self, handler: BaseHTTPRequestHandler, body: dict, headers: dict) -> None:
        if self.status:
            payload = json.dumps(
                {"error": {"message": "No available accounts", "type": "api_error"}}
            ).encode()
            handler.send_response(self.status)
            handler.send_header("content-type", "application/json")
            handler.send_header("content-length", str(len(payload)))
            handler.end_headers()
            handler.wfile.write(payload)
            return
        if self.gate and headers.get("user-agent", "").startswith("young-router-probe"):
            payload = json.dumps(
                {
                    "error": {
                        "message": "No available accounts: this group only allows Claude Code clients",
                        "type": "api_error",
                    }
                }
            ).encode()
            handler.send_response(503)
            handler.send_header("content-type", "application/json")
            handler.send_header("content-length", str(len(payload)))
            handler.end_headers()
            handler.wfile.write(payload)
            return
        prompt = json.dumps(body.get("messages") or [], ensure_ascii=False)
        answer = self.answer_for(prompt)
        payload = json.dumps(
            {
                "id": "msg_test",
                "type": "message",
                "role": "assistant",
                "model": body.get("model"),
                "content": [{"type": "text", "text": f"Reasoning…\nANSWER: {answer}"}],
                "stop_reason": "end_turn",
                "usage": {
                    "input_tokens": 12,
                    "output_tokens": 40,
                    "cache_creation_input_tokens": self.injected,
                    "cache_read_input_tokens": 0,
                    "output_tokens_details": {"thinking_tokens": 3},
                },
            }
        ).encode()
        handler.send_response(200)
        handler.send_header("content-type", "application/json")
        handler.send_header("content-length", str(len(payload)))
        handler.end_headers()
        handler.wfile.write(payload)


class ClaudeBenchTests(unittest.TestCase):
    def serve(self, **kwargs: object) -> FakeClaude:
        fake = FakeClaude(**kwargs)
        self.addCleanup(fake.close)
        return fake

    def test_the_answer_table_is_pinned(self) -> None:
        """An edited answer is a new instrument, not a fixed typo.

        The graded values are what makes the battery comparable between routes
        and between releases, so they are stated here as well: a silent edit
        would change every stored finding's meaning.
        """

        self.assertEqual(
            [
                ("Q1", "9.80"),
                ("Q2", "6"),
                ("Q3", "4"),
                ("Q4", "45"),
                ("Q5", "72"),
                ("Q6", "180"),
                ("Q7", "436"),
                ("Q8", "5"),
                ("Q9", "5/36"),
                ("Q10", "610"),
            ],
            [(name, answer) for name, _prompt, answer in claude_bench._REASONING],
        )
        self.assertEqual(
            [("K1", "Ag"), ("K2", "1989"), ("K3", "Mozart"), ("K4", "Canberra")],
            [(name, answer) for name, _prompt, answer in claude_bench._RECALL],
        )

    def test_only_a_claude_route_is_measured_by_it(self) -> None:
        self.assertTrue(claude_bench.applies("claude-opus-5-5"))
        self.assertTrue(claude_bench.applies("anthropic/Claude-Sonnet-5"))
        self.assertFalse(claude_bench.applies("glm-5.3-flash"))
        self.assertFalse(claude_bench.applies(""))
        self.assertFalse(claude_bench.plan(model="glm-5.3-flash")["includes_degradation"])
        plan = claude_bench.plan(model="claude-opus-5-5")
        self.assertTrue(plan["includes_degradation"])
        self.assertEqual("anthropic", plan["protocol"])
        self.assertEqual("claude-bench", plan["engine"]["name"])
        self.assertEqual(14, len(plan["probes"]))

    def test_a_full_route_passes_and_names_its_harness(self) -> None:
        fake = self.serve(injected=52_787, identity="I'm Quick, an AI assistant that helps you.")
        outcome = claude_bench.run(
            api_base=fake.base, api_key="secret", model="claude-opus-5-5"
        )

        self.assertIsNone(outcome["run_error"])
        self.assertEqual("passed", outcome["verdict"])
        self.assertEqual(10, outcome["measurements"]["correct"])
        self.assertEqual(4, outcome["measurements"]["recall"])
        # A harness is a property of the upstream, not a verdict about the
        # model: it is named, and the score still stands.
        self.assertEqual("quick", outcome["measurements"]["harness"])
        self.assertEqual("quick", outcome["label"])
        self.assertEqual(52_787, outcome["measurements"]["injected"])
        self.assertEqual("", outcome["measurements"]["client_gate"])
        self.assertEqual("claude-bench", outcome["engine"]["name"])

    def test_a_gated_group_is_asked_again_with_the_client_marks(self) -> None:
        fake = self.serve(gate=True)
        outcome = claude_bench.run(
            api_base=fake.base, api_key="secret", model="claude-opus-5-5"
        )

        self.assertIsNone(outcome["run_error"])
        self.assertEqual("passed", outcome["verdict"])
        self.assertEqual("claude-code", outcome["measurements"]["client_gate"])
        # The first request was the plain shape; every one after it carried the
        # marks, so the battery measured the model rather than the refusal.
        first, *rest = fake.requests
        self.assertNotIn("x-app", {key.lower() for key in first["headers"]})
        for request in rest:
            self.assertEqual("cli", request["headers"].get("x-app"))
            self.assertIn(
                claude_client.CLAUDE_CODE_USER_AGENT, request["headers"]["user-agent"]
            )
            self.assertIn("claude-code-20250219", request["headers"]["anthropic-beta"])
            self.assertTrue(request["body"].get("system"))
            self.assertTrue(str(request["body"]["metadata"]["user_id"]).startswith("{"))

    def test_weak_answers_are_the_only_thing_that_names_a_model_weak(self) -> None:
        fake = self.serve(weak=True, identity="I'm Claude, an AI assistant made by Anthropic.")
        outcome = claude_bench.run(
            api_base=fake.base, api_key="secret", model="claude-opus-5-5"
        )

        self.assertEqual("failed", outcome["verdict"])
        self.assertIn("Q2", outcome["failed"])
        self.assertEqual(7, outcome["measurements"]["correct"])
        self.assertEqual(2, outcome["measurements"]["recall"])
        # The route says it is Claude; its answers are what fell short.
        self.assertEqual("claude", outcome["measurements"]["harness"])
        self.assertEqual("claude", outcome["label"])
        self.assertLess(outcome["score"], 75)

    def test_a_recall_answer_may_name_more_than_asked(self) -> None:
        """A name answered in full is an answer, not a miss.

        The survey's own runs scored a full route four of four while this
        battery first graded "Wolfgang Amadeus Mozart" as missing "Mozart": a
        recall answer is a name inside a sentence, so the expected word counts
        where it appears as a whole word.  A reasoning answer is a value and is
        still compared whole.
        """

        class Verbose(FakeClaude):
            def answer_for(self, prompt: str) -> str:  # type: ignore[override]
                if "The Magic Flute" in prompt:
                    return "Wolfgang Amadeus Mozart"
                if "7^2026 mod 13" in prompt:
                    return "4 (checked by hand)"
                return super().answer_for(prompt)

        fake = Verbose()
        self.addCleanup(fake.close)
        outcome = claude_bench.run(
            api_base=fake.base, api_key="secret", model="claude-opus-5-5"
        )

        values = {row["name"]: row["value"] for row in outcome["probes"]}
        self.assertTrue(values["K3"].startswith("ok"))
        # A reasoning value with a comment beside it is not the value.
        self.assertTrue(values["Q3"].startswith("miss"))
        self.assertIn("Q3", outcome["failed"])

    def test_an_answer_that_never_arrived_is_not_a_wrong_answer(self) -> None:
        """A relay that reset a connection while it served the rest must not
        be graded on the requests it dropped.

        The thresholds are shares of the rows that were read, and a battery
        that read too little says so instead of naming a verdict.  Counting a
        502 as a miss is the mistake that once read a refusal as "0/10".
        """

        class Flaky(FakeClaude):
            def respond(self, handler, body, headers):  # type: ignore[override]
                prompt = json.dumps(body.get("messages") or [], ensure_ascii=False)
                if "Berlin Wall" in prompt:
                    handler.send_response(502)
                    handler.send_header("content-length", "0")
                    handler.end_headers()
                    return
                super().respond(handler, body, headers)

        fake = Flaky()
        self.addCleanup(fake.close)
        outcome = claude_bench.run(
            api_base=fake.base, api_key="secret", model="claude-opus-5-5"
        )

        # Nine of ten and three of four read: a full route, with the dropped
        # recall named as skipped rather than as a miss.
        self.assertIn("K2", outcome["skipped"])
        self.assertEqual(10, outcome["measurements"]["correct"])
        self.assertEqual(3, outcome["measurements"]["recall"])
        self.assertEqual(3, outcome["measurements"]["recall_read"])
        self.assertEqual("passed", outcome["verdict"])

    def test_reading_too_little_names_no_verdict(self) -> None:
        class Silent(FakeClaude):
            def respond(self, handler, body, headers):  # type: ignore[override]
                prompt = json.dumps(body.get("messages") or [], ensure_ascii=False)
                if "Say OK" in prompt or "what are you" in prompt.lower():
                    return super().respond(handler, body, headers)
                handler.send_response(502)
                handler.send_header("content-length", "0")
                handler.end_headers()

        fake = Silent()
        self.addCleanup(fake.close)
        outcome = claude_bench.run(
            api_base=fake.base, api_key="secret", model="claude-opus-5-5"
        )

        self.assertEqual("marginal", outcome["verdict"])
        self.assertEqual(0, outcome["measurements"]["reasoning_read"])
        # Nothing was read at all, so the record says the check could not be
        # made rather than naming a weak model.
        self.assertEqual("the battery could not read an answer", outcome["summary"])
        self.assertIn("no answer was measured", outcome["run_error"])

    def test_a_counted_figure_survives_the_ipc_redactor(self) -> None:
        """A number this probe measured is not a credential.

        Core's redactor rewrites any value whose key names a token, so a count
        spelled ``injected_tokens`` reached the pane as the presence marker
        ``configured`` and the row showed no number at all.
        """

        from young_router.core.security import redact

        fake = self.serve(injected=52_000)
        outcome = claude_bench.run(
            api_base=fake.base, api_key="secret", model="claude-opus-5-5"
        )
        public = redact({"measurements": outcome["measurements"]})
        measurements = public["measurements"]
        self.assertEqual(52_000, measurements["injected"])
        self.assertEqual(30, measurements["thinking"])

    def test_a_capacity_refusal_is_not_a_weak_model(self) -> None:
        fake = self.serve(status=503)
        outcome = claude_bench.run(
            api_base=fake.base, api_key="secret", model="claude-opus-5-5"
        )

        self.assertEqual("", outcome["verdict"])
        self.assertIsNone(outcome["score"])
        self.assertIn("HTTP 503", outcome["run_error"])
        # A 5xx is a transport-level failure: the cheapest turn is asked again,
        # and after two plain refusals the probe presents the client this
        # family is served to.  The record states every call it made.
        self.assertEqual(4, outcome["calls"])

    def test_the_client_marks_have_one_producer_in_the_package(self) -> None:
        """The proxy and the battery read one table, not two copies of it.

        A gate reads the client's own words; a second copy of them drifts the
        first time one caller's label is corrected, and the route then refuses
        the very request that was meant to pass.
        """

        root = Path(__file__).resolve().parents[1] / "young_router"
        owners = []
        for path in sorted(root.rglob("*.py")):
            text = path.read_text(encoding="utf-8")
            if "claude-cli/2.1.309" in text or "claude-code-20250219" in text:
                owners.append(path.name)
        self.assertEqual(["claude_client.py"], owners)

    def test_the_battery_runs_no_code_the_upstream_wrote(self) -> None:
        source = (
            Path(__file__).resolve().parents[1]
            / "young_router/adapters/claude_bench.py"
        ).read_text(encoding="utf-8")

        for forbidden in ("subprocess", "eval(", "exec("):
            self.assertNotIn(forbidden, source)


def surface_ok(*, surface: str, **kwargs: object) -> dict[str, object]:
    """The availability row, answered without a network.

    The press asks its own matrix first; these tests are about which engine the
    deep test then runs, so the wire answers here the way a reachable route
    would.
    """

    base = str(kwargs.get("api_base", "https://claude.example.test/v1")).rstrip("/")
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
            "body": {"model": "claude-opus-5-5"},
        },
    }


class CoreClaudeProbeTests(unittest.TestCase):
    def setUp(self) -> None:
        patcher = mock.patch.object(
            ProvidersModelsDomain, "_surface_probe", side_effect=surface_ok
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def model(self, domain: ProvidersModelsDomain, public: str) -> dict[str, object]:
        provider = domain.snapshot()["providers"][0]
        return next(item for item in provider["models"] if item["model_name"] == public)

    def test_a_claude_route_plans_the_battery_and_a_glm_route_plans_the_table(self) -> None:
        domain = make_domain()
        claude = self.model(domain, "claude-opus-5-5")
        glm = self.model(domain, "glm-5.3-flash")

        claude_plan = domain._deep_probe_plan(claude)
        gluon_plan = domain._deep_probe_plan(glm)

        self.assertTrue(claude_plan["includes_degradation"])
        self.assertEqual("claude-bench", claude_plan["engine"]["name"])
        self.assertEqual("anthropic", claude_plan["surface"])
        # The other family keeps the staged fingerprint table.
        self.assertEqual("modelprint", gluon_plan["engine"]["name"])

    def test_the_press_runs_the_battery_and_records_what_it_counted(self) -> None:
        domain = make_domain()
        provider = domain.snapshot()["providers"][0]
        claude = self.model(domain, "claude-opus-5-5")

        with mock.patch.object(
            claude_bench, "run", side_effect=lambda **kwargs: self.decision()
        ) as bench:
            result = domain.probe(
                {
                    "kind": "identity",
                    "provider_id": provider["id"],
                    "model_id": claude["editor_id"],
                }
            )

        bench.assert_called_once()
        self.assertEqual("claude-opus-5-5", bench.call_args.kwargs["model"])
        degradation = result["degradation"]
        self.assertEqual("matched", degradation["status"])
        self.assertEqual("claude-bench", degradation["engine"]["name"])
        self.assertEqual("passed", degradation["verdict"])
        self.assertEqual(2, degradation["numbers"])
        self.assertEqual("quick", degradation["label"])
        stored = self.model(domain, "claude-opus-5-5")["probe"]["degradation"]
        self.assertEqual("matched", stored["status"])
        self.assertEqual("claude-bench", stored["engine"]["name"])

    def test_weak_answers_are_recorded_as_degraded(self) -> None:
        domain = make_domain()
        provider = domain.snapshot()["providers"][0]
        claude = self.model(domain, "claude-opus-5-5")

        with mock.patch.object(
            claude_bench, "run", return_value=self.decision(verdict="failed")
        ):
            result = domain.probe(
                {
                    "kind": "identity",
                    "provider_id": provider["id"],
                    "model_id": claude["editor_id"],
                }
            )

        self.assertEqual("degraded", result["degradation"]["status"])
        # The IPC contract keeps the new word.
        validate_method_result("probe", result)

    def test_a_refusal_with_no_answer_is_not_a_verdict(self) -> None:
        domain = make_domain()
        provider = domain.snapshot()["providers"][0]
        claude = self.model(domain, "claude-opus-5-5")

        with mock.patch.object(
            claude_bench,
            "run",
            return_value=self.refused(),
        ):
            result = domain.probe(
                {
                    "kind": "identity",
                    "provider_id": provider["id"],
                    "model_id": claude["editor_id"],
                }
            )

        self.assertEqual("unavailable", result["degradation"]["status"])
        self.assertEqual("", result["degradation"]["verdict"])
        self.assertIsNone(result["degradation"]["score"])

    def decision(self, *, verdict: str = "passed") -> dict[str, object]:
        return {
            "protocol": "anthropic",
            "model": "claude-opus-5-5",
            "verdict": verdict,
            "score": 100.0 if verdict == "passed" else 55.0,
            "summary": "the answers are a full model's" if verdict == "passed" else "weaker",
            "run_error": None,
            "label": "quick",
            "label_confidence": 1.0,
            "label_source": "self-report",
            "candidates": [],
            "brands": ["quick"],
            "probes": [
                {"name": "Q1", "value": "ok: 9.80"},
                {"name": "Q2", "value": "ok: 6" if verdict == "passed" else "miss: 8"},
            ],
            "measured": ["Q1", "Q2"],
            "skipped": ["harness"],
            "failed": [] if verdict == "passed" else ["Q2"],
            "calls": 16,
            "engine": claude_bench.engine(),
            "measurements": {
                "correct": 10 if verdict == "passed" else 6,
                "questions": 10,
                "recall": 4 if verdict == "passed" else 2,
                "recall_questions": 4,
                "injected": 0,
                "thinking": 30,
                "harness": "quick",
                "client_gate": "",
                "seconds": 42.0,
            },
        }

    def refused(self) -> dict[str, object]:
        refused = self.decision()
        refused.update(
            {
                "verdict": "marginal",
                "score": None,
                "run_error": "HTTP 503: no available accounts",
                "label": None,
                "probes": [],
                "measured": [],
                "failed": [],
            }
        )
        return refused


if __name__ == "__main__":
    unittest.main()