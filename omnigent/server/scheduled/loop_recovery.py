"""Resolve loop operations through their durable conversation-side commit records."""

from __future__ import annotations

import asyncio
import logging

from omnigent.db.db_models import workspace_scope
from omnigent.db.utils import now_epoch
from omnigent.server.scheduled.schedule import timer_origin
from omnigent.stores.conversation_store import (
    LOOP_TIMER_SUPERSEDED_LABEL_KEY,
    ConversationStore,
    loop_operation_label_key,
)
from omnigent.stores.loop_operation_store import (
    LoopOperation,
    LoopOperationKind,
    LoopOperationPhase,
    LoopOperationStore,
)
from omnigent.stores.scheduled_task_store import ScheduledTaskStore

_logger = logging.getLogger(__name__)


async def settle_loop_arm(
    operation: LoopOperation,
    operations: LoopOperationStore,
    conversations: ConversationStore,
    tasks: ScheduledTaskStore,
) -> LoopOperation:
    """Fence an uncommitted arm or recover its committed result before retiring tasks."""
    key = loop_operation_label_key(operation.id)
    await asyncio.to_thread(
        conversations.replace_label_if, operation.session_id, key, expected=None, value="aborted"
    )
    labels = await asyncio.to_thread(conversations.get_labels, operation.session_id, (key,))
    outcome = labels.get(key, "aborted")
    committed = outcome.startswith("committed:")
    previous = outcome.removeprefix("committed:") or None if committed else None
    retire = previous if committed else operation.target_id
    if retire is not None:
        try:
            task = await asyncio.to_thread(tasks.get, retire)
            if (
                task is not None
                and task.session_id == operation.session_id
                and task.user_id == operation.user_id
                and task.kind == "timer"
                and timer_origin(task.name) == "loop"
            ):
                await asyncio.to_thread(tasks.delete, retire)
        except Exception:
            _logger.warning(
                "Loop task %s awaits retirement by its scheduler", retire, exc_info=True
            )
    result = await asyncio.to_thread(
        operations.transition,
        operation,
        LoopOperationPhase.COMMITTED if committed else LoopOperationPhase.ABORTED,
        previous_timer_id=previous,
    )
    if result is None:
        result = await asyncio.to_thread(operations.get, operation.id)
    if result is None:
        raise RuntimeError("Loop operation disappeared during recovery")
    return result


def announce_recovered_move(operation: LoopOperation) -> None:
    from omnigent.server.routes._sessions.helpers import (
        _announce_session_added,
        _publish_session_superseded,
    )

    _announce_session_added(operation.user_id, operation.target_id)
    _publish_session_superseded(
        operation.session_id,
        operation.target_id,
        reason="clear" if ":clear:" in (operation.marker or "") else "rewind",
    )


async def settle_session_move(
    operation: LoopOperation,
    operations: LoopOperationStore,
    conversations: ConversationStore,
) -> None:
    key = LOOP_TIMER_SUPERSEDED_LABEL_KEY
    labels = await asyncio.to_thread(conversations.get_labels, operation.session_id, (key,))
    marker = labels.get(key)
    if marker == operation.target_id:
        announce_recovered_move(operation)
        await asyncio.to_thread(operations.transition, operation, LoopOperationPhase.COMMITTED)
        return
    source, target = await asyncio.gather(
        asyncio.to_thread(conversations.get_conversation, operation.session_id),
        asyncio.to_thread(conversations.get_conversation, operation.target_id),
    )
    if (
        source is not None
        and target is not None
        and marker is None
        and operation.marker is not None
    ):
        if source.runner_id != operation.source_runner_id:
            raise RuntimeError("Session binding changed before move preparation")
        await asyncio.to_thread(
            conversations.replace_label_if, source.id, key, expected=None, value=operation.marker
        )
        labels = await asyncio.to_thread(conversations.get_labels, source.id, (key,))
        marker = labels.get(key)
    if source is None or marker is None or marker != operation.marker or target is None:
        if source is not None and marker == operation.marker:
            await asyncio.to_thread(
                conversations.replace_label_if,
                operation.session_id,
                key,
                expected=marker,
                value=None,
            )
        await asyncio.to_thread(operations.transition, operation, LoopOperationPhase.ABORTED)
        return
    if source.runner_id not in (None, operation.source_runner_id):
        raise RuntimeError("Session binding changed during loop move recovery")
    if source.runner_id is not None:
        await asyncio.to_thread(conversations.clear_runner_id, source.id, expected_runner=source)
    committed = await asyncio.to_thread(
        conversations.replace_label_if, source.id, key, expected=marker, value=target.id
    )
    if not committed:
        labels = await asyncio.to_thread(conversations.get_labels, source.id, (key,))
        if labels.get(key) != target.id:
            raise RuntimeError("Session marker changed during loop move recovery")
    announce_recovered_move(operation)
    await asyncio.to_thread(operations.transition, operation, LoopOperationPhase.COMMITTED)


async def roll_back_session_move(
    operation: LoopOperation,
    operations: LoopOperationStore,
    conversations: ConversationStore,
) -> None:
    if operation.marker is not None:
        await asyncio.to_thread(
            conversations.replace_label_if,
            operation.session_id,
            LOOP_TIMER_SUPERSEDED_LABEL_KEY,
            expected=operation.marker,
            value=None,
        )
    await conversations.delete_conversation(operation.target_id)
    await asyncio.to_thread(operations.transition, operation, LoopOperationPhase.ABORTED)


async def recover_loop_operations(
    operations: LoopOperationStore,
    conversations: ConversationStore,
    tasks: ScheduledTaskStore,
) -> None:
    """One bounded pass; leases make subsequent polls advance past failed candidates."""
    now = now_epoch()
    for phase in LoopOperationPhase:
        candidates = await asyncio.to_thread(operations.due, phase, now)
        for candidate in candidates:
            with workspace_scope(candidate.workspace_id):
                try:
                    operation = await asyncio.to_thread(operations.claim, candidate, now)
                    if operation is None:
                        continue
                    if phase in (LoopOperationPhase.COMMITTED, LoopOperationPhase.ABORTED):
                        if operation.kind == LoopOperationKind.ARM:
                            await asyncio.to_thread(
                                conversations.delete_label,
                                operation.session_id,
                                loop_operation_label_key(operation.id),
                            )
                        await asyncio.to_thread(operations.forget, operation)
                    elif operation.kind == LoopOperationKind.ARM:
                        await settle_loop_arm(operation, operations, conversations, tasks)
                    elif phase == LoopOperationPhase.ROLLING_BACK:
                        await roll_back_session_move(operation, operations, conversations)
                    else:
                        await settle_session_move(operation, operations, conversations)
                except Exception:
                    _logger.exception("Loop operation %s will retry", candidate.id)
