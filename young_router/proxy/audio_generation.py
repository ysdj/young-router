from __future__ import annotations

import os
import re
from collections.abc import Sequence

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


_SEED_AUDIO_MODES = (
    ("voice_translation", "translation"),
    ("voice_video", "video"),
    ("voice_text", "text"),
)


def _seed_audio_mode(model_ids: Sequence[str]) -> str | None:
    """Return the mode named by a SeedAudio deployment, when it names one."""

    for model_id in model_ids:
        normalized = re.sub(r"[^a-z0-9]+", "-", str(model_id).lower())
        if not any(family in normalized for family in ("seedaudio", "seed-audio")):
            continue
        for mode, marker in _SEED_AUDIO_MODES:
            if marker in normalized.split("-"):
                return mode
    return None


def _model_mode(model: str) -> str | None:
    """The mode configured for one public audio model, when it is knowable."""

    try:
        registry = _reasoning_module._reasoning_registry()
        model_ids = registry.route_model_ids(model) or [model]
    except Exception:
        model_ids = [model]
    return _seed_audio_mode(model_ids)


def _mode_fields(mode: str) -> str:
    if mode == "voice_video":
        return (
            "`voice_video` usually takes one 4-120s video in `videos` and 1-5 reference "
            "audios in `audios`; omit `duration`/`target_language` and pass "
            "`\"mode\": \"voice_video\"`."
        )
    if mode == "voice_text":
        return (
            "`voice_text` generally uses 1-5 reference audios in `audios` without "
            "`videos`; optional `duration` (2-120s), `speech_rate`, `pitch_rate`, "
            "`loudness_rate`; pass "
            "`\"mode\": \"voice_text\"`."
        )
    if mode == "voice_translation":
        return (
            "`voice_translation` usually takes one video in `videos` without `audios`; "
            "optional `target_language` (default `en`); pass "
            "`\"mode\": \"voice_translation\"`."
        )
    return ""


def guide(models: Sequence[str]) -> str:
    """The API manual for audio-generation models exposed to a conversation."""

    modes = [_model_mode(model) for model in models]
    labels = [
        f"{model} ({mode})" if mode else model
        for model, mode in zip(models, modes)
    ]
    known = list(dict.fromkeys(mode for mode in modes if mode))
    fields = " ".join(_mode_fields(mode) for mode in known)
    if not fields:
        fields = " ".join(_mode_fields(mode) for mode in ("voice_video", "voice_text", "voice_translation"))
    media_rule = (
        "Voice modes generally produce spoken audio and typically need media "
        "references. Prefer the API's generated audio over local synthesis. For random "
        "audio without media, you can make a short matching video and a clean spoken "
        "reference, upload both, and ask for a short spoken clip."
        if known
        else ""
    )
    return (
        f"Audio model IDs: {', '.join(labels)}. "
        "POST /v1/audio/generations with JSON `model`, `prompt`, and the fields for its "
        "mode. `videos` and `audios` are arrays of public HTTPS URLs; `@videoN`/"
        "`@audioN` are 1-based positions. Local media usually needs a direct public "
        "HTTPS URL first; reference audio works best at 2-30s of clear speech. "
        f"{fields} {media_rule} "
        "The POST is billed and async, so it's usually best to submit once; after a "
        "timeout, checking the existing task or billing before resubmitting can help "
        "avoid duplicates. Poll GET /v1/audio/generations/{id} until completed or "
        "failed; transient poll errors may not mean the task ended, so querying the "
        "same id again is safer. On completed, download `result_url` with the same "
        "bearer auth and check that it decodes as WAV/MP3. On failed, report "
        "`error.message`."
    )
