"""Keep optional Factory peer-message checks behind the Factory boundary."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.instructions import fenced_data

if TYPE_CHECKING:
    from omnigent.entities import Conversation
    from omnigent.factory.runtime import FactoryRuntime
    from omnigent.stores.scheduled_task_store import ScheduledTaskStore

# Clients cannot change this label, even when Factory is disabled.
MANAGER_TARGET_LABEL = "omnigent.factory_slack_target"


@dataclass(frozen=True)
class ForwardingDestination:
    session_id: str
    context: str


def forwarding_destination(
    factory: FactoryRuntime | None,
    tasks: ScheduledTaskStore | None,
    source: Conversation,
    *,
    input_available: bool = True,
) -> ForwardingDestination | None:
    """Run the beta hook only when the server has a Factory runtime."""
    if factory is None:
        if source.labels.get(MANAGER_TARGET_LABEL):
            raise OmnigentError("Slack forwarding is not available", code=ErrorCode.FORBIDDEN)
        return None
    from omnigent.factory.beta.slack_forwarding import forwarding_destination as destination

    return destination(factory, tasks, source, input_available=input_available)


def forwarding_context(
    factory: FactoryRuntime | None,
    tasks: ScheduledTaskStore | None,
    source: Conversation,
    target_id: str,
    *,
    input_available: bool = True,
) -> str | None:
    """Validate a concrete destination after the messaging path resolves its alias."""
    destination = forwarding_destination(factory, tasks, source, input_available=input_available)
    if destination is None:
        return None
    if destination.session_id != target_id:
        raise OmnigentError("Slack forwarding is not available", code=ErrorCode.FORBIDDEN)
    return destination.context


def forwarded_message(context: str, message: str) -> str:
    """Fence the manager's whole message, including its claimed metadata."""
    return f"{context}\n\n{fenced_data('SLACK_REQUEST', 'Slack channel member', message)}"
