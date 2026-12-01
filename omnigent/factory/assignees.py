"""Ticket assignees that follow a role through a rename.

A ticket's ``assignee`` label names a project identity by id, stored as
``identity:<32 hex>``, or a person by email, stored as given. Writes accept a role's
name, its id or an email. Reads show the role's current name next to its id, so a
renamed role keeps its tickets. A value in neither form, such as a name stored before
this encoding, is shown as stored.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.identity_store import (
    IDENTITY_MAX_COUNT,
    LEAD_IDENTITY_UUID,
    SqlAlchemyProjectIdentityStore,
)
from omnigent.factory.ticket_store import parse_id

ASSIGNEE_LABEL = "assignee"
IDENTITY_PREFIX = "identity:"
#: How an assignee whose role was deleted is shown.
REMOVED_ROLE = "Removed role"
#: Names that mean the Lead; the identity store keeps them for it.
_LEAD_NAMES = frozenset({"lead", "orchestrator"})
_STORED_IDENTITY = re.compile(rf"^{IDENTITY_PREFIX}([0-9a-f]{{32}})$")
#: One ``@``, a local part, and a dotted domain, without whitespace or ``:``.
_EMAIL = re.compile(r"^[^@\s:]+@[^@\s:.]+(?:\.[^@\s:.]+)+$")


def identity_assignee(identity_id: str) -> str:
    """The stored assignee value for the identity *identity_id*."""
    return f"{IDENTITY_PREFIX}{identity_id}"


def assigned_identity(value: object) -> str | None:
    """The identity id a stored assignee *value* names, or ``None`` for a person."""
    match = _STORED_IDENTITY.match(value) if isinstance(value, str) else None
    return match[1] if match else None


def project_roles(identities: SqlAlchemyProjectIdentityStore, project_id: str) -> dict[str, str]:
    """The project's identity names by id, the Lead included, from one bounded read."""
    page = identities.list_identities(project_id, limit=IDENTITY_MAX_COUNT + 1)
    return {identity.id: identity.name for identity in page.items}


def stored_assignee(value: str, roles: Mapping[str, str]) -> str:
    """What to store for an assignee a write names, given the project's *roles*.

    :raises OmnigentError: ``INVALID_INPUT`` unless *value* is one of *roles* by id
        or name (case-insensitive), or an email.
    """
    text = " ".join(value.split())
    identity_id = parse_id(text.removeprefix(IDENTITY_PREFIX))
    if identity_id is not None:
        if identity_id not in roles:
            raise OmnigentError(
                "No role with that id in this project", code=ErrorCode.INVALID_INPUT
            )
        return identity_assignee(identity_id)
    wanted = text.casefold()
    if wanted in _LEAD_NAMES and LEAD_IDENTITY_UUID in roles:
        return identity_assignee(LEAD_IDENTITY_UUID)
    for role_id, name in roles.items():
        if name.casefold() == wanted:
            return identity_assignee(role_id)
    if _EMAIL.match(value.strip()):
        return value.strip()
    raise OmnigentError(
        f"No role named {text!r} in this project; assign a role or a person's email",
        code=ErrorCode.INVALID_INPUT,
    )


def names_a_role(labels: Iterable[Mapping[str, Any]]) -> bool:
    """Whether any of *labels* assigns a role, so showing them needs the project's roles."""
    return any(
        label.get("key") == ASSIGNEE_LABEL and assigned_identity(label.get("value"))
        for label in labels
    )


def shown_labels(
    labels: Iterable[Mapping[str, Any]], roles: Mapping[str, str]
) -> list[dict[str, Any]]:
    """*labels* as people read them: a role assignee shows its current name and id."""
    shown: list[dict[str, Any]] = []
    for label in labels:
        identity_id = (
            assigned_identity(label.get("value")) if label.get("key") == ASSIGNEE_LABEL else None
        )
        if identity_id is None:
            shown.append(dict(label))
        elif identity_id in roles:
            shown.append(
                {"key": ASSIGNEE_LABEL, "value": roles[identity_id], "identity_id": identity_id}
            )
        else:
            shown.append(
                {
                    "key": ASSIGNEE_LABEL,
                    "value": REMOVED_ROLE,
                    "identity_id": identity_id,
                    "removed": True,
                }
            )
    return shown
