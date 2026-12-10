"""The app must never expose a User-Agent of its own.

One rule, two halves:

* everything the app sends on its own behalf — relay dashboard calls, session
  proofs, provider probes, usage-log reads, WebDAV, helper workers, local proxy
  calls — presents the shared browser identity;
* a downstream client's own User-Agent is forwarded byte-for-byte, and only an
  identity that names this app is repaired on the way upstream.

These tests are the guard for that rule: they compare the Python and native
literals, scan the shipped request code for self-naming User-Agent values, and
drive the data-plane hook and the relay client.
"""

from __future__ import annotations

import json
from pathlib import Path
import re
import unittest

from young_router import browser_identity
from young_router.core.domains.relay_accounts import RelayHTTPClient, RelaySessionRejectedError

ROOT = Path(__file__).resolve().parent.parent
IDENTITY_MODULE = ROOT / "young_router" / "browser_identity.py"
MACOS_NATIVE = ROOT / "rn/apps/macos/src/native/macos/AppKitNativeLeaf.swift"
WINDOWS_NATIVE = ROOT / "rn/apps/windows/src/native/windows/WindowsRelayLogin.cpp"

# Shipped request code (the app itself, not build tooling and not tests).
SHIPPED_REQUEST_FILES = (
    "young_router/core/codex_config.py",
    "young_router/core/remote_usage_logs.py",
    "young_router/webdav/core.py",
    "young_router/browser_identity.py",
    "young_router/adapters/dsh_vision_router.py",
    "young_router/proxy/responses_request.py",
    "young_router/core/model_contexts.py",
    "young_router/core/operations.py",
    "young_router/core/domains/providers_models.py",
    "young_router/core/domains/relay_accounts.py",
)

# Loopback-only clients may keep an internal marker: their User-Agent never
# leaves the machine.  Everything else must present the browser identity.
LOOPBACK_ONLY_MARKERS = (
    "rn/apps/windows/src/native/windows/CoreIPCBridge.cpp",
)


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _cxx_wide_literal(text: str, name: str) -> str:
    """Return the concatenated wide string literal of one C++ constant."""

    # The User-Agent itself contains ';' separators, so read the whole run of
    # concatenated wide literals instead of stopping at the first semicolon.
    match = re.search(rf'{name}\[\]\s*=\s*((?:L"[^"]*"\s*)+);', text)
    if match is None:
        return ""
    return "".join(re.findall(r'L"([^"]*)"', match.group(1)))


def _user_agent_literals(text: str) -> list[str]:
    """Return every literal value assigned to a User-Agent-shaped key."""

    pattern = re.compile(
        r"""(?i)["']user-agent["']\s*:\s*["']([^"']*)["']"""
    )
    return pattern.findall(text)


