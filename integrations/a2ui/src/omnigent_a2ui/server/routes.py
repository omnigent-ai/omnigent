"""Routes for the A2UI surfaces agents render in a session's transcript."""

from __future__ import annotations

import asyncio
from dataclasses import asdict
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from omnigent.server.auth import LEVEL_EDIT, LEVEL_READ, AuthProvider
from omnigent.server.routes._auth_helpers import get_user_id, require_access_and_level
from omnigent.server.schemas import (
    A2uiAcceptedSurface,
    A2uiCloseRequest,
    A2uiCloseResponse,
    A2uiErrorResponse,
    A2uiMutationsResponse,
    A2uiRenderRequest,
    A2uiRenderResponse,
)
from omnigent.stores import ConversationStore
from omnigent.stores.permission_store import PermissionStore
from omnigent_a2ui.protocol import MAX_INSTANCE_MUTATIONS, VALIDATION_FAILED, A2uiValidationError
from omnigent_a2ui.server.limits import (
    CLOSE_BODY_MAX_BYTES,
    RENDER_BODY_MAX_BYTES,
    a2ui_enabled,
    limited_post,
)
from omnigent_a2ui.service import A2uiService, Producer, stable_item_id

WAIT_UNSUPPORTED = "WAIT_UNSUPPORTED"
_ERRORS: dict[int | str, dict[str, Any]] = {
    413: {"model": A2uiErrorResponse, "description": "The request body is too large."},
    422: {"model": A2uiErrorResponse, "description": "The A2UI request was rejected."},
}


def _service(request: Request) -> A2uiService:
    if not a2ui_enabled(request):
        raise HTTPException(status_code=404, detail="A2UI surfaces are not enabled on this server")
    return request.app.state.a2ui_service


def _rejected(error: A2uiValidationError) -> JSONResponse:
    return JSONResponse(status_code=422, content={"error": error.to_dict()})


def register_a2ui_routes(
    router: APIRouter,
    *,
    conversation_store: ConversationStore,
    auth_provider: AuthProvider | None = None,
    permission_store: PermissionStore | None = None,
) -> None:
    """Register the A2UI render, close and history endpoints."""

    async def require(request: Request, session_id: str, level: int) -> None:
        access = await require_access_and_level(
            get_user_id(request, auth_provider),
            session_id,
            level,
            permission_store,
            conversation_store,
        )
        # Without a permission store the check reads nothing, so confirm the session.
        if access.conversation is None and (
            await asyncio.to_thread(conversation_store.get_conversation, session_id) is None
        ):
            raise HTTPException(status_code=404, detail="No such session")

    @limited_post(
        router,
        "/sessions/{session_id}/a2ui/render",
        max_body_bytes=RENDER_BODY_MAX_BYTES,
        response_model=A2uiRenderResponse,
        responses=_ERRORS,
    )
    async def render_surfaces(
        request: Request, session_id: str, body: A2uiRenderRequest
    ) -> A2uiRenderResponse | JSONResponse:
        """Validate and record a batch of A2UI messages from an agent's tool call.

        Requires session edit access and the ``a2ui`` feature. A retry with the
        same ``op_id`` returns the original result without new items.
        """
        service = _service(request)
        await require(request, session_id, LEVEL_EDIT)
        try:
            if body.producer.kind != "tool":
                raise A2uiValidationError(
                    VALIDATION_FAILED, "this route accepts only tool producers"
                )
            if body.wait:
                raise A2uiValidationError(
                    WAIT_UNSUPPORTED, "wait=true isn't available on this server yet"
                )
            accepted, waiter_id = await service.accept_render(
                session_id=session_id,
                messages=body.messages,
                op_id=body.op_id,
                producer=Producer(kind="tool", name=body.producer.name),
                owner_invocation_id=body.owner_invocation_id,
            )
        except A2uiValidationError as error:
            return _rejected(error)
        return A2uiRenderResponse(
            surfaces=[A2uiAcceptedSurface(**asdict(surface)) for surface in accepted],
            waiter_id=waiter_id,
        )

    @limited_post(
        router,
        "/sessions/{session_id}/a2ui/surfaces/close",
        max_body_bytes=CLOSE_BODY_MAX_BYTES,
        response_model=A2uiCloseResponse,
        responses=_ERRORS,
    )
    async def close_surface(
        request: Request, session_id: str, body: A2uiCloseRequest
    ) -> A2uiCloseResponse | JSONResponse:
        """Close a session's live surface; it stays in the transcript, read-only.

        Requires session edit access and the ``a2ui`` feature.
        """
        service = _service(request)
        await require(request, session_id, LEVEL_EDIT)
        try:
            closed = await service.close_surface(
                session_id=session_id, surface_id=body.surface_id, op_id=body.op_id
            )
        except A2uiValidationError as error:
            return _rejected(error)
        return A2uiCloseResponse(
            instance_id=closed.instance_id, revision=closed.revision, item_id=closed.item_id
        )

    @router.get(
        "/sessions/{session_id}/a2ui/surfaces/{instance_id}/mutations",
        response_model=A2uiMutationsResponse,
    )
    async def list_surface_mutations(
        request: Request, session_id: str, instance_id: str
    ) -> A2uiMutationsResponse:
        """An instance's mutation items in revision order, for clients to fold.

        Requires session read access and the ``a2ui`` feature. At most 201 items:
        the per-instance limit of 200 changes, then the closing item.
        """
        service = _service(request)
        await require(request, session_id, LEVEL_READ)
        row = await asyncio.to_thread(service.instance, session_id, instance_id)
        if row is None or row.committed_revision < 1:
            raise HTTPException(status_code=404, detail="No such surface instance")
        items = []
        for revision in range(1, min(row.committed_revision, MAX_INSTANCE_MUTATIONS + 1) + 1):
            item = await asyncio.to_thread(
                conversation_store.get_item,
                session_id,
                stable_item_id(session_id, instance_id, revision),
            )
            if item is not None:
                items.append(item.to_api_dict())
        return A2uiMutationsResponse(instance_id=instance_id, items=items)
