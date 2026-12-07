"""Per-user inbox attention, refreshed once for each session's latest user message."""

from typing import TYPE_CHECKING, Annotated, Any, cast

from omnigent.db.account_authority import account_authority_scope, account_generation
from omnigent.entities import Conversation, MessageData

if TYPE_CHECKING:
    from omnigent.factory.runtime import FactoryRuntime, SessionTurnEnd


def turn_end(runtime: "FactoryRuntime", event: "SessionTurnEnd") -> None:
    """Use the event owner's gate before reading messages or opening beta storage."""
    project_id = event.conversation.project_id
    if not runtime.enabled_for(event.owner_id) or not project_id or not runtime.beta_ready():
        return
    if not runtime.beta_open(project_id):
        return
    sessions = runtime.conversation_store
    if sessions is None:
        return
    from omnigent.factory.beta.store import BetaStoreError, day_of

    beta = runtime.beta
    key = _cursor_key(event.conversation.id, event.owner_id)
    saved = beta.get_doc(project_id, "attention_cursor", key)
    previous = (
        saved.payload
        if saved is not None
        and (saved.expires_day is None or saved.expires_day >= day_of(beta.now()))
        else None
    )
    if previous is not None and (
        previous.get("v") != 1
        or type(previous.get("completed")) is not int
        or type(previous.get("target")) is not int
        or "before" not in previous
        or (previous.get("before") is not None and type(previous["before"]) is not int)
        or type(previous.get("bootstrap", False)) is not bool
        or not isinstance(previous.get("status"), str)
        or type(previous.get("queued_target", previous["target"])) is not int
        or not isinstance(previous.get("queued_status", previous["status"]), str)
    ):
        raise BetaStoreError("Unreadable attention scan cursor")
    completed = cast(int, previous["completed"]) if previous else 0
    bootstrap = previous.get("bootstrap", False) if previous else True
    boundary = event.conversation.next_position
    budget = 10
    if boundary is None:
        latest = sessions.list_items(event.conversation.id, type="message", order="desc", limit=1)
        budget -= 1
        boundary = (
            sessions.transcript_boundary_after_item(event.conversation.id, latest.data[0].id)
            if latest.data
            else 0
        )
    if boundary is None:
        return
    queued_target = cast(int, previous.get("queued_target", previous["target"])) if previous else 0
    queued_status = (
        cast(str, previous.get("queued_status", previous["status"])) if previous else event.status
    )
    if boundary >= queued_target:
        queued_target, queued_status = boundary, event.status
    if previous and previous["before"] is not None:
        target, before, status = (
            cast(int, previous["target"]),
            cast(int, previous["before"]),
            cast(str, previous["status"]),
        )
    else:
        if queued_target <= completed:
            return
        target, before, status = queued_target, queued_target, queued_status
    message_id = input_position = message_boundary = None
    message_status = status
    finished = False
    # Each callback shares one budget across its continuation and any newer boundary.
    while budget:
        page = sessions.list_items(
            event.conversation.id,
            type="message",
            order="desc",
            limit=100,
            before_position=before,
        )
        budget -= 1
        for item in page.data:
            human = isinstance(item.data, MessageData) and _human_input(item.data)
            if bootstrap and isinstance(item.data, MessageData) and item.data.role == "user":
                bootstrap = False
                if not human:
                    # Without a retained cursor, automated input establishes a baseline only.
                    finished = True
                    break
            if human:
                position = sessions.transcript_boundary_after_item(event.conversation.id, item.id)
                if position is None:
                    raise BetaStoreError("Attention input disappeared during its scan")
                if position > completed:
                    message_id, input_position, message_boundary = item.id, position, target
                    message_status = status
                finished = True
                break
        if not finished:
            if not page.has_more or not page.data:
                finished = True
            else:
                position = sessions.transcript_boundary_after_item(
                    event.conversation.id, page.data[-1].id
                )
                if position is None:
                    raise BetaStoreError("Attention scan boundary disappeared")
                before = position - 1
                finished = before <= completed
        if finished:
            completed = target
            if queued_target > target:
                target, before, status = queued_target, queued_target, queued_status
                finished = False
            else:
                break
    progress = {
        "v": 1,
        "completed": completed,
        "target": target,
        "before": None if finished else before,
        "status": status,
        "queued_target": queued_target,
        "queued_status": queued_status,
        "bootstrap": bootstrap,
        "owner_id": event.owner_id,
        "owner_generation": account_generation(event.owner_id) if event.owner_id else None,
    }
    beta.put_attention(
        project_id,
        event.owner_id,
        event.conversation.id,
        message_id,
        message_status,
        before_position=message_boundary,
        scan=(key, previous, progress, input_position),
    )


