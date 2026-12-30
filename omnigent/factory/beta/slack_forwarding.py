"""Validate an associated Slack manager before ordinary peer-message delivery.

The target lives in the scheduled task's existing trigger header. Losing either
side of the association stops delivery until the owner repairs the link.
"""

from __future__ import annotations

import logging
import re
import uuid
from typing import TYPE_CHECKING, Any

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.beta.reply_settings import (
    REPLIES_OFF,
    bot_reply_instructions,
    reply_settings,
)
from omnigent.factory.connection_deliveries import ConnectionDelivery
from omnigent.factory.identities import router_identity
from omnigent.factory.identity_store import IDENTITY_PAGE_MAX, ProjectIdentity
from omnigent.factory.managed_tasks import SLACK, watcher_target
from omnigent.factory.project_settings import factory_enabled
from omnigent.factory.session_messaging import (
    MANAGER_TARGET_LABEL,
    ForwardingDestination,
    link_context,
)
from omnigent.factory.team import factory_team
from omnigent.stores.conversation_store import SCHEDULED_TASK_ORIGIN_LABEL_KEY

if TYPE_CHECKING:
    from omnigent.entities import Conversation, Project
    from omnigent.factory.runtime import FactoryRuntime
    from omnigent.stores.scheduled_task_store import ScheduledTaskStore

_logger = logging.getLogger(__name__)
#: Why a forward is refused for now when the deployment can't say whether its project is a team.
TEAM_UNREADABLE = "This project's team can't be read now; retry on a later poll"
ALREADY_FORWARDED = "This message was already forwarded; the server recorded it before"
FORWARD_KIND = "slack_forward"
#: A forward's first line, its title: the link's channel, then the message's timestamp.
_TITLE = re.compile(r"Slack ([CG][A-Z0-9]{2,30}) ([0-9]{10}\.[0-9]{6})")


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
) -> ForwardingDestination | None:
    """Trusted context for a verified source, or None for an ordinary sender.

    The source is already authenticated by ordinary session orchestration. No
    scheduled-task label means no added read, even with Factory enabled.

    :param message: The forward's text. When its first line is its title, a message
        already saved through this link is refused as a duplicate.
    """
    from omnigent.factory.beta.slack_link import claimed_binding, record

    task_id = source.labels.get(SCHEDULED_TASK_ORIGIN_LABEL_KEY)
    if not task_id:
        if source.labels.get(MANAGER_TARGET_LABEL):
            raise OmnigentError("Slack forwarding is not available", code=ErrorCode.FORBIDDEN)
        return None
    marked = source.labels.get(MANAGER_TARGET_LABEL)
    if marked and (factory is None or not factory.may_be_enabled() or not factory.beta_ready()):
        raise OmnigentError("Slack forwarding is not available", code=ErrorCode.FORBIDDEN)
    # Read only the core task while the deployment gate is closed. Generic
    # scheduled sessions still use ordinary messaging in that case.
    task = tasks.get(task_id) if tasks is not None else None
    target = watcher_target(task.prompt) if task is not None else None
    if target is None and not marked:
        return None

    def refuse() -> None:
        raise OmnigentError("Slack forwarding is not available", code=ErrorCode.FORBIDDEN)

    if factory is None or not factory.may_be_enabled() or not factory.beta_ready():
        refuse()
    assert factory is not None
    if (
        task is None
        or target is None
        or task.state != "active"
        or task.kind != "automation"
        or task.session_mode != "continue"
        or task.project_id is not None
        or source.project_id is not None
        or task.session_id != source.id
        or target.kind != "slack_binding"
        or (marked is not None and marked != f"{target.project_id}:{target.connection_id}")
    ):
        refuse()
    assert task is not None and target is not None
    project_id, binding_id = target.project_id, target.connection_id
    project = factory.project(project_id, refresh_gate=False)
    if (
        project is None
        or not factory.enabled_for(project.user_id)
        or not factory_enabled(project.config)
    ):
        refuse()
    assert project is not None
    # These are the only beta reads on a missing binding or stolen claim.
    binding = claimed_binding(factory.beta, project.id, binding_id, task.id)
    if binding is None:
        refuse()
    assert binding is not None
    from omnigent.factory.beta.slack_manager import manager_configuration
    from omnigent.factory.beta.watcher_health import watcher_matches
    from omnigent.factory.beta.watcher_ownership import watcher_owned
    from omnigent.factory.managed_tasks import WatcherTarget
    from omnigent.server.auth import RESERVED_USER_LOCAL
    from omnigent.server.routes.scheduled_task_permissions import has_scheduled_task_grants
    from omnigent.server.session_orchestration import require_owned_session

    channel_id = binding["channel_id"]
    canonical = manager_configuration(project.id, binding_id, channel_id)
    watcher = WatcherTarget(project.id, binding_id, "slack_binding")
    if not watcher_owned(SLACK, binding, task) or not watcher_matches(
        task, watcher, canonical=canonical
    ):
        refuse()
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
    try:
        if router is None or not input_available:
            raise OmnigentError(
                "The project router cannot take input now; retry on a later poll",
                code=ErrorCode.FACTORY_ROUTER_UNAVAILABLE,
            )
        try:
            team = factory_team(factory, project)
        except Exception:
            # The watcher retries a refusal on later polls, but drops an unconfirmed send.
            _logger.exception("Couldn't read project %s's team for a Slack forward", project.id)
            raise OmnigentError(
                TEAM_UNREADABLE, code=ErrorCode.FACTORY_ROUTER_UNAVAILABLE
            ) from None
        reply = reply_settings(SLACK, binding, team=team)
        # Quick answers skip the slot, so a team project without @omni refuses the forward.
        instructions: str | None = REPLIES_OFF
        if reply.allow_lead_reply:
            instructions = bot_reply_instructions(factory, team, router, channel_id, reply)
    except OmnigentError as refusal:
        record(factory.beta, project.id, "forwarding_refused", code=refusal.code)
        raise
    title = _TITLE.fullmatch(message.partition("\n")[0]) if isinstance(message, str) else None
    replay = f"{binding_id}:{title[2]}" if title and title[1] == channel_id else None
    if replay and factory.beta.get_doc_after_gate(project.id, FORWARD_KIND, replay):
        raise OmnigentError(ALREADY_FORWARDED, code=ErrorCode.CONFLICT)
    if marked is None:
        # The claimed binding above created this task, so its session may take the label.
        conversations.set_labels(source.id, {MANAGER_TARGET_LABEL: f"{project_id}:{binding_id}"})
        record(
            factory.beta,
            project.id,
            "manager_associated",
            actor=task.user_id,
            binding_id=binding_id,
            manager_task_id=task.id,
        )
    # Only validated ids from the binding belong outside the untrusted fence.
    context = link_context(project.id, binding_id, channel_id)
    if instructions:
        context += "\n" + instructions
    delivery = ConnectionDelivery(
        SLACK.source, str(binding.get("team_id") or ""), binding_id, project.id, uuid.uuid4().hex
    )
    return ForwardingDestination(router.id, context, delivery, replay)


def note_forward(factory: FactoryRuntime, destination: ForwardingDestination) -> None:
    """Note a saved forward's message, so a replay of it is refused as a duplicate."""
    if destination.replay is None or destination.delivery is None:
        return
    project_id = destination.delivery.project_id
    try:
        factory.beta.put_doc(project_id, FORWARD_KIND, destination.replay, {"v": 1})
    except Exception:
        # The forward is saved, so a failed note only lets a replay through.
        _logger.exception("Couldn't note a Slack forward for project %s", project_id)
