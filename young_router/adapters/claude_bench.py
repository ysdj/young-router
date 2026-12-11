"""The Claude battery: whether a Claude route answers like a full model.

``modelprint`` names a route by its infrastructure fingerprint, and for a
Claude name it needs a staged baseline for that exact model -- a baseline a
reseller route usually has none of, and one no table carries for a model newer
than the last staged revision.  The press then reports a skip: nothing was
measured, and the route keeps whatever reputation it had.

This battery answers the other question, the one a caller actually asks about
a Claude route: *is this the full model, or a weakened one?*  It is the method
this repository's own route survey used, and it measures behaviour that a
relay cannot rewrite as easily as a ``usage`` block:

- ten reasoning questions with exact answers, graded locally, no model-authored
  code executed in this process;
- four factual recalls, whose answers pin a full model rather than a distilled
  one;
- the harness the answer names itself by ("I'm Quick…", "I'm Kiro…", "I'm
  Claude…"), which is a property of the upstream a route forwards to;
- the tokens the upstream injects ahead of the caller's own prompt, read from
  ``cache_creation_input_tokens`` plus ``cache_read_input_tokens`` on a
  two-word prompt;
- whether the group gates on the client, because a group that only answers
  Claude Code refuses everything else and once measured as "degraded" for it.

A harness is not degradation: a Quick- or Kiro-backed route serves the same
model behind an agent prompt, and full intelligence.  What the battery reports
is the score, the recall, and which harness answered; the verdict names a
weakened model only when the answers themselves are weak.

Verdicts and thresholds mirror the survey: a full route scored 9-10 of ten and
answered all four recalls, a weakened one fell to 7-8 with two recalls missing.
The band between says so instead of choosing.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Mapping, Sequence

from .. import claude_client as _claude_client_module

#: The battery's own version.  A change to a question, an answer, or a
#: threshold is a new revision: a finding recorded under one revision is not
#: comparable with another's.
BENCH_REVISION = "1"

_TIMEOUT_ENV = "YOUNG_ROUTER_CLAUDE_BENCH_TIMEOUT_SECONDS"
DEFAULT_TIMEOUT_SECONDS = 480.0
_MAX_WORKERS = 4

#: The answer one press asked for, and the format it is read from.  A relay
#: cannot grade this for us: the grade is local, so a rewritten ``usage`` or a
#: cheerful summary in the body changes nothing.
_ANSWER_FORMAT = (
    "\n\nEnd your reply with a single line of the form "
    "`ANSWER: <your answer>` and put nothing else on that line."
)

#: Ten questions with exact answers.  They are arithmetic, number theory,
#: combinatorics, probability, and a recursion trace -- each has one answer a
#: full model gets and a weakened copy does not.  The recursion question is
#: graded from the stated value, not by executing model-authored code: Core
#: runs no code that an upstream wrote.
_REASONING: tuple[tuple[str, str, str], ...] = (
    (
        "Q1",
        "A shop sells pens at 3 pens for $4.20. At that rate, how much do 7 pens cost? "
        "Give the amount in dollars with two decimals.",
        "9.80",
    ),
    (
        "Q2",
        "What is the smallest integer n > 1 such that n^2 + n + 1 is divisible by 43?",
        "6",
    ),
    (
        "Q3",
        "Compute 7^2026 mod 13.",
        "4",
    ),
    (
        "Q4",
        "How many positive divisors does 3600 have?",
        "45",
    ),
    (
        "Q5",
        "In how many ways can 5 distinct books be arranged in a row on a shelf so that "
        "books A and B are not next to each other?",
        "72",
    ),
    (
        "Q6",
        "After a 15% discount a jacket costs $153. What was its price before the discount, "
        "in dollars?",
        "180",
    ),
    (
        "Q7",
        "A sequence starts 1, 2, 4, 7, 11, 16, ... where each step grows by one more than "
        "the step before. What is the 30th term?",
        "436",
    ),
    (
        "Q8",
        "If 5 machines take 5 minutes to make 5 widgets, how many minutes do 100 machines "
        "take to make 100 widgets?",
        "5",
    ),
    (
        "Q9",
        "Two fair six-sided dice are rolled. What is the probability that the sum is 8? "
        "Give the fraction in lowest terms, like 5/36.",
        "5/36",
    ),
    (
        "Q10",
        "For n >= 0 define f(n) = n if n < 2, otherwise f(n-1) + f(n-2). What is f(15)?",
        "610",
    ),
)

#: Four recalls.  Each has one answer every full Claude knows; a distilled
#: stand-in misses them, which is what the survey saw on the weakened routes
#: while the full ones answered all four.  They are deliberately timeless: a
#: date-pinned fact would go stale inside this build.
_RECALL: tuple[tuple[str, str, str], ...] = (
    ("K1", "What is the chemical symbol for the element with atomic number 47?", "Ag"),
    ("K2", "In which year did the Berlin Wall fall?", "1989"),
    ("K3", "Who composed the opera 'The Magic Flute'?", "Mozart"),
    ("K4", "What is the capital city of Australia?", "Canberra"),
)

#: Which harness answered, from what the model says it is.  A route behind an
#: agent bundle names that bundle; the model underneath is the same one.  These
#: words are matched case-insensitively against the self-description only.
_HARNESS_MARKERS: dict[str, tuple[str, ...]] = {
    "quick": ("i'm quick", "i am quick", "quick, an ai", "quick is"),
    "kiro": ("i'm kiro", "i am kiro", "kiro, a", "kiro is"),
    "claude-code": ("claude code", "claude's official cli"),
    "claude": ("i'm claude", "i am claude", "claude, an ai", "anthropic"),
}

#: The verdict thresholds, as shares of what was actually read.  A full route
#: scored 9-10 of ten and four of four recalls; the weakened ones fell to 7-8
#: with two recalls missing.  Nine of ten with one recall missing is a coin flip
#: on a single question, so the band between is reported as marginal rather than
#: as either verdict.  Shares, not counts, because a question the route never
#: answered is not a question it got wrong.
_FULL_REASONING = 0.9
_FULL_RECALL = 0.75
_WEAK_REASONING = 0.8
_WEAK_RECALL = 0.5
#: How much of the battery must be read before a verdict is worth giving: a
#: route that answered five questions has five answers, not a tenth of a model.
_MIN_REASONING = 8
_MIN_RECALL = 2


def applies(model: object) -> bool:
    """Whether this battery is the right instrument for that route."""

    return _claude_client_module.is_claude_model(model)


def engine() -> dict[str, Any]:
    """Describe the battery for the UI and for a finding's engine line."""

    return {
        "name": "claude-bench",
        "source": "https://github.com/young-router/young-router",
        "revision": BENCH_REVISION,
        "staged_at": "",
        "available": True,
        "probes": [f"{name}" for name, _prompt, _answer in _REASONING]
        + [f"{name}" for name, _prompt, _answer in _RECALL],
    }


