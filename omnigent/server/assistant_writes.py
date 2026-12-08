"""The writes Otto's ask-first tools make, as the owner's own Otto session.

The agent routes verify the caller is the owner's Otto session before any of these run. Each
write here takes only the fields its tool's schema names, and it creates or changes nothing else.
"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from starlette.requests import Request

from omnigent.entities.project import Project
from omnigent.entities.project_routing import LEAD_IDENTITY_ID
from omnigent.entities.project_ticket import CreateTicket, TicketActor, TicketLabel, UpdateTicket
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory import tickets as factory_tickets
from omnigent.factory.access import FactoryCaller, project_access
from omnigent.factory.identity_sessions import start_identity_session
from omnigent.server.assistant_messages import REQUESTED_BY_MAX_CHARS
from omnigent.server.assistant_source import owner_of_project
from omnigent.server.assistant_write_limits import (
    ID_MAX_CHARS,
    LABEL_KEY_MAX_CHARS,
    LABEL_VALUE_MAX_CHARS,
    PROJECT_NAME_MAX_CHARS,
    SESSIONS_ARCHIVE_MAX,
    TICKET_DESCRIPTION_MAX_CHARS,
    TICKET_LABELS_MAX,
    TICKET_TITLE_MAX_CHARS,
)
from omnigent.server.auth import LEVEL_EDIT, LEVEL_MANAGE, LEVEL_OWNER, AuthProvider
from omnigent.server.needs_you import factory_running_ids
from omnigent.server.permissions import check_session_access
from omnigent.server.product_approval import KIND_LABEL
from omnigent.server.project_main_session import create_initial_main_session
from omnigent.server.routes._sessions.helpers import (
    _prune_session_read_state,
    announce_projects_changed,
)
from omnigent.server.routes._sessions.orchestration import _spawn_archive_stop
from omnigent.server.routes.sessions.routes_core import (
    _require_archive_spares_source_runner,
    _require_archive_teardown_replica,
)
from omnigent.server.session_orchestration import (
    require_archive_outside_source_lineage,
    require_named_source_private,
)
from omnigent.server.ticket_review import is_approval_label
from omnigent.stores import ConversationStore, PermissionStore, ProjectStore
from omnigent.stores.conversation_store import pinned_label_key
from omnigent.stores.project_store.access import refuse_viewer
from omnigent.stores.project_ticket_store import ProjectTicketStore
from omnigent.util.uuid import normalize_uuid

# Sign-offs, the needs-human ask, and the ticket kind: a person's or a named role's edits.
# ``risk`` is here too: removing it would let a ticket skip its ``risk-ok`` gate.
PROTECTED_LABEL_KEYS = frozenset(
    {"product-ok", "risk", "risk-ok", "owner-ok", "push-ok", "needs-human", KIND_LABEL}
)


class AssistantProjectCreate(BaseModel):
    """The arguments of ``assistant_project_create``. ``requested_by`` is card text only."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=PROJECT_NAME_MAX_CHARS)
    requested_by: str | None = Field(default=None, max_length=REQUESTED_BY_MAX_CHARS)

    @field_validator("name")
    @classmethod
    def trim_name(cls, value: str) -> str:
        """Trim the name, and refuse one that is only whitespace."""
        trimmed = value.strip()
        if not trimmed:
            raise ValueError("name must not be empty")
        return trimmed


async def create_owned_project(
    request: Request,
    user_id: str | None,
    name: str,
    *,
    project_store: ProjectStore,
    conversation_store: ConversationStore,
    permission_store: PermissionStore | None,
) -> Project:
    """Create a project for *user_id* with its Lead, as ``POST /v1/projects`` does for a person.

    The Lead starts through the same session-create path. If the Lead can't start, the new
    project is removed again, so a failed create leaves nothing behind.

    :raises OmnigentError: ``ALREADY_EXISTS`` when the owner already has a project with this name.
    """
    await asyncio.to_thread(
        require_named_source_private, request, user_id, conversation_store, permission_store
    )
    project = await asyncio.to_thread(
        project_store.create, uuid.uuid4().hex, name, user_id, {}, None, description=None
    )
    try:
        project = await create_initial_main_session(
            request,
            project,
            projects=project_store,
            create_session=getattr(request.app.state, "project_session_create", None),
        )
    except Exception:
        with contextlib.suppress(OmnigentError):
            await asyncio.to_thread(
                project_store.delete, project.id, user_id=user_id, require_no_main=True
            )
        raise
    announce_projects_changed(user_id)
    return project


