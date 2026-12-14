"""Server route for browsing local Prime Agent sessions on a connected host."""

from __future__ import annotations

import asyncio
import secrets
from typing import Literal

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field

from omnigent.host.frames import (
    HostPrimeSessionsFrame,
    HostPrimeSessionsResultFrame,
    encode_host_frame,
)
from omnigent.server.auth import LEVEL_READ, AuthProvider
from omnigent.server.host_registry import HostConnection, HostRegistry
from omnigent.server.permissions import check_session_access
from omnigent.server.routes._auth_helpers import require_user
from omnigent.server.routes._host_launch import host_absent_error, resolve_host_owner
from omnigent.stores import ConversationStore
from omnigent.stores.host_store import HostStore
from omnigent.stores.permission_store import PermissionStore

_PRIME_SESSIONS_TIMEOUT_S = 20.0


class PrimeSessionCounts(BaseModel):
    """Aggregate counts across top-level non-draft Prime Agent sessions on the host."""

    running: int = 0
    idle: int = 0
    inactive: int = 0
    total: int = 0


class PrimeSessionSummary(BaseModel):
    """One Prime Agent session discovered on a host."""

    session_id: str
    active_session_id: str | None = None
    name: str | None = None
    first_message: str | None = None
    cwd: str | None = None
    status: Literal["running", "idle", "inactive"]
    is_live: bool = False
    lifecycle: str = "live"
    activity: str = "idle"
    model: str | None = None
    message_count: int = 0
    tool_use_count: int = 0
    cost: float | None = None
    created_at: str | None = None
    modified_at: str | None = None
    attached_clients: int = 0
    omnigent_session_id: str | None = None


class PrimeSessionsResponse(BaseModel):
    """Paginated response from ``GET /v1/hosts/{host_id}/prime-sessions``."""

    host_id: str
    counts: PrimeSessionCounts = Field(default_factory=PrimeSessionCounts)
    sessions: list[PrimeSessionSummary] = Field(default_factory=list)
    total_filtered: int = 0
    has_more: bool = False


async def request_host_prime_sessions(
    *,
    host_registry: HostRegistry,
    host_conn: HostConnection,
    status: str = "all",
    query: str | None = None,
    limit: int = 50,
    offset: int = 0,
    refresh: bool = False,
) -> HostPrimeSessionsResultFrame:
    """Request Prime Agent session listings over the host tunnel."""
    request_id = secrets.token_hex(8)
    future: asyncio.Future[HostPrimeSessionsResultFrame] = (
        asyncio.get_running_loop().create_future()
    )
    host_conn.pending_prime_sessions[request_id] = future
    try:
        host_registry.send_text(
            host_conn,
            encode_host_frame(
                HostPrimeSessionsFrame(
                    request_id=request_id,
                    status=status,
                    query=query,
                    limit=limit,
                    offset=offset,
                    refresh=refresh,
                )
            ),
        )
        return await asyncio.wait_for(future, timeout=_PRIME_SESSIONS_TIMEOUT_S)
    except ConnectionError as exc:
        raise HTTPException(
            status_code=502,
            detail=f"host '{host_conn.host_id}' connection lost",
        ) from exc
    except TimeoutError as exc:
        raise HTTPException(
            status_code=504,
            detail=(
                f"host '{host_conn.host_id}' did not list Prime sessions "
                f"within {_PRIME_SESSIONS_TIMEOUT_S:.0f}s"
            ),
        ) from exc
    finally:
        host_conn.pending_prime_sessions.pop(request_id, None)


def _lookup_accessible_omnigent_session(
    *,
    external_session_id: str,
    user_id: str | None,
    conversation_store: ConversationStore,
    permission_store: PermissionStore | None,
) -> str | None:
    conv = conversation_store.find_conversation_by_external_session_id(external_session_id)
    if conv is None or conv.archived:
        return None
    if permission_store is not None and not check_session_access(
        user_id,
        conv.id,
        LEVEL_READ,
        permission_store,
        conversation_store,
        conversation=conv,
    ):
        return None
    return conv.id


def create_prime_sessions_router(
    host_registry: HostRegistry,
    host_store: HostStore,
    conversation_store: ConversationStore,
    *,
    auth_provider: AuthProvider | None = None,
    permission_store: PermissionStore | None = None,
) -> APIRouter:
    """Build the ``/v1/hosts/{host_id}/prime-sessions`` router."""
    router = APIRouter()

    @router.get("/hosts/{host_id}/prime-sessions", response_model=PrimeSessionsResponse)
    async def list_host_prime_sessions(
        request: Request,
        host_id: str,
        status: Literal["all", "running", "idle", "inactive"] = Query(default="all"),
        q: str | None = Query(default=None, max_length=256),
        limit: int = Query(default=50, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
        refresh: bool = Query(default=False),
    ) -> PrimeSessionsResponse:
        """List Prime Agent sessions (running, idle, inactive) on a connected host."""
        user_id = require_user(request, auth_provider)
        host = await asyncio.to_thread(
            resolve_host_owner, user_id=user_id, host_id=host_id, host_store=host_store
        )
        conn = host_registry.get(host_id)
        if conn is None:
            if host is not None:
                raise host_absent_error(host)
            raise HTTPException(status_code=503, detail="host is offline")

        result = await request_host_prime_sessions(
            host_registry=host_registry,
            host_conn=conn,
            status=status,
            query=q,
            limit=limit,
            offset=offset,
            refresh=refresh,
        )
        if result.status != "ok":
            raise HTTPException(
                status_code=502,
                detail=result.error or "failed to list Prime Agent sessions on host",
            )

        def _enrich_rows() -> list[PrimeSessionSummary]:
            enriched: list[PrimeSessionSummary] = []
            for raw in result.sessions:
                sid = raw.get("session_id")
                if not isinstance(sid, str) or not sid:
                    continue
                omni_id = _lookup_accessible_omnigent_session(
                    external_session_id=sid,
                    user_id=user_id,
                    conversation_store=conversation_store,
                    permission_store=permission_store,
                )
                enriched.append(
                    PrimeSessionSummary.model_validate({**raw, "omnigent_session_id": omni_id})
                )
            return enriched

        sessions = await asyncio.to_thread(_enrich_rows)
        counts = PrimeSessionCounts.model_validate(result.counts or {})
        return PrimeSessionsResponse(
            host_id=host_id,
            counts=counts,
            sessions=sessions,
            total_filtered=result.total_filtered,
            has_more=result.has_more,
        )

    return router
