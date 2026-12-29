"""Keep optional Factory peer-message checks behind the Factory boundary."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.instructions import fenced_data

if TYPE_CHECKING:
    from omnigent.entities import Conversation
    from omnigent.factory.beta.connection_forwarding import ForwardRecord
    from omnigent.factory.beta.store import Doc
    from omnigent.factory.connection_deliveries import ConnectionDelivery
    from omnigent.factory.runtime import FactoryRuntime
    from omnigent.stores.scheduled_task_store import ScheduledTaskStore

    #: One request's rule reads before runner setup, by project and rule id; later checks
    #: read afresh.
    RuleReads = dict[tuple[str, str], Doc | None]

# Clients cannot change this label, even when Factory is disabled.
MANAGER_TARGET_LABEL = "omnigent.factory_slack_target"
FORWARDING_UNAVAILABLE = "Connection forwarding is not available"


@dataclass(frozen=True)
class ForwardingDestination:
    session_id: str
    context: str
    #: What the forward's connection-delivery notice names.
    delivery: ConnectionDelivery | None = None
    #: The whole forward the server rebuilt, its checked lines and then the sender's other
    #: text fenced; ``None`` fences the sender's message after *context*.
    text: str | None = None
    #: Written before the forward is sent and taken back if the send fails.
    record: ForwardRecord | None = None


def forwarding_destination(
    factory: FactoryRuntime | None,
    tasks: ScheduledTaskStore | None,
    source: Conversation,
    *,
    input_available: bool = True,
    message: str | None = None,
    rule_reads: RuleReads | None = None,
) -> ForwardingDestination | None:
    """Run the beta hook only when the server has a Factory runtime.

    :param message: The sender's text, which a connection rule's forward checks; ``None``
        only re-validates the sender.
    :param rule_reads: A connection rule read to share with the request's other checks.
    """
    if factory is None:
        if source.labels.get(MANAGER_TARGET_LABEL):
            raise OmnigentError(FORWARDING_UNAVAILABLE, code=ErrorCode.FORBIDDEN)
        return None
    from omnigent.factory.beta.slack_forwarding import forwarding_destination as destination

    return destination(
        factory,
        tasks,
        source,
        input_available=input_available,
        message=message,
        rule_reads=rule_reads,
    )


def forwarding_context(
    factory: FactoryRuntime | None,
    tasks: ScheduledTaskStore | None,
    source: Conversation,
    target_id: str,
    *,
    input_available: bool = True,
    message: str | None = None,
    rule_reads: RuleReads | None = None,
) -> ForwardingDestination | None:
    """Validate a concrete destination after the messaging path resolves its alias."""
    destination = forwarding_destination(
        factory,
        tasks,
        source,
        input_available=input_available,
        message=message,
        rule_reads=rule_reads,
    )
    if destination is None:
        return None
    if destination.session_id != target_id:
        raise OmnigentError(FORWARDING_UNAVAILABLE, code=ErrorCode.FORBIDDEN)
    return destination


def record_forward(factory: FactoryRuntime | None, destination: ForwardingDestination) -> None:
    """Record a connection forward before it's sent; other forwards record nothing.

    :raises OmnigentError: When the record can't be written, so the forward isn't sent.
    """
    if factory is None or destination.record is None:
        return
    from omnigent.factory.beta.connection_forwarding import record_forward as record

    record(factory, destination.record)


def undo_forward(factory: FactoryRuntime | None, destination: ForwardingDestination) -> None:
    """Take back a recorded connection forward whose send failed."""
    if factory is None or destination.record is None:
        return
    from omnigent.factory.beta.connection_forwarding import undo_forward as undo

    undo(factory, destination.record)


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
