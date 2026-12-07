"""Read real Google grounding sources from a route that speaks GenerateContent."""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from ..api_base import service_root
from ..browser_identity import browser_request_headers

_GOOGLE_API = "generativelanguage.googleapis.com"
_GEMINI_ID = re.compile(r"gemini-[a-z0-9][a-z0-9_.-]*", re.IGNORECASE)


class SearchUnavailable(Exception):
    """A Gemini request did not return sources."""


def is_gemini_model(model: str) -> bool:
    # Some relays prefix the upstream id with a local group label or google/.
    leaf = re.sub(r"^(?:\[[^\]]+\])+", "", model.rsplit("/", 1)[-1])
    return bool(_GEMINI_ID.fullmatch(leaf))


def generate_content_endpoint(base: str, model: str, *, native_adapter: bool) -> str | None:
    """The official API or a route explicitly configured to speak Gemini."""

    model = model.removeprefix("models/")
    if not _GEMINI_ID.fullmatch(model):
        return None
    if native_adapter and not base:
        base = f"https://{_GOOGLE_API}"
    try:
        parsed = urlsplit(base)
        official = parsed.hostname == _GOOGLE_API and parsed.scheme == "https"
        if parsed.username is not None or parsed.password is not None:
            return None
    except ValueError:
        return None
    if official:
        root = urlunsplit((parsed.scheme, parsed.netloc, "", "", ""))
    elif native_adapter and (root := service_root(base)):
        root = root.removesuffix("/v1beta")
    else:
        return None
    return f"{root}/v1beta/models/{model}:generateContent"


def _web_url(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    url = value.strip()
    try:
        parsed = urlsplit(url)
        if parsed.scheme in {"https", "http"} and parsed.hostname and parsed.username is None:
            return url
    except ValueError:
        pass
    return None


async def google_search(endpoint: str, key: str, query: str, client: Any) -> list[dict[str, str]]:
    response = await client.post(
        endpoint,
        headers=browser_request_headers(extra={"x-goog-api-key": key}),
        json={
            "contents": [{"role": "user", "parts": [{"text": f"Use Google Search to find sources for: {query}"}]}],
            "tools": [{"google_search": {}}],
            "generationConfig": {"maxOutputTokens": 1024},
        },
        timeout=20,
    )
    if response.status_code != 200:
        raise SearchUnavailable(f"HTTP {response.status_code}")
    try:
        payload = response.json()
    except ValueError as exc:
        raise SearchUnavailable("invalid JSON") from exc
    candidates = payload.get("candidates") if isinstance(payload, dict) else None
    for candidate in candidates if isinstance(candidates, list) else []:
        metadata = candidate.get("groundingMetadata") if isinstance(candidate, dict) else None
        chunks = metadata.get("groundingChunks") if isinstance(metadata, dict) else None
        rows = []
        for chunk in chunks if isinstance(chunks, list) else []:
            web = chunk.get("web") if isinstance(chunk, dict) else None
            if isinstance(web, dict) and (url := _web_url(web.get("uri"))):
                title = web.get("title")
                rows.append({"url": url, "title": title if isinstance(title, str) else url})
        if rows:
            return rows
    # Links written in a completion do not prove a search ran.
    raise SearchUnavailable("no grounding sources")
