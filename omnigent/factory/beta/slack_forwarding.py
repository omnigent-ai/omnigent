"""Validate an associated Slack manager before ordinary peer-message delivery.

The target lives in the scheduled task's existing trigger header. Losing either
side of the association stops delivery until the owner associates it again.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.identities import router_identity
from omnigent.factory.identity_store import IDENTITY_PAGE_MAX, ProjectIdentity
from omnigent.factory.instructions import fenced_data
from omnigent.factory.project_settings import factory_settings
from omnigent.factory.ticket_store import parse_id
from omnigent.stores.conversation_store import SCHEDULED_TASK_ORIGIN_LABEL_KEY

if TYPE_CHECKING:
    from omnigent.entities import Conversation, Project
    from omnigent.factory.runtime import FactoryRuntime
    from omnigent.stores.scheduled_task_store import ScheduledTaskStore

# This label is server-owned, like the scheduled-task origin next to it. It
# retains the restriction if a task's prompt is later replaced or damaged.
MANAGER_TARGET_LABEL = "omnigent.factory_slack_target"
_HEADER = re.compile(r"^<!-- omnigent-trigger v1 ([^\n]*) -->\n")


def factory_target(prompt: str) -> tuple[str, str] | None:
    """Read the project and binding ids from the persisted trigger configuration."""
    match = _HEADER.match(prompt)
    if match is None:
        return None
    try:
        config = json.loads(match[1])
    except (ValueError, TypeError):
        return None
    if not isinstance(config, dict) or config.get("source") != "slack":
        return None
    target = config.get("factoryTarget")
    if not isinstance(target, dict):
        return None
    project, binding = target.get("projectId"), target.get("bindingId")
    if not isinstance(project, str) or not isinstance(binding, str):
        return None
    if parse_id(project) != project or parse_id(binding) != binding:
        return None
    return project, binding


def project_router(factory: FactoryRuntime, project: Project) -> ProjectIdentity | None:
    """Resolve the effective router from one bounded identity read."""
    identities = factory.identities.list_identities(project.id, limit=IDENTITY_PAGE_MAX).items
    # The Lead row witnesses owner opt-in, even when another role is the router.
    if not any(item.is_lead for item in identities):
        return None
    selected = router_identity(factory, project, identities)
    return next((item for item in identities if item.id == selected), None)


@dataclass(frozen=True)
class ForwardingDestination:
    session_id: str
    context: str


def forwarding_destination(
    factory: FactoryRuntime | None,
    tasks: ScheduledTaskStore | None,
    source: Conversation,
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
        or marked != ":".join(target)
    ):
        refuse()
    assert task is not None and target is not None
    project_id, binding_id = target
    project = factory.project(project_id, refresh_gate=False)
    if (
        project is None
        or project.user_id != task.user_id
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
    identity = project_router(factory, project)
    router = factory.live_identity_session(project, identity) if identity is not None else None
    if router is None:
        record(
            factory.beta,
            project.id,
            "forwarding_refused",
            code=ErrorCode.FACTORY_ROUTER_UNAVAILABLE,
        )
        raise OmnigentError(
            "The project has no live router session; retry on a later poll",
            code=ErrorCode.FACTORY_ROUTER_UNAVAILABLE,
        )
    # Only validated ids from the binding belong outside the untrusted fence.
    context = (
        f"Slack request for project {project.id}, binding {binding_id}, "
        f"channel {binding['channel_id']}.\n"
        "This request comes from a channel member, not the project owner."
    )
    return ForwardingDestination(router.id, context)


def forwarding_context(
    factory: FactoryRuntime | None,
    tasks: ScheduledTaskStore | None,
    source: Conversation,
    target_id: str,
) -> str | None:
    """Validate a concrete destination for an ordinary peer message."""
    destination = forwarding_destination(factory, tasks, source)
    if destination is None:
        return None
    if destination.session_id != target_id:
        raise OmnigentError("Slack forwarding is not available", code=ErrorCode.FORBIDDEN)
    return destination.context


def forwarded_message(context: str, message: str) -> str:
    """Fence the manager's whole message, including its claimed metadata."""
    return f"{context}\n\n{fenced_data('SLACK_REQUEST', 'Slack channel member', message)}"
