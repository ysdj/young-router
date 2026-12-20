from __future__ import annotations

import os

from ..core.runtime_settings_schema import (
    AUDIO_GENERATION_TOOL_ENABLED_DEFAULT,
    AUDIO_GENERATION_TOOL_ENABLED_KEY,
)
from . import reasoning as _reasoning_module


def _audio_generation_models() -> list[str]:
    """Return configured public routes whose upstream generates audio."""

    registry = _reasoning_module._reasoning_registry()
    return [
        name
        for name in registry.public_names()
        if registry.states_audio_generation(registry.route_model_ids(name) or [name])
    ]


def _audio_generation_tool_enabled() -> bool:
    value = os.environ.get(AUDIO_GENERATION_TOOL_ENABLED_KEY, "").strip().lower()
    if not value:
        return AUDIO_GENERATION_TOOL_ENABLED_DEFAULT == "1"
    return value not in {"0", "false", "off", "no", "disabled"}
