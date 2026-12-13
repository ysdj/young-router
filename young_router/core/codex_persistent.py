"""Persistent is a Codex mode, separate from an upstream's effort ladder."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any


PERSISTENT_EFFORT = "persistent"
PERSISTENT_TURN_BUDGET_FIELD = "persistent_turn_budget"
SUPPORTS_CODEX_PERSISTENT_MODE = "supports_codex_persistent_mode"
CODEX_PERSISTENT_TURN_BUDGET = "codex_persistent_turn_budget"
PERSISTENT_DESCRIPTION = "Keep working on long-running tasks"


def _reasoning_presets(model: Mapping[str, Any]) -> Sequence[Any] | None:
    levels = model.get("supported_reasoning_levels")
    return levels if isinstance(levels, Sequence) and not isinstance(levels, (str, bytes, bytearray)) else None


def persistent_preset(model: Mapping[str, Any]) -> dict[str, str] | None:
    for level in _reasoning_presets(model) or ():
        if isinstance(level, Mapping) and level.get("effort") == PERSISTENT_EFFORT:
            description = level.get("description")
            return {
                "effort": PERSISTENT_EFFORT,
                "description": description if isinstance(description, str) else PERSISTENT_DESCRIPTION,
            }
    return None


def persistent_turn_budget(model: Mapping[str, Any]) -> dict[str, Any] | None:
    """Read only budget fields Codex can decode from a model or deployment."""

    messages = model.get("model_messages")
    budget = model.get(CODEX_PERSISTENT_TURN_BUDGET)
    if budget is None and isinstance(messages, Mapping):
        budget = messages.get(PERSISTENT_TURN_BUDGET_FIELD)
    if not isinstance(budget, Mapping):
        return None
    instructions = budget.get("instructions")
    deadline = budget.get("deadline_template")
    seconds = budget.get("budget_seconds")
    refresh = budget.get("refresh_interval_seconds")
    # Malformed metadata on one row must not make Codex reject the whole catalog.
    if not (
        isinstance(instructions, str)
        and isinstance(deadline, str)
        and type(seconds) is int and 0 < seconds <= 0xFFFFFFFF
        and (refresh is None or (type(refresh) is int and 0 <= refresh <= 0xFFFFFFFF))
    ):
        return None
    return {
        "instructions": instructions,
        "deadline_template": deadline,
        "budget_seconds": seconds,
        **({"refresh_interval_seconds": refresh} if refresh else {}),
    }


def codex_persistent_declaration(model: Mapping[str, Any], *, codex_roster: bool = False) -> dict[str, Any]:
    """Normalize this credential's statement, leaving an unstated mode unknown."""

    supported = model.get(SUPPORTS_CODEX_PERSISTENT_MODE)
    if not isinstance(supported, bool):
        if persistent_preset(model) is not None:
            supported = True
        elif codex_roster and (levels := _reasoning_presets(model)) is not None and all(
            isinstance(level, Mapping) and isinstance(level.get("effort"), str) for level in levels
        ):
            supported = False
        else:
            return {}
    declared = {SUPPORTS_CODEX_PERSISTENT_MODE: supported}
    if supported and (budget := persistent_turn_budget(model)) is not None:
        return {**declared, CODEX_PERSISTENT_TURN_BUDGET: budget}
    return declared