def project_create_response(project: Project) -> dict[str, Any]:
    """What Otto's project-create call returns: the new project's ids, not its name."""
    return {
        "object": "assistant.project",
        "id": project.id,
        "main_session_id": project.main_session_id,
    }


class AssistantTicketLabel(BaseModel):
    """One label on a ticket Otto files."""

    model_config = ConfigDict(extra="forbid")

    key: str = Field(min_length=1, max_length=LABEL_KEY_MAX_CHARS)
    value: str | None = Field(default=None, max_length=LABEL_VALUE_MAX_CHARS)


class AssistantTicketCreate(BaseModel):
    """The arguments of ``assistant_ticket_create``, filed in one owned project."""

    model_config = ConfigDict(extra="forbid")

    project: str = Field(min_length=1, max_length=ID_MAX_CHARS)
    title: str = Field(min_length=1, max_length=TICKET_TITLE_MAX_CHARS)
    description: str = Field(default="", max_length=TICKET_DESCRIPTION_MAX_CHARS)
    labels: list[AssistantTicketLabel] = Field(default_factory=list, max_length=TICKET_LABELS_MAX)
    requested_by: str | None = Field(default=None, max_length=REQUESTED_BY_MAX_CHARS)

    @field_validator("title")
    @classmethod
    def trim_title(cls, value: str) -> str:
        """Trim the title, and refuse one that is only whitespace."""
        trimmed = value.strip()
        if not trimmed:
            raise ValueError("title must not be empty")
        return trimmed

    @field_validator("labels")
    @classmethod
    def unique_label_keys(cls, labels: list[AssistantTicketLabel]) -> list[AssistantTicketLabel]:
        """Refuse two labels with the same key."""
        if len({label.key for label in labels}) != len(labels):
            raise ValueError("label keys must be unique")
        return labels


def owned_project(
    project_store: ProjectStore,
    reference: str,
    *,
    user_id: str | None,
    owner: str,
    auth_provider: AuthProvider | None,
) -> Project:
    """The project *reference* names, when *owner* owns it. Shared projects are refused.

    :raises OmnigentError: ``NOT_FOUND`` when the person can't see the project, and ``FORBIDDEN``
        when it is shared with them rather than owned, whatever the share level.
    """
    project = project_store.get(normalize_uuid(reference.strip()), user_id=user_id)
    if project is None:
        raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
    if owner_of_project(project, auth_provider) != owner:
        raise OmnigentError(
            "An agent can only change a project its owner owns", code=ErrorCode.FORBIDDEN
        )
    return project


def writable_project(
    project_store: ProjectStore,
    reference: str,
    *,
    user_id: str | None,
    owner: str,
    auth_provider: AuthProvider | None,
    factory: Any,
) -> tuple[Project, int]:
    """The project *reference* names, with the level the person changes its tickets at.

    Otto changes tickets wherever the person could: their own projects, and shared ones above
    read-only, at the level the share gives them.

    :raises OmnigentError: ``NOT_FOUND`` when the person can't see the project, and ``FORBIDDEN``
        when they read it only.
    """
    project = project_store.get(normalize_uuid(reference.strip()), user_id=user_id)
    if project is None:
        raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
    if owner_of_project(project, auth_provider) == owner:
        return project, LEVEL_MANAGE
    if factory is not None and runs_factory(project, factory):
        return project, project_access(factory, project.id, user_id, min_level=LEVEL_EDIT).level
    refuse_viewer(project_store.role_of(project.id, user_id=user_id), "change its tickets")
    return project, LEVEL_EDIT


def refuse_protected_labels(keys: list[str]) -> None:
    """Refuse a label Otto may not set: a sign-off, an approval, the kind, the risk mark or
    the needs-human ask.

    Approval labels (``approved``, ``approved-<repo>``) are the Reviewer's. The person's routes
    check them with the Reviewer, which Otto's routes don't, so Otto can't set them at all.

    :raises OmnigentError: ``FORBIDDEN`` naming the protected keys.
    """
    protected = sorted(
        {key for key in keys if key in PROTECTED_LABEL_KEYS or is_approval_label(key)}
    )
    if protected:
        raise OmnigentError(
            f"Otto can't set {', '.join(f'`{key}`' for key in protected)}; "
            "a person sets sign-offs and answers needs-human asks",
            code=ErrorCode.FORBIDDEN,
        )


