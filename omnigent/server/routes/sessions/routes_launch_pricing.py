"""Optional runner launch identity publication."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends, HTTPException, Request

from omnigent.launch_pricing import launch_pricing_enabled
from omnigent.server.auth import LEVEL_OWNER, AuthProvider
from omnigent.server.launch_pricing import LaunchPricingService, LaunchReport, LaunchWritePending
from omnigent.server.routes._auth_helpers import require_access_and_level, require_user
from omnigent.server.routes._content_type import require_json_content_type
from omnigent.stores.artifact_store import ArtifactStore
from omnigent.stores.conversation_store import ConversationStore
from omnigent.stores.conversation_store.launch_pricing import StaleLaunchReport
from omnigent.stores.permission_store import PermissionStore


def register_launch_pricing_routes(
    router: APIRouter,
    *,
    conversation_store: ConversationStore,
    artifact_store: ArtifactStore | None,
    auth_provider: AuthProvider | None,
    permission_store: PermissionStore | None,
) -> None:
    """Require both session ownership and the bound runner's current admission."""

    @router.post(
        "/sessions/{session_id}/launch-pricing",
        dependencies=[Depends(require_json_content_type)],
    )
    async def publish_launch_pricing(
        request: Request, session_id: str, body: LaunchReport
    ) -> dict[str, str]:
        if not launch_pricing_enabled():
            raise HTTPException(status_code=404, detail="Launch pricing reporting is unavailable")
        user_id = require_user(request, auth_provider)
        access = await require_access_and_level(
            user_id, session_id, LEVEL_OWNER, permission_store, conversation_store
        )
        conversation = access.conversation or await asyncio.to_thread(
            conversation_store.get_conversation, session_id
        )
        if conversation is None:
            raise HTTPException(status_code=404, detail="Session not found")
        if conversation.runner_id is None:
            raise HTTPException(status_code=409, detail="Session has no runner binding")
        store = conversation_store.launch_pricing
        if store is None or artifact_store is None:
            raise HTTPException(status_code=503, detail="Launch pricing storage is unavailable")
        service = LaunchPricingService(store, artifact_store)
        try:
            context_id = await asyncio.to_thread(
                service.publish, conversation.id, conversation.runner_id, body
            )
        except StaleLaunchReport as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except LaunchWritePending as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Invalid launch pricing report") from exc
        response = {"context_id": context_id}
        history_before = await asyncio.to_thread(
            store.history_before,
            conversation.id,
            runner_id=conversation.runner_id,
            admission_id=body.admission_id.hex,
        )
        if history_before is not None:
            response["historical_before"] = str(history_before)
        return response
