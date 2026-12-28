"""Reading and replacing a project's board readers for its owner, from the Lead's session.

``board_readers`` names the projects whose Lead may read this project's board and file on
it. It is an owner-only setting: the tool layer refuses unless the call is the Lead's own,
in a turn the owner opened. Each write carries the revision the Lead read, checked again
under the project lock, so two edits never overwrite each other.
"""

from __future__ import annotations

import hashlib
import json
import logging
from typing import TYPE_CHECKING, Any

from sqlalchemy.orm import Session

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.access import FactoryCaller, not_found
from omnigent.factory.project_settings import (
    MAX_BOARD_READERS,
    factory_enabled,
    factory_settings,
    validate_board_readers,
)
from omnigent.server.auth import LEVEL_READ

if TYPE_CHECKING:
    from omnigent.entities import Project
    from omnigent.factory.runtime import FactoryRuntime

BOARD_READERS_SETTING = "board_readers"

_logger = logging.getLogger(__name__)


def stored_board_readers(project: Project) -> list[str]:
    """The project's board readers as stored, in their saved order."""
    readers = factory_settings(project.config).get(BOARD_READERS_SETTING)
    return (
        [entry for entry in readers if isinstance(entry, str)] if isinstance(readers, list) else []
    )


def board_readers_revision(readers: list[str]) -> str:
    """A short fingerprint of *readers*, in order, for the next write's ``base_revision``."""
    return hashlib.sha256(json.dumps(readers, separators=(",", ":")).encode()).hexdigest()[:16]


def _require_owner(caller: FactoryCaller, project: Project) -> str:
    owner = project.user_id
    if owner is None or caller.user_id != owner or not caller.is_owner:
        raise OmnigentError(
            "Only the project's owner can have its board readers read or changed",
            code=ErrorCode.FORBIDDEN,
        )
    return owner


def _described(factory: FactoryRuntime, owner: str, readers: list[str]) -> list[dict[str, Any]]:
    """Each reader with its name and whether it's a Factory project, when the owner can read
    it; a project they can't read shows only its id, so nothing about it leaks. Best effort:
    a failed lookup shows ids alone rather than failing a write that already committed."""
    try:
        found = factory.projects(readers) if readers else {}
        visible_ids = {
            reader_id
            for reader_id, reader in found.items()
            if (factory.project_level(reader, owner) or 0) >= LEVEL_READ
        }
    except Exception:
        _logger.warning("Board reader names couldn't be read", exc_info=True)
        found, visible_ids = {}, set()
    described = []
    for reader_id in readers:
        reader = found.get(reader_id)
        visible = reader is not None and reader_id in visible_ids
        described.append(
            {
                "project_id": reader_id,
                "name": reader.name if visible and reader is not None else None,
                "factory_project": (
                    factory_enabled(reader.config) if visible and reader is not None else None
                ),
            }
        )
    return described


def read_board_readers(
    factory: FactoryRuntime, caller: FactoryCaller, project: Project
) -> dict[str, Any]:
    """The projects whose Lead may read *project*'s board, and the list's revision."""
    owner = _require_owner(caller, project)
    readers = stored_board_readers(project)
    return {
        "object": "project.board_readers",
        "project_id": project.id,
        "readers": _described(factory, owner, readers),
        "revision": board_readers_revision(readers),
        "max_readers": MAX_BOARD_READERS,
    }


def set_board_readers(
    factory: FactoryRuntime,
    caller: FactoryCaller,
    project: Project,
    readers: list[str],
    base_revision: str,
) -> dict[str, Any]:
    """Replace *project*'s board readers with *readers*, for its owner.

    :raises OmnigentError: ``FORBIDDEN`` unless the call acts for the owner;
        ``CONFLICT`` when the list no longer matches *base_revision* under the lock;
        ``INVALID_INPUT`` for a list the Settings route would refuse too.
    """
    owner = _require_owner(caller, project)
    checked = validate_board_readers(readers, project.id)
    previous: list[str] = []

    def authorize(locked: Project, session: Session) -> None:
        nonlocal previous
        del session
        if locked.user_id != owner:
            raise not_found()
        previous = stored_board_readers(locked)
        if board_readers_revision(previous) != base_revision:
            raise OmnigentError(
                "The board readers changed since you read them. Read them again with "
                "board_readers_get, then retry with its revision.",
                code=ErrorCode.CONFLICT,
                details={"revision": board_readers_revision(previous)},
            )

    updated = factory.settings.update(
        project.id,
        actor_user_id=owner,
        actor_level=caller.level,
        changes={BOARD_READERS_SETTING: checked},
        authorize=authorize,
    )
    if updated is None:
        raise not_found()
    kept, had = set(checked), set(previous)
    return {
        "object": "project.board_readers",
        "project_id": project.id,
        "readers": _described(factory, owner, checked),
        "added": [reader for reader in checked if reader not in had],
        "removed": [reader for reader in previous if reader not in kept],
        "previous_revision": board_readers_revision(previous),
        "revision": board_readers_revision(checked),
        "max_readers": MAX_BOARD_READERS,
    }
