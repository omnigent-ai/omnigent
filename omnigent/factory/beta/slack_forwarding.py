"""Validate a connection's watcher before its forward reaches the Lead.

The target lives in the scheduled task's existing trigger header. Losing either
side of the association stops delivery until the owner repairs the connection.
A Slack link's forward then takes ordinary peer-message delivery; a rule's is
accepted as a receipt and sent as that receipt's turn.
"""

from __future__ import annotations

import asyncio
import logging
import re
import uuid
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, NoReturn

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.beta.connection_rules import (
    ConnectionRule,
    ConnectionRuleUnreadableError,
    parse_first_line,
    parse_status_line,
    read_connection_rule,
)
from omnigent.factory.beta.receipt_delivery import deliver_receipt
from omnigent.factory.beta.reply_settings import (
    REPLIES_OFF,
    bot_reply_instructions,
    reply_settings,
)
from omnigent.factory.beta.store import require_decoded_limit
from omnigent.factory.beta.watcher_health import WATCH_STATUS_FIELD
from omnigent.factory.connection_deliveries import ConnectionDelivery
from omnigent.factory.connection_ids import WatchStatus
from omnigent.factory.identities import router_identity
from omnigent.factory.identity_store import IDENTITY_PAGE_MAX, ProjectIdentity
from omnigent.factory.instructions import fenced_data
from omnigent.factory.managed_tasks import (
    PROVIDERS,
    SLACK,
    document_provider,
    managed_task_run_allowed,
    watcher_target,
)
from omnigent.factory.project_settings import factory_enabled
from omnigent.factory.session_messaging import (
    FORWARDING_UNAVAILABLE,
    MANAGER_TARGET_LABEL,
    ForwardingDestination,
    link_context,
    rule_context,
)
from omnigent.factory.team import project_team
from omnigent.server.session_orchestration import session_message_from, session_message_text
from omnigent.stores.conversation_store import SCHEDULED_TASK_ORIGIN_LABEL_KEY

if TYPE_CHECKING:
    from omnigent.entities import Conversation, Project
    from omnigent.factory.notifications import DeliverTurn
    from omnigent.factory.runtime import FactoryRuntime
    from omnigent.factory.session_messaging import ResolvedForwards
    from omnigent.stores.scheduled_task_store import ScheduledTaskStore

_logger = logging.getLogger(__name__)
#: Why a forward is refused for now when the deployment can't say whether its project is a team.
TEAM_UNREADABLE = "This project's team can't be read now; retry on a later poll"
FORWARD_KIND = "slack_forward"
#: A forward's first line, its title: the link's channel, then the message's timestamp.
_TITLE = re.compile(r"Slack ([CG][A-Z0-9]{2,30}) ([0-9]{10}\.[0-9]{6})")

ROUTER_UNAVAILABLE = "The project router cannot take input now; retry on a later poll"
UNRECOGNIZED_FIRST_LINE = (
    "The forward's first line doesn't name an item this connection watches; send the line "
    "the watcher's instructions give"
)
ALREADY_FORWARDED = "This item was already forwarded; the server recorded it before"
WAKE_LIMIT = "The project's Lead took its limit of forwarded items this hour."
TOO_LARGE = "This item's record is too large to forward"


async def drop_queued_forwards(app: Any, project: Project, binding_id: str) -> int:
    """Ask the session plane to drop the Lead's queued forwards through a removed link.

    The Lead session is resolved here, on the project plane. Forwards that a claim has
    taken, forwards through other links, forwards waiting in an earlier Lead session and
    one saved after the session plane reads its queue still run.

    :returns: How many forwards were dropped; ``0`` when the deployment's session plane
        can't withdraw them, which is logged.
    """
    import asyncio

    from omnigent.db.db_models import current_workspace_id

    withdraw = getattr(getattr(app.state, "turn_delivery", None), "withdraw_forwards", None)
    if withdraw is None:
        _logger.warning("The session plane can't withdraw queued forwards; skipped")
        return 0
    factory = app.state.factory

    def lead() -> Conversation | None:
        identity = project_router(factory, project)
        return factory.live_identity_session(project, identity) if identity is not None else None

    router = await asyncio.to_thread(lead)
    if router is None:
        return 0
    return await withdraw(router.id, current_workspace_id(), project.id, binding_id)


def project_router(factory: FactoryRuntime, project: Project) -> ProjectIdentity | None:
    """Resolve the effective router from one bounded identity read."""
    identities = factory.identities.list_identities(project.id, limit=IDENTITY_PAGE_MAX).items
    # The Lead row witnesses owner opt-in, even when another role is the router.
    if not any(item.is_lead for item in identities):
        return None
    selected = router_identity(factory, project, identities)
    return next((item for item in identities if item.id == selected), None)