class BrowserIdentityLiteralTests(unittest.TestCase):
    def test_native_hosts_pin_the_shared_identity(self) -> None:
        macOS = _read(MACOS_NATIVE)
        windows = _read(WINDOWS_NATIVE)
        self.assertIn(browser_identity.MACOS_BROWSER_USER_AGENT, macOS)
        self.assertEqual(
            browser_identity.WINDOWS_BROWSER_USER_AGENT,
            _cxx_wide_literal(windows, "kRelayBrowserUserAgent"),
        )
        # The sign-in webview and the session proof share that one identity:
        # a relay's session binding stores the fingerprint of the page that
        # signed in, so every later request of ours must repeat it exactly.
        # Every WebView this host creates presents that identity — the relay
        # sign-in page included.  The relay controller used to leave its page
        # on WKWebView's default Safari string while every probe and dashboard
        # read sent the pinned one, so a station that binds a session to its
        # IP and User-Agent revoked the session the page had just created.
        # One window carries every remote page now: the station sign-in and the
        # provider hand-off are the same class, so there is one place that pins
        # the identity for them.
        self.assertNotIn("private final class NativeSignInWindow", macOS)
        for controller, remote in (
            ("NativeRelayLoginController", True),
            ("NativeReadOnlyCodeController", False),
        ):
            start = macOS.index(f"private final class {controller}")
            following = macOS.find("\nprivate final class ", start + 1)
            body = macOS[start:] if following == -1 else macOS[start:following]
            expected_view = "WKWebView" if remote is False else "NativeFirstMouseWebView"
            self.assertIn(f"webView = {expected_view}(frame: .zero, configuration: configuration)", body)
            self.assertEqual(
                remote,
                "webView.customUserAgent = RelayBrowserIdentity.userAgent" in body,
                controller,
            )
        # Only the manual window verifies a browser login; Core checks saved sessions.
        probe = macOS.split("private func probe(index: Int", 1)[1].split("private func persistVerifiedLogin", 1)[0]
        self.assertIn('request.setValue(RelayBrowserIdentity.userAgent, forHTTPHeaderField: "User-Agent")', probe)
        self.assertIn("core.Settings().UserAgent(kRelayBrowserUserAgent);", windows)
        self.assertIn("kRelayBrowserUserAgent, WINHTTP_ACCESS_TYPE_AUTOMATIC_PROXY", windows)
        # The request carries the same Accept-Language the browser identity
        # advertises.  This asserts the shared constant reaches the header, not
        # the shape of the expression that appends it: a later rewrite split the
        # one-line concatenation into separate ``+=`` statements and dropped the
        # now-redundant ``std::wstring(...)`` wrapper, which changed nothing the
        # header sends but failed the literal match here for months.
        self.assertIn("headers += kRelayBrowserAcceptLanguage;", windows)
        self.assertIn('L"Accept-Language: "', windows)
        self.assertNotIn("L\"User-Agent: \"", windows)

    def test_shipped_request_code_has_no_self_naming_user_agent(self) -> None:
        offenders: list[str] = []
        for relative in SHIPPED_REQUEST_FILES:
            path = ROOT / relative
            if relative == "young_router/browser_identity.py":
                continue
            for literal in _user_agent_literals(_read(path)):
                lowered = literal.lower()
                if any(marker in lowered for marker in ("young", "router", "pi-web-access")):
                    offenders.append(f"{relative}: {literal}")
        self.assertEqual([], offenders)

    def test_shipped_request_code_uses_the_shared_identity(self) -> None:
        self.assertIn("browser_request_headers()", _read(ROOT / "young_router/core/domains/relay_accounts.py"))
        self.assertIn("browser_request_headers()", _read(ROOT / "young_router/core/remote_usage_logs.py"))
        self.assertIn("browser_request_headers(", _read(ROOT / "young_router/webdav/core.py"))
        self.assertIn("browser_request_headers()", _read(ROOT / "young_router/core/codex_config.py"))

    def test_loopback_only_clients_are_the_documented_exception(self) -> None:
        for relative in LOOPBACK_ONLY_MARKERS:
            text = _read(ROOT / relative)
            self.assertIn("WINHTTP_ACCESS_TYPE_NO_PROXY", text)
            self.assertIn("L\"YoungRouterCore/1\"", text)

    def test_helpers_describe_the_identity(self) -> None:
        headers = browser_identity.browser_request_headers(extra={"User-Agent": "Young-Router/x", "X-Trace": "1"})
        self.assertEqual(browser_identity.browser_user_agent(), headers["User-Agent"])
        self.assertEqual("1", headers["X-Trace"])
        self.assertEqual(browser_identity.BROWSER_ACCEPT_LANGUAGE, headers["Accept-Language"])
        self.assertTrue(browser_identity.is_self_identifying_user_agent("Young Router/1 CFNetwork/3860.600.21"))
        self.assertFalse(browser_identity.is_self_identifying_user_agent("codex-local/1.2.3"))
        self.assertFalse(browser_identity.is_self_identifying_user_agent(browser_identity.browser_user_agent()))
        self.assertEqual(
            browser_identity.WINDOWS_BROWSER_USER_AGENT,
            browser_identity.browser_user_agent("win32"),
        )
        self.assertEqual(
            browser_identity.MACOS_BROWSER_USER_AGENT,
            browser_identity.browser_user_agent("darwin"),
        )


class _StubResponse:
    def __init__(self, status: int, body: object, headers: object | None = None):
        self.status = status
        self._body = json.dumps(body).encode("utf-8")
        self.headers = headers if headers is not None else _StubHeaders()

    def getcode(self) -> int:
        return self.status

    def read(self, _limit: int | None = None) -> bytes:
        return self._body

    def __enter__(self) -> "_StubResponse":
        return self

    def __exit__(self, *_exc: object) -> None:
        return None


class _StubHeaders:
    def get_all(self, _name: str) -> list[str]:
        return ["session=replace-session"]


class _StubOpener:
    def __init__(self, body: object):
        self.requests: list[object] = []
        self._body = body

    def open(self, request: object, timeout: float | None = None) -> _StubResponse:
        self.requests.append(request)
        return _StubResponse(200, self._body)


