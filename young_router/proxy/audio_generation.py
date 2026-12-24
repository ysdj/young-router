from __future__ import annotations

import os
from collections.abc import Sequence

from ..core.runtime_settings_schema import (
    AUDIO_GENERATION_TOOL_ENABLED_DEFAULT,
    AUDIO_GENERATION_TOOL_ENABLED_KEY,
)
from . import reasoning as _reasoning_module
from .media_guidance import PUBLIC_URL_GUIDANCE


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


def guide(models: Sequence[str]) -> str:
    """The API manual for audio-generation models exposed to a conversation."""

    return (
        f"Audio model IDs: {', '.join(models)}. "
        "POST /v1/audio/generations with JSON `model`, `prompt`, and the fields for its "
        "mode. `videos` and `audios` are arrays of public HTTPS URLs; `@videoN`/"
        "`@audioN` are 1-based positions. Local media usually needs a direct public "
        "HTTPS URL first. "
        f"{PUBLIC_URL_GUIDANCE} "
        "Reference audio works best at 2-30s of clear speech. "
        "SeedAudio modes are options; not every mode needs a video. `voice_text` "
        "generally uses 1-5 reference audios in `audios` without `videos` (optional "
        "`duration` 2-120s and `speech_rate`/`pitch_rate`/`loudness_rate`); "
        "`voice_video` adds one 4-120s video in `videos` for video-specific narration "
        "or dialogue; `voice_translation` usually uses one video in `videos` without "
        "`audios` (optional `target_language`, default `en`). Pass the matching `mode` "
        "field. Voice modes generally produce spoken audio and typically need media "
        "references; prefer the API's generated audio over local synthesis. For random "
        "audio, a short clean spoken reference can support `voice_text` without a video; "
        "even there, a prompt alone usually isn't enough and a reference audio is needed. "
        "The POST is billed and async, so it's usually best to submit once; after a "
        "timeout, checking the existing task or billing before resubmitting can help "
        "avoid duplicates. Poll GET /v1/audio/generations/{id} until completed or "
        "failed; transient poll errors may not mean the task ended, so querying the "
        "same id again is safer. On completed, download `result_url` with the same "
        "bearer auth and check that it decodes as WAV/MP3. On failed, report "
        "`error.message`."
    )
