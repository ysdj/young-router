"""Runtime staged settings domain."""

from __future__ import annotations

import secrets

import copy
import hashlib
import json
import os
import re
from pathlib import Path
import tempfile
from collections.abc import Mapping
from typing import Any

import yaml

from .. import host_profile
from ..persistence import PersistenceError, atomic_write_text
from ..security import REDACTED, safe_exception_message
from ._shared import (
    DomainError,
    _action_name,
    _default_provider_config_path,
    _default_runtime_settings_path,
    _file_bytes,
    _mapping,
    _safe_problem,
    _same_file,
)

from ...dsh_config_keys import (
    DSH_VISION_ROUTER_CONFIG_KEY as _DSH_VISION_ROUTER_CONFIG_KEY,
    DSH_VISION_ROUTER_LOCAL_QUICK_KEYS as _DSH_VISION_ROUTER_LOCAL_QUICK_KEYS,
    DSH_VISION_ROUTER_QUICK_KEYS as _DSH_VISION_ROUTER_QUICK_KEYS,
)


_DSH_VISION_ROUTER_ALL_QUICK_KEYS = tuple(
    (*_DSH_VISION_ROUTER_QUICK_KEYS, *_DSH_VISION_ROUTER_LOCAL_QUICK_KEYS)
)
_DSH_VISION_ROUTER_DEFAULTS = {
    "YOUNG_ROUTER_DSH_VISION_ROUTER_ENABLED": "on",
    "YOUNG_ROUTER_DSH_VISION_ROUTER_BACKEND": "auto",
    "YOUNG_ROUTER_DSH_VISION_ROUTER_FREE_FALLBACK": "on",
    "YOUNG_ROUTER_DSH_VISION_ROUTER_TIMEOUT_SECONDS": "45",
    "YOUNG_ROUTER_DSH_VISION_ROUTER_MAX_TOKENS": "4096",
    "YOUNG_ROUTER_DSH_VISION_ROUTER_LOCAL_OLLAMA_ENABLED": "off",
    "YOUNG_ROUTER_DSH_VISION_ROUTER_LOCAL_LM_STUDIO_ENABLED": "off",
}
_DSH_MISSING = object()


def _dsh_json_payload(raw: object) -> dict[str, Any]:
    if not isinstance(raw, str):
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return copy.deepcopy(parsed) if isinstance(parsed, dict) else {}


