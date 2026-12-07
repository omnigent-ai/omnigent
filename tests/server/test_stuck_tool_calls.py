"""Silent tool calls keep one durable alert, clear on progress, and respect Factory gates."""

import time
import uuid
from types import SimpleNamespace

import pytest

from omnigent.db.db_models import workspace_scope
from omnigent.entities import FunctionCallData, MessageData, NewConversationItem
from omnigent.factory.identity_store import LEAD_IDENTITY_UUID
from omnigent.factory.runtime import FactoryRuntime
from omnigent.factory.share_provider import SqlProjectShareProvider
from omnigent.planes.inprocess import InProcessTurnDelivery
from omnigent.server.feature_flags import resolve_feature_flags
from omnigent.server.host_registry import HostRegistry
from omnigent.server.startup_inputs import ManagedStartupInputs
from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests._helpers.statements import recorded_statements


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario",
    [
        "alert",
        "restart",
        "receipt-retry",
        "progress",
        "stopped",
        "Task",
        "Agent",
        "SubagentHandback",
        "functions.spawn_agent",
        "functions.wait_agent",
        "outside-project",
        "factory-off",
    ],
)
async def test_stuck_tool_call_grid(db_uri: str, scenario: str) -> None:
    # Real queues expose restart duplicates and quiet flag-off queries that code review can miss.
    from omnigent.factory.stuck_tool_calls import StuckToolCallCheck

    stores = SqlAlchemyConversationStore(db_uri)
    projects = SqlAlchemyProjectStore(db_uri)
    enabled = scenario != "factory-off"
    factory = FactoryRuntime(
        db_uri,
        enabled_for=lambda _: enabled,
        may_be_enabled=lambda: enabled,
        access_provider=SqlProjectShareProvider(db_uri),
        conversation_store=stores,
        project_store=projects,
    )
    inputs = ManagedStartupInputs(stores, HostRegistry())
    app = SimpleNamespace(
        state=SimpleNamespace(
            host_sharded=True,
            feature_flags=resolve_feature_flags({"OMNIGENT_FEATURES": "factory"}),
        )
    )
    delivery = InProcessTurnDelivery(app, inputs)
    now = [time.time()]
    try:
        # Reusing IDs across two workspaces checks that labels and receipts stay scoped.
        project_id, router_id, worker_id = (uuid.uuid4().hex for _ in range(3))
        for workspace in (0, 41):
            with workspace_scope(workspace):
                projects.create(project_id, "Tool monitoring", None)
                factory.settings.update(project_id, actor_user_id=None, changes={"enabled": True})
                router = stores.create_conversation(
                    conversation_id=router_id,
                    project_id=project_id,
                    agent_id=uuid.uuid4().hex,
                    runner_id=f"router-{workspace}",
                    labels={PROJECT_IDENTITY_LABEL_KEY: LEAD_IDENTITY_UUID},
                )
                stores.touch_runner_liveness([router.runner_id], int(time.time()))
                factory.identities.set_active_session(project_id, LEAD_IDENTITY_UUID, router.id)
                worker = stores.create_conversation(
                    conversation_id=worker_id,
                    project_id=None if scenario == "outside-project" else project_id,
                )
                stores.set_session_live_status(worker.id, "running")
                name = (
                    scenario
                    if scenario
                    in {
                        "Task",
                        "Agent",
                        "SubagentHandback",
                        "functions.spawn_agent",
                        "functions.wait_agent",
                    }
                    else "Bash"
                )
                stores.append(
                    worker.id,
                    [
                        NewConversationItem(
                            type="function_call",
                            response_id="turn",
                            data=FunctionCallData(
                                agent="worker",
                                name=name,
                                arguments='{"command": "cat"}',
                                call_id="call",
                            ),
                        )
                    ],
                )
        check = StuckToolCallCheck(factory, stores, delivery, clock=lambda: now[0])
        await check.check_once()
        with workspace_scope(0):
            assert "omnigent.stuck" not in stores.get_conversation(worker_id).labels
        now[0] += 20 * 60 + 1
        with recorded_statements(db_uri) as statements:
            await check.check_once()
        if scenario == "factory-off":
            assert statements == []
        excluded = scenario in {
            "Task",
            "Agent",
            "SubagentHandback",
            "functions.spawn_agent",
            "functions.wait_agent",
            "outside-project",
            "factory-off",
        }
        for workspace in (0, 41):
            with workspace_scope(workspace):
                labels = stores.get_conversation(worker_id).labels
                pending = stores.list_pending_inputs(router_id)
                assert ("omnigent.stuck" in labels) is not excluded
                assert len(pending) == (0 if excluded else 1)
                if not excluded:
                    assert "Bash `cat`" in labels["omnigent.stuck"]
                    assert worker_id in str(pending[0].data)
                    assert "sys_session_interrupt" in str(pending[0].data)
        if scenario in {"restart", "receipt-retry"}:
            if scenario == "receipt-retry":
                for workspace in (0, 41):
                    with workspace_scope(workspace):
                        stores.delete_label(worker_id, "omnigent.stuck.notified")
            # Reopen stores and lose all checker memory, as a new server does.
            stores = SqlAlchemyConversationStore(db_uri)
            delivery = InProcessTurnDelivery(app, ManagedStartupInputs(stores, HostRegistry()))
            check = StuckToolCallCheck(factory, stores, delivery, clock=lambda: now[0])
        if scenario in {"progress", "stopped"}:
            for workspace in (0, 41):
                with workspace_scope(workspace):
                    if scenario == "stopped":
                        stores.set_session_live_status(worker_id, "idle")
                    else:
                        stores.append(
                            worker_id,
                            [
                                NewConversationItem(
                                    type="message",
                                    response_id="turn",
                                    data=MessageData(
                                        role="assistant",
                                        agent="worker",
                                        content=[{"type": "output_text", "text": "done"}],
                                    ),
                                )
                            ],
                        )
        now[0] += 20 * 60
        await check.check_once()
        for workspace in (0, 41):
            with workspace_scope(workspace):
                labels = stores.get_conversation(worker_id).labels
                assert ("omnigent.stuck" in labels) is (
                    not excluded and scenario not in {"progress", "stopped"}
                )
                assert len(stores.list_pending_inputs(router_id)) == (0 if excluded else 1)
    finally:
        await inputs.shutdown()
        factory.close()
