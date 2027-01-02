"""Factory's identity routes: a project's team, its Lead included, its router and
its reviewers.

The rules live in :mod:`omnigent.factory.identities`; each route passes the
Factory gate at the least level its action needs.
"""

# No ``from __future__ import annotations``: FastAPI must see the routes' dependency
# annotations, which are local to the router factory, as real objects.
import asyncio
import logging
from collections.abc import Callable
from typing import Annotated, Any, Self

from fastapi import APIRouter, Depends, Path, Query, Request
from pydantic import BaseModel, ConfigDict, Field, model_validator

from omnigent.db.utils import now_epoch
from omnigent.entities import Conversation
from omnigent.factory import identities
from omnigent.factory.access import FactoryAccess, FactoryCaller, factory_for
from omnigent.factory.access import manager_in_person as is_manager_in_person
from omnigent.factory.identity_sessions import start_identity_session, unbound_sandbox_start
from omnigent.factory.identity_store import (
    IDENTITY_INSTRUCTIONS_MAX_BYTES,
    IDENTITY_PAGE_MAX,
    LEAD_IDENTITY_UUID,
    RETIRE_REASON_MAX_CHARS,
    REVIEWER_IDENTITY_MAX,
    SESSION_OVERRIDE_KEYS,
    identity_key,
)
from omnigent.factory.module import gate
from omnigent.factory.runtime import LIVE_IDENTITY_LABEL_KEYS, _live_for
from omnigent.factory.session_overlay import _PLACEMENT_KEYS, SANDBOX_HOST_CHOICE
from omnigent.factory.ticket_card_status import _agent_state, _readable
from omnigent.server.auth import LEVEL_MANAGE
from omnigent.server.managed_hosts import REQUESTED_HOST_ID_LABEL_KEY
from omnigent.server.project_text_refresh import refresh_after_project_text_edit
from omnigent.server.routes._request_host_check import (
    check_request_host,
    has_request_host_check,
)
from omnigent.server.routes._session_create_validation import server_sandbox_providers
from omnigent.stores.conversation_store import (
    FACTORY_STARTED_BY_LABEL_KEY,
    FACTORY_STOPPED_BY_LABEL_KEY,
    LATEST_ACTIVITY_ERROR_LABEL_KEY,
    PROJECT_IDENTITY_LABEL_KEY,
    STARTUP_LABEL,
    ConversationStore,
)
from omnigent.stores.host_store import Host, HostStore
from omnigent.util.session_lifecycle import (
    CLOSED_LABEL_KEY,
    is_session_closed,
    title_without_closed_marker,
)

#: Default page of ``GET /v1/projects/{project_id}/identities``.
IDENTITY_PAGE = 50
_logger = logging.getLogger(__name__)
_NAME_MAX_CHARS = 200
_ID_MAX_CHARS = 64
_INSTRUCTIONS = (
    "Project-specific instructions: what this identity does in this project. "
    "Guidance for its agent in every project belongs in the agent's own instructions."
)
_OVERRIDES = (
    "Sparse overlay on the project's session defaults, in their key vocabulary; "
    "on update, it replaces editable keys. Omitted owner-only keys are preserved "
    "unless the owner edits in person; null clears one."
)


