"""Hide image, video and audio generator routes from agent model lists.

Codex, Claude, Antigravity and the other coding agents read model pickers from
``GET /v1/models`` (and the sibling list endpoints).  A route that only
generates images, videos or audio cannot hold a conversation, so listing it as a
selectable conversation model offers a choice that can only fail.  The routes
stay callable through the Images/Videos APIs and ordinary browser-style list
readers still see every route; only an agent's list answer is narrowed.

The runtime setting is on by default.  Turning it off leaves every list answer
as the router built it, including Claude's and Antigravity's own shapes.
"""

from __future__ import annotations

import hmac
import json
import re
from collections.abc import Mapping
from typing import Any, Final

from ..agent_clients import agent_ua_prefixes
from ..model_list_filter import agent_model_list_filter_enabled

_LISTING_PATHS: Final = frozenset({"/v1/models", "/models", "/codex/models"})
_SELECTOR_PREFIX: Final = "/api/model_selector/"
_REGISTERED_ATTR: Final = "_young_router_agent_listing_registered"

# Agent products are maintained as data in agent_clients.json.  A trailing
# hyphen is a family prefix (``pi-*``); every other entry is a complete
# product word so short names such as ``alma`` do not match inside prose.
_AGENT_UA_EXACT_RE: Final = re.compile(
    r"(?:^|[^a-z0-9])(?:"
    + "|".join(
        re.escape(marker)
        for marker in agent_ua_prefixes()
        if not marker.endswith("-")
    )
    + r")(?:[^a-z0-9]|$)"
)
_AGENT_UA_PREFIX_RE: Final = re.compile(
    r"(?:^|[^a-z0-9])(?:"
    + "|".join(
        re.escape(marker)
        for marker in agent_ua_prefixes()
        if marker.endswith("-")
    )
    + r")"
)
_GATEWAY_HEADERS: Final = ("x-gateway-client", "x-young-router-client")
_CLIENT_TAG_RE: Final = re.compile(r"[a-z0-9][a-z0-9_.-]{0,63}")


def _normalized_headers(headers: Mapping[str, Any]) -> dict[str, str]:
    return {
        str(name).strip().lower(): str(value)
        for name, value in headers.items()
    }


def _scope_headers(scope: Mapping[str, Any]) -> dict[str, str]:
    headers: dict[str, str] = {}
    for key, value in scope.get("headers") or []:
        if isinstance(key, bytes) and isinstance(value, bytes):
            headers[key.decode("latin-1").lower()] = value.decode("latin-1")
    return headers


def is_agent_client(headers: Mapping[str, Any]) -> bool:
    """Whether these request headers belong to an agent client."""

    normalized = _normalized_headers(headers)
    if any(normalized.get(name, "").strip() for name in _GATEWAY_HEADERS):
        return True
    originator = normalized.get("originator", "").strip().lower()
    if "codex" in originator:
        return True
    agent = normalized.get("user-agent", "").strip().lower()
    if not agent:
        return False
    return bool(_AGENT_UA_EXACT_RE.search(agent) or _AGENT_UA_PREFIX_RE.search(agent))


def _secret_matches_prefix(value: bytes, prefix: bytes) -> bool:
    return len(value) >= len(prefix) and hmac.compare_digest(
        value[: len(prefix)], prefix
    )


def _credential_tag(token: str, master_key: str) -> str:
    """Return the agent name in ``<master-key>-<name>``, else an empty string."""

    if not token or not master_key:
        return ""
    prefix = (master_key + "-").encode("utf-8")
    value = token.encode("utf-8")
    if not _secret_matches_prefix(value, prefix):
        return ""
    tag = token[len(master_key) + 1 :].lower()
    return tag if _CLIENT_TAG_RE.fullmatch(tag) else ""


def _rewrite_tagged_credential(
    headers: list[tuple[bytes, bytes]], master_key: str
) -> tuple[list[tuple[bytes, bytes]], bool]:
    """Replace an Agent-tagged proxy credential with the real master key.

    The tag includes the complete master key, so accepting it grants no
    additional access.  It lets a client such as Qoder, which otherwise sends
    only Bun/undici, name itself without a custom header.  The rewritten
    credential is what LiteLLM authenticates; the identity is used only by
    this listing filter.
    """

    if not master_key:
        return headers, False
    rewritten: list[tuple[bytes, bytes]] = []
    tagged = False
    for name, value in headers:
        lowered = name.decode("latin-1").lower()
        text = value.decode("latin-1")
        if lowered == "authorization":
            scheme, separator, credential = text.partition(" ")
            token = credential.strip()
            if (
                scheme.lower() == "bearer"
                and separator
                and _credential_tag(token, master_key)
            ):
                rewritten.append((name, f"{scheme} {master_key}".encode("latin-1")))
                tagged = True
                continue
        elif lowered == "x-api-key" and _credential_tag(text.strip(), master_key):
            rewritten.append((name, master_key.encode("latin-1")))
            tagged = True
            continue
        rewritten.append((name, value))
    return rewritten, tagged


def row_serves_only_generation(row: object) -> bool:
    """Whether one model-list row is an image, video or audio generator."""

    if not isinstance(row, Mapping):
        return False
    try:
        from ..core.model_catalog import listing_mode_serves_generation

        if listing_mode_serves_generation(row.get("mode")):
            return True
    except Exception:
        pass
    row_type = str(row.get("type") or "").strip().lower()
    if row_type in {"image", "video", "audio_generation"}:
        return True
    candidates: list[str] = []
    for key in ("id", "slug", "modelId", "model_id", "name"):
        value = row.get(key)
        if not isinstance(value, str) or not value.strip():
            continue
        name = value.strip()
        candidates.append(name)
        if key == "modelId" and ":" in name:
            candidates.append(name.rsplit(":", 1)[0])
    if not candidates:
        return False
    try:
        from ..core.model_catalog import route_serves_only_generation

        return any(route_serves_only_generation(name) for name in candidates)
    except Exception:
        return False


