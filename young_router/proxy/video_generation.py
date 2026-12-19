from __future__ import annotations

import os

from ..core.runtime_settings_schema import (
    VIDEO_GENERATION_TOOL_ENABLED_DEFAULT,
    VIDEO_GENERATION_TOOL_ENABLED_KEY,
)
from . import reasoning as _reasoning_module


def _video_generation_models() -> list[str]:
    """Return configured public routes whose upstream can generate video."""

    registry = _reasoning_module._reasoning_registry()
    return [
        name
        for name in registry.public_names()
        if registry.states_video_generation(registry.route_model_ids(name) or [name])
    ]


def _video_generation_tool_enabled() -> bool:
    value = os.environ.get(VIDEO_GENERATION_TOOL_ENABLED_KEY, "").strip().lower()
    if not value:
        return VIDEO_GENERATION_TOOL_ENABLED_DEFAULT == "1"
    return value not in {"0", "false", "off", "no", "disabled"}