def forwarding_destination(
    factory: FactoryRuntime | None,
    tasks: ScheduledTaskStore | None,
    source: Conversation,
    *,
    input_available: bool = True,
    message: object = None,
    resolved: ResolvedForwards | None = None,
) -> ForwardingDestination | None:
    """Trusted context for a verified source, or None for an ordinary sender.

    The source is already authenticated by ordinary session orchestration. No
    scheduled-task label means no added read, even with Factory enabled. A rule
    watcher's destination carries its :class:`RuleForward`, which reaches the Lead
    only through :func:`forward_occurrence`.

    :param message: The forward's text. When its first line is its title, a message
        already saved through this link is marked as a duplicate.
    :param resolved: The request's resolved rule forwards. A rule forward resolved earlier in
        the request is reused without another read, and a newly resolved one is added.
    """
    from omnigent.factory.beta.slack_link import claimed_binding, record

    task_id = source.labels.get(SCHEDULED_TASK_ORIGIN_LABEL_KEY)
    if not task_id:
        if source.labels.get(MANAGER_TARGET_LABEL):
            raise OmnigentError(FORWARDING_UNAVAILABLE, code=ErrorCode.FORBIDDEN)
        return None
    if resolved is not None and input_available and source.id in resolved:
        return resolved[source.id]
    marked = source.labels.get(MANAGER_TARGET_LABEL)
    if marked and (factory is None or not factory.may_be_enabled() or not factory.beta_ready()):
        raise OmnigentError(FORWARDING_UNAVAILABLE, code=ErrorCode.FORBIDDEN)
    # Read only the core task while the deployment gate is closed. Generic
    # scheduled sessions still use ordinary messaging in that case.
    task = tasks.get(task_id) if tasks is not None else None
    target = watcher_target(task.prompt) if task is not None else None
    if target is None and not marked:
        return None

    def refuse() -> NoReturn:
        raise OmnigentError(FORWARDING_UNAVAILABLE, code=ErrorCode.FORBIDDEN)

    if factory is None or not factory.may_be_enabled() or not factory.beta_ready():
        refuse()
    assert factory is not None
    if (
        task is None
        or target is None
        or task.state != "active"
        or task.kind != "automation"
        # A team's watcher forwards nothing as a person.
        or task.owner_team is not None
        or task.session_mode != "continue"
        or task.project_id is not None
        or source.project_id is not None
        or task.session_id != source.id
        or (marked is not None and marked != f"{target.project_id}:{target.connection_id}")
    ):
        refuse()
    assert task is not None and target is not None
    project_id, connection_id = target.project_id, target.connection_id
    project = factory.project(project_id, refresh_gate=False)
    if (
        project is None
        or not factory.enabled_for(project.user_id)
        or not factory_enabled(project.config)
    ):
        refuse()
    assert project is not None
    from omnigent.factory.beta.slack_manager import watcher_configuration
    from omnigent.factory.beta.watcher_health import watcher_matches
    from omnigent.factory.beta.watcher_ownership import watcher_owned
    from omnigent.factory.managed_tasks import WatcherTarget
    from omnigent.server.auth import RESERVED_USER_LOCAL
    from omnigent.server.routes.scheduled_task_permissions import has_scheduled_task_grants
    from omnigent.server.session_orchestration import require_owned_session

    rule: ConnectionRule | None = None
    if target.kind == "slack_binding":
        # These are the only beta reads on a missing binding or stolen claim.
        payload = claimed_binding(factory.beta, project.id, connection_id, task.id)
    else:
        payload = _current_rule(factory, project.id, connection_id, task.id)
        rule = _readable_rule(payload)
        if rule is None:
            refuse()
        assert rule is not None
        if not PROVIDERS[rule.provider].live:
            refuse()
    if payload is None:
        refuse()
    assert payload is not None
    watcher = WatcherTarget(project.id, connection_id, target.kind)
    built = watcher_configuration(watcher, payload)
    provider = document_provider(target.kind, payload)
    if (
        built is None
        or provider is None
        or not watcher_owned(provider, payload, task)
        or not watcher_matches(task, watcher, canonical=built[1])
    ):
        refuse()
    assert provider is not None
    conversations = factory.conversation_store
    if conversations is None:
        refuse()
    assert conversations is not None
    permissions = factory.slack_manager_permissions
    if has_scheduled_task_grants(permissions, task.id):
        refuse()
    if permissions is not None:
        require_owned_session(
            source.id,
            task.user_id or RESERVED_USER_LOCAL,
            conversations,
            permissions,
            private=True,
            owner_private=True,
        )
    elif task.user_id is not None:
        refuse()
    identity = project_router(factory, project)
    router = factory.live_identity_session(project, identity) if identity is not None else None
    instructions: str | None = None
    replay: str | None = None
    if rule is None:
        channel_id = payload["channel_id"]
        try:
            if router is None or not input_available:
                raise OmnigentError(ROUTER_UNAVAILABLE, code=ErrorCode.FACTORY_ROUTER_UNAVAILABLE)
            try:
                team = project_team(factory, project)
            except Exception:
                # The watcher retries a refusal on later polls, but drops an unconfirmed send.
                _logger.exception(
                    "Couldn't read project %s's team for a Slack forward", project.id
                )
                raise OmnigentError(
                    TEAM_UNREADABLE, code=ErrorCode.FACTORY_ROUTER_UNAVAILABLE
                ) from None
            reply = reply_settings(SLACK, payload, team=team)
            # Quick answers skip the slot, so a team project without @omni refuses the forward.
            instructions = REPLIES_OFF
            if reply.allow_lead_reply:
                instructions = bot_reply_instructions(factory, team, router, channel_id, reply)
        except OmnigentError as refusal:
            record(factory.beta, project.id, "forwarding_refused", code=refusal.code)
            raise
        title = _TITLE.fullmatch(message.partition("\n")[0]) if isinstance(message, str) else None
        replay = f"{connection_id}:{title[2]}" if title and title[1] == channel_id else None
        if replay and factory.beta.get_doc_after_gate(project.id, FORWARD_KIND, replay):
            return ForwardingDestination(router.id, "", duplicate=True)
    elif router is None or not input_available:
        raise OmnigentError(ROUTER_UNAVAILABLE, code=ErrorCode.FACTORY_ROUTER_UNAVAILABLE)
    assert router is not None
    if marked is None:
        # The connection read above names this task, so its session may take the label.
        conversations.set_labels(
            source.id, {MANAGER_TARGET_LABEL: f"{project_id}:{connection_id}"}
        )
        if rule is None:
            record(
                factory.beta,
                project.id,
                "manager_associated",
                actor=task.user_id,
                binding_id=connection_id,
                manager_task_id=task.id,
            )
    if rule is not None:
        destination = ForwardingDestination(
            router.id,
            rule_context(provider, project.id, rule.id),
            forward=RuleForward(rule, task.id, router.id),
        )
        if resolved is not None:
            resolved[source.id] = destination
        return destination
    # Only validated ids from the binding belong outside the untrusted fence.
    context = link_context(project.id, connection_id, payload["channel_id"])
    if instructions:
        context += "\n" + instructions
    delivery = ConnectionDelivery(
        SLACK.source,
        str(payload.get("team_id") or ""),
        connection_id,
        project.id,
        uuid.uuid4().hex,
    )
    return ForwardingDestination(router.id, context, delivery, replay)


