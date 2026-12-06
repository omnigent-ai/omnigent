"""In-process implementations of requests between the planes."""

import asyncio
from typing import TYPE_CHECKING, Any

from omnigent.db.db_models import current_workspace_id, workspace_scope
from omnigent.planes.api import SessionEventsRequest, TurnDeliveryRequest
from omnigent.server.startup_inputs import ManagedStartupInputs, deliver_turn

if TYPE_CHECKING:
    from omnigent.factory.runtime import FactoryRuntime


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


class InProcessSessionEvents:
    """Apply a batch through the same callbacks as the local session hooks.

    All mode continues to call those hooks directly, without a queue or conversion.
    This receiver is also shared by the later internal HTTP handler.
    """

    def __init__(self, runtime: "FactoryRuntime") -> None:
        self._runtime = runtime

    def ready(self) -> bool:
        return True

    async def probe(self, project_id: str) -> None:
        pass

    async def send(self, project_id: str, request: "SessionEventsRequest") -> None:
        with workspace_scope(request.workspace_id):
            if await asyncio.to_thread(self._runtime.session_events_open, project_id):
                await asyncio.to_thread(self._send, project_id, request)

    def _send(self, project_id: str, request: "SessionEventsRequest") -> None:
        from datetime import date

        from omnigent.db.account_authority import account_authority_scope, account_generation
        from omnigent.entities import Conversation
        from omnigent.factory.runtime import SessionCostDelta, SessionTurnEnd

        with workspace_scope(request.workspace_id):
            for event in request.events:
                if event.kind == "lifecycle":
                    # Board displays currently read live state; there is no display cache.
                    continue
                with account_authority_scope(
                    event.owner_id,
                    account_generation(event.owner_id) if event.owner_id else None,
                ):
                    conversation = Conversation(
                        id=event.session_id,
                        root_conversation_id=(
                            event.root_session_id if event.kind == "cost" else event.session_id
                        ),
                        project_id=project_id,
                        created_at=(
                            event.session_created_at
                            if event.session_created_at is not None
                            else event.at
                        )
                        if event.kind == "turn_ended"
                        else 0,
                        updated_at=event.at if event.kind == "turn_ended" else 0,
                        next_position=event.boundary if event.kind == "turn_ended" else None,
                    )
                    if event.kind == "turn_ended":
                        self._runtime._run_hooks(
                            self._runtime._turn_callbacks,
                            SessionTurnEnd(conversation, event.owner_id, event.status),
                        )
                    else:
                        self._runtime._run_hooks(
                            self._runtime._cost_callbacks,
                            SessionCostDelta(
                                conversation,
                                event.owner_id,
                                event.micro_usd / 1_000_000,
                                day=(event.day - date(1970, 1, 1)).days,
                                micro_usd=event.micro_usd,
                            ),
                        )
