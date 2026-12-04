"""Focused coverage for the Antigravity external-settings domain."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from young_router.core.domains.antigravity import AntigravitySettingsDomain
from young_router.core.protocol import validate_method_result
from young_router.core.service import CoreStore


def _config(root: Path) -> Path:
    path = root / "config.yaml"
    path.write_text(
        """
general_settings:
  master_key: sk-local-test
model_list:
  - model_name: chat-model
    litellm_params:
      model: openai/chat-model
      api_key: upstream
    model_info:
      provider: openai
  - model_name: second-model
    litellm_params:
      model: openai/second-model
      api_key: upstream
    model_info:
      provider: openai
""".lstrip(),
        encoding="utf-8",
    )
    return path


def _domain(root: Path, **kwargs) -> AntigravitySettingsDomain:
    return AntigravitySettingsDomain(
        _config(root),
        settings_path=root / "home" / ".gemini" / "config" / "config.json",
        runtime_root=root / "state",
        **kwargs,
    )


class AntigravityDomainTests(unittest.TestCase):
    def test_use_local_api_writes_the_gateway_document(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            domain = _domain(root)
            domain.dispatch("use_local_api")
            self.assertTrue(domain.snapshot()["uses_yrapi_api"])
            domain.apply()

            path = root / "home" / ".gemini" / "config" / "config.json"
            value = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(
                value["gateway"],
                {
                    "enabled": True,
                    "url": "http://127.0.0.1:12390",
                    "apiKey": "sk-local-test",
                    "wireProtocol": "openai",
                },
            )
            self.assertEqual(
                value["models"]["listSource"],
                "http://127.0.0.1:12390/v1/models?format=antigravity",
            )
            self.assertEqual(value["models"]["defaultModelId"], "chat-model")
            self.assertFalse((root / "home" / ".antigravity" / "settings.json").exists())

            # A fresh domain (a Core restart) reads the same identity.
            self.assertTrue(_domain(root).snapshot()["uses_yrapi_api"])

    def test_leave_restores_a_previous_gateway_and_removes_the_created_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            primary = root / "home" / ".gemini" / "config" / "config.json"
            primary.parent.mkdir(parents=True)
            previous = {
                "theme": "dark",
                "gateway": {
                    "enabled": True,
                    "url": "https://corp.example",
                    "apiKey": "corp-key",
                    "wireProtocol": "genai",
                },
                "models": {"defaultModelId": "corp-model", "list": [{"modelId": "corp-model"}]},
            }
            primary.write_text(json.dumps(previous), encoding="utf-8")

            domain = _domain(root)
            domain.dispatch("use_local_api")
            domain.apply()

            domain.dispatch("leave_local_api")
            domain.apply()
            self.assertEqual(json.loads(primary.read_text(encoding="utf-8")), previous)
            self.assertFalse((root / "home" / ".antigravity" / "settings.json").exists())
            self.assertFalse(domain.snapshot()["uses_yrapi_api"])

    def test_apply_refuses_an_external_change(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            domain = _domain(root)
            primary = root / "home" / ".gemini" / "config" / "config.json"
            primary.parent.mkdir(parents=True)
            primary.write_text("{}\n", encoding="utf-8")
            domain = _domain(root)
            domain.dispatch("set_raw", {"document": "config", "text": '{"theme": "light"}\n'})
            primary.write_text('{"theme": "dark"}\n', encoding="utf-8")
            with self.assertRaises(Exception):
                domain.apply()

    def test_malformed_json_is_refused_before_it_is_written(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            domain = _domain(root)
            domain.dispatch("set_raw", {"document": "config", "text": "{not json"})
            validation = domain.validate()
            self.assertFalse(validation["valid"])
            with self.assertRaises(Exception):
                domain.apply()

    def test_the_core_editor_contract_owns_one_document(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            domain = _domain(root)
            store = CoreStore(metadata_path=root / "metadata.json", domains=[domain])
            listing = store.client_files()
            validate_method_result("files", listing)
            self.assertEqual(
                {row["document"] for row in listing["files"]},
                {"config"},
            )
            self.assertTrue(all(row["client"] == "antigravity" for row in listing["files"]))
            with self.assertRaises(Exception):
                store.editor_document("antigravity", "legacy")
            editor = store.editor_document("antigravity", "config")
            staged = store.stage_editor_text(
                "antigravity",
                "config",
                '{"theme": "dark"}\n',
                revision=editor["revision"],
            )
            self.assertEqual(staged["baseline"], "")
            store.apply(domains=["antigravity"], revision=staged["revision"])
            self.assertEqual(
                (root / "home" / ".gemini" / "config" / "config.json").read_text(encoding="utf-8"),
                '{"theme": "dark"}\n',
            )


if __name__ == "__main__":
    unittest.main()
