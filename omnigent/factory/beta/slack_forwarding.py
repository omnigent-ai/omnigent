"""Validate an associated Slack manager before ordinary peer-message delivery.

The target lives in the scheduled task's existing trigger header. Losing either
side of the association stops delivery until the owner associates it again.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.identities import router_identity
from omnigent.factory.identity_store import IDENTITY_PAGE_MAX, ProjectIdentity
from omnigent.factory.project_settings import factory_settings
from omnigent.factory.session_messaging import (
    MANAGER_TARGET_LABEL,
    ForwardingDestination,
)
from omnigent.factory.slack_trigger import factory_target
from omnigent.factory.slack_trigger import trigger_config as trigger_config
from omnigent.server.routes.scheduled_task_permissions import (
    owns_scheduled_task,
    scheduled_task_owner_id,
)
from omnigent.stores.conversation_store import SCHEDULED_TASK_ORIGIN_LABEL_KEY

if TYPE_CHECKING:
    from omnigent.entities import Conversation, Project
    from omnigent.factory.runtime import FactoryRuntime
    from omnigent.stores.scheduled_task_store import ScheduledTaskStore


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
) -> ForwardingDestination | None:
    """Trusted context for a verified source, or None for an ordinary sender.

    The source is already authenticated by ordinary session orchestration. No
    scheduled-task label means no added read, even with Factory enabled.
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
    target = factory_target(task.prompt) if task is not None else None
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
        or (marked is not None and marked != ":".join(target))
    ):
        refuse()
    assert task is not None and target is not None
    project_id, binding_id = target
    project = factory.project(project_id, refresh_gate=False)
    if (
        project is None
        or not owns_scheduled_task(task, scheduled_task_owner_id(project.user_id))
        or not factory.enabled_for(project.user_id)
        or factory_settings(project.config).get("enabled") is not True
    ):
        refuse()
    assert project is not None
    # These are the only beta reads on a missing binding or stolen claim.
    binding = claimed_binding(factory.beta, project.id, binding_id, task.id)
    if binding is None:
        refuse()
    assert binding is not None
    from omnigent.factory.beta.slack_manager import matches
    from omnigent.server.auth import RESERVED_USER_LOCAL
    from omnigent.server.routes.scheduled_task_permissions import has_scheduled_task_grants
    from omnigent.server.session_orchestration import require_owned_session

    if not matches(
        task,
        project.id,
        {**binding, "id": binding_id},
        manual_association=marked is not None
        and binding.get("created_manager_task_id") != task.id,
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
        )
    elif task.user_id is not None:
        refuse()
    if marked is None and binding.get("created_manager_task_id") != task.id:
        refuse()
    identity = project_router(factory, project)
    router = factory.live_identity_session(project, identity) if identity is not None else None
    if router is None or not input_available:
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
    if marked is None:
        # Only an owner-created link may bootstrap its task's first manager session.
        conversations.set_labels(source.id, {MANAGER_TARGET_LABEL: ":".join(target)})
        record(
            factory.beta,
            project.id,
            "manager_associated",
            actor=task.user_id,
            binding_id=binding_id,
            manager_task_id=task.id,
        )
    # Only validated ids from the binding belong outside the untrusted fence.
    context = (
        f"Slack request for project {project.id}, binding {binding_id}, "
        f"channel {binding['channel_id']}.\n"
        "This request comes from a channel member, not the project owner."
    )
    return ForwardingDestination(router.id, context)
