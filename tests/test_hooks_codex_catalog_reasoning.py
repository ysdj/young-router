from __future__ import annotations

import json
import tempfile
from pathlib import Path

from hook_test_utils import HookTestCase, load_hook_module


def _provider_config(*routes: tuple[str, str]) -> str:
    """Render a minimal ``model_list`` from ``(public name, deployment)``."""

    lines = ["model_list:"]
    for public_name, deployment in routes:
        lines.extend(
            [
                f"  - model_name: {public_name}",
                "    litellm_params:",
                f"      model: {deployment}",
            ]
        )
    return "\n".join(lines) + "\n"


class CodexTranslatedCatalogTests(HookTestCase):
    """The catalog a Codex with no copy of this app discovers by itself.

    Codex asks ``<provider base_url>/models?client_version=`` and decodes the
    answer as its own catalog.  LiteLLM translates that from the listing rows:
    a model Codex's catalog names keeps Codex's entry, anything else is a
    fallback entry whose levels are its model group's
    ``supported_reasoning_efforts`` -- resolved through LiteLLM's cost map,
    which knows none of this router's relay names.  Those entries reached the
    picker with an empty level list, so the only choice it offered was the
    default "中" while ``/codex/models`` stated six levels for the same route.
    """

    def _runtime(self, records: dict, *routes: tuple[str, str]) -> Path:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        (root / "model-contexts.json").write_text(
            json.dumps({"records": records}),
            encoding="utf-8",
        )
        config = root / "config.yaml"
        config.write_text(_provider_config(*routes), encoding="utf-8")
        self.set_env("CODEX_HOME", str(root / "codex"))
        self.set_env("LITELLM_RUNTIME_ROOT", str(root))
        self.set_env("LITELLM_CONFIG_FILE", str(config))
        self.set_env("YOUNG_ROUTER_RUNTIME_SETTINGS_FILE", str(root / "runtime-settings.env"))
        return root

    def _install_patch(self, hooks) -> None:
        """Install the patch against the installed LiteLLM, then restore it."""

        from litellm.proxy.common_utils import codex_model_catalog

        previous = {
            name: getattr(codex_model_catalog, name)
            for name in ("codex_fallback_entry", "_entry", "_codex_can_drive")
            if hasattr(codex_model_catalog, name)
        }

        def restore() -> None:
            for name, value in previous.items():
                setattr(codex_model_catalog, name, value)

        self.addCleanup(restore)
        hooks._install_codex_catalog_reasoning_patch()

    @staticmethod
    def _record(levels: dict[str, str | None], **extra: object) -> dict:
        return {
            "context_window": 1_000_000,
            "max_context_window": 1_000_000,
            "source": "https://pi.dev/api/models",
            "priority": 40,
            "reasoning": True,
            "thinking_level_map": levels,
            **extra,
        }

    @staticmethod
    def _entries(body: str) -> dict[str, dict]:
        return {model["slug"]: model for model in json.loads(body)["models"]}

    def test_a_relay_route_publishes_the_ladder_its_own_catalog_states(self) -> None:
        """A name LiteLLM's cost map has never seen still states its levels.

        ``gpt-6.3-astra`` behind a relay is the reported case: the entry went
        out with ``supported_reasoning_levels: []`` and no default, and the
        picker showed a single "中".  The route's ladder, and the default the
        same route states on ``/codex/models``, have to reach this catalog too.
        """

        from litellm.proxy.common_utils.codex_model_catalog import (
            CodexCatalogRow,
            codex_models_response_json,
        )

        hooks, _ = load_hook_module()
        self._runtime(
            {
                "openai/gpt-6.3-astra": self._record(
                    {
                        "off": None,
                        "minimal": None,
                        "low": "low",
                        "medium": "medium",
                        "high": "high",
                        "xhigh": "xhigh",
                        "max": "max",
                        "ultra": None,
                    },
                    context_window=272_000,
                    max_context_window=272_000,
                    default_reasoning_level="low",
                )
            },
            ("gpt-6.3-astra", "openai/gpt-6.3-astra"),
        )
        self._install_patch(hooks)

        body = codex_models_response_json(
            [CodexCatalogRow(id="gpt-6.3-astra")], client_version="0.177.1"
        )
        entry = self._entries(body.json)["gpt-6.3-astra"]
        self.assertEqual(
            ["low", "medium", "high", "xhigh", "max"],
            [level["effort"] for level in entry["supported_reasoning_levels"]],
        )
        # The registry states ``low`` as the preferred level; LiteLLM's own
        # translation would have picked ``medium`` (or ``none``) instead.
        self.assertEqual("low", entry["default_reasoning_level"])
        # LiteLLM's translation of everything else is untouched.
        self.assertIn("base_instructions", entry)
        self.assertEqual(
            "Sends reasoning_effort=medium upstream",
            entry["supported_reasoning_levels"][1]["description"],
        )

    def test_a_level_the_release_cannot_parse_is_left_out(self) -> None:
        """Codex before 0.138.0 fails the whole catalog on a custom level.

        The registry's answer still goes through LiteLLM's per-release filter,
        so an old client keeps the levels it can decode and a default it can
        actually send.
        """

        from litellm.proxy.common_utils.codex_model_catalog import (
            CodexCatalogRow,
            codex_models_response_json,
        )

        hooks, _ = load_hook_module()
        self._runtime(
            {
                "openai/space-bunny": self._record(
                    {
                        "off": None,
                        "minimal": None,
                        "low": "low",
                        "medium": "medium",
                        "high": "high",
                        "xhigh": None,
                        "max": "max",
                        "ultra": "max",
                    },
                    default_reasoning_level="max",
                )
            },
            ("space-bunny", "openai/space-bunny"),
        )
        self._install_patch(hooks)

        current = self._entries(
            codex_models_response_json(
                [CodexCatalogRow(id="space-bunny")], client_version="0.177.1"
            ).json
        )["space-bunny"]
        self.assertEqual(
            ["low", "medium", "high", "max"],
            [level["effort"] for level in current["supported_reasoning_levels"]],
        )
        self.assertEqual("max", current["default_reasoning_level"])

        older = self._entries(
            codex_models_response_json(
                [CodexCatalogRow(id="space-bunny")], client_version="0.130.0"
            ).json
        )["space-bunny"]
        self.assertEqual(
            ["low", "medium", "high"],
            [level["effort"] for level in older["supported_reasoning_levels"]],
        )
        self.assertEqual("medium", older["default_reasoning_level"])

    def test_a_model_codex_knows_keeps_codex_own_entry(self) -> None:
        """A stock model is the client's own definition and is not rewritten.

        The route's registry does describe a ladder for it, but Codex resolves
        that model against its own catalog before this translation runs, and
        the rule on ``/codex/models`` is the same: an exact native profile
        keeps the client's own levels.
        """

        from litellm.proxy.common_utils.codex_model_catalog import (
            CodexCatalogRow,
            codex_models_response_json,
        )

        hooks, _ = load_hook_module()
        self._runtime(
            {
                "openai/gpt-6.1-sol": self._record(
                    {
                        "minimal": None,
                        "low": "low",
                        "medium": None,
                        "high": "high",
                        "xhigh": None,
                        "max": None,
                    }
                )
            },
            ("gpt-6.1-sol", "openai/gpt-6.1-sol"),
        )
        self._install_patch(hooks)

        entry = self._entries(
            codex_models_response_json(
                [CodexCatalogRow(id="gpt-6.1-sol")], client_version="0.177.1"
            ).json
        )["gpt-6.1-sol"]
        self.assertEqual(
            ["low", "medium", "high", "xhigh", "max", "ultra"],
            [level["effort"] for level in entry["supported_reasoning_levels"]],
        )

    def test_persistent_declarations_also_reach_automatic_codex_discovery(self) -> None:
        from litellm.proxy.common_utils.codex_model_catalog import (
            CodexCatalogRow,
            CodexStockModel,
            codex_models_response_json,
        )

        hooks, _ = load_hook_module()
        root = self._runtime({})
        budget = {"instructions": "Verify the result.", "deadline_template": "Finish by {{ deadline }}.", "budget_seconds": 3600}
        enabled = {"supports_codex_persistent_mode": True, "codex_persistent_turn_budget": budget}
        stock = CodexStockModel.model_validate({
            "slug": "known-model", "display_name": "Known Model", "priority": 1, "visibility": "list",
            "default_reasoning_level": "low",
            "supported_reasoning_levels": [{"effort": "low", "description": "Low"},
                                           {"effort": "persistent", "description": "Persistent"}],
            "model_messages": {"persistent_turn_budget": budget},
        })

        def route(name: str, upstream: str, **info: object) -> dict:
            return {"model_name": name, "litellm_params": {"model": f"openai/{upstream}"},
                    "model_info": {"upstream_url_surface": "openai/responses", **info}}

        (root / "config.yaml").write_text(json.dumps({"model_list": [
            route("new-alias", "unbundled-model", **enabled),
            route("known-model", "known-model", supports_codex_persistent_mode=False),
            route("alias", "known-model"),
        ]}), encoding="utf-8")
        self._install_patch(hooks)
        rows = [CodexCatalogRow(id=name, upstream_model=upstream) for name, upstream in (
            ("new-alias", "unbundled-model"), ("known-model", "known-model"), ("alias", "known-model"),
        )]
        recent = self._entries(codex_models_response_json(rows, stock={stock.slug: stock}, client_version="0.177.3").json)
        old = self._entries(codex_models_response_json(rows, stock={stock.slug: stock}, client_version="0.150.0").json)

        for name in ("new-alias", "alias"):
            self.assertIn("persistent", [value["effort"] for value in recent[name]["supported_reasoning_levels"]])
            self.assertEqual(budget, recent[name]["model_messages"]["persistent_turn_budget"])
        self.assertEqual("low", recent["known-model"]["default_reasoning_level"])
        self.assertEqual(["low"], [value["effort"] for value in recent["known-model"]["supported_reasoning_levels"]])
        self.assertNotIn("persistent_turn_budget", recent["known-model"]["model_messages"])
        for model in old.values():
            self.assertNotIn("persistent", [value["effort"] for value in model["supported_reasoning_levels"]])

    def test_a_generator_is_not_offered_as_a_codex_model(self) -> None:
        """An image route has no conversation to drive.

        Its ``mode`` is absent for a name LiteLLM's cost map does not know, so
        the row passed the listing's own filter and the picker offered a model
        that answers a coding-agent request with an image.  ``/codex/models``
        drops it through the shared generation resolver, which is what this
        listing now reads too.
        """

        from litellm.proxy.common_utils.codex_model_catalog import (
            CodexCatalogRow,
            codex_models_response_json,
        )

        hooks, _ = load_hook_module()
        self._runtime(
            {
                "openai/grok-imagine-image": {
                    "context_window": 0,
                    "max_context_window": 0,
                    "source": "https://pi.dev/api/models",
                    "priority": 40,
                    "image_model_metadata": {
                        "type": "image",
                        "input_modalities": ["text"],
                        "output_modalities": ["image"],
                    },
                },
                "openai/grok-4.7": self._record(
                    {
                        "low": "low",
                        "medium": "medium",
                        "high": "high",
                        "xhigh": "xhigh",
                    }
                ),
            },
            ("grok-imagine-image", "openai/grok-imagine-image"),
            ("grok-4.7", "openai/grok-4.7"),
        )
        self._install_patch(hooks)

        body = codex_models_response_json(
            [CodexCatalogRow(id="grok-imagine-image"), CodexCatalogRow(id="grok-4.7")],
            client_version="0.177.1",
        )
        self.assertEqual(("grok-4.7",), body.listed)
        self.assertNotIn("grok-imagine-image", self._entries(body.json))

    def test_the_patch_is_installed_on_the_one_entry_point(self) -> None:
        """``callbacks`` installs every patch once, through ``install_all``."""

        source = (
            Path(__file__).resolve().parents[1] / "young_router/proxy/patches.py"
        ).read_text(encoding="utf-8")
        install_all = source.split("def install_all() -> None:", 1)[1]
        self.assertIn("_install_codex_catalog_reasoning_patch()", install_all)

    def test_installing_twice_does_not_wrap_the_translation_twice(self) -> None:
        hooks, _ = load_hook_module()
        self._runtime({}, ("gpt-6.3-astra", "openai/gpt-6.3-astra"))
        self._install_patch(hooks)

        from litellm.proxy.common_utils import codex_model_catalog

        installed = codex_model_catalog.codex_fallback_entry
        hooks._install_codex_catalog_reasoning_patch()
        self.assertIs(installed, codex_model_catalog.codex_fallback_entry)
        self.assertTrue(
            getattr(
                codex_model_catalog.codex_fallback_entry,
                "_young_router_codex_catalog_reasoning_patch",
                False,
            )
        )
