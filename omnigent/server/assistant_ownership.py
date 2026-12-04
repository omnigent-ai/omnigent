"""The rule every session access decision applies: Otto's session is its owner's alone.

A session carries the server-only ``omnigent.assistant`` label. For a caller who is not
its owner, access is denied before any source is read: a direct grant, a project, a
public share, a parent's grant, or an admin's bypass. The label rides the row the access
check already loads, so an ordinary session costs no extra query.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from omnigent.server.auth import RESERVED_USER_LOCAL
from omnigent.stores.conversation_store import ASSISTANT_LABEL_KEY
from omnigent.stores.project_store.access import same_user_id


def assistant_label_owner(labels: Mapping[str, str] | None) -> str | None:
    """The owner the session's label names, or ``None`` when it is not Otto's."""
    return (labels or {}).get(ASSISTANT_LABEL_KEY) or None


def is_assistant_non_owner(labels: Mapping[str, str] | None, user_id: str | None) -> bool:
    """Whether *user_id* is refused a session because it is Otto's and they are not its owner.

    Without sign-in the caller is the local owner, so the local owner's Otto stays theirs.
    """
    owner = assistant_label_owner(labels)
    if owner is None:
        return False
    caller = user_id if user_id is not None else RESERVED_USER_LOCAL
    return not same_user_id(caller, owner)


def with_assistant_label(label_keys: tuple[str, ...] | None) -> tuple[str, ...] | None:
    """*label_keys* with the Otto label added, so the same row load reads it."""
    if label_keys is None or ASSISTANT_LABEL_KEY in label_keys:
        return label_keys
    return (*label_keys, ASSISTANT_LABEL_KEY)


def load_conversation_for_access(
    conversation_store: Any, conversation_id: str, label_keys: tuple[str, ...] | None
) -> Any:
    """The session row an access decision reads, carrying the Otto label.

    Without a label list the row already carries every label. With one, the Otto label is
    added to it, so the same query reads both.
    """
    if label_keys is None:
        return conversation_store.get_conversation(conversation_id)
    return conversation_store.get_conversation(
        conversation_id, label_keys=with_assistant_label(label_keys)
    )
