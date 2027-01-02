"""Gate Factory routes by the project owner's flag, opt-in and the caller's grant.

A globally disabled Factory runs no query. Otherwise the project row identifies the
owner before any Factory data is read. Shared visitors do not need their own opt-in.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from fastapi import Request
from sqlalchemy.orm import Session

from omnigent.entities import Conversation, Project
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.runtime import FactoryRuntime
from omnigent.factory.team import FactoryTeam, project_team
from omnigent.factory.ticket_store import EventActor
from omnigent.planes.roles import is_lead_identity
from omnigent.server.auth import (
    LEVEL_EDIT,
    LEVEL_MANAGE,
    LEVEL_READ,
    RESERVED_USER_LOCAL,
    AuthProvider,
    level_rank,
    level_satisfies,
)
from omnigent.server.routes._agent_origin import require_agent_origin
from omnigent.server.routes._auth_helpers import require_user
from omnigent.server.routes.scheduled_task_permissions import request_from_agent
from omnigent.session_level_cap import FORWARDED_INPUT_CAP_LABEL, TURN_LEVEL_CAP_LABEL
from omnigent.stores import ConversationStore, PermissionStore
from omnigent.stores.conversation_store import (
    SIDE_CHAT_LABEL_KEY,
    SIDE_CHAT_SOURCE_LABEL_KEY,
    BoundedSessionOwner,
)

#: How each level is shown to people.
LEVEL_NAMES = {
    LEVEL_READ: "Viewer",
    LEVEL_EDIT: "Editor",
    LEVEL_MANAGE: "Manager",
}


def author_kind(source_session_id: str | None, source_identity_id: str | None) -> str:
    """Who acts, for usage logs: a person, the Lead, another role, or an agent without a role."""
    if source_session_id is None:
        return "person"
    if not source_identity_id:
        return "agent"
    return "lead" if is_lead_identity(source_identity_id) else "role"


@dataclass(frozen=True)
class FactoryAuthority:
    """The credential principal whose project grants authorize an agent's work."""

    user_id: str | None


def has_creator_controls(is_owner: bool, level: int, team: FactoryTeam | None) -> bool:
    """Owner on any project, or Manager and above on a verified team's project."""
    return is_owner or (team is not None and level >= LEVEL_MANAGE)


def manager_in_person(caller: FactoryCaller) -> bool:
    """Whether *caller* is a person, not an agent or a capped session, with Manager access,
    which the owner holds too."""
    return (
        caller.source_session_id is None
        and caller.level_cap is None
        and caller.level >= LEVEL_MANAGE
    )


#: A team a request hasn't read, unlike None, a personal project's.
TEAM_UNREAD: Any = object()


def creator_controls(runtime: FactoryRuntime, caller: FactoryCaller, *, needed: bool) -> bool:
    """Whether *caller* has the creator's controls in person: never an agent or a capped
    session; the owner, or a Manager on a verified team's project. Only that Manager reads the
    team, and only when the request *needed* the answer. Call it before any transaction or
    lock: an unreadable team is a 503, never a no."""
    return creator_controls_and_team(runtime, caller, needed=needed)[0]


def creator_controls_and_team(
    runtime: FactoryRuntime, caller: FactoryCaller, *, needed: bool
) -> tuple[bool, FactoryTeam | None]:
    """:func:`creator_controls`, with the team it read for reuse, or :data:`TEAM_UNREAD`."""
    if not manager_in_person(caller):
        return False, TEAM_UNREAD
    if caller.is_owner or not needed:
        return caller.is_owner, TEAM_UNREAD
    team = project_team(runtime, caller.project)
    return caller.has_creator_controls(team), team


