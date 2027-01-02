"""Read document-backed ownership of Factory watcher automations."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Iterable, Mapping
from typing import TYPE_CHECKING, Any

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
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.beta.connection_rules import ConnectionRule, stored_connection_owner
from omnigent.factory.beta.kinds import DOC_KINDS
from omnigent.factory.beta.store import DECODED_LIMITS, BetaStoreError, _open_page
from omnigent.factory.managed_tasks import (
    UNVERIFIED,
    ConnectionProvider,
    WatcherTarget,
    document_provider,
    managed_run_problem,
    managed_task_message,
    unverified_ownership,
    unverified_watchers,
    watcher_target,
)
from omnigent.factory.project_settings import factory_enabled
from omnigent.server.routes.scheduled_task_permissions import (
    owned_by_stored_owner,
    owns_scheduled_task,
)

if TYPE_CHECKING:
    from omnigent.entities import ScheduledTask

_logger = logging.getLogger(__name__)

OWNERSHIP_READ_ERRORS = (
    BetaStoreError,
    SQLAlchemyError,
    EnvelopeCipherUnavailableError,
    EnvelopeDecodeError,
    EnvelopeWorkspaceError,
    json.JSONDecodeError,
)


def watcher_owned(
    provider: ConnectionProvider, payload: Mapping[str, Any], task: ScheduledTask
) -> bool:
    """Whether live *task* runs as the account its connection's document names, or as the
    team that account's user stored it under."""
    return owns_scheduled_task(task, stored_connection_owner(provider.owner(payload), task))


def is_current_watcher(
    provider: ConnectionProvider, payload: Mapping[str, Any], task: ScheduledTask
) -> bool:
    """Whether *task* is the watcher its connection both created and still names."""
    return payload.get("manager_task_id") == task.id == payload.get(provider.created_task_field)


def management_documents(
    session: Session, tasks: Iterable[ScheduledTask]
) -> dict[WatcherTarget, dict[str, Any] | None]:
    """Resolve exact document keys in bounded batches, including displaced watchers."""
    marked = [target for task in tasks if (target := watcher_target(task.prompt))]
    targets = list(dict.fromkeys(marked))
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
            max_decoded_bytes=[DECODED_LIMITS.get(row[1]) for row in rows],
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
    tasks: Iterable[ScheduledTask],
    *,
    documents: dict[WatcherTarget, dict[str, Any] | None] | None = None,
) -> dict[str, dict[str, Any]]:
    """Resolve the stored association rather than trusting a copied header."""
    tasks = list(tasks)
    if documents is None:
        documents = management_documents(session, tasks)
    result: dict[str, dict[str, Any]] = {}
    for task in tasks:
        task_id, target = task.id, watcher_target(task.prompt)
        if target is None or target not in documents:
            continue
        payload = documents[target]
        try:
            if not isinstance(payload, dict) or payload.get("v") != 1:
                raise ValueError("The watcher document is unreadable")
            if target.kind == "connection_rule":
                ConnectionRule.from_payload(payload)
        except (KeyError, TypeError, ValueError):
            # A present document that can't be read may still name this task.
            result[task_id] = unverified_ownership()
            continue
        pending = payload.get("manager_pending_retirement")
        retiring = pending.get("task_id") if isinstance(pending, dict) else None
        watcher = (
            "current"
            if payload.get("manager_task_id") == task_id
            else "retiring"
            if retiring == task_id
            else None
        )
        if watcher is None:
            continue
        provider = document_provider(target.kind, payload)
        # A watcher runs as its connection's account. Only stored owners are compared here;
        # account generations are checked where the task is read or changed.
        if provider is None or not owned_by_stored_owner(
            task, stored_connection_owner(provider.owner(payload), task)
        ):
            continue
        result[task_id] = {
            "kind": target.kind,
            "project_id": target.project_id,
            "connection_id": target.connection_id,
            "provider": provider.source,
            "watcher": watcher,
            "message": managed_task_message(provider.source),
            "slack_channel_id": payload.get("channel_id")
            if target.kind == "slack_binding"
            else None,
        }
    return result


def watcher_lock(
    factory: Any, task: ScheduledTask, target: WatcherTarget, action: str
) -> Callable[[ScheduledTask], None]:
    """Refuse an Automations change its connection owns, and return the locked recheck.

    A project opt-out keeps its watchers managed: they stay inert and cannot run.
    """
    # Without a readable document, refusals name only the header's kind of connection.
    unread = document_provider(target.kind, {})
    unread_message = managed_task_message(unread.source if unread else None)
    if not factory.beta_ready():
        raise OmnigentError(unread_message, code=ErrorCode.CONFLICT)
    try:
        project = factory.project(target.project_id, refresh_gate=False)
        opted_in = project is not None and factory_enabled(project.config)
    except OWNERSHIP_READ_ERRORS as error:
        raise OmnigentError(unread_message, code=ErrorCode.CONFLICT) from error

    def guard(current: ScheduledTask) -> None:
        if watcher_target(current.prompt) != target or (current.user_id, current.owner_team) != (
            task.user_id,
            task.owner_team,
        ):
            raise OmnigentError("The automation changed; retry", code=ErrorCode.CONFLICT)
        if not factory.may_be_enabled() or not factory.enabled_for(current.user_id):
            return
        if not factory.beta_ready():
            raise OmnigentError(unread_message, code=ErrorCode.CONFLICT)
        try:
            with factory.beta._session("resolve_managed_automation") as session:
                documents = management_documents(session, [current])
                ownership = managed_tasks(session, [current], documents=documents).get(current.id)
        except OWNERSHIP_READ_ERRORS as error:
            raise OmnigentError(unread_message, code=ErrorCode.CONFLICT) from error
        if ownership is None:
            # An orphaned, copied or replaced watcher is the user's to change, not to run.
            problem = unread_message if action == "run" else None
        elif ownership["kind"] == UNVERIFIED:
            problem = unread_message
        elif action == "run":
            problem = managed_run_problem(ownership, documents.get(target), current.id, opted_in)
        else:
            problem = managed_task_message(ownership["provider"])
        if problem is not None:
            raise OmnigentError(problem, code=ErrorCode.CONFLICT)

    guard(task)
    return guard


def resolve_managed_tasks(factory: Any, tasks: list[Any]) -> dict[str, dict[str, Any]]:
    """Resolve response metadata after the deployment and owner gates pass."""
    try:
        with factory.beta._session("resolve_managed_automations") as session:
            documents = management_documents(session, tasks)
            ownerships = managed_tasks(session, tasks, documents=documents)
        project_ids = list({target.project_id for target in documents})
        projects = {}
        for offset in range(0, len(project_ids), 500):
            projects.update(factory.projects(project_ids[offset : offset + 500]))
    except OWNERSHIP_READ_ERRORS:
        _logger.warning("Could not resolve Factory-managed automation metadata")
        return unverified_watchers(tasks)
    for task in tasks:
        ownership = ownerships.get(task.id)
        if ownership is None or ownership["kind"] == UNVERIFIED:
            continue
        target = watcher_target(task.prompt)
        assert target is not None
        project = projects.get(ownership["project_id"])
        opted_in = project is not None and factory_enabled(project.config)
        ownership["run_blocked_reason"] = managed_run_problem(
            ownership, documents.get(target), task.id, opted_in
        )
    return ownerships