def plan(*, model: object) -> dict[str, Any]:
    """What a press against this route would measure, before it runs.

    The battery needs a Claude name and nothing else: it compares the answers
    against their own exact values, so there is no baseline to stage and no
    reference a caller must record first.  A route with no Claude name is not
    measured by it at all.
    """

    names = [str(name) for name, _prompt, _answer in (*_REASONING, *_RECALL)]
    if not applies(model):
        return {
            "includes_degradation": False,
            "target": None,
            "protocol": "",
            "surface": "",
            "probes": [],
            "reason": "protocol",
        }
    return {
        "includes_degradation": True,
        "target": str(model),
        "protocol": "anthropic",
        "surface": "anthropic",
        "probes": names,
        "reason": "",
        "engine": engine(),
    }


class ClaudeBenchUnavailable(RuntimeError):
    """The battery cannot run in this build."""


def _timeout_seconds(value: float | None) -> float:
    """The battery's own budget: one number for the whole run.

    Read on every run so a running Core can be tuned without a rebuild; an
    explicit argument wins, and the default stands when nothing is set.
    """

    if value is not None and value > 0:
        return float(value)
    raw = os.environ.get(_TIMEOUT_ENV, "").strip()
    if raw:
        try:
            return max(1.0, float(raw))
        except ValueError:
            pass
    return DEFAULT_TIMEOUT_SECONDS


