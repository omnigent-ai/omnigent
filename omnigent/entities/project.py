"""Project entity — persisted in the ``projects`` table.

A :class:`Project` is a user-defined, owner-private container that groups
related sessions. It exists independently of its member sessions and can be
empty. Session membership lives on the conversation's metadata row
(``project_id``), not here.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class Project:
    """
    A project persisted in the ``projects`` table.

    :param id: UUID primary key (bare 32-char hex string, no dashes).
    :param name: Human-readable project name, unique per owner.
    :param user_id: User the project belongs to, e.g.
        ``"alice@example.com"``. ``None`` in single-user mode. Ownership is
        stamped on the row (not derived from a permission table) because
        projects are owner-private and carry no ACL of their own.
    :param created_at: Unix epoch seconds at row creation.
    :param updated_at: Unix epoch seconds of the last write, or ``None`` if the
        row has never been updated.
    :param config: Default session settings as an opaque JSON object (host,
        workspace, harness, model, reasoning effort, git base-branch, …), or an
        empty dict when none are stored. The key vocabulary is owned by the
        client; the store persists and returns it whole. These are hints the
        new-chat dialog pre-fills, not enforced requirements.
    :param owner_team: The team that owns the project, as Factory's project reads map it;
        ``None`` for a personal project, and on reads that don't map it.
    :param team_read: Whether this read mapped ``owner_team``, so ``None`` means personal.
    """

    id: str
    name: str
    user_id: str | None
    created_at: int
    updated_at: int | None = None
    config: dict[str, Any] = field(default_factory=dict)
    owner_team: str | None = None
    team_read: bool = field(default=False, compare=False, repr=False)


def is_project_owner(project: Project | None, user_id: str | None) -> bool:
    """Whether *user_id* owns *project*, by ``projects.user_id`` and never a share level.

    A Manager holds the owner's level but isn't the owner. A missing project has no owner.
    """
    return project is not None and project.user_id == user_id
