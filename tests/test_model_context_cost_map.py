"""The cost map is read from LiteLLM's package, not by importing LiteLLM.

Core asks that table two questions -- the context window of a model no profile
knows (``_litellm_record``) and whether a name is an image generator
(``litellm_mode``).  It used to answer them by importing all of LiteLLM, which
measured 2.7 s and a 244 MB resident peak the first time a window drew a route
the public catalogs did not cover.

What these tests pin is that the answers did not change with the source: the
file's rows are the rows ``litellm.model_cost`` holds, the readers work with
LiteLLM made unimportable, and an install whose map LiteLLM would fetch from the
network still goes through LiteLLM instead of guessing from a stale file.
"""

from __future__ import annotations

import builtins
import os
import sys
import unittest
from unittest import mock

from young_router.core import model_contexts


class CostMapSourceTests(unittest.TestCase):
    def setUp(self) -> None:
        # The cache is module state so that a warm Core never re-reads 3 MB per
        # lookup; a test that changes where the map comes from clears it.
        self._saved = model_contexts._packaged_cost_map
        model_contexts._packaged_cost_map = False
        self.addCleanup(self._restore)

    def _restore(self) -> None:
        model_contexts._packaged_cost_map = self._saved

    def _local_map(self) -> dict[str, object]:
        with mock.patch.dict(os.environ, {"LITELLM_LOCAL_MODEL_COST_MAP": "true"}):
            model_contexts._packaged_cost_map = False
            cost_map = model_contexts._cost_map()
        self.assertIsNotNone(cost_map, "the installed LiteLLM ships no readable cost map")
        return cost_map

    def test_the_file_answers_what_litellm_would_answer(self) -> None:
        """Every row of ``litellm.model_cost`` agrees with the file, field by field."""

        try:
            import litellm
        except Exception as error:  # pragma: no cover - a host without LiteLLM
            self.skipTest(f"LiteLLM is not importable here: {error}")
        cost_map = self._local_map()
        litellm_map = getattr(litellm, "model_cost", None)
        self.assertIsInstance(litellm_map, dict)
        fields = ("max_input_tokens", "max_tokens", "mode")
        mismatched = []
        for model_id, row in litellm_map.items():
            if not isinstance(row, dict):
                continue
            local = cost_map.get(model_id)
            for field in fields:
                if not isinstance(local, dict) or local.get(field) != row.get(field):
                    mismatched.append((model_id, field))
                    break
        self.assertEqual([], mismatched[:5], f"{len(mismatched)} rows disagree with the file")

    def test_the_readers_answer_with_litellm_unimportable(self) -> None:
        """Core can answer both questions on a host where importing LiteLLM fails."""

        with mock.patch.dict(os.environ, {"LITELLM_LOCAL_MODEL_COST_MAP": "true"}):
            model_contexts._packaged_cost_map = False
            with mock.patch.dict(sys.modules, {"litellm": None}):
                record = model_contexts._litellm_record(["gpt-4o-mini"])
                mode = model_contexts.litellm_mode(["gpt-image-1"])
        self.assertIsNotNone(record, "the file states a window for gpt-4o-mini")
        self.assertEqual("litellm", record.get("source"))
        self.assertEqual("image_generation", mode)

    def test_the_shipped_map_reads_the_next_nano_banana(self) -> None:
        """The map stops at ``-2.1``; the route asked for ``-3`` is the same model."""

        with mock.patch.dict(os.environ, {"LITELLM_LOCAL_MODEL_COST_MAP": "true"}), \
                mock.patch.dict(sys.modules, {"litellm": None}):
            model_contexts._packaged_cost_map = False
            cost_map = model_contexts._cost_map()
            mode = model_contexts.litellm_mode("gemini-nano-banana-3")
        self.assertIsNotNone(cost_map)
        row = cost_map.get("gemini-nano-banana-2.1")
        if not isinstance(row, dict):
            self.skipTest("the installed cost map no longer carries nano-banana-2.1")
        self.assertEqual("image_generation", row.get("mode"))
        self.assertEqual("image_generation", mode)

    def test_a_loaded_litellm_map_is_the_live_one(self) -> None:
        """A runtime already in this process is what the answers come from."""

        fake_litellm = mock.Mock()
        fake_litellm.model_cost = {"model-under-test": {"max_input_tokens": 128_000, "mode": "chat"}}
        with mock.patch.dict(os.environ, {"LITELLM_LOCAL_MODEL_COST_MAP": "true"}):
            model_contexts._packaged_cost_map = False
            with mock.patch.dict(sys.modules, {"litellm": fake_litellm}):
                record = model_contexts._litellm_record(["model-under-test"])
        self.assertEqual(128_000, record["context_window"])
        self.assertEqual("litellm", record["source"])

    def test_an_unpinned_install_still_imports_the_runtime(self) -> None:
        """Nothing local to read and nothing loaded: LiteLLM is the source."""

        fake_litellm = mock.Mock()
        fake_litellm.model_cost = {"model-under-test": {"max_input_tokens": 256_000}}
        real_import = builtins.__import__

        def fake_import(name: str, *args: object, **kwargs: object) -> object:
            if name == "litellm":
                return fake_litellm
            return real_import(name, *args, **kwargs)

        with mock.patch.dict(os.environ, {"LITELLM_LOCAL_MODEL_COST_MAP": "", "LITELLM_OFFLINE_MODE": ""}), \
                mock.patch.dict(sys.modules), \
                mock.patch("builtins.__import__", side_effect=fake_import):
            sys.modules.pop("litellm", None)
            model_contexts._packaged_cost_map = False
            record = model_contexts._litellm_record(["model-under-test"])
        self.assertEqual(256_000, record["context_window"])


