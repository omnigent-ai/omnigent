"""In-process implementations of requests between the planes."""

import asyncio
from typing import Any

from omnigent.db.db_models import current_workspace_id, workspace_scope
from omnigent.planes.api import TurnDeliveryRequest, UserProjectsChangedRequest
from omnigent.server.startup_inputs import ManagedStartupInputs, deliver_turn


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


class InProcessUserProjectEvents:
    """Publish project-list refreshes on this process's session streams."""

    async def projects_changed(
        self, user_id: str | None, request: UserProjectsChangedRequest
    ) -> None:
        from omnigent.server.routes.sessions import announce_projects_changed

        with workspace_scope(request.workspace_id):
            announce_projects_changed(user_id)
