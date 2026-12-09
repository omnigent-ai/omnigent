"""Factory's identity routes: a project's team, its Lead included, its router and
its reviewers.

The rules live in :mod:`omnigent.factory.identities`; each route passes the
Factory gate at the least level its action needs.
"""

# No ``from __future__ import annotations``: FastAPI must see the routes' dependency
# annotations, which are local to the router factory, as real objects.
import asyncio
from collections.abc import Callable
from typing import Annotated, Any, Self

from fastapi import APIRouter, Depends, Path, Query, Request
from pydantic import BaseModel, ConfigDict, Field, model_validator

from omnigent.errors import OmnigentError
from omnigent.factory import identities
from omnigent.factory.access import FactoryAccess, FactoryCaller, factory_for
from omnigent.factory.identity_store import (
    IDENTITY_INSTRUCTIONS_MAX_BYTES,
    IDENTITY_PAGE_MAX,
    LEAD_IDENTITY_UUID,
    RETIRE_REASON_MAX_CHARS,
    REVIEWER_IDENTITY_MAX,
    SESSION_OVERRIDE_KEYS,
)
from omnigent.factory.module import gate
from omnigent.server.auth import LEVEL_MANAGE, RESERVED_USER_LOCAL
from omnigent.stores.conversation_store import (
    FACTORY_STARTED_BY_LABEL_KEY,
    FACTORY_STOPPED_BY_LABEL_KEY,
    PROJECT_IDENTITY_LABEL_KEY,
)
from omnigent.stores.host_store import host_is_live
from omnigent.util.session_lifecycle import CLOSED_LABEL_KEY, is_session_closed

