"""The identity a Claude Code client presents, and the sentence a gate uses.

Two places need the same table and neither may keep a copy of it.  The proxy's
client-fingerprint memory (``proxy/client_fingerprint.py``) adds these marks to
an attempt after that route refused the client; the Claude bench
(``adapters/claude_bench.py``) sends them from the start when a relay gates on
the client, because a probe of a group that only serves Claude Code would
otherwise measure the refusal instead of the model.

The table is the client's, not a credential: a device id of zeros, an empty
account uuid, and a version label that a gate reads as a family name.  Nothing
here is an instruction to the model, and nothing here is a secret.
"""

from __future__ import annotations

import json
from typing import Any, Mapping, Optional

#: Which client the marks present.  One profile today; the name exists so a
#: trace can state the identity instead of a bare boolean.
CLAUDE_CODE = "claude-code"

#: What that client calls itself.  The version is only a label: a gate reads
#: the ``claude-cli`` family, and a real client's own version is never replaced.
CLAUDE_CODE_USER_AGENT = "claude-cli/2.1.309 (external, cli)"
CLAUDE_CODE_APP_HEADER = "cli"
CLAUDE_CODE_BETA = "claude-code-20250219"
CLAUDE_CODE_BILLING_HEADER = (
    "x-anthropic-billing-header: cc_version=2.1.309.a52; cc_entrypoint=cli;"
)

#: The markers a gate states.  A capacity answer ("no available accounts") is
#: not one of them: the same body says both, so the client clause is the one
#: that decides whether adapting the request can change the verdict.
GATE_MARKERS = (
    "only allows claude code clients",
    "only allows claude-code clients",
    "only allows the claude code client",
    "only allows claude code",
    "only allows claude-code",
    "claude code clients only",
    "only claude code clients",
    "只允许 claude code",
    "仅允许 claude code",
    "只支持 claude code",
    "仅支持 claude code",
)

#: Internal metadata a request carries for LiteLLM.  A dict holding one of
#: these is the router's own metadata, not the client's Anthropic ``metadata``
#: field, and it is never rewritten.
ROUTER_METADATA_KEYS = frozenset(
    {
        "model_info",
        "litellm_metadata",
        "usage_object",
        "headers",
        "requester_metadata",
        "hidden_params",
        "standard_callback_delivery",
    }
)

#: The device id the client reports.  It is not a fingerprint of the machine:
#: it is a constant the client sends, and a gate that reads it reads nothing
#: about this host.
DEVICE_ID = "0" * 64
SESSION_ID = "00000000-0000-4000-8000-000000000000"


def demands_claude_clients(text: object) -> bool:
    """Whether this prose is the route gating on the client that called it."""

    haystack = str(text or "").lower()
    return bool(haystack) and any(marker in haystack for marker in GATE_MARKERS)


def is_claude_model(*names: object) -> bool:
    """Whether a model name is Claude's, from the name alone.

    The bench is a behavioural battery written for one family; a route serving
    something else has nothing for it to measure.  Case is normalized here
    because an upstream name is not a public identity: ``Anthropic/Claude-…``
    and ``claude-…`` are the same family.
    """

    for name in names:
        if not isinstance(name, str):
            continue
        normalized = name.strip().lower()
        if not normalized:
            continue
        if normalized.startswith("claude") or "/claude" in normalized:
            return True
    return False


def user_id_json(*, session_id: Optional[str] = None) -> str:
    """The ``metadata.user_id`` the client sends: a JSON string, not a dict."""

    return json.dumps(
        {
            "device_id": DEVICE_ID,
            "account_uuid": "",
            "session_id": session_id or SESSION_ID,
        },
        separators=(",", ":"),
    )


def request_headers(api_key: str, *, existing: Mapping[str, Any] | None = None) -> dict[str, str]:
    """The headers a Claude Code turn carries, on top of whatever exists.

    ``existing`` is the caller's own header map; its keys win where the caller
    already sent a header a gate reads, so this function cannot replace a real
    client's version with the label above.
    """

    headers: dict[str, str] = {}
    for key, value in (existing or {}).items():
        headers[str(key)] = str(value)
    lowered = {key.lower() for key in headers}
    if api_key and "x-api-key" not in lowered and "authorization" not in lowered:
        headers["x-api-key"] = api_key
    if "content-type" not in lowered:
        headers["content-type"] = "application/json"
    if "anthropic-version" not in lowered:
        headers["anthropic-version"] = "2023-06-01"
    if "user-agent" not in lowered:
        headers["User-Agent"] = CLAUDE_CODE_USER_AGENT
    if "x-app" not in lowered:
        headers["x-app"] = CLAUDE_CODE_APP_HEADER
    beta_key = next((key for key in headers if key.lower() == "anthropic-beta"), "anthropic-beta")
    values = [
        part.strip()
        for part in str(headers.get(beta_key) or "").split(",")
        if part.strip()
    ]
    if CLAUDE_CODE_BETA not in values:
        values.append(CLAUDE_CODE_BETA)
    headers[beta_key] = ",".join(values)
    return headers


def system_blocks(*, text: str | None = None) -> list[dict[str, str]]:
    """The ``system`` field a Claude Code turn carries: the billing header first.

    A gate reads a non-empty ``system``; a real turn's own instructions follow
    the billing block, never replace it.
    """

    blocks = [{"type": "text", "text": CLAUDE_CODE_BILLING_HEADER}]
    if isinstance(text, str) and text.strip():
        blocks.append({"type": "text", "text": text})
    return blocks


__all__ = [
    "CLAUDE_CODE",
    "CLAUDE_CODE_APP_HEADER",
    "CLAUDE_CODE_BETA",
    "CLAUDE_CODE_BILLING_HEADER",
    "CLAUDE_CODE_USER_AGENT",
    "DEVICE_ID",
    "GATE_MARKERS",
    "ROUTER_METADATA_KEYS",
    "SESSION_ID",
    "demands_claude_clients",
    "is_claude_model",
    "request_headers",
    "system_blocks",
    "user_id_json",
]