class ModeFamilyTests(unittest.TestCase):
    """A version bump is not a new modality.

    LiteLLM 1.113.2 states ``gemini-nano-banana-2.1`` as ``image_generation``
    and carries no row for ``gemini-nano-banana-3``.  Read by exact spelling
    only, the newer edition fell through as a chat route in the provider pane,
    the Images probe and every client picker; the family is what the table
    already answered.
    """

    def _mode(self, rows: dict[str, object], model_ids: object) -> str | None:
        with mock.patch.object(model_contexts, "_cost_map", return_value=rows):
            return model_contexts.litellm_mode(model_ids)  # type: ignore[arg-type]

    def test_a_version_the_map_has_not_caught_up_with_answers_its_family(self) -> None:
        rows = {"gemini-nano-banana-2.1": {"mode": "image_generation"}}
        self.assertEqual("image_generation", self._mode(rows, "gemini-nano-banana-3"))
        self.assertEqual(
            "image_generation", self._mode(rows, ["openai/gemini-nano-banana-3"])
        )
        # A provider prefix is the transport, not the model.
        self.assertEqual(
            "image_generation", self._mode(rows, "openrouter/google/gemini-nano-banana-3")
        )

    def test_a_relay_s_short_spelling_answers_through_the_same_family(self) -> None:
        """``nano-banana-3`` is the id a station serves the family under."""

        rows = {"fal_ai/google/nano-banana-2.1": {"mode": "image_generation"}}
        self.assertEqual("image_generation", self._mode(rows, "nano-banana-3"))
        self.assertEqual("image_generation", self._mode(rows, "openai/nano-banana-3"))

    def test_the_ids_own_row_wins_over_its_family(self) -> None:
        rows = {
            "acme-cog-2": {"mode": "image_generation"},
            "acme-cog-3": {"mode": "chat"},
        }
        self.assertEqual("chat", self._mode(rows, "acme-cog-3"))

    def test_a_family_the_map_states_two_ways_answers_nothing(self) -> None:
        """One row calling it chat and one calling it a generator is no answer."""

        rows = {
            "acme-cog-2": {"mode": "image_generation"},
            "acme/cog-3": {"mode": "chat"},
        }
        self.assertIsNone(self._mode(rows, "acme-cog-9"))

    def test_a_renamed_edition_is_its_own_family(self) -> None:
        rows = {"gemini-nano-banana-2.1": {"mode": "image_generation"}}
        self.assertIsNone(self._mode(rows, "gemini-nano-banana-3-pro"))

    def test_an_endpoint_word_is_not_a_model_family(self) -> None:
        """``.../flux-2/edit`` must not make every route named ``edit`` a generator."""

        rows = {"fal_ai/fal-ai/flux-2/edit": {"mode": "image_generation"}}
        self.assertEqual("image_generation", self._mode(rows, "flux-3/edit"))
        self.assertIsNone(self._mode(rows, "edit"))

    def test_a_video_family_answers_its_next_edition_too(self) -> None:
        rows = {"sora-2": {"mode": "video_generation"}}
        self.assertEqual("video_generation", self._mode(rows, "sora-3"))

    def test_a_provider_prefixed_video_model_is_still_recognized(self) -> None:
        # Public aliases may prepend an arbitrary route label to the upstream
        # family name, for example C4-seedance2.6flash-C.
        self.assertTrue(
            model_contexts._name_states_video_generation("C4-seedance2.6flash-C")
        )
        self.assertTrue(
            model_contexts._name_states_video_generation("seedance-2.6-flash(720p)")
        )
        for name in ("kk-muse-10s", "kk-muse-30s", "kk-muse-60s"):
            with self.subTest(name=name):
                self.assertTrue(model_contexts._name_states_video_generation(name))
        for name in (
            "MF-MuseVideo2",
            "ME-MiniMax-H3-2K",
            "RB-MiniMax-H3-768P-15S",
            "minimax-h3(768p)",
        ):
            with self.subTest(name=name):
                self.assertTrue(model_contexts._name_states_video_generation(name))
        self.assertFalse(
            model_contexts._name_states_video_generation("MF-MuseImage2")
        )

    def test_camel_case_model_names_keep_their_declared_media_family(self) -> None:
        registry = model_contexts.ModelContextRegistry()
        self.assertTrue(registry.states_image_generation(["MF-MuseImage2"]))
        self.assertFalse(registry.states_video_generation(["MF-MuseImage2"]))
        self.assertTrue(registry.states_video_generation(["MF-MuseVideo2"]))
        self.assertTrue(
            registry.states_audio_generation(["MF-SeedAudio-1.5-Video"])
        )
        with mock.patch.object(
            model_contexts, "_cost_map", return_value={"vendor-audio": {"mode": "audio_generation"}}
        ):
            self.assertTrue(registry.states_audio_generation(["vendor-audio"]))

    def test_a_tail_that_starts_at_a_version_names_no_family(self) -> None:
        """``.../v2/pro`` is a statement about that edition, not about ``v5-pro``."""

        rows = {
            "fal_ai/fal-ai/kling-video/ai-avatar/v2/pro": {"mode": "video_generation"}
        }
        self.assertEqual(
            "video_generation", self._mode(rows, "kling-video-ai-avatar-3-pro")
        )
        self.assertIsNone(self._mode(rows, "v5-pro"))
        self.assertIsNone(self._mode(rows, "v5-turbo"))

    def test_a_row_without_a_mode_does_not_join_the_family(self) -> None:
        """A registration entry carries flags, not a modality."""

        rows = {
            "gemini-nano-banana-2.1": {"mode": "image_generation"},
            "gemini-nano-banana-3": {"supports_reasoning": True},
        }
        self.assertEqual("image_generation", self._mode(rows, "gemini-nano-banana-3"))


if __name__ == "__main__":
    unittest.main()
