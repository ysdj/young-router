"""WorkBuddy (CN / international) provider integration.

The upstream protocol is a third-party package staged at build time, so these
tests drive the seam instead of the network: a stub runtime stands in for the
worker and asserts what Core asks it for and what the provider domain does with
the answer.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock
import unittest.mock

from young_router.adapters import workbuddy
from young_router.core.domains import DomainError
from young_router.core.domains.providers_models import ProvidersModelsDomain
from young_router.core.provider_auth import ProviderAuthManager
from young_router.core.service import CoreStore


ROOT = Path(__file__).resolve().parents[1]


CATALOG = [
    {
        "id": "glm-5.3",
        "name": "GLM-5.3",
        "contextWindow": 1_000_000,
        "maxTokens": 64_000,
        "supportsImages": True,
        "creditMultiplier": 0.79,
    },
    {
        "id": "hy3",
        "name": "Hy3",
        "contextWindow": 192_000,
        "maxTokens": 64_000,
        "supportsImages": True,
        "creditMultiplier": 0.0,
    },
]

# The international catalog states a default budget well below the window its
# requests are actually accepted at: a measured 1,048,301-token request is
# answered by the same endpoint that publishes the 300,000 default.
INTERNATIONAL_CATALOG = [
    {
        "id": "deepseek-v4.1-flash",
        "name": "Deepseek-V4.1-Flash",
        "contextWindow": 300_000,
        "defaultContextWindow": 300_000,
        "maxInputTokens": 1_000_000,
        "supportedContextWindows": [300_000, 1_000_000],
        "maxTokens": 128_000,
        "supportsImages": True,
        "billing": {"credits": "x0.00", "free": True},
    },
]


class StubRuntime:
    """The worker surface Core depends on, without a Node process."""

    def __init__(self, *, state: str = "signed-in", available: bool = True) -> None:
        self.state = state
        self.available = available
        self.catalog = CATALOG
        self.calls: list[tuple[str, str]] = []
        self.stopped = 0

    def provider_status(self, provider: str) -> dict[str, object]:
        self.calls.append(("provider_status", provider))
        if not self.available:
            return {}
        return {
            "provider": provider,
            "state": self.state,
            "nickname": "Example User",
            "domain": "www.codebuddy.cn" if provider == "workbuddy" else "www.workbuddy.ai",
            "catalogSource": "live",
            "modelCount": len(CATALOG),
        }

    def status(self, *, refresh: bool = False) -> dict[str, object]:
        self.calls.append(("status", "refresh" if refresh else "read"))
        if not self.available:
            return {"available": False, "detail": "integration_unstaged", "providers": {}}
        return {
            "available": True,
            "providers": {name: self.provider_status(name) for name in workbuddy.WORKBUDDY_PROVIDERS},
        }

    def models(self, provider: str, *, refresh: bool = False) -> dict[str, object]:
        self.calls.append(("models", provider))
        if not self.available:
            return {"available": False, "detail": "integration_unstaged", "models": []}
        if self.state != "signed-in":
            return {"available": False, "detail": "signed out", "models": [], "status": {}}
        return {
            "available": True,
            "source": "live",
            "fetched_at_ms": 1,
            "models": [dict(entry) for entry in self.catalog],
            "status": self.provider_status(provider),
        }

    def environment(self, *, autostart: bool = False) -> dict[str, str]:
        return {
            workbuddy.API_BASE_ENV[workbuddy.WORKBUDDY_PROVIDER]: "http://127.0.0.1:1/workbuddy/v1",
            workbuddy.API_KEY_ENV[workbuddy.WORKBUDDY_PROVIDER]: "local-token",
            workbuddy.API_BASE_ENV[workbuddy.WORKBUDDY_GLOBAL_PROVIDER]: "http://127.0.0.1:1/workbuddy-global/v1",
            workbuddy.API_KEY_ENV[workbuddy.WORKBUDDY_GLOBAL_PROVIDER]: "local-token",
        }

    def open_desktop_app(self, provider: str) -> dict[str, object]:
        self.calls.append(("open_desktop_app", provider))
        return {
            "app_name": "WorkBuddy" if provider == "workbuddy" else "WorkBuddy Global",
            "app_path": "/Applications/WorkBuddy.app",
            "opened": True,
        }

    def environment_values(self) -> dict[str, str]:
        return self.environment()

    def stop(self) -> None:
        self.stopped += 1


class WorkBuddyProviderTests(unittest.TestCase):
    def _domain(self, runtime: StubRuntime | None = None):
        directory = tempfile.TemporaryDirectory()
        root = Path(directory.name)
        config = root / "config.yaml"
        config.write_text("providers: {}\nmodel_list: []\n", encoding="utf-8")
        domain = ProvidersModelsDomain(
            config,
            runtime_settings_path=root / "runtime-settings.env",
            auth_manager=ProviderAuthManager(root),
            workbuddy=runtime if runtime is not None else StubRuntime(),
        )
        return directory, domain, config

    def test_service_provider_add_imports_the_live_catalog(self) -> None:
        runtime = StubRuntime()
        directory, domain, config = self._domain(runtime)
        with directory:
            summary = domain.dispatch(
                "service_provider.add", {"kind": "workbuddy_login"}
            )["operation_summary"]
            self.assertEqual(summary["auth_kind"], "workbuddy_login")
            self.assertEqual(summary["auth_status"], "signed_in")
            self.assertEqual([("models", "workbuddy"), ("provider_status", "workbuddy")], runtime.calls)

            provider = domain.snapshot()["providers"][0]
            self.assertEqual(provider["name"], "WorkBuddy")
            self.assertEqual(provider["auth_status"], "signed_in")
            self.assertEqual(provider["api_base"], workbuddy.api_base_reference("workbuddy"))
            self.assertEqual(
                [model["model_name"] for model in provider["models"]],
                ["glm-5.3", "hy3"],
            )
            first = provider["models"][0]
            self.assertEqual(first["litellm_model"], "openai/glm-5.3")
            self.assertEqual(first["upstream_url_surface"], "openai/chat")
            self.assertEqual(first["upstream_protocol_mode"], "fixed")
            self.assertEqual(first["api_key_name"], workbuddy.API_KEY_NAME)
            self.assertEqual(provider["key_states"][0]["name"], workbuddy.API_KEY_NAME)
            self.assertTrue(provider["key_states"][0]["configured"])

            self.assertTrue(domain.validate()["valid"])
            domain.apply()
            document = config.read_text(encoding="utf-8")
            # Only environment references reach the file: the worker port and
            # its bearer stay inside the Core process.
            self.assertIn("os.environ/YOUNG_ROUTER_WORKBUDDY_BASE", document)
            self.assertIn("os.environ/YOUNG_ROUTER_WORKBUDDY_KEY", document)
            self.assertNotIn("127.0.0.1", document)
            self.assertNotIn("local-token", document)
            self.assertIn("model: openai/glm-5.3", document)

    def test_a_route_reports_the_window_the_international_catalog_accepts(self) -> None:
        """The 国际版 window is the accepted one, not the default it asks for.

        The international catalog states a 300,000 default beside a 1,000,000
        ``maxInputTokens`` and a ``supportedContextWindows`` that tops out at
        the same 1,000,000, and a measured 1,048,301-token request is answered
        by that endpoint.  Reporting the default made a route look full at a
        third of what it accepts, so the largest number the entry states is the
        one the row shows.
        """

        runtime = StubRuntime()
        runtime.catalog = INTERNATIONAL_CATALOG
        directory, domain, _config = self._domain(runtime)
        with directory:
            provider = domain.dispatch(
                "service_provider.add", {"kind": "workbuddy_global_login"}
            )["providers"][0]
            self.assertEqual(
                1_000_000,
                provider["models"][0]["upstream_context_window"],
            )

    def test_a_catalog_that_states_only_a_default_still_reports_it(self) -> None:
        """An entry with no larger stated number keeps reporting what it does state."""

        runtime = StubRuntime()
        runtime.catalog = [
            {
                "id": "hy3",
                "name": "Hy3",
                "contextWindow": 192_000,
                "defaultContextWindow": 192_000,
                "maxTokens": 64_000,
                "supportsImages": True,
                "billing": {"credits": "x0.00 credits", "free": True},
            }
        ]
        directory, domain, _config = self._domain(runtime)
        with directory:
            provider = domain.dispatch(
                "service_provider.add", {"kind": "workbuddy_global_login"}
            )["providers"][0]
            self.assertEqual(
                192_000,
                provider["models"][0]["upstream_context_window"],
            )

    def test_an_empty_model_list_creates_an_entry_without_models(self) -> None:
        """An empty list is a statement, and stays one.

        The wizard's model step now names the entries it picked; a caller that
        states an empty list still gets the service entry with no routes, so
        the editor can link the account and read its catalog afterwards.
        """

        directory, domain, _config = self._domain()
        with directory:
            summary = domain.dispatch(
                "service_provider.add",
                {"kind": "workbuddy_login", "name": "WorkBuddy", "models": []},
            )["operation_summary"]
            self.assertEqual(summary["auth_kind"], "workbuddy_login")
            provider = domain.snapshot()["providers"][0]
            self.assertEqual(provider["models"], [])
            self.assertEqual(provider["api_base"], workbuddy.api_base_reference("workbuddy"))
            self.assertTrue(provider["key_states"][0]["configured"])
            self.assertTrue(domain.validate()["valid"])

            # Linking the account later adds the live roster to that entry.
            added = domain.dispatch(
                "model.add_many",
                {
                    "provider_id": provider["id"],
                    "models": [
                        {"name": "glm-5.3", "upstream_model": "glm-5.3", "enabled": True, "order": 1},
                        {"name": "hy3", "upstream_model": "hy3", "enabled": True, "order": 2},
                    ],
                },
            )["providers"][0]
            self.assertEqual([model["model_name"] for model in added["models"]], ["glm-5.3", "hy3"])
            self.assertTrue(all(model["upstream_protocol_mode"] == "fixed" for model in added["models"]))

    def test_a_wizard_pick_imports_the_entries_the_step_listed(self) -> None:
        """The model step's picks become the entry's routes in one create.

        A WorkBuddy catalog names its rows by id, so a pick is that id; the
        adapter is what says which entry it is, and the create files each row
        from the catalog rather than from a listing this caller rebuilt.
        """

        directory, domain, _config = self._domain()
        with directory:
            provider = domain.dispatch(
                "service_provider.add",
                {"kind": "workbuddy_login", "name": "WorkBuddy", "models": ["hy3"]},
            )["providers"][0]
            self.assertEqual(
                [(model["name"], model["upstream_model"]) for model in provider["models"]],
                [("hy3", "hy3")],
            )
            self.assertEqual(provider["models"][0]["api_key_name"], workbuddy.API_KEY_NAME)
            self.assertTrue(domain.validate()["valid"])

    def test_a_route_the_user_re_protocolled_survives_the_next_model_add(self) -> None:
        """Growing the roster never rewrites a route's own protocol choice.

        The pane offers 协议方式 and the backup protocol on *every* route, so the
        user can move one off the account's default.  Adding a model runs over
        the provider's whole model list, and a wholesale assignment there
        silently re-pinned every route each time the roster grew — the one
        field the user had just edited reverted, and which surface a route
        speaks is what decides whether a client is bridged or refused.
        """

        directory, domain, _config = self._domain()
        with directory:
            provider = domain.dispatch("service_provider.add", {"kind": "workbuddy_login"})["providers"][0]
            provider_id = provider["id"]
            model_id = provider["models"][0]["id"]
            self.assertEqual(provider["models"][0]["upstream_protocol_mode"], "fixed")

            domain.dispatch(
                "model.patch",
                {
                    "provider_id": provider_id,
                    "model_id": model_id,
                    "changes": {"upstream_protocol_mode": "fallback"},
                },
            )
            self.assertEqual(
                domain.snapshot()["providers"][0]["models"][0]["upstream_protocol_mode"],
                "fallback",
            )

            domain.dispatch(
                "model.add",
                {"provider_id": provider_id, "model": {"name": "extra", "upstream_model": "extra"}},
            )
            models = domain.snapshot()["providers"][0]["models"]
            self.assertEqual(
                [model["upstream_protocol_mode"] for model in models],
                ["fallback", "fixed", "fixed"],
            )
            # The account's own surface is still what every route starts on.
            self.assertTrue(all(model["upstream_url_surface"] == "openai/chat" for model in models))

    def test_a_workbuddy_route_can_follow_the_rate_its_own_catalog_states(self) -> None:
        """跟随倍率 is not reserved for relay keys.

        The desktop catalog already states what each model bills at
        (``x0.79``), which is the same relation a station's group multiplier
        is: the route's order follows a number this app does not decide.  The
        account publishes it on a catalog read, so the order materializes from
        that number instead of waiting for a station read — and the write has
        to survive the round trip through the config file, since `order` is what
        the router actually sorts by.
        """

        directory, domain, config = self._domain()
        with directory:
            provider = domain.dispatch("service_provider.add", {"kind": "workbuddy_login"})["providers"][0]
            provider_id = provider["id"]
            # The catalog read is where the account states its rates.
            domain.dispatch("workbuddy_models", {"provider": "workbuddy"})
            self.assertEqual(domain._published_rates, {"workbuddy": {"glm-5.3": 0.79, "hy3": 0.0}})

            model_id = provider["models"][0]["id"]
            domain.dispatch(
                "model.patch",
                {"provider_id": provider_id, "model_id": model_id, "changes": {"order_mode": "relay_multiplier"}},
            )
            followed = domain.snapshot()["providers"][0]["models"][0]
            self.assertEqual(followed["order_mode"], "relay_multiplier")
            self.assertEqual(followed["effective_order"], 0.79)
            self.assertEqual(followed["order"], 0.79)
            self.assertTrue(domain.validate()["valid"])

            self.assertTrue(domain.apply()["applied"])
            document = config.read_text(encoding="utf-8")
            self.assertIn("x-young-router-order-mode: relay_multiplier", document)
            self.assertIn("order: 0.79", document)

            # The mode and the number it resolved to both come back.
            domain.reload()
            reloaded = domain.snapshot()["providers"][0]["models"][0]
            self.assertEqual(reloaded["order_mode"], "relay_multiplier")
            self.assertEqual(reloaded["effective_order"], 0.79)

    def test_a_catalog_that_states_credit_multiplier_is_read_the_same_way(self) -> None:
        """The staged library states a rate as ``creditMultiplier``, not ``billing``.

        ``dsh-connect-workbuddy`` parses the upstream's ``credits`` string in
        its own ``parseUpstreamModel`` and publishes the number as
        ``WorkBuddyUpstreamModel.creditMultiplier``; no ``billing`` document
        exists on a parsed entry.  Reading only ``billing`` left every route's
        rate unknown, which is why the pane drew no 倍率 column and 跟随倍率 --
        which asks whether a rate is known -- was never offered.  Both shapes
        answer here, because a staged release and this adapter can each be one
        build behind the other.
        """

        runtime = StubRuntime()
        runtime.catalog = [
            # The entry a staged library answers with ...
            {
                "id": "glm-5.3",
                "name": "GLM-5.3",
                "contextWindow": 1_000_000,
                "maxTokens": 64_000,
                "supportsImages": True,
                "creditMultiplier": 0.79,
            },
            # ... and the raw document an older worker forwarded instead.
            {
                "id": "hy3",
                "name": "Hy3",
                "contextWindow": 192_000,
                "maxTokens": 64_000,
                "supportsImages": True,
                "billing": {"credits": "x0.42 credits"},
            },
        ]
        directory, domain, config = self._domain(runtime)
        with directory:
            provider = domain.dispatch("service_provider.add", {"kind": "workbuddy_login"})["providers"][0]
            provider_id = provider["id"]
            domain.dispatch("workbuddy_models", {"provider": "workbuddy"})
            self.assertEqual(
                domain._published_rates,
                {"workbuddy": {"glm-5.3": 0.79, "hy3": 0.42}},
            )

            # The route stated in the older spelling has to reach an order the
            # same way, or a worker one build behind publishes rates nothing can
            # follow.
            legacy = next(model for model in provider["models"] if model["upstream_model"] == "hy3")
            domain.dispatch(
                "model.patch",
                {"provider_id": provider_id, "model_id": legacy["id"], "changes": {"order_mode": "relay_multiplier"}},
            )
            followed = next(
                model for model in domain.snapshot()["providers"][0]["models"] if model["id"] == legacy["id"]
            )
            self.assertEqual(followed["effective_order"], 0.42)
            self.assertTrue(domain.validate()["valid"])
            self.assertTrue(domain.apply()["applied"])
            self.assertIn("order: 0.42", config.read_text(encoding="utf-8"))

    def test_a_route_that_cannot_follow_a_rate_never_refuses_the_next_edit(self) -> None:
        """A dead-end draft is refused at its own edit, not at every later one.

        The reported failure: a route switched to 跟随倍率 whose account had not
        published that model's rate was staged anyway, with no effective order.
        Nothing can write that row — the dumper refuses a route with no order —
        and validation reads every route of the provider, so the *next* ＋ the
        user pressed failed with 更改未生效 while the earlier row sat there
        marked, and every retry failed the same way.  The edit that asks for the
        rate is where the answer belongs: a rate the account states is learned
        then, and one it does not state refuses that edit alone, leaving a draft
        the next edit can still write.
        """

        directory, domain, config = self._domain()
        with directory:
            provider = domain.dispatch("service_provider.add", {"kind": "workbuddy_login"})["providers"][0]
            provider_id = provider["id"]
            # An upstream this account's catalog does not list: no read can
            # state a rate for it, so nothing can finish the row.
            added = domain.dispatch(
                "model.add",
                {
                    "provider_id": provider_id,
                    "model": {"name": "unlisted", "upstream_model": "not-in-the-catalog", "enabled": True, "order": 0},
                },
            )["providers"][0]["models"][-1]
            self.assertEqual(domain._published_rates, {})

            with self.assertRaisesRegex(DomainError, "not published"):
                domain.dispatch(
                    "model.patch",
                    {
                        "provider_id": provider_id,
                        "model_id": added["id"],
                        "changes": {"order_mode": "relay_multiplier"},
                    },
                )
            # The refused edit left no half-following row behind.
            row = next(
                model
                for model in domain.snapshot()["providers"][0]["models"]
                if model["id"] == added["id"]
            )
            self.assertEqual("manual", row["order_mode"])
            self.assertTrue(domain.validate()["valid"])

            # The next edit — the one the user reports as 更改未生效 — applies.
            domain.dispatch(
                "model.add",
                {
                    "provider_id": provider_id,
                    "model": {"name": "another-model", "upstream_model": "another-model", "enabled": True, "order": 0},
                },
            )
            self.assertTrue(domain.validate()["valid"])
            self.assertTrue(domain.apply()["applied"])
            self.assertIn("another-model", config.read_text(encoding="utf-8"))

    def test_the_rate_an_account_states_is_learned_by_the_edit_that_needs_it(self) -> None:
        """跟随倍率 on a route whose row has no number yet completes the row.

        The row a ＋ creates carries no effective order, and the account's own
        catalog is the only place its rate can come from: nothing in an Apply
        asks for one.  The switch therefore has to learn it where the user asks,
        or the edit is accepted and the write can never succeed.
        """

        directory, domain, config = self._domain()
        with directory:
            provider = domain.dispatch("service_provider.add", {"kind": "workbuddy_login"})["providers"][0]
            provider_id = provider["id"]
            added = domain.dispatch(
                "model.add",
                {
                    "provider_id": provider_id,
                    "model": {"name": "fresh-row", "upstream_model": "glm-5.3", "enabled": True, "order": 0},
                },
            )["providers"][0]["models"][-1]
            self.assertEqual("manual", added["order_mode"])

            followed = domain.dispatch(
                "model.patch",
                {
                    "provider_id": provider_id,
                    "model_id": added["id"],
                    "changes": {"order_mode": "relay_multiplier"},
                },
            )["providers"][0]["models"][-1]
            self.assertEqual("relay_multiplier", followed["order_mode"])
            self.assertEqual(0.79, followed["effective_order"])
            self.assertEqual(0.79, followed["order"])
            self.assertTrue(domain.validate()["valid"])
            self.assertTrue(domain.apply()["applied"])
            self.assertIn("order: 0.79", config.read_text(encoding="utf-8"))

    def test_a_model_that_states_no_rate_is_not_a_free_model(self) -> None:
        """``None`` and ``0`` stay apart: an unpublished rate is not a price of zero."""

        self.assertIsNone(workbuddy.model_rate({"id": "auto"}))
        self.assertIsNone(workbuddy.model_rate({"id": "auto", "creditMultiplier": None}))
        self.assertIsNone(workbuddy.model_rate({"id": "auto", "billing": {"badges": ["限时"]}}))
        self.assertEqual(workbuddy.model_rate({"id": "hy3", "creditMultiplier": 0}), 0.0)
        self.assertEqual(workbuddy.model_rate({"id": "hy3", "billing": {"credits": "x0.00 credits", "free": True}}), 0.0)

    def test_the_worker_forwards_the_field_the_library_publishes(self) -> None:
        """The worker must forward ``creditMultiplier``; the library has no ``billing``.

        The seam is a plain object hand-off, so a field name the library never
        produces fails silently: the worker answered every entry with
        ``billing: undefined``, which serializes away, and the pane then had
        nothing to draw.  This pins the published name against the staged
        library's own declarations.
        """

        worker = (ROOT / "young_router" / "adapters" / "workbuddy_worker.mjs").read_text(
            encoding="utf-8"
        )
        self.assertIn("creditMultiplier: model.creditMultiplier,", worker)
        self.assertNotIn("billing: model.billing,", worker)
        # The library's published shape is what the assertion above is about, so
        # a staged release that renames the field again is caught here rather
        # than by a pane that silently draws nothing.
        staged = (
            ROOT
            / "rn/.staging-cache/connect-workbuddy/lib/index.d.ts"
        )
        if not staged.exists():
            self.skipTest("staged library absent")
        declarations = staged.read_text(encoding="utf-8")
        self.assertIn("creditMultiplier?: number;", declarations)

    def test_following_the_rate_learns_it_before_the_pane_ever_shows_it(self) -> None:
        """The rate arrives when it is asked for, not only when a pane read it.

        A route can be told to follow its rate before any catalog read happened
        — a link created straight from the provider editor, or a session that
        never opened the model list.  The edit is the moment the number is
        needed, so it is learned there; otherwise the mode was accepted and the
        write then failed with a null the dumper could not order by.
        """

        directory, domain, config = self._domain()
        with directory:
            provider = domain.dispatch("service_provider.add", {"kind": "workbuddy_login"})["providers"][0]
            self.assertEqual(domain._published_rates, {})
            domain.dispatch(
                "model.patch",
                {
                    "provider_id": provider["id"],
                    "model_id": provider["models"][0]["id"],
                    "changes": {"order_mode": "relay_multiplier"},
                },
            )
            followed = domain.snapshot()["providers"][0]["models"][0]
            self.assertEqual(followed["effective_order"], 0.79)
            self.assertTrue(domain.validate()["valid"])
            self.assertTrue(domain.apply()["applied"])
            self.assertIn("order: 0.79", config.read_text(encoding="utf-8"))

    def test_a_plain_key_route_cannot_follow_a_rate_nobody_states(self) -> None:
        """Following a rate needs an authority that states one.

        A plain key authenticates any surface but states no rate, so a route on
        one cannot follow a number that does not exist.  The refusal keeps its
        own message instead of silently writing a hand-typed order.
        """

        directory, domain, _config = self._domain()
        with directory:
            provider = domain.dispatch(
                "provider.add",
                {
                    "provider": {
                        "name": "Custom",
                        "api_base": "https://api.example.test/v1",
                        "models": [{"name": "m1", "upstream_model": "m1", "enabled": True}],
                    }
                },
            )["providers"][0]
            with self.assertRaisesRegex(DomainError, "publishes one"):
                domain.dispatch(
                    "model.patch",
                    {
                        "provider_id": provider["id"],
                        "model_id": provider["models"][0]["id"],
                        "changes": {"order_mode": "relay_multiplier"},
                    },
                )

    def test_service_provider_add_refuses_a_signed_out_desktop_app(self) -> None:
        directory, domain, _config = self._domain(StubRuntime(state="signed-out"))
        with directory:
            with self.assertRaisesRegex(DomainError, "WorkBuddy"):
                domain.dispatch("service_provider.add", {"kind": "workbuddy_login"})

    def test_provider_status_reports_an_unstaged_integration_as_unsupported(self) -> None:
        directory, domain, _config = self._domain(StubRuntime(available=False))
        with directory:
            with mock.patch.object(workbuddy, "available", return_value=False):
                provider = domain.dispatch(
                    "service_provider.add",
                    {"kind": "workbuddy_login", "models": []},
                )["providers"][0]
                self.assertEqual(provider["auth_status"], "unsupported")

    def test_workbuddy_status_and_models_answer_the_wizard(self) -> None:
        runtime = StubRuntime()
        directory, domain, _config = self._domain(runtime)
        with directory:
            status = domain.dispatch("workbuddy_status", {"refresh": True})["operation_summary"]
            self.assertEqual(status["operation"], "workbuddy_status")
            self.assertTrue(status["available"])
            self.assertEqual(status["providers"]["workbuddy"]["nickname"], "Example User")
            self.assertIn(("status", "refresh"), runtime.calls)

            models = domain.dispatch(
                "workbuddy_models", {"provider": "workbuddy"}
            )["operation_summary"]
            self.assertEqual(models["operation"], "workbuddy_models")
            self.assertEqual(models["provider"], "workbuddy")
            self.assertTrue(models["available"])
            self.assertEqual([entry["id"] for entry in models["models"]], ["glm-5.3", "hy3"])

            ai = domain.dispatch(
                "workbuddy_models", {"provider": "workbuddy-global"}
            )["operation_summary"]
            self.assertEqual(ai["provider"], "workbuddy-global")
            self.assertIn(("models", "workbuddy-global"), runtime.calls)

    def test_workbuddy_models_reject_an_unknown_provider(self) -> None:
        directory, domain, _config = self._domain()
        with directory:
            with self.assertRaises(DomainError):
                domain.dispatch("workbuddy_models", {"provider": "codebuddy"})

    def test_selected_models_are_the_only_ones_added(self) -> None:
        directory, domain, _config = self._domain()
        with directory:
            domain.dispatch(
                "service_provider.add",
                {
                    "kind": "workbuddy_global_login",
                    "name": "WorkBuddy Global",
                    "models": [{"name": "hy3", "upstream_model": "hy3", "enabled": True, "order": 1}],
                },
            )
            provider = domain.snapshot()["providers"][0]
            self.assertEqual(provider["auth_kind"], "workbuddy_global_login")
            self.assertEqual([model["model_name"] for model in provider["models"]], ["hy3"])
            self.assertEqual(provider["api_base"], workbuddy.api_base_reference("workbuddy-global"))

    def test_models_added_later_inherit_the_account_route(self) -> None:
        directory, domain, _config = self._domain()
        with directory:
            dispatch = domain.dispatch(
                "service_provider.add",
                {
                    "kind": "workbuddy_login",
                    "models": [{"name": "hy3", "upstream_model": "hy3", "enabled": True, "order": 1}],
                },
            )
            provider_id = dispatch["providers"][0]["id"]
            next_state = domain.dispatch(
                "model.add_many",
                {"provider_id": provider_id, "models": [{"name": "glm-5.3", "upstream_model": "glm-5.3"}]},
            )
            added = next_state["providers"][0]["models"][-1]
            self.assertEqual(added["model_name"], "glm-5.3")
            self.assertEqual(added["upstream_url_surface"], "openai/chat")
            self.assertEqual(added["upstream_protocol_mode"], "fixed")
            self.assertEqual(added["api_key_name"], workbuddy.API_KEY_NAME)

    def test_workbuddy_providers_are_managed_through_the_service_surface(self) -> None:
        directory, domain, _config = self._domain()
        with directory:
            dispatch = domain.dispatch("service_provider.add", {"kind": "workbuddy_login"})
            provider_id = dispatch["providers"][0]["id"]
            with self.assertRaisesRegex(DomainError, "Service Provider Management"):
                domain.dispatch("provider.patch", {"provider_id": provider_id, "changes": {"name": "Other"}})
            renamed = domain.dispatch(
                "service_provider.patch",
                {"provider_id": provider_id, "provider": {"name": "WorkBuddy CN"}},
            )
            self.assertEqual(renamed["providers"][0]["name"], "WorkBuddy CN")

    def test_a_workbuddy_provider_key_and_endpoint_are_not_editable(self) -> None:
        directory, domain, _config = self._domain()
        with directory:
            dispatch = domain.dispatch("service_provider.add", {"kind": "workbuddy_login"})
            provider_id = dispatch["providers"][0]["id"]
            with self.assertRaises(DomainError):
                domain.dispatch(
                    "service_provider.patch",
                    {"provider_id": provider_id, "provider": {"api_base": "https://elsewhere.test/v1"}},
                )

    def test_a_workbuddy_providers_type_is_not_switchable(self) -> None:
        """The type is what the provider is, not a field it adopts.

        Both workbuddy kinds address *different* loopback workers with different
        key slots, so a switch between them is a different provider, not a
        rename — and the pane states the type read-only.  The patch is refused,
        and the address, the key slot, and every route stay where they were.
        """

        directory, domain, _config = self._domain()
        with directory:
            added = domain.dispatch("service_provider.add", {"kind": "workbuddy_login"})
            provider_id = added["providers"][0]["id"]
            before = {
                key: added["providers"][0][key]
                for key in ("api_base", "api_key_names", "auth_kind")
            }
            with self.assertRaisesRegex(DomainError, "type is fixed"):
                domain.dispatch(
                    "service_provider.patch",
                    {"provider_id": provider_id, "provider": {"auth_kind": "workbuddy_global_login"}},
                )
            provider = domain.snapshot()["providers"][0]
            self.assertEqual(provider["auth_kind"], "workbuddy_login")
            self.assertEqual(provider["api_base"], before["api_base"])
            self.assertEqual(provider["api_key_names"], before["api_key_names"])
            self.assertEqual(
                provider["extra"]["x-young-router-provider-auth"]["kind"], "workbuddy_login"
            )
            self.assertTrue(provider["models"])
            self.assertEqual(provider["models"][0]["upstream_url_surface"], "openai/chat")

    def test_a_read_that_learns_the_account_advances_only_the_projection(self) -> None:
        """A read is not a settings edit, but it can move a row a window draws.

        Every window keys its debounced Apply on Core's shared revision, so a
        read that bumped the *settings* floor made the next Apply reconcile
        against a change the user never made -- the pane reported its own commit
        back as "settings changed outside this window".  A WorkBuddy entry reads
        the account and the catalog on every visit, which is exactly the
        sequence that produced that message.

        The two facts are separate: a read that learns the account after the
        worker was unavailable during creation advances the *projection*
        revision, because the row it answers is memoized on that number -- the
        pane's 获取模型 depends on it, and a cached projection that omits the
        read keeps the button hidden forever.  A poll that re-answers the same
        account is not news, and no read claims a settings change.
        """

        runtime = StubRuntime(available=False)
        directory, domain, config = self._domain(runtime)
        with directory:
            core = CoreStore(
                metadata_path=Path(directory.name) / ".litellm-runtime" / "core-state.json",
                domains=[domain],
            )
            core.dispatch(
                {"domain": "providers_models", "type": "service_provider.add", "payload": {"kind": "workbuddy_login", "name": "wb", "models": []}},
                expected_revision=core.revision,
            )
            revision = core.revision
            settings_floor = core._settings_advanced_at
            self.assertEqual({}, domain.snapshot()["providers"][0]["auth_observed"])
            runtime.available = True
            first = core.dispatch(
                {"domain": "providers_models", "type": "workbuddy_status", "payload": {"refresh": True}},
                expected_revision=revision,
            )
            self.assertGreater(first["revision"], revision)
            self.assertEqual("workbuddy_status", first["action_summary"]["operation"])
            # It advanced the projection only: no settings change to reconcile.
            self.assertEqual(core._settings_advanced_at, settings_floor)
            seen = first["revision"]
            # The re-read a cold worker triggers answers the same account, and
            # a poll that re-answers it must not repaint every window.
            again = core.dispatch(
                {"domain": "providers_models", "type": "workbuddy_status", "payload": {"refresh": True}},
                expected_revision=seen,
            )
            self.assertEqual(seen, again["revision"])
            # The other two live reads answer the same way.
            for action, payload in (
                ("workbuddy_models", {"provider": "workbuddy"}),
                ("workbuddy_login", {"provider": "workbuddy"}),
            ):
                result = core.dispatch(
                    {"domain": "providers_models", "type": action, "payload": payload},
                    expected_revision=seen,
                )
                self.assertEqual(seen, result["revision"], action)
            # A real edit is still a settings change, and a repeated no-op is
            # not.  The edit names the revision taken *before* the reads: a
            # projection advance must not make it a conflict.
            provider_id = domain.snapshot()["providers"][0]["editor_id"]
            edited = core.dispatch(
                {"domain": "providers_models", "type": "service_provider.patch", "payload": {"provider_id": provider_id, "provider": {"enabled": False}}},
                expected_revision=revision,
            )
            self.assertGreater(edited["revision"], seen)
            again = core.dispatch(
                {"domain": "providers_models", "type": "service_provider.patch", "payload": {"provider_id": provider_id, "provider": {"enabled": False}}},
                expected_revision=edited["revision"],
            )
            self.assertEqual(edited["revision"], again["revision"])

    def test_a_service_account_read_answers_the_window_then_reads_for_real(self) -> None:
        """Entering a WorkBuddy provider repeatedly must not re-read the account.

        Every entry into the pane reads the desktop-app account and its credit,
        and each read can start a worker and ask upstream, so 运行时 publishes
        one window that answers a later entry -- the same contract the relay
        account pane has.  ``refresh`` is the section's own 刷新 button and
        always reads for real, and a window of 0 re-reads on every entry.
        """

        runtime = StubRuntime()
        directory, domain, _config = self._domain(runtime)
        with directory:
            reads = lambda: [call for call in runtime.calls if call[0] == "status"]
            domain.dispatch("workbuddy_status", {"refresh": True})
            self.assertEqual(1, len(reads()))
            # An implicit entry inside the window is answered, not re-read.
            summary = domain.dispatch("workbuddy_status", {"refresh": False})["operation_summary"]
            self.assertEqual(1, len(reads()))
            self.assertIs(True, summary["remembered"])
            self.assertEqual("Example User", summary["providers"]["workbuddy"]["nickname"])
            # 刷新 always reaches the worker.
            domain.dispatch("workbuddy_status", {"refresh": True})
            self.assertEqual(2, len(reads()))
            # A window of 0 means a read on every entry.
            settings = Path(directory.name) / "runtime-settings.env"
            settings.write_text("YOUNG_ROUTER_SERVICE_ACCOUNT_RECHECK_SECONDS=0\n", encoding="utf-8")
            domain.dispatch("workbuddy_status", {"refresh": False})
            self.assertEqual(3, len(reads()))

    def test_the_projection_publishes_the_window_and_the_observation_age(self) -> None:
        """The pane applies Core's own window instead of deciding by itself."""

        runtime = StubRuntime()
        directory, domain, _config = self._domain(runtime)
        with directory:
            self.assertEqual(60.0, domain.snapshot()["service_account_recheck_seconds"])
            domain.dispatch("service_provider.add", {"kind": "workbuddy_login", "models": []})
            provider = domain.snapshot()["providers"][0]
            self.assertIsInstance(provider["auth_observed_seconds_ago"], float)
            self.assertLess(provider["auth_observed_seconds_ago"], 5.0)
            # A provider that was never read states no age, so the pane cannot
            # mistake "nothing observed" for "observed just now".
            domain._managed_accounts_observed.clear()
            self.assertIsNone(domain.snapshot()["providers"][0]["auth_observed_seconds_ago"])

    def test_a_snapshot_never_calls_the_live_worker(self) -> None:
        """A projection must not pay for a WorkBuddy account read.

        ``CoreStore.snapshot()`` holds the store lock for its whole call, and
        the provider table is projected on it, so a cold worker (a 45 s start,
        a desktop credential read, an upstream catalog and credit fetch) froze
        every window in the app — and a write could not even reach Core to say
        so.  A snapshot therefore reports the last state a live read observed.
        """

        runtime = StubRuntime()
        directory, domain, _config = self._domain(runtime)
        with directory:
            domain.dispatch("service_provider.add", {"kind": "workbuddy_login", "models": []})
            # The create is the one place that legitimately asks the worker.
            self.assertEqual([("provider_status", "workbuddy")], runtime.calls)
            before = len(runtime.calls)
            for _ in range(3):
                provider = domain.snapshot()["providers"][0]
                self.assertEqual(provider["auth_status"], "signed_in")
                self.assertEqual(provider["auth_observed"]["nickname"], "Example User")
            self.assertEqual(len(runtime.calls), before)

    def test_a_service_snapshot_summary_preserves_slash_bearing_upstream_ids(self) -> None:
        """Compact summaries use the same transport-prefix rule as detail rows."""

        model = {
            "deployment_id": "slash-route",
            "model_name": "slash-route",
            "litellm_model": "openrouter/free",
        }
        summary = CoreStore._providers_summary(
            {"providers_models": {"providers": [{"name": "relay", "models": [model]}]}}
        )
        self.assertEqual(
            "openrouter/free",
            summary["providers"][0]["models"][0]["upstream_model"],
        )

    def test_a_service_snapshot_summary_carries_the_account_it_observed(self) -> None:
        """The summary a window reads states the account Core last observed.

        The provider table in ``CoreStore.snapshot()`` is the *summary*
        projection, not the domain's detail record, and every field a client
        acts on has to survive it.  ``auth_observed`` did not: the pane's
        account row could only state what its own live read landed, so a read it
        gave up on rendered as "the desktop app is not signed in" while the
        worker was answering ``signed-in`` -- the shape reported on lv for a
        seeded account whose sign-in is a file rather than an app that machine
        can open.  A provider nothing has read states no observation at
        all, so the row cannot mistake "never read" for a signed-in account.
        """

        runtime = StubRuntime()
        directory, domain, _config = self._domain(runtime)
        with directory:
            core = CoreStore(
                metadata_path=Path(directory.name) / ".litellm-runtime" / "core-state.json",
                domains=[domain],
            )
            core.dispatch(
                {
                    "domain": "providers_models",
                    "type": "service_provider.add",
                    "payload": {"kind": "workbuddy_login", "name": "wb", "models": []},
                },
                expected_revision=core.revision,
            )
            row = core.snapshot()["providers_models"]["providers"][0]
            self.assertEqual(row["auth_observed"]["nickname"], "Example User")
            self.assertEqual(row["auth_observed"]["state"], "signed-in")
            self.assertIsInstance(row["auth_observed_seconds_ago"], float)
            self.assertLess(row["auth_observed_seconds_ago"], 5.0)
            # A cleared observation is omitted, never published as an empty
            # record that a caller could read as "read, signed out".
            domain._managed_accounts_observed.clear()
            cleared = CoreStore._providers_summary({"providers_models": domain.snapshot()})
            self.assertNotIn("auth_observed", cleared["providers"][0])
            self.assertNotIn("auth_observed_seconds_ago", cleared["providers"][0])

    def test_a_wizard_created_entry_takes_its_state_from_the_create(self) -> None:
        """Nothing has observed the account yet, so nothing may guess it."""

        directory, domain, _config = self._domain()
        with directory:
            summary = domain.dispatch(
                "service_provider.add",
                {"kind": "workbuddy_login", "name": "WorkBuddy", "models": []},
            )["operation_summary"]
            self.assertEqual(summary["auth_status"], "signed_in")
            self.assertEqual(domain.snapshot()["providers"][0]["auth_status"], "signed_in")

    def test_a_snapshot_states_nothing_it_has_not_observed(self) -> None:
        """A signed-out projection is not a stale success."""

        runtime = StubRuntime()
        directory, domain, _config = self._domain(runtime)
        with directory:
            domain.dispatch("service_provider.add", {"kind": "workbuddy_login", "models": []})
            self.assertEqual(domain.snapshot()["providers"][0]["auth_status"], "signed_in")
            runtime.state = "signed-out"
            domain.dispatch("workbuddy_status", {"refresh": True})
            provider = domain.snapshot()["providers"][0]
            self.assertEqual(provider["auth_status"], "signed_out")

    def test_a_read_that_never_observed_the_worker_stays_unstated(self) -> None:
        """With no live read, Core says nothing rather than guessing."""

        class Unreachable(StubRuntime):
            def provider_status(self, provider: str) -> dict[str, object]:
                raise workbuddy.WorkBuddyUnavailable("the worker did not answer")

            def status(self, *, refresh: bool = False) -> dict[str, object]:
                raise workbuddy.WorkBuddyUnavailable("the worker did not answer")

        directory, domain, _config = self._domain(Unreachable())
        with directory:
            domain.dispatch("service_provider.add", {"kind": "workbuddy_login", "models": []})
            # A replacement Core, a rollback, or a worker that has never been
            # reached: nothing has observed the account, so the projection says
            # so rather than inventing a success or reaching for the worker.
            domain._managed_accounts_observed.clear()
            safe = domain.snapshot()["providers"][0]
            # An answer nobody observed is never reported as a success, and it
            # never reaches for the worker to invent one.
            self.assertNotEqual(safe["auth_status"], "signed_in")
            self.assertIs(safe["auth_configured"], False)
            self.assertEqual(safe["auth_observed"], {})
            self.assertIn(safe["auth_status"], {"signed_out", "unsupported"})

    def test_a_read_that_answers_the_account_republishes_the_row_it_changed(self) -> None:
        """获取模型 is offered by the row a read just signed in, not by a later edit.

        A WorkBuddy read stages no draft, so whether it moved a row a
        window draws is answered by ``take_auth_observation_change`` rather than
        by the document.  That answer covered only OpenAI's accounts, so the
        projection memoized on the shared revision kept reporting 未登录 (and no
        ``auth_observed``) however many times the pane's own read answered
        已登录.  The pane painted the account and its credit from the read's own
        reply while 获取模型 stayed hidden -- it only returned after an unrelated
        edit moved the revision.  Measured on the 供应商与模型 pane as a signed-in
        ``wb`` entry showing its credits and no fetch button.
        """

        runtime = StubRuntime()
        directory, domain, config = self._domain(runtime)
        with directory:
            domain.dispatch("service_provider.add", {"kind": "workbuddy_login", "name": "wb", "models": []})
            domain.apply()
            # A replacement Core on the same document: this process has observed
            # nothing yet, which is the state the pane opens on.
            root = Path(directory.name)
            fresh = ProvidersModelsDomain(
                config,
                runtime_settings_path=root / "runtime-settings.env",
                auth_manager=ProviderAuthManager(root),
                workbuddy=runtime,
            )
            core = CoreStore(metadata_path=root / ".litellm-runtime" / "core-state.json", domains=[fresh])
            opening = core.snapshot()
            self.assertNotEqual(opening["domains"]["providers_models"]["providers"][0]["auth_status"], "signed_in")
            base = core.revision
            answer = core.dispatch(
                {"domain": "providers_models", "type": "workbuddy_status", "payload": {"refresh": True}},
                expected_revision=base,
            )
            # The read moved the row a window draws, so it published a revision;
            # without it every snapshot went on answering the cached projection.
            self.assertGreater(answer["revision"], base)
            row = core.snapshot()["domains"]["providers_models"]["providers"][0]
            self.assertEqual(row["auth_status"], "signed_in")
            self.assertEqual(row["auth_observed"]["state"], "signed-in")
            self.assertEqual(core.snapshot()["providers_models"]["providers"][0]["auth_status"], "signed_in")
            # A poll that re-answers the same account is not news: the account
            # pane asks once a second, and every tick must not repaint the app.
            same = core.dispatch(
                {"domain": "providers_models", "type": "workbuddy_status", "payload": {"refresh": True}},
                expected_revision=core.revision,
            )
            self.assertEqual(same["revision"], answer["revision"])
            # A real change is.
            runtime.state = "signed-out"
            signed_out = core.dispatch(
                {"domain": "providers_models", "type": "workbuddy_status", "payload": {"refresh": True}},
                expected_revision=core.revision,
            )
            self.assertGreater(signed_out["revision"], same["revision"])
            self.assertEqual(
                core.snapshot()["domains"]["providers_models"]["providers"][0]["auth_status"],
                "signed_out",
            )

    def test_the_login_action_opens_the_desktop_app(self) -> None:
        runtime = StubRuntime()
        directory, domain, _config = self._domain(runtime)
        with directory:
            summary = domain.dispatch("workbuddy_login", {"provider": "workbuddy"})[
                "operation_summary"
            ]
            self.assertEqual(summary["app_name"], "WorkBuddy")
            self.assertIs(summary["opened"], True)
            self.assertIn(("open_desktop_app", "workbuddy"), runtime.calls)


