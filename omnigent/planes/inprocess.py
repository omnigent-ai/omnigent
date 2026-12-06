"""In-process implementations of requests between the planes."""

import asyncio
import threading
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from fastapi import Request
from pydantic import ValidationError

from omnigent.db.account_authority import account_authority_scope, current_account_user
from omnigent.db.db_models import current_workspace_id
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.project_settings import factory_settings
from omnigent.planes.api import RoleSessionReply, RoleSessionRequest, TurnDeliveryRequest
from omnigent.server.schemas import ProjectSessionCreateRequest
from omnigent.server.startup_inputs import ManagedStartupInputs, deliver_turn
from omnigent.stores import ConversationStore
from omnigent.stores.conversation_store import (
    PROJECT_IDENTITY_LABEL_KEY,
)
from omnigent.util.session_lifecycle import is_session_closed

_ROLE_CREATE_FIELDS = frozenset(
    {
        "agent_id",
        "workspace",
        "git",
        "host_id",
        "model_override",
        "reasoning_effort",
        "harness_override",
        "permission_mode",
        "terminal_launch_args",
        "cost_control_mode_override",
        "subagent_routing_override",
        "mcp_registry_services",
    }
)


class InProcessTurnDelivery:
    """Resolve and deliver a turn on the session side of the interface."""

    def __init__(self, app: Any, inputs: ManagedStartupInputs | None) -> None:
        self._app = app
        self._inputs = inputs

    async def deliver(self, session_id: str, request: TurnDeliveryRequest) -> bool | None:
        if self._inputs is None or request.workspace_id != current_workspace_id():
            return False
        conv = await asyncio.to_thread(self._inputs.conversations.get_conversation, session_id)
        if conv is None or conv.project_id != request.project_id:
            return False
        return await deliver_turn(
            self._app,
            self._inputs,
            conv,
            request.text,
            user_id=request.user_id,
            stable_id=request.stable_id,
            automatic=request.automatic,
        )


_ROLE_START_TTL = 600.0
_ROLE_START_LIMIT = 1024


@dataclass
class _RoleStart:
    request: RoleSessionRequest
    task: asyncio.Task[RoleSessionReply] = field(init=False)
    cleanup: Callable[[], Awaitable[None]] | None = None
    completed_at: float | None = None
    shared: bool = False


