"""Session, scheduled task and workflow permission entities."""

from __future__ import annotations

import dataclasses


@dataclasses.dataclass
class SessionPermission:
    """A single permission grant on a session.

    :param user_id: The grantee, e.g. ``"alice@example.com"``
        or ``"__public__"`` for public access.
    :param conversation_id: The session this grant applies to,
        e.g. ``"conv_abc123"``.
    :param level: Numeric permission level: ``1`` = read,
        ``2`` = edit, ``3`` = manage, ``4`` = owner, ``5`` = comment.
        Compare levels with ``omnigent.server.auth.level_rank``, never ``>=``.
    """

    user_id: str
    conversation_id: str
    level: int


@dataclasses.dataclass
class ScheduledTaskPermission:
    """A single permission grant on a scheduled task (an automation).

    The task's owner holds no grant; ownership is ``ScheduledTask.user_id``.

    :param user_id: The grantee, a user or group, e.g. ``"alice@example.com"``.
    :param scheduled_task_id: The scheduled task this grant applies to.
    :param level: Numeric permission level: ``1`` = read, ``2`` = edit,
        ``3`` = manage. Comparison is ``>=``.
    """

    user_id: str
    scheduled_task_id: str
    level: int


@dataclasses.dataclass
class WorkflowPermission:
    """A single permission grant on a saved workflow.

    The workflow's owner holds no grant; ownership is ``Workflow.user_id``.

    :param user_id: The grantee, a user or group, e.g. ``"alice@example.com"``.
    :param workflow_id: The workflow this grant applies to.
    :param level: Numeric permission level; workflows grant ``1`` (read) only.
    """

    user_id: str
    workflow_id: str
    level: int


@dataclasses.dataclass(frozen=True)
class SpacePermission:
    """A single permission grant on a space.

    The space's owner holds no grant; ownership is ``Space.owner_id``.

    :param user_id: The grantee, a user or group, e.g. ``"alice@example.com"``.
    :param space_id: The space this grant applies to.
    :param level: Numeric permission level: ``1`` read, ``2`` edit, ``3`` manage.
    """

    user_id: str
    space_id: str
    level: int


@dataclasses.dataclass(frozen=True)
class ResolvedAccess:
    """The raw permission inputs for one ``(user, conversation)`` pair.

    Fetched in a single store round-trip so a caller that needs both the
    access decision *and* the displayed level can derive both without
    re-querying. Pure data — the resolution policy (admin bypass, public
    fallback, sub-agent delegation) lives in
    :mod:`omnigent.server.permissions`, not here.

    :param is_admin: Whether the user has the global admin flag set.
    :param user_grant_level: The user's own grant level on the
        conversation (``1`` = read, ``2`` = edit, ``3`` = manage,
        ``4`` = owner, ``5`` = comment), or ``None`` if they have no
        direct grant.
    :param public_grant_level: The ``"__public__"`` sentinel grant level
        on the conversation (same ``1``–``5`` scale), or ``None`` if the
        session is not public.
    """

    is_admin: bool
    user_grant_level: int | None
    public_grant_level: int | None