def note_forward(factory: FactoryRuntime, destination: ForwardingDestination) -> None:
    """Note a saved forward's message, so a replay of it is answered as a duplicate."""
    if destination.replay is None or destination.delivery is None:
        return
    project_id = destination.delivery.project_id
    try:
        factory.beta.put_doc(project_id, FORWARD_KIND, destination.replay, {"v": 1})
    except Exception:
        # The forward is saved, so a failed note only lets a replay through.
        _logger.exception("Couldn't note a Slack forward for project %s", project_id)


def _current_rule(
    factory: FactoryRuntime, project_id: str, rule_id: str, task_id: str
) -> dict[str, Any] | None:
    """The rule *task_id* still runs as the active watcher of, from one primary-key read."""
    doc = factory.beta.get_doc_after_gate(project_id, "connection_rule", rule_id)
    if doc is None or not managed_task_run_allowed(doc.payload, task_id):
        return None
    return doc.payload


def _readable_rule(payload: dict[str, Any] | None) -> ConnectionRule | None:
    if payload is None:
        return None
    try:
        return read_connection_rule(payload)
    except ConnectionRuleUnreadableError:
        return None


def _record_status(factory: FactoryRuntime, forward: RuleForward, status: WatchStatus) -> bool:
    """Keep the read status the rule's watcher reports, only while the rule still names its
    task, active and outside an operation; an unchanged one writes nothing. False otherwise."""
    rule, task_id = forward.rule, forward.task_id
    reported = {"task_id": task_id, "status": status}
    if rule.extra.get(WATCH_STATUS_FIELD) == reported:
        return True

    def change(current: dict[str, Any]) -> dict[str, Any] | None:
        if current.get(WATCH_STATUS_FIELD) == reported:
            return None
        changed = {**current, WATCH_STATUS_FIELD: reported}
        require_decoded_limit("connection_rule", changed, label="A connection rule")
        return changed

    stored = factory.beta.update_doc(
        rule.project_id,
        "connection_rule",
        rule.id,
        change,
        matches=lambda current: managed_task_run_allowed(current, task_id),
        return_payload=True,
    )
    return stored is not None