def runs_factory(project: Project, factory: Any) -> bool:
    """Whether Factory runs *project*'s board, so its tickets live in Factory's store."""
    return factory is not None and project.id in factory_running_ids(
        {project.id: project}, factory
    )


async def create_owned_ticket(
    request: Request,
    user_id: str | None,
    owner: str,
    source_session_id: str,
    body: AssistantTicketCreate,
    *,
    project_store: ProjectStore,
    ticket_store: ProjectTicketStore,
    auth_provider: AuthProvider | None,
) -> dict[str, Any]:
    """File *body* as a ticket in a project the person can write, on the board it uses.

    A Factory project files through Factory's ticket logic as the owner's Otto session. Any other
    project files on the feature board. Mention delivery, wake-ups and usage metrics that a
    person's create runs are skipped, so filing a ticket messages no one.

    :raises OmnigentError: ``NOT_FOUND``, ``FORBIDDEN`` for a read-only share or a protected
        label, or the board's own refusal.
    """
    factory = getattr(request.app.state, "factory", None)
    project, level = await asyncio.to_thread(
        writable_project,
        project_store,
        body.project,
        user_id=user_id,
        owner=owner,
        auth_provider=auth_provider,
        factory=factory,
    )
    refuse_protected_labels([label.key for label in body.labels])
    labels = [label.model_dump(exclude_none=True) for label in body.labels]
    if factory is not None and runs_factory(project, factory):
        caller = FactoryCaller(
            user_id=user_id,
            project=project,
            level=level,
            source_session_id=source_session_id,
        )
        ticket = await asyncio.to_thread(
            factory_tickets.create_ticket,
            factory,
            caller,
            title=body.title,
            description=body.description,
            labels=labels,
        )
        board = "factory"
    else:
        ticket = await asyncio.to_thread(
            ticket_store.create,
            project.id,
            CreateTicket(
                title=body.title,
                description=body.description,
                labels=[TicketLabel(**label) for label in labels],
            ),
            TicketActor(user_id=user_id, session_id=source_session_id),
        )
        board = "tickets"
    return {
        "object": "assistant.ticket",
        "id": ticket["id"],
        "project_id": project.id,
        "board": board,
    }


class AssistantTicketUpdate(BaseModel):
    """The arguments of ``assistant_ticket_update``: title, description, stage and labels.

    Labels change by add and remove lists, never a whole list, so concurrent edits survive.
    """

    model_config = ConfigDict(extra="forbid")

    project: str = Field(min_length=1, max_length=ID_MAX_CHARS)
    ticket_id: str = Field(min_length=1, max_length=ID_MAX_CHARS)
    title: str | None = Field(default=None, min_length=1, max_length=TICKET_TITLE_MAX_CHARS)
    description: str | None = Field(default=None, max_length=TICKET_DESCRIPTION_MAX_CHARS)
    stage_id: str | None = Field(default=None, min_length=1, max_length=ID_MAX_CHARS)
    add_labels: list[AssistantTicketLabel] | None = Field(
        default=None, max_length=TICKET_LABELS_MAX
    )
    remove_labels: list[str] | None = Field(default=None, max_length=TICKET_LABELS_MAX)
    requested_by: str | None = Field(default=None, max_length=REQUESTED_BY_MAX_CHARS)

    @field_validator("title")
    @classmethod
    def trim_title(cls, value: str | None) -> str | None:
        """Trim the title, and refuse one that is only whitespace."""
        if value is None:
            return None
        trimmed = value.strip()
        if not trimmed:
            raise ValueError("title must not be empty")
        return trimmed

    @field_validator("remove_labels")
    @classmethod
    def bounded_remove_keys(cls, keys: list[str] | None) -> list[str] | None:
        """Each label key to remove is a non-empty key of at most the label key's length."""
        if keys is not None and any(not key or len(key) > LABEL_KEY_MAX_CHARS for key in keys):
            raise ValueError("remove_labels takes label keys")
        return keys

    @model_validator(mode="after")
    def check_changes(self) -> AssistantTicketUpdate:
        """Refuse an update with nothing to change, and a key both added and removed."""
        changed = (
            self.title is not None
            or self.description is not None
            or self.stage_id is not None
            or self.add_labels is not None
            or self.remove_labels is not None
        )
        if not changed:
            raise ValueError("Name at least one field to change")
        added = [label.key for label in self.add_labels or []]
        if len(set(added)) != len(added):
            raise ValueError("add_labels keys must be unique")
        if set(added) & set(self.remove_labels or []):
            raise ValueError("a label key can't be both added and removed")
        return self


