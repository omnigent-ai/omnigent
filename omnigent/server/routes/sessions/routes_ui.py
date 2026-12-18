"""Transient, session-scoped requests to the file viewer."""

import asyncio

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field

from omnigent.runner.routing import RunnerRouter
from omnigent.runtime import session_stream
from omnigent.server.auth import LEVEL_EDIT, LEVEL_OWNER, AuthProvider
from omnigent.server.feature_flags import Feature
from omnigent.server.prompt_suggestions import PromptSuggestions
from omnigent.server.routes._auth_helpers import get_user_id, require_access_and_level
from omnigent.server.schemas import UiOpenFileEvent
from omnigent.stores import ConversationStore
from omnigent.stores.permission_store import PermissionStore
from omnigent.tools.builtins.ui import OpenFileRequest


class SuggestionRequest(BaseModel):
    reply_id: str = Field(min_length=1, max_length=256)


class OpenFileResponse(BaseModel):
    """Delivery to live streams is not an acknowledgement from a file viewer."""

    subscribers: int


def register_ui_routes(
    router: APIRouter,
    *,
    conversation_store: ConversationStore,
    runner_router: RunnerRouter | None = None,
    auth_provider: AuthProvider | None = None,
    permission_store: PermissionStore | None = None,
) -> None:
    """Register the agent-facing UI endpoint."""

    predictions = PromptSuggestions(conversation_store, runner_router)

    @router.post("/sessions/{session_id}/ui/prompt-suggestion", include_in_schema=False)
    async def suggest_prompt(
        request: Request, session_id: str, body: SuggestionRequest
    ) -> dict[str, str | None]:
        if not request.app.state.feature_flags.enabled(Feature.PROMPT_SUGGESTIONS):
            return {"text": None}
        access = await require_access_and_level(
            get_user_id(request, auth_provider),
            session_id,
            LEVEL_OWNER,
            permission_store,
            conversation_store,
        )
        conversation = access.conversation or await asyncio.to_thread(
            conversation_store.get_conversation, session_id
        )
        if conversation is None or conversation.parent_conversation_id:
            return {"text": None}
        text = await predictions.get(session_id, body.reply_id)
        return {
            "text": text
            if request.app.state.feature_flags.enabled(Feature.PROMPT_SUGGESTIONS)
            else None
        }

    @router.post(
        "/sessions/{session_id}/ui/open-file",
        status_code=202,
        response_model=OpenFileResponse,
    )
    async def open_file(
        request: Request, session_id: str, body: OpenFileRequest
    ) -> OpenFileResponse:
        """Ask current viewers to open a workspace-relative file.

        Requires session edit access. Requests are transient and never replayed.
        The subscriber count measures stream delivery, not successful display:
        background subscribers may ignore the request, and the viewer retains
        its normal filesystem permissions, error handling and unsaved-edit guard.
        """
        await require_access_and_level(
            get_user_id(request, auth_provider),
            session_id,
            LEVEL_EDIT,
            permission_store,
            conversation_store,
        )
        event = UiOpenFileEvent(type="ui.open_file", path=body.path)
        return OpenFileResponse(subscribers=session_stream.publish(session_id, event.model_dump()))
