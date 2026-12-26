from __future__ import annotations

import os
import ssl
from typing import Any, Optional
from urllib.parse import urlsplit, urlunsplit
import urllib.request


_KNOWN_API_ENDPOINT_SUFFIXES = (
    ("v1", "chat", "completions"),
    ("v1", "images", "generations"),
    ("v1", "completions"),
    ("v1", "responses"),
    ("v1", "messages"),
    ("v1", "models"),
    ("chat", "completions"),
    ("images", "generations"),
    ("completions",),
    ("responses",),
    ("messages",),
    ("models",),
)


#: Services that publish the same models on two documented roots: an OpenAI
#: one and a sibling Messages one.
#:
#: DeepSeek documents ``https://api.deepseek.com`` (or its ``/v1``
#: compatibility spelling) for the OpenAI wires and
#: ``https://api.deepseek.com/anthropic`` for Messages
#: (https://api-docs.deepseek.com/guides/anthropic_api).  MiniMax documents the
#: same split on every station: ``https://api.minimax.io/v1`` and
#: ``https://api.minimax.io/anthropic`` (global), ``https://api.minimax.cn``
#: (the China station; https://platform.minimax.cn) and
#: ``https://api.minimaxi.com`` (the host LiteLLM's own MiniMax adapter names).
#:
#: LiteLLM's adapters append the wire's own path to whatever base they are
#: handed, so deriving one wire's address from the other base sent requests to
#: paths neither service mounts.  Measured live (2026-12-11): DeepSeek and
#: MiniMax answer ``/v1/messages`` with 404; MiniMax also answers
#: ``/anthropic/v1/chat/completions`` with 404, while
#: ``/v1/chat/completions``, ``/v1/responses`` and ``/anthropic/v1/messages``
#: all exist.  Whichever official base a route is configured with must reach
#: all three wires, so both directions are resolved from this table.
#:
#: The sibling path is a property of the service, so the table is keyed by
#: exact host: a lookalike host (``api.minimax.cn.example.test``) is a
#: different service, and a base that names a path of its own (a gateway
#: prefix, a beta channel) is left exactly as configured.  ``api.minimax.chat``
#: is a legacy MiniMax host that serves the OpenAI base but not ``/anthropic``,
#: so it never states both roots and is not listed.
_DOCUMENTED_ANTHROPIC_ROOTS = {
    "api.deepseek.com": "anthropic",
    "api.minimax.io": "anthropic",
    "api.minimax.cn": "anthropic",
    "api.minimaxi.com": "anthropic",
}

#: Path segments a service uses to name the wire it mounts under that prefix.
#:
#: A provider published at ``https://host/anthropic`` (MiniMax, DeepSeek) and
#: one published at ``https://host/openai`` state where their API root is; the
#: ``/v1`` belongs to the surface the route uses, not to the base.  Appending it
#: here changed the address the user typed, and an Anthropic root then reached
#: the wire as ``/anthropic/v1/v1/messages`` on every path that also appended a
#: version.  The surface helper below adds the version once where the selected
#: protocol needs it.
_WIRE_ROOT_SEGMENTS = frozenset({"anthropic", "openai"})


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(
        self,
        request: urllib.request.Request,
        fp: Any,
        code: int,
        message: str,
        headers: Any,
        newurl: str,
    ) -> None:
        return None


