"""Claude Code ``settings.json`` domain.

The domain owns one staged copy of Claude Code's user settings document.  It
only gives the structured UI canonical Claude Code fields; unknown keys remain
in the raw document and survive structured edits unchanged.  Secrets never
leave this adapter through the ordinary Core snapshot.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import pathlib
import stat
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Callable
from urllib.parse import urlsplit

from ... import claude_aliases, claude_picker
from ...atomic_io import atomic_write_text
from ..claude_desktop import (
    ClaudeDesktopConfig,
    ClaudeDesktopConfigError,
    ClaudeDeveloperSettings,
)
from ._shared import (
    DomainError,
    _action_name,
    _app_state_root,
    _default_provider_config_path,
)
from . import _shared_api
from ._shared_api import (
    anthropic_base_url,
    desktop_accepts_model_name,
    public_direct_api_url,
    read_direct_connection,
    read_generated_models,
    store_direct_connection,
    store_generated_models,
)


DOMAIN_NAME = "claude"
_CLAUDE_NONSTREAM_FALLBACK_ENV = "CLAUDE_CODE_DISABLE_NONSTREAMING_FALLBACK"
#: Auto-memory is on unless the document says otherwise: the client's default
#: is on, so ``false`` is the only value that turns it off.  The env spelling
#: is the same gate on another wire; the switch reads both and writes one, so
#: the pane cannot show "on" for a session the env var has already silenced.
_CLAUDE_AUTO_MEMORY_SETTING = "autoMemoryEnabled"
_CLAUDE_DISABLE_AUTO_MEMORY_ENV = "CLAUDE_CODE_DISABLE_AUTO_MEMORY"
#: Claude Preview and Claude Browser tools are resolved back to ``auto`` even
#: in a bypass-permissions session, so with auto mode offered they wait for a
#: verdict this gateway cannot carry and are denied as unanswered; with auto
#: mode disabled they fall back to ordinary permission prompts.  ``"disable"``
#: is the only value the client accepts for this key.
_CLAUDE_DISABLE_AUTO_MODE = "disableAutoMode"
SETTINGS_FILENAME = "settings.json"
DEFAULT_SETTINGS_DIR = ".claude"

RISK_CONFIRMATION_CODES = (
    "bypass_permissions",
    "sandbox_disabled",
    "filesystem_scope_broadened",
    "network_scope_broadened",
)

#: The two clients this domain owns.  Claude Code reads ``~/.claude/settings.json``
#: and Claude Desktop reads its third-party inference profile; an action that
#: changes one client's backend names which one it means.
_CLAUDE_CLIENTS = ("claudeCode", "claudeDesktop")

_SECRET_KEY_MARKERS = (
    "token",
    "key",
    "secret",
    "password",
    "credential",
    "authorization",
)
_SAFE_ERROR = "Claude Settings could not be loaded"

# Fields the model-list plugin owns beside the client document it maintains.
# The domain adopts them on Apply; until then they are not a conflicting edit.
_PLUGIN_OWNED_FIELDS = (
    "modelPicker",
    "modelSettings",
    "enabledPlugins",
    "extraKnownMarketplaces",
)
_REDACTED = "configured"

# These are the public controls this application writes through structured
# actions.  Other official fields can remain in the raw JSON editor until the
# UI has a dedicated, documented control for them.
_TOP_LEVEL_STRING_FIELDS = (
    "model",
    "advisorModel",
    "agent",
    "effortLevel",
    "editorMode",
    "theme",
    "viewMode",
    "tui",
    "teammateMode",
    "preferredNotifChannel",
    "askUserQuestionTimeout",
    "language",
    "outputStyle",
    "defaultShell",
    "diffTool",
    "teammateDefaultModel",
    "workflowSizeGuideline",
    "autoUpdatesChannel",
    "minimumVersion",
)
_TOP_LEVEL_BOOLEAN_FIELDS = (
    "agentPushNotifEnabled",
    "alwaysThinkingEnabled",
    "showThinkingSummaries",
    "fastMode",
    "fastModePerSessionOptIn",
    "autoCompactEnabled",
    "autoMemoryEnabled",
    "fileCheckpointingEnabled",
    "verbose",
    "respectGitignore",
    "includeGitInstructions",
    "enableAllProjectMcpServers",
    "spinnerTipsEnabled",
    "terminalProgressBarEnabled",
    "prefersReducedMotion",
    "axScreenReader",
    "syntaxHighlightingDisabled",
    "autoScrollEnabled",
    "wheelScrollAccelerationEnabled",
    "showTurnDuration",
    "enableArtifact",
    "disableWorkflows",
    "workflowKeywordTriggerEnabled",
    "emojiCompletionEnabled",
    "respondToBashCommands",
    "showClearContextOnPlanAccept",
    "switchModelsOnFlag",
    "useAutoModeDuringPlan",
    "inputNeededNotifEnabled",
    "remoteControlAtStartup",
    "awaySummaryEnabled",
    "autoConnectIde",
    "autoInstallIdeExtension",
    "externalEditorContext",
    "permissionExplainerEnabled",
    "disableAgentView",
    "disableArtifact",
    "skipWebFetchPreflight",
    "disableBundledSkills",
    "disableClaudeAiConnectors",
    "disableRemoteControl",
    "disableSkillShellExecution",
    "disableAllHooks",
)
_TOP_LEVEL_LIST_FIELDS = (
    "availableModels",
    "enabledMcpjsonServers",
    "disabledMcpjsonServers",
    "companyAnnouncements",
)
_TOP_LEVEL_DISABLE_LITERAL_FIELDS = ("disableAutoMode", "disableDeepLinkRegistration")
_TOP_LEVEL_UNIT_INTERVAL_FIELDS = ("feedbackSurveyRate",)
_TOP_LEVEL_UNIT_FRACTION_FIELDS = ("skillListingBudgetFraction",)
_TOP_LEVEL_POSITIVE_INTEGER_FIELDS = ("skillListingMaxDescChars",)
_STRUCTURED_PATCH_FIELDS = frozenset(
    {
        "attribution",
        "autoMode",
        "fallbackModel",
        "permissions",
        "sandbox",
        "env",
        "cleanupPeriodDays",
        "vimInsertModeRemaps",
        "voice",
        "skillOverrides",
        "spinnerTipsOverride",
        "spinnerVerbs",
        "worktree",
        *_TOP_LEVEL_STRING_FIELDS,
        *_TOP_LEVEL_BOOLEAN_FIELDS,
        *_TOP_LEVEL_LIST_FIELDS,
        *_TOP_LEVEL_DISABLE_LITERAL_FIELDS,
        *_TOP_LEVEL_UNIT_INTERVAL_FIELDS,
        *_TOP_LEVEL_UNIT_FRACTION_FIELDS,
        *_TOP_LEVEL_POSITIVE_INTEGER_FIELDS,
    }
)

_PERMISSION_LIST_FIELDS = ("allow", "ask", "deny", "additionalDirectories")
_PERMISSION_DISABLE_LITERAL_FIELDS = ("disableBypassPermissionsMode",)
_SANDBOX_BOOLEAN_FIELDS = (
    "enabled",
    "failIfUnavailable",
    "autoAllowBashIfSandboxed",
    "allowUnsandboxedCommands",
    "enableWeakerNestedSandbox",
    "enableWeakerNetworkIsolation",
    "allowAppleEvents",
)
_SANDBOX_LIST_FIELDS = ("excludedCommands",)
_FILESYSTEM_BOOLEAN_FIELDS = ("disabled",)
_FILESYSTEM_LIST_FIELDS = ("allowWrite", "denyWrite", "allowRead", "denyRead")
_NETWORK_BOOLEAN_FIELDS = (
    "allowAllUnixSockets",
    "allowLocalBinding",
    "strictAllowlist",
)
_NETWORK_LIST_FIELDS = ("allowedDomains", "deniedDomains", "allowUnixSockets", "allowMachLookup")
_NETWORK_PORT_FIELDS = ("httpProxyPort", "socksProxyPort")
_ATTRIBUTION_STRING_FIELDS = ("commit", "pr")
_ATTRIBUTION_BOOLEAN_FIELDS = ("sessionUrl",)
_ATTRIBUTION_FIELDS = (*_ATTRIBUTION_STRING_FIELDS, *_ATTRIBUTION_BOOLEAN_FIELDS)
_AUTO_MODE_BOOLEAN_FIELDS = ("classifyAllShell",)
_AUTO_MODE_LIST_FIELDS = ("environment", "allow", "soft_deny", "hard_deny")
_AUTO_MODE_FIELDS = (*_AUTO_MODE_BOOLEAN_FIELDS, *_AUTO_MODE_LIST_FIELDS)
_VOICE_BOOLEAN_FIELDS = ("enabled", "autoSubmit")
_VOICE_MODES = frozenset({"hold", "tap"})
_VIM_INSERT_ESCAPE = "<Esc>"
_AUTO_UPDATE_CHANNELS = frozenset({"latest", "stable"})
_SKILL_OVERRIDE_VALUES = frozenset({"on", "name-only", "user-invocable-only", "off"})
_SPINNER_VERB_MODES = frozenset({"append", "replace"})
_WORKTREE_BASE_REFS = frozenset({"fresh", "head"})
_WORKTREE_BACKGROUND_ISOLATION_MODES = frozenset({"worktree", "none"})


class ClaudeSettingsError(ValueError):
    """An error safe to send through the local IPC boundary."""


class ConfirmationRequired(ClaudeSettingsError):
    """Apply is denied until the caller acknowledges every active risk."""

    def __init__(self, codes: Sequence[str]):
        self.codes = tuple(dict.fromkeys(str(code) for code in codes if code in RISK_CONFIRMATION_CODES))
        super().__init__("Explicit confirmation is required for the selected Claude permissions")


@dataclass(frozen=True)
class ClaudeDeployment:
    """The public deployment fields permitted in Claude's environment."""

    model: str
    base_url: str
    # Native hosts stage this through the authenticated secure-input endpoint.
    token: str | None


def _mapping(value: object, label: str = "settings") -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise ClaudeSettingsError(f"{label} must be a JSON object")
    return dict(value)


def _string(value: object, label: str, *, required: bool = False) -> str | None:
    if value is None:
        if required:
            raise ClaudeSettingsError(f"{label} must be a non-empty string")
        return None
    if not isinstance(value, str) or not value.strip() or "\n" in value or "\r" in value:
        raise ClaudeSettingsError(f"{label} must be a non-empty single-line string")
    return value.strip()


def _string_list(value: object, label: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes, bytearray)):
        raise ClaudeSettingsError(f"{label} must be a list of strings")
    result: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip() or "\n" in item or "\r" in item:
            raise ClaudeSettingsError(f"{label} must be a list of strings")
        result.append(item.strip())
    return result


def _positive_integer(value: object, label: str) -> int | None:
    if value is None:
        return None
    if type(value) is not int or value <= 0:
        raise ClaudeSettingsError(f"{label} must be a positive integer")
    return value


def _unit_interval(value: object, label: str, *, allow_zero: bool) -> float | int | None:
    """Validate a finite scalar ratio without accepting booleans or NaN."""

    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ClaudeSettingsError(f"{label} must be a number")
    if not math.isfinite(value) or value > 1 or (value < 0 if allow_zero else value <= 0):
        lower = "between 0 and 1" if allow_zero else "greater than 0 and at most 1"
        raise ClaudeSettingsError(f"{label} must be {lower}")
    return value


def _disable_literal(value: object, label: str) -> str | None:
    value = _string(value, label)
    if value is None:
        return None
    if value != "disable":
        raise ClaudeSettingsError(f"{label} must be disable")
    return value


def _normalise_skill_overrides(value: object, *, allow_unset: bool = False) -> dict[str, str]:
    if value is None:
        return {}
    overrides = _mapping(value, "skillOverrides")
    result: dict[str, str] = {}
    for name, mode in overrides.items():
        skill_name = _string(name, "skillOverrides skill name", required=True)
        if mode is None and allow_unset:
            continue
        if not isinstance(mode, str) or mode not in _SKILL_OVERRIDE_VALUES:
            raise ClaudeSettingsError("skillOverrides values must be on, name-only, user-invocable-only, or off")
        assert skill_name is not None
        result[skill_name] = mode
    return result


def _normalise_spinner_tips_override(settings: Mapping[str, Any], *, allow_unset: bool = False) -> dict[str, Any]:
    value = settings.get("spinnerTipsOverride")
    if value is None:
        return {}
    override = _mapping(value, "spinnerTipsOverride")
    result: dict[str, Any] = {}
    if "tips" not in override and not allow_unset:
        raise ClaudeSettingsError("spinnerTipsOverride.tips must be a list of strings")
    if "tips" in override:
        tips = override["tips"]
        if tips is None and allow_unset:
            pass
        else:
            result["tips"] = _string_list(tips, "spinnerTipsOverride.tips")
    if "excludeDefault" in override:
        exclude_default = override["excludeDefault"]
        if exclude_default is None and allow_unset:
            pass
        elif not isinstance(exclude_default, bool):
            raise ClaudeSettingsError("spinnerTipsOverride.excludeDefault must be true or false")
        else:
            result["excludeDefault"] = exclude_default
    return result


def _normalise_spinner_verbs(settings: Mapping[str, Any], *, allow_unset: bool = False) -> dict[str, Any]:
    value = settings.get("spinnerVerbs")
    if value is None:
        return {}
    verbs = _mapping(value, "spinnerVerbs")
    result: dict[str, Any] = {}
    if "verbs" not in verbs and not allow_unset:
        raise ClaudeSettingsError("spinnerVerbs.verbs must be a list of strings")
    if "verbs" in verbs:
        values = verbs["verbs"]
        if values is None and allow_unset:
            pass
        else:
            result["verbs"] = _string_list(values, "spinnerVerbs.verbs")
    if "mode" in verbs:
        mode = verbs["mode"]
        if mode is None and allow_unset:
            pass
        elif not isinstance(mode, str) or mode not in _SPINNER_VERB_MODES:
            raise ClaudeSettingsError("spinnerVerbs.mode must be append or replace")
        else:
            result["mode"] = mode
    return result


def _normalise_worktree(settings: Mapping[str, Any], *, allow_unset: bool = False) -> dict[str, str]:
    value = settings.get("worktree")
    if value is None:
        return {}
    worktree = _mapping(value, "worktree")
    result: dict[str, str] = {}
    for key, allowed in (
        ("baseRef", _WORKTREE_BASE_REFS),
        ("bgIsolation", _WORKTREE_BACKGROUND_ISOLATION_MODES),
    ):
        if key not in worktree:
            continue
        item = worktree[key]
        if item is None and allow_unset:
            continue
        if not isinstance(item, str) or item not in allowed:
            values = " or ".join(sorted(allowed))
            raise ClaudeSettingsError(f"worktree.{key} must be {values}")
        result[key] = item
    return result


def _normalise_auto_memory_directory(value: object) -> str | None:
    """Validate Claude's memory location without ever publishing it."""

    directory = _string(value, "autoMemoryDirectory")
    if directory is None:
        return None
    if directory.startswith("~/"):
        return directory
    if pathlib.PurePosixPath(directory).is_absolute() or pathlib.PureWindowsPath(directory).is_absolute():
        return directory
    raise ClaudeSettingsError("autoMemoryDirectory must be an absolute path or start with ~/")


def _normalise_attribution(settings: Mapping[str, Any], *, allow_unset: bool = False) -> dict[str, Any]:
    value = settings.get("attribution")
    if value is None:
        return {}
    attribution = _mapping(value, "attribution")
    result: dict[str, Any] = {}
    for key in _ATTRIBUTION_STRING_FIELDS:
        if key not in attribution:
            continue
        item = attribution[key]
        if item is None and allow_unset:
            continue
        # Commit attribution can intentionally contain multiple git trailers,
        # so unlike ordinary settings text it must retain embedded newlines.
        if not isinstance(item, str):
            raise ClaudeSettingsError(f"attribution.{key} must be a string")
        result[key] = item
    for key in _ATTRIBUTION_BOOLEAN_FIELDS:
        if key not in attribution:
            continue
        item = attribution[key]
        if item is None and allow_unset:
            continue
        if not isinstance(item, bool):
            raise ClaudeSettingsError(f"attribution.{key} must be true or false")
        result[key] = item
    return result


def _normalise_auto_mode(settings: Mapping[str, Any], *, allow_unset: bool = False) -> dict[str, Any]:
    value = settings.get("autoMode")
    if value is None:
        return {}
    auto_mode = _mapping(value, "autoMode")
    result: dict[str, Any] = {}
    for key in _AUTO_MODE_BOOLEAN_FIELDS:
        if key not in auto_mode:
            continue
        item = auto_mode[key]
        if item is None and allow_unset:
            continue
        if not isinstance(item, bool):
            raise ClaudeSettingsError(f"autoMode.{key} must be true or false")
        result[key] = item
    for key in _AUTO_MODE_LIST_FIELDS:
        if key not in auto_mode:
            continue
        item = auto_mode[key]
        if item is None and allow_unset:
            continue
        result[key] = _string_list(item, f"autoMode.{key}")
    return result


def _normalise_auto_updates_channel(value: object) -> str | None:
    channel = _string(value, "autoUpdatesChannel")
    if channel is None:
        return None
    if channel not in _AUTO_UPDATE_CHANNELS:
        raise ClaudeSettingsError("autoUpdatesChannel must be latest or stable")
    return channel


