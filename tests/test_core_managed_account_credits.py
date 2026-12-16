"""The background read that keeps the proxy's managed-account credit gate armed.

A gateway serves routes with no provider pane open, so nothing used to ask the
WorkBuddy worker for the account's credit.  ``account-credits.json`` therefore
never existed, the proxy's gate had no evidence, and a zero-balance account
stayed eligible for every priced route.  These tests drive the background read
and the gate it feeds, with a fake worker and a real configuration document.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path

from young_router.core import CoreStore, managed_account_credits
from young_router.core.domains.providers_models import ProvidersModelsDomain
from young_router.core.provider_auth import ProviderAuthManager
from young_router.proxy import relay_balance


class _FakeWorkBuddy:
    def __init__(self, *, credits: float | None = 0.0, state: str = "signed-in") -> None:
        self.credits = credits
        self.state = state
        self.status_calls = 0
        self.models_calls = 0

    def status(self, *, refresh: bool = False) -> dict:
        self.status_calls += 1
        entry = {"state": self.state, "nickname": "Example", "domain": "workbuddy.cn"}
        if self.credits is not None:
            entry["credits"] = {"total": self.credits, "packages": []}
        return {"available": True, "providers": {"workbuddy": entry}}

    def models(self, provider: str, *, refresh: bool = False) -> dict:
        self.models_calls += 1
        return {
            "available": True,
            "models": [
                {"id": "minimax-m4", "rate": 0.5},
                {"id": "free-model", "rate": 0.0},
            ],
        }


class ManagedAccountCreditRefreshTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.config = self.root / ".litellm-runtime" / "config.yaml"
        self.config.parent.mkdir(parents=True)
        self.config.write_text(
            """
providers:
  wb:
    api_base: os.environ/YOUNG_ROUTER_WORKBUDDY_BASE
    api_keys:
      - name: workbuddy-local
        value: sk-local
    x-young-router-provider-auth:
      kind: workbuddy_login
      credential_ref: wb-account
    x-young-router-relay-keys:
      version: 1
      slots:
        - id: wb-slot
          api_key_name: workbuddy-local
          source:
            kind: independent
model_list: []
""",
            encoding="utf-8",
        )
        self.env = os.environ.get("LITELLM_CONFIG_FILE")
        os.environ["LITELLM_CONFIG_FILE"] = str(self.config)
        self.addCleanup(self._restore_env)
        relay_balance.clear_cache()

    def _restore_env(self) -> None:
        if self.env is None:
            os.environ.pop("LITELLM_CONFIG_FILE", None)
        else:
            os.environ["LITELLM_CONFIG_FILE"] = self.env
        relay_balance.clear_cache()
        self.tempdir.cleanup()

    def _domain(self, worker: _FakeWorkBuddy) -> ProvidersModelsDomain:
        return ProvidersModelsDomain(
            self.config,
            auth_manager=ProviderAuthManager(self.root),
            workbuddy=worker,
        )

    def _document(self) -> dict:
        return json.loads(
            (self.config.parent / "account-credits.json").read_text(encoding="utf-8")
        )

    @staticmethod
    def _deployment(model: str) -> dict:
        return {
            "litellm_params": {"model": model},
            "model_info": {
                "id": "route-" + model.rsplit("/", 1)[-1],
                "provider": "wb",
                "x-young-router-provider-key-id": "wb-slot",
            },
        }

    def test_a_headless_read_publishes_the_zero_credit_and_its_rates(self) -> None:
        worker = _FakeWorkBuddy(credits=0.0)
        domain = self._domain(worker)

        self.assertTrue(domain.refresh_managed_account_credits())
        row = self._document()["accounts"]["workbuddy"]
        self.assertEqual(row["state"], "signed-in")
        self.assertEqual(row["credits"], {"total": 0.0})
        self.assertTrue(row["credits_observed_at"])
        self.assertEqual(row["rates"], {"minimax-m4": 0.5, "free-model": 0.0})
        self.assertEqual(worker.status_calls, 1)
        self.assertEqual(worker.models_calls, 1)

        # The same facts are not a new observation: a timestamp alone must not
        # redraw every window once per interval.
        self.assertFalse(domain.refresh_managed_account_credits())
        self.assertEqual(self._document()["accounts"]["workbuddy"]["credits"], {"total": 0.0})

    def test_the_published_credit_filters_only_the_accounts_priced_routes(self) -> None:
        worker = _FakeWorkBuddy(credits=150000.0)
        domain = self._domain(worker)
        priced = self._deployment("openai/minimax-m4")
        free = self._deployment("openai/free-model")

        self.assertTrue(domain.refresh_managed_account_credits())
        self.assertEqual([priced, free], relay_balance.filter_deployments([priced, free]))
        worker.credits = 0.0
        self.assertTrue(domain.refresh_managed_account_credits())
        self.assertEqual([free], relay_balance.filter_deployments([priced, free]))

    def test_an_unstated_credit_is_not_a_zero(self) -> None:
        domain = self._domain(_FakeWorkBuddy(credits=None))
        domain.refresh_managed_account_credits()

        row = self._document()["accounts"]["workbuddy"]
        self.assertNotIn("credits", row)
        priced = self._deployment("openai/minimax-m4")
        self.assertEqual([priced], relay_balance.filter_deployments([priced]))

    def test_a_provider_without_a_managed_account_writes_nothing(self) -> None:
        self.config.write_text(
            """