def _filter_list(rows: object) -> tuple[list[object], bool]:
    if not isinstance(rows, list):
        return rows if isinstance(rows, list) else [], False
    kept = [row for row in rows if not row_serves_only_generation(row)]
    return kept, len(kept) != len(rows)


def filter_model_list_payload(payload: object) -> tuple[object, bool]:
    """Remove generator rows from every model-list envelope this proxy serves."""

    if not isinstance(payload, Mapping):
        return payload, False
    result: dict[str, Any] = dict(payload)
    changed = False
    for key in ("data", "models", "list"):
        rows = result.get(key)
        if not isinstance(rows, list):
            continue
        kept, filtered = _filter_list(rows)
        if not filtered:
            continue
        changed = True
        result[key] = kept
        if key == "data":
            if "first_id" in result:
                first = kept[0].get("id") if kept and isinstance(kept[0], Mapping) else None
                result["first_id"] = first
            if "last_id" in result:
                last = kept[-1].get("id") if kept and isinstance(kept[-1], Mapping) else None
                result["last_id"] = last
    selector = result.get("model_selector_config")
    if isinstance(selector, list):
        updated_selector: list[object] = []
        selector_changed = False
        for surface in selector:
            if not isinstance(surface, Mapping):
                updated_selector.append(surface)
                continue
            models = surface.get("models")
            if not isinstance(models, list):
                updated_selector.append(surface)
                continue
            kept, filtered = _filter_list(models)
            if not filtered:
                updated_selector.append(surface)
                continue
            selector_changed = True
            updated_selector.append({**dict(surface), "models": kept})
        if selector_changed:
            changed = True
            result["model_selector_config"] = updated_selector
    return result, changed


def is_model_list_path(path: str) -> bool:
    normalized = str(path or "/").rstrip("/") or "/"
    return normalized in _LISTING_PATHS or normalized.startswith(_SELECTOR_PREFIX)


class AgentModelListMiddleware:
    """Filter generator rows out of model-list answers for agent clients."""

    def __init__(self, app: Any, *, key_provider: Any = None):
        self.app = app
        self._key_provider = key_provider

    def _key(self) -> str:
        if callable(self._key_provider):
            return str(self._key_provider() or "").strip()
        from .search_endpoint import master_key, proxy_general_settings

        return master_key(proxy_general_settings())

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        headers = [
            (name, value)
            for name, value in scope.get("headers") or []
            if isinstance(name, bytes) and isinstance(value, bytes)
        ]
        rewritten_headers, tagged_client = _rewrite_tagged_credential(headers, self._key())
        if tagged_client:
            scope = {**scope, "headers": rewritten_headers}
        if (
            str(scope.get("method") or "GET").upper() != "GET"
            or not is_model_list_path(str(scope.get("path") or "/"))
            or not agent_model_list_filter_enabled()
            or not (tagged_client or is_agent_client(_scope_headers(scope)))
        ):
            await self.app(scope, receive, send)
            return
        start: dict[str, Any] | None = None
        chunks: list[bytes] = []

        async def capture(message: dict[str, Any]) -> None:
            nonlocal start
            kind = message.get("type")
            if kind == "http.response.start":
                start = message
                return
            if kind == "http.response.body":
                chunk = message.get("body") or b""
                if isinstance(chunk, str):
                    chunk = chunk.encode("utf-8")
                chunks.append(chunk)
                if message.get("more_body", False):
                    return
                await _send_filtered(send, start, b"".join(chunks))
                return
            await send(message)

        await self.app(scope, receive, capture)


async def _send_filtered(
    send: Any, start: dict[str, Any] | None, body: bytes
) -> None:
    if start is None:
        await send({"type": "http.response.start", "status": 500, "headers": []})
        await send({"type": "http.response.body", "body": b"", "more_body": False})
        return
    headers = list(start.get("headers") or [])
    content_type = ""
    content_encoding = ""
    for name, value in headers:
        if not isinstance(name, bytes) or not isinstance(value, bytes):
            continue
        lowered = name.decode("latin-1").lower()
        if lowered == "content-type":
            content_type = value.decode("latin-1").lower()
        elif lowered == "content-encoding":
            content_encoding = value.decode("latin-1").lower()
    status = start.get("status")
    if (
        status == 200
        and "json" in content_type
        and content_encoding in {"", "identity"}
    ):
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            payload = None
        filtered, changed = filter_model_list_payload(payload)
        if changed:
            body = json.dumps(filtered, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            headers = [
                (name, value)
                for name, value in headers
                if not (
                    isinstance(name, bytes)
                    and name.decode("latin-1").lower() == "content-length"
                )
            ]
            headers.append((b"content-length", str(len(body)).encode("latin-1")))
            start = {**start, "headers": headers}
    await send(start)
    await send({"type": "http.response.body", "body": body, "more_body": False})


def register(app: Any) -> None:
    """Install the agent model-list filter once."""

    if getattr(app, _REGISTERED_ATTR, False):
        return
    setattr(app, _REGISTERED_ATTR, True)
    app.add_middleware(AgentModelListMiddleware)


__all__ = [
    "AgentModelListMiddleware",
    "agent_model_list_filter_enabled",
    "filter_model_list_payload",
    "is_agent_client",
    "is_model_list_path",
    "register",
    "row_serves_only_generation",
]