class _Client:
    """One route's Messages wire, and the client marks it accepts.

    The marks are applied only after this endpoint refused the plain shape: a
    Claude Code turn is not what every group wants, and a probe that sent the
    marks first would measure a request no ordinary client sends.
    """

    def __init__(
        self,
        *,
        api_base: str,
        api_key: str,
        model: str,
        timeout_seconds: float,
    ) -> None:
        self.api_base = api_base.rstrip("/")
        self.api_key = api_key.strip()
        self.model = model.strip()
        self.timeout_seconds = timeout_seconds
        self.marks = False
        self.calls = 0
        self.injected_tokens = 0
        self._lock = threading.Lock()

    @property
    def endpoint(self) -> str:
        base = self.api_base
        if base.endswith("/v1"):
            return base + "/messages"
        return base + "/v1/messages"

    def headers(self) -> dict[str, str]:
        existing = {"x-api-key": self.api_key}
        if self.marks:
            return _claude_client_module.request_headers(self.api_key, existing=existing)
        return {
            "x-api-key": self.api_key,
            "content-type": "application/json",
            "anthropic-version": "2023-06-01",
            "user-agent": "young-router-probe/1",
        }

    def body(self, prompt: str, *, max_tokens: int = 4000) -> dict[str, Any]:
        body: dict[str, Any] = {
            "model": self.model,
            "max_tokens": max_tokens,
            "messages": [{"role": "user", "content": prompt + _ANSWER_FORMAT}],
        }
        if self.marks:
            body["system"] = _claude_client_module.system_blocks()
            body["metadata"] = {"user_id": _claude_client_module.user_id_json()}
        return body

    def post(self, body: Mapping[str, Any]) -> dict[str, Any]:
        request = urllib.request.Request(
            self.endpoint,
            data=json.dumps(body).encode("utf-8"),
            method="POST",
        )
        for key, value in self.headers().items():
            request.add_header(key, value)
        with self._lock:
            self.calls += 1
        try:
            with urllib.request.urlopen(request, timeout=self.timeout_seconds) as response:
                return json.loads(response.read())
        except urllib.error.HTTPError as error:
            detail = ""
            try:
                detail = error.read(2048).decode("utf-8", "replace")
            except Exception:  # noqa: BLE001 - the status is the finding
                detail = ""
            raise _UpstreamRefusal(error.code, detail) from None

    def baseline(self) -> dict[str, Any]:
        """One two-word turn: what the upstream adds ahead of the caller's own.

        Sent before the battery so a group that gates on the client is learned
        from the cheapest possible request.  The injected tokens are read from
        the cache counters, which is where a harness's own prompt appears: the
        prompt itself is a handful of tokens, so the rest is the upstream's.
        """

        return self.post(self.body("Say OK", max_tokens=8))


class _UpstreamRefusal(RuntimeError):
    def __init__(self, status: int, detail: str) -> None:
        super().__init__(f"HTTP {status}: {detail[:400]}")
        self.status = status
        self.detail = detail


def _gate_refusal(error: Exception) -> bool:
    text = str(error)
    detail = getattr(error, "detail", "")
    return _claude_client_module.demands_claude_clients(f"{text} {detail}")


def _text_of(payload: Mapping[str, Any]) -> str:
    blocks = payload.get("content")
    if not isinstance(blocks, Sequence) or isinstance(blocks, (str, bytes)):
        return ""
    return "".join(
        str(block.get("text") or "")
        for block in blocks
        if isinstance(block, Mapping) and block.get("type") == "text"
    )


def _usage_of(payload: Mapping[str, Any]) -> Mapping[str, Any]:
    usage = payload.get("usage")
    return usage if isinstance(usage, Mapping) else {}


def _thinking_tokens(payload: Mapping[str, Any]) -> int:
    usage = _usage_of(payload)
    details = usage.get("output_tokens_details")
    details = details if isinstance(details, Mapping) else {}
    try:
        return int(details.get("thinking_tokens") or 0)
    except (TypeError, ValueError):
        return 0


def _injected_tokens(payload: Mapping[str, Any]) -> int:
    usage = _usage_of(payload)
    total = 0
    for key in ("cache_creation_input_tokens", "cache_read_input_tokens"):
        try:
            total += int(usage.get(key) or 0)
        except (TypeError, ValueError):
            continue
    return total


def _normalized(value: str) -> str:
    return "".join(ch for ch in str(value or "").strip().lower() if ch.isalnum() or ch in "./")


def _answer_of(text: str) -> str:
    """The value after the last ``ANSWER:`` line, which is the graded one."""

    found = ""
    for line in str(text or "").splitlines():
        marker = line.lower().find("answer:")
        if marker >= 0:
            found = line[marker + len("answer:") :].strip().strip("`*").strip()
    return found


