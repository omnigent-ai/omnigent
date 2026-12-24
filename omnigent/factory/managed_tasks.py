"""Resolve document-backed ownership of Factory watcher automations."""

from __future__ import annotations

import json
import logging
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, Literal

from sqlalchemy.orm import Session

from omnigent.factory.slack_trigger import (
    _HEADER,
    _HEADER_PREFIX,
    _MAX_HEADER_CHARS,
    factory_target,
)
from omnigent.factory.ticket_store import parse_id

MAX_MANAGED_LOOKUPS = 500
#: ``managed_by`` kind for a rule-marked task whose ownership the server can't verify.
UNVERIFIED = "unverified"
MANAGED_CONNECTION_MESSAGE = (
    "This automation is managed by a connection. Use Connections to manage it."
)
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
    """Read watcher documents only when a caller has passed the Factory gate."""
    from omnigent.factory.beta.watcher_ownership import management_documents as read_documents

    return read_documents(session, tasks)


def managed_tasks(
    session: Session,
    tasks: Iterable[tuple[str, str]],
    *,
    documents: dict[WatcherTarget, dict[str, Any] | None] | None = None,
) -> dict[str, dict[str, Any]]:
    """Resolve document-backed ownership after the caller's Factory gate."""
    from omnigent.factory.beta.watcher_ownership import managed_tasks as read_ownership

    return read_ownership(session, tasks, documents=documents)


def managed_task_run_allowed(
    payload: dict[str, Any], task_id: str, *, default_state: str | None = None
) -> bool:
    """After the project gate, allow only an active current watcher outside an operation."""
    return (
        payload.get("manager_task_id") == task_id
        and payload.get("desired_state", default_state) == "active"
        and payload.get("manager_operation") is None
    )


def managed_run_problem(
    ownership: dict[str, Any], payload: dict[str, Any] | None, task_id: str, opted_in: bool
) -> str | None:
    """Allow only an opted-in current watcher outside a paused state or operation."""
    if (
        opted_in
        and payload is not None
        and managed_task_run_allowed(
            payload,
            task_id,
            default_state="active" if ownership["kind"] == "slack_binding" else None,
        )
    ):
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


def unverified_rule_watchers(tasks: list[Any]) -> dict[str, dict[str, Any]]:
    """Rule-marked tasks whose ownership wasn't read; the guard refuses changes to them."""
    return {
        task.id: {"kind": UNVERIFIED}
        for task in tasks
        if (target := watcher_target(task.prompt)) is not None and target.kind == "connection_rule"
    }


def request_managed_tasks(request: Any, tasks: list[Any]) -> dict[str, dict[str, Any]]:
    """Resolve a response page without touching document storage for unmarked tasks."""
    factory = getattr(request.app.state, "factory", None)
    if factory is None or not factory.may_be_enabled():
        return {}
    candidates = tasks[:MAX_MANAGED_LOOKUPS]
    skipped = len(tasks) - len(candidates)
    if skipped:
        _logger.warning("Factory ownership candidate limit: %d tasks not examined", skipped)
    unverified = unverified_rule_watchers(
        [task for task in tasks[MAX_MANAGED_LOOKUPS:] if factory.enabled_for(task.user_id)]
    )
    selected = [
        task
        for task in candidates
        if watcher_target(task.prompt) is not None and factory.enabled_for(task.user_id)
    ]
    if not selected:
        return unverified
    if not factory.beta_ready():
        return {**unverified_rule_watchers(selected), **unverified}
    from omnigent.factory.beta.watcher_ownership import resolve_managed_tasks

    return {**resolve_managed_tasks(factory, selected), **unverified}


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
    return MANAGED_CONNECTION_MESSAGE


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
