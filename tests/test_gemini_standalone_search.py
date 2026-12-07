from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from young_router.proxy import search_endpoint


_MODEL = "gemini-4-neon"
_INPUT = "private conversation that should not become a query"
_NATIVE_SOURCE = "https://native.test/source"
_WEB_SOURCE = "https://docs.test/reference"


def _deployment(base, model, key="route-test-key"):
    return {"litellm_params": {"api_base": base, "api_key": key, "model": model}}


def _grounded():
    return httpx.Response(200, json={"candidates": [{
        "content": {"parts": [{"text": "The model's answer is not a search result."}]},
        "groundingMetadata": {
            "webSearchQueries": ["query"],
            "groundingChunks": [
                {"web": {"uri": _NATIVE_SOURCE, "title": "Gemini source"}},
                {"retrievedContext": {"uri": "https://native.test/not-a-web-source"}},
            ],
        },
    }]})


class GeminiStandaloneSearchTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        search_endpoint.reset_references()
        search_endpoint.reset_unsupported_cache()
        self.addCleanup(search_endpoint.reset_references)
        self.addCleanup(search_endpoint.reset_unsupported_cache)
        scratch = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(search_endpoint, "_search_state_file_path", return_value=str(scratch / "refs.json")))

    def _route(self, handler, *entries):
        client_cls = httpx.AsyncClient
        self.enterContext(patch.object(
            httpx, "AsyncClient",
            side_effect=lambda **kwargs: client_cls(transport=httpx.MockTransport(handler), **kwargs),
        ))
        self.enterContext(patch.object(search_endpoint, "_router_entries", return_value=entries))

    async def _search(self, *, commands=None, access="live", filters=None, request_id="gemini-test"):
        return await search_endpoint._search({
            "id": request_id,
            "model": _MODEL,
            "input": [{"role": "user", "content": _INPUT}],
            "commands": {"search_query": [{"q": "documentation"}]} if commands is None else commands,
            "settings": {"external_web_access": access, "filters": filters},
        }, _MODEL)

    async def test_prefers_native_grounding_over_compatible_relay_or_other_model(self):
        requests = []

        def handle(request):
            requests.append(request)
            self.assertEqual("POST", request.method)
            self.assertEqual(
                "https://generativelanguage.googleapis.com/v1beta/models/gemini-4-neon:generateContent",
                str(request.url),
            )
            self.assertEqual("native-test-key", request.headers["x-goog-api-key"])
            self.assertEqual([{"google_search": {}}], json.loads(request.content)["tools"])
            self.assertNotIn(_INPUT.encode(), request.content)
            return _grounded()

        self._route(
            handle,
            _deployment("https://relay.test/v1", "openai/gemini-4-neon"),
            _deployment("https://api.deepseek.com/v1", "deepseek/deepseek-v4.1-flash"),
            _deployment("https://generativelanguage.googleapis.com/v1beta/openai", "openai/gemini-4-neon", "native-test-key"),
        )
        answer = await self._search()
        self.assertEqual(1, len(requests))
        self.assertEqual([_NATIVE_SOURCE], [row["url"] for row in answer["results"]])
        self.assertNotIn("The model's answer", answer["output"])
        self.assertEqual(_NATIVE_SOURCE, search_endpoint.resolve_reference(answer["results"][0]["ref_id"]))

    async def test_ungrounded_native_reply_uses_original_same_model_gateway(self):
        requests = []

        def handle(request):
            requests.append(request.url.host)
            if request.url.host == "native.test":
                self.assertEqual("https://native.test/gateway/v1beta/models/gemini-4-neon:generateContent", str(request.url))
                return httpx.Response(200, json={"candidates": [{"content": {
                    "parts": [{"text": "Try https://unverified.test/guess"}],
                }}]})
            self.assertEqual("https://relay.test/v1/alpha/search", str(request.url))
            self.assertEqual(_MODEL, json.loads(request.content)["model"])
            return httpx.Response(200, json={
                "output": "Gateway source",
                "results": [{"type": "text_result", "ref_id": "turn17search0", "url": _WEB_SOURCE}],
            })

        self._route(
            handle,
            _deployment("https://relay.test/v1", "openai/gemini-4-neon"),
            _deployment("https://native.test/gateway/v1beta", "gemini/models/gemini-4-neon"),
        )
        answer = await self._search()
        self.assertEqual(["native.test", "relay.test"], requests)
        self.assertEqual([_WEB_SOURCE], [row["url"] for row in answer["results"]])
        self.assertNotIn("unverified.test", answer["output"])

    async def test_unsupported_gemini_relay_keeps_existing_browser_and_page_paths(self):
        requests = []

        def handle(request):
            requests.append((request.method, str(request.url)))
            if request.method == "POST":
                return httpx.Response(404)
            self.assertNotIn("authorization", request.headers)
            return httpx.Response(200, text="<title>Reference</title><main><p>The original page reader works.</p></main>")

        self._route(
            handle,
            _deployment("https://api.deepseek.com/v1", "deepseek/deepseek-v4.1-flash"),
            _deployment("https://relay.test/v1", "openai/[group]Gemini-4-Neon"),
        )
        answer = await self._search(access=True)
        self.assertIn("cua_repl", answer["output"])
        self.assertEqual([], answer["results"])
        opened = await self._search(commands={"open": [{"ref_id": _WEB_SOURCE}]}, request_id="new-request")
        self.assertIn("The original page reader works.", opened["output"])
        self.assertEqual([("POST", "https://relay.test/v1/alpha/search"), ("GET", _WEB_SOURCE)], requests)

    async def test_cached_indexed_filtered_and_implicit_queries_do_not_start_native_search(self):
        def unexpected(request):
            self.fail(f"did not expect an outbound lookup: {request.method} {request.url.host}")

        self._route(unexpected, _deployment("", "gemini/gemini-4-neon"))
        for options in (
            {"access": False}, {"access": "cached"}, {"access": "indexed"}, {"access": None},
            {"commands": {}}, {"filters": {"allowed_domains": ["docs.test"]}},
            {"commands": {"search_query": [{"q": "current docs", "recency": 3}]}},
        ):
            with self.subTest(options=options):
                self.assertEqual([], (await self._search(**options))["results"])