def _human_input(data: MessageData) -> bool:
    from omnigent.runner.subagent_work import (
        is_async_result_wake_text,
        is_subagent_completion_wake_text,
    )
    from omnigent.runtime.subagent_block_notifier import is_subagent_approval_wake_text
    from omnigent.server.scheduled.fire import is_unattended_run_text

    return (
        data.role == "user"
        and data.origin is None
        and (not data.is_meta or data.user_authored)
        and not any(
            (
                is_unattended_run_text(part["text"])
                or is_subagent_approval_wake_text(part["text"])
                or is_subagent_completion_wake_text(part["text"])
                or is_async_result_wake_text(part["text"])
            )
            for part in data.content
            if isinstance(part.get("text"), str)
        )
    )


def _cursor_key(session_id: str, owner_id: str | None) -> str:
    import hashlib

    owner = hashlib.sha256(
        b"local" if owner_id is None else b"user:" + owner_id.encode()
    ).hexdigest()[:32]
    return f"{session_id}:{owner}"


def resume_eligible(
    runtime: "FactoryRuntime", project_id: str, key: str, conversation: Conversation
) -> bool:
    """Resolve the root owner with one bounded core lookup before opening a cursor."""
    sessions = runtime.conversation_store
    if (
        sessions is None
        or not runtime.beta_ready()
        or conversation.project_id != project_id
        or conversation.archived
    ):
        return False
    owner = sessions.get_session_owner_authority(
        conversation.root_conversation_id, owner_only=True
    )
    owner_id = owner.user_id if owner else None
    return runtime.enabled_for(owner_id) and key == _cursor_key(conversation.id, owner_id)


def resume(
    runtime: "FactoryRuntime",
    project_id: str,
    key: str,
    payload: dict[str, Any],
    conversation: Conversation,
) -> None:
    """Continue one completed turn under its saved owner, without capturing new input."""
    from dataclasses import replace

    from omnigent.factory.runtime import SessionTurnEnd
    from omnigent.server.auth import LEVEL_READ

    owner_id = payload.get("owner_id")
    generation = payload.get("owner_generation")
    boundary = payload.get("queued_target", payload.get("target"))
    status = payload.get("queued_status", payload.get("status"))
    if (
        "owner_id" not in payload
        or (owner_id is not None and not isinstance(owner_id, str))
        or (generation is not None and not isinstance(generation, str))
        or type(boundary) is not int
        or not isinstance(status, str)
        or not runtime.enabled_for(owner_id)
        or not runtime.beta_ready()
        or conversation.project_id != project_id
        or conversation.archived
        or key != _cursor_key(conversation.id, owner_id)
    ):
        return
    sessions = runtime.conversation_store
    if sessions is None:
        return
    with account_authority_scope(owner_id, generation):
        if not runtime.beta_open(project_id):
            return
        owner = sessions.get_session_owner_authority(
            conversation.root_conversation_id, owner_only=True
        )
        if (owner.user_id if owner else None) != owner_id or (
            owner.generation if owner else None
        ) != generation:
            return
        project = runtime.project(project_id)
        if project is None or (runtime.project_level(project, owner_id) or 0) < LEVEL_READ:
            return
        turn_end(
            runtime,
            SessionTurnEnd(replace(conversation, next_position=boundary), owner_id, status),
        )