def _dsh_json_text(payload: Mapping[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _dsh_effective_quick_values(values: Mapping[str, str]) -> dict[str, str]:
    """Project the JSON document into the compact controls above it.

    The quick controls and the editor intentionally share one source of truth.
    The legacy ``inherit`` values remain in the staged storage shape only so an
    older settings file can be opened and rewritten safely; they are never
    exposed as the current UI value.
    """

    payload = _dsh_json_payload(values.get(_DSH_VISION_ROUTER_CONFIG_KEY, ""))
    projected = dict(values)
    enabled = payload.get("enabled", True)
    free_fallback = payload.get("freeFallback", True)
    backend = payload.get("backend", "auto")
    if not isinstance(backend, str) or backend not in {"auto", "local", "api", "off"}:
        backend = "auto"
    projected["YOUNG_ROUTER_DSH_VISION_ROUTER_ENABLED"] = "on" if enabled is not False else "off"
    projected["YOUNG_ROUTER_DSH_VISION_ROUTER_BACKEND"] = backend
    projected["YOUNG_ROUTER_DSH_VISION_ROUTER_FREE_FALLBACK"] = "on" if free_fallback is not False else "off"
    for key, json_key in _DSH_VISION_ROUTER_QUICK_KEYS.items():
        if json_key not in {"timeoutSeconds", "maxTokens"}:
            continue
        value = payload.get(json_key, int(_DSH_VISION_ROUTER_DEFAULTS[key]))
        try:
            numeric = int(value)
        except (TypeError, ValueError):
            numeric = int(_DSH_VISION_ROUTER_DEFAULTS[key])
        projected[key] = str(numeric)
    for key, json_key in _DSH_VISION_ROUTER_LOCAL_QUICK_KEYS.items():
        local = payload.get(json_key)
        projected[key] = "on" if isinstance(local, dict) and local.get("enabled") is True else "off"
    return projected


def _dsh_set_json_value(payload: dict[str, Any], key: str, value: str) -> None:
    json_key = _DSH_VISION_ROUTER_QUICK_KEYS.get(key) or _DSH_VISION_ROUTER_LOCAL_QUICK_KEYS.get(key)
    if json_key is None:
        return
    if key in _DSH_VISION_ROUTER_LOCAL_QUICK_KEYS:
        local = payload.get(json_key)
        if not isinstance(local, dict):
            local = {}
        local["enabled"] = value == "on"
        payload[json_key] = local
        return
    if json_key in {"enabled", "freeFallback"}:
        payload[json_key] = value == "on"
    elif json_key in {"timeoutSeconds", "maxTokens"}:
        if value.strip():
            payload[json_key] = int(value)
        else:
            payload.pop(json_key, None)
    else:
        payload[json_key] = value


#: The one record ``config.yaml`` keeps its proxy credential in.
#:
#: ``general_settings.master_key`` is where LiteLLM reads the key every client
#: of this machine's proxy has to present, so it stays in that document rather
#: than becoming a second setting Core owns: the provider editor, the Codex
#: editor, the staged runtime copy and any hand edit already read it there.
MASTER_KEY_SETTING = "YOUNG_ROUTER_MASTER_KEY"
#: The one setting a host may state instead of storing.
#:
#: The port the proxy listens on is published in a reverse proxy and a health
#: probe, both of which name a number; a host that serves other people's clients
#: states it in its own environment rather than letting a document that travelled
#: over WebDAV choose one (see ``host_profile.stated_port``).
PORT_SETTING = "LITELLM_PORT"
#: The value a document that states no key is read as, and the one a restore
#: writes. ``config.example.yaml`` publishes the same default.
DEFAULT_MASTER_KEY = "sk-young-router"
#: What a key may contain.  URL-safe base64, the ``sk-`` prefix, and every
#: punctuation mark a generated key carries fit; whitespace, a quote, a block
#: scalar marker and a flow indicator do not, because writing one unquoted
#: would restructure the document around it rather than set a key.
_MASTER_KEY_VALUE = re.compile(r"[A-Za-z0-9._~+/=:@!*(),;-]{1,256}")


def master_key_is_valid(key: object) -> bool:
    """Whether one value can be written as a plain scalar master key."""

    if not isinstance(key, str) or _MASTER_KEY_VALUE.fullmatch(key) is None:
        return False
    # The value is written unquoted, so YAML has to read the same string back:
    # otherwise a key such as ``123``, ``on`` or ``~`` turns into a number, a
    # bool or null and the document is refused on Apply instead of here.
    try:
        return yaml.safe_load(f"master_key: {key}") == {"master_key": key}
    except yaml.YAMLError:
        return False


def master_key_from_document(text: str) -> str:
    """The key this configuration hands its clients, or the built-in one.

    A document that states no key, and a key written as an ``os.environ/``
    reference this process cannot resolve, both read as the default: the field
    then states the key a client actually has to present, and a restore writes
    that same value back instead of leaving an unresolvable reference in place.

    The parse is shared with every other reader of this document: one window
    refresh read this key out of the same ``config.yaml`` the Codex editor had
    just parsed, so a second 25 ms parse of those bytes was paid to answer a
    question the first parse had already answered.  A caller that holds text no
    file on disk contains (a staged draft, a document being rewritten) still
    parses it through the same cache, keyed on that text.
    """

    try:
        from .. import codex_config

        document = codex_config.master_key_document(text)
    except Exception:
        document = None
    settings = document.get("general_settings") if isinstance(document, Mapping) else None
    value = settings.get("master_key") if isinstance(settings, Mapping) else None
    if isinstance(value, str) and value.startswith("os.environ/"):
        value = os.environ.get(value.removeprefix("os.environ/").strip(), "")
    text_value = value.strip() if isinstance(value, str) else ""
    return text_value or DEFAULT_MASTER_KEY


#: The runtime setting naming the browser page's key.
#:
#: It is a runtime setting rather than a document line because the page is one
#: of this app's own surfaces: the General pane shows it through the plaintext
#: lease every other credential here uses, it is staged and applied with the
#: rest of the Runtime document, and no hand edit of ``config.yaml`` can state
#: a second copy.  ``hidden`` keeps it out of the Runtime pane, whose rows are
#: the ones a person tunes; this one is only ever set in General.
WEB_PASSWORD_SETTING = "YOUNG_ROUTER_WEB_PASSWORD"


def generate_web_password() -> str:
    """A password nobody has to invent, and nobody can guess.

    Six groups of four from a 32-character alphabet is 120 bits of entropy and
    fits on a sticky note; the dashes make it readable when someone dictates it
    over a call rather than pasting it.
    """

    alphabet = "abcdefghijkmnopqrstuvwxyz23456789"
    return "-".join(
        "".join(secrets.choice(alphabet) for _ in range(4)) for _ in range(6)
    )


def _yaml_node_after(events: list[yaml.Event], index: int) -> int:
    depth = 0
    while True:
        event = events[index]
        index += 1
        if isinstance(event, (yaml.MappingStartEvent, yaml.SequenceStartEvent)):
            depth += 1
        elif isinstance(event, (yaml.MappingEndEvent, yaml.SequenceEndEvent)):
            depth -= 1
        if depth == 0:
            return index


def _yaml_child(events: list[yaml.Event], index: int, name: str) -> int | None:
    """Find the direct mapping value, skipping nested keys and values."""

    value = None
    index += 1
    while not isinstance(events[index], yaml.MappingEndEvent):
        key = events[index]
        child = _yaml_node_after(events, index)
        if isinstance(key, yaml.ScalarEvent) and key.value == name:
            value = child
        index = _yaml_node_after(events, child)
    return value


def _insert_yaml_entry(text: str, events: list[yaml.Event], index: int, entry: str, newline: str) -> str:
    mapping = events[index]
    mark = mapping.end_mark
    if mapping.flow_style:
        entry += "" if isinstance(events[index + 1], yaml.MappingEndEvent) else ", "
    else:
        entry += newline + " " * mark.column
    return text[:mark.index] + entry + text[mark.index:]


def _replace_yaml_scalar(text: str, scalar: yaml.Event, value: str, newline: str) -> str:
    start, end = scalar.start_mark.index, scalar.end_mark.index
    if isinstance(scalar, yaml.ScalarEvent) and (scalar.anchor or scalar.style in {"|", ">"}):
        # The token starts after any &anchor. Also retain a block scalar's
        # header comment, which its source span otherwise includes.
        for token in yaml.scan(text):
            if token.start_mark.index >= end:
                break
            if isinstance(token, yaml.ScalarToken) and token.start_mark.index >= start:
                start = token.start_mark.index
                if token.style in {"|", ">"}:
                    header = text[start:end].splitlines()[0]
                    comment = re.search(r"[ \t]+#.*", header)
                    if comment:
                        value += comment.group()
                break
    if start == end:
        value = (" " if text[start - 1:start] == ":" else ": ") + value
        if text[start:start + 1] == "#":
            value += " "
    # Block scalar spans include the newline before the next entry; ordinary
    # scalar spans exclude it. Keep that boundary when changing scalar style.
    trailing_newlines = re.search(r"[\r\n\x85\u2028\u2029]+\Z", text[start:end])
    if trailing_newlines:
        value += trailing_newlines.group()
    elif end == len(text):
        value += newline
    return text[:start] + value + text[end:]


def _setting_line_in_document(text: str, name: str, value: str) -> str:
    """Use YAML structure to locate the field and rewrite only its source span."""

    try:
        events = list(yaml.parse(text))
        if sum(isinstance(event, yaml.DocumentStartEvent) for event in events) > 1:
            raise DomainError("The provider configuration is invalid")
        line_break = re.search(r"\r\n|\n|\r", text)
        newline = line_break.group() if line_break else "\n"
        root_index = 2
        root = events[root_index] if len(events) > root_index else None
        if isinstance(root, yaml.MappingStartEvent):
            settings_index = _yaml_child(events, root_index, "general_settings")
            if settings_index is not None:
                settings = events[settings_index]
                if isinstance(settings, yaml.MappingStartEvent):
                    child_index = _yaml_child(events, settings_index, name)
                    rendered = json.dumps(value) if settings.flow_style else value
                    if child_index is None:
                        return _insert_yaml_entry(text, events, settings_index, f"{name}: {rendered}", newline)
                    child = events[child_index]
                    if isinstance(child, (yaml.ScalarEvent, yaml.AliasEvent)):
                        if isinstance(child, yaml.ScalarEvent):
                            if child.style == "'":
                                rendered = f"'{value}'"
                            elif child.style == '"':
                                rendered = json.dumps(value)
                        return _replace_yaml_scalar(text, child, rendered, newline)
                entry = f"{name}: {json.dumps(value)}"
                if isinstance(settings, yaml.AliasEvent):
                    entry = f"<<: *{settings.anchor}, {entry}"
                elif not (
                    isinstance(settings, yaml.ScalarEvent)
                    and settings.style is None
                    and settings.value in {"", "null", "Null", "NULL", "~"}
                ):
                    raise DomainError("The provider configuration is invalid")
                return _replace_yaml_scalar(text, settings, "{" + entry + "}", newline)
            if root.flow_style:
                entry = f"general_settings: {{{name}: {json.dumps(value)}}}"
                return _insert_yaml_entry(text, events, root_index, entry, newline)
            indent = " " * root.end_mark.column
        elif root is None or (isinstance(root, yaml.ScalarEvent) and root.value == "" and root.style is None):
            indent = ""
        else:
            raise DomainError("The provider configuration is invalid")
        position = events[-2].start_mark.index if root is not None else len(text)
        prefix = text[:position]
        separator = newline if prefix.removeprefix("\ufeff") and not prefix.endswith(("\r", "\n")) else ""
        section = f"{indent}general_settings:{newline}{indent}  {name}: {value}{newline}"
        return prefix + separator + section + text[position:]
    except yaml.YAMLError:
        # Parser diagnostics include the source line, which can hold secrets.
        raise DomainError("The provider configuration is invalid") from None


def master_key_in_document(text: str, key: str) -> str:
    """Rewrite one document's master key, touching nothing else."""

    if not master_key_is_valid(key):
        raise DomainError("The API key contains unsupported characters")
    return _setting_line_in_document(text, "master_key", key)


class RuntimeSettingsDomain:
    """Staged runtime settings backed by ``runtime_settings_io`` validation."""

    name = "runtime"
    # The proxy key is one of these because it is a credential the user may
    # read and replace, and the native pane renders it in the clear through the
    # one plaintext lease.  It is *not* stored in this file: see
    # ``master_key_path``.
    _SECRET_KEYS = frozenset({
        "YOUNG_ROUTER_DSH_VISION_ROUTER_CONFIG_JSON",
        MASTER_KEY_SETTING,
    })

    def __init__(self, settings_path: Path | str | None = None, *, config_path: Path | str | None = None):
        self.settings_path = Path(settings_path).expanduser() if settings_path else _default_runtime_settings_path()
        self.our_free_model = None
        self.specs: dict[str, Any] = {}
        self._metadata: dict[str, dict[str, Any]] = {}
        self._raw_values: dict[str, str] = {}
        self._draft_values: dict[str, str] = {}
        # Only used while an older staged session still has an explicit quick
        # override. New edits always write the shared JSON document directly.
        self._dsh_legacy_bases: dict[str, tuple[bool, object]] = {}
        self._baseline_bytes: bytes | None = None
        # The proxy key lives in ``config.yaml``, not in this file, so it is
        # read and written beside these values; the bytes it was read from are
        # what an Apply compares against, exactly like this file's own baseline.
        # The document is the one this Core was told to serve, so a Core run
        # against a copy never edits the configuration the native app is using.
        # A gateway states its own key in the file ``host_profile`` names, and
        # that file -- not this document -- is what this field then owns.
        self.master_key_path: Path = (
            Path(config_path).expanduser() if config_path else _default_provider_config_path()
        )
        self._master_key: str = DEFAULT_MASTER_KEY
        self._master_key_bytes: bytes | None = None
        self._master_key_draft: str = DEFAULT_MASTER_KEY
        # A host that states its own key keeps it in the file that host names,
        # not in the shared document: the pane reads and replaces that file, so
        # a key shown here is the one this proxy actually accepts.
        self._master_key_host_path: Path | None = None
        self._master_key_host_stated = False
        # Read by Core right after this domain's Apply: the proxy authenticates
        # with that key, so a commit that changed it needs a replaced process
        # rather than the rolling reload a document change takes.
        self._last_apply_master_key_changed = False
        self.revision = 0
        self.reload()

    def attach_our_free_model(self, runtime: object | None) -> None:
        """Apply a committed worker setting through its owning runtime."""

        self.our_free_model = runtime

    def _apply_values(self, values: Mapping[str, str]) -> None:
        if self.our_free_model is None:
            return
        settings = {
            "defaultMaxTokens": values["YOUNG_ROUTER_OUR_FREE_MODEL_MAX_TOKENS"],
            "exposeRegionModels": values["YOUNG_ROUTER_OUR_FREE_MODEL_EXPOSE_REGION_MODELS"],
            "probeIntervalMinutes": values["YOUNG_ROUTER_OUR_FREE_MODEL_REFRESH_INTERVAL_MINUTES"],
            "standaloneProbe": values["YOUNG_ROUTER_OUR_FREE_MODEL_PROBE_ON_REFRESH"],
            "sourceDir": values["YOUNG_ROUTER_OUR_FREE_MODEL_SOURCE_DIR"],
        }
        if settings == self.our_free_model.settings:
            return
        self.our_free_model.stop()
        self.our_free_model.settings = settings

    @staticmethod
    def _defaults(specs: Mapping[str, Any]) -> dict[str, str]:
        from ..runtime_settings_io import normalize_payload_value

        return {key: normalize_payload_value(spec, spec.default) for key, spec in specs.items()}

    def _load(self) -> tuple[dict[str, Any], dict[str, str], bytes | None]:
        from ..runtime_settings_io import load_specs, read_settings_file

        from ..runtime_settings_schema import runtime_settings_metadata

        try:
            specs = load_specs()
            metadata_items = runtime_settings_metadata()
            metadata = {
                str(item["key"]): copy.deepcopy(item)
                for item in metadata_items
                if isinstance(item, Mapping) and isinstance(item.get("key"), str)
            }
            baseline = _file_bytes(self.settings_path)
            values = read_settings_file(self.settings_path, specs)
            values = self._canonicalize_dsh_values(values)
            document_baseline = _file_bytes(self.master_key_path)
            host_path = host_profile.stated_key_path() if host_profile.active() else None
            host_key = host_profile.stated_key() if host_path is not None else ""
            if host_path is not None and host_key:
                # The proxy is handed this file's key (``host_profile.document``),
                # so this is the credential a client of this host presents --
                # the shared document's line belongs to another machine.
                key = host_key
                key_baseline = _file_bytes(host_path)
            else:
                host_path = None
                key_baseline = document_baseline
                key = master_key_from_document(
                    document_baseline.decode("utf-8", "replace") if document_baseline is not None else ""
                )
        except DomainError:
            raise
        except Exception as exc:
            raise _safe_problem(exc, "Runtime settings could not be loaded") from None
        self._metadata = metadata
        self._master_key = key
        self._master_key_bytes = key_baseline
        self._master_key_host_path = host_path
        self._master_key_host_stated = host_path is not None
        return specs, values, baseline

    @staticmethod
    def _canonicalize_dsh_values(values: Mapping[str, str]) -> dict[str, str]:
        """Fold legacy quick overrides into the persisted JSON document."""

        result = dict(values)
        payload = _dsh_json_payload(result.get(_DSH_VISION_ROUTER_CONFIG_KEY, ""))
        changed = False
        for key in _DSH_VISION_ROUTER_ALL_QUICK_KEYS:
            raw = result.get(key, "inherit")
            if raw not in {"", "inherit"}:
                _dsh_set_json_value(payload, key, raw)
                changed = True
        if changed:
            result[_DSH_VISION_ROUTER_CONFIG_KEY] = _dsh_json_text(payload)
        for key in _DSH_VISION_ROUTER_ALL_QUICK_KEYS:
            result[key] = "" if key in {"YOUNG_ROUTER_DSH_VISION_ROUTER_TIMEOUT_SECONDS", "YOUNG_ROUTER_DSH_VISION_ROUTER_MAX_TOKENS"} else "inherit"
        return result

    def _field_projection(self, key: str, spec: Any, value: str) -> dict[str, Any]:
        default = self._defaults({key: spec})[key]
        # dsh quick fields are projections of the JSON document. Expose the
        # effective JSON defaults to the UI instead of the legacy storage
        # marker (``inherit``/empty), so the field metadata has the same
        # meaning as the displayed value.
        display_default = _DSH_VISION_ROUTER_DEFAULTS.get(key, default)
        # A host publishes its port in a reverse proxy and a health probe; the
        # document cannot choose another one (see host_profile.stated_port).
        # Reporting the stored-or-default number here would state a port this
        # machine will never listen on.
        stated_port = host_profile.stated_port() if key == PORT_SETTING else None
        if stated_port is not None:
            value = str(stated_port)
        metadata = self._metadata.get(key, {})
        is_secret = key in self._SECRET_KEYS or metadata.get("secret") is True
        configured = value != display_default
        baseline_value = self._raw_values.get(key, default)
        ui_kind = {
            "bool": "toggle",
            "bool_auto": "toggle",
            "enum": "choice",
            "int": "integer",
            "optional_int": "integer",
            "float": "number",
            "optional_float": "number",
            "mb": "number",
            "optional_mb": "number",
            "string": "text",
        }.get(spec.kind, spec.kind)
        options = list(spec.options)
        if spec.kind == "bool_auto" and not options:
            options = ["auto", "off"]
        if key in _DSH_VISION_ROUTER_ALL_QUICK_KEYS:
            options = [option for option in options if option != "inherit"]
        return {
            "id": key,
            "key": key,
            "kind": ui_kind,
            "storage_kind": spec.kind,
            "category": str(metadata.get("category", "Runtime")),
            "label": str(metadata.get("label", key)),
            "unit": str(metadata.get("unit", "")),
            "help": str(metadata.get("help", "")),
            "default": display_default,
            "minimum": spec.minimum,
            "maximum": spec.maximum,
            "options": options,
            "value": REDACTED if is_secret and configured else value,
            "configured": configured,
            "retained": is_secret and baseline_value != default,
            "will_clear": is_secret and baseline_value != default and value == default,
            "secret": is_secret,
            "hidden": bool(metadata.get("hidden", False)),
            "retain_existing": str(metadata.get("retain_existing", "")),
            # The page draws a stated value without offering to replace it: a
            # port this host publishes is not a preference of the document.
            # Stated only when this machine states one, so a desktop pane is
            # unchanged.
            "host_stated": stated_port is not None,
        }

    def _is_secret_setting(self, key: str) -> bool:
        return key in self._SECRET_KEYS or self._metadata.get(key, {}).get("secret") is True

    def snapshot(self) -> dict[str, Any]:
        projected = _dsh_effective_quick_values(self._draft_values)
        fields = [self._field_projection(key, spec, projected.get(key, "")) for key, spec in self.specs.items()]
        defaults = self._defaults(self.specs)
        # One redaction rule for every secret: the set this class names and the
        # ones the schema marks.  Reading only the class set leaked the page's
        # key into the snapshot, because its spec is the one that says it.
        values = {
            key: (REDACTED if self._is_secret_setting(key) and value != defaults.get(key, "") else value)
            for key, value in projected.items()
        }
        # One name for the catalogue: ``fields`` and ``settings`` were the same
        # list, so the snapshot carried it twice and every window parsed both.
        # Readers use ``settings``.
        return {
            "domain": self.name,
            "revision": self.revision,
            "settings": fields,
            "values": values,
            "raw_editor_available": True,
            # The pane says whose key the field states.  A host that states one
            # owns it; the shared document's line cannot replace it.
            "master_key_host_stated": self._master_key_host_stated,
        }

    def draft_state(self) -> object:
        # The key is one of the values one Apply commits, so a staged key is
        # staged work exactly like a staged threshold: Core's own dirty flag
        # compares this projection with the applied baseline.  It rides in the
        # same flat projection rather than a second shape, because the staging
        # it answers for is one document-wide draft.
        return {**copy.deepcopy(self._draft_values), MASTER_KEY_SETTING: self._master_key_draft}

    def committed_relay_balance_intervals(self) -> tuple[int, int]:
        from ..runtime_settings_schema import (
            RELAY_NEGATIVE_BALANCE_INTERVAL_KEY,
            RELAY_SIGNED_IN_BALANCE_INTERVAL_KEY,
        )

        values = self._raw_values
        return (
            int(values[RELAY_NEGATIVE_BALANCE_INTERVAL_KEY]) * 60,
            int(values[RELAY_SIGNED_IN_BALANCE_INTERVAL_KEY]) * 60,
        )

    def transaction_checkpoint(self) -> dict[str, object]:
        """Capture the staged document, not the attached lane runtime.

        ``our_free_model`` is the live bridge Core hands this domain; it owns
        locks and worker threads, so a plain deepcopy of the domain's
        ``__dict__`` cannot capture it — and a failed Apply is exactly when
        Core has to restore what it captured.
        """

        return {
            "specs": copy.deepcopy(self.specs),
            "metadata": copy.deepcopy(self._metadata),
            "raw_values": copy.deepcopy(self._raw_values),
            "draft_values": copy.deepcopy(self._draft_values),
            "dsh_legacy_bases": copy.deepcopy(self._dsh_legacy_bases),
            "baseline_bytes": self._baseline_bytes,
            "master_key": self._master_key,
            "master_key_bytes": self._master_key_bytes,
            "master_key_draft": self._master_key_draft,
            "master_key_host_path": str(self._master_key_host_path) if self._master_key_host_path is not None else None,
            "master_key_host_stated": self._master_key_host_stated,
            "last_apply_master_key_changed": self._last_apply_master_key_changed,
            "revision": self.revision,
        }

    def restore_transaction(self, checkpoint: Mapping[str, object]) -> None:
        self.specs = copy.deepcopy(checkpoint["specs"])
        self._metadata = copy.deepcopy(checkpoint["metadata"])
        self._raw_values = copy.deepcopy(checkpoint["raw_values"])
        self._draft_values = copy.deepcopy(checkpoint["draft_values"])
        self._dsh_legacy_bases = copy.deepcopy(checkpoint["dsh_legacy_bases"])
        self._baseline_bytes = checkpoint["baseline_bytes"]  # type: ignore[assignment]
        self._master_key = str(checkpoint["master_key"])
        self._master_key_bytes = checkpoint["master_key_bytes"]  # type: ignore[assignment]
        self._master_key_draft = str(checkpoint["master_key_draft"])
        host_path = checkpoint.get("master_key_host_path")
        self._master_key_host_path = Path(str(host_path)) if isinstance(host_path, str) and host_path else None
        self._master_key_host_stated = bool(checkpoint.get("master_key_host_stated", False))
        self._last_apply_master_key_changed = bool(checkpoint["last_apply_master_key_changed"])
        self.revision = int(checkpoint["revision"])  # type: ignore[arg-type]

    def _validate_values(self, values: Mapping[str, object]) -> dict[str, str]:
        from ..runtime_settings_io import validate_values

        try:
            return validate_values(dict(values), self.specs)
        except Exception as exc:
            raise _safe_problem(exc, "Runtime settings are invalid") from None

    def _set_values(self, value: object) -> None:
        data = _mapping(value, "runtime values")
        values = data.get("values", data)
        updates = _mapping(values, "runtime values")
        draft = copy.deepcopy(self._draft_values)
        quick_updates: dict[str, str] = {}
        if _DSH_VISION_ROUTER_CONFIG_KEY in updates:
            self._dsh_legacy_bases.clear()
        for key, item in updates.items():
            if key not in self.specs:
                raise DomainError("Runtime settings contain an unsupported field")
            if item == "__YOUNG_ROUTER_RETAIN_EXISTING__":
                if key not in self._SECRET_KEYS:
                    raise DomainError("Runtime settings are invalid")
                continue
            if not isinstance(item, str):
                raise DomainError("Runtime setting values must be text")
            if key in _DSH_VISION_ROUTER_ALL_QUICK_KEYS:
                quick_updates[key] = item
            else:
                draft[key] = item
        if quick_updates:
            payload = _dsh_json_payload(draft.get(_DSH_VISION_ROUTER_CONFIG_KEY, ""))
            from ..runtime_settings_io import normalize_payload_value

            for key, item in quick_updates.items():
                legacy_inherit = item == "inherit" or (
                    item == ""
                    and key in {
                        "YOUNG_ROUTER_DSH_VISION_ROUTER_TIMEOUT_SECONDS",
                        "YOUNG_ROUTER_DSH_VISION_ROUTER_MAX_TOKENS",
                    }
                )
                if legacy_inherit:
                    previous = self._dsh_legacy_bases.pop(key, None)
                    if previous is None:
                        continue
                    json_key = _DSH_VISION_ROUTER_QUICK_KEYS.get(key) or _DSH_VISION_ROUTER_LOCAL_QUICK_KEYS.get(key)
                    if json_key is None:
                        continue
                    present, previous_value = previous
                    if not present:
                        payload.pop(json_key, None)
                    else:
                        payload[json_key] = copy.deepcopy(previous_value)
                    continue
                try:
                    item = normalize_payload_value(self.specs[key], item)
                except Exception as exc:
                    raise _safe_problem(exc, "Runtime settings are invalid") from None
                json_key = _DSH_VISION_ROUTER_QUICK_KEYS.get(key) or _DSH_VISION_ROUTER_LOCAL_QUICK_KEYS.get(key)
                if json_key is not None and key not in self._dsh_legacy_bases:
                    local = payload.get(json_key, _DSH_MISSING)
                    self._dsh_legacy_bases[key] = (local is not _DSH_MISSING, copy.deepcopy(local))
                _dsh_set_json_value(payload, key, item)
            draft[_DSH_VISION_ROUTER_CONFIG_KEY] = _dsh_json_text(payload)
            # Quick fields are a projection of JSON, never a second persisted
            # override layer. ``inherit`` is retained only for old files and
            # old IPC callers; the UI does not offer it.
            for key in quick_updates:
                draft[key] = "" if key in {"YOUNG_ROUTER_DSH_VISION_ROUTER_TIMEOUT_SECONDS", "YOUNG_ROUTER_DSH_VISION_ROUTER_MAX_TOKENS"} else "inherit"
        self._draft_values = self._validate_values(draft)

    def _set_setting(self, data: Mapping[str, Any]) -> None:
        key = data.get("key")
        if not isinstance(key, str) or key not in self.specs:
            raise DomainError("Runtime settings contain an unsupported field")
        if key == PORT_SETTING and host_profile.stated_port() is not None:
            # A stored value would sit inert in the document and read as a
            # change that never happened: the host states this port in its
            # unit, its reverse proxy and its health probe.
            raise DomainError("This host states its port; the port is not a document setting")
        value = data.get("value")
        if isinstance(value, bool):
            if self.specs[key].kind == "bool_auto":
                value = "auto" if value else "off"
            elif self.specs[key].kind == "bool":
                value = "1" if value else "0"
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            value = str(value)
        if not isinstance(value, str):
            raise DomainError("Runtime setting values must be text")
        self._set_values({"values": {key: value}})

    def _clear_setting(self, data: Mapping[str, Any]) -> None:
        key = data.get("key")
        if not isinstance(key, str) or key not in self.specs:
            raise DomainError("Runtime settings contain an unsupported field")
        if key in _DSH_VISION_ROUTER_ALL_QUICK_KEYS:
            payload = _dsh_json_payload(self._draft_values.get(_DSH_VISION_ROUTER_CONFIG_KEY, ""))
            json_key = _DSH_VISION_ROUTER_QUICK_KEYS.get(key) or _DSH_VISION_ROUTER_LOCAL_QUICK_KEYS.get(key)
            if json_key is not None:
                if key in {
                    "YOUNG_ROUTER_DSH_VISION_ROUTER_TIMEOUT_SECONDS",
                    "YOUNG_ROUTER_DSH_VISION_ROUTER_MAX_TOKENS",
                }:
                    payload.pop(json_key, None)
                else:
                    _dsh_set_json_value(payload, key, _DSH_VISION_ROUTER_DEFAULTS[key])
                draft = copy.deepcopy(self._draft_values)
                draft[_DSH_VISION_ROUTER_CONFIG_KEY] = _dsh_json_text(payload)
                draft[key] = "" if key in {
                    "YOUNG_ROUTER_DSH_VISION_ROUTER_TIMEOUT_SECONDS",
                    "YOUNG_ROUTER_DSH_VISION_ROUTER_MAX_TOKENS",
                } else "inherit"
                self._dsh_legacy_bases.pop(key, None)
                self._draft_values = self._validate_values(draft)
                return
        self._draft_values[key] = self._defaults({key: self.specs[key]})[key]

    def _set_raw(self, data: Mapping[str, Any]) -> None:
        source = data.get("raw_text", data.get("text", data.get("settings_text")))
        if not isinstance(source, str):
            raise DomainError("Runtime settings text must be text")
        try:
            with tempfile.TemporaryDirectory(prefix="litellm-core-runtime-validate-") as directory:
                path = Path(directory) / "runtime-settings.env"
                atomic_write_text(path, source)
                from ..runtime_settings_io import read_settings_file

                values = read_settings_file(path, self.specs)
        except Exception as exc:
            raise _safe_problem(exc, "Runtime settings are invalid") from None
        self._dsh_legacy_bases.clear()
        self._draft_values = self._canonicalize_dsh_values(values)

    def dispatch(self, action: str, payload: object | None = None) -> dict[str, Any]:
        name = _action_name(action)
        data = _mapping(payload or {})
        if name in {"set", "patch", "replace"}:
            self._set_values(data)
        elif name in {"set_setting", "setsetting"}:
            self._set_setting(data)
        elif name in {"clear_setting", "clearsetting"}:
            self._clear_setting(data)
        elif name in {"set_raw", "setraw"}:
            self._set_raw(data)
        elif name in {"restore_defaults", "defaults"}:
            self._dsh_legacy_bases.clear()
            self._draft_values = self._defaults(self.specs)
            self._master_key_draft = DEFAULT_MASTER_KEY
        elif name in {"reset", "cancel", "reload"}:
            self._dsh_legacy_bases.clear()
            self._draft_values = copy.deepcopy(self._raw_values)
            self._master_key_draft = self._master_key
        else:
            raise DomainError("The requested runtime action is unavailable")
        self.revision += 1
        return self.snapshot()

    def secret_present(self, field: str, target: str | None = None) -> bool:
        if field == "setting" and target == MASTER_KEY_SETTING:
            # The key always has a value: a document that states none is read
            # as the published default, and the field states that same value.
            return bool(self._master_key_draft)
        if field != "setting" or not isinstance(target, str) or target not in self.specs:
            raise DomainError("The requested secret field is unavailable")
        if not self._is_secret_setting(target):
            raise DomainError("The requested secret field is unavailable")
        default = self._defaults({target: self.specs[target]})[target]
        return self._draft_values.get(target, default) != default

    def trusted_secret_value(self, field: str, target: str | None = None) -> str:
        """Return the one runtime credential authorized for native editing."""

        if field == "setting" and target == MASTER_KEY_SETTING:
            # Handed only to the native host, over a read-once lease, so the
            # field can draw the key in the clear without Core ever putting a
            # credential into a snapshot.
            return self._master_key_draft
        if field != "setting" or target not in {_DSH_VISION_ROUTER_CONFIG_KEY, WEB_PASSWORD_SETTING}:
            raise DomainError("The requested secret field is unavailable")
        if target not in self.specs or not self._is_secret_setting(target):
            raise DomainError("The requested secret field is unavailable")
        default = self._defaults({target: self.specs[target]})[target]
        value = self._draft_values.get(target, default)
        if not isinstance(value, str):
            raise DomainError("The requested secret field is unavailable")
        return value

    def stage_secret(self, field: str, target: str | None, value: str) -> None:
        if field == "setting" and target == MASTER_KEY_SETTING:
            key = value.strip()
            if not key:
                # An empty key is LiteLLM's unauthenticated mode, which this
                # app never offers: every route would accept any request.
                raise DomainError("The API key cannot be empty")
            if not master_key_is_valid(key):
                raise DomainError("The API key contains unsupported characters")
            self._master_key_draft = key
            self.revision += 1
            return
        if field != "setting" or not isinstance(target, str) or target not in self.specs:
            raise DomainError("The requested secret field is unavailable")
        if not self._is_secret_setting(target):
            raise DomainError("The requested secret field is unavailable")
        # A snapshot states a secret's stored text as REDACTED.  A staged value
        # that carries that marker is the redacted projection, never the
        # document: writing it back would replace the real setting with the
        # placeholder -- for the JSON document that means the quick controls
        # project `configured` instead of a token limit, and the document itself
        # is then no longer editable, because the editor reads what is stored.
        if value.strip() == REDACTED:
            raise DomainError("The requested secret field is unavailable")
        self._set_values({"values": {target: value}})
        self.revision += 1

    def web_password(self) -> str:
        """The key a browser types to open this router's page.

        Read from the applied values, not the draft: the page has to keep
        answering with the key it was given while a General edit sits staged,
        exactly like every other setting the running service reads.
        """

        value = self._raw_values.get(WEB_PASSWORD_SETTING, "")
        return value.strip() if isinstance(value, str) else ""

    def ensure_web_password(self) -> str:
        """Give a page that states no key one, and say it.

        A page with no key serves nothing, which reads as a broken feature
        rather than a closed door.  So the one moment a key is needed and none
        exists, one is generated and written -- the value the General pane then
        shows, overridable there and nowhere else.
        """

        current = self.web_password()
        if current:
            return current
        password = generate_web_password()
        if WEB_PASSWORD_SETTING not in self.specs:
            return password
        self._draft_values[WEB_PASSWORD_SETTING] = password
        try:
            atomic_write_text(self.settings_path, self._encoded_draft())
        except PersistenceError as exc:
            raise DomainError(safe_exception_message(exc)) from None
        self._raw_values[WEB_PASSWORD_SETTING] = password
        self._baseline_bytes = _file_bytes(self.settings_path)
        self.revision += 1
        return password

    def validate(self, payload: object | None = None) -> dict[str, Any]:
        try:
            values = self._draft_values
            if payload is not None:
                data = _mapping(payload)
                values = copy.deepcopy(values)
                updates = _mapping(data.get("values", data), "runtime values")
                values.update(updates)
            self._validate_values(values)
        except DomainError:
            return {"valid": False, "errors": ["Runtime settings are invalid"]}
        return {"valid": True, "errors": []}

    @staticmethod
    def _stored_value(spec: Any, value: str) -> str:
        from ..runtime_settings_io import stored_value

        try:
            return stored_value(spec, value)
        except Exception:
            raise DomainError("Runtime settings are invalid") from None

    def _encoded_draft(self) -> str:
        from ..runtime_settings_io import RUNTIME_SETTINGS_HEADER

        normalized = self._validate_values(self._draft_values)
        defaults = self._defaults(self.specs)
        lines = [RUNTIME_SETTINGS_HEADER]
        for key, spec in self.specs.items():
            if normalized[key] == defaults[key]:
                continue
            lines.append(f"{key}={self._stored_value(spec, normalized[key])}")
        return "\n".join(lines) + "\n"

    def apply(self, payload: object | None = None) -> dict[str, Any]:
        if payload is not None:
            data = _mapping(payload)
            if "values" in data:
                self._set_values(data)
        validation = self.validate()
        if not validation["valid"]:
            raise DomainError("Runtime settings are invalid")
        if not _same_file(self.settings_path, self._baseline_bytes):
            raise DomainError("Runtime settings changed on disk; reload and try again")
        try:
            atomic_write_text(self.settings_path, self._encoded_draft())
        except PersistenceError as exc:
            raise DomainError(safe_exception_message(exc)) from None
        key_changed = self._master_key_draft != self._master_key
        if key_changed:
            self._write_master_key()
        self._last_apply_master_key_changed = key_changed
        self.reload()
        self._apply_values(self._raw_values)
        # The proxy reads this key at startup, so a changed one reaches a
        # client only after the service restarts; the caller stages that.
        return {"applied": True, "master_key_changed": key_changed, **self.snapshot()}

    def master_key_changed(self) -> bool:
        """Whether the Apply just performed replaced the proxy's key."""

        return self._last_apply_master_key_changed

    def _write_master_key(self) -> None:
        """Replace the one key this proxy accepts.

        A host that states its own key keeps it outside the shared document, so
        that file is the one written there; every other installation owns the
        key's line in ``config.yaml``.  The two writes share one rule: re-read
        what this draft was based on, refuse when it moved, and leave every
        byte this field did not write alone.
        """

        if self._master_key_host_path is not None:
            self._write_host_master_key(self._master_key_host_path)
            return
        if self._master_key_bytes is None:
            # A key needs a document to live in: with no provider
            # configuration there is no proxy to hand any key to.
            raise DomainError("Provider configuration is unavailable")
        try:
            source = self.master_key_path.read_bytes().decode("utf-8")
        except UnicodeDecodeError:
            raise DomainError("The provider configuration is invalid") from None
        except OSError as exc:
            raise DomainError(safe_exception_message(exc)) from None
        if master_key_from_document(source) != self._master_key:
            raise DomainError("The provider configuration changed on disk; reload and try again")
        updated = master_key_in_document(source, self._master_key_draft)
        # The rewrite is verified by reading it back: the document has to parse
        # and state this key, or the proxy would be handed a document whose
        # clients cannot authenticate.  The provider schema is deliberately not
        # re-validated here -- this is a one-line text edit, and refusing it
        # would blame the user's key for a section they never touched.
        try:
            parsed = yaml.safe_load(updated)
        except yaml.YAMLError:
            raise DomainError("The provider configuration is invalid") from None
        settings = parsed.get("general_settings") if isinstance(parsed, Mapping) else None
        if not isinstance(settings, Mapping) or settings.get("master_key") != self._master_key_draft:
            raise DomainError("The provider configuration is invalid")
        try:
            atomic_write_text(self.master_key_path, updated)
        except PersistenceError as exc:
            raise DomainError(safe_exception_message(exc)) from None

    def _write_host_master_key(self, path: Path) -> None:
        """Replace the key file this host says its own proxy accepts.

        The file is the host's, not this document's: a staged key that only
        reached ``config.yaml`` would leave every client refused by a proxy
        still started with the mounted value.  The value is written with the
        file's own private mode and read back before it counts, exactly like the
        document branch above.
        """

        if not master_key_is_valid(self._master_key_draft):
            raise DomainError("The API key contains unsupported characters")
        # The same first-line reading every reader of this file uses
        # (``host_profile.stated_key``): a trailing newline is what a text file
        # carries, and nothing else in the file is a key.
        try:
            current = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise DomainError(safe_exception_message(exc)) from None
        current_line = current.strip().splitlines()[0].strip() if current.strip() else ""
        if current_line != self._master_key:
            raise DomainError("The gateway API key changed on disk; reload and try again")
        try:
            atomic_write_text(path, f"{self._master_key_draft}\n", mode=0o600)
        except PersistenceError as exc:
            raise DomainError(safe_exception_message(exc)) from None
        try:
            written = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise DomainError(safe_exception_message(exc)) from None
        written_line = written.strip().splitlines()[0].strip() if written.strip() else ""
        if written_line != self._master_key_draft:
            raise DomainError("The gateway API key could not be written")

    def external_disk_state(self) -> dict[str, bool]:
        """Compare both sources with the bytes this draft was read from.

        The proxy key lives in the provider document -- or, on a host that
        states its own, in that host's key file -- and an edit made there in an
        editor is as much a change this pane must report as an edit to the
        settings file: the pane states the key, so it has to notice when the
        key it states is no longer the one on disk.
        """

        current = _file_bytes(self.settings_path)
        key_moved = False
        if self._master_key_host_path is not None:
            host_current = _file_bytes(self._master_key_host_path)
            host_text = host_current.decode("utf-8", "replace").strip() if host_current is not None else ""
            host_key = host_text.splitlines()[0].strip() if host_text else ""
            key_moved = host_key != self._master_key
        else:
            key_current = _file_bytes(self.master_key_path)
            if key_current != self._master_key_bytes:
                # A document that existed when this draft loaded and is gone now
                # no longer states the key this pane shows.
                key_moved = key_current is None or master_key_from_document(key_current.decode("utf-8", "replace")) != self._master_key
        return {
            "changed": current != self._baseline_bytes or key_moved,
            "exists": current is not None,
        }

    def external_disk_identity(self) -> str:
        """Return a bounded opaque identity for Core's conflict tracker."""

        digest = hashlib.sha256()
        digest.update(b"present|" + (_file_bytes(self.settings_path) or b"missing") + b"|")
        # The key this pane states, not the whole document: the provider editor
        # writes other lines of that file, and those are not this field's change.
        digest.update(b"master|" + self._master_key.encode("utf-8") + b"|")
        return digest.hexdigest()

    def rebase_external_disk(self) -> dict[str, Any]:
        """Accept current disk bytes as Apply's baseline without losing the draft."""

        self._baseline_bytes = _file_bytes(self.settings_path)
        self._master_key_bytes = (
            _file_bytes(self._master_key_host_path)
            if self._master_key_host_path is not None
            else _file_bytes(self.master_key_path)
        )
        self.revision += 1
        return self.snapshot()

    def reload(self) -> dict[str, Any]:
        specs, values, baseline = self._load()
        self.specs = specs
        self._raw_values = copy.deepcopy(values)
        self._draft_values = copy.deepcopy(values)
        self._baseline_bytes = baseline
        self._master_key_draft = self._master_key
        self.revision += 1
        return self.snapshot()

    def export(self, *, include_sensitive: bool = False) -> dict[str, Any]:
        if include_sensitive:
            return {"domain": self.name, "values": copy.deepcopy(self._draft_values)}
        return self.snapshot()

    def import_package(self, payload: object) -> None:
        data = _mapping(payload, "runtime package")
        self._set_values(data.get("values", data))
        self.revision += 1

    def probe(self, _payload: Mapping[str, Any] | None = None) -> dict[str, Any]:
        validation = self.validate()
        return {"ok": bool(validation["valid"]), "protocols": [], "detail": "Runtime validation completed" if validation["valid"] else "Runtime validation failed"}

__all__ = ["RuntimeSettingsDomain"]
