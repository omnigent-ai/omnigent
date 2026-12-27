"""Resolve document-backed ownership of Factory watcher automations."""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any, Literal

from sqlalchemy.orm import Session

from omnigent.factory.ticket_store import parse_id

MAX_MANAGED_LOOKUPS = 500
#: ``managed_by`` kind for a marked task whose ownership the server can't verify.
UNVERIFIED = "unverified"
_HEADER_PREFIX = "<!-- omnigent-trigger v1 "
_HEADER = re.compile(r"<!-- omnigent-trigger v1 ([^\n]*) -->\n")
# A manager's header is under 500 characters; a longer one is never decoded.
_MAX_HEADER_CHARS = 4096
WatcherKind = Literal["slack_binding", "connection_rule"]


@dataclass(frozen=True)
class ConnectionProvider:
    """What differs between the providers a Factory connection can watch."""

    #: The header's "source", which is also a rule's stored "provider".
    source: str
    #: The display name, as trigger templates write it.
    name: str
    #: The kind of document that owns this provider's watchers.
    kind: WatcherKind
    #: "link" or "connection", as messages name it.
    noun: str
    #: The Connections action that removes it: "unlink" or "disconnect".
    remove: str


#: Every provider, keyed by source. Rule providers stay in the order responses list them.
PROVIDERS = {
    provider.source: provider
    for provider in (
        ConnectionProvider("slack", "Slack", "slack_binding", "link", "unlink"),
        ConnectionProvider("jira", "Jira", "connection_rule", "connection", "disconnect"),
        ConnectionProvider("linear", "Linear", "connection_rule", "connection", "disconnect"),
        ConnectionProvider("github", "GitHub", "connection_rule", "connection", "disconnect"),
        ConnectionProvider(
            "pagerduty", "PagerDuty", "connection_rule", "connection", "disconnect"
        ),
    )
}
#: A tuple, so membership tests accept stored values that may be unhashable.
RULE_PROVIDERS = tuple(
    source for source, provider in PROVIDERS.items() if provider.kind == "connection_rule"
)
_logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class WatcherTarget:
    project_id: str
    connection_id: str
    kind: WatcherKind
    # The header's provider when it fits the kind; not part of the document's key.
    provider: str | None = field(default=None, compare=False)


def watcher_target(prompt: str) -> WatcherTarget | None:
    """Read a bounded header; the document, rather than its text, proves ownership."""
    if not prompt.startswith(_HEADER_PREFIX):
        return None
    end = prompt.find("\n", 0, _MAX_HEADER_CHARS)
    if end < 0:
        if len(prompt) >= _MAX_HEADER_CHARS:
            # Debug only: an ordinary trigger with long instructions is read on every poll.
            _logger.debug("Ignoring a watcher header longer than %d characters", _MAX_HEADER_CHARS)
        return None
    match = _HEADER.fullmatch(prompt, 0, end + 1)
    if match is None:
        return None
    try:
        config = json.loads(match[1])
    except (ValueError, TypeError):
        return None
    if not isinstance(config, dict) or not isinstance(target := config.get("factoryTarget"), dict):
        return None
    source = config.get("source")
    project = target.get("projectId")
    binding, rule = target.get("bindingId"), target.get("ruleId")
    if binding is not None:
        if source != "slack":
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
    # A header's provider counts only for that provider's kind of watcher.
    known = PROVIDERS.get(source) if isinstance(source, str) else None
    provider = source if known is not None and known.kind == kind else None
    return WatcherTarget(project, connection, kind, provider)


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
    return managed_task_message(ownership["provider"])


def managed_task_message(provider: str | None) -> str:
    """Name the connection that runs a watcher, and the Connections actions for it."""
    if provider not in PROVIDERS:
        return "This automation is managed by a connection. Use Connections to manage it."
    known = PROVIDERS[provider]
    return (
        f"This automation is run by the project's {known.name} {known.noun}. "
        f"Use Connections to pause, resume, repair or {known.remove} it."
    )


def unverified_watchers(tasks: list[Any]) -> dict[str, dict[str, Any]]:
    """Marked tasks whose ownership wasn't read; the guard refuses changes to them."""
    return {task.id: {"kind": UNVERIFIED} for task in tasks if watcher_target(task.prompt)}


def request_managed_tasks(request: Any, tasks: list[Any]) -> dict[str, dict[str, Any]]:
    """Resolve a response page without touching document storage for unmarked tasks."""
    factory = getattr(request.app.state, "factory", None)
    if factory is None or not factory.may_be_enabled():
        return {}
    candidates = tasks[:MAX_MANAGED_LOOKUPS]
    skipped = len(tasks) - len(candidates)
    if skipped:
        _logger.warning("Factory ownership candidate limit: %d tasks not examined", skipped)
    selected = [
        task
        for task in candidates
        if watcher_target(task.prompt) is not None and factory.enabled_for(task.user_id)
    ]
    if not selected:
        return {}
    if not factory.beta_ready():
        return unverified_watchers(selected)
    from omnigent.factory.beta.watcher_ownership import resolve_managed_tasks

    return resolve_managed_tasks(factory, selected)


def managed_task_header_message(prompt: str, operation: str) -> str | None:
    """Keep marked watchers private even when their owning document is unavailable."""
    target = watcher_target(prompt)
    return None if target is None else _header_message(target, operation)


def _header_message(target: WatcherTarget, operation: str) -> str:
    """The share or clone refusal for a marked watcher, read from its header alone."""
    if target.kind == "slack_binding":
        return (
            "Slack managers must remain private"
            if operation == "share"
            else "Slack managers cannot be cloned"
        )
    return managed_task_message(target.provider)


def manager_ownership_policy(_request: Any, task: Any, operation: str) -> None:
    """Keep marked watchers private and prevent independent clones."""
    from omnigent.errors import ErrorCode, OmnigentError

    target = watcher_target(task.prompt)
    if target is None:
        return
    if target.kind == "slack_binding":
        code = ErrorCode.FORBIDDEN if operation == "share" else ErrorCode.INVALID_INPUT
    else:
        code = ErrorCode.CONFLICT
    raise OmnigentError(_header_message(target, operation), code=code)