#: Default page of ``GET /v1/projects/{project_id}/identities``.
IDENTITY_PAGE = 50
_NAME_MAX_CHARS = 200
_ID_MAX_CHARS = 64
_INSTRUCTIONS = (
    "Project-specific instructions: what this identity does in this project. "
    "Guidance for its agent in every project belongs in the agent's own instructions."
)
_OVERRIDES = (
    "Sparse overlay on the project's session defaults, in their key vocabulary; "
    "on update, it replaces editable keys. Omitted owner-only keys are preserved "
    "unless the owner edits in person."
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
            "Only the owner in person may set it."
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
            "Only the owner in person may set it."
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
            "A ticket that moves into review goes to the first one. An empty list or "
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
    ) -> dict[str, Any]:
        """The project's identities, oldest first, and the one that receives routed events."""
        result = await run(request, caller, identities.list_identities, after=after, limit=limit)
        result["lead_session_controls"] = True
        conversations = factory_for(request, caller.project.user_id).conversation_store
        for item in result["data"]:
            if item["is_lead"] and item["active_session_id"] and conversations is not None:
                session = await asyncio.to_thread(
                    conversations.get_conversation,
                    item["active_session_id"],
                    label_keys=(
                        FACTORY_STARTED_BY_LABEL_KEY,
                        FACTORY_STOPPED_BY_LABEL_KEY,
                        PROJECT_IDENTITY_LABEL_KEY,
                        CLOSED_LABEL_KEY,
                    ),
                )
                if (
                    session is not None
                    and session.project_id == caller.project.id
                    and session.labels.get(PROJECT_IDENTITY_LABEL_KEY) == LEAD_IDENTITY_UUID
                ):
                    stopped = session.archived or is_session_closed(session.labels, session.title)
                    if stopped:
                        item["active_session_id"] = None
                    if caller.level >= LEVEL_MANAGE:
                        key = (
                            FACTORY_STOPPED_BY_LABEL_KEY
                            if stopped
                            else FACTORY_STARTED_BY_LABEL_KEY
                        )
                        actor = session.labels.get(key)
                        if actor:
                            item["session_stopped_by" if stopped else "session_started_by"] = actor
        keeper = factory_for(request, caller.project.user_id).role_keepalive
        unbound = [item for item in result["data"] if not item["active_session_id"]]
        host_store = request.app.state.host_store
        placement_error = None
        if unbound and caller.is_owner:
            from omnigent.server.routes._session_create_validation import (
                validate_factory_project_runtime_config,
            )

            try:
                await validate_factory_project_runtime_config(
                    caller.project.config, user_id=caller.project.user_id, host_store=None
                )
            except OmnigentError as exc:
                placement_error = {"code": exc.code, "message": exc.message}
        saved_host = caller.project.config.get("host_id")
        host_online: dict[str, bool] = {}
        for item in result["data"]:
            if caller.is_owner:
                from omnigent.factory.identity_store import identity_key

                start_state: dict[str, Any] = (
                    keeper.status(caller.project.id, identity_key(item["id"]) or item["id"])
                    if keeper and caller.is_owner
                    else {"state": "waiting"}
                )
                if item["active_session_id"] and start_state["state"] != "starting":
                    continue
                item["session_start"] = start_state
                effective_host = item.get("session_overrides", {}).get("host_id") or saved_host
                sandbox = (
                    effective_host == "__sandbox__"
                    or caller.project.config.get("host_type") == "managed"
                )
                if placement_error is not None:
                    start_state["error"] = placement_error
                elif not sandbox:
                    if effective_host and effective_host not in host_online:
                        host = (
                            await asyncio.to_thread(host_store.get_host, effective_host)
                            if host_store
                            else None
                        )
                        host_online[effective_host] = (
                            host is not None
                            and host.user_id == (caller.project.user_id or RESERVED_USER_LOCAL)
                            and host_is_live(host)
                        )
                    if not effective_host or not host_online.get(effective_host, False):
                        start_state["error"] = {
                            "code": "factory_role_agent_required",
                            "message": f"Connect a host to start the {item['name']}",
                        }
        return result

    @router.post(identities_path)
    async def create_identity(
        request: Request, body: IdentityCreate, caller: manager
    ) -> dict[str, Any]:
        """Add an identity with its project-specific instructions (Manager or more)."""
        result = await run(
            request, caller, identities.create_identity, **body.model_dump(exclude_unset=True)
        )
        factory_for(request, caller.project.user_id).wake_role_sessions(
            caller.project.id, reset=True
        )
        return result

    @router.get(identity_path)
    async def get_identity(
        request: Request, identity_id: IdentityId, caller: reader
    ) -> dict[str, Any]:
        """One identity; the Lead's id is ``orchestrator``."""
        return await run(request, caller, identities.get_identity, identity_id)

    @router.patch(identity_path)
    async def update_identity(
        request: Request, identity_id: IdentityId, body: IdentityEdit, caller: manager
    ) -> dict[str, Any]:
        """Rename an identity, or change its project-specific instructions or overrides.

        Manager or more. Agent references and owner-only overrides need the owner in
        person, and edits to the Lead, router and Reviewer need a Manager in person.
        """
        result = await run(
            request,
            caller,
            identities.update_identity,
            identity_id,
            **{
                key: value
                for key, value in body.model_dump(exclude_unset=True).items()
                if value is not None or key == "agent_id"
            },
        )

        factory_for(request, caller.project.user_id).wake_role_sessions(
            caller.project.id, reset=True
        )
        return result

    @router.delete(identity_path)
    async def delete_identity(
        request: Request, identity_id: IdentityId, caller: manager_in_person
    ) -> dict[str, Any]:
        """Delete a non-Lead identity; a Manager in person."""
        return await run(request, caller, identities.delete_identity, identity_id)

    @router.post(identity_path + "/retire")
    async def retire_identity(
        request: Request, identity_id: IdentityId, body: Retirement, caller: manager_in_person
    ) -> dict[str, Any]:
        """Retire an identity so it starts no sessions; a Manager in person."""
        return await run(
            request, caller, identities.retire_identity, identity_id, reason=body.reason
        )

    @router.post(identity_path + "/restore")
    async def restore_identity(
        request: Request, identity_id: IdentityId, caller: manager_in_person
    ) -> dict[str, Any]:
        """Restore a retired identity; a Manager in person."""
        return await run(request, caller, identities.restore_identity, identity_id)

    @router.put("/projects/{project_id}/factory/router")
    async def set_router(
        request: Request, body: RouterChoice, caller: manager_in_person
    ) -> dict[str, Any]:
        """Choose the identity that receives routed events; a Manager in person."""
        return await run(request, caller, identities.set_router, body.identity_id)

    @router.put("/projects/{project_id}/factory/reviewer")
    async def set_reviewer(
        request: Request, body: ReviewerChoice, caller: manager_in_person
    ) -> dict[str, Any]:
        """Choose the identities whose sessions may approve changes; the owner only, in
        person."""
        return await run(request, caller, identities.set_reviewer, body.chosen())

    return router