@dataclass(frozen=True)
class FactoryCaller:
    """Who is calling a Factory route, on which project, at what level.

    :param user_id: The person calling, or the agent turn's audit asker; possibly ``None``.
    :param project: The project, read whoever owns it.
    :param level: The caller's level on it, READ, EDIT or MANAGE; MANAGE for its owner,
        which a Manager holds too, so :attr:`is_owner` never reads it.
    :param source_session_id: The verified agent session the request came from, or
        ``None`` for a person.
    :param level_cap: The level cap of the session the call comes from, which *level*
        already honors, or ``None``. A capped session works for someone else, so it
        never counts as the owner.
    :param source_identity_id: The role the source session is labeled with, for usage
        logs only; never an authorization signal.
    """

    user_id: str | None
    project: Project
    level: int
    source_session_id: str | None = None
    level_cap: int | None = None
    authority: FactoryAuthority | None = None
    source_identity_id: str | None = None

    @property
    def principal_id(self) -> str | None:
        """The credential principal, separate from the turn's audit attribution."""
        return self.authority.user_id if self.authority is not None else self.user_id

    @property
    def is_owner(self) -> bool:
        """Whether the caller owns the project, by ``projects.user_id``, never a level,
        from a session without a level cap."""
        return self.level_cap is None and self.project.user_id == self.principal_id

    def has_creator_controls(self, team: FactoryTeam | None) -> bool:
        """Whether the caller has the creator's controls; *team* is the project's verified team.
        A capped session works for someone else, so it never has them, even as a Manager."""
        return self.level_cap is None and has_creator_controls(self.is_owner, self.level, team)

    @property
    def author_kind(self) -> str:
        """Who acts, as usage logs name it; see :func:`author_kind`."""
        return author_kind(self.source_session_id, self.source_identity_id)

    @property
    def actor(self) -> EventActor:
        """The caller and private cap provenance recorded on the activity it causes."""
        return EventActor(
            user_id=self.user_id, session_id=self.source_session_id, level_cap=self.level_cap
        )


def agent_caller(
    factory: FactoryRuntime,
    project: Project,
    source_session_id: str,
    user_id: str | None,
    level_cap: int | None = None,
    *,
    session: Session | None = None,
    require_current_role: bool = False,
    conversation: Conversation | None = None,
    credential_owner: str | None = None,
) -> FactoryCaller:
    """Resolve the verified session's own project authority, retaining the audit asker.

    Role-specific operations also check the current identity binding. The session's
    credential owner supplies project grants; its turn author never supplies authority.
    A supplied credential owner must already be verified for this source session.
    """
    store = factory.conversation_store
    if conversation is not None and conversation.id != source_session_id:
        raise not_found()
    source = conversation or (
        factory.session_conversation(source_session_id) if store is not None else None
    )
    if source is None or source.archived:
        raise not_found()
    from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY

    identity_id = source.labels.get(PROJECT_IDENTITY_LABEL_KEY)
    if require_current_role and source.project_id is None and source.parent_conversation_id:
        # An unfiled execution child works on its parents' board without their roles.
        raise OmnigentError(
            "Only the role's own session can do this, not a session it started",
            code=ErrorCode.FORBIDDEN,
        )
    if identity_id and require_current_role:
        # The role is bound in the session's own project, which an edit of another board
        # isn't; that board's grants still come from *project* below.
        home = project
        if source.project_id is not None and source.project_id != project.id:
            home = factory.project(source.project_id, refresh_gate=False)
        identity = factory.identities.get_identity(home.id, identity_id) if home else None
        live = (
            factory.read_live_identity_session(home, identity, conversation=source)
            if home is not None and identity
            else None
        )
        if live is None or live.id != source.id:
            raise OmnigentError(
                "The source role binding is no longer current", code=ErrorCode.FORBIDDEN
            )
    principal = credential_owner or factory.owner_of_session(source)
    if principal is None:
        if factory.project_session(project, source_session_id) is None:
            raise not_found()
        principal = project.user_id
    level = factory.project_level(project, principal, session=session)
    if level is None:
        raise not_found()
    if level_cap is not None:
        level = min(level, level_cap)
    return FactoryCaller(
        user_id,
        project,
        level,
        source_session_id,
        level_cap,
        FactoryAuthority(principal),
        source_identity_id=identity_id,
    )


#: The most execution parents followed to find the project a child works in.
MAX_INHERITED_LINEAGE = 32


class LineageRows(dict[str, Conversation | None]):
    """Rows an access check reads, kept only as far as a child's board walk can use them.

    The access check follows every ancestor, so a plain dict would hold the whole chain.
    Rows past *limit* aren't kept; the walk reads those itself.
    """

    def __init__(self, limit: int = MAX_INHERITED_LINEAGE + 1) -> None:
        super().__init__()
        self._limit = limit

    def __setitem__(self, key: str, value: Conversation | None) -> None:
        if key in self or len(self) < self._limit:
            super().__setitem__(key, value)


#: The only labels the walk reads from each parent.
_INHERITED_LABELS = (
    TURN_LEVEL_CAP_LABEL,
    FORWARDED_INPUT_CAP_LABEL,
    SIDE_CHAT_LABEL_KEY,
    SIDE_CHAT_SOURCE_LABEL_KEY,
)


@dataclass(frozen=True)
class InheritedBoard:
    """The project an unfiled execution child works in through its parents.

    :param project: The nearest ancestor's active project.
    :param level_cap: The lowest level cap any ancestor carries, or ``None``.
    :param owner: The session family's owner, who is the credential owner.
    :param root_owner: The root's bounded owner read, for callers that need it again.
    """

    project: Project
    level_cap: int | None
    owner: str
    root_owner: BoundedSessionOwner | None = None


