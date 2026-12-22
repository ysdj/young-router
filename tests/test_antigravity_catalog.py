"""Focused coverage for Antigravity's two catalog shapes and their spelling."""

from __future__ import annotations

import unittest
from unittest import mock

from young_router.antigravity_catalog import (
    MAX_CATALOG_ENTRIES,
    bridge_entries,
    catalog_url,
    default_model_id,
    gateway_entries,
    gateway_origin,
    listing_facts,
    split_model_id,
)
from young_router.core.model_contexts import ContextRecord, ReasoningCapability


class _Registry:
    def __init__(self, windows=None, levels=None):
        self.windows = windows or {}
        self.levels = levels or {}

    def record_for(self, name: str) -> ContextRecord:
        window = int(self.windows.get(name, 200_000))
        return ContextRecord(context_window=window, max_context_window=window)

    def catalog_reasoning_for(self, name: str) -> ReasoningCapability:
        levels = self.levels.get(name)
        if not levels:
            return ReasoningCapability(False, ("none",), "none")
        return ReasoningCapability(
            reasoning=True,
            supported_levels=tuple(levels),
            default_level="medium",
        )

class GatewayCatalogTests(unittest.TestCase):
    def test_url_helpers_state_the_gateway_origin_and_catalog_address(self) -> None:
        self.assertEqual(
            gateway_origin("http://127.0.0.1:12390/v1"),
            "http://127.0.0.1:12390",
        )
        self.assertEqual(
            catalog_url("http://127.0.0.1:12390/v1"),
            "http://127.0.0.1:12390/v1/models?format=antigravity",
        )

    def test_a_reasoning_route_is_listed_once_per_level(self) -> None:
        registry = _Registry(
            windows={"m1": 1_000_000},
            levels={"m1": ("low", "medium", "high")},
        )
        entries = gateway_entries(["m1"], registry=registry)
        self.assertEqual(
            [entry["modelId"] for entry in entries],
            ["m1:low", "m1:medium", "m1:high"],
        )
        self.assertEqual(entries[1]["displayName"], "m1 (Medium)")
        # Antigravity reserves maxOutputTokens inside maxTokens; the route's
        # input window stays 1M after that allowance (32K default) is added.
        self.assertEqual(entries[1]["maxTokens"], 1_032_768)
        self.assertEqual(entries[1]["maxOutputTokens"], 32_768)
        self.assertEqual(
            entries[1]["maxTokens"] - entries[1]["maxOutputTokens"],
            1_000_000,
        )
        self.assertTrue(entries[1]["supportsThinking"])
        self.assertEqual(default_model_id(["m1"], registry=registry), "m1:medium")

    def test_a_route_with_one_declared_level_has_no_effort_menu(self) -> None:
        registry = _Registry(levels={"m1": ("high",)})
        entries = gateway_entries(["m1"], registry=registry)
        self.assertEqual([entry["modelId"] for entry in entries], ["m1"])
        self.assertTrue(entries[0]["supportsThinking"])

    def test_a_long_roster_lists_models_plain_when_levels_do_not_fit(self) -> None:
        names = [f"model-{index:02d}" for index in range(40)]
        registry = _Registry(levels={name: ("low", "medium", "high") for name in names})
        entries = gateway_entries(names, registry=registry)
        self.assertEqual(len(entries), MAX_CATALOG_ENTRIES)
        # With no room for a second level, a model is listed by its plain id:
        # a lone ``(Low)`` row would look like an effort menu but offer none.
        self.assertTrue(all(":" not in str(entry["modelId"]) for entry in entries))
        ids = [str(entry["modelId"]) for entry in entries]
        self.assertEqual(len(ids), len(set(ids)))

    def test_every_model_gets_two_levels_before_any_third(self) -> None:
        names = [f"model-{index:02d}" for index in range(14)]
        registry = _Registry(levels={name: ("low", "medium", "high", "xhigh", "max") for name in names})
        entries = gateway_entries(names, registry=registry)
        self.assertEqual(len(entries), MAX_CATALOG_ENTRIES)
        levels: dict[str, list[str]] = {name: [] for name in names}
        for entry in entries:
            model_id = str(entry["modelId"])
            base, _, level = model_id.rpartition(":")
            levels[base].append(level)
        self.assertEqual(set(levels), set(names))
        # 14 models * 2 = 28 places; the start model takes the remaining four
        # for its own ladder, and the last place gives one other a third level.
        self.assertTrue(all(len(value) >= 2 for value in levels.values()))
        self.assertEqual(len(levels[names[0]]), 5)
        self.assertEqual(sorted(len(value) for value in levels.values()), [2] * 12 + [3, 5])

    def test_exactly_the_limit_keeps_every_row(self) -> None:
        names = [f"model-{index}" for index in range(8)]
        registry = _Registry(levels={name: ("low", "medium", "high", "max") for name in names})
        self.assertEqual(len(bridge_entries(names, registry=registry)), MAX_CATALOG_ENTRIES)
        self.assertEqual(
            sorted(str(entry["modelId"]) for entry in gateway_entries(names, registry=registry)),
            sorted(str(entry["modelId"]) for entry in bridge_entries(names, registry=registry)),
        )

    def test_a_generator_is_not_a_conversation_choice(self) -> None:
        registry = _Registry()
        with mock.patch(
            "young_router.antigravity_catalog.route_serves_only_generation",
            side_effect=lambda name, registry=None: name == "image-model",
        ):
            entries = gateway_entries(
                ["chat-model", "image-model"],
                registry=registry,
            )
        self.assertEqual([entry["modelId"] for entry in entries], ["chat-model"])

    def test_a_suffix_only_splits_a_router_owned_name(self) -> None:
        self.assertEqual(split_model_id("m1:high", ["m1"]), ("m1", "high"))
        self.assertIsNone(split_model_id("m1:high", ["m2"]))
        # A real route that ends in a level wins over the suffix reading.
        self.assertIsNone(split_model_id("m1:high", ["m1", "m1:high"]))
        self.assertIsNone(split_model_id("m1", ["m1"]))
        # A public name that itself contains a colon wins over its tail.
        self.assertEqual(
            split_model_id("vendor:m1:low", ["vendor:m1"]),
            ("vendor:m1", "low"),
        )


