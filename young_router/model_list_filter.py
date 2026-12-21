"""Runtime switch for hiding generator routes from coding-agent model lists."""

from __future__ import annotations

import os

from .core.runtime_settings_schema import (
    AGENT_MODEL_LIST_HIDE_GENERATION_DEFAULT,
    AGENT_MODEL_LIST_HIDE_GENERATION_KEY,
)


def agent_model_list_filter_enabled() -> bool:
    """Whether agent model lists omit image, video and audio generators."""

    value = os.environ.get(AGENT_MODEL_LIST_HIDE_GENERATION_KEY, "").strip().lower()
    if not value:
        return AGENT_MODEL_LIST_HIDE_GENERATION_DEFAULT == "1"
    return value not in {"0", "false", "off", "no", "disabled"}


__all__ = ["agent_model_list_filter_enabled"]