def is_side_chat(conversation: Conversation) -> bool:
    """Whether *conversation* is a side chat rather than an execution child."""
    labels = conversation.labels or {}
    return bool(
        conversation.side_chat_parent_id
        or labels.get(SIDE_CHAT_SOURCE_LABEL_KEY)
        or labels.get(SIDE_CHAT_LABEL_KEY) == "1"
    )


def inherited_board(
    factory: FactoryRuntime,
    child: Conversation,
    credential_owner: str | None,
    *,
    ancestry: Mapping[str, Conversation | None] | None = None,
    owner_is_root: bool = False,
) -> InheritedBoard:
    """Resolve the board an unfiled execution child reaches through its parents.

    Execution children are deliberately left unfiled so they follow their parent's
    filing. They get only ordinary board work, never more than any ancestor could do:
    every hop must be a live execution parent in the same session family, under the
    same credential owner, with a readable cap, up to a root filed in an active project
    that every filed parent shares; and the family must not be shared for editing with
    anyone else.
    Side chats are never execution children, so neither a side chat nor anything
    started under one inherits. A child never inherits its parents' role bindings; see
    :func:`agent_caller`.

    The root's project and its live Factory gate come first; only then are the other
    parents read, with just their cap and side-chat labels, and the family's owner and
    grants read once.

    :param ancestry: Full rows this request already read, reused instead of reading
        a parent again. Rows read with a label projection must not be passed.
    :param owner_is_root: The caller hasn't resolved an owner: the family's owner
        becomes the credential owner instead of being compared with
        *credential_owner*.
    :raises OmnigentError: ``NOT_FOUND`` when the root isn't filed in an active project
        or the lineage can't be followed to it; ``FORBIDDEN`` for an unreadable cap,
        a changed credential owner or an edit-shared family.
    """
    from omnigent.server.factory_turn_cap import effective_level_cap

    if child.project_id is not None or child.parent_conversation_id is None or is_side_chat(child):
        raise not_found()
    store = factory.conversation_store
    if store is None or (credential_owner is None and not owner_is_root):
        raise not_found()
    # With Factory off everywhere, no parent row is worth reading.
    if not factory.may_be_enabled():
        raise not_found()
    rows = ancestry or {}

    def read(session_id: str) -> Conversation | None:
        return rows.get(session_id) or factory.session_conversation(
            session_id, label_keys=_INHERITED_LABELS
        )

    # Relays between sessions carry a sender's cap by comparing root projects, so a child
    # works only on its root's board. Its live gate is checked before any other parent read.
    root_id = child.root_conversation_id
    root = read(root_id)
    if root is None or root.project_id is None or root.root_conversation_id != root_id:
        raise not_found()
    project = factory.session_events_project(root.project_id)
    if project is None:
        raise not_found()
    # Every hop up to the root is checked, so a filed parent never hides a higher cap.
    caps: list[int] = []
    current = child
    for _ in range(MAX_INHERITED_LINEAGE):
        parent_id = current.parent_conversation_id
        if parent_id is None:
            raise not_found()
        parent = root if parent_id == root_id else read(parent_id)
        if (
            parent is None
            or parent.archived
            or parent.root_conversation_id != root_id
            or is_side_chat(parent)
            or parent.project_id not in (None, root.project_id)
        ):
            raise not_found()
        try:
            cap = effective_level_cap(parent.labels, forwarded=True)
        except OmnigentError as exc:
            raise OmnigentError(
                f"A parent session's level cap can't be read. {exc.message}",
                code=ErrorCode.FORBIDDEN,
            ) from exc
        if cap is not None:
            caps.append(cap)
        if parent.id == root_id:
            break
        current = parent
    else:
        raise not_found()
    # Every parent shares the child's root, so the root's owner and grants cover them all.
    bounded = store.get_session_owner_bounded(child.root_conversation_id, include_grants=True)
    owner = bounded.user_id
    if not bounded.complete or owner is None or (not owner_is_root and owner != credential_owner):
        raise OmnigentError(
            "The session owner cannot be resolved for this session's parents",
            code=ErrorCode.FORBIDDEN,
        )
    if any(
        grant.user_id != owner and level_satisfies(grant.level, LEVEL_EDIT)
        for grant in bounded.grants or ()
    ):
        raise OmnigentError(
            "A session shared for editing can't work on its parents' project",
            code=ErrorCode.FORBIDDEN,
        )
    return InheritedBoard(project, lowest_level(*caps), owner, bounded)