def _normalise_vim_insert_mode_remaps(value: object, *, allow_unset: bool = False) -> dict[str, str]:
    if value is None:
        return {}
    remaps = _mapping(value, "vimInsertModeRemaps")
    result: dict[str, str] = {}
    for sequence, target in remaps.items():
        if not isinstance(sequence, str) or len(sequence) != 2 or not sequence.isprintable():
            raise ClaudeSettingsError("vimInsertModeRemaps keys must be exactly two printable characters")
        if target is None and allow_unset:
            continue
        if target != _VIM_INSERT_ESCAPE:
            raise ClaudeSettingsError(f"vimInsertModeRemaps values must be {_VIM_INSERT_ESCAPE}")
        result[sequence] = _VIM_INSERT_ESCAPE
    return result


def _normalise_voice(settings: Mapping[str, Any], *, allow_unset: bool = False) -> dict[str, Any]:
    value = settings.get("voice")
    if value is None:
        return {}
    voice = _mapping(value, "voice")
    result: dict[str, Any] = {}
    for key in _VOICE_BOOLEAN_FIELDS:
        if key not in voice:
            continue
        item = voice[key]
        if item is None and allow_unset:
            continue
        if not isinstance(item, bool):
            raise ClaudeSettingsError(f"voice.{key} must be true or false")
        result[key] = item
    if "mode" in voice:
        mode = voice["mode"]
        if mode is None and allow_unset:
            return result
        if not isinstance(mode, str) or mode not in _VOICE_MODES:
            raise ClaudeSettingsError("voice.mode must be hold or tap")
        result["mode"] = mode
    return result


def _is_http_url(value: str) -> bool:
    parsed = urlsplit(value)
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc) and not parsed.username and not parsed.password


def _public_gateway_url(value: object) -> str | None:
    """Return a gateway endpoint only when it is safe for the public snapshot."""

    return public_direct_api_url(value) or None


def _secret_key(key: object) -> bool:
    text = str(key).lower()
    return any(marker in text for marker in _SECRET_KEY_MARKERS)


def _path_key(key: object) -> bool:
    text = str(key).lower()
    return text in {
        "path",
        "paths",
        "directory",
        "directories",
        "cwd",
        "root",
        "roots",
        "file",
        "files",
        "additionaldirectories",
        "allowwrite",
        "denywrite",
        "allowread",
        "denyread",
        "allowunixsockets",
    } or text.endswith(("path", "paths", "directory", "directories"))


def _network_list_key(key: object) -> bool:
    return str(key).lower() in {
        "alloweddomains",
        "denieddomains",
        "allowed_domains",
        "denied_domains",
        "egress",
        "allowed_egress",
    }


def _gateway_url_key(key: object) -> bool:
    text = str(key).lower()
    return text.endswith(("base_url", "baseurl")) or ("gateway" in text and "url" in text)


def redact(value: object, *, _key: object = "") -> object:
    """Return a JSON-safe projection with credentials, paths, and domains removed."""

    if _secret_key(_key):
        if value in (None, "", False):
            return value
        return _REDACTED
    if _path_key(_key) or _network_list_key(_key):
        if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
            return [_REDACTED] if value else []
        return _REDACTED if value else value
    if _gateway_url_key(_key):
        # The snapshot already refuses a gateway URL whose query carries a
        # credential; the redacted projections must not hand it back.
        if value in (None, "", False):
            return value
        return _REDACTED if _public_gateway_url(value) is None else value
    if isinstance(value, Mapping):
        return {str(key): redact(item, _key=key) for key, item in value.items()}
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return [redact(item) for item in value]
    return value


def _redacted_list(values: Sequence[str]) -> list[str]:
    return [_REDACTED] if values else []


def _safe_read(path: pathlib.Path) -> tuple[str, bool]:
    try:
        details = path.lstat()
        if stat.S_ISLNK(details.st_mode) or not stat.S_ISREG(details.st_mode):
            raise ClaudeSettingsError(_SAFE_ERROR)
        return path.read_text(encoding="utf-8"), True
    except FileNotFoundError:
        return "{}\n", False
    except (OSError, UnicodeError):
        raise ClaudeSettingsError(_SAFE_ERROR) from None


def _current_bytes(path: pathlib.Path) -> bytes | None:
    """Read the current regular file for an optimistic Apply check."""

    try:
        details = path.lstat()
        if stat.S_ISLNK(details.st_mode) or not stat.S_ISREG(details.st_mode):
            raise ClaudeSettingsError("Claude Settings changed on disk; reload and try again")
        return path.read_bytes()
    except FileNotFoundError:
        return None
    except ClaudeSettingsError:
        raise
    except OSError:
        raise ClaudeSettingsError("Claude Settings could not be saved") from None


def _write_error(_reason: str) -> Exception:
    return ClaudeSettingsError("Claude Settings could not be saved")


def _atomic_write(path: pathlib.Path, text: str) -> None:
    atomic_write_text(path, text, error=_write_error)


def default_settings_path() -> pathlib.Path:
    explicit = os.environ.get("CLAUDE_SETTINGS_PATH", "").strip()
    if explicit:
        return pathlib.Path(explicit).expanduser()
    root = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
    if root:
        root_path = pathlib.Path(root).expanduser()
        return root_path if root_path.suffix.lower() == ".json" else root_path / SETTINGS_FILENAME
    return pathlib.Path.home() / DEFAULT_SETTINGS_DIR / SETTINGS_FILENAME


#: Claude Code's per-model ``modelSettings.<model>.autoCompactWindow`` range.
#: The setting is the effective context window; the client caps it at the
#: behavior model's own maximum, so a 500k route needs a 1M ``behavesAs``.
_CODE_AUTO_COMPACT_MIN = 100_000
_CODE_AUTO_COMPACT_MAX = 1_000_000

#: Claude Code always renders a subtitle for a curated picker row: omitting
#: ``description`` produces ``Custom model (<id>)``.  A zero-width space is the
#: one value that survives the app's ``trim() || undefined`` fallback and draws
#: no text, which is what keeps a row reading as just its model name.
_CLAUDE_CODE_BLANK_DESCRIPTION = "\u200b"


def _code_auto_compact_window(max_input_tokens: object) -> int | str:
    """The per-model auto-compact window Claude Code should use.

    ``modelSettings.<model>.autoCompactWindow`` accepts 100k..1M or ``auto``.
    An unknown route width stays ``auto`` so the client's own model choice
    decides; a known one is clamped into the accepted range.
    """

    if not isinstance(max_input_tokens, int) or isinstance(max_input_tokens, bool):
        return "auto"
    return max(_CODE_AUTO_COMPACT_MIN, min(max_input_tokens, _CODE_AUTO_COMPACT_MAX))


def _generated_models_from_state(state: Mapping[str, Any], client: str) -> list[str]:
    entry = state.get(client)
    models = entry.get("generated_models") if isinstance(entry, Mapping) else None
    if not isinstance(models, list):
        return []
    return [item.strip() for item in models if isinstance(item, str) and item.strip()]


def _claude_client(data: Mapping[str, Any]) -> str:
    """Which Claude app one action addresses.

    The two clients share this domain but not a document, and the pane draws
    one target control too.  An action names its client; anything else is the
    CLI, which is the surface this domain owned before Desktop joined it.
    """

    value = data.get("client")
    if value is None:
        return "claudeCode"
    if value not in _CLAUDE_CLIENTS:
        raise ClaudeSettingsError("The requested Claude client is unavailable")
    return str(value)


def _normalise_permissions(settings: Mapping[str, Any]) -> dict[str, Any]:
    value = settings.get("permissions", {})
    if value is None:
        value = {}
    permissions = _mapping(value, "permissions")
    result: dict[str, Any] = {"allow": [], "ask": [], "deny": [], "additionalDirectories": []}
    if "defaultMode" in permissions:
        result["defaultMode"] = _string(permissions["defaultMode"], "permissions.defaultMode")
    for key in _PERMISSION_DISABLE_LITERAL_FIELDS:
        if key in permissions:
            result[key] = _disable_literal(permissions[key], f"permissions.{key}")
    for key in _PERMISSION_LIST_FIELDS:
        if key in permissions:
            result[key] = _string_list(permissions[key], f"permissions.{key}")
    return result


def _normalise_sandbox(settings: Mapping[str, Any]) -> dict[str, Any]:
    value = settings.get("sandbox", {})
    if value is None:
        value = {}
    sandbox = _mapping(value, "sandbox")
    result: dict[str, Any] = {}
    for key in _SANDBOX_BOOLEAN_FIELDS:
        if key in sandbox:
            if not isinstance(sandbox[key], bool):
                raise ClaudeSettingsError(f"sandbox.{key} must be true or false")
            result[key] = sandbox[key]
    for key in _SANDBOX_LIST_FIELDS:
        if key in sandbox:
            result[key] = _string_list(sandbox[key], f"sandbox.{key}")

    filesystem_value = sandbox.get("filesystem")
    if filesystem_value is not None:
        filesystem = _mapping(filesystem_value, "sandbox.filesystem")
        filesystem_result: dict[str, Any] = {}
        for key in _FILESYSTEM_BOOLEAN_FIELDS:
            if key in filesystem:
                if not isinstance(filesystem[key], bool):
                    raise ClaudeSettingsError(f"sandbox.filesystem.{key} must be true or false")
                filesystem_result[key] = filesystem[key]
        for key in _FILESYSTEM_LIST_FIELDS:
            if key in filesystem:
                filesystem_result[key] = _string_list(filesystem[key], f"sandbox.filesystem.{key}")
        result["filesystem"] = filesystem_result

    network_value = sandbox.get("network")
    if network_value is not None:
        network = _mapping(network_value, "sandbox.network")
        network_result: dict[str, Any] = {}
        for key in _NETWORK_BOOLEAN_FIELDS:
            if key in network:
                if not isinstance(network[key], bool):
                    raise ClaudeSettingsError(f"sandbox.network.{key} must be true or false")
                network_result[key] = network[key]
        for key in _NETWORK_LIST_FIELDS:
            if key in network:
                network_result[key] = _string_list(network[key], f"sandbox.network.{key}")
        for key in _NETWORK_PORT_FIELDS:
            if key in network:
                network_result[key] = _positive_integer(network[key], f"sandbox.network.{key}")
        result["network"] = network_result
    return result


def _normalise_fallback_model(value: object) -> str | list[str] | None:
    if value is None:
        return None
    if isinstance(value, str):
        return _string(value, "fallbackModel")
    models = _string_list(value, "fallbackModel")
    if len(models) > 3:
        raise ClaudeSettingsError("Claude supports at most 3 fallback models")
    return models


def validate_settings(settings: Mapping[str, Any]) -> list[str]:
    """Type-check the canonical controls without rejecting future raw fields."""

    errors: list[str] = []
    try:
        settings = _mapping(settings)
        for key in _TOP_LEVEL_STRING_FIELDS:
            if key in settings:
                if key == "autoUpdatesChannel":
                    _normalise_auto_updates_channel(settings[key])
                else:
                    _string(settings[key], key)
        for key in _TOP_LEVEL_DISABLE_LITERAL_FIELDS:
            if key in settings:
                _disable_literal(settings[key], key)
        for key in _TOP_LEVEL_UNIT_INTERVAL_FIELDS:
            if key in settings:
                _unit_interval(settings[key], key, allow_zero=True)
        for key in _TOP_LEVEL_UNIT_FRACTION_FIELDS:
            if key in settings:
                _unit_interval(settings[key], key, allow_zero=False)
        for key in _TOP_LEVEL_POSITIVE_INTEGER_FIELDS:
            if key in settings:
                _positive_integer(settings[key], key)
        if "fallbackModel" in settings:
            _normalise_fallback_model(settings["fallbackModel"])
        for key in _TOP_LEVEL_BOOLEAN_FIELDS:
            if key in settings and settings[key] is not None and not isinstance(settings[key], bool):
                raise ClaudeSettingsError(f"{key} must be true or false")
        for key in _TOP_LEVEL_LIST_FIELDS:
            if key in settings:
                _string_list(settings[key], key)
        if "cleanupPeriodDays" in settings:
            _positive_integer(settings["cleanupPeriodDays"], "cleanupPeriodDays")
        if "autoMemoryDirectory" in settings:
            _normalise_auto_memory_directory(settings["autoMemoryDirectory"])
        if "attribution" in settings:
            _normalise_attribution(settings)
        if "autoMode" in settings:
            _normalise_auto_mode(settings)
        if "vimInsertModeRemaps" in settings:
            _normalise_vim_insert_mode_remaps(settings["vimInsertModeRemaps"])
        if "voice" in settings:
            _normalise_voice(settings)
        if "skillOverrides" in settings:
            _normalise_skill_overrides(settings["skillOverrides"])
        if "spinnerTipsOverride" in settings:
            _normalise_spinner_tips_override(settings)
        if "spinnerVerbs" in settings:
            _normalise_spinner_verbs(settings)
        if "worktree" in settings:
            _normalise_worktree(settings)

        env = settings.get("env", {})
        env = _mapping(env, "env")
        for key in ("ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY", "ANTHROPIC_MODEL"):
            if key not in env or env[key] in (None, ""):
                continue
            if not isinstance(env[key], str) or "\n" in env[key] or "\r" in env[key]:
                raise ClaudeSettingsError(f"{key} must be a single-line string")
            if key == "ANTHROPIC_BASE_URL" and not _is_http_url(env[key]):
                raise ClaudeSettingsError("ANTHROPIC_BASE_URL must be an http or https URL")
        _normalise_permissions(settings)
        _normalise_sandbox(settings)
    except ClaudeSettingsError as exc:
        errors.append(str(exc))
    return errors


def _broad_filesystem_pattern(value: str) -> bool:
    return value.strip().lower() in {"*", "**", "/", "/*", "~", "~/"}


def _broad_network_pattern(value: str) -> bool:
    return value.strip().lower() in {"*", "*.*", "0.0.0.0/0", "::/0"}


def _risk_state(settings: Mapping[str, Any]) -> set[str]:
    risks: set[str] = set()
    permissions = _normalise_permissions(settings)
    sandbox = _normalise_sandbox(settings)
    default_mode = str(permissions.get("defaultMode") or "")
    filesystem = _mapping(sandbox.get("filesystem", {}), "sandbox.filesystem")
    network = _mapping(sandbox.get("network", {}), "sandbox.network")

    if default_mode.lower() in {"bypasspermissions", "bypass_permissions", "bypass"}:
        risks.add("bypass_permissions")
    if sandbox.get("enabled") is False or filesystem.get("disabled") is True:
        risks.add("sandbox_disabled")
    if any(_broad_filesystem_pattern(item) for item in _string_list(filesystem.get("allowWrite"), "sandbox.filesystem.allowWrite")):
        risks.add("filesystem_scope_broadened")
    if any(_broad_network_pattern(item) for item in _string_list(network.get("allowedDomains"), "sandbox.network.allowedDomains")):
        risks.add("network_scope_broadened")
    return risks


def _deployment(value: object) -> ClaudeDeployment:
    selected = _mapping(value, "deployment")
    model = selected.get("model", selected.get("public_model", selected.get("publicModel")))
    base_url = selected.get("base_url", selected.get("baseUrl"))
    token = selected.get("token", selected.get("auth_token", selected.get("authToken")))
    model_text = _string(model, "deployment.model", required=True)
    base_text = _string(base_url, "deployment.base_url", required=True)
    token_text = _string(token, "deployment.token")
    assert model_text is not None and base_text is not None
    if not _is_http_url(base_text):
        raise ClaudeSettingsError("deployment.base_url must be an http or https URL")
    return ClaudeDeployment(model_text, base_text, token_text)


def apply_litellm_deployment(settings: Mapping[str, Any], deployment: object) -> dict[str, Any]:
    """Return a draft with only Claude's public LiteLLM connection fields changed."""

    selected = _deployment(deployment)
    updated = copy.deepcopy(_mapping(settings, "settings"))
    env = _mapping(updated.get("env", {}), "env")
    env.update(
        {
            "ANTHROPIC_MODEL": selected.model,
            "ANTHROPIC_BASE_URL": selected.base_url,
        }
    )
    # Direct Core callers may stage a complete deployment in one local
    # transaction. Native hosts stage this with a one-time secure capability.
    if selected.token is not None:
        env["ANTHROPIC_AUTH_TOKEN"] = selected.token
    updated["model"] = selected.model
    updated["env"] = env
    return updated


def _patch_litellm_deployment(settings: Mapping[str, Any], patch: object) -> dict[str, Any]:
    """Stage one public deployment field without requiring a complete pair."""

    data = _mapping(patch, "deployment")
    if not data or set(data).difference({"model", "base_url"}):
        raise ClaudeSettingsError("Unknown Claude deployment field")
    updated = copy.deepcopy(_mapping(settings, "settings"))
    env = _mapping(updated.get("env", {}), "env")
    if "model" in data:
        value = data["model"]
        if not isinstance(value, str) or "\n" in value or "\r" in value:
            raise ClaudeSettingsError("deployment.model must be a single-line string")
        model = value.strip()
        if model:
            updated["model"] = model
            env["ANTHROPIC_MODEL"] = model
        else:
            updated.pop("model", None)
            env.pop("ANTHROPIC_MODEL", None)
    if "base_url" in data:
        value = data["base_url"]
        if not isinstance(value, str) or "\n" in value or "\r" in value:
            raise ClaudeSettingsError("deployment.base_url must be a single-line string")
        base_url = value.strip()
        if base_url:
            if not _is_http_url(base_url):
                raise ClaudeSettingsError("deployment.base_url must be an http or https URL")
            env["ANTHROPIC_BASE_URL"] = base_url
        else:
            env.pop("ANTHROPIC_BASE_URL", None)
    if env:
        updated["env"] = env
    else:
        updated.pop("env", None)
    return updated


def risk_confirmation_codes(settings: Mapping[str, Any]) -> tuple[str, ...]:
    """Return deterministic confirmation codes for a candidate draft."""

    return tuple(sorted(_risk_state(settings)))