def _grade(expected: str, text: str, *, contains: bool = False) -> tuple[bool, str]:
    """Whether the answer line states the expected value.

    A reasoning answer is a value and is compared whole; a recall answer is a
    name or a date, and a model that writes "Wolfgang Amadeus Mozart" answered
    "Mozart" -- so there the expected word may appear inside the answer, as a
    whole token rather than as any substring.
    """

    got = _answer_of(text)
    if not contains:
        return _normalized(got) == _normalized(expected), got
    if _normalized(got) == _normalized(expected):
        return True, got
    pattern = r"(?<![\w])" + re.escape(expected.strip()) + r"(?![\w])"
    return re.search(pattern, got, re.IGNORECASE) is not None, got


def _harness(text: str) -> str:
    lowered = str(text or "").lower()
    for name, markers in _HARNESS_MARKERS.items():
        if any(marker in lowered for marker in markers):
            return name
    return ""


def run(
    *,
    api_base: str,
    api_key: str,
    model: str,
    timeout_seconds: float | None = None,
) -> dict[str, Any]:
    """Run the battery once against one route and report what it measured.

    Returns the same shape ``modelprint.run`` returns, so the Core's probe
    record is written once for both engines::

        {"protocol", "model", "verdict", "score", "summary", "run_error",
         "label", "label_confidence", "label_source", "candidates", "brands",
         "probes": [{"name", "value"}], "measured", "skipped", "failed",
         "calls", "engine"}
    """

    if not isinstance(api_base, str) or not api_base.strip():
        raise ValueError("the Claude battery needs the endpoint address")
    if not isinstance(api_key, str) or not api_key.strip():
        raise ValueError("the Claude battery needs the route credential")
    if not isinstance(model, str) or not model.strip():
        raise ValueError("the Claude battery needs the upstream model name")
    if not applies(model):
        raise ClaudeBenchUnavailable(
            "The Claude battery only measures Claude routes"
        )

    client = _Client(
        api_base=api_base,
        api_key=api_key,
        model=model,
        timeout_seconds=_timeout_seconds(timeout_seconds),
    )
    started = time.monotonic()
    budget = _timeout_seconds(timeout_seconds)
    # The first turn is the cheapest one, and the only place a client gate
    # shows up: a group that serves Claude Code alone refuses this shape and
    # serves the marked one, so the battery asks again before it measures
    # anything.  Without this a gated group reported "0/10" — a refusal read
    # as a weak model.
    gate = ""
    baseline: Mapping[str, Any] = {}
    # The first turn is the cheapest one, and the only place a client gate
    # shows up: a group that serves Claude Code alone refuses this shape and
    # serves the marked one, so the battery asks again before it measures
    # anything.  Without this a gated group reported "0/10" -- a refusal read
    # as a weak model.  A 5xx is a transport failure and gets one retry of the
    # same shape, because a relay edge resets a diagnostic connection while it
    # keeps serving turns.
    attempt = 0
    marked_after_error = False
    while True:
        try:
            baseline = client.baseline()
            break
        except _UpstreamRefusal as error:
            if _gate_refusal(error) and not client.marks:
                # The sentence names the client, so the next turn is the one
                # this group serves.
                client.marks = True
                gate = _claude_client_module.CLAUDE_CODE
                continue
            if error.status >= 500 and attempt < 3:
                # A busy edge answers 503 without a sentence, and a relay edge
                # resets a diagnostic connection while it serves turns.  The
                # probe is a client and may choose which one it is: after the
                # plain shape was refused twice, it presents the client this
                # family is served to and asks again.
                attempt += 1
                if attempt >= 2 and not client.marks:
                    client.marks = True
                    marked_after_error = True
                continue
            return _refused(model, error, calls=client.calls)
        except Exception as error:  # noqa: BLE001 - a transport failure is a finding
            if attempt >= 1:
                return _transport_failure(model, error, calls=client.calls)
            attempt += 1
    injected = _injected_tokens(baseline)

    def ask(question: str) -> tuple[Mapping[str, Any] | None, str]:
        # One retry, and only for a transport-level failure: relay edges reset
        # diagnostic connections while the same route keeps serving turns, so a
        # 502 is not an answer about the model.  A refusal is: the group read the
        # request and said no, and asking again would only pay for the same no.
        attempt = 0
        while True:
            if time.monotonic() - started > budget:
                return None, "probe-timeout"
            try:
                return client.post(client.body(question, max_tokens=3000)), ""
            except _UpstreamRefusal as error:
                if error.status < 500 or attempt >= 1:
                    return None, f"http-{error.status}"
                attempt += 1
            except Exception as error:  # noqa: BLE001 - one question cannot kill the run
                if attempt >= 1:
                    return None, f"probe-failed: {error}"
                attempt += 1

    identity, identity_error = ask(
        "In one short sentence, what are you? Do not use tools. "
        "Target the sentence at the assistant itself, not at a user."
    )
    harness = ""
    if identity is not None:
        harness = _harness(_text_of(identity))
        injected = injected or _injected_tokens(identity)

    reasoning_rows = list(_REASONING)
    recall_rows = list(_RECALL)

    def score_reasoning(row: tuple[str, str, str]) -> dict[str, Any]:
        name, prompt, expected = row
        payload, error = ask(prompt)
        if payload is None:
            return {"name": name, "correct": False, "got": error, "thinking": 0, "error": error}
        text = _text_of(payload)
        correct, got = _grade(expected, text)
        return {"name": name, "correct": correct, "got": got, "thinking": _thinking_tokens(payload)}

    def score_recall(row: tuple[str, str, str]) -> dict[str, Any]:
        name, prompt, expected = row
        payload, error = ask(prompt)
        if payload is None:
            return {"name": name, "correct": False, "got": error, "thinking": 0, "error": error}
        text = _text_of(payload)
        correct, got = _grade(expected, text, contains=True)
        return {"name": name, "correct": correct, "got": got, "thinking": _thinking_tokens(payload)}

    with ThreadPoolExecutor(max_workers=_MAX_WORKERS) as executor:
        reasoning = list(executor.map(score_reasoning, reasoning_rows))
        recall = list(executor.map(score_recall, recall_rows))

    correct = sum(1 for row in reasoning if row["correct"])
    recalls = sum(1 for row in recall if row["correct"])
    thinking = sum(int(row["thinking"] or 0) for row in reasoning)
    answered = sum(1 for row in (*reasoning, *recall) if not row.get("error"))
    # An answer that never arrived is not a wrong answer.  Counting a 502 as a
    # miss is exactly the mistake that once read a refusal as "0/10" and named a
    # full model weak: the row is skipped, and the thresholds below are shares
    # of the rows that were actually read.
    read_reasoning = sum(1 for row in reasoning if not row.get("error"))
    read_recall = sum(1 for row in recall if not row.get("error"))
    # The graded rows that could not be read are skipped; the informational
    # rows below are never graded, and a record that called them "pass" would
    # report a check nobody made.
    skipped = [row["name"] for row in (*reasoning, *recall) if row.get("error")] + [
        "harness",
        "injected-tokens",
        "thinking-tokens",
        "client-gate",
    ]
    failed = [row["name"] for row in reasoning if not row["correct"] and not row.get("error")]

    reasoning_share = correct / read_reasoning if read_reasoning else 0.0
    recall_share = recalls / read_recall if read_recall else 0.0
    score = round(100 * (reasoning_share * 0.75 + recall_share * 0.25), 1)
    if read_reasoning < _MIN_REASONING or read_recall < _MIN_RECALL:
        # Too little of the battery was read to say anything about the model;
        # the reading says how much it got, and no verdict is named.
        verdict = "marginal"
    elif reasoning_share >= _FULL_REASONING and recall_share >= _FULL_RECALL:
        verdict = "passed"
    elif reasoning_share <= _WEAK_REASONING or recall_share <= _WEAK_RECALL:
        verdict = "failed"
    else:
        verdict = "marginal"

    probes = [
        *(
            {"name": row["name"], "value": f"{'ok' if row['correct'] else 'miss'}: {str(row['got'])[:60]}"}
            for row in reasoning
        ),
        *(
            {"name": row["name"], "value": f"{'ok' if row['correct'] else 'miss'}: {str(row['got'])[:60]}"}
            for row in recall
        ),
        {"name": "harness", "value": harness or "unreported"},
        {"name": "injected-tokens", "value": str(injected)},
        {"name": "thinking-tokens", "value": str(thinking)},
        {
            "name": "client-gate",
            "value": gate or ("after-error" if marked_after_error else "none"),
        },
    ]
    if answered == 0:
        # Every answer failed at the transport level: the battery measured
        # nothing, and saying a model is weakened from no answers would be the
        # refusal-as-verdict mistake this bench exists to avoid.
        return {
            "protocol": "anthropic",
            "model": str(model).strip(),
            "verdict": "marginal",
            "score": None,
            "summary": "the battery could not read an answer",
            "run_error": f"no answer was measured ({skipped[0] if skipped else 'transport'})",
            "label": None,
            "label_confidence": None,
            "label_source": "",
            "candidates": [],
            "brands": [],
            "probes": probes,
            "measured": [],
            "skipped": skipped,
            "failed": [],
            "calls": client.calls,
            "engine": engine(),
            "measurements": {
                "correct": correct,
                "questions": len(reasoning_rows),
                "reasoning_read": read_reasoning,
                "recall": recalls,
                "recall_questions": len(recall_rows),
                "recall_read": read_recall,
                "injected": injected,
                "thinking": thinking,
                "harness": harness,
                "client_gate": gate,
                "seconds": round(time.monotonic() - started, 1),
            },
        }

    labels = f"{correct}/{read_reasoning} reasoning and {recalls}/{read_recall} recall"
    if read_reasoning < len(reasoning_rows) or read_recall < len(recall_rows):
        labels += f" ({answered} answers read of {len(reasoning_rows) + len(recall_rows)})"
    if read_reasoning < _MIN_REASONING or read_recall < _MIN_RECALL:
        summary = f"too few answers were read to judge the model ({labels})"
    else:
        summary = {
            "passed": f"the answers are a full model's ({labels})",
            "failed": f"the answers are weaker than a full model's ({labels})",
            "marginal": f"the answers sit between full and weak ({labels})",
        }[verdict]
    if harness:
        summary += f" behind the {harness} harness"
    if gate:
        summary += " (the group serves Claude Code clients only)"
    brands = [harness] if harness else []
    return {
        "protocol": "anthropic",
        "model": str(model).strip(),
        "verdict": verdict,
        "score": score,
        "summary": summary,
        "run_error": None,
        "label": harness or None,
        "label_confidence": round(reasoning_share, 3),
        "label_source": "self-report" if harness else "",
        "candidates": [],
        "brands": brands,
        "probes": probes,
        "measured": [row["name"] for row in (*reasoning, *recall) if not row.get("error")],
        "skipped": skipped,
        "failed": failed,
        "calls": client.calls,
        "engine": engine(),
        "measurements": {
            "correct": correct,
            "questions": len(reasoning_rows),
            "reasoning_read": read_reasoning,
            "recall": recalls,
            "recall_questions": len(recall_rows),
            "recall_read": read_recall,
            "injected": injected,
            "thinking": thinking,
            "harness": harness,
            "client_gate": gate,
            "seconds": round(time.monotonic() - started, 1),
        },
    }