async def update_owned_ticket(
    request: Request,
    user_id: str | None,
    owner: str,
    source_session_id: str,
    body: AssistantTicketUpdate,
    *,
    project_store: ProjectStore,
    ticket_store: ProjectTicketStore,
    auth_provider: AuthProvider | None,
) -> dict[str, Any]:
    """Change one ticket in a project the person can write, on the board it uses.

    Sign-off labels and needs-human are refused before any write. Only the fields *body* names
    change. Review-stage activity, wake-ups and mention delivery that a person's edit runs are
    skipped, so the edit messages no one.

    :raises OmnigentError: ``NOT_FOUND``, ``FORBIDDEN`` for a read-only share or a protected
        label, or the board's own refusal.
    """
    factory = getattr(request.app.state, "factory", None)
    project, level = await asyncio.to_thread(
        writable_project,
        project_store,
        body.project,
        user_id=user_id,
        owner=owner,
        auth_provider=auth_provider,
        factory=factory,
    )
    refuse_protected_labels(
        [label.key for label in body.add_labels or []] + list(body.remove_labels or [])
    )
    add_labels = [label.model_dump(exclude_none=True) for label in body.add_labels or []]
    if factory is not None and runs_factory(project, factory):
        caller = FactoryCaller(
            user_id=user_id,
            project=project,
            level=level,
            source_session_id=source_session_id,
        )
        ticket = await asyncio.to_thread(
            factory_tickets.update_ticket,
            factory,
            caller,
            body.ticket_id,
            title=body.title,
            description=body.description,
            stage_id=body.stage_id,
            add_labels=add_labels,
            remove_labels=body.remove_labels or [],
        )
        board = "factory"
    else:
        changes = UpdateTicket(
            title=body.title,
            description=body.description,
            stage_id=body.stage_id,
            add_labels=[TicketLabel(**label) for label in add_labels] or None,
            remove_labels=body.remove_labels,
        )
        ticket = await asyncio.to_thread(
            ticket_store.update,
            project.id,
            body.ticket_id,
            changes,
            TicketActor(user_id=user_id, session_id=source_session_id),
        )
        board = "tickets"
    return {
        "object": "assistant.ticket",
        "id": ticket["id"],
        "project_id": project.id,
        "board": board,
    }


class AssistantRoleSessionOpen(BaseModel):
    """The arguments of ``assistant_role_session_open``: a role in one owned project."""

    model_config = ConfigDict(extra="forbid")

    project: str = Field(min_length=1, max_length=ID_MAX_CHARS)
    identity_id: str = Field(min_length=1, max_length=ID_MAX_CHARS)
    requested_by: str | None = Field(default=None, max_length=REQUESTED_BY_MAX_CHARS)


async def open_owned_role_session(
    request: Request,
    user_id: str | None,
    owner: str,
    source_session_id: str,
    body: AssistantRoleSessionOpen,
    *,
    project_store: ProjectStore,
    auth_provider: AuthProvider | None,
    open_feature_session: Callable[[Request, Project, str], Awaitable[tuple[Any, bool]]] | None,
) -> dict[str, Any]:
    """Resume or start one role's session in the owner's project, as the person's own start does.

    On a Factory project that includes the Lead. On the feature board the Lead starts with the
    project itself, so it is not opened here.

    :raises OmnigentError: ``FORBIDDEN`` for a shared project, ``INVALID_INPUT`` for the
        feature board's Lead, ``NOT_FOUND``, or the board's own refusal.
    """
    project = await asyncio.to_thread(
        owned_project,
        project_store,
        body.project,
        user_id=user_id,
        owner=owner,
        auth_provider=auth_provider,
    )
    factory = getattr(request.app.state, "factory", None)
    if body.identity_id == LEAD_IDENTITY_ID and not (
        factory is not None and runs_factory(project, factory)
    ):
        raise OmnigentError(
            "This project's Lead starts with the project; message its Lead session instead",
            code=ErrorCode.INVALID_INPUT,
        )
    if factory is not None and runs_factory(project, factory):
        caller = FactoryCaller(
            user_id=user_id,
            project=project,
            level=LEVEL_MANAGE,
            source_session_id=source_session_id,
        )
        started = await start_identity_session(request, factory, caller, body.identity_id)
        return {**started, "object": "assistant.role_session", "board": "factory"}
    if open_feature_session is None:
        raise OmnigentError("Sessions are unavailable", code=ErrorCode.RUNNER_UNAVAILABLE)
    identity, created = await open_feature_session(
        request, project, normalize_uuid(body.identity_id)
    )
    return {
        "object": "assistant.role_session",
        "identity_id": identity.id,
        "session_id": identity.active_session_id,
        "created": created,
        "board": "tickets",
    }