class IdentityCreate(BaseModel):
    """A new identity."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=_NAME_MAX_CHARS)
    instructions: str = Field(
        default="", max_length=IDENTITY_INSTRUCTIONS_MAX_BYTES, description=_INSTRUCTIONS
    )
    agent_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=_ID_MAX_CHARS,
        description=(
            "Agent definition for this role; null inherits the project agent. "
            "Only the owner, or a Manager of a team's project, in person, may set it."
        ),
    )
    session_overrides: dict[str, Any] | None = Field(
        default=None, max_length=len(SESSION_OVERRIDE_KEYS) + 1, description=_OVERRIDES
    )


class IdentityEdit(BaseModel):
    """Changes to an identity; a field left out is kept."""

    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=_NAME_MAX_CHARS)
    instructions: str | None = Field(
        default=None, max_length=IDENTITY_INSTRUCTIONS_MAX_BYTES, description=_INSTRUCTIONS
    )
    agent_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=_ID_MAX_CHARS,
        description=(
            "Agent definition for this role; null inherits the project agent. "
            "Only the owner, or a Manager of a team's project, in person, may set it."
        ),
    )
    session_overrides: dict[str, Any] | None = Field(
        default=None, max_length=len(SESSION_OVERRIDE_KEYS) + 1, description=_OVERRIDES
    )


class Retirement(BaseModel):
    """Why an identity is retired."""

    model_config = ConfigDict(extra="forbid")

    reason: str = Field(min_length=1, max_length=RETIRE_REASON_MAX_CHARS)


class RouterChoice(BaseModel):
    """The identity that receives routed events, or ``null`` for the default."""

    model_config = ConfigDict(extra="forbid")

    identity_id: str | None = Field(max_length=_ID_MAX_CHARS)


class ReviewerChoice(BaseModel):
    """The identities whose sessions may approve changes. Send either ``identity_id``,
    with one identity or ``null`` for the owner alone, or ``identity_ids``, with a list."""

    model_config = ConfigDict(extra="forbid")

    identity_id: str | None = Field(default=None, max_length=_ID_MAX_CHARS)
    identity_ids: list[Annotated[str, Field(max_length=_ID_MAX_CHARS)]] | None = Field(
        default=None,
        # One more than the limit, so that the settings store explains the limit.
        max_length=REVIEWER_IDENTITY_MAX + 1,
        description=(
            f"Up to {REVIEWER_IDENTITY_MAX} identities, any of which may approve changes. "
            "A ticket that moves into review goes to each of them. An empty list or "
            "null leaves approving to the owner alone."
        ),
    )

    @model_validator(mode="after")
    def _one_choice(self) -> Self:
        if len(self.model_fields_set & {"identity_id", "identity_ids"}) != 1:
            raise ValueError("Send either identity_id or identity_ids")
        return self

    def chosen(self) -> str | list[str] | None:
        """The identity or identities this choice names."""
        return self.identity_ids if "identity_ids" in self.model_fields_set else self.identity_id


IdentityId = Annotated[str, Path(max_length=_ID_MAX_CHARS)]

_ROSTER_SESSION_LABEL_KEYS = (
    *LIVE_IDENTITY_LABEL_KEYS,
    LATEST_ACTIVITY_ERROR_LABEL_KEY,
    REQUESTED_HOST_ID_LABEL_KEY,
    STARTUP_LABEL,
)


def _session_metadata(
    session: Conversation, sandbox_placement: bool, host: Host | None
) -> dict[str, Any]:
    """Describe the session harness and environment from persisted fields."""
    harness = session.harness_override
    if not harness or harness == "auto":
        harness = (session.inference_snapshot or {}).get("harness")
    sandbox_status = None
    is_sandbox = bool(
        (host and host.sandbox_provider) or session.labels.get(REQUESTED_HOST_ID_LABEL_KEY)
    )
    if unbound_sandbox_start(session, sandbox_placement=is_sandbox or sandbox_placement):
        is_sandbox = True
        sandbox_status = "failed" if session.labels.get(STARTUP_LABEL) == "failed" else "starting"
    return {
        "host_id": session.host_id,
        "harness": harness if harness != "auto" else None,
        "sandbox_status": sandbox_status,
        "is_sandbox": is_sandbox,
    }


def _include_active_sessions(
    access: FactoryAccess,
    caller: FactoryCaller,
    conversations: ConversationStore | None,
    rows: list[dict[str, Any]],
    loaded_sessions: dict[str, Conversation | None],
    sandbox_placements: dict[str, bool],
    host_store: HostStore | None,
    loaded_hosts: dict[str, Host],
) -> None:
    """Attach readable, live sessions with bounded bulk session and host reads."""
    active_ids = [
        row["active_session_id"]
        for row in rows
        if row["active_session_id"] and row["active_session_id"] not in loaded_sessions
    ]
    sessions = (
        conversations.get_conversations(active_ids, label_keys=_ROSTER_SESSION_LABEL_KEYS)
        if conversations is not None and active_ids
        else {}
    )
    sessions.update(
        {key: session for key, session in loaded_sessions.items() if session is not None}
    )
    now = now_epoch()
    eligible = []
    for row in rows:
        session = sessions.get(row["active_session_id"])
        if session is None or session.parent_conversation_id is not None:
            continue
        # The API shows the Lead's id as "orchestrator", but its labels hold the stored id.
        identity_id = identity_key(row["id"])
        if identity_id is not None and _live_for(caller.project.id, identity_id, session, now):
            eligible.append(session)
    readable = _readable(access, caller.principal_id, eligible)
    host_ids = {
        session.host_id for session in eligible if session.id in readable and session.host_id
    }
    missing_host_ids = host_ids - loaded_hosts.keys()
    hosts = dict(loaded_hosts)
    if host_store is not None and missing_host_ids:
        hosts.update(host_store.get_hosts(missing_host_ids))
    for row in rows:
        session = sessions.get(row["active_session_id"])
        row["active_session"] = (
            {
                "id": session.id,
                "title": title_without_closed_marker(session.title, conversation_id=session.id),
                "state": _agent_state(session, now),
                "pending_elicitations_count": session.pending_elicitation_count or 0,
                "blocked_on": session.blocked_on,
                "updated_at": session.updated_at,
                **_session_metadata(
                    session,
                    sandbox_placements.get(row["id"], False),
                    hosts.get(session.host_id or ""),
                ),
            }
            if session is not None and session.id in readable
            else None
        )


def create_identity_router(access: FactoryAccess) -> APIRouter:
    router = APIRouter(include_in_schema=False)
    reader = Annotated[FactoryCaller, Depends(gate(access))]
    manager = Annotated[FactoryCaller, Depends(gate(access, min_level=LEVEL_MANAGE))]
    manager_in_person = Annotated[
        FactoryCaller, Depends(gate(access, min_level=LEVEL_MANAGE, human_only=True))
    ]
    identities_path = "/projects/{project_id}/identities"
    identity_path = identities_path + "/{identity_id}"

    async def run(
        request: Request,
        caller: FactoryCaller,
        action: Callable[..., Any],
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        factory = factory_for(request, caller.project.user_id)
        return await asyncio.to_thread(action, factory, caller, *args, **kwargs)

    @router.get(identities_path)
    async def list_identities(
        request: Request,
        caller: reader,
        after: str | None = Query(default=None, max_length=200),
        limit: int = Query(default=IDENTITY_PAGE, ge=1, le=IDENTITY_PAGE_MAX),
        include_sessions: bool = Query(default=False),
    ) -> dict[str, Any]:
        """The project's identities, oldest first, and the one that receives routed events."""
        sandbox_placements: dict[str, bool] = {}
        loaded_hosts: dict[str, Host] = {}
        result = await run(
            request,
            caller,
            identities.list_identities,
            launch_request=request,
            after=after,
            limit=limit,
            sandbox_placements=sandbox_placements if include_sessions else None,
            loaded_hosts=loaded_hosts if include_sessions else None,
        )
        result["lead_session_controls"] = True
        factory = factory_for(request, caller.project.user_id)
        conversations = factory.conversation_store
        loaded_sessions: dict[str, Conversation | None] = {}
        label_keys: tuple[str, ...] = (
            FACTORY_STARTED_BY_LABEL_KEY,
            FACTORY_STOPPED_BY_LABEL_KEY,
            PROJECT_IDENTITY_LABEL_KEY,
            CLOSED_LABEL_KEY,
        )
        if include_sessions:
            label_keys = tuple(dict.fromkeys((*label_keys, *_ROSTER_SESSION_LABEL_KEYS)))
        active_ids = list(
            dict.fromkeys(
                item["active_session_id"] for item in result["data"] if item["active_session_id"]
            )
        )
        if conversations is not None and active_ids:
            sessions = await asyncio.to_thread(
                conversations.get_conversations, active_ids, label_keys=label_keys
            )
            loaded_sessions = {session_id: sessions.get(session_id) for session_id in active_ids}
        for item in result["data"]:
            active_id = item["active_session_id"]
            if active_id and conversations is not None:
                session = loaded_sessions.get(active_id)
                stopped = (
                    session is None
                    or session.archived
                    or is_session_closed(session.labels, session.title, conversation_id=session.id)
                )
                if session is None:
                    await asyncio.to_thread(
                        factory.identities.release_active_session,
                        caller.project.id,
                        item["id"],
                        active_id,
                    )
                if stopped:
                    item["active_session_id"] = None
                if (
                    item["is_lead"]
                    and session is not None
                    and session.project_id == caller.project.id
                    and session.labels.get(PROJECT_IDENTITY_LABEL_KEY) == LEAD_IDENTITY_UUID
                ):
                    if caller.level >= LEVEL_MANAGE:
                        key = (
                            FACTORY_STOPPED_BY_LABEL_KEY
                            if stopped
                            else FACTORY_STARTED_BY_LABEL_KEY
                        )
                        actor = session.labels.get(key)
                        if actor:
                            item["session_stopped_by" if stopped else "session_started_by"] = actor
        if include_sessions:
            if not server_sandbox_providers(request):
                sandbox_placements.clear()
            await asyncio.to_thread(
                _include_active_sessions,
                access,
                caller,
                conversations,
                result["data"],
                loaded_sessions,
                sandbox_placements,
                getattr(request.app.state, "host_store", None),
                loaded_hosts,
            )
        return result

    @router.post(identities_path)
    async def create_identity(
        request: Request, body: IdentityCreate, caller: manager
    ) -> dict[str, Any]:
        """Add an identity with its project-specific instructions (Manager or more)."""
        host_id = (body.session_overrides or {}).get("host_id")
        if isinstance(host_id, str) and host_id.strip() and host_id != SANDBOX_HOST_CHOICE:
            await check_request_host(request, caller.principal_id, host_id)
        created = await run(
            request,
            caller,
            identities.create_identity,
            launch_request=request,
            **body.model_dump(exclude_unset=True),
        )
        if is_manager_in_person(caller):
            try:
                started = await start_identity_session(
                    request,
                    factory_for(request, caller.project.user_id),
                    caller,
                    created["id"],
                    created_identity_id=created["id"],
                )
            except Exception:
                _logger.warning(
                    "Role %s was created, but its initial session did not start",
                    created["id"],
                    exc_info=True,
                )
            else:
                created["active_session_id"] = started["session_id"]
        return created

    @router.get(identity_path)
    async def get_identity(
        request: Request, identity_id: IdentityId, caller: reader
    ) -> dict[str, Any]:
        """One identity; the Lead's id is ``orchestrator``."""
        return await run(
            request, caller, identities.get_identity, identity_id, launch_request=request
        )

    @router.patch(identity_path)
    async def update_identity(
        request: Request, identity_id: IdentityId, body: IdentityEdit, caller: manager
    ) -> dict[str, Any]:
        """Rename an identity, or change its project-specific instructions or overrides.

        Manager or more. Agent references and owner-only overrides need the owner, or a
        Manager of a team's project, in person. The current router may edit protected
        roles' names and instructions; other edits to the Lead, router and Reviewer need
        a Manager in person.
        """
        overrides = body.session_overrides or {}
        host_id = overrides.get("host_id")
        validated_overrides = None
        current_identity = None
        if (
            isinstance(host_id, str)
            and host_id.strip()
            and host_id != SANDBOX_HOST_CHOICE
            and has_request_host_check(request)
        ):
            if not caller.is_owner:
                factory = factory_for(request, caller.project.user_id)
                current_identity = await asyncio.to_thread(
                    factory.identities.get_identity, caller.project.id, identity_id
                )
                if current_identity is not None and {
                    key: value for key, value in overrides.items() if key in _PLACEMENT_KEYS
                } == {
                    key: value
                    for key, value in current_identity.session_overrides.items()
                    if key in _PLACEMENT_KEYS
                }:
                    validated_overrides = current_identity.session_overrides
            if validated_overrides is None:
                await check_request_host(request, caller.principal_id, host_id)
        changes = {
            key: value
            for key, value in body.model_dump(exclude_unset=True).items()
            if value is not None or key == "agent_id"
        }
        if validated_overrides is not None:
            changes["validated_overrides"] = validated_overrides
        if current_identity is not None:
            changes["current_identity"] = current_identity
        updated = await run(
            request,
            caller,
            identities.update_identity,
            identity_id,
            launch_request=request,
            **changes,
        )
        if "name" in changes or "instructions" in changes:
            # The store accepts other spellings of an id; sessions carry its stored form.
            stored_id = identity_key(identity_id) or identity_id
            refresh_after_project_text_edit(request.app, caller.project, identity_id=stored_id)
        return updated

    @router.delete(identity_path)
    async def delete_identity(
        request: Request, identity_id: IdentityId, caller: manager_in_person
    ) -> dict[str, Any]:
        """Delete a non-Lead identity; a Manager in person."""
        deleted = await run(request, caller, identities.delete_identity, identity_id)
        # Deleting the chosen router moves the connection authority back to the Lead.
        refresh_after_project_text_edit(request.app, caller.project)
        return deleted

    @router.post(identity_path + "/retire")
    async def retire_identity(
        request: Request, identity_id: IdentityId, body: Retirement, caller: manager_in_person
    ) -> dict[str, Any]:
        """Retire an identity so it starts no sessions; a Manager in person."""
        return await run(
            request,
            caller,
            identities.retire_identity,
            identity_id,
            reason=body.reason,
            launch_request=request,
        )

    @router.post(identity_path + "/restore")
    async def restore_identity(
        request: Request, identity_id: IdentityId, caller: manager_in_person
    ) -> dict[str, Any]:
        """Restore a retired identity; a Manager in person."""
        return await run(
            request, caller, identities.restore_identity, identity_id, launch_request=request
        )

    @router.put("/projects/{project_id}/factory/router")
    async def set_router(
        request: Request, body: RouterChoice, caller: manager_in_person
    ) -> dict[str, Any]:
        """Choose the identity that receives routed events; a Manager in person."""
        chosen = await run(request, caller, identities.set_router, body.identity_id)
        # Only the router's instructions carry the connection authority.
        refresh_after_project_text_edit(request.app, caller.project)
        return chosen

    @router.put("/projects/{project_id}/factory/reviewer")
    async def set_reviewer(
        request: Request, body: ReviewerChoice, caller: manager_in_person
    ) -> dict[str, Any]:
        """Choose the identities whose sessions may approve changes; a Manager in person."""
        return await run(request, caller, identities.set_reviewer, body.chosen())

    return router
