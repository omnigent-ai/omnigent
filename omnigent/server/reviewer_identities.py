"""Reviewer personas: which of a project's personas may set or clear ``approved``.

By default only the persona named Reviewer. The owner may list several personas, by
persona ID, in the project's ``reviewer_identities`` setting; then exactly those do.
Only the owner changes it, by hand: members and agents can't. A stored single ID reads
as a list of one. Review routing still goes to the persona named Reviewer.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any, Protocol

from omnigent.errors import ErrorCode, OmnigentError

REVIEWER_IDENTITIES_CONFIG_KEY = "reviewer_identities"
MAX_REVIEWER_IDENTITIES = 10
# A project persona's ID; the built-in Lead's isn't one, so it can never be listed.
_IDENTITY_ID = re.compile(r"^[0-9a-f]{32}$")


class _Persona(Protocol):
    @property
    def id(self) -> str: ...


def listed_reviewer_ids(config: dict[str, Any] | None) -> list[str]:
    """The persona IDs the owner listed, in order; empty when the setting is unset."""
    listed = (config or {}).get(REVIEWER_IDENTITIES_CONFIG_KEY)
    if isinstance(listed, str):
        listed = [listed]
    if not isinstance(listed, list):
        return []
    ids: list[str] = []
    for entry in listed:
        if isinstance(entry, str) and _IDENTITY_ID.match(entry) and entry not in ids:
            ids.append(entry)
    return ids


def approving_persona_ids(
    config: dict[str, Any] | None, personas: Iterable[_Persona], default: set[str]
) -> set[str]:
    """The personas whose sessions may set or clear ``approved``.

    :param personas: The project's current personas; a listed ID that isn't one never counts.
    :param default: The approvers when nothing is listed, i.e. the persona named Reviewer.
    """
    listed = listed_reviewer_ids(config)
    if not listed:
        return default
    return {persona.id for persona in personas if persona.id in listed}


def validate_reviewer_identities(config: dict[str, Any] | None) -> None:
    """Refuse a malformed reviewer list before it's stored.

    :raises OmnigentError: ``INVALID_INPUT`` unless it's one persona ID or a list of at
        most :data:`MAX_REVIEWER_IDENTITIES` distinct persona IDs.
    """
    if not config or REVIEWER_IDENTITIES_CONFIG_KEY not in config:
        return
    listed = config[REVIEWER_IDENTITIES_CONFIG_KEY]
    entries = [listed] if isinstance(listed, str) else listed
    if not isinstance(entries, list) or not all(
        isinstance(entry, str) and _IDENTITY_ID.match(entry) for entry in entries
    ):
        raise OmnigentError(
            f"`{REVIEWER_IDENTITIES_CONFIG_KEY}` must be a list of the project's persona IDs",
            code=ErrorCode.INVALID_INPUT,
        )
    if len(set(entries)) != len(entries):
        raise OmnigentError(
            f"`{REVIEWER_IDENTITIES_CONFIG_KEY}` lists a persona twice",
            code=ErrorCode.INVALID_INPUT,
        )
    if len(entries) > MAX_REVIEWER_IDENTITIES:
        raise OmnigentError(
            f"At most {MAX_REVIEWER_IDENTITIES} personas may approve changes",
            code=ErrorCode.INVALID_INPUT,
        )
