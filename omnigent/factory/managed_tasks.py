"""Resolve document-backed ownership of Factory watcher automations."""

from __future__ import annotations

import json
import logging
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, Literal

from sqlalchemy import LargeBinary, and_, select, tuple_, type_coerce
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from omnigent.db.beta_factory_models import SqlBetaFactoryDoc
from omnigent.db.db_models import current_workspace_id
from omnigent.db.envelope import (
    EnvelopeCipherUnavailableError,
    EnvelopeDecodeError,
    EnvelopeWorkspaceError,
)
from omnigent.factory.beta.kinds import DOC_KINDS
from omnigent.factory.beta.store import BetaStoreError, _open_page
from omnigent.factory.project_settings import factory_enabled
from omnigent.factory.slack_trigger import (
    _HEADER,
    _HEADER_PREFIX,
    _MAX_HEADER_CHARS,
    factory_target,
)
from omnigent.factory.ticket_store import parse_id

_logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class WatcherTarget:
    project_id: str
    connection_id: str
    kind: Literal["slack_binding", "connection_rule"]


def watcher_target(prompt: str) -> WatcherTarget | None:
    """Read a bounded header; the document, rather than its text, proves ownership."""
    if not prompt.startswith(_HEADER_PREFIX):
        return None
    end = prompt.find("\n", 0, _MAX_HEADER_CHARS)
    match = _HEADER.fullmatch(prompt, 0, end + 1) if end >= 0 else None
    if match is None:
        return None
    try:
        config = json.loads(match[1])
    except ValueError:
        return None
    if not isinstance(config, dict) or not isinstance(target := config.get("factoryTarget"), dict):
        return None
    project = target.get("projectId")
    binding, rule = target.get("bindingId"), target.get("ruleId")
    if binding is not None:
        if config.get("source") != "slack":
            return None
        connection, kind = binding, "slack_binding"
    else:
        generation = target.get("generation")
        if type(generation) is not int or generation < 1:
            return None
        connection, kind = rule, "connection_rule"
    if not isinstance(project, str) or not isinstance(connection, str):
        return None
    if parse_id(project) != project or parse_id(connection) != connection:
        return None
    return WatcherTarget(project, connection, kind)


def management_documents(
    session: Session, tasks: Iterable[tuple[str, str]]
) -> dict[WatcherTarget, dict[str, Any] | None]:
    """Resolve exact document keys in bounded batches, including displaced watchers."""
    marked = [(task_id, target) for task_id, prompt in tasks if (target := watcher_target(prompt))]
    targets = list(dict.fromkeys(target for _, target in marked))
    documents = {}
    for offset in range(0, len(targets), 100):
        keys = [
            (target.project_id, DOC_KINDS[target.kind].code, target.connection_id.encode())
            for target in targets[offset : offset + 100]
        ]
        rows = list(
            session.execute(
                select(
                    SqlBetaFactoryDoc.project_id,
                    SqlBetaFactoryDoc.kind,
                    SqlBetaFactoryDoc.doc_key,
                    type_coerce(SqlBetaFactoryDoc.payload, LargeBinary),
                ).where(
                    SqlBetaFactoryDoc.workspace_id == current_workspace_id(),
                    and_(
                        SqlBetaFactoryDoc.project_id == keys[0][0],
                        SqlBetaFactoryDoc.kind == keys[0][1],
                        SqlBetaFactoryDoc.doc_key == keys[0][2],
                    )
                    if len(keys) == 1
                    else tuple_(
                        SqlBetaFactoryDoc.project_id,
                        SqlBetaFactoryDoc.kind,
                        SqlBetaFactoryDoc.doc_key,
                    ).in_(keys),
                )
            )
        )
        payloads = _open_page(current_workspace_id(), [row[3] for row in rows])
        for (project, kind, key, _), payload in zip(rows, payloads, strict=True):
            documents[(project, kind, key)] = payload
    return {
        target: documents[
            (target.project_id, DOC_KINDS[target.kind].code, target.connection_id.encode())
        ]
        for target in targets
        if (target.project_id, DOC_KINDS[target.kind].code, target.connection_id.encode())
        in documents
    }


def managed_tasks(
    session: Session,
    tasks: Iterable[tuple[str, str]],
    *,
    documents: dict[WatcherTarget, dict[str, Any] | None] | None = None,
) -> dict[str, dict[str, Any]]:
    """Resolve the stored association rather than trusting a copied header."""
    tasks = list(tasks)
    if documents is None:
        documents = management_documents(session, tasks)
    marked = [(task_id, target) for task_id, prompt in tasks if (target := watcher_target(prompt))]
    result = {}
    for task_id, target in marked:
        payload = documents.get(target)
        if payload is None or payload.get("v") != 1:
            continue
        pending = payload.get("manager_pending_retirement")
        retiring = payload.get("retiring_manager_task_id")
        if target.kind == "slack_binding" and isinstance(pending, dict):
            retiring = pending.get("task_id")
        watcher = (
            "current"
            if payload.get("manager_task_id") == task_id
            else "retiring"
            if retiring == task_id
            else None
        )
        if watcher is None:
            continue
        provider = "slack" if target.kind == "slack_binding" else payload.get("provider")
        if provider not in ("slack", "jira", "linear", "github", "pagerduty"):
            continue
        result[task_id] = {
            "kind": target.kind,
            "project_id": target.project_id,
            "connection_id": target.connection_id,
            "provider": provider,
            "watcher": watcher,
            "slack_channel_id": payload.get("channel_id")
            if target.kind == "slack_binding"
            else None,
        }
    return result