class WorkBuddyServiceEnvironmentTests(unittest.TestCase):
    """The proxy child resolves the worker loopback from its own environment."""

    def test_the_worker_shapes_every_streamed_delta_before_a_client_sees_it(self) -> None:
        """A reasoning frame must not claim the answer started.

        The shim states every delta field it knows, so a reasoning frame also
        carries ``content: ""``; a client reads that as "the answer started" and
        closes the thinking block it just opened, which turned one thought into
        one collapsed 深度思考 row per fragment.  The worker therefore passes
        every streamed line through the shaper, which drops the empty fields and
        leaves every other frame byte-for-byte.
        """

        root = ROOT
        worker = (root / "young_router/adapters/workbuddy_worker.mjs").read_text(encoding="utf-8")
        shaper = (root / "young_router/adapters/workbuddy_stream.mjs").read_text(encoding="utf-8")
        self.assertIn("import { normalizeChatCompletionStreamLine } from './workbuddy_stream.mjs'", worker)
        self.assertIn("res.write(normalizeChatCompletionStreamLine(buffer.slice(0, newline + 1)))", worker)
        self.assertIn("if (buffer) res.write(normalizeChatCompletionStreamLine(buffer))", worker)
        self.assertNotIn("readable.pipe(res)", worker)
        for field in ("'content'", "'refusal'", "'reasoning_content'", "'tool_calls'", "'function_call'"):
            self.assertIn(field, shaper)
        # The content-free legacy function_call mirror is dropped too: LiteLLM's
        # stream-chunk builder reads any present function_call as a legacy call
        # and fails on the dict shape, so an empty mirror used to turn an
        # answered stream into an upstream route failure.
        self.assertIn("function isEmptyLegacyFunctionCall(value)", shaper)
        self.assertIn("field === 'function_call'", shaper)
        self.assertIn("return isEmptyFieldValue(name) && (args === undefined || isEmptyFieldValue(args))", shaper)
        self.assertIn("if (!trimmed.startsWith('data:')) return line", shaper)
        self.assertIn("if (!data || data === '[DONE]') return line", shaper)

    def test_only_a_configured_route_starts_the_worker(self) -> None:
        from young_router.core.operations import CoreServiceController

        root = Path(tempfile.mkdtemp())
        controller = CoreServiceController(root)
        runtime = StubRuntime()
        controller.attach_workbuddy(runtime)

        # A status read publishes nothing and starts nothing.
        self.assertEqual(controller._workbuddy_environment(autostart=False), runtime.environment())
        self.assertEqual(runtime.stopped, 0)

        # With no WorkBuddy route in the staged config, a proxy launch releases
        # the worker instead of leaving a credential-holding process behind.
        self.assertEqual(controller._workbuddy_environment(autostart=True), {})
        self.assertEqual(runtime.stopped, 1)

        controller.paths.runtime_config.parent.mkdir(parents=True, exist_ok=True)
        controller.paths.runtime_config.write_text(
            'model_list:\n  - litellm_params:\n      api_base: os.environ/YOUNG_ROUTER_WORKBUDDY_BASE\n',
            encoding="utf-8",
        )
        environment = controller._workbuddy_environment(autostart=True)
        self.assertEqual(environment["YOUNG_ROUTER_WORKBUDDY_BASE"], "http://127.0.0.1:1/workbuddy/v1")
        self.assertEqual(environment["YOUNG_ROUTER_WORKBUDDY_KEY"], "local-token")
        self.assertEqual(environment["YOUNG_ROUTER_WORKBUDDY_GLOBAL_BASE"], "http://127.0.0.1:1/workbuddy-global/v1")

    def test_a_missing_worker_never_blocks_the_proxy_environment(self) -> None:
        from young_router.core.operations import CoreServiceController

        class FailingRuntime(StubRuntime):
            def environment(self, *, autostart: bool = False) -> dict[str, str]:
                raise workbuddy.WorkBuddyUnavailable("no node")

        root = Path(tempfile.mkdtemp())
        controller = CoreServiceController(root)
        controller.attach_workbuddy(FailingRuntime())
        controller.paths.runtime_config.parent.mkdir(parents=True, exist_ok=True)
        controller.paths.runtime_config.write_text(
            "model_list:\n  - api_base: os.environ/YOUNG_ROUTER_WORKBUDDY_BASE\n", encoding="utf-8"
        )
        self.assertEqual(controller._workbuddy_environment(autostart=True), {})


