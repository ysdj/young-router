"""Focused coverage for Antigravity's gateway catalog spelling."""

from __future__ import annotations

import unittest
from unittest import mock

from young_router.antigravity_catalog import (
    MAX_CATALOG_ENTRIES,
    catalog_entries,
    catalog_url,
    default_model_id,
    gateway_origin,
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

    def reasoning_for(self, name: str) -> ReasoningCapability | None:
        levels = self.levels.get(name)
        if not levels:
            return None
        return ReasoningCapability(
            reasoning=True,
            supported_levels=tuple(levels),
            default_level="medium",
        )

    def reasoning_for_model_id(self, name: str) -> ReasoningCapability | None:
        return None


class AntigravityCatalogTests(unittest.TestCase):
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
        entries = catalog_entries(["m1"], registry=registry)
        self.assertEqual(
            [entry["modelId"] for entry in entries],
            ["m1:low", "m1:medium", "m1:high", "m1:max"],
        )
        self.assertEqual(entries[1]["displayName"], "m1 (Medium)")
        self.assertEqual(entries[1]["maxTokens"], 1_000_000)
        self.assertTrue(entries[1]["supportsThinking"])
        self.assertEqual(default_model_id(["m1"], registry=registry), "m1:medium")

    def test_a_route_with_one_declared_level_still_offers_the_top(self) -> None:
        registry = _Registry(levels={"m1": ("high",)})
        entries = catalog_entries(["m1"], registry=registry)
        # The shared ladder tops a thinking route out at max; the route's own
        # request path clamps both to the level it maps.
        self.assertEqual([entry["modelId"] for entry in entries], ["m1:high", "m1:max"])
        self.assertTrue(entries[0]["supportsThinking"])

    def test_a_long_roster_lists_models_plain_when_levels_do_not_fit(self) -> None:
        names = [f"model-{index:02d}" for index in range(40)]
        registry = _Registry(levels={name: ("low", "medium", "high") for name in names})
        entries = catalog_entries(names, registry=registry)
        self.assertEqual(len(entries), MAX_CATALOG_ENTRIES)
        # With no room for a second level, a model is listed by its plain id:
        # a lone ``(Low)`` row would look like an effort menu but offer none.
        self.assertTrue(all(":" not in str(entry["modelId"]) for entry in entries))
        ids = [str(entry["modelId"]) for entry in entries]
        self.assertEqual(len(ids), len(set(ids)))

    def test_every_model_gets_two_levels_before_any_third(self) -> None:
        names = [f"model-{index:02d}" for index in range(14)]
        registry = _Registry(levels={name: ("low", "medium", "high", "xhigh", "max") for name in names})
        entries = catalog_entries(names, registry=registry)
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

    def test_listing_facts_win_over_a_stale_registry(self) -> None:
        registry = _Registry(
            levels={"m1": ("low", "medium", "high")},
            windows={"m1": 900_000},
        )
        entries = catalog_entries(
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
            ["m1:low", "m1:high", "m1:max"],
        )
        self.assertEqual(entries[0]["maxTokens"], 500_000)
        self.assertEqual(entries[0]["maxOutputTokens"], 12_345)
        self.assertNotIn("m1:medium", {entry["modelId"] for entry in entries})
        self.assertTrue(entries[0]["supportsImages"])

    def test_a_generator_is_not_a_conversation_choice(self) -> None:
        registry = _Registry()
        with mock.patch(
            "young_router.antigravity_catalog.route_serves_only_generation",
            side_effect=lambda name, registry=None: name == "image-model",
        ):
            entries = catalog_entries(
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


if __name__ == "__main__":
    unittest.main()