def lowest_level(*levels: int | None) -> int | None:
    """The least privileged of *levels*, ignoring ``None``; ``None`` when all are."""
    present = [level for level in levels if level is not None]
    return min(present, key=level_rank) if present else None


@dataclass(frozen=True)
class FactoryAccess:
    """What a Factory router needs to authenticate callers."""

    auth_provider: AuthProvider | None
    conversation_store: ConversationStore
    permission_store: PermissionStore | None
    announce_projects_changed: Callable[[str | None], None] | None = None


def _source_level_cap(request: Request, source_session_id: str) -> int | None:
    """Read the verified source session's own cap, without following ancestors.

    Independently authenticated owner requests and intentionally uncapped delegation
    to other sessions are outside this boundary.

    :raises OmnigentError: ``FORBIDDEN`` for a cap that can't be read.
    """
    from omnigent.server.factory_turn_cap import effective_level_cap

    origin = getattr(request.state, "verified_agent_origin", None)
    source = None if origin is None else origin.source
    if source is None or source.id != source_session_id:
        raise OmnigentError("A verified source session is required", code=ErrorCode.FORBIDDEN)
    try:
        return effective_level_cap(
            source.labels, forwarded=getattr(request.state, "factory_forwarded_cap_enabled", False)
        )
    except OmnigentError as exc:
        raise OmnigentError(
            "This session's level cap can't be read, so it can't work on the project. "
            f"{exc.message}",
            code=ErrorCode.FORBIDDEN,
        ) from exc


def not_found() -> OmnigentError:
    return OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)


def available_factory(request: Request) -> FactoryRuntime:
    """The server's Factory unless globally disabled. Runs no query."""
    factory: FactoryRuntime | None = getattr(request.app.state, "factory", None)
    if factory is None or not factory.may_be_enabled():
        raise not_found()
    return factory


def factory_for(request: Request, user_id: str | None) -> FactoryRuntime:
    """The server's Factory when it's on for the project owner *user_id*. Runs no query.

    :raises OmnigentError: ``NOT_FOUND`` otherwise.
    """
    factory: FactoryRuntime | None = getattr(request.app.state, "factory", None)
    if factory is None or not factory.enabled_for(user_id):
        raise not_found()
    return factory


async def require_project(
    request: Request,
    project_id: str,
    access: FactoryAccess,
    *,
    min_level: int = LEVEL_READ,
    human_only: bool = False,
    owner_only: bool = False,
    active: bool = True,
    cleanup: bool = False,
) -> FactoryCaller:
    """Pass the Factory gate for *project_id*, or raise.

    An agent's request acts at most at its source session's level cap, so a capped
    session does no more through these routes than through its tools.

    :param min_level: The least level the route needs.
    :param human_only: Refuse requests a runner makes for an agent.
    :param owner_only: Only the project's owner, by ``projects.user_id``, may call; a
        Manager can't.
    :param active: Require the project to have turned Factory on; only the opt-in
        itself is reachable without it.
    :param cleanup: Allow human Manager cleanup even when feature flags are disabled.
    :raises OmnigentError: ``NOT_FOUND`` while Factory is off for the project owner or the
        project, or without access; ``FORBIDDEN`` for a caller who can see the
        project but lacks the level, or an agent on a route for people, or a source
        session whose cap can't be read.
    """
    if cleanup:
        min_level = max(min_level, LEVEL_MANAGE)
        human_only = True
    user_id = require_user(request, access.auth_provider)
    factory = (
        getattr(request.app.state, "factory", None) if cleanup else available_factory(request)
    )
    if factory is None:
        raise not_found()

    def resolve() -> FactoryCaller:
        caller = project_access(
            factory,
            project_id,
            user_id,
            min_level=min_level,
            owner_only=owner_only,
            active=active,
            cleanup=cleanup,
        )
        from_agent = request_from_agent(request)
        if human_only and from_agent:
            raise OmnigentError(
                "Only a person can do this, not an agent", code=ErrorCode.FORBIDDEN
            )
        from omnigent.server.factory_turn_cap import enabled
        from omnigent.session_level_cap import FORWARDED_INPUT_CAP_LABEL

        request.state.factory_forwarded_cap_enabled = enabled(request.app, user_id)
        # An agent's request must name the session it came from, bound to its runner.
        source = (
            require_agent_origin(
                request,
                action="Factory requests from an agent",
                owner=user_id or "",
                auth_provider=access.auth_provider,
                conversation_store=access.conversation_store,
                permission_store=access.permission_store,
                required=True,
                # The side-chat source lets the home-project walk below reuse this row.
                extra_label_keys=(SIDE_CHAT_SOURCE_LABEL_KEY, FORWARDED_INPUT_CAP_LABEL)
                if request.state.factory_forwarded_cap_enabled
                else (SIDE_CHAT_SOURCE_LABEL_KEY,),
            )
            if from_agent
            else None
        )
        level = caller.level
        level_cap = None if source is None else _source_level_cap(request, source)
        if level_cap is not None:
            from omnigent.server.factory_turn_cap import REMEDY

            origin = getattr(request.state, "verified_agent_origin", None)
            forwarded = bool(
                request.state.factory_forwarded_cap_enabled
                and origin is not None
                and origin.source is not None
                and origin.source.labels.get(FORWARDED_INPUT_CAP_LABEL)
            )
            reason = f". {REMEDY}" if forwarded else ""
            # Routes and tools intersect the source session's authority with its input cap.
            if owner_only:
                raise OmnigentError(
                    f"Only the project owner can do this{reason}", code=ErrorCode.FORBIDDEN
                )
            level = min(level, level_cap)
            if level < min_level:
                raise OmnigentError(
                    f"This needs {LEVEL_NAMES[min_level]} access to the project{reason}",
                    code=ErrorCode.FORBIDDEN,
                )
        if source is not None:
            # An agent filed in another project needs that project's board-reader link.
            origin = getattr(request.state, "verified_agent_origin", None)
            home = origin.source if origin else None
            home_project_id = home.project_id if home else None
            if home is not None and home_project_id is None:
                # A child filed only through its parent counts as in that parent's project.
                resolved, home_project_id = request.app.state.agent_session_scope.filed_project(
                    home.id, loaded=home
                )
                if not resolved:
                    raise not_found()
            if home_project_id is not None and home_project_id != caller.project.id:
                from omnigent.factory import board_reads

                home = factory.project(home_project_id, refresh_gate=False)
                if home is None:
                    raise not_found()
                board_reads.require_reader(home, caller.project)
            resolved = agent_caller(
                factory,
                caller.project,
                source,
                user_id,
                level_cap,
                credential_owner=user_id
                if access.auth_provider is not None and user_id != RESERVED_USER_LOCAL
                else None,
            )
            if resolved.level < min_level:
                raise OmnigentError(
                    f"This needs {LEVEL_NAMES[min_level]} access to the project",
                    code=ErrorCode.FORBIDDEN,
                )
            return resolved
        return FactoryCaller(user_id, caller.project, level)

    return await asyncio.to_thread(resolve)


