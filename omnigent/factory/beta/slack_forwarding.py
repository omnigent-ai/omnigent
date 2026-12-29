"""Validate an associated Slack manager before ordinary peer-message delivery.

The target lives in the scheduled task's existing trigger header. Losing either
side of the association stops delivery until the owner repairs the link.
"""

from __future__ import annotations

import logging
import uuid
from typing import TYPE_CHECKING, Any, NoReturn

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.beta.reply_settings import REPLIES_OFF, reply_settings
from omnigent.factory.connection_deliveries import ConnectionDelivery
from omnigent.factory.identities import router_identity
from omnigent.factory.identity_store import IDENTITY_PAGE_MAX, ProjectIdentity
from omnigent.factory.managed_tasks import SLACK, watcher_target
from omnigent.factory.project_settings import factory_enabled
from omnigent.factory.session_messaging import (
    FORWARDING_UNAVAILABLE,
    MANAGER_TARGET_LABEL,
    ForwardingDestination,
    link_context,
)
from omnigent.server.routes.scheduled_task_permissions import (
    owns_scheduled_task,
    scheduled_task_owner_id,
)
from omnigent.stores.conversation_store import SCHEDULED_TASK_ORIGIN_LABEL_KEY

if TYPE_CHECKING:
    from omnigent.entities import Conversation, Project
    from omnigent.factory.runtime import FactoryRuntime
    from omnigent.factory.session_messaging import RuleReads
    from omnigent.stores.scheduled_task_store import ScheduledTaskStore

_logger = logging.getLogger(__name__)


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
    message: str | None = None,
    rule_reads: RuleReads | None = None,
) -> ForwardingDestination | None:
    """Trusted context for a verified source, or None for an ordinary sender.

    The source is already authenticated by ordinary session orchestration. No
    scheduled-task label means no added read, even with Factory enabled.

    :param message: The sender's text, which a connection rule's forward checks.
    :param rule_reads: A connection rule read to share with the request's other checks.
    """
    from omnigent.factory.beta.connection_forwarding import rule_forward, watched_rule
    from omnigent.factory.beta.rule_watcher import ISSUE_OPENED, rule_watcher_configuration
    from omnigent.factory.beta.slack_link import claimed_binding, record

    task_id = source.labels.get(SCHEDULED_TASK_ORIGIN_LABEL_KEY)
    if not task_id:
        if source.labels.get(MANAGER_TARGET_LABEL):
            raise OmnigentError(FORWARDING_UNAVAILABLE, code=ErrorCode.FORBIDDEN)
        return None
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
    label = f"{target.project_id}:{target.connection_id}" if target is not None else None
    if (
        task is None
        or target is None
        or task.state != "active"
        or task.kind != "automation"
        or task.session_mode != "continue"
        or task.project_id is not None
        or source.project_id is not None
        or task.session_id != source.id
        or (marked is not None and marked != label)
    ):
        refuse()
    assert task is not None and target is not None and label is not None
    project = factory.project(target.project_id, refresh_gate=False)
    if (
        project is None
        or not owns_scheduled_task(task, scheduled_task_owner_id(project.user_id))
        or not factory.enabled_for(project.user_id)
        or not factory_enabled(project.config)
    ):
        refuse()
    assert project is not None
    from omnigent.factory.beta.slack_manager import manager_configuration
    from omnigent.factory.beta.watcher_health import watcher_matches
    from omnigent.server.auth import RESERVED_USER_LOCAL
    from omnigent.server.routes.scheduled_task_permissions import has_scheduled_task_grants
    from omnigent.server.session_orchestration import require_owned_session

    binding, rule = None, None
    if target.kind == "slack_binding":
        # These are the only beta reads on a missing binding or stolen claim.
        binding = claimed_binding(factory.beta, project.id, target.connection_id, task.id)
        if binding is None:
            refuse()
        canonical = manager_configuration(project.id, target.connection_id, binding["channel_id"])
    elif target.kind == "connection_rule" and target.provider == "github":
        rule = watched_rule(factory, project.id, target.connection_id, task.id, reads=rule_reads)
        if rule is None:
            refuse()
        canonical = rule_watcher_configuration(
            project.id, rule.id, rule.source_scope["repository"], ISSUE_OPENED
        )
    else:
        refuse()
    if not watcher_matches(task, target, canonical=canonical):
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
    if router is None or not input_available:
        if binding is not None:
            record(
                factory.beta,
                project.id,
                "forwarding_refused",
                code=ErrorCode.FACTORY_ROUTER_UNAVAILABLE,
            )
        raise OmnigentError(
            "The project router cannot take input now; retry on a later poll",
            code=ErrorCode.FACTORY_ROUTER_UNAVAILABLE,
        )
    destination = rule_forward(factory, project, rule, router, message) if rule else None
    if marked is None:
        # The connection read above names this task, so its session may take the label.
        conversations.set_labels(source.id, {MANAGER_TARGET_LABEL: label})
        if binding is not None:
            record(
                factory.beta,
                project.id,
                "manager_associated",
                actor=task.user_id,
                binding_id=target.connection_id,
                manager_task_id=task.id,
            )
    if destination is not None:
        return destination
    assert binding is not None
    # Only validated ids from the binding belong outside the untrusted fence.
    context = link_context(project.id, target.connection_id, binding["channel_id"])
    reply = reply_settings(SLACK, binding)
    if not reply.allow_lead_reply:
        context += "\n" + REPLIES_OFF
    elif factory.slack_reply_instructions is not None:
        instructions = factory.slack_reply_instructions(
            router, binding["channel_id"], reply.post_as_bot
        )
        if instructions:
            context += "\n" + instructions
    delivery = ConnectionDelivery(
        SLACK.source,
        str(binding.get("team_id") or ""),
        target.connection_id,
        project.id,
        uuid.uuid4().hex,
    )
    return ForwardingDestination(router.id, context, delivery)