def trust_context() -> ssl.SSLContext:
    """The trust store every outbound HTTPS request verifies against.

    ``ssl.create_default_context()`` with no argument trusts the bundle the
    interpreter was compiled against, which on macOS is LibreSSL's
    ``/etc/ssl/cert.pem`` -- a store that predates the roots several stations
    now chain to.  Measured live (2026-11-18): ``https://flux-code.cc`` is
    Cloudflare-fronted over ``SSL.com TLS ECC Root CA 2022``, verifies in
    ``curl`` and in ``openssl s_client``, and fails here with "unable to get
    local issuer certificate".  A station read that fails that way is reported
    as an unreachable site, so the saved-session probe, the remembered-password
    sign-in, the key list and 获取模型 all failed at once -- the account could
    not come back, its slots lost the keys that give them their prefix, and a
    route could not be listed from a key the app already held.

    certifi carries the current Mozilla store and is already on Core's path
    (LiteLLM's runtime depends on it); ``SSL_CERT_FILE`` still wins for an
    installation that pins its own bundle, and a machine without certifi keeps
    the interpreter's store rather than losing TLS entirely.
    """

    cafile = os.environ.get("SSL_CERT_FILE", "").strip()
    if not cafile:
        try:
            import certifi  # noqa: PLC0415 - optional dependency of the runtime

            cafile = certifi.where()
        except Exception:
            cafile = ""
    return ssl.create_default_context(cafile=cafile or None)


def isolated_http_opener() -> urllib.request.OpenerDirector:
    """Build an opener that cannot redirect credential-bearing requests.

    The TLS context is stated here as well: an opener built without an
    ``HTTPSHandler`` falls back to urllib's own default context, which is the
    interpreter's stale bundle -- so every credential-bearing read (获取模型,
    probes, account catalogs) verified against yesterday's roots while the
    relay client verified against today's.
    """

    handlers: list[Any] = [_NoRedirect()]
    if os.environ.get("LITELLM_USE_SYSTEM_PROXIES") != "1":
        handlers.insert(0, urllib.request.ProxyHandler({}))
    handlers.append(urllib.request.HTTPSHandler(context=trust_context()))
    return urllib.request.build_opener(*handlers)


def service_root(value: Any) -> Optional[str]:
    """Return the HTTP service root behind a configured API base or endpoint."""

    if not isinstance(value, str):
        return None
    try:
        parsed = urlsplit(value)
    except ValueError:
        return None
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return None
    if parsed.username is not None or parsed.password is not None:
        return None

    parts = [part for part in parsed.path.split("/") if part]
    suffix = _matched_endpoint_suffix(parts)
    if suffix is not None:
        parts = parts[: -len(suffix)]
    elif parts and parts[-1].lower() == "v1":
        parts.pop()
    return _url_with_path(parsed, parts).rstrip("/")


_BASE_URL_WIRE_SUFFIXES = frozenset({"v1", *_WIRE_ROOT_SEGMENTS})


def canonical_base_url(value: Any) -> str:
    """Return the upstream base identity shared by routes on one base URL.

    Configured bases, full endpoint spellings and the surface-specific URLs
    ``apply_surface_api_base`` writes all name the same upstream service.  Drop
    the endpoint suffix, the version segment and the wire-root segment so a
    request that was dispatched on ``/v1/chat/completions`` or
    ``/anthropic/v1/messages`` groups with sibling deployments still carrying
    their configured base URL.

    Scheme and host are lowercased and a default port is omitted; any gateway
    path prefix, non-default port, and scheme stay distinct.  An unresolved
    ``os.environ/NAME`` reference stays as the reference itself.
    """

    text = str(value or "").strip()
    if not text:
        return ""
    if text.startswith("os.environ/"):
        variable = text[len("os.environ/") :].strip()
        resolved = os.environ.get(variable, "").strip() if variable else ""
        if not resolved:
            return f"os.environ/{variable}" if variable else ""
        text = resolved
    split = _split_api_url(text)
    if split is None:
        return ""
    parsed, parts = split
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"}:
        return ""
    hostname = (parsed.hostname or "").lower()
    if not hostname:
        return ""
    try:
        port = parsed.port
    except ValueError:
        return ""
    host = f"[{hostname}]" if ":" in hostname else hostname
    default_port = 443 if scheme == "https" else 80
    netloc = f"{host}:{port}" if port is not None and port != default_port else host
    suffix = _matched_endpoint_suffix(parts)
    if suffix is not None:
        parts = parts[: -len(suffix)]
    while parts and parts[-1].lower() in _BASE_URL_WIRE_SUFFIXES:
        parts.pop()
    path = f"/{'/'.join(parts)}" if parts else ""
    return f"{scheme}://{netloc}{path}"