class InProcessRoleSessions:
    """Join starts within this process while the session store allocates its own id."""

    def __init__(self, app: Any, conversations: ConversationStore) -> None:
        self._app = app
        self._conversations = conversations
        self._starts: dict[tuple[Any, ...], _RoleStart] = {}
        self._starts_lock = threading.Lock()

    async def create(self, request: RoleSessionRequest) -> RoleSessionReply:
        if request.authority is not None:
            with account_authority_scope(request.authority.user_id, request.authority.generation):
                return await self._join(request)
        return await self._join(request)

    async def discard(self, session_id: str) -> None:
        """Delete only an unused role session created by this receiver."""
        with self._starts_lock:
            found = next(
                (
                    (key, entry)
                    for key, entry in self._starts.items()
                    if entry.request.workspace_id == current_workspace_id()
                    and entry.task.done()
                    and not entry.task.cancelled()
                    and entry.task.exception() is None
                    and entry.task.result().session_id == session_id
                ),
                None,
            )
            if found is None:
                return
            key, entry = found
            if entry.shared:
                return
            # Stop new borrowers before releasing the lock to read or delete the session.
            del self._starts[key]
            request = entry.request
        session = await asyncio.to_thread(self._conversations.get_conversation, session_id)
        if (
            session is None
            or session.project_id != request.project_id
            or session.labels.get(PROJECT_IDENTITY_LABEL_KEY) != request.identity_id
        ):
            return
        if self._app.state.permission_store is not None:
            owner = await asyncio.to_thread(
                self._conversations.get_session_owner, session_id, owner_only=True
            )
            if owner != request.user_id:
                return
        if entry.cleanup is not None:
            await entry.cleanup()

    async def _join(self, request: RoleSessionRequest) -> RoleSessionReply:
        if request.workspace_id != current_workspace_id():
            raise OmnigentError("Role session not found", code=ErrorCode.NOT_FOUND)
        if not self._app.state.factory_enabled_for(request.user_id):
            raise OmnigentError(
                "Role session creation is unavailable", code=ErrorCode.RUNNER_UNAVAILABLE
            )
        factory = self._app.state.factory
        projects = factory._project_store if factory is not None else None
        project = (
            await asyncio.to_thread(projects.get, request.project_id, user_id=request.user_id)
            if projects is not None
            else None
        )
        if project is None or factory_settings(project.config).get("enabled") is not True:
            raise OmnigentError(
                "Role session creation is unavailable", code=ErrorCode.RUNNER_UNAVAILABLE
            )
        authority = request.authority
        key = (
            request.workspace_id,
            request.project_id,
            request.identity_id,
            request.user_id,
            authority.user_id if authority else None,
            authority.generation if authority else None,
            request.start_key,
        )
        while True:
            with self._starts_lock:
                now = time.monotonic()
                for expired in [
                    k
                    for k, entry in self._starts.items()
                    if entry.completed_at is not None
                    and now - entry.completed_at >= _ROLE_START_TTL
                ]:
                    del self._starts[expired]
                entry = self._starts.get(key)
                joined = entry is not None
                if entry is None:
                    if len(self._starts) >= _ROLE_START_LIMIT:
                        finished = [
                            (value.completed_at, k)
                            for k, value in self._starts.items()
                            if value.completed_at is not None
                        ]
                        completed = (
                            min(finished, key=lambda item: item[0])[1] if finished else None
                        )
                        if completed is not None:
                            del self._starts[completed]
                        else:
                            raise OmnigentError(
                                "Role starts are busy; retry the request",
                                code=ErrorCode.RUNNER_UNAVAILABLE,
                            )
                    entry = _RoleStart(request)
                    entry.task = asyncio.create_task(self._create(request, entry))
                    self._starts[key] = entry
                    entry.task.add_done_callback(
                        lambda done, slot=entry: self._finished(key, slot, done)
                    )
                else:
                    entry.shared = True
            if (
                joined
                and entry.task.done()
                and not entry.task.cancelled()
                and entry.task.exception() is None
            ):
                previous = entry.task.result()
                existing = await asyncio.to_thread(
                    self._conversations.get_conversation, previous.session_id
                )
                reusable = (
                    existing is not None
                    and not existing.archived
                    and not is_session_closed(existing.labels, existing.title)
                    and existing.project_id == request.project_id
                    and existing.labels.get(PROJECT_IDENTITY_LABEL_KEY) == request.identity_id
                )
                if reusable and self._app.state.permission_store is not None:
                    owner = await asyncio.to_thread(
                        self._conversations.get_session_owner, previous.session_id, owner_only=True
                    )
                    reusable = owner == request.user_id
                if not reusable:
                    with self._starts_lock:
                        if self._starts.get(key) is entry:
                            del self._starts[key]
                    continue
            result = await asyncio.shield(entry.task)
            if current_account_user() is not None:
                permissions = self._app.state.permission_store
                if permissions is None:
                    raise OmnigentError(
                        "Account authority is unavailable", code=ErrorCode.UNAUTHORIZED
                    )
                await asyncio.to_thread(permissions.validate_account_authority, request.user_id)
            return result.model_copy(update={"joined": joined})

    def _finished(
        self, key: tuple[Any, ...], entry: _RoleStart, task: asyncio.Task[RoleSessionReply]
    ) -> None:
        failed = task.cancelled() or task.exception() is not None
        with self._starts_lock:
            if self._starts.get(key) is entry:
                if failed:
                    del self._starts[key]
                else:
                    entry.completed_at = time.monotonic()

    async def _create(self, request: RoleSessionRequest, entry: _RoleStart) -> RoleSessionReply:
        if not request.fields.get("agent_id"):
            raise OmnigentError(
                "agent_id is required to start this role", code=ErrorCode.INVALID_INPUT
            )
        try:
            body = ProjectSessionCreateRequest.model_validate(
                {
                    **{
                        key: value
                        for key, value in request.fields.items()
                        if key in _ROLE_CREATE_FIELDS
                    },
                    "project_id": request.project_id,
                    "title": request.title,
                }
            )
        except ValidationError as exc:
            raise OmnigentError(
                "Invalid role session settings", code=ErrorCode.INVALID_INPUT
            ) from exc

        def retain_cleanup(cleanup: Callable[[], Awaitable[None]]) -> None:
            entry.cleanup = cleanup

        context = Request({"type": "http", "app": self._app, "headers": []})
        session = await self._app.state.session_create(
            context,
            request.user_id,
            body,
            identity_source=request.identity_source,
            role_session=request,
            on_role_discard=retain_cleanup,
        )
        return RoleSessionReply(session_id=session.id, joined=False)
