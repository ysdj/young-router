"""The managed-account credit observation Core publishes for the proxy.

The proxy cannot read a WorkBuddy credit itself: the account answer
belongs to the Core that owns the worker.  These tests drive the document the
two processes share -- what a stated credit, a catalog rate, or a sign-out
writes, and what an unstated or unreadable answer must not overwrite.
"""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from young_router.core import account_credits
from young_router.core.domains.providers_models import ProvidersModelsDomain
from young_router.core.provider_auth import ProviderAuthManager


class AccountCreditsDocumentTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.config = self.root / ".litellm-runtime" / "config.yaml"
        self.config.parent.mkdir(parents=True)
        self.config.write_text("providers: {}\nmodel_list: []\n", encoding="utf-8")

    def tearDown(self) -> None:
        self.tempdir.cleanup()

    def _document(self) -> dict:
        return json.loads(account_credits.account_credits_path(self.config).read_text(encoding="utf-8"))

    def _row(self, provider: str = "workbuddy") -> dict:
        return self._document()["accounts"][provider]

    def test_credit_and_rates_merge_under_one_account(self) -> None:
        account_credits.observe_credits(
            self.config,
            provider_id="workbuddy",
            auth_kind="workbuddy_login",
            state="signed-in",
            credits={"total": 0, "packages": [{"remain": 0}]},
            observed_at="2026-11-27T09:00:00Z",
        )
        account_credits.observe_rates(
            self.config,
            provider_id="workbuddy",
            rates={"glm-5.4": 0.69, "free-model": 0.0},
        )
        row = self._row()
        self.assertEqual(row["auth_kind"], "workbuddy_login")
        self.assertEqual(row["state"], "signed-in")
        # Only the spendable facts travel; the packages a pane prints do not.
        self.assertEqual(row["credits"], {"total": 0.0})
        self.assertEqual(row["credits_observed_at"], "2026-11-27T09:00:00Z")
        self.assertEqual(row["rates"], {"glm-5.4": 0.69, "free-model": 0.0})
        # A zero rate is a stated rate, not an absent one.
        self.assertEqual(account_credits.stated_credit_total(row["credits"]), 0.0)

    def test_an_unstated_credit_keeps_the_last_stated_total_and_stamp(self) -> None:
        account_credits.observe_credits(
            self.config,
            provider_id="workbuddy",
            auth_kind="workbuddy_login",
            state="signed-in",
            credits={"total": 0},
            observed_at="2026-11-27T09:00:00Z",
        )
        # A catalog read answers the account question but not the credit; a
        # failed usage read answers ``unavailable``.  Neither is a new number,
        # and neither may restamp the old zero as fresh.
        for credits in (None, {"unavailable": True}):
            with self.subTest(credits=credits):
                account_credits.observe_credits(
                    self.config,
                    provider_id="workbuddy",
                    auth_kind="workbuddy_login",
                    state="signed-in",
                    credits=credits,
                )
                row = self._row()
                self.assertEqual(row["credits"], {"total": 0.0})
                self.assertEqual(row["credits_observed_at"], "2026-11-27T09:00:00Z")

    def test_signed_out_clears_a_spendable_credit(self) -> None:
        account_credits.observe_credits(
            self.config,
            provider_id="workbuddy",
            auth_kind="workbuddy_login",
            state="signed-in",
            credits={"total": 0},
        )
        account_credits.observe_credits(
            self.config,
            provider_id="workbuddy",
            auth_kind="workbuddy_login",
            state="signed-out",
        )
        row = self._row()
        self.assertEqual(row["state"], "signed-out")
        self.assertIsNone(row["credits"])
        self.assertIsNone(account_credits.stated_credit_total(row["credits"]))

    def test_unlimited_is_never_a_spendable_total(self) -> None:
        self.assertIsNone(account_credits.stated_credit_total({"unlimited": True}))
        self.assertIsNone(account_credits.stated_credit_total({"total": True}))
        self.assertIsNone(account_credits.stated_credit_total({"total": float("nan")}))
        self.assertEqual(account_credits.stated_credit_total({"total": 0}), 0.0)

    def test_a_document_from_another_version_is_not_rewritten(self) -> None:
        path = account_credits.account_credits_path(self.config)
        path.write_text(
            json.dumps({"version": 99, "accounts": {"workbuddy": {"future": True}}}),
            encoding="utf-8",
        )
        self.assertFalse(
            account_credits.observe_credits(
                self.config,
                provider_id="workbuddy",
                auth_kind="workbuddy_login",
                state="signed-in",
                credits={"total": 0},
            )
        )
        self.assertEqual(json.loads(path.read_text())["version"], 99)
        self.assertEqual(account_credits.read_observations(path), {})

    def test_the_provider_domain_publishes_what_the_worker_stated(self) -> None:
        domain = ProvidersModelsDomain(
            self.config,
            auth_manager=ProviderAuthManager(self.root),
        )
        domain._managed_account_observe(
            {"kind": "workbuddy_login"},
            {"state": "signed-in", "nickname": "Example User", "credits": {"total": 0}},
        )
        domain._remember_published_rates(
            "workbuddy",
            [{"id": "glm-5.4", "rate": 0.69}, {"id": "free-model", "rate": 0.0}],
        )
        row = self._row()
        self.assertEqual(row["credits"], {"total": 0.0})
        self.assertEqual(row["rates"]["free-model"], 0.0)
        # A catalog read that states no rate keeps the map it already had.
        domain._remember_published_rates("workbuddy", [{"id": "unpriced"}])
        self.assertEqual(self._row()["rates"], row["rates"])


if __name__ == "__main__":
    unittest.main()