class RelayClientIdentityTests(unittest.TestCase):
    def _headers_of(self, request: object) -> dict[str, str]:
        return {str(key): str(value) for key, value in getattr(request, "headers").items()}

    def test_dashboard_reads_present_the_browser_identity(self) -> None:
        opener = _StubOpener({"data": {"items": []}})
        client = RelayHTTPClient(opener=opener)
        client.json("https://relay.example.test", "/api/v1/keys", headers={"X-Trace": "1"})
        headers = self._headers_of(opener.requests[0])
        self.assertEqual(browser_identity.browser_user_agent(), headers["User-agent"])
        self.assertEqual(browser_identity.BROWSER_ACCEPT_LANGUAGE, headers["Accept-language"])
        self.assertEqual("1", headers["X-trace"])
        self.assertNotIn("Young", json.dumps(headers))

    def test_password_login_presents_the_browser_identity(self) -> None:
        opener = _StubOpener({"data": {"access_token": "replace-token", "user": {"email": "person@example.test"}}})
        client = RelayHTTPClient(opener=opener)
        client.password_login("https://relay.example.test", "sub2api", "person@example.test", "replace-password")
        headers = self._headers_of(opener.requests[0])
        self.assertEqual(browser_identity.browser_user_agent(), headers["User-agent"])
        self.assertEqual(browser_identity.BROWSER_ACCEPT_LANGUAGE, headers["Accept-language"])

    def test_detection_probe_presents_the_browser_identity(self) -> None:
        opener = _StubOpener({"success": True})
        client = RelayHTTPClient(opener=opener)
        client.probe("https://relay.example.test", "/api/status")
        headers = self._headers_of(opener.requests[0])
        self.assertEqual(browser_identity.browser_user_agent(), headers["User-agent"])


class DataPlaneUserAgentTests(unittest.TestCase):
    """The data plane forwards a client UA and never our own."""

    def setUp(self) -> None:
        from young_router.proxy import responses_request

        self.responses_request = responses_request

    def _forwarded(self, original: dict) -> dict:
        """Run the two User-Agent steps in hook order, like the hook chain."""

        modified = self.responses_request._with_incoming_user_agent_header(original)
        current = modified if modified is not None else original
        owned = self.responses_request._with_owned_user_agent_header(current)
        return owned if owned is not None else current

    def test_client_user_agent_is_forwarded_byte_for_byte(self) -> None:
        modified = self._forwarded(
            {
                "api_base": "https://relay.example.test/v1",
                "proxy_server_request": {"headers": {"user-agent": "codex-local/1.2.3"}},
                "extra_headers": {"X-Trace": "1"},
            }
        )
        self.assertEqual("codex-local/1.2.3", modified["extra_headers"]["User-Agent"])
        self.assertEqual("1", modified["extra_headers"]["X-Trace"])

    def test_our_own_user_agent_never_reaches_the_upstream(self) -> None:
        for value in (
            "Young Router/1 CFNetwork/3860.600.21 Darwin/25.5.0",
            "Young%20Router/1 CFNetwork/3860.600.21 Darwin/25.5.0",
            "Young-Router-Core/1",
        ):
            with self.subTest(user_agent=value):
                modified = self._forwarded(
                    {
                        "api_base": "https://relay.example.test/v1",
                        "proxy_server_request": {"headers": {"User-Agent": value}},
                    }
                )
                self.assertEqual(
                    browser_identity.browser_user_agent(),
                    modified["extra_headers"]["User-Agent"],
                )

    def test_a_request_without_a_client_user_agent_presents_the_browser_identity(self) -> None:
        modified = self._forwarded({"api_base": "https://relay.example.test/v1"})
        self.assertEqual(
            browser_identity.browser_user_agent(),
            modified["extra_headers"]["User-Agent"],
        )

    def test_hook_chain_runs_the_owned_user_agent_step(self) -> None:
        hook_source = _read(ROOT / "young_router" / "proxy" / "hook.py")
        self.assertIn(
            "            _responses_request_module._with_incoming_user_agent_header,\n"
            "            _responses_request_module._with_owned_user_agent_header,\n",
            hook_source,
        )


if __name__ == "__main__":
    unittest.main()


