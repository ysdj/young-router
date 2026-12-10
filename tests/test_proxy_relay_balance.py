from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from young_router.core.runtime_settings_schema import RELAY_NEGATIVE_BALANCE_INTERVAL_KEY
from young_router.proxy import relay_balance


class RelayBalanceRoutingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        root = Path(self.tempdir.name)
        self.config = root / ".litellm-runtime" / "config.yaml"
        self.accounts = root / ".litellm-runtime" / "relay-accounts.json"
        self.config.parent.mkdir(parents=True)
        self.config.write_text(
            """
providers:
  relay:
    x-young-router-relay-keys:
      version: 1
      slots:
        - id: slot-negative
          api_key_name: key
          source:
            kind: relay
            station_id: station
            account_id: account-negative
            resource_id: resource
        - id: slot-positive
          api_key_name: positive
          source:
            kind: relay
            station_id: station
            account_id: account-positive
            resource_id: resource
  wb:
    x-young-router-provider-auth:
      kind: workbuddy_login
      credential_ref: wb-account
""",
            encoding="utf-8",
        )
        self._set_env(**{
            "LITELLM_CONFIG_FILE": str(self.config),
            RELAY_NEGATIVE_BALANCE_INTERVAL_KEY: "5",
        })
        self.addCleanup(self._restore_env)

    def tearDown(self) -> None:
        relay_balance.clear_cache()
        self.tempdir.cleanup()

    def _set_env(self, **values: str) -> None:
        self.env = getattr(self, "env", {})
        for key, value in values.items():
            self.env.setdefault(key, os.environ.get(key))
            os.environ[key] = value

    def _restore_env(self) -> None:
        for key, value in getattr(self, "env", {}).items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def _write_accounts(
        self,
        *,
        negative_observed: str | None,
        positive: float = 1.0,
        negative: float = -1.0,
        resources: list[dict] | None = None,
        groups: list[dict] | None = None,
    ) -> None:
        self.accounts.write_text(
            json.dumps(
                {
                    "version": 1,
                    "accounts": [
                        {
                            "id": "account-negative",
                            "balance": negative,
                            "balance_observed_at": negative_observed,
                            "resources": resources or [],
                            "groups": groups or [],
                        },
                        {
                            "id": "account-positive",
                            "balance": positive,
                            "balance_observed_at": negative_observed,
                        },
                    ],
                }
            ),
            encoding="utf-8",
        )
        relay_balance.clear_cache()

    def _write_credits(
        self,
        *,
        observed_at: str | None,
        total: float | None = 0.0,
        unlimited: bool = False,
        state: str = "signed-in",
        rates: dict[str, float] | None = None,
    ) -> None:
        credits = {"unlimited": True} if unlimited else (
            {"total": total} if total is not None else {"unavailable": True}
        )
        document = {
            "version": 1,
            "accounts": {
                "workbuddy": {
                    "auth_kind": "workbuddy_login",
                    "state": state,
                    "credits": credits,
                    "credits_observed_at": observed_at or "",
                    "rates": rates or {},
                    "rates_observed_at": observed_at or "",
                }
            },
        }
        self.accounts.with_name("account-credits.json").write_text(
            json.dumps(document), encoding="utf-8"
        )
        relay_balance.clear_cache()

    @staticmethod
    def _fresh() -> str:
        return (datetime.now(timezone.utc) - timedelta(seconds=30)).isoformat().replace("+00:00", "Z")

    @staticmethod
    def _deployment(
        key_id: str,
        *,
        provider: str = "relay",
        model: str | None = None,
        order_mode: str | None = None,
        order: float | None = None,
    ) -> dict:
        params = {"model": model} if model is not None else {}
        info = {
            "provider": provider,
            "x-young-router-provider-key-id": key_id,
        }
        if order_mode is not None:
            info["x-young-router-order-mode"] = order_mode
        if order is not None:
            info["order"] = order
        return {"litellm_params": params, "model_info": info}

    def test_only_fresh_negative_balance_is_filtered(self) -> None:
        observed = (datetime.now(timezone.utc) - timedelta(seconds=30)).isoformat().replace("+00:00", "Z")
        self._write_accounts(negative_observed=observed)
        negative = self._deployment("slot-negative")
        positive = self._deployment("slot-positive")
        ordinary = {"model_info": {"provider": "other"}}

        self.assertEqual(
            [positive, ordinary],
            relay_balance.filter_deployments([negative, positive, ordinary]),
        )

    def test_expired_or_missing_observation_keeps_route_eligible(self) -> None:
        expired = (datetime.now(timezone.utc) - timedelta(minutes=6)).isoformat().replace("+00:00", "Z")
        self._write_accounts(negative_observed=expired)
        negative = self._deployment("slot-negative")
        self.assertEqual([negative], relay_balance.filter_deployments([negative]))

        self._write_accounts(negative_observed=None)
        self.assertEqual([negative], relay_balance.filter_deployments([negative]))

    def test_custom_interval_controls_negative_balance_expiry(self) -> None:
        now = datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc)
        negative = self._deployment("slot-negative")
        for interval, age, blocked in ((10, 7, True), (3, 4, False), (10, 10, False)):
            with self.subTest(interval=interval, age=age):
                self._set_env(**{RELAY_NEGATIVE_BALANCE_INTERVAL_KEY: str(interval)})
                self._write_accounts(negative_observed=(now - timedelta(minutes=age)).isoformat())
                with mock.patch.object(relay_balance, "datetime") as clock:
                    clock.now.return_value = now
                    self.assertEqual(
                        [] if blocked else [negative],
                        relay_balance.filter_deployments([negative]),
                    )

    def test_unreadable_documents_fail_open(self) -> None:
        self.accounts.write_text("not-json", encoding="utf-8")
        relay_balance.clear_cache()
        negative = self._deployment("slot-negative")
        self.assertEqual([negative], relay_balance.filter_deployments([negative]))

    def test_zero_balance_is_filtered(self) -> None:
        self._write_accounts(negative_observed=self._fresh(), negative=0.0)
        blocked = self._deployment("slot-negative")
        positive = self._deployment("slot-positive")
        self.assertEqual([positive], relay_balance.filter_deployments([blocked, positive]))

    def test_zero_multiplier_relay_group_keeps_its_routes(self) -> None:
        self._write_accounts(
            negative_observed=self._fresh(),
            resources=[{"id": "resource", "group_id": "free"}],
            groups=[{"id": "free", "multiplier": 0.0}],
        )
        free = self._deployment("slot-negative")
        self.assertEqual([free], relay_balance.filter_deployments([free]))

    def test_a_route_following_a_zero_multiplier_is_kept(self) -> None:
        self._write_accounts(negative_observed=self._fresh())
        free = self._deployment("slot-negative", order_mode="relay_multiplier", order=0.0)
        manual_zero = self._deployment("slot-negative")
        self.assertEqual([free], relay_balance.filter_deployments([free, manual_zero]))

    def test_managed_zero_credit_filters_only_priced_routes(self) -> None:
        self._write_accounts(negative_observed=self._fresh())
        self._write_credits(
            observed_at=self._fresh(),
            rates={"glm-5.4": 0.69, "free-model": 0.0},
        )
        priced = self._deployment("slot", provider="wb", model="openai/glm-5.4")
        free = self._deployment("slot", provider="wb", model="openai/free-model")
        unpriced = self._deployment("slot", provider="wb", model="openai/unlisted")
        for index, row in enumerate((priced, free, unpriced)):
            row["model_info"]["id"] = f"route-{index}"
        self.assertEqual(
            [free],
            relay_balance.filter_deployments([priced, free, unpriced]),
        )
        self.assertEqual(
            {"route-0", "route-2"},
            relay_balance.blocked_deployment_ids(lambda: [priced, free, unpriced]),
        )

    def test_a_route_following_a_zero_rate_is_kept_without_a_catalog(self) -> None:
        self._write_accounts(negative_observed=self._fresh())
        self._write_credits(observed_at=self._fresh())
        free = self._deployment(
            "slot", provider="wb", model="openai/glm-5.4",
            order_mode="relay_multiplier", order=0.0,
        )
        self.assertEqual([free], relay_balance.filter_deployments([free]))

    def test_expired_managed_credit_keeps_routes_eligible(self) -> None:
        expired = (datetime.now(timezone.utc) - timedelta(minutes=6)).isoformat().replace("+00:00", "Z")
        self._write_accounts(negative_observed=self._fresh())
        self._write_credits(observed_at=expired)
        priced = self._deployment("slot", provider="wb", model="openai/glm-5.4")
        self.assertEqual([priced], relay_balance.filter_deployments([priced]))

    def test_an_unlimited_or_unstated_credit_never_blocks(self) -> None:
        self._write_accounts(negative_observed=self._fresh())
        priced = self._deployment("slot", provider="wb", model="openai/glm-5.4")
        self._write_credits(observed_at=self._fresh(), unlimited=True)
        self.assertEqual([priced], relay_balance.filter_deployments([priced]))
        self._write_credits(observed_at=self._fresh(), total=None)
        self.assertEqual([priced], relay_balance.filter_deployments([priced]))

    def test_a_signed_out_account_never_blocks(self) -> None:
        self._write_accounts(negative_observed=self._fresh())
        self._write_credits(observed_at=self._fresh(), state="signed-out")
        priced = self._deployment("slot", provider="wb", model="openai/glm-5.4")
        self.assertEqual([priced], relay_balance.filter_deployments([priced]))

    def test_unreadable_managed_credit_document_fails_open(self) -> None:
        self._write_accounts(negative_observed=self._fresh())
        self.accounts.with_name("account-credits.json").write_text("not-json", encoding="utf-8")
        relay_balance.clear_cache()
        priced = self._deployment("slot", provider="wb", model="openai/glm-5.4")
        self.assertEqual([priced], relay_balance.filter_deployments([priced]))

    def test_real_router_excludes_negative_balance_before_tier_selection(self) -> None:
        self._write_accounts(negative_observed=datetime.now(timezone.utc).isoformat())
        result = subprocess.run(
            [os.environ.get("LITELLM_TEST_PYTHON") or sys.executable, "-c", textwrap.dedent('''
                import asyncio
                from unittest.mock import patch
                import litellm
                from litellm import Router
                from litellm.types.router import RouterRateLimitError
                from young_router.proxy.patches import _install_relay_balance_selection_patch

                _install_relay_balance_selection_patch()
                router = Router(model_list=[
                    {
                        "model_name": "group",
                        "litellm_params": {"model": "openai/gpt-4o", "api_key": "sk-replace-example", "order": order},
                        "model_info": {"id": route, "provider": "relay", "x-young-router-provider-key-id": slot},
                    }
                    for order, route, slot in (
                        (0, "negative", "slot-negative"),
                        (1, "healthy", "slot-positive"),
                        (2, "excluded", "slot-positive"),
                    )
                ], num_retries=0)
                request = {
                    "messages": [{"role": "user", "content": "test"}],
                    "_excluded_deployment_ids": ["excluded"],
                    "disable_fallbacks": True,
                }

                def completion(**kwargs):
                    return litellm.ModelResponse(id=kwargs["model_info"]["id"])

                async def acompletion(**kwargs):
                    return completion(**kwargs)

                async def main():
                    with patch.object(litellm, "completion", completion), patch.object(litellm, "acompletion", acompletion):
                        assert router.completion(model="group", **request).id == "healthy"
                        assert (await router.acompletion(model="group", **request)).id == "healthy"
                        for call in (router.completion, router.acompletion):
                            for model in ("negative", "excluded"):
                                try:
                                    response = call(model=model, **request)
                                    if asyncio.iscoroutine(response):
                                        await response
                                except RouterRateLimitError:
                                    continue
                                raise AssertionError(f"{call.__name__} dispatched excluded ID {model}")

                asyncio.run(main())
                ''')],
            cwd=Path(__file__).resolve().parents[1],
            env={**os.environ, "LITELLM_LOCAL_MODEL_COST_MAP": "True"},
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
