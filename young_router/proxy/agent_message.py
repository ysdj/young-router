"""Portable form of Codex's OpenAI-only ``agent_message`` input item.

Codex Multi-Agent V2 hands a sub-agent its task with an input item of type
``agent_message``.  That type is an OpenAI Beta Responses item: third-party
Responses implementations either reject it (some with ``request field input
must be a string``, others with ``unknown input item type``) or silently drop
it, so the child starts with no task at all.  The text is portable; only the
item type and the encrypted envelope are not.

A non-OpenAI route is therefore handed the same text as an ordinary
``message`` with role ``user`` -- the shape Codex's own multi-agent issue
recommends for external providers.  Visible ``input_text`` / ``output_text``
content is kept (``output_text`` becomes ``input_text`` because this is now a
user message), ``input_image`` parts stay images, and plaintext stored in
``encrypted_content`` is restored as text.  Ciphertext minted by OpenAI cannot
be read here and is dropped; the visible envelope still reaches the model.

The conversion belongs to the *provider boundary*, never to the stored client
history: OpenAI's own endpoint keeps the Beta item byte for byte.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

AGENT_MESSAGE_TYPE = "agent_message"
MESSAGE_TYPE = "message"
USER_ROLE = "user"


def encrypted_part_is_plain_text(value: Any) -> bool:
    """Whether ``encrypted_content`` is actually readable task text.

    Codex stores the task in this field as plaintext when the parent model is
    not an OpenAI model.  Fernet ciphertext is ASCII base64 with no whitespace;
    requiring whitespace or a non-ASCII character is the same strict test the
    request hook already uses before restoring one of these parts.
    """

    if not isinstance(value, str) or not value.strip():
        return False
    return any(character.isspace() or ord(character) > 127 for character in value)


def _text_part(text: Any) -> Optional[dict]:
    if not isinstance(text, str) or not text.strip():
        return None
    # Both Responses text spellings become the user-message spelling: the
    # recipient is a person-facing turn here, not a replayed assistant output.
    return {"type": "input_text", "text": text}


def _portable_content(item: dict) -> Tuple[List[Any], int]:
    """Return the message content this item can carry, and dropped ciphertext."""

    content = item.get("content")
    if isinstance(content, str):
        part = _text_part(content)
        return ([part] if part is not None else []), 0
    if not isinstance(content, list):
        return [], 0

    parts: List[Any] = []
    dropped_encrypted = 0
    for part in content:
        if not isinstance(part, dict):
            continue
        part_type = part.get("type")
        if part_type in {"input_text", "output_text"}:
            converted = _text_part(part.get("text"))
            if converted is not None:
                parts.append(converted)
            continue
        if part_type == "input_image":
            parts.append(part.copy())
            continue
        if part_type == "encrypted_content":
            encrypted = part.get("encrypted_content")
            if encrypted_part_is_plain_text(encrypted):
                parts.append({"type": "input_text", "text": encrypted})
            else:
                # OpenAI-minted ciphertext is not readable by an external
                # model.  Carrying it as text would only feed the model an
                # opaque blob; the visible envelope above still survives.
                dropped_encrypted += 1
            continue
        if part_type is None:
            converted = _text_part(part.get("text"))
            if converted is not None:
                parts.append(converted)
    return parts, dropped_encrypted


def agent_message_as_user_message(
    item: dict,
) -> Tuple[Optional[dict], Dict[str, int]]:
    """Convert one ``agent_message`` item into a standard user message.

    Returns ``(message, stats)``.  ``message`` is ``None`` when the item holds
    no visible text and no image; such an item cannot give the recipient a
    task and is dropped rather than sent as an empty turn.
    """

    stats = {
        "converted": 0,
        "dropped_empty": 0,
        "dropped_encrypted_parts": 0,
    }
    parts, dropped_encrypted = _portable_content(item)
    stats["dropped_encrypted_parts"] = dropped_encrypted
    if not parts:
        stats["dropped_empty"] = 1
        return None, stats

    converted: Dict[str, Any] = {
        "type": MESSAGE_TYPE,
        "role": USER_ROLE,
        "content": parts,
    }
    item_id = item.get("id")
    if isinstance(item_id, str) and item_id.strip():
        # The id is the client's identity for this hand-off.  A standard
        # message accepts one, so it is kept instead of inventing a new id.
        converted["id"] = item_id
    stats["converted"] = 1
    return converted, stats


def agent_messages_as_user_messages(
    items: List[Any],
) -> Tuple[List[Any], Dict[str, int], bool]:
    """Convert every ``agent_message`` in a Responses input list.

    The returned list is a new list; the caller decides whether to replace the
    request body in place.  ``changed`` is true when at least one item was
    converted or dropped, even if every converted item was empty.
    """

    updated: List[Any] = []
    stats = {
        "converted": 0,
        "dropped_empty": 0,
        "dropped_encrypted_parts": 0,
    }
    changed = False
    for item in items:
        if not (
            isinstance(item, dict)
            and item.get("type") == AGENT_MESSAGE_TYPE
        ):
            updated.append(item)
            continue
        changed = True
        converted, item_stats = agent_message_as_user_message(item)
        for key, value in item_stats.items():
            stats[key] = stats.get(key, 0) + value
        if converted is not None:
            updated.append(converted)
    if not changed:
        return list(items), stats, False
    return updated, stats, True