def _split_api_url(value: Any) -> Optional[tuple[Any, list[str]]]:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip().rstrip("/")
    parsed = urlsplit(text)
    if not parsed.scheme or not parsed.netloc:
        if "://" in text:
            return None
        parsed = urlsplit(f"https://{text}")
    if not parsed.scheme or not parsed.netloc:
        return None
    parts = [part for part in parsed.path.split("/") if part]
    return parsed, parts


def _matched_endpoint_suffix(parts: list[str]) -> Optional[tuple[str, ...]]:
    lowered = [part.lower() for part in parts]
    for suffix in _KNOWN_API_ENDPOINT_SUFFIXES:
        if len(lowered) >= len(suffix) and tuple(lowered[-len(suffix) :]) == suffix:
            return suffix
    return None


def _api_root_and_version(value: Any) -> Optional[tuple[Any, list[str], Optional[bool]]]:
    split = _split_api_url(value)
    if split is None:
        return None
    parsed, parts = split
    suffix = _matched_endpoint_suffix(parts)
    if suffix is None:
        return parsed, parts, None
    return parsed, parts[: -len(suffix)], suffix[0] == "v1"


def _url_with_path(parsed: Any, parts: list[str]) -> str:
    path = f"/{'/'.join(parts)}" if parts else ""
    return urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))


def _documented_wire_roots(parsed: Any, root_parts: list[str]) -> Optional[tuple[str, str]]:
    """The ``(OpenAI base, Messages endpoint)`` a documented service publishes.

    Only the service's own base spellings count: its OpenAI root (the bare
    host or the ``/v1`` compatibility spelling) and its Messages root
    (``/anthropic`` or ``/anthropic/v1``).  A configured path is the user's
    statement about where the service is mounted (a gateway prefix, a beta
    channel, a full endpoint already reduced to its root), so it is never
    rewritten from the table.
    """

    segment = _DOCUMENTED_ANTHROPIC_ROOTS.get((parsed.hostname or "").lower())
    if segment is None:
        return None
    lowered = [part.lower() for part in root_parts]
    if lowered not in ([], ["v1"], [segment], [segment, "v1"]):
        return None
    return (
        _url_with_path(parsed, ["v1"]).rstrip("/"),
        _url_with_path(parsed, [segment, "v1", "messages"]).rstrip("/"),
    )


def infer_api_surface(value: Any) -> Optional[str]:
    """The wire a base URL names structurally, when it names one.

    A path ending in ``/anthropic`` (or ``/anthropic/v1``, ``/v1/messages``)
    is the Messages wire regardless of the model names served under it: MiniMax
    publishes ``MiniMax-M4`` on ``https://api.minimax.cn/anthropic``, and the
    model-name heuristic would otherwise send its routes to Chat Completions.
    ``/responses`` is the Responses wire for the same reason.  A bare host or
    a generic ``/v1`` states no wire, so the caller keeps its model-name
    inference for those.
    """

    split = _split_api_url(value)
    if split is None:
        return None
    _, parts = split
    lowered = [part.lower() for part in parts]
    if not lowered:
        return None
    if lowered[-1] == "messages":
        return "anthropic"
    if lowered[-1] == "anthropic":
        return "anthropic"
    if len(lowered) >= 2 and lowered[-2] == "anthropic" and lowered[-1] in {"v1", "models"}:
        return "anthropic"
    if len(lowered) >= 3 and lowered[-3:] == ["anthropic", "v1", "models"]:
        return "anthropic"
    if lowered[-1] == "responses":
        return "openai/responses"
    return None