def _deep_merge(existing: Mapping[str, Any], patch: Mapping[str, Any]) -> dict[str, Any]:
    merged = copy.deepcopy(dict(existing))
    for key, value in patch.items():
        if value is None:
            merged.pop(key, None)
        elif isinstance(value, Mapping) and isinstance(merged.get(key), Mapping):
            merged[key] = _deep_merge(_mapping(merged[key]), value)
        else:
            merged[key] = copy.deepcopy(value)
    return merged


def _reject_unknown_patch_fields(value: object, allowed: Sequence[str], label: str) -> dict[str, Any]:
    patch = _mapping(value, label)
    if set(patch).difference(allowed):
        raise ClaudeSettingsError("Unknown Claude Settings field")
    return patch


def _validate_structured_patch(data: Mapping[str, Any]) -> None:
    """Keep ordinary patch actions on the documented UI-owned surface."""

    unknown = set(data).difference(_STRUCTURED_PATCH_FIELDS)
    if unknown:
        raise ClaudeSettingsError("Unknown Claude Settings field")
    if "fallbackModel" in data:
        _normalise_fallback_model(data["fallbackModel"])
    if "attribution" in data and data["attribution"] is not None:
        attribution = _reject_unknown_patch_fields(
            data["attribution"],
            _ATTRIBUTION_FIELDS,
            "attribution",
        )
        _normalise_attribution({"attribution": attribution}, allow_unset=True)
    if "autoMode" in data and data["autoMode"] is not None:
        auto_mode = _reject_unknown_patch_fields(data["autoMode"], _AUTO_MODE_FIELDS, "autoMode")
        _normalise_auto_mode({"autoMode": auto_mode}, allow_unset=True)
    if "vimInsertModeRemaps" in data and data["vimInsertModeRemaps"] is not None:
        _normalise_vim_insert_mode_remaps(data["vimInsertModeRemaps"], allow_unset=True)
    if "voice" in data and data["voice"] is not None:
        voice = _reject_unknown_patch_fields(
            data["voice"],
            (*_VOICE_BOOLEAN_FIELDS, "mode"),
            "voice",
        )
        _normalise_voice({"voice": voice}, allow_unset=True)
    if "skillOverrides" in data and data["skillOverrides"] is not None:
        _normalise_skill_overrides(data["skillOverrides"], allow_unset=True)
    if "spinnerTipsOverride" in data and data["spinnerTipsOverride"] is not None:
        spinner_tips = _reject_unknown_patch_fields(
            data["spinnerTipsOverride"],
            ("tips", "excludeDefault"),
            "spinnerTipsOverride",
        )
        _normalise_spinner_tips_override({"spinnerTipsOverride": spinner_tips}, allow_unset=True)
    if "spinnerVerbs" in data and data["spinnerVerbs"] is not None:
        spinner_verbs = _reject_unknown_patch_fields(
            data["spinnerVerbs"],
            ("verbs", "mode"),
            "spinnerVerbs",
        )
        _normalise_spinner_verbs({"spinnerVerbs": spinner_verbs}, allow_unset=True)
    if "worktree" in data and data["worktree"] is not None:
        worktree = _reject_unknown_patch_fields(
            data["worktree"],
            ("baseRef", "bgIsolation"),
            "worktree",
        )
        _normalise_worktree({"worktree": worktree}, allow_unset=True)
    # A null block is the delete marker `_deep_merge` understands, so it must
    # pass validation on its way to the normaliser rather than fail as a
    # non-object.
    if data.get("permissions") is not None:
        _reject_unknown_patch_fields(
            data["permissions"],
            ("defaultMode", *_PERMISSION_DISABLE_LITERAL_FIELDS, *_PERMISSION_LIST_FIELDS),
            "permissions",
        )
    if data.get("sandbox") is None:
        return
    sandbox = _reject_unknown_patch_fields(
        data["sandbox"],
        (*_SANDBOX_BOOLEAN_FIELDS, *_SANDBOX_LIST_FIELDS, "filesystem", "network"),
        "sandbox",
    )
    if sandbox.get("filesystem") is not None:
        _reject_unknown_patch_fields(
            sandbox["filesystem"],
            (*_FILESYSTEM_BOOLEAN_FIELDS, *_FILESYSTEM_LIST_FIELDS),
            "sandbox.filesystem",
        )
    if sandbox.get("network") is not None:
        _reject_unknown_patch_fields(
            sandbox["network"],
            (*_NETWORK_BOOLEAN_FIELDS, *_NETWORK_LIST_FIELDS, *_NETWORK_PORT_FIELDS),
            "sandbox.network",
        )


def _normalise_structured_patch(data: Mapping[str, Any]) -> dict[str, Any]:
    """Canonicalize a UI-owned patch before it reaches the draft.

    Validation helpers deliberately trim user-facing strings and lists.  Apply
    those results here so snapshots and persisted JSON cannot disagree, while
    retaining `None` as the explicit delete marker used by `_deep_merge`.
    """

    def retain_unsets(source: Mapping[str, Any], normalized: Mapping[str, Any]) -> dict[str, Any]:
        return {
            key: None if value is None else copy.deepcopy(normalized[key])
            for key, value in source.items()
            if key in normalized or value is None
        }

    result = copy.deepcopy(dict(data))
    for key in _TOP_LEVEL_STRING_FIELDS:
        if key not in result or result[key] is None:
            continue
        result[key] = _normalise_auto_updates_channel(result[key]) if key == "autoUpdatesChannel" else _string(result[key], key)
    for key in _TOP_LEVEL_DISABLE_LITERAL_FIELDS:
        if key in result and result[key] is not None:
            result[key] = _disable_literal(result[key], key)
    for key in _TOP_LEVEL_UNIT_INTERVAL_FIELDS:
        if key in result and result[key] is not None:
            result[key] = _unit_interval(result[key], key, allow_zero=True)
    for key in _TOP_LEVEL_UNIT_FRACTION_FIELDS:
        if key in result and result[key] is not None:
            result[key] = _unit_interval(result[key], key, allow_zero=False)
    for key in _TOP_LEVEL_POSITIVE_INTEGER_FIELDS:
        if key in result and result[key] is not None:
            result[key] = _positive_integer(result[key], key)
    if "cleanupPeriodDays" in result and result["cleanupPeriodDays"] is not None:
        result["cleanupPeriodDays"] = _positive_integer(result["cleanupPeriodDays"], "cleanupPeriodDays")
    for key in _TOP_LEVEL_BOOLEAN_FIELDS:
        if key in result and result[key] is not None and not isinstance(result[key], bool):
            raise ClaudeSettingsError(f"{key} must be true or false")
    for key in _TOP_LEVEL_LIST_FIELDS:
        if key in result and result[key] is not None:
            result[key] = _string_list(result[key], key)
    if "fallbackModel" in result and result["fallbackModel"] is not None:
        result["fallbackModel"] = _normalise_fallback_model(result["fallbackModel"])
    if "attribution" in result and result["attribution"] is not None:
        attribution = _mapping(result["attribution"], "attribution")
        result["attribution"] = retain_unsets(
            attribution,
            _normalise_attribution({"attribution": attribution}, allow_unset=True),
        )
    if "autoMode" in result and result["autoMode"] is not None:
        auto_mode = _mapping(result["autoMode"], "autoMode")
        result["autoMode"] = retain_unsets(
            auto_mode,
            _normalise_auto_mode({"autoMode": auto_mode}, allow_unset=True),
        )
    if "vimInsertModeRemaps" in result and result["vimInsertModeRemaps"] is not None:
        remaps = _mapping(result["vimInsertModeRemaps"], "vimInsertModeRemaps")
        result["vimInsertModeRemaps"] = retain_unsets(
            remaps,
            _normalise_vim_insert_mode_remaps(remaps, allow_unset=True),
        )
    if "voice" in result and result["voice"] is not None:
        voice = _mapping(result["voice"], "voice")
        result["voice"] = retain_unsets(
            voice,
            _normalise_voice({"voice": voice}, allow_unset=True),
        )
    if "skillOverrides" in result and result["skillOverrides"] is not None:
        overrides = _mapping(result["skillOverrides"], "skillOverrides")
        normalized_overrides = _normalise_skill_overrides(overrides, allow_unset=True)
        result["skillOverrides"] = {
            name.strip(): None if mode is None else normalized_overrides[name.strip()]
            for name, mode in overrides.items()
        }
    if "spinnerTipsOverride" in result and result["spinnerTipsOverride"] is not None:
        spinner_tips = _mapping(result["spinnerTipsOverride"], "spinnerTipsOverride")
        result["spinnerTipsOverride"] = retain_unsets(
            spinner_tips,
            _normalise_spinner_tips_override({"spinnerTipsOverride": spinner_tips}, allow_unset=True),
        )
    if "spinnerVerbs" in result and result["spinnerVerbs"] is not None:
        spinner_verbs = _mapping(result["spinnerVerbs"], "spinnerVerbs")
        result["spinnerVerbs"] = retain_unsets(
            spinner_verbs,
            _normalise_spinner_verbs({"spinnerVerbs": spinner_verbs}, allow_unset=True),
        )
    if "worktree" in result and result["worktree"] is not None:
        worktree = _mapping(result["worktree"], "worktree")
        result["worktree"] = retain_unsets(
            worktree,
            _normalise_worktree({"worktree": worktree}, allow_unset=True),
        )
    if "permissions" in result and result["permissions"] is not None:
        permissions = _mapping(result["permissions"], "permissions")
        normalized_permissions: dict[str, Any] = {}
        if "defaultMode" in permissions:
            normalized_permissions["defaultMode"] = None if permissions["defaultMode"] is None else _string(permissions["defaultMode"], "permissions.defaultMode")
        for key in _PERMISSION_DISABLE_LITERAL_FIELDS:
            if key in permissions:
                normalized_permissions[key] = None if permissions[key] is None else _disable_literal(permissions[key], f"permissions.{key}")
        for key in _PERMISSION_LIST_FIELDS:
            if key in permissions:
                normalized_permissions[key] = None if permissions[key] is None else _string_list(permissions[key], f"permissions.{key}")
        result["permissions"] = normalized_permissions
    if "sandbox" in result and result["sandbox"] is not None:
        sandbox = _mapping(result["sandbox"], "sandbox")
        normalized_sandbox: dict[str, Any] = {}
        for key in _SANDBOX_BOOLEAN_FIELDS:
            if key in sandbox:
                if sandbox[key] is None:
                    normalized_sandbox[key] = None
                elif not isinstance(sandbox[key], bool):
                    raise ClaudeSettingsError(f"sandbox.{key} must be true or false")
                else:
                    normalized_sandbox[key] = sandbox[key]
        for key in _SANDBOX_LIST_FIELDS:
            if key in sandbox:
                normalized_sandbox[key] = None if sandbox[key] is None else _string_list(sandbox[key], f"sandbox.{key}")
        if "filesystem" in sandbox and sandbox["filesystem"] is None:
            normalized_sandbox["filesystem"] = None
        elif "filesystem" in sandbox:
            filesystem = _mapping(sandbox["filesystem"], "sandbox.filesystem")
            normalized_filesystem: dict[str, Any] = {}
            for key in _FILESYSTEM_BOOLEAN_FIELDS:
                if key in filesystem:
                    if filesystem[key] is None:
                        normalized_filesystem[key] = None
                    elif not isinstance(filesystem[key], bool):
                        raise ClaudeSettingsError(f"sandbox.filesystem.{key} must be true or false")
                    else:
                        normalized_filesystem[key] = filesystem[key]
            for key in _FILESYSTEM_LIST_FIELDS:
                if key in filesystem:
                    normalized_filesystem[key] = None if filesystem[key] is None else _string_list(filesystem[key], f"sandbox.filesystem.{key}")
            normalized_sandbox["filesystem"] = normalized_filesystem
        if "network" in sandbox and sandbox["network"] is None:
            normalized_sandbox["network"] = None
        elif "network" in sandbox:
            network = _mapping(sandbox["network"], "sandbox.network")
            normalized_network: dict[str, Any] = {}
            for key in _NETWORK_BOOLEAN_FIELDS:
                if key in network:
                    if network[key] is None:
                        normalized_network[key] = None
                    elif not isinstance(network[key], bool):
                        raise ClaudeSettingsError(f"sandbox.network.{key} must be true or false")
                    else:
                        normalized_network[key] = network[key]
            for key in _NETWORK_LIST_FIELDS:
                if key in network:
                    normalized_network[key] = None if network[key] is None else _string_list(network[key], f"sandbox.network.{key}")
            for key in _NETWORK_PORT_FIELDS:
                if key in network:
                    normalized_network[key] = None if network[key] is None else _positive_integer(network[key], f"sandbox.network.{key}")
            normalized_sandbox["network"] = normalized_network
        result["sandbox"] = normalized_sandbox
    return result