class BridgeCatalogTests(unittest.TestCase):
    def test_every_route_and_level_is_published(self) -> None:
        names = [f"model-{index:02d}" for index in range(40)]
        registry = _Registry(levels={name: ("low", "medium", "high") for name in names})
        entries = bridge_entries(names, registry=registry)
        # The bridge is not a gateway catalog: nothing is cut at 32 entries.
        self.assertEqual(len(entries), 40 * 3)
        self.assertEqual({str(entry["modelId"]).rpartition(":")[0] for entry in entries}, set(names))

    def test_listing_facts_win_over_a_stale_registry(self) -> None:
        registry = _Registry(
            levels={"m1": ("low", "medium", "high")},
            windows={"m1": 900_000},
        )
        entries = bridge_entries(
            ["m1"],
            registry=registry,
            facts={
                "m1": {
                    "supported_levels": ("low", "high"),
                    "context_window": 500_000,
                    "max_output_tokens": 12_345,
                    "supports_images": True,
                }
            },
        )
        self.assertEqual(
            [entry["modelId"] for entry in entries],
            ["m1:low", "m1:high"],
        )
        self.assertEqual(entries[0]["maxTokens"], 512_345)
        self.assertEqual(entries[0]["maxOutputTokens"], 12_345)
        self.assertEqual(
            entries[0]["maxTokens"] - entries[0]["maxOutputTokens"],
            500_000,
        )
        self.assertNotIn("m1:medium", {entry["modelId"] for entry in entries})
        self.assertTrue(entries[0]["supportsImages"])

    def test_a_large_output_allowance_does_not_shrink_the_route_window(self) -> None:
        registry = _Registry(levels={"m1": ("low", "high")})
        entries = bridge_entries(
            ["m1"],
            registry=registry,
            facts={
                "m1": {
                    "supported_levels": ("low", "high"),
                    "context_window": 500_000,
                    "max_output_tokens": 393_216,
                }
            },
        )
        self.assertEqual(entries[0]["maxTokens"], 893_216)
        self.assertEqual(entries[0]["maxOutputTokens"], 393_216)
        self.assertEqual(
            entries[0]["maxTokens"] - entries[0]["maxOutputTokens"],
            500_000,
        )

    def test_bridge_and_gateway_agree_until_the_gateway_limit(self) -> None:
        names = ["m1", "m2"]
        registry = _Registry(levels={name: ("low", "medium") for name in names})
        self.assertEqual(
            [entry["modelId"] for entry in gateway_entries(names, registry=registry)],
            [entry["modelId"] for entry in bridge_entries(names, registry=registry)],
        )


class ListingFactsTests(unittest.TestCase):
    def test_listing_facts_read_the_authenticated_rows(self) -> None:
        facts = listing_facts(
            [
                {
                    "id": "m1",
                    "supported_efforts": ["Low", "high", "high"],
                    "context_window": 200_000,
                    "max_output_tokens": 8_192,
                    "supports_vision": True,
                },
                "not-a-row",
            ]
        )
        self.assertEqual(facts["m1"]["supported_levels"], ("low", "high"))
        self.assertEqual(facts["m1"]["context_window"], 200_000)
        self.assertEqual(facts["m1"]["max_output_tokens"], 8_192)
        self.assertTrue(facts["m1"]["supports_images"])


if __name__ == "__main__":
    unittest.main()
