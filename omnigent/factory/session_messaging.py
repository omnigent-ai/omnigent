"""Keep optional Factory peer-message checks behind the Factory boundary."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.instructions import fenced_data
from omnigent.factory.slack_trigger import factory_target
from omnigent.server.feature_flags import deployment_gate_enabled
from omnigent.stores.conversation_store import SCHEDULED_TASK_ORIGIN_LABEL_KEY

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
    forwarding_enabled: bool = True,
) -> ForwardingDestination | None:
    """Run the beta hook only when the server has a Factory runtime."""
    if (
        not forwarding_enabled
        or factory is None
        or not deployment_gate_enabled(factory.may_be_enabled, "factory")
    ):
        if source.labels.get(MANAGER_TARGET_LABEL):
            raise OmnigentError("Slack forwarding is not available", code=ErrorCode.FORBIDDEN)
        # Legacy managers acquire their target label only after the first validated forward.
        task_id = source.labels.get(SCHEDULED_TASK_ORIGIN_LABEL_KEY)
        task = tasks.get(task_id) if task_id and tasks is not None else None
        if task is not None and factory_target(task.prompt) is not None:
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
    forwarding_enabled: bool = True,
) -> str | None:
    """Validate a concrete destination after the messaging path resolves its alias."""
    destination = forwarding_destination(
        factory,
        tasks,
        source,
        input_available=input_available,
        forwarding_enabled=forwarding_enabled,
    )
    if destination is None:
        return None
    if destination.session_id != target_id:
        raise OmnigentError("Slack forwarding is not available", code=ErrorCode.FORBIDDEN)
    return destination.context


def link_context(project_id: str, binding_id: str, channel_id: str) -> str:
    """The trusted lines a forward through a Slack link begins with, before the fence."""
    return (
        f"Slack request for project {project_id}, binding {binding_id}, "
        f"channel {channel_id}.\n"
        "This request comes from a channel member, not the project owner."
    )


def came_through_link(text: str, project_id: str, binding_id: str) -> bool:
    """Whether a saved forward's text begins as one through this link does.

    The server writes the sending session (see ``orchestration_message``) and then
    :func:`link_context` before the channel member's fenced text. Only use this on an
    input known to be a validated forward, since any sender controls the rest.
    """
    return (
        re.match(
            r"\[Message from session [^\]\n]+\]\nSlack request for project "
            + re.escape(project_id)
            + ", binding "
            + re.escape(binding_id)
            + ", channel ",
            text,
        )
        is not None
    )


def forwarded_message(context: str, message: str) -> str:
    """Fence the manager's whole message, including its claimed metadata."""
    return f"{context}\n\n{fenced_data('SLACK_REQUEST', 'Slack channel member', message)}"
