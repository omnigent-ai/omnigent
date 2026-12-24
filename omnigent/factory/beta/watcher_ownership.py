"""Read document-backed ownership of Factory watcher automations."""

from __future__ import annotations

import json
import logging
from collections.abc import Iterable
from typing import Any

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
from omnigent.factory.beta.connection_rules import ConnectionRule
from omnigent.factory.beta.kinds import DOC_KINDS
from omnigent.factory.beta.store import BetaStoreError, _open_page
from omnigent.factory.managed_tasks import (
    UNVERIFIED,
    WatcherTarget,
    managed_run_problem,
    managed_task_message,
    unverified_rule_watchers,
    watcher_target,
)
from omnigent.factory.project_settings import factory_enabled
from omnigent.factory.slack_trigger import factory_target

_logger = logging.getLogger(__name__)

OWNERSHIP_READ_ERRORS = (
    BetaStoreError,
    SQLAlchemyError,
    EnvelopeCipherUnavailableError,
    EnvelopeDecodeError,
    EnvelopeWorkspaceError,
    json.JSONDecodeError,
)


# Each watcher document kind's decoded limit, by stored kind code.
_DECODED_LIMITS = {kind.code: kind.max_decoded_bytes for kind in DOC_KINDS.values()}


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
        payloads = _open_page(
            current_workspace_id(),
            [row[3] for row in rows],
            max_decoded_bytes=[_DECODED_LIMITS.get(row[1]) for row in rows],
        )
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
    result: dict[str, dict[str, Any]] = {}
    for task_id, target in marked:
        payload = documents.get(target)
        if target.kind == "connection_rule" and target in documents:
            try:
                if not isinstance(payload, dict):
                    raise ValueError("The connection rule is unreadable")
                ConnectionRule.from_payload(payload)
            except (KeyError, TypeError, ValueError):
                # A present rule that can't be read may still name this task.
                result[task_id] = {"kind": UNVERIFIED}
                continue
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


def resolve_managed_tasks(factory: Any, tasks: list[Any]) -> dict[str, dict[str, Any]]:
    """Resolve response metadata after the deployment and owner gates pass."""
    marked = [(task.id, task.prompt) for task in tasks]
    try:
        with factory.beta._session("resolve_managed_automations") as session:
            documents = management_documents(session, marked)
            ownerships = managed_tasks(session, marked, documents=documents)
        project_ids = list({target.project_id for target in documents})
        projects = {}
        for offset in range(0, len(project_ids), 500):
            projects.update(factory.projects(project_ids[offset : offset + 500]))
    except OWNERSHIP_READ_ERRORS:
        _logger.warning("Could not resolve Factory-managed automation metadata")
        return unverified_rule_watchers(tasks)
    from omnigent.server.routes.scheduled_task_permissions import (
        owns_scheduled_task,
        scheduled_task_owner_id,
    )

    for task in tasks:
        ownership = ownerships.get(task.id)
        if ownership is None or ownership["kind"] == UNVERIFIED:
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