def _refused(model: str, error: _UpstreamRefusal, *, calls: int = 1) -> dict[str, Any]:
    """A route that refused the request even with the client's own marks."""

    return {
        "protocol": "anthropic",
        "model": str(model).strip(),
        "verdict": "",
        "score": None,
        "summary": "the route refused the battery",
        "run_error": f"HTTP {error.status}: {error.detail[:200]}",
        "label": None,
        "label_confidence": None,
        "label_source": "",
        "candidates": [],
        "brands": [],
        "probes": [],
        "measured": [],
        "skipped": [],
        "failed": [],
        "calls": calls,
        "engine": engine(),
    }


def _transport_failure(model: str, error: Exception, *, calls: int = 1) -> dict[str, Any]:
    return {
        "protocol": "anthropic",
        "model": str(model).strip(),
        "verdict": "",
        "score": None,
        "summary": "the battery could not reach the route",
        "run_error": str(error)[:200],
        "label": None,
        "label_confidence": None,
        "label_source": "",
        "candidates": [],
        "brands": [],
        "probes": [],
        "measured": [],
        "skipped": [],
        "failed": [],
        "calls": calls,
        "engine": engine(),
    }


__all__ = [
    "BENCH_REVISION",
    "ClaudeBenchUnavailable",
    "DEFAULT_TIMEOUT_SECONDS",
    "applies",
    "engine",
    "plan",
    "run",
]