providers:
  relay:
    api_base: https://example.test/v1
    api_keys:
      - name: key
        value: sk-test
model_list: []
""",
            encoding="utf-8",
        )
        domain = self._domain(_FakeWorkBuddy())

        self.assertFalse(domain.refresh_managed_account_credits())
        self.assertFalse((self.config.parent / "account-credits.json").exists())


class ManagedAccountCreditStoreTests(unittest.TestCase):
    def test_a_store_read_advances_only_the_projection_revision(self) -> None:
        """An observation is not a draft edit, but a window still repaints."""

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / ".litellm-runtime" / "config.yaml"
            config.parent.mkdir(parents=True)
            config.write_text(
                """
providers:
  wb:
    api_base: os.environ/YOUNG_ROUTER_WORKBUDDY_BASE
    api_keys:
      - name: workbuddy-local
        value: sk-local
    x-young-router-provider-auth:
      kind: workbuddy_login
      credential_ref: wb-account
    x-young-router-relay-keys:
      version: 1
      slots:
        - id: wb-slot
          api_key_name: workbuddy-local
          source:
            kind: independent
model_list: []
""",
                encoding="utf-8",
            )
            domain = ProvidersModelsDomain(
                config,
                auth_manager=ProviderAuthManager(root),
                workbuddy=_FakeWorkBuddy(credits=0.0),
            )
            core = CoreStore(
                domains=[domain],
                metadata_path=config.parent / "core-metadata.json",
            )

            refresher = core.managed_account_credit_refresh()
            self.assertIsInstance(
                refresher,
                managed_account_credits.ManagedAccountCreditRefresh,
            )
            self.assertTrue(core.run_automatic_managed_account_credit_refresh())

            self.assertEqual(1, core.revision)
            self.assertFalse(
                core.snapshot()["drafts"]["providers_models"]["dirty"],
                "an observation must not stage an edit",
            )
            self.assertEqual(
                {"total": 0.0},
                json.loads((config.parent / "account-credits.json").read_text())
                ["accounts"]["workbuddy"]["credits"],
            )
            refresher.stop()


class ManagedAccountCreditLoopTests(unittest.TestCase):
    def test_a_closed_window_reads_again(self) -> None:
        calls: list[float] = []
        second = threading.Event()

        def refresh() -> None:
            calls.append(time.monotonic())
            if len(calls) >= 2:
                second.set()

        loop = managed_account_credits.ManagedAccountCreditRefresh(
            refresh=refresh,
            interval=lambda: 3600.0,
        )
        # The production floor is a minute; this drive only needs to see the
        # window close and the loop continue instead of ending.
        loop._delay = lambda: 0.05  # type: ignore[method-assign]
        loop.start()
        try:
            self.assertTrue(second.wait(2.0), "the loop stopped after one window")
        finally:
            loop.stop()
        self.assertGreaterEqual(len(calls), 2)

    def test_kick_requests_another_read(self) -> None:
        calls: list[float] = []
        read = threading.Event()

        def refresh() -> None:
            calls.append(time.monotonic())
            read.set()

        loop = managed_account_credits.ManagedAccountCreditRefresh(
            refresh=refresh,
            interval=lambda: 3600.0,
        )
        loop.start()
        try:
            self.assertTrue(read.wait(2.0))
            read.clear()
            loop.kick()
            self.assertTrue(read.wait(2.0), "kick did not wake the loop")
            self.assertGreaterEqual(len(calls), 2)
        finally:
            loop.stop()

    def test_the_interval_has_a_floor(self) -> None:
        loop = managed_account_credits.ManagedAccountCreditRefresh(
            refresh=lambda: None,
            interval=lambda: 0.0,
        )
        self.assertEqual(loop._delay(), managed_account_credits.MIN_INTERVAL_SECONDS)


if __name__ == "__main__":
    unittest.main()