def managed_task_run_allowed(payload: dict[str, Any], task_id: str) -> bool:
    """After the project gate, allow only an active current watcher outside an operation."""
    return (
        payload.get("manager_task_id") == task_id
        and payload.get("desired_state", "active") == "active"
        and payload.get("manager_operation") is None
    )


def managed_run_problem(
    ownership: dict[str, Any], payload: dict[str, Any] | None, task_id: str, opted_in: bool
) -> str | None:
    """Allow only an opted-in current watcher outside a paused state or operation."""
    if opted_in and payload is not None and managed_task_run_allowed(payload, task_id):
        return None
    return managed_task_message(ownership)


def managed_task_message(managed_by: dict[str, Any]) -> str:
    """Return the Connections action appropriate to this watcher's provider."""
    if managed_by["kind"] == "slack_binding":
        return (
            "This automation is run by the project's Slack link. "
            "Use Connections to pause, resume, repair or unlink it."
        )
    provider = {"jira": "Jira", "linear": "Linear", "github": "GitHub", "pagerduty": "PagerDuty"}[
        managed_by["provider"]
    ]
    return (
        f"This automation is run by the project's {provider} connection. "
        "Use Connections to pause, resume, repair or disconnect it."
    )


def request_managed_tasks(request: Any, tasks: Iterable[Any]) -> dict[str, dict[str, Any]]:
    """Resolve a response page without touching document storage for unmarked tasks."""
    factory = getattr(request.app.state, "factory", None)
    if factory is None or not factory.may_be_enabled() or not factory.beta_ready():
        return {}
    tasks = [
        task
        for task in tasks
        if watcher_target(task.prompt) is not None and factory.enabled_for(task.user_id)
    ]
    marked = [(task.id, task.prompt) for task in tasks]
    if not marked:
        return {}
    try:
        with factory.beta._session("resolve_managed_automations") as session:
            documents = management_documents(session, marked)
            ownerships = managed_tasks(session, marked, documents=documents)
        projects = factory.projects({target.project_id for target in documents})
    except (
        BetaStoreError,
        SQLAlchemyError,
        EnvelopeCipherUnavailableError,
        EnvelopeDecodeError,
        EnvelopeWorkspaceError,
        json.JSONDecodeError,
    ):
        _logger.warning("Could not resolve Factory-managed automation metadata")
        return {}
    from omnigent.server.routes.scheduled_task_permissions import (
        owns_scheduled_task,
        scheduled_task_owner_id,
    )

    for task in tasks:
        ownership = ownerships.get(task.id)
        if ownership is None:
            continue
        target = watcher_target(task.prompt)
        assert target is not None
        project = projects.get(ownership["project_id"])
        problem = None
        opted_in = project is not None and factory_enabled(project.config)
        if ownership["kind"] == "connection_rule":
            problem = managed_run_problem(ownership, documents.get(target), task.id, opted_in)
        elif (
            project is not None
            and factory_target(task.prompt) is not None
            and owns_scheduled_task(task, scheduled_task_owner_id(project.user_id))
        ):
            problem = managed_run_problem(ownership, documents.get(target), task.id, opted_in)
            if factory.slack_manager_mutation_problem is None or not factory.beta_ready():
                problem = managed_task_message(ownership)
        ownership["run_blocked_reason"] = problem
    return ownerships


def managed_task_header_message(prompt: str, operation: str) -> str | None:
    """Keep marked watchers private even when their owning document is unavailable."""
    target = watcher_target(prompt)
    if target is None:
        return None
    if target.kind == "slack_binding":
        return (
            "Slack managers must remain private"
            if operation == "share"
            else "Slack managers cannot be cloned"
        )
    end = prompt.find("\n", 0, _MAX_HEADER_CHARS)
    match = _HEADER.fullmatch(prompt, 0, end + 1)
    assert match is not None
    source = json.loads(match[1]).get("source")
    if isinstance(source, str) and source in ("jira", "linear", "github", "pagerduty"):
        return managed_task_message({"kind": target.kind, "provider": source})
    return "This automation is managed by a connection. Use Connections to manage it."


def manager_ownership_policy(_request: Any, task: Any, operation: str) -> None:
    """Keep marked watchers private and prevent independent clones."""
    from omnigent.errors import ErrorCode, OmnigentError

    message = managed_task_header_message(task.prompt, operation)
    if message is None:
        return
    if factory_target(task.prompt) is not None:
        code = ErrorCode.FORBIDDEN if operation == "share" else ErrorCode.INVALID_INPUT
    else:
        code = ErrorCode.CONFLICT
    raise OmnigentError(message, code=code)
