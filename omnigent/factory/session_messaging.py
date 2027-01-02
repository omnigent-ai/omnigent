"""Keep optional Factory peer-message checks behind the Factory boundary."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from omnigent.errors import ErrorCode, OmnigentError, RateLimitedError

if TYPE_CHECKING:
    from omnigent.entities import Conversation
    from omnigent.factory.beta.slack_forwarding import RuleForward
    from omnigent.factory.connection_deliveries import ConnectionDelivery
    from omnigent.factory.managed_tasks import ConnectionProvider
    from omnigent.factory.notifications import DeliverTurn
    from omnigent.factory.runtime import FactoryRuntime
    from omnigent.stores.scheduled_task_store import ScheduledTaskStore

# Clients cannot change this label, even when Factory is disabled.
MANAGER_TARGET_LABEL = "omnigent.factory_slack_target"
FORWARDING_UNAVAILABLE = "Connection forwarding is not available"
#: The events route's answer to a replayed forward: a success that saves nothing new.
DUPLICATE_FORWARD_ANSWER: Mapping[str, bool] = MappingProxyType(
    {"queued": False, "duplicate": True}
)


@dataclass(frozen=True)
class ForwardingDestination:
    session_id: str
    context: str
    #: What the forward's connection-delivery notice names.
    delivery: ConnectionDelivery | None = None
    #: The forwarded message's key, noted once the forward is saved.
    replay: str | None = None
    #: A replay of a saved forward: answered as delivered, and nothing new is saved.
    duplicate: bool = False
    #: A rule watcher's forward, sent only as its receipt's turn.
    forward: RuleForward | None = None


#: One request's resolved rule forwards, by source session id.
ResolvedForwards = dict[str, ForwardingDestination]


def forwarding_destination(
    factory: FactoryRuntime | None,
    tasks: ScheduledTaskStore | None,
    source: Conversation,
    *,
    input_available: bool = True,
    message: object = None,
    resolved: ResolvedForwards | None = None,
) -> ForwardingDestination | None:
    """Run the beta hook only when the server has a Factory runtime.

    :param resolved: The request's resolved rule forwards, which its later checks reuse.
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
        resolved=resolved,
    )


def forwarding_context(
    factory: FactoryRuntime | None,
    tasks: ScheduledTaskStore | None,
    source: Conversation,
    target_id: str,
    *,
    input_available: bool = True,
    message: object = None,
    resolved: ResolvedForwards | None = None,
) -> ForwardingDestination | None:
    """Validate a concrete destination after the messaging path resolves its alias."""
    destination = forwarding_destination(
        factory,
        tasks,
        source,
        input_available=input_available,
        message=message,
        resolved=resolved,
    )
    if destination is None:
        return None
    if destination.session_id != target_id:
        raise OmnigentError(FORWARDING_UNAVAILABLE, code=ErrorCode.FORBIDDEN)
    return destination


def note_forward(factory: FactoryRuntime, destination: ForwardingDestination) -> None:
    """Note a saved forward through the beta hook, so a replay of it isn't saved again."""
    from omnigent.factory.beta.slack_forwarding import note_forward as note

    note(factory, destination)


async def forward_occurrence(
    factory: FactoryRuntime,
    deliver: DeliverTurn,
    owner_scope: Callable[[str | None], AbstractContextManager[object]],
    *,
    source_id: str,
    forward: RuleForward,
    message: object,
    level_cap: int | None,
    cap_kept: bool,
) -> dict[str, Any]:
    """Send a rule watcher's checked forward to the Lead as its receipt's turn, capped at
    *level_cap*.

    :param cap_kept: Whether the server's turn delivery keeps a turn's level cap.
    :raises RateLimitedError: When the project's receipt writes are rate limited, with the
        limit's wait. A failure to record a sent turn's answer leaves its receipt pending.
    """
    from omnigent.factory.beta.routes import STORE_FAILURES, raise_store_failure
    from omnigent.factory.beta.slack_forwarding import forward_occurrence as send
    from omnigent.factory.beta.store import BetaRateLimitError

    try:
        return await send(
            factory,
            deliver,
            owner_scope,
            source_id=source_id,
            forward=forward,
            message=message,
            level_cap=level_cap,
            cap_kept=cap_kept,
        )
    except BetaRateLimitError as exc:
        raise RateLimitedError(str(exc), retry_after_s=exc.retry_after_seconds) from exc
    except STORE_FAILURES as exc:
        raise_store_failure(exc)


def link_context(project_id: str, binding_id: str, channel_id: str) -> str:
    """The trusted lines a forward through a Slack link begins with, before the fence."""
    return (
        f"Slack request for project {project_id}, binding {binding_id}, "
        f"channel {channel_id}.\n"
        "This request comes from a channel member, not the project owner."
    )


def rule_context(
    provider: ConnectionProvider, project_id: str, rule_id: str, *, url: str | None = None
) -> str:
    """The trusted lines a rule watcher's forward begins with, before the fence.

    :param url: The item's link, built from the rule rather than taken from the forward.
    """
    item = f"\nItem: {url}" if url is not None else ""
    return (
        f"{provider.name} event for project {project_id}, connection {rule_id}.{item}\n"
        f"Its text comes from {provider.name}, not the project owner."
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
    """Fence the manager's message, including its claimed metadata, cut at the length a
    ticket quote is; the manager's forwards begin with the title and sender lines."""
    # The responder imports modules that import this one.
    from omnigent.factory.responder import fenced

    return f"{context}\n\n{fenced('SLACK_REQUEST', 'Slack channel member', message)}"