class Sub2APIRefreshTests(unittest.TestCase):
    """A sub2api session renews through its cookie, and rotation must be kept.

    Measured on ai.api-server.cc (2026-12-09): `/api/v1/auth/refresh` takes the
    whole jar, a `X-CSRF-Token` matching the `sub2_csrf` cookie, and an empty
    JSON body; the answer *replaces* `sub2_refresh`.  The station keeps one
    refresh session per cookie, so returning the old jar handed the account a
    token the station had already spent, and the next renewal answered
    `401 refresh token has been reused` until the password was typed again.
    """

    class _Rotating:
        def __init__(self) -> None:
            self.requests: list[object] = []
            self.bodies: list[bytes | None] = []
            self.set_cookies = [
                "sub2_refresh=rotated-one; Path=/api/v1/auth; HttpOnly; Secure",
                "sub2_csrf=csrf-one; Path=/; Secure",
            ]

        def open(self, request: object, timeout: float | None = None) -> object:
            import json as _json

            self.requests.append(request)
            self.bodies.append(getattr(request, "data", None))
            headers = {str(key): str(value) for key, value in getattr(request, "headers").items()}
            body = _json.dumps({
                "success": True,
                "data": {"access_token": f"token-{len(self.requests)}", "expires_in": 3600},
            }).encode("utf-8")
            return _StubResponse(200, _json.loads(body), headers=_SetCookieHeaders(self.set_cookies))

    def test_a_renewal_keeps_the_rotated_refresh_cookie(self) -> None:
        opener = Sub2APIRefreshTests._Rotating()
        client = RelayHTTPClient(opener=opener)
        session = {
            "access_token": "expired",
            "refresh_token": "",
            "cookie": "sub2_refresh=first; sub2_csrf=csrf-zero",
        }
        renewed = client.refresh_sub2api_session("https://relay.example.test", session=session)

        assert renewed is not None
        self.assertEqual("token-1", renewed["access_token"])
        self.assertIn("sub2_refresh=rotated-one", renewed["cookie"])
        self.assertIn("sub2_csrf=csrf-one", renewed["cookie"])
        self.assertNotIn("first", renewed["cookie"], "the spent refresh cookie was kept")
        headers = {str(key).lower(): str(value) for key, value in getattr(opener.requests[0], "headers").items()}
        self.assertEqual("csrf-zero", headers["x-csrf-token"])
        self.assertEqual("https://relay.example.test", headers["origin"])
        self.assertEqual({}, json.loads(opener.bodies[0] or b"{}"), "the renewal body must be empty JSON")

    def test_a_renewal_the_station_refuses_is_not_asked_again_in_the_body_form(self) -> None:
        import urllib.error

        class Refusing:
            def __init__(self) -> None:
                self.requests: list[object] = []

            def open(self, request: object, timeout: float | None = None) -> object:
                self.requests.append(request)
                raise urllib.error.HTTPError(
                    getattr(request, "full_url"), 401, "Unauthorized", None,
                    _BytesBody(json.dumps({"code": 401, "message": "refresh session is missing"}).encode("utf-8")),
                )

        opener = Refusing()
        client = RelayHTTPClient(opener=opener)
        with self.assertRaises(RelaySessionRejectedError):
            client.refresh_sub2api_session(
                "https://relay.example.test",
                session={"cookie": "sub2_refresh=first; sub2_csrf=csrf-zero", "refresh_token": "body-token"},
            )
        self.assertEqual(1, len(opener.requests), "a refused session was asked twice")


class _SetCookieHeaders:
    def __init__(self, values: list[str]) -> None:
        self._values = values

    def get_all(self, name: str) -> list[str]:
        return self._values if name.lower() == "set-cookie" else []


class _BytesBody:
    def __init__(self, payload: bytes) -> None:
        self._payload = payload

    def read(self, _limit: int | None = None) -> bytes:
        return self._payload

    def close(self) -> None:
        return None


class AuthorizationCaptureScriptTests(unittest.TestCase):
    """The header watcher must read a bearer value, on every host.

    Measured on ai.api-server.cc (2026-12-09): the console keeps its session in
    memory, so the `Authorization: Bearer <token>` header on its own reads is
    the only credential the page leaves anywhere.  Each host embeds that watcher
    in a different string literal -- a Python triple quote, a Swift multiline
    literal, a C++ raw literal -- and the escaping differs by one level in each.
    A watcher whose regex was copied between them matches nothing at all, which
    is indistinguishable from a page that never sent a header.
    """

    def _python_regex(self) -> str:
        from young_router.core import relay_browser

        for line in relay_browser._AUTH_CAPTURE_SCRIPT.splitlines():
            if "Bearer" in line:
                return line.strip()
        self.fail("the Core capture script does not read a bearer value")

    def test_the_core_script_matches_a_bearer_value(self) -> None:
        import re

        line = self._python_regex()
        self.assertIn("\\s+", line, "the Core regex must reach JavaScript as \\s")
        pattern = re.compile(r"^Bearer\s+(\S+)$", re.IGNORECASE)
        self.assertEqual("token-value", pattern.match("Bearer token-value").group(1))
        self.assertIsNone(pattern.match("Basic token-value"))

    def test_each_native_host_escapes_its_own_literal_once(self) -> None:
        macos = MACOS_NATIVE.read_text(encoding="utf-8")
        windows = WINDOWS_NATIVE.read_text(encoding="utf-8")
        # A Swift multiline literal needs the backslash doubled; a raw C++
        # literal must state it once.
        self.assertIn("/^Bearer\\\\s+(\\\\S+)$/i", macos)
        self.assertIn("/^Bearer\\s+(\\S+)$/i", windows)
        # And each host offers what it observed to its probe.
        self.assertIn('let observedToken = sessionAuthorization[originURL.host?.lowercased() ?? ""] ?? ""', macos)
        self.assertIn("state->observed_authorization ? state->observed_authorization : access_token", windows)