class AssistantSessionsArchive(BaseModel):
    """The arguments of ``assistant_sessions_archive``: up to 20 sessions the owner owns."""

    model_config = ConfigDict(extra="forbid")

    session_ids: list[str] = Field(min_length=1, max_length=SESSIONS_ARCHIVE_MAX)
    requested_by: str | None = Field(default=None, max_length=REQUESTED_BY_MAX_CHARS)

    @field_validator("session_ids")
    @classmethod
    def unique_session_ids(cls, session_ids: list[str]) -> list[str]:
        """Refuse an empty, over-long or repeated session id."""
        if any(
            not session_id.strip() or len(session_id) > ID_MAX_CHARS for session_id in session_ids
        ):
            raise ValueError("each session id must be a non-empty id")
        normalized = [normalize_uuid(session_id.strip()) for session_id in session_ids]
        if len(set(normalized)) != len(normalized):
            raise ValueError("session_ids must be unique")
        return session_ids


async def archive_owned_sessions(
    request: Request,
    user_id: str | None,
    source_session_id: str,
    body: AssistantSessionsArchive,
    *,
    conversation_store: ConversationStore,
    permission_store: PermissionStore | None,
) -> dict[str, Any]:
    """Archive the listed sessions, all or none, as the person's archive does for each one.

    Every session is checked first: Otto's own session, and any session the owner doesn't own, is
    refused as not found, and then nothing is archived. Each archive then runs the same lineage,
    runner and replica guards, prunes the session's read state, schedules its runner stop after
    the undo grace, and clears the owner's pin.

    :raises OmnigentError: ``FORBIDDEN`` for Otto's own session, ``NOT_FOUND`` for a session the
        owner doesn't own or that doesn't exist.
    """
    targets = [session_id.strip() for session_id in body.session_ids]
    if normalize_uuid(source_session_id) in {normalize_uuid(item) for item in targets}:
        raise OmnigentError("Otto can't archive its own session", code=ErrorCode.FORBIDDEN)
    await asyncio.to_thread(
        _refuse_unowned_sessions,
        targets,
        user_id=user_id,
        conversation_store=conversation_store,
        permission_store=permission_store,
    )
    for session_id in targets:
        await asyncio.to_thread(
            require_archive_outside_source_lineage, request, session_id, conversation_store
        )
        await _require_archive_spares_source_runner(request, session_id, conversation_store)
        await _require_archive_teardown_replica(request, session_id, conversation_store)
    state = request.app.state
    for session_id in targets:
        await asyncio.to_thread(conversation_store.update_conversation, session_id, archived=True)
        _prune_session_read_state(session_id)
        _spawn_archive_stop(
            normalize_uuid(session_id),
            conversation_store,
            getattr(state, "runner_router", None),
            getattr(state, "host_registry", None),
            delete_worktree=False,
            host_store=getattr(state, "host_store", None),
            sandbox_config=getattr(state, "sandbox_config", None),
            host_session_recoverer=getattr(state, "host_session_recoverer", None),
        )
        await asyncio.to_thread(
            conversation_store.delete_label, session_id, pinned_label_key(user_id)
        )
    return {
        "object": "assistant.sessions_archive",
        "archived": [normalize_uuid(session_id) for session_id in targets],
    }


def _refuse_unowned_sessions(
    session_ids: list[str],
    *,
    user_id: str | None,
    conversation_store: ConversationStore,
    permission_store: PermissionStore | None,
) -> None:
    """Refuse the whole archive when any listed session is missing or not owned by *user_id*."""
    for session_id in session_ids:
        conversation = conversation_store.get_conversation(session_id)
        owned = permission_store is not None and check_session_access(
            user_id, session_id, LEVEL_OWNER, permission_store, conversation_store
        )
        if conversation is None or not owned:
            raise OmnigentError("Session not found", code=ErrorCode.NOT_FOUND)