def add_routes(router, gate) -> None:
    """List and acknowledge only the signed-in person's pending Factory sessions."""
    import asyncio

    from fastapi import Depends, Query, Request
    from pydantic import BaseModel, Field

    from omnigent.db.utils import now_epoch
    from omnigent.errors import ErrorCode, OmnigentError
    from omnigent.factory.beta.kinds import DOC_KINDS
    from omnigent.factory.beta.store import _retry_after, day_of
    from omnigent.server.auth import LEVEL_OWNER, LEVEL_READ
    from omnigent.server.routes._auth_helpers import require_user
    from omnigent.server.routes.scheduled_task_permissions import request_from_agent
    from omnigent.util.session_lifecycle import CLOSED_LABEL_KEY, is_session_closed

    class ClearAttention(BaseModel):
        message_id: str = Field(min_length=1, max_length=256)

    class AttentionMarker(BaseModel):
        session_id: str = Field(min_length=1, max_length=256)
        message_id: str = Field(min_length=1, max_length=256)

    class ClearAttentionBatch(BaseModel):
        entries: list[AttentionMarker] = Field(min_length=1, max_length=100)

    def caller(request: Request) -> str | None:
        user = require_user(request, gate.auth_provider)
        factory = request.app.state.factory
        if factory is None or not factory.enabled_for(user) or not factory.beta_ready():
            raise OmnigentError("Factory attention not found", code=ErrorCode.NOT_FOUND)
        if request_from_agent(request):
            raise OmnigentError("Only a person can read their Inbox", code=ErrorCode.FORBIDDEN)
        return user

    def listing(request: Request, user: str | None, after: str | None, limit: int):
        factory = request.app.state.factory
        scope = factory.beta.get_user_scope(user)
        if scope is None:
            return {"data": [], "next_cursor": None}
        page = factory.beta.list_docs(scope, "attention", after=after, limit=limit)
        pending = [
            doc
            for doc in page.items
            if doc.payload.get("v") == 1
            and all(
                isinstance(doc.payload.get(field), str) and doc.payload[field]
                for field in ("project_id", "message_id", "status")
            )
            and doc.payload.get("pending") is True
            and doc.expires_day is not None
            and doc.expires_day >= day_of(now_epoch())
        ]
        store = factory.conversation_store
        sessions = (
            store.get_conversations([doc.key for doc in pending], label_keys=(CLOSED_LABEL_KEY,))
            if store is not None
            else {}
        )
        permissions = request.app.state.permission_store
        roots = list({row.root_conversation_id for row in sessions.values()})
        grants = (
            permissions.list_for_sessions(roots, user_id=user)
            if permissions is not None and user is not None
            else {}
        )
        projects = {}
        items = []
        for doc in pending:
            row = sessions.get(doc.key)
            project_id = doc.payload.get("project_id")
            if (
                row is None
                or row.archived
                or is_session_closed(row.labels, row.title)
                or row.project_id != project_id
            ):
                continue
            if permissions is not None and (
                user is None
                or not any(
                    grant.level == LEVEL_OWNER
                    for grant in grants.get(row.root_conversation_id, [])
                )
            ):
                continue
            if project_id not in projects:
                project = factory.project(project_id)
                if project is not None and factory.project_active(project):
                    level = (
                        LEVEL_OWNER
                        if project.user_id == user
                        else factory.access_provider.level(project, user)
                    )
                    projects[project_id] = (
                        project if level is not None and level >= LEVEL_READ else None
                    )
                else:
                    projects[project_id] = None
            project = projects[project_id]
            if project is not None:
                items.append(
                    {
                        "session_id": row.id,
                        "message_id": doc.payload["message_id"],
                        "project_id": project.id,
                        "project_name": project.name,
                        "title": row.title or "Factory session",
                        "status": doc.payload.get("status"),
                        "updated_at": doc.updated_at,
                    }
                )
        return {"data": items, "next_cursor": page.next_cursor}

    @router.get("/v1/factory/attention")
    async def attention_list(
        request: Request,
        user: Annotated[str | None, Depends(caller)],
        after: str | None = Query(default=None, max_length=512),
        limit: int = Query(default=100, ge=1, le=100),
    ):
        return await asyncio.to_thread(listing, request, user, after, limit)

    @router.post("/v1/factory/attention/{session_id}/clear")
    async def attention_clear(
        request: Request,
        session_id: str,
        body: ClearAttention,
        user: Annotated[str | None, Depends(caller)],
    ):
        return {
            "cleared": await asyncio.to_thread(
                request.app.state.factory.beta.clear_attention, user, session_id, body.message_id
            )
        }

    @router.post("/v1/factory/attention/clear")
    async def attention_clear_batch(
        request: Request, body: ClearAttentionBatch, user: Annotated[str | None, Depends(caller)]
    ):
        cleared, deferred = await asyncio.to_thread(
            request.app.state.factory.beta.clear_attention_batch,
            user,
            [(item.session_id, item.message_id) for item in body.entries],
        )

        def markers(pairs):
            return [{"session_id": sid, "message_id": mid} for sid, mid in pairs]

        return {
            "cleared": markers(cleared),
            "deferred": markers(deferred),
            "retry_after_seconds": _retry_after(DOC_KINDS["attention"].writes_per_second)
            if deferred
            else 0,
        }
