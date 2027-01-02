"""The CHECKED_THROUGH a Repair carries from a replaced watcher into its replacement's first run.

A watcher keeps its check time in its own session, which Repair replaces, so the connection's
document holds the last valid one until the replacement's first prompt names it.
"""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from omnigent.entities import MessageData
from omnigent.factory.beta.slack_recovery import (
    CHECKED_THROUGH_PATTERN,
    _text,
    validated_checkpoint,
)
from omnigent.factory.beta.store import held_claim

if TYPE_CHECKING:
    from omnigent.entities import ScheduledTask
    from omnigent.factory.managed_tasks import WatcherTarget
    from omnigent.factory.runtime import FactoryRuntime

# Slack links' documents already hold these keys, so every watcher's document uses them.
CHECKPOINT_FIELD = "slack_checked_through"
# The replacement whose first run may name the checkpoint; cleared once that run reads it.
CHECKPOINT_TASK_FIELD = "slack_checkpoint_task_id"
CHECKPOINT_RESIDUAL = (
    "Deliveries the replaced manager left uncertain (DELIVERY_PENDING) are not carried over; "
    "check the Lead's threads for them."
)


def carried_checkpoint(
    factory: FactoryRuntime, previous: ScheduledTask | None, stored: str | None, now: datetime
) -> str | None:
    """The replaced manager's last CHECKED_THROUGH when it is strict, not future, not early.

    The agent writes that value, so anything else is ignored and *stored* is kept.
    """
    if previous is None or previous.session_id is None or factory.conversation_store is None:
        return stored
    # Only the newest few messages are read; the manager's reply ends with its checkpoint.
    page = factory.conversation_store.list_items(
        previous.session_id, limit=5, order="desc", type="message"
    )
    for item in page.data:
        data = item.data
        if not isinstance(data, MessageData) or data.role != "assistant":
            continue
        found = CHECKED_THROUGH_PATTERN.findall(_text(data))
        if found:
            return validated_checkpoint(found[-1], stored, now)
    return stored


def clear_manager_checkpoint(factory: FactoryRuntime, target: WatcherTarget, task_id: str) -> None:
    """Stop naming the checkpoint once the replacement's first prompt was accepted."""
    factory.beta.update_claim_metadata(
        target.project_id,
        target.kind,
        target.connection_id,
        {CHECKPOINT_TASK_FIELD: None},
        claim_kind=held_claim(target.kind),
        expected_metadata={CHECKPOINT_TASK_FIELD: task_id},
    )
