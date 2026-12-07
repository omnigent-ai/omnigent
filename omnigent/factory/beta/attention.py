"""Per-user inbox attention, refreshed once for each session's latest user message."""

from typing import TYPE_CHECKING, Annotated

from omnigent.entities import MessageData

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
    after = None
    # The hook reads at most ten pages. If it finds no user message in them,
    # the next turn end tries again.
    for _ in range(10):
        page = sessions.list_items(
            event.conversation.id,
            type="message",
            order="desc",
            limit=100,
            after=after,
            before_position=event.conversation.next_position,
        )
        for item in page.data:
            if (
                isinstance(item.data, MessageData)
                and item.data.role == "user"
                and item.data.origin is None
                and (not item.data.is_meta or item.data.user_authored)
            ):
                runtime.beta.put_attention(
                    project_id,
                    event.owner_id,
                    event.conversation.id,
                    item.id,
                    event.status,
                    before_position=event.conversation.next_position,
                )
                return
        if not page.has_more or not page.data:
            return
        after = page.data[-1].id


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