class WorkBuddyBuildContractTests(unittest.TestCase):
    """The artifact build must fail when the staged catalog seam moves.

    The worker drives the third-party package's `fetchModels`, and 5.31.0
    changed its answer from a roster to `{ models, degraded }`.  The build used
    to check exported names only, so that release packaged cleanly while every
    route lost the live roster and its 倍率.  These tests drive the verifier the
    build now runs: a moved return shape is a build failure, and the package
    the build stages still passes.
    """

    @classmethod
    def setUpClass(cls) -> None:
        cls.node = shutil.which("node")
        if cls.node is None:
            raise unittest.SkipTest("Node.js is not available on this machine")

    def _verify(self, entry: Path):
        import subprocess

        return subprocess.run(
            [self.node, str(ROOT / "scripts/verify_connect_workbuddy.mjs"), str(entry)],
            capture_output=True,
            text=True,
            timeout=60,
        )

    def test_a_moved_catalog_shape_fails_the_build(self) -> None:
        """A return value the worker cannot stage is refused before packaging."""

        with tempfile.TemporaryDirectory() as directory:
            entry = Path(directory) / "index.js"
            entry.write_text(
                """\
export class WorkBuddyCredentialStore {}
export class WorkBuddyUpstreamClient { async fetchModels() { return { roster: [] } } }
export class WorkBuddyCatalog {}
export function createWorkBuddyShim() {}
export const WORKBUDDY_REGIONS = ['cn', 'global']
export const WORKBUDDY_PROVIDERS = { cn: 'workbuddy', global: 'workbuddy-global' }
export const WORKBUDDY_PROVIDER_DISPLAY_NAMES = { cn: 'WorkBuddy', global: 'WorkBuddy Global' }
export function workbuddyAppExecutableCandidates() { return [] }
export function findWorkbuddyAppExecutable() { return undefined }
""",
                encoding="utf-8",
            )
            result = self._verify(entry)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("no longer answers a roster", result.stderr)

    def test_the_staged_package_passes_the_contract(self) -> None:
        """The release this build stages still answers the worker's seam."""

        entry = ROOT / "rn/.staging-cache/connect-workbuddy/lib/index.js"
        if not entry.exists():
            self.skipTest("staged library absent")
        result = self._verify(entry)
        self.assertEqual(result.returncode, 0, result.stderr)