def normalize_configured_api_base(value: Any) -> str:
    text = str(value or "").strip()
    if text.startswith("os.environ/"):
        # An environment reference resolves to a complete base URL in the
        # process that owns it (the WorkBuddy worker's loopback origin drives
        # both of its variants).  It is never a host to guess a scheme for.
        return text
    split = _split_api_url(value)
    if split is None:
        return str(value or "").strip().rstrip("/")
    parsed, parts = split
    if _matched_endpoint_suffix(parts) is not None:
        # An explicit endpoint records whether its server is versioned. Keep
        # that distinction until the selected protocol maps it to a request.
        return _url_with_path(parsed, parts).rstrip("/")
    if parts and parts[-1].lower() in _WIRE_ROOT_SEGMENTS:
        # The service named the wire root it mounts.  A version belongs to the
        # selected surface's address, not to the base the user pointed at.
        return _url_with_path(parsed, parts).rstrip("/")
    if not parts or parts[-1].lower() != "v1":
        parts.append("v1")
    return _url_with_path(parsed, parts).rstrip("/")


def api_base_for_surface(value: Any, surface: Any) -> str:
    text = str(value or "").strip()
    if text.startswith("os.environ/"):
        # See ``normalize_configured_api_base``: the resolved value already
        # carries the endpoint the surface adapter needs.
        return text
    root = _api_root_and_version(value)
    if root is None:
        return str(value or "").strip().rstrip("/")
    parsed, root_parts, endpoint_was_versioned = root
    surface_text = str(surface or "").strip().lower()
    documented = _documented_wire_roots(parsed, root_parts)

    if root_parts and root_parts[-1].lower() == "v1":
        versioned_parts = root_parts
    elif endpoint_was_versioned is False:
        versioned_parts = root_parts
    else:
        versioned_parts = [*root_parts, "v1"]

    if surface_text == "anthropic":
        # LiteLLM's Anthropic client appends `/v1/messages` unless that complete
        # endpoint is already present. Supplying the final endpoint prevents a
        # configured `/v1` base from becoming `/v1/v1/messages`.
        if documented is not None:
            # The service documents its Messages wire under a sibling path, so
            # the OpenAI base is not the root to append to (DeepSeek and
            # MiniMax answer `/v1/messages` with 404 and serve
            # `/anthropic/v1/messages`).
            return documented[1]
        anthropic_parts = [*versioned_parts]
        if endpoint_was_versioned is not False and (
            not anthropic_parts or anthropic_parts[-1].lower() != "v1"
        ):
            anthropic_parts.append("v1")
        anthropic_parts.append("messages")
        return _url_with_path(parsed, anthropic_parts).rstrip("/")
    if surface_text in {"openai/chat", "openai/responses"}:
        if documented is not None:
            # The reverse holds too: a route configured with the Messages root
            # must not send Chat/Responses under it (MiniMax answers
            # `/anthropic/v1/chat/completions` with 404).
            return documented[0]
        return _url_with_path(parsed, versioned_parts).rstrip("/")
    return normalize_configured_api_base(value)


def is_unversioned_anthropic_messages_endpoint(value: Any) -> bool:
    split = _split_api_url(value)
    if split is None:
        return False
    _, parts = split
    return bool(parts) and parts[-1].lower() == "messages" and (
        len(parts) == 1 or parts[-2].lower() != "v1"
    )


def apply_surface_api_base(request_kwargs: dict, surface: Any) -> bool:
    litellm_params = request_kwargs.get("litellm_params")
    if not isinstance(litellm_params, dict):
        return False
    configured = litellm_params.get("api_base")
    if not isinstance(configured, str) or not configured.strip():
        return False
    normalized = api_base_for_surface(configured, surface)
    if not normalized:
        return False
    updated = litellm_params.copy()
    updated["api_base"] = normalized
    request_kwargs["litellm_params"] = updated
    changed = normalized != configured or request_kwargs.get("api_base") != normalized
    request_kwargs["api_base"] = normalized
    metadata = request_kwargs.get("litellm_metadata")
    if isinstance(metadata, dict):
        updated_metadata = metadata.copy()
        updated_metadata["api_base"] = normalized
        request_kwargs["litellm_metadata"] = updated_metadata
        changed = changed or metadata.get("api_base") != normalized
    return changed

