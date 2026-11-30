"""Recovery preserves a usable loop across independent databases and lost requests."""

import time
import uuid
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from omnigent.server.scheduled import loop_recovery
from omnigent.server.scheduled.dispatch_scheduler import StartupLease
from omnigent.server.scheduled.fire import ClaimedRunExecutor, FireDeps
from omnigent.server.scheduled.schedule import next_scheduled_time, timer_rule
from omnigent.stores.conversation_store import LoopOperationAbortedError, loop_timer_label_key
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.loop_operation_store import LoopOperationPhase
from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore


@pytest.mark.parametrize("recovery_first", [False, True])
def test_move_recovery_and_rollback_cannot_own_the_same_operation(
    db_uri: str, recovery_first: bool
) -> None:
    operations = SqlAlchemyScheduledTaskStore(db_uri).loop_operations
    target, source, runner = [uuid.uuid4().hex for _ in range(3)]
    operation = operations.create_move(target, source, None, runner, "pending")
    if recovery_first:
        claimed = operations.claim(operation, operation.next_attempt_at)
        assert claimed is not None
        assert operations.transition(operation, LoopOperationPhase.ROLLING_BACK) is None
    else:
        rollback = operations.transition(operation, LoopOperationPhase.ROLLING_BACK)
        assert rollback is not None
        assert operations.claim(operation, operation.next_attempt_at) is None


@pytest.mark.parametrize("separate_databases", [False, True])
@pytest.mark.parametrize("committed", [False, True])
async def test_loop_operation_recovers_after_request_disappears(
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    separate_databases: bool,
    committed: bool,
) -> None:
    conversations = SqlAlchemyConversationStore(
        db_uri, f"sqlite:///{tmp_path / 'conversations.db'}" if separate_databases else None
    )
    source = conversations.create_conversation(agent_id=uuid.uuid4().hex)
    tasks = SqlAlchemyScheduledTaskStore(db_uri)
    tasks.configure_dispatch(True)
    now = int(time.time())
    old_id, new_id, request_id = [uuid.uuid4().hex for _ in range(3)]
    for timer_id, request in ((old_id, None), (new_id, request_id)):
        tasks.create(
            timer_id,
            "Loop: check CI",
            "check CI",
            timer_rule(120, repeat=True),
            None,
            source.agent_id,
            "UTC",
            session_mode="continue",
            session_id=source.id,
            first_run_at=now + 120,
            kind="timer",
            schedule_anchor=now,
            loop_request_id=request,
        )
    conversations.arm_loop(source.id, None, old_id)
    operation = tasks.loop_operations.get(new_id)
    assert operation is not None
    dispatch = AsyncMock()
    executor = ClaimedRunExecutor(
        FireDeps(tasks, None, conversations, None, None, None), launch_dispatch=dispatch
    )

    async def fire(timer_id: str) -> None:
        task = tasks.get(timer_id)
        assert task is not None and task.next_run_at is not None
        at = task.next_run_at
        run = tasks.claim_scheduled_run(
            task, now=at, next_run_at=next_scheduled_time(task, at), host_id=None, lease_seconds=60
        )
        assert run is not None
        await executor.fire(task, StartupLease(tasks, run, now=lambda: at, lease_seconds=60))

    # The task can become due before its arm commits; it must survive this tick.
    await fire(new_id)
    dispatch.assert_not_awaited()
    assert tasks.get(new_id) is not None
    if committed:
        conversations.arm_loop(source.id, None, new_id, deadline=operation.deadline)
    monkeypatch.setattr(loop_recovery, "now_epoch", lambda: operation.deadline + 1)
    # Recreate the stores to model recovery by a fresh server process.
    restarted = SqlAlchemyScheduledTaskStore(db_uri)
    await loop_recovery.recover_loop_operations(
        restarted.loop_operations, conversations, restarted
    )
    resolved = restarted.loop_operations.by_request(request_id)
    assert resolved is not None
    assert resolved.phase == (
        LoopOperationPhase.COMMITTED if committed else LoopOperationPhase.ABORTED
    )
    active = new_id if committed else old_id
    assert conversations.get_labels(source.id, (loop_timer_label_key(None),)) == {
        loop_timer_label_key(None): active
    }
    assert tasks.get(old_id if committed else new_id) is None
    await fire(active)
    dispatch.assert_awaited_once()
    # A delayed original worker cannot resurrect an operation recovery aborted.
    if not committed:
        with pytest.raises(LoopOperationAbortedError):
            conversations.arm_loop(source.id, None, new_id, deadline=operation.deadline)