def gated_project(
    factory: FactoryRuntime,
    project_id: str,
    *,
    active: bool = True,
    cleanup: bool = False,
    project: Project | None = None,
) -> tuple[Project, bool]:
    """The project and whether it is active, once its user-independent gates pass.

    This is the part of :func:`project_access` every caller of one project shares (the
    project read, its owner's flag and its Lead witness), so several users' access can
    be checked against one read. Raises not found where :func:`project_access` would.
    """
    if not cleanup and not factory.may_be_enabled():
        raise not_found()
    if project is None:
        project = factory.project(project_id, refresh_gate=False)
    elif project.id != project_id:
        raise not_found()
    is_active = not cleanup and factory.refresh_project_gate(project_id, project)
    if (
        project is None
        or (not cleanup and not factory.enabled_for(project.user_id))
        or (not cleanup and active and not is_active)
    ):
        raise not_found()
    return project, is_active


def may_read_project(
    factory: FactoryRuntime, project: Project, is_active: bool, user_id: str | None
) -> bool:
    """Whether *user_id* may read *project*, given :func:`gated_project`'s answer."""
    level = factory.project_level(project, user_id, known_active=is_active)
    return level is not None and level >= LEVEL_READ


def project_access(
    factory: FactoryRuntime,
    project_id: str,
    user_id: str | None,
    *,
    min_level: int = LEVEL_READ,
    owner_only: bool = False,
    active: bool = True,
    cleanup: bool = False,
    project: Project | None = None,
) -> FactoryCaller:
    """Resolve project access for HTTP and browser updates, without caching grants."""
    project, is_active = gated_project(
        factory, project_id, active=active, cleanup=cleanup, project=project
    )
    if owner_only:
        level = LEVEL_MANAGE if project.user_id == user_id else None
    else:
        level = (
            factory.project_cleanup_level(project, user_id)
            if cleanup
            else factory.project_level(project, user_id, known_active=active and is_active)
        )
    if level is None:
        raise not_found()
    if level < min_level:
        raise OmnigentError(
            f"This needs {LEVEL_NAMES[min_level]} access to the project",
            code=ErrorCode.FORBIDDEN,
        )
    return FactoryCaller(user_id, project, level)