@dataclass(frozen=True)
class RuleForward:
    """A rule watcher's checked forward, which reaches the Lead only as its receipt's turn."""

    rule: ConnectionRule
    task_id: str
    #: The router session it was resolved to, which a new receipt's turn goes to.
    session_id: str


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
    """Accept a rule watcher's forward as its occurrence's receipt, then send that receipt
    to the Lead as one turn, capped at *level_cap* like any forwarded input.

    The message's size is checked before anything reads it. Its first line must name an
    item the rule watches, and the rest stays fenced as untrusted data. A forward the Lead
    couldn't take yet keeps its receipt pending, and the next forward of the same item
    retries it.

    :param cap_kept: Whether the server's turn delivery keeps a turn's level cap. Where it
        can't, a capped forward is refused before it is accepted: no receipt is written, and
        the watcher keeps the item pending to retry.
    :returns: The events route's acknowledgement, once the Lead's session took the turn.
    :raises OmnigentError: When the forward is refused; nothing was sent then.
    """
    text = session_message_text(message)
    rule = forward.rule
    first = text.partition("\n")[0]
    status = parse_status_line(rule, first)
    if status is not None:
        # A status line reaches no one: it only changes how Connections shows the watcher.
        if not await asyncio.to_thread(_record_status, factory, forward, status):
            raise OmnigentError(FORWARDING_UNAVAILABLE, code=ErrorCode.FORBIDDEN)
        return {"queued": False, "status": status}
    occurrence = parse_first_line(rule, first)
    if occurrence is None:
        raise OmnigentError(UNRECOGNIZED_FIRST_LINE, code=ErrorCode.INVALID_INPUT)
    if level_cap is not None and not cap_kept:
        raise OmnigentError(FORWARDING_UNAVAILABLE, code=ErrorCode.FORBIDDEN)
    accepted = await asyncio.to_thread(
        factory.beta.accept_forwarded,
        rule,
        forward.task_id,
        occurrence,
        target_session_id=forward.session_id,
    )
    # Rule prompts treat only a duplicate refusal as final; other refusals, including
    # factory_router_unavailable (also 409), stay retryable.
    if accepted.duplicate:
        raise OmnigentError(ALREADY_FORWARDED, code=ErrorCode.CONFLICT)
    if accepted.retry_after is not None:
        raise OmnigentError(
            f"{WAKE_LIMIT} Retry in {accepted.retry_after} seconds.",
            code=ErrorCode.FACTORY_ROUTER_UNAVAILABLE,
        )
    if accepted.backlog_full:
        raise OmnigentError(ROUTER_UNAVAILABLE, code=ErrorCode.FACTORY_ROUTER_UNAVAILABLE)
    if accepted.dropped:
        raise OmnigentError(TOO_LARGE, code=ErrorCode.INVALID_INPUT)
    if accepted.receipt is None:
        raise OmnigentError(FORWARDING_UNAVAILABLE, code=ErrorCode.FORBIDDEN)
    provider = PROVIDERS[rule.provider]
    context = rule_context(provider, rule.project_id, rule.id, url=occurrence.url)
    fenced = fenced_data("CONNECTION_EVENT", f"{provider.name} content", text)
    delivered = await deliver_receipt(
        factory,
        deliver,
        owner_scope,
        rule.project_id,
        accepted.receipt,
        session_message_from(source_id, f"{context}\n\n{fenced}"),
        level_cap=level_cap,
    )
    if delivered.state == "delivered":
        return {"queued": True}
    if delivered.state == "pending":
        raise OmnigentError(ROUTER_UNAVAILABLE, code=ErrorCode.FACTORY_ROUTER_UNAVAILABLE)
    raise OmnigentError(FORWARDING_UNAVAILABLE, code=ErrorCode.FORBIDDEN)
