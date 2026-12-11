"""One route's user note through the staged configuration.

The note is the user's own text about a line: it says what the route is for
("cheap first, opened in January"), and nothing in the router reads it.  Two
things therefore have to hold.  It comes back exactly as written — a note the
writer reworded, trimmed, or stringified would be the app editing the user's
writing — and a route that states none writes none, so an unrelated Apply does
not add an empty note to every line of the file.
"""

from __future__ import annotations

from pathlib import Path
import tempfile
import textwrap
import unittest

import yaml

from young_router.config.schema import MODEL_NOTE_KEY, MODEL_NOTE_MAX_CHARS
from young_router.core.domains import DomainError
from young_router.core.domains.providers_models import ProvidersModelsDomain


ROUTE_CONFIG = """
providers:
  primary:
    api_base: "https://example.test/v1"
    api_keys:
      - name: default
        value: "replace-me-secret"
model_list:
  - model_name: sol
    litellm_params:
      model: openai/sol
      api_base: "https://example.test/v1"
      api_key: "replace-me-secret"
      order: 1
    model_info:
      id: "00000001"
      provider: primary
  - model_name: sol
    litellm_params:
      model: openai/sol-backup
      api_base: "https://example.test/v1"
      api_key: "replace-me-secret"
      order: 2
    model_info:
      id: "00000002"
      provider: primary
"""


class RouteNoteConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "config.yaml"
        self.path.write_text(textwrap.dedent(ROUTE_CONFIG).lstrip(), encoding="utf-8")
        self.domain = ProvidersModelsDomain(self.path)

    def model(self, domain: ProvidersModelsDomain, deployment_id: str) -> dict:
        return next(
            model
            for provider in domain.snapshot()["providers"]
            for model in provider["models"]
            if model["deployment_id"] == deployment_id
        )

    def patch(self, note: object) -> None:
        self.domain.dispatch(
            "model.patch",
            {
                "provider_id": "primary",
                "model_id": "00000001",
                "changes": {"note": note},
            },
        )

    def entry(self, deployment_id: str) -> dict:
        document = yaml.safe_load(self.path.read_text(encoding="utf-8"))
        return next(
            entry
            for entry in document["model_list"]
            if entry["model_info"]["id"] == deployment_id
        )

    def test_a_route_that_states_no_note_writes_none(self) -> None:
        self.assertEqual("", self.model(self.domain, "00000001")["note"])

        self.domain.apply()

        self.assertNotIn(MODEL_NOTE_KEY, self.entry("00000001")["model_info"])

    def test_the_note_survives_a_save_and_a_reload_unchanged(self) -> None:
        # Leading and trailing whitespace and a line break are the user's own
        # layout: the writer keeps them, because the field is the only copy.
        written = "  第一条备份线路\n2026-01 开通  "
        self.patch(written)
        self.domain.apply()

        self.assertEqual(written, self.entry("00000001")["model_info"][MODEL_NOTE_KEY])
        reloaded = ProvidersModelsDomain(self.path)
        self.assertEqual(written, self.model(reloaded, "00000001")["note"])
        # The peer route is a different line and keeps no note of its own.
        self.assertEqual("", self.model(reloaded, "00000002")["note"])

    def test_clearing_the_note_removes_the_key(self) -> None:
        self.patch("第一条")
        self.domain.apply()
        self.patch("")
        self.domain.apply()

        self.assertNotIn(MODEL_NOTE_KEY, self.entry("00000001")["model_info"])
        self.assertEqual("", self.model(self.domain, "00000001")["note"])

    def test_a_note_that_is_only_whitespace_clears_it(self) -> None:
        self.patch("第一条")
        self.domain.apply()
        self.patch("   \n  ")
        self.domain.apply()

        self.assertNotIn(MODEL_NOTE_KEY, self.entry("00000001")["model_info"])

    def test_text_that_is_not_a_string_is_refused_instead_of_stringified(self) -> None:
        # A reload that turned ``2026-01`` into a date and wrote the date back
        # would be rewriting the user's note; the write refuses it instead.
        with self.assertRaises(DomainError):
            self.patch(20260101)
        with self.assertRaises(DomainError):
            self.patch(["a", "b"])

    def test_a_note_over_the_ceiling_is_refused_not_truncated(self) -> None:
        with self.assertRaises(DomainError):
            self.patch("x" * (MODEL_NOTE_MAX_CHARS + 1))
        # The ceiling itself is a stated note and is written whole.
        self.patch("y" * MODEL_NOTE_MAX_CHARS)
        self.domain.apply()
        self.assertEqual(
            "y" * MODEL_NOTE_MAX_CHARS,
            self.entry("00000001")["model_info"][MODEL_NOTE_KEY],
        )


class RouteNoteSchemaTests(unittest.TestCase):
    def test_a_stored_note_loads_as_text(self) -> None:
        from young_router.config import schema

        loaded = schema.load_yaml_text(
            "model_list:\n"
            "  - model_name: chat\n"
            "    model_info:\n"
            "      x-young-router-note: |\n"
            "        两行\n"
            "        备注\n",
            Path("config.yaml"),
        )

        self.assertEqual(
            "两行\n备注\n",
            loaded["model_list"][0]["model_info"][MODEL_NOTE_KEY],
        )

    def test_a_stored_note_that_is_not_text_is_refused(self) -> None:
        from young_router.config import schema

        with self.assertRaisesRegex(ValueError, "must be text"):
            schema.load_yaml_text(
                "model_list:\n"
                "  - model_name: chat\n"
                "    model_info:\n"
                "      x-young-router-note: 20260101\n",
                Path("config.yaml"),
            )


if __name__ == "__main__":
    unittest.main()