class ClaudeSettingsDomain:
    """Core-owned drafts for Claude Code and Claude Desktop 3P settings."""

    name = DOMAIN_NAME

    def __init__(
        self,
        settings_path: pathlib.Path | str | None = None,
        *,
        loader: Callable[[pathlib.Path], tuple[str, bool]] | None = None,
        desktop_config_library_path: pathlib.Path | str | None = None,
        desktop_loader: Callable[[pathlib.Path], tuple[str, bool]] | None = None,
        developer_settings_path: pathlib.Path | str | None = None,
        developer_loader: Callable[[pathlib.Path], tuple[str, bool]] | None = None,
        runtime_config_path: pathlib.Path | str | None = None,
        runtime_settings_path: pathlib.Path | str | None = None,
        runtime_root: pathlib.Path | str | None = None,
    ):
        self.settings_path = pathlib.Path(settings_path).expanduser() if settings_path else default_settings_path()
        self._loader = loader or _safe_read
        self.runtime_config_path = (
            pathlib.Path(runtime_config_path).expanduser()
            if runtime_config_path is not None
            else _default_provider_config_path()
        )
        # Generated model list ownership is recorded in the app-state root.
        self.app_state_root = _app_state_root(
            runtime_root, runtime_settings_path, runtime_config_path
        )
        # The installation this domain describes.  A registry read on its
        # behalf (the published window) has to answer from the same documents,
        # or a domain built against a test or portable root would read the
        # user's own catalog cache.
        self._runtime_root = self.app_state_root
        # The app's own proxy endpoint, resolved once per document load rather
        # than per snapshot: it reads the runtime settings and the large
        # runtime configuration while snapshots are polled with a window open.
        self._local_api_base_url: str | None = None
        self._local_api_key = ""
        self.refresh_local_api_endpoint()
        # Production uses both official sources.  Tests and callers that pass
        # an explicit Claude Code path stay isolated unless they also provide
        # an explicit Desktop library.
        desktop_enabled = desktop_config_library_path is not None or settings_path is None
        self._desktop = (
            ClaudeDesktopConfig(desktop_config_library_path, loader=desktop_loader)
            if desktop_enabled
            else None
        )
        developer_enabled = developer_settings_path is not None or settings_path is None
        self._developer = (
            ClaudeDeveloperSettings(developer_settings_path, loader=developer_loader)
            if developer_enabled
            else None
        )
        self._raw: dict[str, Any] = {}
        self._draft: dict[str, Any] = {}
        self._exists = False
        self._baseline_bytes: bytes | None = None
        self._revision = 0
        self.reload()

    def reload(self) -> dict[str, Any]:
        self.refresh_local_api_endpoint()
        text, exists = self._loader(self.settings_path)
        try:
            loaded = json.loads(text) if text.strip() else {}
        except json.JSONDecodeError:
            raise ClaudeSettingsError(_SAFE_ERROR) from None
        if not isinstance(loaded, dict):
            raise ClaudeSettingsError(_SAFE_ERROR)
        if validate_settings(loaded):
            raise ClaudeSettingsError("Claude Settings contains invalid values")
        self._raw = copy.deepcopy(loaded)
        self._draft = copy.deepcopy(loaded)
        self._exists = exists
        self._baseline_bytes = text.encode("utf-8") if exists else None
        if self._desktop is not None:
            self._desktop.reload()
        if self._developer is not None:
            self._developer.reload()
        self._drop_empty_desktop_model_list()
        self._retire_generated_desktop_list()
        self._prefer_one_million_context()
        self._revision += 1
        return self.snapshot()

    def persistence_paths(self) -> tuple[pathlib.Path, ...]:
        paths = [self.settings_path]
        if self._desktop is not None:
            paths.extend(self._desktop.persistence_paths())
        if self._developer is not None:
            paths.extend(self._developer.persistence_paths())
        return tuple(dict.fromkeys(paths))

    def client_files(self) -> list[dict[str, Any]]:
        """Describe the Claude documents for the external-settings listing.

        Claude Desktop keeps its active third-party configuration in a
        library file named after the applied id; an empty library has no
        active file yet, so the listing falls back to the library directory
        that owns the next one.
        """

        rows: list[dict[str, Any]] = []

        def describe(
            document: str,
            path: pathlib.Path,
            *,
            app: str,
            name: str | None = None,
        ) -> None:
            try:
                details = path.lstat()
                exists = stat.S_ISREG(details.st_mode)
            except OSError:
                exists = False
            rows.append(
                {
                    "id": f"claude.{document}",
                    # Both apps are one entry in the pane's rail, and ``app``
                    # is what separates their file groups inside it.
                    "client": "claude",
                    "app": app,
                    "domain": self.name,
                    "document": document,
                    "name": name or path.name,
                    "path": str(path),
                    "language": "json",
                    "exists": exists,
                }
            )

        # Claude Code and Claude Desktop are one product with two apps:
        # ``~/.claude/settings.json`` belongs to the CLI, while the Desktop app
        # owns its third-party inference library and developer settings.  The
        # pane draws them under one Claude entry and groups the files by app,
        # so an edit never looks like it belongs to the other one.
        describe("settings", self.settings_path, app="claudeCode")
        if self._desktop is not None:
            active = self._desktop.desktop_config_path
            describe(
                "desktop",
                active if active is not None else self._desktop.config_library_path,
                app="claudeDesktop",
                name=None if active is not None else "configLibrary",
            )
        if self._developer is not None:
            describe("developer", self._developer.path, app="claudeDesktop")
        return rows

    def external_disk_state(self) -> dict[str, bool]:
        """Compare the current settings file with the last reload/apply baseline."""

        current = _current_bytes(self.settings_path)
        changed = current != self._baseline_bytes
        # The plugin rewrites its picker and window table on every sync.  Those
        # fields belong to it, not to an edit this window has to reconcile, so
        # a plugin-only rewrite must not raise the disk-changed prompt.  Apply
        # adopts them from disk; any other field still conflicts normally.
        if changed and self._plugin_only_external_change(current):
            changed = False
        if self._desktop is not None:
            changed = changed or self._desktop.external_disk_state()["changed"]
        if self._developer is not None:
            changed = changed or self._developer.external_disk_state()["changed"]
        return {"changed": changed, "exists": current is not None}

    def _plugin_only_external_change(self, current: bytes | None) -> bool:
        if current is None or not self.plugin_owns_model_list():
            return False
        try:
            disk = json.loads(current.decode("utf-8")) if current.strip() else {}
        except (UnicodeDecodeError, json.JSONDecodeError):
            return False
        if not isinstance(disk, dict):
            return False
        disk_rest = {key: value for key, value in disk.items() if key not in _PLUGIN_OWNED_FIELDS}
        raw_rest = {key: value for key, value in self._raw.items() if key not in _PLUGIN_OWNED_FIELDS}
        return disk_rest == raw_rest

    def external_disk_identity(self) -> str:
        """Return an opaque content identity used only by the Core conflict tracker."""

        current = _current_bytes(self.settings_path)
        if self._desktop is None and self._developer is None:
            if current is None:
                return "missing"
            return hashlib.sha256(b"present\0" + current).hexdigest()
        digest = hashlib.sha256(b"missing\0" if current is None else b"present\0" + current)
        if self._desktop is not None:
            digest.update(self._desktop.external_disk_identity().encode("ascii"))
        if self._developer is not None:
            digest.update(self._developer.external_disk_identity().encode("ascii"))
        return digest.hexdigest()

    def rebase_external_disk(self) -> dict[str, Any]:
        """Accept the current disk bytes as Apply's baseline without touching the draft."""

        current = _current_bytes(self.settings_path)
        self._baseline_bytes = current
        if self._desktop is not None:
            self._desktop.rebase_external_disk()
        if self._developer is not None:
            self._developer.rebase_external_disk()
        self._revision += 1
        return self.snapshot()

    def _safe_projection(self, settings: Mapping[str, Any]) -> dict[str, Any]:
        env = _mapping(settings.get("env", {}), "env")
        permissions = _normalise_permissions(settings)
        sandbox = _normalise_sandbox(settings)
        model = settings.get("model")
        if not isinstance(model, str) or not model:
            model = env.get("ANTHROPIC_MODEL") if isinstance(env.get("ANTHROPIC_MODEL"), str) else None

        safe_permissions: dict[str, Any] = {
            # Permission rules and excluded commands can carry local paths,
            # command arguments, or credentials. The structured snapshot only
            # indicates whether they exist; the native raw editor is the sole
            # route that can view or edit their full text.
            "allow": _redacted_list(permissions["allow"]),
            "ask": _redacted_list(permissions["ask"]),
            "deny": _redacted_list(permissions["deny"]),
            "additionalDirectories": _redacted_list(permissions["additionalDirectories"]),
        }
        if permissions.get("defaultMode") is not None:
            safe_permissions["defaultMode"] = permissions["defaultMode"]
        for key in _PERMISSION_DISABLE_LITERAL_FIELDS:
            if key in permissions:
                safe_permissions[key] = permissions[key]

        safe_sandbox: dict[str, Any] = {}
        for key in _SANDBOX_BOOLEAN_FIELDS:
            if key in sandbox:
                safe_sandbox[key] = sandbox[key]
        if "excludedCommands" in sandbox:
            safe_sandbox["excludedCommands"] = _redacted_list(sandbox["excludedCommands"])
        filesystem = _mapping(sandbox.get("filesystem", {}), "sandbox.filesystem")
        if filesystem:
            safe_filesystem: dict[str, Any] = {}
            for key in _FILESYSTEM_BOOLEAN_FIELDS:
                if key in filesystem:
                    safe_filesystem[key] = filesystem[key]
            for key in _FILESYSTEM_LIST_FIELDS:
                if key in filesystem:
                    safe_filesystem[key] = _redacted_list(filesystem[key])
            safe_sandbox["filesystem"] = safe_filesystem
        network = _mapping(sandbox.get("network", {}), "sandbox.network")
        if network:
            safe_network: dict[str, Any] = {}
            for key in _NETWORK_BOOLEAN_FIELDS:
                if key in network:
                    safe_network[key] = network[key]
            for key in _NETWORK_PORT_FIELDS:
                if key in network:
                    safe_network[key] = network[key]
            for key in _NETWORK_LIST_FIELDS:
                if key in network:
                    if key in {"allowedDomains", "deniedDomains", "allowUnixSockets"}:
                        safe_network[key] = _redacted_list(network[key])
                    else:
                        safe_network[key] = copy.deepcopy(network[key])
            safe_sandbox["network"] = safe_network

        result: dict[str, Any] = {
            "model": model if isinstance(model, str) else None,
            "token_configured": bool(env.get("ANTHROPIC_AUTH_TOKEN") or env.get("ANTHROPIC_API_KEY")),
            "gateway_configured": bool(env.get("ANTHROPIC_BASE_URL")),
            "gateway_url": _public_gateway_url(env.get("ANTHROPIC_BASE_URL")),
            # A memory directory is a local path.  Its presence is useful to
            # the structured UI, but its value remains available only through
            # the trusted native raw editor.
            "autoMemoryDirectoryConfigured": bool(settings.get("autoMemoryDirectory")),
            "permissions": safe_permissions,
            "sandbox": safe_sandbox,
            "risk_confirmations": sorted(_risk_state(settings)),
            "file_exists": self._exists,
            "revision": self._revision,
        }
        for key in _TOP_LEVEL_STRING_FIELDS:
            if key != "model" and key in settings:
                result[key] = _normalise_auto_updates_channel(settings[key]) if key == "autoUpdatesChannel" else _string(settings[key], key)
        for key in _TOP_LEVEL_DISABLE_LITERAL_FIELDS:
            if key in settings:
                result[key] = _disable_literal(settings[key], key)
        for key in _TOP_LEVEL_UNIT_INTERVAL_FIELDS:
            if key in settings:
                result[key] = _unit_interval(settings[key], key, allow_zero=True)
        for key in _TOP_LEVEL_UNIT_FRACTION_FIELDS:
            if key in settings:
                result[key] = _unit_interval(settings[key], key, allow_zero=False)
        for key in _TOP_LEVEL_POSITIVE_INTEGER_FIELDS:
            if key in settings:
                result[key] = _positive_integer(settings[key], key)
        if "fallbackModel" in settings:
            result["fallbackModel"] = _normalise_fallback_model(settings["fallbackModel"])
        for key in _TOP_LEVEL_BOOLEAN_FIELDS:
            if key in settings:
                result[key] = settings[key]
        for key in _TOP_LEVEL_LIST_FIELDS:
            if key in settings:
                result[key] = copy.deepcopy(_string_list(settings[key], key))
        if "attribution" in settings:
            result["attribution"] = _normalise_attribution(settings)
        if "autoMode" in settings:
            result["autoMode"] = _normalise_auto_mode(settings)
        if "vimInsertModeRemaps" in settings:
            result["vimInsertModeRemaps"] = _normalise_vim_insert_mode_remaps(settings["vimInsertModeRemaps"])
        if "voice" in settings:
            result["voice"] = _normalise_voice(settings)
        if "skillOverrides" in settings:
            result["skillOverrides"] = _normalise_skill_overrides(settings["skillOverrides"])
        if "spinnerTipsOverride" in settings:
            result["spinnerTipsOverride"] = _normalise_spinner_tips_override(settings)
        if "spinnerVerbs" in settings:
            result["spinnerVerbs"] = _normalise_spinner_verbs(settings)
        if "worktree" in settings:
            result["worktree"] = _normalise_worktree(settings)
        if "cleanupPeriodDays" in settings:
            result["cleanupPeriodDays"] = _positive_integer(settings["cleanupPeriodDays"], "cleanupPeriodDays")
        return result

    # -- the clients' model lists -------------------------------------------

    def _public_model_rows(self) -> list[dict[str, object]]:
        """The routes a picker may offer, with the window each one publishes.

        The names come from the routes document and the numbers from
        ``ModelContextRegistry.record_for`` -- the same resolution the pane
        shows and the discovery view states.  Neither is read from this app's
        own ``/v1/models``: that answer is a second reading assembled by the
        proxy (LiteLLM resolves a window there from its cost map, which is not
        the window this app publishes), and it also means a background pass
        cannot refresh a client document while the proxy is starting, reloading,
        or stopped.
        """

        names = self._public_models()
        if not names:
            return []
        return [{"id": name, "max_input_tokens": self._published_window(name)} for name in names]

    def _public_models(self) -> list[str] | None:
        """The public names this app's own configuration serves, or ``None``.

        ``None`` and an empty list are different answers.  An unreadable or
        empty document is no observation and must not rewrite a client's picker,
        while a document that lists routes is the app's own statement about what
        it serves.  Ordering and the image/video-generator filter are
        ``codex_config.configured_exposed_models``', so every picker this app
        writes places a route in the same spot and never offers a route that
        cannot hold a conversation.
        """

        from .. import codex_config

        try:
            document = codex_config.load_yaml(self.runtime_config_path)
        except Exception:
            return None
        names = codex_config.configured_exposed_models(document)
        return names or None

    def code_model_list_names(self) -> list[str]:
        """The model IDs Claude Code's own picker currently offers.

        These are the ids the client sends, which for a third-party route is
        the derived alias (``_code_picker_id``), not the public name.
        """

        value = self._draft.get("modelPicker")
        options = value.get("options") if isinstance(value, Mapping) else None
        if not isinstance(options, list):
            return []
        names: list[str] = []
        for item in options:
            model = item.get("model") if isinstance(item, Mapping) else item
            if isinstance(model, str) and model.strip():
                names.append(model.strip())
        return names

    def code_model_list_public_names(self) -> list[str]:
        """The public routes this picker's ids name, in the picker's order.

        The generated list is compared with the router's public names, and a
        row names an alias; resolving one back is what makes that comparison a
        comparison of routes rather than of spellings.  An id this router does
        not serve (a route that was removed) resolves to itself, which reads as
        a difference and regenerates the list.
        """

        public = self._public_models() or []
        resolved: list[str] = []
        for model_id in self.code_model_list_names():
            resolved.append(claude_aliases.resolve_alias(model_id, public) or model_id)
        return resolved

    def code_model_list_enabled(self) -> bool:
        """Whether Claude Code's picker is this app's list, not its built-in one.

        The lineup alone is not the answer: a lineup that only *adds* rows
        leaves Claude's built-in models beside this router's names, and a user
        who came here to route Claude through this app would then be shown
        models it cannot serve.  The switch means "this list, alone", which is
        exactly ``replaceBuiltInOptions``.
        """

        value = self._draft.get("modelPicker")
        return isinstance(value, Mapping) and value.get("replaceBuiltInOptions") is True

    def plugin_owns_model_list(self) -> bool:
        """Whether the model list plugin, not this app, writes this picker.

        Both halves are needed.  Claude Code runs a plugin's hooks only while
        the client's own document enables that plugin (``enabledPlugins``), so
        a plugin the host switched off maintains nothing.  The plugin writes
        this host's list only while its own configuration has the target on, so
        a plugin that is on but has Claude's target off leaves the picker this
        app restored alone.  This is the Claude counterpart of the Codex
        domain's ``_plugin_enabled_in_host`` check on the plugin's catalog
        pointer, and it is why ``target_initialized`` is not used: a target that
        was enabled once and later disabled does not keep the file retired.
        """

        from ..model_list_plugin import target_enabled

        def names_plugin(value: object) -> bool:
            return isinstance(value, Mapping) and any(
                enabled is True and "model-list-plugin" in str(name)
                for name, enabled in value.items()
            )

        host_enabled = names_plugin(self._draft.get("enabledPlugins"))
        if not host_enabled:
            # The plugin manager writes ``enabledPlugins`` on disk, not through
            # this domain's draft.  A takeover that just enabled the host would
            # otherwise be invisible here until the next reload, and the next
            # Apply would write the old picker back over the plugin's.
            try:
                text, exists = self._loader(self.settings_path)
                disk = json.loads(text) if exists and text.strip() else {}
            except (OSError, ValueError, json.JSONDecodeError):
                disk = {}
            host_enabled = names_plugin(disk.get("enabledPlugins")) if isinstance(disk, Mapping) else False
        if not host_enabled:
            return False
        # While this app's own API is in use, an installed and host-enabled
        # plugin owns the list even if its target switch is paused.  The app
        # must not become the second writer just because someone stopped the
        # plugin; the plugin card reports the pause and the list stays as it
        # was.
        if self.code_uses_yrapi_api():
            return True
        return target_enabled("claude")

    def _plugin_owns_document(self, document: Mapping[str, Any]) -> bool:
        """Whether the plugin owns the list after ``document`` is written."""

        previous = self._draft
        self._draft = dict(document)
        try:
            return self.plugin_owns_model_list()
        finally:
            self._draft = previous

    def desktop_model_list_enabled(
        self, state: Mapping[str, Any] | None = None
    ) -> bool:
        """Whether Claude Desktop's picker list is the one this app generated.

        Claude Desktop has a single model list, so "the switch is on" is the
        same question as "this file still carries the list this app wrote".
        The record of what was generated answers it: a profile copied in from
        elsewhere holds its own models, and claiming those as this app's would
        let a refresh overwrite a list the user brought with them.

        The test is containment, not equality, and it holds in both
        directions.  Desktop deletes every entry it cannot map onto an Anthropic
        model, so a list this app wrote can come back *shorter* than the record;
        and a write that failed after the record was stored leaves the file
        *longer* than it.  Equality would read either state as "off" and no
        refresh would ever repair the file -- which is exactly where a user is
        left holding a warning this app cannot clear for them.
        """

        if self._desktop is None:
            return False
        generated = set(
            _generated_models_from_state(state, "claudeDesktop")
            if state is not None
            else read_generated_models(self.app_state_root, "claudeDesktop")
        )
        if not generated:
            return False
        current = set(self._desktop.snapshot().get("model_names") or [])
        return bool(current) and (current.issubset(generated) or generated.issubset(current))

    def desktop_model_entries(self) -> list[dict[str, str]]:
        """The ``inferenceModels`` rows for this router's public models.

        Derived, never configured: a public name Claude Desktop keeps is
        written as itself, so the picker renders the model's own display name
        and Effort control; every other public name gets the alias
        ``claude_aliases`` derives for it, with the public name as
        ``labelOverride`` and the proxy resolving that alias back.  A route
        added later is covered without anybody editing a list.
        """

        names = self._public_models() or []
        aliases = claude_aliases.alias_index(names)
        rows: list[dict[str, str]] = []
        for name in names:
            if claude_aliases.desktop_keeps_model_id(name):
                rows.append({"name": name})
                continue
            alias = claude_aliases.claude_desktop_alias(name)
            if aliases.get(alias) != name:
                continue
            rows.append({"name": alias, "labelOverride": name})
        # Rows keep the order of the public names they were derived from, and
        # that order is already the picker's: ``codex_config.local_exposed_models``
        # answers every name this app writes alphabetically, case-insensitively,
        # and a row's ``labelOverride`` is that same public name -- so the label a
        # person reads is what the list is ordered by, without a sort here.
        return rows

    def _published_window(self, name: str) -> int | None:
        """The window this app publishes for one route.

        ``ModelContextRegistry.record_for`` is the single resolution the pane's
        published context and the managed Codex catalog already read, and
        ``proxy.claude_desktop_listing`` asks it for the discovery view.  Asking
        it here is what makes the terminal's number the same number as the one a
        person sees in the app: the two used to differ whenever LiteLLM's
        listing stated nothing for a route the registry had an answer for, and
        the session then reported the client's 200k default on top of it.

        At or above 1M the answer is exactly 1M -- the client has one
        large-window spelling and its per-model setting accepts 100k..1M.
        """

        try:
            from ..model_catalog import _image_filter_registry

            window = int(
                _image_filter_registry(
                    self._runtime_root, self.runtime_config_path
                ).record_for(name).context_window
            )
        except Exception:
            return None
        if window <= 0:
            return None
        return min(window, 1_000_000)

    def _code_picker_id(self, name: str, max_input_tokens: object = None) -> str:
        """The id Claude Code's picker names for one public route.

        One id space for both Claude apps.  Claude Desktop's Code tab launches
        this same Claude Code with the id the discovery view published -- the
        derived alias, a public name the client keeps as written, and a 1M
        route's spelling with the client's ``[1m]`` suffix -- so a picker keyed
        by the public name would describe a model the desktop session never
        asks for, and every context setting would have to be written twice
        (once per spelling).  Naming the published id here is what makes one
        row, one ``modelSettings`` entry and one behavior target serve both
        apps; the proxy resolves either spelling back through
        ``claude_aliases``.

        A route this app publishes at 1M carries the suffix too, because that
        is the id the desktop session sends: one route under two spellings would
        split ``modelSettings`` again the moment one of the two apps addressed
        it.  It also states the window by name instead of only by substitute
        (``behavesAs``), and the discovery view suffixes the same set from the
        same number (``desktop_model_rows``), so the two agree by construction.
        A public name the client already keeps is suffixed there too, for the
        same reason: without it the picker answers its own catalogue row with a
        second, standard entry beside the 1M one.

        ``max_input_tokens`` is the number this app publishes for the route --
        the one its own pane shows and its ``/v1/models`` answers.  At or above
        1M that number *is* 1M: the client has one large-window spelling, and
        every surface here clamps to the same ceiling.
        """

        return claude_picker.published_id(name, max_input_tokens)

    def _code_route_window(self, name: str) -> object:
        """The window this app states for one of its own routes.

        The route's own ``max_input_tokens`` first, then ``_published_window``
        -- the precedence ``record_for`` already documents: a window declared
        on the route wins over registry metadata, and the registry answers only
        where the route states nothing.  Reversed, a route that declares 1M was
        spelled with the unknown-model placeholder's plain id whenever the
        registry held no record for it, so the session got the client's 200k
        default on top of a route this app publishes at 1M.
        """

        for row in self._public_model_rows():
            if str(row.get("id") or "") == name:
                declared = row.get("max_input_tokens")
                if isinstance(declared, int) and not isinstance(declared, bool) and declared > 0:
                    return declared
                break
        return self._published_window(name)

    def _code_published_id(self, name: str) -> str:
        """The id this app publishes for a route, or ``name`` unchanged.

        A client pointed at this proxy has to name the route the way this app
        publishes it.  The public name is not that: a gateway id has no
        catalogue entry in the client, so a session launched with it answers
        the client's 200k default however wide the route is, and the row that
        carries the window (``behavesAs`` and the ``[1m]`` name) is looked up
        by id.  A name this router does not serve -- a deployment id, a model
        written by hand -- comes back as it was.
        """

        raw = str(name or "").strip()
        served = self._public_models() or []
        if not raw or not served:
            return name
        stripped = claude_aliases.context_suffix_free(raw)
        if stripped in served:
            route = stripped
        else:
            resolved = claude_aliases.resolve_alias(raw, served)
            if resolved is None:
                return name
            route = resolved
        return self._code_picker_id(route, self._code_route_window(route))

    def _code_launch_model_apply(
        self,
        candidate: dict[str, Any],
        names: Sequence[str],
        options: object,
    ) -> bool:
        """Launch the client with the id this picker names for its route.

        The file names every route by the id the client sends
        (``_code_picker_id``) and ``behavesAs`` rides on that row, so a client
        launched with the public name has nothing to look it up by: its session
        reports the client's 200k default and drops the Effort ladder, however
        wide the route is.  One id space means the launch spelling is moved
        onto the row's own id -- a 1M route is launched as ``<id>[1m]``, which
        is the name stating the window.

        Only while this client's env names this proxy (a client on another
        provider has no row here), and only onto an id this file actually
        names: a deployment id or a model written by hand resolves to no row
        and stays.
        """

        env = candidate.get("env")
        if not isinstance(env, Mapping):
            return False
        if not self._code_uses_local_api(candidate):
            return False
        rows = options if isinstance(options, list) else []
        published = {
            name: row["model"]
            for name, row in zip(names, rows)
            if isinstance(row, Mapping) and isinstance(row.get("model"), str)
        }
        if not published:
            return False
        chosen = env.get("ANTHROPIC_MODEL")
        if not isinstance(chosen, str) or not chosen.strip():
            chosen = candidate.get("model")
        if not isinstance(chosen, str) or not chosen.strip():
            return False
        current = chosen.strip()
        stripped = claude_aliases.context_suffix_free(current)
        route = stripped if stripped in published else claude_aliases.resolve_alias(current, published)
        wanted = published.get(route) if isinstance(route, str) else None
        if not wanted or wanted == current:
            return False
        if isinstance(env.get("ANTHROPIC_MODEL"), str):
            env = dict(env)
            env["ANTHROPIC_MODEL"] = wanted
            candidate["env"] = env
        current_model = candidate.get("model")
        if isinstance(current_model, str) and current_model.strip() == current:
            candidate["model"] = wanted
        return True

    def _code_picker(self, names: Sequence[str], existing: object = None) -> dict[str, Any]:
        """A picker lineup for one public-model list.

        A row this app already wrote keeps every field it carries except the
        model ID: the lineup is this app's list, but a label or a
        ``behavesAs`` the user added is theirs, and regenerating the file must
        not silently drop it.

        The row names the id the client sends (``_code_picker_id``) and shows
        the public name as its label, so the terminal and the desktop Code tab
        address one model the same way.  ``behavesAs`` is what gives the client
        the route's context window and Effort ladder; ``description`` blank
        keeps the row from showing the ``Custom model (...)`` subtitle the
        client would otherwise add.
        """

        preserved: dict[str, dict[str, Any]] = {}
        options = existing.get("options") if isinstance(existing, Mapping) else None
        if isinstance(options, list):
            for item in options:
                if not isinstance(item, Mapping):
                    continue
                model = item.get("model")
                if isinstance(model, str) and model.strip():
                    preserved.setdefault(model.strip(), dict(item))
        known = {str(row.get("id")): row for row in self._public_model_rows()}
        rows: list[dict[str, Any]] = []
        for name in names:
            window = (known.get(name) or {}).get("max_input_tokens")
            model_id = self._code_picker_id(name, window)
            # A list written before the ids were aliases carried the public
            # name, and a field the user typed there is theirs: adopt it onto
            # the id the row names now.
            row = dict(
                preserved.get(model_id)
                or preserved.get(name)
                or preserved.get(self._code_picker_id(name))
                or {}
            )
            row["model"] = model_id
            route = known.get(name)
            if route is not None:
                row.setdefault("description", _CLAUDE_CODE_BLANK_DESCRIPTION)
                if model_id != name and not claude_aliases.desktop_keeps_model_id(name):
                    # The picker shows this; the client sends the id.  A label
                    # this app used to add to separate the two rows is ours, not
                    # the user's, and now that there is one row it is just a
                    # second name for one model.  A public name the client keeps
                    # is not labelled: its own catalogue already reads the id,
                    # suffix or not, and this app's spelling of it would only
                    # replace the friendly name the client draws.
                    if row.get("label") in (None, "", f"{name} (Desktop)"):
                        row["label"] = name
                behaves_as = claude_picker.published_behaves_as(name, window)
                if behaves_as is not None:
                    current = row.get("behavesAs")
                    # The substitute is this app's own choice of tier, and the
                    # tier is what caps the window -- so a stored one of ours is
                    # replaced whenever the route's window moved out from under
                    # it (a 500k route left on the 200k tier read back as 200k).
                    # A target none of these three names is a person's and stays.
                    # The published number is capped at 1M, and the tier
                    # comparison reads that same ceiling.
                    current_window = claude_picker.CODE_BEHAVES_AS_WINDOWS.get(current)
                    if current in (None, "") or (
                        isinstance(window, int)
                        and not isinstance(window, bool)
                        and isinstance(current_window, int)
                        and not isinstance(current_window, bool)
                        and current_window < min(window, 1_000_000)
                    ):
                        row["behavesAs"] = behaves_as
            rows.append(row)
        lineup: dict[str, Any] = {"replaceBuiltInOptions": True, "options": rows}
        if isinstance(existing, Mapping):
            for key, value in existing.items():
                if key not in lineup:
                    lineup[key] = copy.deepcopy(value)
        return lineup

    def _code_model_settings(self, names: Sequence[str], existing: object = None) -> dict[str, Any]:
        """Per-model settings Claude Code needs for the same rows.

        ``modelPicker`` carries the id and the behavior model; the context
        number itself lives in ``modelSettings.<model>``.
        ``autoCompactWindow`` is the only per-model context field in Claude
        Code, and without it a 500k route that behaves as a 1M model would show
        1M.  Every other field of an existing entry (a user's own effort or
        window) is preserved.

        Two ids describe one route, and both are written.  The picker names the
        row ``<id>[1m]``, but a session runs the suffix-free id: measured on the
        desktop Code tab, the session behind a ``claude-mythos-eb1394[1m]`` row
        wrote ``claude-mythos-eb1394`` as its model.  A number stated only under
        the suffixed spelling therefore reached no session -- the base id kept
        the ``200000`` this app wrote while the route was on the client's 200k
        tier, and the session showed 200k for a route published at 1M.  So the
        row's id carries the number and so does the id a session actually runs.

        An entry under a superseded spelling is retired when it holds nothing
        but the window this app writes and that value agrees; an entry with any
        other field or a different number is the user's and is kept.  An entry
        under a derived alias that names no current route is retired when it
        holds only that window too: the alias index is derived from the current
        names, so the client cannot route that id any more and the number is
        neither a live fallback nor a choice a person made.
        """

        settings: dict[str, Any] = {}
        if isinstance(existing, Mapping):
            for model, value in existing.items():
                if isinstance(model, str) and isinstance(value, Mapping):
                    settings[model] = dict(value)
        known = {str(row.get("id")): row for row in self._public_model_rows()}
        for name in names:
            route = known.get(name)
            if route is None:
                continue
            window = route.get("max_input_tokens")
            model_id = self._code_picker_id(name, window)
            base_id = claude_aliases.context_suffix_free(model_id)
            desired = _code_auto_compact_window(window)
            seed = settings.get(model_id) or settings.get(base_id) or settings.get(name) or {}
            for launch_id in dict.fromkeys((model_id, base_id)):
                entry = dict(settings.get(launch_id) or seed)
                stored = entry.get("autoCompactWindow", desired)
                # ``auto`` is this app's marker for "nothing is known about this
                # route's window", and it is what a pass wrote while the number
                # came from the listing (which states nothing for a route
                # LiteLLM's cost map does not carry).  Once the route resolves,
                # the number replaces it -- otherwise the session keeps the
                # client's 200k default on top of a route this app publishes at
                # 500k.
                if stored == desired or stored == "auto":
                    entry["autoCompactWindow"] = desired
                elif launch_id == base_id and base_id != model_id:
                    # The id a session runs states what this app publishes for
                    # the route.  A number this app wrote there while the route
                    # sat on another tier is its own stale claim, not a choice:
                    # the row moved, so the window moves with it.
                    entry["autoCompactWindow"] = desired
                else:
                    # A row's own entry holds the user's number, if they set one.
                    entry.setdefault("autoCompactWindow", desired)
                settings[launch_id] = entry
        # A key this app wrote under a superseded spelling is not the user's
        # writing: one route described twice would grow an entry per model on
        # every change.  Only an entry holding nothing but the number this app
        # writes is retired, and only when it now agrees -- a value that differs
        # is theirs.  The ids a current route is launched by are not stale.
        for name in names:
            window = (known.get(name) or {}).get("max_input_tokens")
            model_id = self._code_picker_id(name, window)
            launched = {model_id, claude_aliases.context_suffix_free(model_id)}
            current = settings.get(model_id)
            if not isinstance(current, Mapping):
                continue
            for stale_key in {name, model_id} - launched:
                stale = settings.get(stale_key)
                if not isinstance(stale, Mapping):
                    continue
                if set(stale) - {"autoCompactWindow"}:
                    continue
                stale_window = stale.get("autoCompactWindow")
                # ``auto`` is this app's marker for a window it did not know, so
                # an entry holding only that is the app's own writing and not a
                # second opinion about the route.
                if stale_window != current.get("autoCompactWindow") and stale_window != "auto":
                    continue
                settings.pop(stale_key, None)
        # A derived alias that resolves to no current route names a model this
        # app served before it was removed or renamed.  The client cannot route
        # it any more -- both alias indexes are derived from the current names
        # -- so its window is neither a fallback for a live route nor a choice
        # a person made.  Retire only an entry holding the one field this app
        # writes; a field of the user's own keeps the entry, and the model the
        # client is launched with is always kept.
        current_ids: set[str] = set()
        for name in names:
            window = (known.get(name) or {}).get("max_input_tokens")
            model_id = self._code_picker_id(name, window)
            current_ids.update((model_id, claude_aliases.context_suffix_free(model_id)))
        launch = {
            str(self._code_env().get("ANTHROPIC_MODEL") or ""),
            str(self._draft.get("model") or ""),
        }
        for stale_key in list(settings):
            if stale_key in current_ids or stale_key in launch:
                continue
            if not claude_aliases.is_derived_alias(stale_key):
                continue
            if claude_aliases.resolve_alias(stale_key, names) is not None:
                continue
            stale = settings.get(stale_key)
            if not isinstance(stale, Mapping) or set(stale) - {"autoCompactWindow"}:
                continue
            settings.pop(stale_key, None)
        return settings

    def _code_model_list_apply(self, enabled: bool, names: Sequence[str] | None = None) -> dict[str, Any]:
        """Set (or drop) Claude Code's picker lineup from this app's list."""

        candidate = copy.deepcopy(self._draft)
        if not enabled:
            candidate.pop("modelPicker", None)
            return candidate
        resolved = list(names) if names is not None else self._public_models()
        if not resolved:
            raise DomainError("Young Router is not running or exposes no models")
        lineup = self._code_picker(resolved, candidate.get("modelPicker"))
        candidate["modelPicker"] = lineup
        settings = self._code_model_settings(resolved, candidate.get("modelSettings"))
        if settings:
            candidate["modelSettings"] = settings
        else:
            candidate.pop("modelSettings", None)
        # The client's own launch model is part of this list: a session started
        # from the public name has no row to read its window from.
        self._code_launch_model_apply(candidate, resolved, lineup.get("options"))
        return candidate

    def _desktop_model_list_apply(self, enabled: bool, names: Sequence[str] | None = None) -> None:
        """Write the picker's list, always with the labels its rows read as.

        ``names`` narrows the write to a caller's list; it never replaces the
        derivation.  Building ``{"name": ...}`` from those ids directly is how a
        background refresh silently dropped every ``labelOverride`` and left the
        picker showing the derived ids instead of the models they stand for.
        """

        if self._desktop is None:
            raise ClaudeSettingsError("Claude Desktop configuration is unavailable")
        if not enabled:
            try:
                self._desktop.set_model_names([])
            except ClaudeDesktopConfigError as exc:
                raise ClaudeSettingsError(str(exc)) from None
            return
        derived = self.desktop_model_entries()
        if names is None:
            entries = derived
        else:
            wanted = list(names)
            entries = [row for row in derived if row["name"] in wanted]
        # Only ids Desktop keeps are written.  Handing it the rest makes it
        # delete them on the next launch -- with a warning the user cannot act
        # on from inside this app -- and leaves the switch claiming a list the
        # file no longer holds.  An alias it derives always qualifies, so this
        # refuses only a router that publishes nothing at all.
        accepted = [row["name"] for row in entries if desktop_accepts_model_name(row["name"])]
        if not accepted:
            raise DomainError(
                "Young Router is not running or exposes no models"
            )
        labels = {row["name"]: row["labelOverride"] for row in entries if row.get("labelOverride")}
        try:
            self._desktop.set_model_names(accepted, labels=labels)
        except ClaudeDesktopConfigError as exc:
            raise ClaudeSettingsError(str(exc)) from None

    def refresh_model_lists(self) -> bool:
        """Regenerate Claude Code's picker when the public list outgrew it.

        The Codex catalog's equivalent, and for the same reason: a client's
        picker was generated from this router's public models, so a route that
        was added, removed, or renamed has to reach that picker without the
        user reopening the pane.

        Only Claude Code still takes a generated list, and only while the model
        list plugin has not taken this host: the plugin reads the same picker
        from the client's configured gateway and rewrites it on its own hooks,
        so a background pass here that also wrote it would be a second producer.
        Claude Desktop's picker now discovers the alias view ``/v1/models``
        publishes for its own request, so no background pass writes
        ``inferenceModels``; the list is retired at reload instead.  While this
        app does own the list, two gates keep it from fighting the user: it is
        touched only while its switch is on; and an observation that is merely
        empty (the proxy still loading, a worker reload between groups) is not a
        change.  A document holding an edit the user has not applied is left
        alone, because writing the list would commit that edit too.  The write
        is its own step -- ``_persist_generated_lists`` -- rather than the
        ordinary Apply: Apply asks for confirmation of the *document's* risk
        settings, and a user who has already applied ``bypassPermissions`` must
        not have every refresh refused by a prompt nobody sees.
        """

        if self.plugin_owns_model_list():
            return False
        names = self._public_models()
        if not names:
            return False
        # A draft the user is still editing belongs to them.  The next pass,
        # after they apply it, finds the file clean and does the work then.
        code_free = self._draft == self._raw
        saved_code = copy.deepcopy(self._draft)
        generated: dict[str, list[str]] = {}

        if code_free and self.code_model_list_enabled():
            recorded = read_generated_models(self.app_state_root, "claudeCode")
            names_changed = set(recorded) != set(names) or self.code_model_list_public_names() != list(names)
            # The document is compared with what regenerating it would produce,
            # not only with the names: a file that differs at all -- a label a
            # previous release added for the other Claude app, one model's
            # window -- is one the client reads wrong until it is rewritten.
            # Rendering alone needs the route rows (the windows) to be readable,
            # so without them only a change of names regenerates: the rows are
            # then kept as they are, and the pass that can read them settles the
            # rest.
            rows = self._public_model_rows() if not names_changed else []
            if names_changed or rows:
                candidate = self._code_model_list_apply(True, names)
                if validate_settings(candidate):
                    raise ClaudeSettingsError("Claude Settings contains invalid values")
                stale = names_changed or any(
                    candidate.get(key) != self._draft.get(key)
                    for key in ("modelPicker", "modelSettings", "model", "env")
                )
                if stale:
                    self._draft = candidate
                    generated["claudeCode"] = list(names)

        if not generated:
            return False
        try:
            wrote = self._persist_generated_lists()
        except Exception:
            # The refresh is background work.  A file that changed underneath it
            # or cannot be written leaves the user's own state exactly as it was,
            # and the next pass tries again.
            self._draft = saved_code
            return False
        if not wrote:
            return False
        for client, models in generated.items():
            store_generated_models(self.app_state_root, client, models)
        self._revision += 1
        return True

    def _persist_generated_lists(self) -> bool:
        """Write only Claude Code's generated list to its document.

        The ordinary ``apply`` is the wrong writer here: it commits every staged
        field and gates on the document's risk confirmations, and a refresh owns
        neither.  Claude Desktop has no generated list any more; its discovery
        reads ``/v1/models``, so this writer never touches that profile.
        """

        wrote = False
        if self._draft != self._raw:
            if _current_bytes(self.settings_path) != self._baseline_bytes:
                raise ClaudeSettingsError("Claude Settings changed on disk; reload and try again")
            try:
                text = json.dumps(self._draft, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
            except (TypeError, ValueError):
                raise ClaudeSettingsError("Claude Settings contains invalid values") from None
            _atomic_write(self.settings_path, text)
            self._raw = copy.deepcopy(self._draft)
            self._exists = True
            self._baseline_bytes = text.encode("utf-8")
            wrote = True
        return wrote

    # -- this app's proxy, and the saved route a client leaves for it -------

    def refresh_local_api_endpoint(self) -> None:
        """Resolve this app's proxy endpoint for the "use this API" action."""

        try:
            self._local_api_base_url, self._local_api_key = _shared_api.endpoint(
                self.runtime_config_path
            )
        except Exception:
            self._local_api_base_url = None
            self._local_api_key = ""

    def _code_env(self) -> dict[str, Any]:
        return _mapping(self._draft.get("env", {}), "env")

    def code_uses_local_api(self) -> bool:
        """True when Claude Code's own ``env`` already names this proxy."""

        return self._code_uses_local_api(self._draft)

    def _code_api_key(self, document: Mapping[str, Any] | None = None) -> str:
        env = _mapping((document if document is not None else self._draft).get("env", {}), "env")
        value = env.get("ANTHROPIC_AUTH_TOKEN")
        if not isinstance(value, str) or not value:
            value = env.get("ANTHROPIC_API_KEY")
        return value.strip() if isinstance(value, str) else ""

    def code_uses_yrapi_api(self) -> bool:
        """True when Claude Code carries this app's whole API, key included."""

        return (
            self.code_uses_local_api()
            and bool(self._local_api_key)
            and self._code_api_key() == self._local_api_key
        )

    def _desktop_carries_local_key(self) -> bool:
        """Whether Claude Desktop's profile holds a credential for this API.

        Desktop replaces a plaintext gateway key with a sealed envelope that
        only Desktop can open.  Once it has restarted, ``secret_value`` is that
        envelope, not the token this app wrote, so equality with the plaintext
        key can never succeed.  A sealed envelope at this app's endpoint is the
        credential the profile carries; a different plaintext key is still a
        different connection and stays off.
        """

        if self._desktop is None or not self._local_api_key:
            return False
        try:
            key = self._desktop.secret_value("desktop_gateway_api_key")
        except ClaudeDesktopConfigError:
            return False
        key = key.strip()
        if not key:
            return False
        return key == self._local_api_key or key.startswith("__sealed__:")

    def desktop_uses_yrapi_api(self) -> bool:
        return (
            self._desktop is not None
            and self.desktop_uses_local_api()
            and self._desktop_carries_local_key()
        )

    def _names_local_api(self, configured: object) -> bool:
        """Whether a client names the endpoint this domain already resolved.

        The shared comparison resolves the endpoint from the default config,
        which re-reads the runtime settings and provider document on every
        polled snapshot.
        """

        base_url = self._local_api_base_url
        if not base_url or not isinstance(configured, str) or not configured.strip():
            return False
        current = configured.strip().rstrip("/").lower()
        expected = base_url.rstrip("/").lower()
        return current in {expected, expected.removesuffix("/v1")}

    def _code_uses_local_api(self, document: Mapping[str, Any]) -> bool:
        """The same question for a document that is still a candidate."""

        env = document.get("env")
        base_url = env.get("ANTHROPIC_BASE_URL") if isinstance(env, Mapping) else None
        return self._names_local_api(base_url)

    def _remember_direct_connection(self, client: str) -> None:
        """Remember the connection one Claude app leaves for this app's proxy.

        Claude Code keeps it in ``env`` and Claude Desktop in its third-party
        profile; adopting the proxy overwrites both the address and the key.
        The off position of the pane's switch returns to this record.
        """

        if client == "claudeDesktop":
            if self._desktop is None or self.desktop_uses_yrapi_api():
                return
            draft = self._desktop.draft_state()
            draft = draft.get("config") if isinstance(draft, Mapping) else None
            draft = draft if isinstance(draft, Mapping) else {}
            provider = str(draft.get("inferenceProvider") or "").strip()
            gateway_url = str(draft.get("inferenceGatewayBaseUrl") or "").strip()
            if not gateway_url:
                store_direct_connection(
                    self.app_state_root,
                    "claudeDesktop",
                    {"provider": "official", "base_url": "", "auth_mode": "bearer"},
                )
                return
            key = ""
            try:
                key = self._desktop.secret_value("desktop_gateway_api_key")
            except ClaudeDesktopConfigError:
                key = ""
            store_direct_connection(
                self.app_state_root,
                "claudeDesktop",
                {
                    "provider": provider or "gateway",
                    "base_url": gateway_url,
                    "auth_mode": str(draft.get("inferenceGatewayAuthScheme") or "bearer"),
                    "api_key": key,
                },
            )
            return
        if self.code_uses_yrapi_api():
            return
        env = self._code_env()
        raw_url = env.get("ANTHROPIC_BASE_URL")
        url = raw_url.strip() if isinstance(raw_url, str) else ""
        bearer = str(env.get("ANTHROPIC_AUTH_TOKEN") or "")
        api_key = str(env.get("ANTHROPIC_API_KEY") or "")
        auth_mode = "x-api-key" if api_key and not bearer else "bearer"
        key = api_key if auth_mode == "x-api-key" else bearer
        connection: dict[str, Any] = {
            "provider": "gateway" if url else "official",
            "base_url": anthropic_base_url(url) if url else "",
            "model": str(self._draft.get("model") or ""),
            "auth_mode": auth_mode,
        }
        env_model = env.get("ANTHROPIC_MODEL")
        if isinstance(env_model, str) and env_model.strip():
            connection["env_model"] = env_model.strip()
        if key:
            connection["api_key"] = key
        store_direct_connection(self.app_state_root, "claudeCode", connection)

    def _form_direct_connection(self, data: Mapping[str, Any]) -> dict[str, Any]:
        """The form's connection in the shape the state file remembers."""

        connection: dict[str, Any] = {
            "provider": "gateway",
            "base_url": anthropic_base_url(str(data.get("base_url") or "")),
            "model": str(data.get("model") or "").strip(),
            "auth_mode": str(data.get("auth_mode") or "bearer"),
        }
        key = data.get("api_key")
        if isinstance(key, str) and key.strip() and not data.get("clear_key"):
            connection["api_key"] = key.strip()
        return connection

    def _apply_direct_connection(self, data: Mapping[str, Any]) -> None:
        """Point both Claude apps at one direct connection and keep its key."""

        connection = self._form_direct_connection(data)
        base_url = str(connection.get("base_url") or "")
        key = str(connection.get("api_key") or "")
        auth = str(connection.get("auth_mode") or "bearer")
        model = str(connection.get("model") or "")
        current = self._code_env()
        old_url = current.get("ANTHROPIC_BASE_URL")
        if (not key and not data.get("clear_key") and not self.code_uses_yrapi_api()
                and isinstance(old_url, str) and anthropic_base_url(old_url) == base_url):
            key = current.get("ANTHROPIC_API_KEY" if auth == "x-api-key" else "ANTHROPIC_AUTH_TOKEN") or ""
            connection["api_key"] = key
        store_direct_connection(self.app_state_root, "claudeCode", connection)
        store_direct_connection(self.app_state_root, "claudeDesktop", connection)
        candidate = copy.deepcopy(self._draft)
        env = _mapping(candidate.get("env", {}), "env")
        auth_key = "ANTHROPIC_API_KEY" if auth == "x-api-key" else "ANTHROPIC_AUTH_TOKEN"
        env["ANTHROPIC_BASE_URL"] = base_url
        env.pop("ANTHROPIC_API_KEY", None)
        env.pop("ANTHROPIC_AUTH_TOKEN", None)
        env.pop("ANTHROPIC_MODEL", None)
        if key:
            env[auth_key] = key
        if model:
            candidate["model"] = model
        else:
            candidate.pop("model", None)
        candidate["env"] = env
        if read_generated_models(self.app_state_root, "claudeCode") and not self._plugin_owns_document(candidate):
            candidate.pop("modelPicker", None)
        errors = validate_settings(candidate)
        if errors:
            raise ClaudeSettingsError(errors[0])
        if self._desktop is not None:
            self._desktop.patch({
                "inferenceProvider": "gateway",
                "inferenceGatewayBaseUrl": base_url,
                "inferenceGatewayAuthScheme": auth,
                # ``None`` removes the key: Claude Desktop's schema refuses an
                # empty ``inferenceModels`` array, and the absent key is what
                # puts its picker back on discovery.
                "inferenceModels": None,
            })
            self._desktop.stage_secret("desktop_gateway_api_key", key)
        self._draft = candidate
        self._revision += 1

    def _leave_local_api(self, data: Mapping[str, Any]) -> None:
        """Stage the off position for one Claude app."""

        client = _claude_client(data)
        if client == "claudeDesktop":
            if self._desktop is None:
                raise ClaudeSettingsError("Claude Desktop configuration is unavailable")
            remembered = read_direct_connection(self.app_state_root, "claudeDesktop")
            if remembered is None:
                return
            try:
                if str(remembered.get("provider") or "gateway") == "official" or not remembered.get("base_url"):
                    self._desktop.patch({
                        "inferenceProvider": None,
                        "inferenceGatewayBaseUrl": None,
                        "inferenceGatewayAuthScheme": None,
                    })
                    self._desktop.stage_secret("desktop_gateway_api_key", "")
                else:
                    self._desktop.patch({
                        "inferenceProvider": str(remembered.get("provider") or "gateway"),
                        "inferenceGatewayBaseUrl": str(remembered.get("base_url") or ""),
                        "inferenceGatewayAuthScheme": str(remembered.get("auth_mode") or "bearer"),
                    })
                    key = remembered.get("api_key")
                    self._desktop.stage_secret(
                        "desktop_gateway_api_key", key.strip() if isinstance(key, str) else ""
                    )
            except ClaudeDesktopConfigError as exc:
                raise ClaudeSettingsError(str(exc)) from None
            self._revision += 1
            return
        remembered = read_direct_connection(self.app_state_root, "claudeCode")
        if remembered is None:
            return
        candidate = copy.deepcopy(self._draft)
        env = _mapping(candidate.get("env", {}), "env")
        env.pop("ANTHROPIC_BASE_URL", None)
        env.pop("ANTHROPIC_API_KEY", None)
        env.pop("ANTHROPIC_AUTH_TOKEN", None)
        env.pop("ANTHROPIC_MODEL", None)
        base_url = str(remembered.get("base_url") or "")
        provider = str(remembered.get("provider") or "gateway")
        if base_url and provider != "official":
            env["ANTHROPIC_BASE_URL"] = anthropic_base_url(base_url)
        key = remembered.get("api_key")
        key = key.strip() if isinstance(key, str) else ""
        if key:
            env["ANTHROPIC_API_KEY" if remembered.get("auth_mode") == "x-api-key" else "ANTHROPIC_AUTH_TOKEN"] = key
        env_model = str(remembered.get("env_model") or "")
        if env_model:
            env["ANTHROPIC_MODEL"] = env_model
        model = str(remembered.get("model") or "")
        if model:
            candidate["model"] = model
        else:
            candidate.pop("model", None)
        candidate["env"] = env
        # The plugin restored the picker it found when it took over: the one
        # this app had generated.  Leaving the gateway means this app is no
        # longer the list's writer, so that restored list must not outlive the
        # connection it described.
        if read_generated_models(self.app_state_root, "claudeCode") and not self._plugin_owns_document(candidate):
            candidate.pop("modelPicker", None)
        errors = validate_settings(candidate)
        if errors:
            raise ClaudeSettingsError(errors[0])
        self._draft = candidate
        self._revision += 1

    def _adopt_local_api(self, data: Mapping[str, Any]) -> None:
        """Point one Claude client at this app's own proxy and adopt its key.

        Claude Code names its gateway in ``env``; Claude Desktop names it in its
        third-party inference profile.  Both store the Messages root, which
        carries no ``/v1``: each appends ``/v1/messages`` itself.  One staging
        path for both entries that name this endpoint -- the pane's switch and
        the Edit API form saved on the proxy's own address -- so the route, the
        key and the picker this app generates stay one decision.  The connection
        being replaced is remembered first, because the switch's off position
        has to return to it.
        """

        client = _claude_client(data)
        self._remember_direct_connection(client)
        base_url, key = _shared_api.endpoint(self.runtime_config_path)
        # The endpoint just adopted *is* this app's proxy, whatever this
        # domain resolved at construction: a checkout with no installed
        # config resolved nothing, and both `uses_local_api` answers would
        # then contradict the document that was just written.
        self._local_api_base_url = base_url
        self._local_api_key = key
        base_url = anthropic_base_url(base_url)
        if client == "claudeDesktop":
            if self._desktop is None:
                raise ClaudeSettingsError("Claude Desktop configuration is unavailable")
            try:
                self._desktop.patch(
                    {
                        "inferenceProvider": "gateway",
                        "inferenceGatewayBaseUrl": base_url,
                        "inferenceGatewayAuthScheme": "bearer",
                        # Removal, not an empty array (see
                        # ``_apply_direct_connection``).
                        "inferenceModels": None,
                    }
                )
                self._desktop.stage_secret("desktop_gateway_api_key", key)
            except ClaudeDesktopConfigError as exc:
                raise ClaudeSettingsError(str(exc)) from None
            self._revision += 1
            return
        candidate = copy.deepcopy(self._draft)
        env = _mapping(candidate.get("env", {}), "env")
        env["ANTHROPIC_BASE_URL"] = base_url
        # ``ANTHROPIC_AUTH_TOKEN`` is the bearer form a gateway states; an
        # ``ANTHROPIC_API_KEY`` left beside it is the old direct route's
        # credential and would be sent as a second identity.
        env.pop("ANTHROPIC_API_KEY", None)
        env["ANTHROPIC_AUTH_TOKEN"] = key
        # The route is named the way this app publishes it, not by its
        # public name: a gateway id has no catalogue entry in the client, so
        # a session launched with the public name reports the client's 200k
        # default and drops the effort ladder (see ``_code_published_id``).
        # The model-list plugin projects the provider's ``claude_alias`` and
        # ``[1m]`` spelling, so both writers name the route identically; a
        # plugin list is not a reason to fall back to the public name.
        named = self.code_model_list_enabled() or self._plugin_owns_document(candidate)
        model = str(data.get("model") or "").strip()
        if model:
            env["ANTHROPIC_MODEL"] = self._code_published_id(model) if named else model
            candidate["model"] = env["ANTHROPIC_MODEL"]
        elif isinstance(env.get("ANTHROPIC_MODEL"), str):
            if named:
                env["ANTHROPIC_MODEL"] = self._code_published_id(env["ANTHROPIC_MODEL"])
            candidate["model"] = env["ANTHROPIC_MODEL"]
        candidate["env"] = env
        errors = validate_settings(candidate)
        if errors:
            raise ClaudeSettingsError(errors[0])
        self._draft = candidate
        self._revision += 1

    def code_nonstream_fallback_enabled(self) -> bool:
        """True when Claude Code is told not to re-send a failed stream whole."""

        env = self._code_env()
        return str(env.get(_CLAUDE_NONSTREAM_FALLBACK_ENV) or "").strip() in {
            "1",
            "true",
            "yes",
            "on",
        }

    def set_code_nonstream_fallback(self, enabled: bool) -> None:
        """Write Claude Code's non-streaming fallback switch and persist it.

        The switch is a client setting, not a proxy one: when it is on, a
        stream that fails mid-answer is retried as a stream instead of
        re-sending the whole turn as one body.  The disk document is the last
        one loaded (``_raw``) so toggling does not save unrelated unsaved
        edits; the draft receives the same env key so the pane and the next
        Apply agree.
        """

        if not isinstance(self._raw, dict):
            self._raw = {}
        # Stage the change in copies: validation and the on-disk check below can
        # still refuse it, and a refused toggle must not leave either document
        # claiming a value that was never written.
        raw = dict(self._raw)
        draft = dict(self._draft) if isinstance(self._draft, dict) else None
        for document in (raw, draft):
            if not isinstance(document, dict):
                continue
            env = dict(_mapping(document.get("env", {}), "env"))
            if enabled:
                env[_CLAUDE_NONSTREAM_FALLBACK_ENV] = "1"
            else:
                env.pop(_CLAUDE_NONSTREAM_FALLBACK_ENV, None)
            document["env"] = env
        errors = validate_settings(raw)
        if errors:
            raise ClaudeSettingsError(errors[0])
        if _current_bytes(self.settings_path) != self._baseline_bytes:
            raise ClaudeSettingsError(
                "Claude Settings changed on disk; reload and try again"
            )
        self._raw = raw
        if draft is not None:
            self._draft = draft
        text = json.dumps(self._raw, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        _atomic_write(self.settings_path, text)
        self._exists = True
        self._baseline_bytes = text.encode("utf-8")

    def code_auto_memory_enabled(self, document: Mapping[str, Any] | None = None) -> bool:
        """Whether Claude Code reads and writes its project memory directory.

        Absent means on: the client's own default is on, so only an explicit
        ``false`` (or the env spelling of the same gate) turns it off.  A
        document that still carries the env gate reads as off even when the
        boolean is missing, because the session the client starts honours the
        env var.
        """

        source = self._draft if document is None else document
        if source.get(_CLAUDE_AUTO_MEMORY_SETTING) is False:
            return False
        env = source.get("env")
        if isinstance(env, Mapping):
            gate = str(env.get(_CLAUDE_DISABLE_AUTO_MEMORY_ENV) or "").strip().lower()
            if gate in {"1", "true", "yes", "on"}:
                return False
        return True

    def set_code_auto_memory(self, enabled: bool) -> None:
        """Write Claude Code's auto-memory switch and persist it.

        One gate, one spelling: off writes ``autoMemoryEnabled: false`` and
        on removes the key, which is the client's default.  The env spelling
        is cleared in both directions so a document that carried both gates
        cannot keep the session silent while the pane shows it on.  The disk
        document is ``_raw`` so toggling saves no unrelated draft edit; the
        draft receives the same change so the pane and the next Apply agree.
        """

        if not isinstance(self._raw, dict):
            self._raw = {}
        # Stage the change in copies: validation and the on-disk check below
        # can still refuse it, and a refused toggle must not leave either
        # document claiming a value that was never written.
        raw = dict(self._raw)
        draft = dict(self._draft) if isinstance(self._draft, dict) else None
        for document in (raw, draft):
            if not isinstance(document, dict):
                continue
            if enabled:
                document.pop(_CLAUDE_AUTO_MEMORY_SETTING, None)
            else:
                document[_CLAUDE_AUTO_MEMORY_SETTING] = False
            env = document.get("env")
            if isinstance(env, Mapping) and _CLAUDE_DISABLE_AUTO_MEMORY_ENV in env:
                env = dict(env)
                env.pop(_CLAUDE_DISABLE_AUTO_MEMORY_ENV, None)
                document["env"] = env
        errors = validate_settings(raw)
        if errors:
            raise ClaudeSettingsError(errors[0])
        if _current_bytes(self.settings_path) != self._baseline_bytes:
            raise ClaudeSettingsError(
                "Claude Settings changed on disk; reload and try again"
            )
        self._raw = raw
        if draft is not None:
            self._draft = draft
        text = json.dumps(self._raw, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        _atomic_write(self.settings_path, text)
        self._exists = True
        self._baseline_bytes = text.encode("utf-8")

    def _code_auto_mode_disabled(
        self, document: Mapping[str, Any] | None = None
    ) -> bool:
        """Whether the client document turns auto mode off.

        The client accepts the key at both levels, so both are read; the pane
        must show the value the client would honour, not only the one it writes.
        """

        source = self._draft if document is None else document
        if str(source.get(_CLAUDE_DISABLE_AUTO_MODE) or "").strip().lower() == "disable":
            return True
        permissions = source.get("permissions")
        if isinstance(permissions, Mapping):
            return (
                str(permissions.get(_CLAUDE_DISABLE_AUTO_MODE) or "")
                .strip()
                .lower()
                == "disable"
            )
        return False

    def code_auto_mode_enabled(self) -> bool:
        """False when Claude Code is told not to offer auto mode at all."""

        return not self._code_auto_mode_disabled()

    def set_code_auto_mode(self, enabled: bool) -> None:
        """Write Claude Code's auto-mode switch and persist it.

        Claude Preview and Claude Browser tools are resolved back to ``auto``
        even in a bypass-permissions session, so with auto mode on they wait for
        a ``safeguard_results`` verdict that a gateway cannot carry and are
        denied as unanswered.  Disabling auto mode is the client's own switch
        for that: those tools then fall back to ordinary permission prompts,
        while the session's own mode is left alone.  The disk document is
        ``_raw`` so toggling saves no unrelated draft edit; the draft receives
        the same key so the pane and the next Apply agree.
        """

        if not isinstance(self._raw, dict):
            self._raw = {}
        raw = dict(self._raw)
        draft = dict(self._draft) if isinstance(self._draft, dict) else None
        for document in (raw, draft):
            if not isinstance(document, dict):
                continue
            if enabled:
                document.pop(_CLAUDE_DISABLE_AUTO_MODE, None)
                permissions = document.get("permissions")
                if isinstance(permissions, Mapping) and (
                    _CLAUDE_DISABLE_AUTO_MODE in permissions
                ):
                    cleaned = dict(permissions)
                    cleaned.pop(_CLAUDE_DISABLE_AUTO_MODE, None)
                    if cleaned:
                        document["permissions"] = cleaned
                    else:
                        document.pop("permissions", None)
            else:
                document[_CLAUDE_DISABLE_AUTO_MODE] = "disable"
        errors = validate_settings(raw)
        if errors:
            raise ClaudeSettingsError(errors[0])
        if _current_bytes(self.settings_path) != self._baseline_bytes:
            raise ClaudeSettingsError(
                "Claude Settings changed on disk; reload and try again"
            )
        self._raw = raw
        if draft is not None:
            self._draft = draft
        text = json.dumps(self._raw, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        _atomic_write(self.settings_path, text)
        self._exists = True
        self._baseline_bytes = text.encode("utf-8")

    def desktop_uses_local_api(self) -> bool:
        if self._desktop is None or not self._local_api_base_url:
            return False
        return self._names_local_api(self._desktop.gateway_url())

    def _prefer_one_million_context(self) -> None:
        """Show the 1M option, not a standard 200k row, for a 1M route.

        Discovery states a route's context through ``max_input_tokens``, and
        Claude Desktop answers it with two picker rows unless the profile asks
        for the 1M option alone.  The standard row assumes 200k, which is the
        wrong number for a 1M route.  Only an absent key is set: a user who
        turned the preference off keeps it.

        The preference is a choice about the whole picker rather than about one
        row, so it follows whether this app publishes a 1M route at all -- the
        number its own pane shows.  Every 1M row this app writes is either a
        published alias (whose id already carries the client's ``[1m]``
        spelling, so it has no variant to collapse) or a Claude-shaped id whose
        own catalogue entry exists, which is why the rows it keeps still
        answer.
        """

        if self._desktop is None or self._desktop.is_dirty():
            return
        if not self.desktop_uses_local_api():
            return
        if not self._publishes_one_million_context():
            return
        state = self._desktop.draft_state()
        config = state.get("config") if isinstance(state, Mapping) else None
        if not isinstance(config, Mapping) or "modelPrefer1mContext" in config:
            return
        try:
            self._desktop.patch({"modelPrefer1mContext": True})
            self._desktop.apply()
        except Exception:
            self._desktop.reset_draft()
            return

    def _publishes_one_million_context(self) -> bool:
        """Whether this app publishes any served route at 1M.

        The number is the one the router's own ``/v1/models`` answers, which is
        the same number the pane shows and the same one ``_code_picker_id``
        suffixes -- so the preference, the picker row and the discovery row all
        follow one statement.  A route at or above 1M counts as 1M: the client
        has a single large-window spelling, and every surface here clamps to the
        same ceiling.
        """

        for row in self._public_model_rows():
            window = row.get("max_input_tokens")
            if isinstance(window, int) and not isinstance(window, bool) and window >= 1_000_000:
                return True
        return False

    def _drop_empty_desktop_model_list(self) -> None:
        """Write an empty ``inferenceModels`` list out of the profile.

        Claude Desktop parses that key with ``min(1)``, so the empty array an
        earlier release wrote reads as "all or part of the value was not
        applied" and keeps the configuration banner up even though the gateway
        works.  Removal is the document's own spelling of "discover the
        gateway's models", and this is the one pass that has to rewrite a file
        it did not otherwise change this launch.
        """

        if self._desktop is None or self._desktop.is_dirty():
            return
        config = self._desktop.draft_state().get("config")
        if not isinstance(config, Mapping) or config.get("inferenceModels") != []:
            return
        try:
            self._desktop.patch({"inferenceModels": None})
            self._desktop.apply()
        except Exception:
            # The key is already staged for removal; leaving it there would
            # make the pane report a pending edit and the next Apply write a
            # profile this pass never managed.
            self._desktop.reset_draft()

    def _retire_generated_desktop_list(self) -> None:
        """Drop the list this app used to write into Claude Desktop's profile.

        Claude Desktop now discovers the alias view ``/v1/models`` publishes for
        its own request, so a generated ``inferenceModels`` list would turn that
        discovery off (the app skips it while the list holds no tier alias) and
        keep the picker tied to a file nobody refreshes any more.  Only a list
        whose record proves this app wrote it is cleared; a hand-written profile
        are left alone.
        """

        if self._desktop is None or self._desktop.is_dirty():
            return
        current = list(self._desktop.snapshot().get("model_names") or [])
        if not current:
            if read_generated_models(self.app_state_root, "claudeDesktop"):
                store_generated_models(self.app_state_root, "claudeDesktop", [])
            return
        recorded = read_generated_models(self.app_state_root, "claudeDesktop")
        # The record is the proof; a derived alias is the mark.  A record can
        # be lost by an older release while the profile still holds the list
        # (observed after the 2026-11-05 upgrade), so an id in this app's own
        # alias namespace must still retire it.  A hand-written profile with
        # real Claude names has neither mark and is left alone.
        if not (recorded and self.desktop_model_list_enabled()) and not any(
            claude_aliases.is_derived_alias(name) for name in current
        ):
            return
        try:
            self._desktop.set_model_names([])
            self._desktop.apply()
            store_generated_models(self.app_state_root, "claudeDesktop", [])
        except Exception:
            # The empty list is already staged; leaving it there would make the
            # pane report it and the next Apply wipe a profile this pass never
            # managed to write.
            self._desktop.reset_draft()
            return

    def _direct_api_settings(
        self, settings: Mapping[str, Any], env: Mapping[str, Any]
    ) -> dict[str, Any]:
        """The Code connection the client is on, as the Edit API form prefills it.

        The off toggle applies the remembered direct gateway before it opens the
        form, so that path shows the route the switch returns to; opening the
        form while the switch is on shows this app's live pair, and an unchanged
        save keeps the switch on.  The address and key are both part of the
        switch's identity, so the prefill follows the exact connection, not
        merely an address that happens to be local.
        """

        from .. import codex_config

        key = env.get("ANTHROPIC_AUTH_TOKEN") or env.get("ANTHROPIC_API_KEY") or ""
        key = key.strip() if isinstance(key, str) else ""
        auth_mode = (
            "x-api-key"
            if not env.get("ANTHROPIC_AUTH_TOKEN") and env.get("ANTHROPIC_API_KEY")
            else "bearer"
        )
        return {
            "base_url": settings["gateway_url"],
            "model": settings.get("model"),
            "key_configured": settings["token_configured"],
            # The form observes a key it did not write (a manual edit to the
            # settings file) without ever receiving the key itself.  The
            # fingerprint changes with the credential and with the header it
            # travels in, so a clean form can reload the new pair; an unchanged
            # connection keeps its focus.
            "key_fingerprint": codex_config.key_fingerprint(auth_mode, key),
            "auth_mode": auth_mode,
        }

    def snapshot(self) -> dict[str, Any]:
        settings = self._safe_projection(self._draft)
        uses_local_api = self.code_uses_local_api()
        env = self._code_env()
        # The Edit API form and the pane's switch edit the same connection.
        # Opening the form while the API is on shows the live Code pair; saving
        # it writes both Claude apps and the switch reads the resulting identity
        # back.  Opening it while the API is off shows the remembered pair the
        # switch returns to.
        direct_api = self._direct_api_settings(settings, env)
        return {
            "domain": self.name,
            "revision": self._revision,
            "settings": settings,
            "direct_api": direct_api,
            "desktop": self._desktop.snapshot() if self._desktop is not None else {"available": False},
            "developer": self._developer.snapshot() if self._developer is not None else {"available": False},
            "clients": {
                "claudeCode": {
                    "uses_local_api": uses_local_api,
                    "uses_yrapi_api": self.code_uses_yrapi_api(),
                    "model_list_enabled": self.code_model_list_enabled(),
                    "nonstream_fallback_enabled": self.code_nonstream_fallback_enabled(),
                    "auto_mode_enabled": self.code_auto_mode_enabled(),
                    "auto_memory_enabled": self.code_auto_memory_enabled(),
                },
                "claudeDesktop": {
                    "uses_local_api": self.desktop_uses_local_api(),
                    "uses_yrapi_api": self.desktop_uses_yrapi_api(),
                    "model_list_enabled": self.desktop_model_list_enabled(),
                },
            },
        }

    def draft_state(self) -> object:
        if self._desktop is None and self._developer is None:
            return copy.deepcopy(self._draft)
        result: dict[str, Any] = {"settings": copy.deepcopy(self._draft)}
        if self._desktop is not None:
            result["desktop"] = self._desktop.draft_state()
        if self._developer is not None:
            result["developer"] = self._developer.draft_state()
        return result

    def raw_text(self, *, include_sensitive: bool = False, document: str = "settings") -> str:
        """Return editor text only when explicitly requested by a trusted UI."""

        if document == "desktop":
            if self._desktop is None:
                raise ClaudeSettingsError("Claude Desktop configuration is unavailable")
            return self._desktop.raw_text(include_sensitive=include_sensitive)
        if document == "developer":
            if self._developer is None:
                raise ClaudeSettingsError("Claude Desktop developer settings are unavailable")
            return self._developer.raw_text()
        if document != "settings":
            raise ClaudeSettingsError("The requested editor is unavailable")
        value = self._draft if include_sensitive else redact(self._draft)
        return json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n"

    def validate(self, payload: object | None = None) -> dict[str, Any]:
        candidate = self._draft if payload is None else _mapping(payload, "settings")
        errors = validate_settings(candidate)
        if self._desktop is not None:
            desktop_validation = self._desktop.validate()
            errors.extend(f"Claude Desktop: {error}" for error in desktop_validation["errors"])
        if self._developer is not None:
            developer_validation = self._developer.validate()
            errors.extend(f"Claude Desktop developer settings: {error}" for error in developer_validation["errors"])
        return {"valid": not errors, "errors": errors}

    def dispatch(self, action: str, payload: object | None = None) -> dict[str, Any]:
        data = _mapping(payload or {}, "payload")
        # One spelling per action: the UI names an action with dots, a direct
        # Core caller may use underscores, and the two must reach the same
        # branch instead of one of them landing on "unknown action".
        name = _action_name(action)
        if name in {"developer_patch", "developerpatch"}:
            if self._developer is None:
                raise ClaudeSettingsError("Claude Desktop developer settings are unavailable")
            try:
                self._developer.patch(data)
            except ClaudeDesktopConfigError as exc:
                raise ClaudeSettingsError(str(exc)) from None
            self._revision += 1
            return self.snapshot()
        if name in {"desktop_patch", "desktoppatch"}:
            if self._desktop is None:
                raise ClaudeSettingsError("Claude Desktop configuration is unavailable")
            try:
                self._desktop.patch(data)
            except ClaudeDesktopConfigError as exc:
                raise ClaudeSettingsError(str(exc)) from None
            self._revision += 1
            return self.snapshot()
        if name == "use_direct_api":
            base_url = anthropic_base_url(str(data.get("base_url") or ""))
            key = data.get("api_key")
            key = key.strip() if isinstance(key, str) else ""
            if self._names_local_api(base_url) and bool(self._local_api_key) and key == self._local_api_key:
                # The form names one connection for both Claude apps, just as
                # the switch does.  Saving this app's own pair must adopt both:
                # applying only Code left Desktop on its old route, so the
                # pane's aggregate switch stayed off after a save that looked
                # like it had turned the API on.  The local route also owns the
                # picker and the gateway profile as one connection instead of a
                # look-alike hand-managed gateway.
                clients = ["claudeCode"]
                if self._desktop is not None:
                    clients.append("claudeDesktop")
                for client in clients:
                    self._adopt_local_api({**data, "client": client})
                return self.snapshot()
            self._apply_direct_connection(data)
            return self.snapshot()
        if name in {"use_local_api", "uselocalapi"}:
            self._adopt_local_api(data)
            return self.snapshot()
        if name in {"leave_local_api", "leavelocalapi"}:
            self._leave_local_api(data)
            return self.snapshot()
        if name in {"desktop_models_patch", "desktopmodelspatch"}:
            # The Desktop list as an explicit value rather than a switch.  Older
            # callers only had this app's Desktop, so they named no client; the
            # value is theirs to set, so it is also not recorded as generated.
            if self._desktop is None:
                raise ClaudeSettingsError("Claude Desktop configuration is unavailable")
            if set(data) != {"model_names"}:
                raise ClaudeSettingsError("Unknown Claude Desktop model-list field")
            try:
                self._desktop.set_model_names(data.get("model_names"))
            except ClaudeDesktopConfigError as exc:
                raise ClaudeSettingsError(str(exc)) from None
            self._revision += 1
            return self.snapshot()
        if name in {"claude_models_set", "claudemodelsset", "claude_models", "claudemodels"}:
            # The pre-plugin switch, still dispatched by hosts built before the
            # model list plugin card replaced it.  The two apps keep different
            # lists: Claude Code reads ``modelPicker`` from its own settings,
            # Claude Desktop reads ``inferenceModels`` from its third-party
            # profile.  While the plugin owns Claude Code's list this switch has
            # nothing to change: writing here would be the second producer the
            # plugin's ownership exists to prevent.
            client = _claude_client(data)
            enabled = data.get("enabled", data.get("model_list_enabled"))
            if not isinstance(enabled, bool):
                raise DomainError("The Claude model-list switch is invalid")
            if client == "claudeDesktop":
                self._desktop_model_list_apply(enabled)
                store_generated_models(
                    self.app_state_root,
                    "claudeDesktop",
                    list(self._desktop.snapshot().get("model_names") or []) if enabled else [],
                )
                self._revision += 1
                return self.snapshot()
            if self.plugin_owns_model_list():
                raise DomainError(
                    "The model list plugin manages Claude Code's model list; use it to enable or disable synchronization"
                )
            candidate = self._code_model_list_apply(enabled)
            errors = validate_settings(candidate)
            if errors:
                raise ClaudeSettingsError(errors[0])
            self._draft = candidate
            store_generated_models(
                self.app_state_root, "claudeCode", self.code_model_list_public_names() if enabled else []
            )
            self._revision += 1
            return self.snapshot()
        if name in {
            "claude_nonstream_fallback_set",
            "claudenonstreamfallbackset",
            "nonstream_fallback_set",
            "nonstreamfallbackset",
        }:
            enabled = data.get("enabled")
            if not isinstance(enabled, bool):
                raise DomainError("The Claude non-streaming fallback switch is invalid")
            self.set_code_nonstream_fallback(enabled)
            self._revision += 1
            return self.snapshot()
        if name in {
            "claude_auto_mode_set",
            "claudeautomodeset",
            "auto_mode_set",
            "automodeset",
        }:
            enabled = data.get("enabled")
            if not isinstance(enabled, bool):
                raise DomainError("The Claude auto-mode switch is invalid")
            self.set_code_auto_mode(enabled)
            self._revision += 1
            return self.snapshot()
        if name in {
            "claude_auto_memory_set",
            "claudeautomemoryset",
            "auto_memory_set",
            "automemoryset",
        }:
            enabled = data.get("enabled")
            if not isinstance(enabled, bool):
                raise DomainError("The Claude auto-memory switch is invalid")
            self.set_code_auto_memory(enabled)
            self._revision += 1
            return self.snapshot()
        candidate = copy.deepcopy(self._draft)
        if name in {"set", "patch", "claude_settings_set"}:
            _validate_structured_patch(data)
            normalized = _normalise_structured_patch(data)
            for key, value in normalized.items():
                if value is None:
                    candidate.pop(key, None)
                elif isinstance(value, Mapping) and isinstance(candidate.get(key), Mapping):
                    candidate[key] = _deep_merge(_mapping(candidate[key], key), value)
                else:
                    candidate[key] = copy.deepcopy(value)
        elif name in {"set_raw", "setraw"}:
            document = data.get("document", "settings")
            raw_text = data.get("raw_json", data.get("rawJson", data.get("text")))
            if not isinstance(raw_text, str):
                raise ClaudeSettingsError("Claude Settings JSON must be text")
            if document == "desktop":
                if self._desktop is None:
                    raise ClaudeSettingsError("Claude Desktop configuration is unavailable")
                try:
                    self._desktop.set_raw_text(raw_text)
                except ClaudeDesktopConfigError as exc:
                    raise ClaudeSettingsError(str(exc)) from None
                self._revision += 1
                return self.snapshot()
            if document == "developer":
                if self._developer is None:
                    raise ClaudeSettingsError("Claude Desktop developer settings are unavailable")
                try:
                    self._developer.set_raw_text(raw_text)
                except ClaudeDesktopConfigError as exc:
                    raise ClaudeSettingsError(str(exc)) from None
                self._revision += 1
                return self.snapshot()
            if document != "settings":
                raise ClaudeSettingsError("The requested editor is unavailable")
            try:
                loaded = json.loads(raw_text)
            except json.JSONDecodeError:
                raise ClaudeSettingsError("Claude Settings contains invalid JSON") from None
            if not isinstance(loaded, dict):
                raise ClaudeSettingsError("Claude Settings JSON must be an object")
            candidate = loaded
        elif name in {"select_deployment", "selectdeployment"}:
            candidate = apply_litellm_deployment(candidate, data.get("deployment", data))
        elif name in {"patch_deployment", "patchdeployment"}:
            candidate = _patch_litellm_deployment(candidate, data.get("deployment", data))
        elif name in {"reset", "cancel", "reload"}:
            candidate = copy.deepcopy(self._raw)
            if self._desktop is not None:
                self._desktop.reset_draft()
            if self._developer is not None:
                self._developer.reset_draft()
        else:
            raise ClaudeSettingsError("Unknown Claude Settings action")
        errors = validate_settings(candidate)
        if errors:
            raise ClaudeSettingsError("Claude Settings contains invalid values")
        self._draft = candidate
        self._revision += 1
        return self.snapshot()

    def secret_present(self, field: str, target: str | None = None) -> bool:
        if target is not None:
            raise ClaudeSettingsError("The requested secret field is unavailable")
        if field == "desktop_gateway_api_key":
            if self._desktop is None:
                raise ClaudeSettingsError("The requested secret field is unavailable")
            return self._desktop.secret_present(field)
        if field == "auto_memory_directory":
            return bool(self._draft.get("autoMemoryDirectory"))
        if field != "deployment_token":
            raise ClaudeSettingsError("The requested secret field is unavailable")
        env = _mapping(self._draft.get("env", {}), "env")
        return bool(env.get("ANTHROPIC_AUTH_TOKEN") or env.get("ANTHROPIC_API_KEY"))

    def trusted_secret_value(self, field: str, target: str | None = None) -> str:
        if field == "direct_api_key" and target:
            # The form edits the Code connection the client is on.  After the
            # off action has applied the remembered gateway, that gateway's key
            # is what the field reads; while yrapi is on, it reads the token the
            # client actually sends.
            return self.trusted_secret_value("deployment_token")
        if target is not None:
            raise ClaudeSettingsError("The requested secret field is unavailable")
        if field == "desktop_gateway_api_key":
            if self._desktop is None:
                raise ClaudeSettingsError("The requested secret field is unavailable")
            try:
                return self._desktop.secret_value(field)
            except ClaudeDesktopConfigError as exc:
                raise ClaudeSettingsError(str(exc)) from None
        if field != "deployment_token":
            raise ClaudeSettingsError("The requested secret field is unavailable")
        env = _mapping(self._draft.get("env", {}), "env")
        value = env.get("ANTHROPIC_AUTH_TOKEN")
        if not isinstance(value, str) or not value:
            value = env.get("ANTHROPIC_API_KEY")
        if not isinstance(value, str):
            return ""
        return value

    def stage_secret(self, field: str, target: str | None, value: str) -> None:
        if target is not None:
            raise ClaudeSettingsError("The requested secret field is unavailable")
        if field == "desktop_gateway_api_key":
            if self._desktop is None:
                raise ClaudeSettingsError("The requested secret field is unavailable")
            try:
                self._desktop.stage_secret(field, value)
            except ClaudeDesktopConfigError as exc:
                raise ClaudeSettingsError(str(exc)) from None
            self._revision += 1
            return
        if field == "auto_memory_directory":
            directory = _normalise_auto_memory_directory(value) if value else None
            if directory is None:
                self._draft.pop("autoMemoryDirectory", None)
            else:
                self._draft["autoMemoryDirectory"] = directory
            validation = self.validate()
            if not validation["valid"]:
                raise ClaudeSettingsError("Claude Settings contains invalid values")
            self._revision += 1
            return
        if field != "deployment_token":
            raise ClaudeSettingsError("The requested secret field is unavailable")
        env = _mapping(self._draft.get("env", {}), "env")
        if value:
            token_key = "ANTHROPIC_API_KEY" if "ANTHROPIC_AUTH_TOKEN" not in env and "ANTHROPIC_API_KEY" in env else "ANTHROPIC_AUTH_TOKEN"
            env[token_key] = value
        else:
            env.pop("ANTHROPIC_AUTH_TOKEN", None)
            env.pop("ANTHROPIC_API_KEY", None)
        if env:
            self._draft["env"] = env
        else:
            self._draft.pop("env", None)
        validation = self.validate()
        if not validation["valid"]:
            raise ClaudeSettingsError("Claude Settings contains invalid values")
        self._revision += 1

    def _adopt_plugin_model_list(self) -> bool:
        """Take the plugin-written model fields as the current document.

        Once the plugin owns Claude Code's picker, it rewrites ``modelPicker``
        and ``modelSettings`` behind this domain.  A later settings edit must
        keep those fields exactly as the plugin wrote them and must not read
        the known external change as a conflict; every other field still has
        to match what this domain last saw, or the ordinary disk-conflict
        refusal applies.
        """

        if not self.plugin_owns_model_list():
            return False
        text, exists = self._loader(self.settings_path)
        if not exists:
            return False
        try:
            disk = json.loads(text) if text.strip() else {}
        except json.JSONDecodeError:
            raise ClaudeSettingsError(_SAFE_ERROR) from None
        if not isinstance(disk, dict):
            raise ClaudeSettingsError(_SAFE_ERROR)
        if validate_settings(disk):
            raise ClaudeSettingsError("Claude Settings contains invalid values")
        # The plugin manager writes these beside the model fields: the host
        # switch and the marketplace declaration are its record, not this
        # domain's.  Adopt them so an Apply after takeover neither conflicts
        # nor turns the plugin off.
        disk_rest = {key: value for key, value in disk.items() if key not in _PLUGIN_OWNED_FIELDS}
        raw_rest = {key: value for key, value in self._raw.items() if key not in _PLUGIN_OWNED_FIELDS}
        if disk_rest != raw_rest:
            raise ClaudeSettingsError("Claude Settings changed on disk; reload and try again")
        for key in _PLUGIN_OWNED_FIELDS:
            if key in disk:
                self._draft[key] = copy.deepcopy(disk[key])
            elif key in {"modelPicker", "modelSettings"}:
                self._draft.pop(key, None)
        self._baseline_bytes = text.encode("utf-8")
        return True

    def adopt_plugin_document_write(self) -> bool:
        """Take the document a plugin command just wrote as this domain's own.

        Core runs the model-list plugin's own commands -- install, enable,
        disable, uninstall -- and every one of them rewrites Claude Code's
        document inside the gesture that asked for it: enabling installs the
        picker, disabling restores the list the plugin replaced.  Read as an
        external change, that write makes the very next Apply in the same
        gesture ask whether to keep "the current changes" over "the newer file"
        -- a second writer nobody can name, and accepting it writes the
        window's stale list back over the plugin's restore.

        The plugin owns only ``_PLUGIN_OWNED_FIELDS``.  A document that differs
        anywhere else was not rewritten by this command alone, so it is left
        untouched and ``False`` keeps the ordinary conflict path answering for
        it.  ``False`` also says there was nothing new to adopt, so a command
        that wrote nothing changes no revision.
        """

        current = _current_bytes(self.settings_path)
        if current is None or current == self._baseline_bytes:
            return False
        try:
            disk = json.loads(current.decode("utf-8")) if current.strip() else {}
        except (UnicodeDecodeError, json.JSONDecodeError):
            return False
        if not isinstance(disk, dict) or validate_settings(disk):
            return False
        disk_rest = {key: value for key, value in disk.items() if key not in _PLUGIN_OWNED_FIELDS}
        raw_rest = {key: value for key, value in self._raw.items() if key not in _PLUGIN_OWNED_FIELDS}
        if disk_rest != raw_rest:
            return False
        for key in _PLUGIN_OWNED_FIELDS:
            if key in disk:
                self._raw[key] = copy.deepcopy(disk[key])
                self._draft[key] = copy.deepcopy(disk[key])
            else:
                self._raw.pop(key, None)
                self._draft.pop(key, None)
        self._baseline_bytes = current
        self._revision += 1
        return True

    def apply(self, payload: object | None = None) -> dict[str, Any]:
        data = _mapping(payload or {}, "payload")
        if "raw_json" in data or "rawJson" in data:
            self.dispatch("set_raw", data)
        if "deployment" in data:
            self.dispatch("select_deployment", {"deployment": data["deployment"]})
        if "settings" in data:
            self._draft = copy.deepcopy(_mapping(data["settings"], "settings"))
        self._adopt_plugin_model_list()
        validation = self.validate()
        if not validation["valid"]:
            raise ClaudeSettingsError("Claude Settings contains invalid values")
        risks = list(risk_confirmation_codes(self._draft))
        confirmed = data.get("confirm_risks", data.get("confirmRisks", []))
        if "confirmation" in data and not confirmed:
            confirmation = data["confirmation"]
            if confirmation in {"accepted", "claude-risk-confirmed"}:
                confirmed = risks
            elif isinstance(confirmation, str) and confirmation in risks:
                confirmed = [confirmation]
        confirmed_codes = set(_string_list(confirmed, "confirm_risks"))
        missing = [code for code in risks if code not in confirmed_codes]
        if missing:
            raise ConfirmationRequired(missing)
        if _current_bytes(self.settings_path) != self._baseline_bytes:
            raise ClaudeSettingsError("Claude Settings changed on disk; reload and try again")
        if self._desktop is not None:
            try:
                if self._desktop.external_disk_state()["changed"]:
                    raise ClaudeDesktopConfigError(
                        "Claude Desktop configuration changed on disk; reload and try again"
                    )
            except ClaudeDesktopConfigError as exc:
                raise ClaudeSettingsError(str(exc)) from None
        if self._developer is not None:
            try:
                if self._developer.external_disk_state()["changed"]:
                    raise ClaudeDesktopConfigError(
                        "Claude Desktop developer settings changed on disk; reload and try again"
                    )
            except ClaudeDesktopConfigError as exc:
                raise ClaudeSettingsError(str(exc)) from None

        code_dirty = self._draft != self._raw
        # Preserve the existing standalone Claude Code adapter contract for
        # explicit-path callers.  In production, a Desktop-only edit must not
        # create or rewrite ~/.claude/settings.json.
        write_code = code_dirty or self._desktop is None
        if write_code:
            try:
                text = json.dumps(self._draft, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
            except (TypeError, ValueError):
                raise ClaudeSettingsError("Claude Settings contains invalid values") from None
            _atomic_write(self.settings_path, text)
            self._raw = copy.deepcopy(self._draft)
            self._exists = True
            self._baseline_bytes = text.encode("utf-8")
        if self._desktop is not None:
            try:
                self._desktop.apply()
            except ClaudeDesktopConfigError as exc:
                raise ClaudeSettingsError(str(exc)) from None
        if self._developer is not None:
            try:
                self._developer.apply()
            except ClaudeDesktopConfigError as exc:
                raise ClaudeSettingsError(str(exc)) from None
        self._revision += 1
        return {"applied": True, **self.snapshot()}

    def export(self, *, include_sensitive: bool = False) -> dict[str, Any]:
        settings = copy.deepcopy(self._draft)
        result: dict[str, Any] = {
            "domain": self.name,
            "settings": settings if include_sensitive else redact(settings),
        }
        if self._desktop is not None:
            result["desktop"] = (
                self._desktop.draft_state()
                if include_sensitive
                else redact(self._desktop.draft_state())
            )
        if self._developer is not None:
            result["developer"] = (
                self._developer.draft_state()
                if include_sensitive
                else redact(self._developer.draft_state())
            )
        return result

    def import_package(self, payload: object) -> None:
        if not isinstance(payload, Mapping):
            raise ClaudeSettingsError("Claude Settings package is invalid")
        data = copy.deepcopy(dict(payload))
        if data.get("domain", self.name) != self.name or set(data).difference(
            {"domain", "settings", "desktop", "developer"}
        ):
            raise ClaudeSettingsError("Claude Settings package is invalid")
        settings = data.get("settings")
        if not isinstance(settings, Mapping) or validate_settings(settings):
            raise ClaudeSettingsError("Claude Settings package is invalid")
        desktop = data.get("desktop")
        if desktop is not None:
            if self._desktop is None or not isinstance(desktop, Mapping):
                raise ClaudeSettingsError("Claude Desktop configuration is unavailable")
            config = desktop.get("config")
            if not isinstance(config, Mapping):
                raise ClaudeSettingsError("Claude Settings package is invalid")
            try:
                self._desktop.set_raw_text(
                    json.dumps(dict(config), ensure_ascii=False, sort_keys=True)
                )
            except ClaudeDesktopConfigError as exc:
                raise ClaudeSettingsError(str(exc)) from None
        developer = data.get("developer")
        if developer is not None:
            if self._developer is None or not isinstance(developer, Mapping):
                raise ClaudeSettingsError("Claude Desktop developer settings are unavailable")
            try:
                self._developer.set_raw_text(
                    json.dumps(dict(developer), ensure_ascii=False, sort_keys=True)
                )
            except ClaudeDesktopConfigError as exc:
                raise ClaudeSettingsError(str(exc)) from None
        self._draft = copy.deepcopy(dict(settings))
        self._revision += 1


__all__ = [
    "ClaudeDeployment",
    "ClaudeSettingsDomain",
    "ClaudeSettingsError",
    "ConfirmationRequired",
    "DOMAIN_NAME",
    "RISK_CONFIRMATION_CODES",
    "apply_litellm_deployment",
    "default_settings_path",
    "redact",
    "risk_confirmation_codes",
    "validate_settings",
]