class WorkBuddyDesktopCredentialTests(unittest.TestCase):
    """A sealed desktop credential must open for the product it belongs to.

    Both desktop apps seal their token fields behind a key only that product's
    own Electron binary can produce (5.6-era at-rest protection), so the store
    can read a credential only through the library's per-variant key provider.
    The worker used to build its stores without one, which left the provider's
    own default (``discovery: 'none'``) in place: ``provider_status`` then
    answered ``electron-binary-unavailable`` no matter how well the user was
    signed in, so the pane showed 未登录 beside a 刷新 button that could never
    change it.  The library ships that factory in its internal chunk rather
    than from its entry point, so these tests drive the real worker against a
    small stub library that reproduces the published shape.
    """

    @classmethod
    def setUpClass(cls) -> None:
        cls.node = shutil.which("node")
        if cls.node is None:
            raise unittest.SkipTest("Node.js is not available on this machine")

    # The stub library: the entry point exports the surface the worker imports,
    # and only the internal sibling chunk carries the key factory -- exactly the
    # arrangement that made the worker's own wiring invisible.
    _ENTRY = """\
import { appendFileSync } from 'node:fs'
export { WorkBuddyCredentialStore } from './chunk.js'
export class WorkBuddyUpstreamClient {
  constructor(onFallback, identity = {}) {
    // What the worker built the client with is the whole question: the bare
    // library constructor carries no stable conversation id, so the upstream
    // sees a new affinity key on every request and its prompt cache misses.
    const file = process.env.STUB_CLIENT_IDENTITY_FILE
    if (file) appendFileSync(file, JSON.stringify(identity) + '\\n')
  }
  async refreshToken() { return { accessToken: 'a', refreshToken: 'r', expiresAtMs: Date.now() + 3600000 } }
  async fetchModels() {
    // The shape the staged library publishes from 5.31.0 on (#288): a partial
    // read must travel with its degradation, so the answer is an envelope and
    // not the bare roster it used to be.
    return {
      models: [{
        id: 'live-row',
        name: 'Live row',
        contextWindow: 1000000,
        maxTokens: 64000,
        supportsImages: true,
        creditMultiplier: 0.42,
      }],
      degraded: { missing: 'cli', used: 'app', body: 'HTTP 429' },
    }
  }
  async fetchCredits() { return null }
}
export class WorkBuddyCatalog {
  constructor(region) { this.region = region; this.models = [] }
  current() { return this.models }
  setRegionUsable() {}
  set(models) { this.models = models }
}
export function createWorkBuddyShim() {
  return { ready: Promise.resolve(), baseUrl: () => 'http://127.0.0.1:1', token: () => 'shim', close: () => {} }
}
export const WORKBUDDY_REGIONS = ['cn', 'global']
export const WORKBUDDY_PROVIDERS = { cn: 'workbuddy', global: 'workbuddy-global' }
export const WORKBUDDY_PROVIDER_DISPLAY_NAMES = { cn: 'WorkBuddy', global: 'WorkBuddy Global' }
// The real probe order: the domestic bundle first, the international one
// second.  The root is the test's own so the pairing is asserted without
// depending on what this machine happens to have installed.
export function workbuddyAppExecutableCandidates() {
  const root = process.env.STUB_APP_ROOT || '/Applications'
  return [`${root}/WorkBuddy.app/Contents/MacOS/Electron`, `${root}/WorkBuddy AI.app/Contents/MacOS/Electron`]
}
export function findWorkbuddyAppExecutable() { return workbuddyAppExecutableCandidates()[0] }
"""

    _CHUNK = """\
export class WorkBuddyCredentialStore {
  constructor(options) {
    this.region = options.region
    this.ownPath = options.ownPath
  }
  // What the store was built with is the whole question: a store is scoped to
  // one region, and the region is what decides which gateway it reads.
  async status() {
    return { state: 'signed-in', region: this.region, ownPath: this.ownPath }
  }
  // A catalog read resolves the credential first; the value itself is opaque
  // to the worker, which only forwards it to the library.
  async resolve() { return { accessToken: 'a', refreshToken: 'r', expiresAtMs: Date.now() + 3600000, domain: 'www.codebuddy.cn', uid: '' } }
}
"""

    def _library(self, root: Path) -> Path:
        """The stub library in the shape the worker imports."""

        library_root = root / "library"
        library_root.mkdir(parents=True)
        (library_root / "index.js").write_text(self._ENTRY, encoding="utf-8")
        (library_root / "chunk.js").write_text(self._CHUNK, encoding="utf-8")
        return library_root

    def _fake_apps(self, root: Path) -> Path:
        """Two stand-in desktop bundles, so the pairing is checked hermetically."""

        apps = root / "apps"
        for name in ("WorkBuddy.app", "WorkBuddy AI.app"):
            bundle = apps / name
            (bundle / "Contents" / "MacOS").mkdir(parents=True)
            (bundle / "Contents" / "MacOS" / "Electron").write_text("", encoding="utf-8")
            (bundle / "Contents" / "Info.plist").write_text("<plist/>", encoding="utf-8")
        return apps

    def _start(self, root: Path) -> str:
        """Start the real worker against the stub library; return its base URL.

        Cleanups are registered ``kill`` before ``wait`` so that FIFO order kills
        the worker and only then reaps it: the other order waits on a live
        process and hangs the suite.  Neither assertion below may build its
        message from ``stderr.read()`` -- that blocks until the worker exits,
        which a serving worker never does.
        """

        import subprocess

        worker = ROOT / "young_router" / "adapters" / "workbuddy_worker.mjs"
        environment = dict(os.environ)
        environment["STUB_APP_ROOT"] = str(root / "apps")
        identity_file = getattr(self, "client_identity_file", None)
        if identity_file is not None:
            environment["STUB_CLIENT_IDENTITY_FILE"] = str(identity_file)
        process = subprocess.Popen(
            [
                self.node,
                str(worker),
                "--port", "0",
                "--token", self.token,
                "--root", str(root / "worker"),
                "--entry", str(self._library(root) / "index.js"),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=environment,
        )
        # ``kill`` is registered AFTER ``wait`` on purpose: cleanups run
        # last-in-first-out, so this kills the worker and only then reaps it.
        # The other order blocks on a live process and hangs the suite.
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        self.addCleanup(process.stdout.close)
        self.addCleanup(process.stderr.close)
        line = process.stdout.readline()
        if not line:
            # Only now, because the worker has already exited: its stderr is at
            # EOF, so this read returns instead of waiting for a live process.
            self.fail(f"the worker never announced itself: {process.stderr.read()}")
        ready = json.loads(line)
        self.assertIs(ready.get("ready"), True)
        return f"http://127.0.0.1:{int(ready['port'])}"

    def _get(self, base: str, path: str) -> dict:
        import urllib.request

        request = urllib.request.Request(
            f"{base}{path}", headers={"Authorization": f"Bearer {self.token}"}
        )
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.loads(response.read().decode("utf-8"))

    token = "stub-token"

    def test_each_region_gets_its_own_store(self) -> None:
        """One region, one store: the CN gateway never reads the global one."""

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self._fake_apps(root)
            document = self._get(self._start(root), "/control/status")

        providers = document["providers"]
        self.assertEqual(sorted(providers), ["workbuddy", "workbuddy-global"])
        for provider_id, region in (("workbuddy", "cn"), ("workbuddy-global", "global")):
            entry = providers[provider_id]
            self.assertEqual(entry["state"], "signed-in", entry)
            self.assertEqual(entry["region"], region)
            self.assertEqual(entry["provider"], provider_id)
            # The store keeps its own copy under a per-region name, so a
            # refresh for one gateway can never overwrite the other's.
            self.assertIn(f"/{provider_id}.auth.json", entry["ownPath"])

    def test_each_region_pins_the_prefix_affinity_key(self) -> None:
        """A fresh conversation id per request billed the same prefix again.

        The library's plugin default is ``stableConversationId: true``; its
        bare constructor leaves the field undefined, which is the off shape.
        The worker builds the client itself, so the default has to be stated
        there.  Measured on the real CN gateway, same 40k body twice: the bare
        client answered ``cached_tokens: 0`` both times, the pinned one 40000
        on the second turn.  Both regions build their own client, so both are
        checked -- the international gateway is where a one-sided header goes
        unnoticed.
        """

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self._fake_apps(root)
            self.client_identity_file = root / "client-identities.jsonl"
            self._start(root)
            lines = self.client_identity_file.read_text(encoding="utf-8").splitlines()

        identities = [json.loads(line) for line in lines]
        self.assertEqual(len(identities), 2, identities)
        for identity in identities:
            self.assertIs(identity.get("stableConversationId"), True, identity)

    def test_a_catalog_read_keeps_the_live_roster_and_its_rates(self) -> None:
        """5.31.0's `{ models, degraded }` answer is unwrapped, not handed to the catalog.

        The library turned `fetchModels` from a bare roster into a catalog read
        so a fallback could be reported (#288).  Passing that envelope straight
        to `catalog.set` made its own `models.map` throw, so the worker reported
        `models.map is not a function`, replaced the live roster with the
        bundled fallback, and every 倍率 disappeared with it -- the pane then
        had no rate to show and none to follow.  This pins the seam against the
        shape the staged library actually publishes.
        """

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self._fake_apps(root)
            document = self._get(self._start(root), "/control/models?provider=workbuddy")

        self.assertIs(document.get("available"), True, document)
        self.assertEqual([model["id"] for model in document["models"]], ["live-row"])
        self.assertEqual(document["models"][0]["creditMultiplier"], 0.42)
        self.assertNotIn("catalogError", document["status"])
        self.assertNotIn("detail", document)

    def test_the_worker_iterates_the_librarys_regions(self) -> None:
        """The region list is the library's, not a pair written here."""

        worker = (ROOT / "young_router" / "adapters" / "workbuddy_worker.mjs").read_text(
            encoding="utf-8"
        )
        self.assertIn("library.WORKBUDDY_REGIONS", worker)
        self.assertIn("library.WORKBUDDY_PROVIDERS", worker)
        # The pre-region surface is gone; naming it would mean a stale build.
        for stale in ("WORKBUDDY_VARIANTS", "WORKBUDDY_AI_PROVIDER", "workbuddy-ai"):
            self.assertNotIn(stale, worker)

    def test_the_worker_embeds_no_product_path(self) -> None:
        """Resolving which app is installed stays upstream's knowledge."""

        worker = (ROOT / "young_router" / "adapters" / "workbuddy_worker.mjs").read_text(
            encoding="utf-8"
        )
        self.assertIn("workbuddyAppExecutableCandidates", worker)
        self.assertNotIn("/Applications/WorkBuddy", worker)
        # The one product name this file may carry is the env var the library
        # itself reads, and only so the host can pass a pinned install through.
        self.assertIn("WORKBUDDY_APP_EXECUTABLE", worker)

    def test_each_region_reports_its_own_desktop_app(self) -> None:
        """One region's 去登录 must not open the other region's app.

        The bundles come from the library's own probe order, which lists the
        domestic product first and the international one second -- the same
        order ``WORKBUDDY_REGIONS`` names.
        """

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            apps = self._fake_apps(root)
            base = self._start(root)
            answers = {
                provider_id: self._get(base, f"/control/app?provider={provider_id}")
                for provider_id in ("workbuddy", "workbuddy-global")
            }

        # Two answers, not one repeated: the CN region gets the domestic
        # bundle and the global one the international bundle.
        self.assertEqual(answers["workbuddy"]["bundle"], str(apps / "WorkBuddy.app"))
        self.assertEqual(
            answers["workbuddy-global"]["bundle"], str(apps / "WorkBuddy AI.app")
        )
        # The name is the app that opens, not the region's label: the host
        # falls back to `open -a <name>` without a bundle, and "WorkBuddy
        # Global" is not an installed app name.
        self.assertEqual(answers["workbuddy"]["appName"], "WorkBuddy")
        self.assertEqual(answers["workbuddy-global"]["appName"], "WorkBuddy AI")

    def test_an_unknown_provider_is_refused(self) -> None:
        """A pre-region id is a 404, never a guess at the nearest region."""

        import urllib.error

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self._fake_apps(root)
            base = self._start(root)
            with self.assertRaises(urllib.error.HTTPError) as raised:
                self._get(base, "/control/app?provider=workbuddy-ai")
            self.assertEqual(raised.exception.code, 404)


class WorkBuddyModuleTests(unittest.TestCase):
    def test_core_resolves_the_references_it_owns(self) -> None:
        """A Core-side read sees the same loopback base and bearer as the child."""

        import os

        from young_router.adapters import workbuddy as workbuddy_module
        from young_router.core.domains.providers_models import ProvidersModelsDomain as D

        names = [
            workbuddy_module.API_BASE_ENV["workbuddy"],
            workbuddy_module.API_KEY_ENV["workbuddy"],
        ]
        saved = {name: os.environ.pop(name, None) for name in names}
        try:
            workbuddy_module._publish({names[0]: "http://127.0.0.1:1/workbuddy/v1", names[1]: "token"})
            for name in names:
                os.environ.pop(name, None)
            provider = {"api_base": f"os.environ/{names[0]}", "api_keys": [{"name": "workbuddy-local", "value": f"os.environ/{names[1]}"}]}
            self.assertEqual(D._provider_api_base(provider), "http://127.0.0.1:1/workbuddy/v1")
            self.assertEqual(D._provider_credential(provider), ("workbuddy-local", "token"))
        finally:
            for name, value in saved.items():
                os.environ.pop(name, None)
                if value is not None:
                    os.environ[name] = value

    def test_a_models_own_reference_resolves_to_its_service(self) -> None:
        """A model carrying the loopback reference is probed on that address."""

        import os

        from young_router.adapters import workbuddy as workbuddy_module
        from young_router.core.domains.providers_models import ProvidersModelsDomain as D

        name = workbuddy_module.API_BASE_ENV["workbuddy"]
        saved = os.environ.pop(name, None)
        try:
            workbuddy_module._publish({name: "http://127.0.0.1:2/workbuddy/v1"})
            os.environ.pop(name, None)
            model = {"api_base": f"os.environ/{name}", "upstream_url_surface": "openai/chat"}
            self.assertEqual(D._model_api_base({}, model), "http://127.0.0.1:2/workbuddy/v1")
            self.assertEqual(
                D._probe_surfaces(D._model_api_base({}, model), model), ["openai/chat"]
            )
        finally:
            os.environ.pop(name, None)
            if saved is not None:
                os.environ[name] = saved

    def test_a_managed_route_is_probed_on_its_own_surface(self) -> None:
        """The worker mounts one surface, so that is the one a probe tests."""

        from young_router.adapters import workbuddy as workbuddy_module
        from young_router.core.domains.providers_models import ProvidersModelsDomain as D

        reference = workbuddy_module.api_base_reference("workbuddy")
        model = {"upstream_url_surface": "openai/chat", "upstream_protocol_mode": "fixed"}
        provider = {"api_base": reference}
        self.assertEqual(
            D._probe_surfaces("http://127.0.0.1:9931/workbuddy/v1", model, provider),
            ["openai/chat"],
        )
        # A model carrying the provider's own reference answers the same way.
        self.assertEqual(
            D._probe_surfaces(
                "http://localhost:9931/workbuddy/v1",
                {**model, "api_base": reference},
            ),
            ["openai/chat"],
        )
        # A service the user runs is asked about every protocol it might
        # speak, loopback or not: a local server that only serves Chat
        # Completions has to be discoverable.
        for address in ("http://127.0.0.1:11434/v1", "http://localhost:9931/v1"):
            self.assertEqual(
                sorted(D._probe_surfaces(address, model)),
                ["anthropic", "openai/chat", "openai/responses"],
            )
        self.assertEqual(
            sorted(D._probe_surfaces("https://api.example.test/v1", model)),
            ["anthropic", "openai/chat", "openai/responses"],
        )

    def test_the_managed_registry_names_no_particular_integration(self) -> None:
        """\u201cA service this deployment runs itself\u201d is a registry, not a product.

        The rule that keeps a probe off this app's own plumbing is about the
        deployment owning the worker, so the addresses come from the adapters
        that publish one.  A product name here would mean the next bundled
        worker silently gets probed as if it were a third party's server.
        """

        import young_router.adapters as adapters
        from young_router.adapters import our_free_model as our_free_model_module
        from young_router.adapters import workbuddy as workbuddy_module

        # Every bundled worker that serves a model endpoint publishes its own
        # reference, and the registry is their union -- naming one product here
        # would be exactly the coupling this rule exists to prevent.
        expected = frozenset(
            f"os.environ/{name}"
            for module in (workbuddy_module, our_free_model_module)
            for name in module.API_BASE_ENV.values()
        )
        self.assertEqual(adapters.managed_base_references(), expected)
        # The resolved half of the same fact is asked for by address, so a
        # worker that publishes one is recognized without naming it here.
        self.assertIsInstance(adapters.managed_base_urls(), tuple)

    def test_a_remembered_worker_publishes_its_environment(self) -> None:
        """Core resolves the loopback base and bearer before it starts one."""

        import os

        from young_router.adapters import workbuddy as workbuddy_module

        saved = {name: os.environ.get(name) for name in workbuddy_module.API_BASE_ENV.values()}

        root = Path(tempfile.mkdtemp())
        state = root / ".litellm-runtime" / "workbuddy"
        state.mkdir(parents=True)
        (state / "worker.json").write_text('{"port": 45454, "token": "remembered"}', encoding="utf-8")
        try:
            with mock.patch.object(workbuddy_module, "available", lambda: True):
                runtime = workbuddy_module.WorkBuddyRuntime(root)
            self.assertEqual(
                runtime.environment_values()[workbuddy_module.API_BASE_ENV["workbuddy"]],
                "http://127.0.0.1:45454/workbuddy/v1",
            )
            self.assertEqual(
                os.environ[workbuddy_module.API_KEY_ENV["workbuddy"]], "remembered"
            )
        finally:
            for name in workbuddy_module.API_BASE_ENV.values():
                os.environ.pop(name, None)
            for name in workbuddy_module.API_KEY_ENV.values():
                os.environ.pop(name, None)
            for name, value in saved.items():
                if value is not None:
                    os.environ[name] = value

    def test_references_are_environment_names_only(self) -> None:
        self.assertEqual(
            workbuddy.api_base_reference("workbuddy"), "os.environ/YOUNG_ROUTER_WORKBUDDY_BASE"
        )
        self.assertEqual(
            workbuddy.api_key_reference("workbuddy-global"), "os.environ/YOUNG_ROUTER_WORKBUDDY_GLOBAL_KEY"
        )
        with self.assertRaises(ValueError):
            workbuddy.api_base_reference("codebuddy")

    def test_auth_kind_mapping_covers_both_products(self) -> None:
        self.assertEqual(
            workbuddy.AUTH_KIND_TO_PROVIDER["workbuddy_login"], "workbuddy"
        )
        self.assertEqual(
            workbuddy.AUTH_KIND_TO_PROVIDER["workbuddy_global_login"], "workbuddy-global"
        )
        self.assertEqual(
            workbuddy.PROVIDER_TO_AUTH_KIND["workbuddy-global"], "workbuddy_global_login"
        )

    def test_status_without_a_staged_package_reports_unavailable(self) -> None:
        root = tempfile.mkdtemp()
        runtime = workbuddy.WorkBuddyRuntime(root)
        with unittest.mock.patch.object(workbuddy, "available", return_value=False):
            status = runtime.status()
            self.assertFalse(status["available"])
            self.assertEqual(status["detail"], "integration_unstaged")
            models = runtime.models("workbuddy")
            self.assertFalse(models["available"])
            self.assertEqual(models["models"], [])

    def test_status_never_starts_a_worker_when_the_package_is_missing(self) -> None:
        root = tempfile.mkdtemp()
        runtime = workbuddy.WorkBuddyRuntime(root)
        with unittest.mock.patch.object(workbuddy, "available", return_value=False):
            self.assertFalse(runtime.ensure_started())
            self.assertEqual(runtime.environment(), {})

    def test_a_fresh_catalog_is_remembered_and_an_explicit_read_refreshes(self) -> None:
        """The 倍率 column does not pay for a worker round trip per model switch.

        Every route on one account shows a rate from that account's single
        catalog, and the pane reads it once per selected model.  Without a
        remembered answer each switch started the worker and asked the desktop
        app to resolve a credential and fetch the roster again.
        """

        root = tempfile.mkdtemp()
        runtime = workbuddy.WorkBuddyRuntime(root)
        document = {
            "available": True,
            "source": "live",
            "fetchedAtMs": 1,
            "models": [{"id": "glm-5.3", "billing": {"credits": "x0.79 credits"}}],
            "status": {"state": "signed-in"},
        }
        with unittest.mock.patch.object(workbuddy, "available", return_value=True), unittest.mock.patch.object(
            runtime, "_request", return_value=dict(document)
        ) as request:
            first = runtime.models("workbuddy")
            self.assertEqual([model["id"] for model in first["models"]], ["glm-5.3"])
            self.assertEqual(request.call_count, 1)
            self.assertNotIn("refresh=1", request.call_args.args[0])

            # A second plain read is answered from the remembered catalog.
            second = runtime.models("workbuddy")
            self.assertEqual(second["models"], first["models"])
            self.assertEqual(request.call_count, 1)

            # An explicit read reaches upstream again, and says so on the wire.
            runtime.models("workbuddy", refresh=True)
            self.assertEqual(request.call_count, 2)
            self.assertIn("refresh=1", request.call_args.args[0])

            # The answer is this object's own: a caller cannot mutate the cache.
            second["models"].append({"id": "invented"})
            self.assertEqual(len(runtime.models("workbuddy")["models"]), 1)

    def test_a_failed_catalog_read_is_never_remembered(self) -> None:
        """A signed-out account must not stay signed-out in the cache."""

        root = tempfile.mkdtemp()
        runtime = workbuddy.WorkBuddyRuntime(root)
        with unittest.mock.patch.object(workbuddy, "available", return_value=True):
            with unittest.mock.patch.object(
                runtime,
                "_request",
                return_value={"available": False, "status": {"state": "signed-out"}, "models": []},
            ) as request:
                self.assertFalse(runtime.models("workbuddy")["available"])
                self.assertFalse(runtime.models("workbuddy")["available"])
                self.assertEqual(request.call_count, 2)

            # An available-but-empty read is the same hazard: remembering it
            # would blank every 倍率 until the interval expired.
            with unittest.mock.patch.object(
                runtime,
                "_request",
                return_value={"available": True, "models": [], "status": {"state": "signed-in"}},
            ) as request:
                runtime.models("workbuddy")
                runtime.models("workbuddy")
                self.assertEqual(request.call_count, 2)


# The staged worker's own product knowledge is a Node process this Core owns,
# so a lifecycle test drives a real subprocess instead of a stub: the stand-in
# binds one loopback port, announces itself exactly as the worker does, and is
# killed the way a worker that the upstream sidecar ends dies.
_FAKE_WORKER = '''\
import json
import os
import signal
import socket
import sys
import threading
import time

arguments = sys.argv[1:]
options = dict(zip(arguments[0::2], arguments[1::2]))
port = int(options.get("--port") or 0)
root = options.get("--root") or "."
lifetime = float(os.environ.get("FAKE_WORKER_LIFETIME", "3600"))
crlf = bytes((13, 10))

listener = socket.socket()
listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
listener.bind(("127.0.0.1", port))
listener.listen(8)
bound = listener.getsockname()[1]
with open(os.path.join(root, "starts.log"), "a", encoding="utf-8") as handle:
    handle.write(f"{bound}\\n")


def serve():
    while True:
        connection, _ = listener.accept()
        try:
            request = connection.recv(65536)
            body = json.dumps({"ready": True, "request": request.splitlines()[:1]}).encode("utf-8")
            connection.sendall(crlf.join([
                b"HTTP/1.1 200 OK",
                b"Content-Type: application/json",
                b"Content-Length: " + str(len(body)).encode("ascii"),
                b"",
                body,
            ]))
        except OSError:
            pass
        finally:
            connection.close()


threading.Thread(target=serve, daemon=True).start()
print(json.dumps({"ready": True, "port": bound, "providers": ["workbuddy", "workbuddy-global"]}), flush=True)
signal.signal(signal.SIGTERM, lambda *_: os._exit(0))
time.sleep(lifetime)
'''


class WorkBuddyWorkerLifecycleTests(unittest.TestCase):
    """A worker that dies on its own is Core's to replace, not the user's.

    The running proxy resolved its WorkBuddy base URL from its own environment
    when it launched, and nothing on the request path asks Core for a worker, so
    a worker that the upstream sidecar ends would otherwise leave every
    WorkBuddy route (DeepSeek's included) failing with a connection error for
    as long as the app runs - and a pane read would be the only cure.
    """

    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.worker = self.root / "fake_worker.py"
        self.worker.write_text(_FAKE_WORKER, encoding="utf-8")
        self.saved_environment = {
            name: os.environ.get(name)
            for name in (*workbuddy.API_BASE_ENV.values(), *workbuddy.API_KEY_ENV.values())
        }
        self.addCleanup(self._restore_environment)
        for patcher in (
            mock.patch.object(workbuddy, "available", lambda: True),
            mock.patch.object(workbuddy, "staged_root", lambda: self.root / "staged"),
            mock.patch.object(workbuddy, "worker_path", lambda: self.worker),
            mock.patch.object(workbuddy, "node_command", lambda: sys.executable),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _restore_environment(self) -> None:
        for name, value in self.saved_environment.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value

    def _runtime(self) -> workbuddy.WorkBuddyRuntime:
        runtime = workbuddy.WorkBuddyRuntime(self.root)
        self.addCleanup(runtime.stop)
        return runtime

    def _starts(self) -> int:
        log = self.root / ".litellm-runtime" / "workbuddy" / "starts.log"
        if not log.is_file():
            return 0
        return len(log.read_text(encoding="utf-8").splitlines())

    def _wait_for(self, predicate) -> bool:
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(0.02)
        return False

    def test_a_worker_that_settled_before_it_died_is_replaced_at_once(self) -> None:
        settled = mock.patch.object(workbuddy, "_WORKBUDDY_SETTLED_SECONDS", 0.0)
        settled.start()
        self.addCleanup(settled.stop)
        runtime = self._runtime()
        self.assertTrue(runtime.ensure_started())
        first = runtime._process
        port = runtime._port
        self.assertIsNotNone(first)
        self.assertGreater(port, 0)

        first.kill()

        self.assertTrue(self._wait_for(lambda: runtime._process not in (None, first)))
        # The proxy child keeps calling the address it launched with, so the
        # replacement has to serve that one - not a fresh port nobody knows.
        self.assertEqual(runtime._port, port)
        self.assertEqual(
            runtime.environment_values()[workbuddy.API_BASE_ENV[workbuddy.WORKBUDDY_PROVIDER]],
            f"http://127.0.0.1:{port}/workbuddy/v1",
        )
        self.assertEqual(self._starts(), 2)
        replacement = runtime._process
        self.assertIsNotNone(replacement)
        self.assertIsNone(replacement.poll())

    def test_a_released_worker_is_not_resurrected_by_its_supervision(self) -> None:
        runtime = self._runtime()
        self.assertTrue(runtime.ensure_started())
        first = runtime._process
        self.assertIsNotNone(first)

        # Releasing the worker (every WorkBuddy route went away) must end its
        # supervision too: a credential-holding process is never left behind.
        runtime.stop()

        self.assertTrue(self._wait_for(lambda: first.poll() is not None))
        time.sleep(0.5)
        self.assertIsNone(runtime._process)
        self.assertEqual(runtime.environment(), {})
        self.assertEqual(self._starts(), 1)

    def test_a_failed_start_keeps_the_address_the_proxy_was_given(self) -> None:
        runtime = self._runtime()
        self.assertTrue(runtime.ensure_started())
        port = runtime._port
        self.assertGreater(port, 0)

        # A start that produces no worker - a Node it cannot reach, a worker
        # that never announces itself - must not send the next attempt to a
        # port nobody was told about.
        with mock.patch.object(runtime, "_spawn", lambda *_: None):
            self.assertFalse(runtime._start())

        self.assertEqual(runtime._port, port)
        self.assertEqual(
            runtime.environment_values()[workbuddy.API_BASE_ENV[workbuddy.WORKBUDDY_PROVIDER]],
            f"http://127.0.0.1:{port}/workbuddy/v1",
        )

    def test_one_failed_start_does_not_end_the_supervision(self) -> None:
        delays = (0.0, 0.05, 0.05)
        runtime = self._runtime()
        self.assertTrue(runtime.ensure_started())
        first = runtime._process
        port = runtime._port
        self.assertIsNotNone(first)
        spawn = runtime._spawn
        attempts = {"count": 0}

        def flaky(node: str, worker: Path, target: int):
            attempts["count"] += 1
            # Both attempts of one restart fail, the way a spawn can fail
            # under load; the next step has to try again on the same address.
            return None if attempts["count"] <= 2 else spawn(node, worker, target)

        with mock.patch.object(workbuddy, "_WORKBUDDY_RESTART_DELAYS_SECONDS", delays), mock.patch.object(
            runtime, "_spawn", flaky
        ):
            first.kill()
            self.assertTrue(self._wait_for(lambda: runtime._process not in (None, first)))

        self.assertGreater(attempts["count"], 2)
        self.assertEqual(runtime._port, port)
        replacement = runtime._process
        self.assertIsNotNone(replacement)
        self.assertIsNone(replacement.poll())

    def test_a_demand_read_refills_the_supervision_budget(self) -> None:
        delays = (0.0, 0.05, 0.05)
        for patcher in (
            mock.patch.dict(os.environ, {"FAKE_WORKER_LIFETIME": "0.05"}),
            mock.patch.object(workbuddy, "_WORKBUDDY_RESTART_DELAYS_SECONDS", delays),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        runtime = self._runtime()

        runtime.ensure_started()
        self.assertTrue(self._wait_for(lambda: runtime._restart_step >= len(delays)))
        spent = self._starts()
        time.sleep(0.3)
        self.assertEqual(self._starts(), spent)

        # A read the user's own pane made starts over with the whole budget,
        # so the worker it asks for is supervised too.
        self.assertTrue(runtime.ensure_started())
        self.assertTrue(self._wait_for(lambda: self._starts() > spent + 1))

    def test_a_worker_that_keeps_dying_young_does_not_spin(self) -> None:
        delays = (0.0, 0.05, 0.05)
        for patcher in (
            mock.patch.dict(os.environ, {"FAKE_WORKER_LIFETIME": "0.05"}),
            mock.patch.object(workbuddy, "_WORKBUDDY_RESTART_DELAYS_SECONDS", delays),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        runtime = self._runtime()

        runtime.ensure_started()
        # One demand start, then one supervised restart per delay step but the
        # last: the budget runs out on the final young death.
        expected = 1 + len(delays) - 1
        self.assertTrue(self._wait_for(lambda: self._starts() >= expected))
        settled = self._starts()
        self.assertLessEqual(settled, 1 + len(delays))
        # The steps run out and the demand path owns the next attempt: no
        # restart storm while the integration stays broken.
        time.sleep(0.5)
        self.assertEqual(self._starts(), settled)
        self.assertIsNone(runtime._process)


if __name__ == "__main__":
    unittest.main()
