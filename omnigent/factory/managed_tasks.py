"""Resolve document-backed ownership of Factory watcher automations."""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from importlib import resources
from typing import Any, Literal

from omnigent.factory.connection_ids import NUMBER, browse_url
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
class FirstLine:
    """How a rule watcher's forward opens: "<name> <source><separator><number> <event> <url>",
    with the event's own id before the URL for an event that has one."""

    #: Joins the source and the item's number, as "#" in "owner/repo#12".
    separator: str
    #: The pattern of the source the line names, which a rule's save checks too.
    source_pattern: str
    #: The item's URL from the rule's stored scope and instance, the item reference, its
    #: number, the event and the event's own id, if it has one.
    url: Callable[[Mapping[str, Any], str, str, str, str, str | None], str | None]
    #: The source_scope field naming the source on the line, when not its readable name.
    source_field: str | None = None


@dataclass(frozen=True)
class RuleEvent:
    """One event a provider's rules can watch, which a rule's save is checked against. Its
    id rule is :data:`omnigent.factory.connection_ids.EVENT_IDS`' entry of the same name."""

    #: What watching it reads, as its capability's label.
    label: str
    #: The filters that may narrow it, whose meaning is fixed when it occurs. Creation events
    #: take no status, assignee or label, which can change after the item opens.
    filters: frozenset[str] = frozenset()
    #: What its watcher reads each run, or None where this server doesn't read it yet.
    poll: str | None = None
    #: Whether the provider keeps its history, so a run can read back to its check time.
    history_available: bool = True
    #: The provider list it's read from, when other events are read from the same list.
    feed: str | None = None


@dataclass(frozen=True)
class RuleFilter:
    """A filter a provider's watcher reads, narrowing its events to one account's items."""

    #: What its watcher is told, with the filter's value at {value}.
    text: str
    #: The whole value's pattern: the provider's stable id for that account.
    value: str


#: Filter values that name whoever reads them rather than one account.
_ACCOUNT_RELATIVE = frozenset({"me", "@me", "currentuser()"})


@dataclass(frozen=True)
class ConnectionProvider:
    """What differs between the providers a Factory connection can watch.

    Not :class:`omnigent.server.connections_registry.ConnectionProvider`, which wires a
    provider's account connections.
    """

    #: The header's "source", which is also a rule's stored "provider".
    source: str
    #: The display name, as trigger templates write it.
    name: str
    #: The kind of document that owns this provider's watchers.
    kind: WatcherKind
    #: "link" or "connection", as messages name it.
    noun: str
    #: The document field naming a watcher the connection created, which it may delete.
    created_task_field: str
    #: The audit stream for its watcher's lifecycle, if it has one.
    audit_stream: str | None
    #: The MCP services its watcher's agent may load.
    mcp_services: tuple[str, ...] = ()
    #: Whether its replies can post as the Omnigent bot instead of the Lead's account.
    bot_sender: bool = False
    #: The source_scope field holding the source's readable name, for prompts and first lines.
    source_name: str | None = None
    #: How its watcher's forwards open, or None without a rule watcher.
    first_line: FirstLine | None = None
    #: The source_scope fields a rule keeps for its items' URLs, with each value's pattern.
    url_scope_fields: Mapping[str, str] = field(default_factory=dict, hash=False)
    #: How its watcher picks the Owner's account, as personal automations do.
    account_instructions: str = ""
    #: How its watcher finds the source by its stable id, which opens its reads.
    source_lookup: str = ""
    #: The events its rules can watch, by name.
    events: Mapping[str, RuleEvent] = field(default_factory=dict, hash=False)
    #: What its watcher reads each run from a feed, in place of each event's own read, when
    #: a rule watches more than one of the feed's events.
    feed_polls: Mapping[str, str] = field(default_factory=dict, hash=False)
    #: The filters its watcher reads, by name.
    filters: Mapping[str, RuleFilter] = field(default_factory=dict, hash=False)
    #: Whether this server runs its rules' watchers. Start, Repair and the fire refuse any
    #: other provider's, and Resume leaves its watcher paused; stop and retire still run.
    live: bool = False

    def rule_refusal(self, events: Sequence[object], filters: Mapping[str, object]) -> str | None:
        """Why a rule can't watch *events* narrowed by *filters*, or None when it can: each
        filter must narrow every event, by one account's stable id."""
        watched: dict[str, RuleEvent] = {}
        for event in events:
            if not isinstance(event, str) or event not in self.events:
                return f"{self.name} rules can't watch {event}"
            watched[event] = self.events[event]
        for name, value in filters.items():
            unsupported = [event for event, entry in watched.items() if name not in entry.filters]
            if unsupported:
                return f"{self.name} {unsupported[0]} events can't be narrowed by {name}"
            if isinstance(value, str) and value.casefold() in _ACCOUNT_RELATIVE:
                return f"Give the {name} filter an account's stable id, not {value}"
            # Only a filter its watcher reads is kept, and only by a value that is all id.
            read = self.filters.get(name)
            if read is None:
                return f"This server can't narrow {self.name} rules by {name}"
            if not isinstance(value, str) or not re.fullmatch(read.value, value):
                return f"Give the {name} filter an account's stable id"
        return None

    def owner(self, payload: Mapping[str, Any]) -> str | None:
        """The account a document's watcher runs as, which cleanup acts as too, or None when
        it isn't a string.

        Every connection records it as ``account_ref.principal_user_id``. A Slack link saved
        before links recorded it ran as the person who linked it, its ``linked_by``.
        """
        account = payload.get("account_ref")
        if account is None and self.kind == "slack_binding":
            value = payload.get("linked_by")
        else:
            value = account.get("principal_user_id") if isinstance(account, Mapping) else None
        return value if isinstance(value, str) else None


def _rule(source: str, name: str, source_name: str, **details: Any) -> ConnectionProvider:
    return ConnectionProvider(
        source,
        name,
        "connection_rule",
        "connection",
        "manager_task_id",
        None,
        source_name=source_name,
        **details,
    )


#: The read text rule watchers share with the web's trigger templates, which import it from
#: the copy scripts/gen_connection_reads.py writes. Each provider maps fragment names to text.
_READS: Mapping[str, Mapping[str, str]] = json.loads(
    resources.files("omnigent.factory").joinpath("connection_reads.json").read_text("utf-8")
)
_GITHUB_READS = _READS["github"]
# A pull request's forward links its own page, the html_url the API lists for it.
_GITHUB = FirstLine(
    "#",
    r"[A-Za-z0-9-]{1,39}/[A-Za-z0-9._-]{1,100}",
    lambda scope, _instance, _item, number, event, _token: (
        f"https://github.com/{scope['repository']}/"
        f"{'issues' if event == 'issue_opened' else 'pull'}/{number}"
    ),
)
_JIRA = FirstLine(
    "-",
    r"[A-Z][A-Z0-9_]{1,9}",
    lambda scope, _instance, item, _number, _event, _token: (
        browse_url(scope["site_url"], item) if isinstance(scope.get("site_url"), str) else None
    ),
)
# A service's name may hold spaces, so a forward names the service by its id.
_PAGERDUTY = FirstLine(
    "#",
    r"[A-Z0-9]{1,32}",
    lambda _scope, instance, _item, _number, _event, token: (
        f"https://{instance}/incidents/{token}"
    ),
    source_field="service_id",
)


#: Every provider, keyed by source. Rule providers stay in the order responses list them.
PROVIDERS = {
    provider.source: provider
    for provider in (
        ConnectionProvider(
            "slack",
            "Slack",
            "slack_binding",
            "link",
            "created_manager_task_id",
            "slack_audit",
            mcp_services=("slack",),
            bot_sender=True,
        ),
        _rule(
            "jira",
            "Jira",
            "project",
            first_line=_JIRA,
            url_scope_fields={"site_url": r"https://[A-Za-z0-9-]{1,63}\.atlassian\.net"},
            events={
                "issue_created": RuleEvent(
                    "Visible issue creation",
                    poll=_READS["jira"]["rule_issue_created"],
                ),
                "assignee_changed": RuleEvent(
                    "Complete issue changelog required",
                    frozenset({"assignee_id"}),
                ),
            },
        ),
        _rule(
            "linear",
            "Linear",
            "team",
            url_scope_fields={"url_key": r"[a-z0-9-]{1,64}"},
            events={"issue_created": RuleEvent("Visible team issue creation")},
        ),
        _rule(
            "github",
            "GitHub",
            "repository",
            first_line=_GITHUB,
            account_instructions=_GITHUB_READS["account_instructions"],
            source_lookup=_GITHUB_READS["rule_lookup"],
            events={
                "issue_opened": RuleEvent(
                    "Visible issue creation",
                    frozenset({"author_id"}),
                    poll=_GITHUB_READS["rule_issue_opened"],
                    feed="issues",
                ),
                "pr_opened": RuleEvent(
                    "Visible pull request creation",
                    frozenset({"author_id"}),
                    poll=_GITHUB_READS["rule_pr_opened"],
                    feed="issues",
                ),
                "review_requested": RuleEvent(
                    "Review request event history required; reviewer filters match users, "
                    "not team requests",
                    frozenset({"reviewer_id"}),
                    poll=_GITHUB_READS["rule_review_requested"],
                ),
            },
            feed_polls={"issues": _GITHUB_READS["rule_issue_and_pr_opened"]},
            filters={
                "author_id": RuleFilter(_GITHUB_READS["filter_author_id"], NUMBER),
                "reviewer_id": RuleFilter(_GITHUB_READS["filter_reviewer_id"], NUMBER),
            },
            live=True,
        ),
        _rule(
            "pagerduty",
            "PagerDuty",
            "service",
            first_line=_PAGERDUTY,
            events={"incident_created": RuleEvent("Incident creation, all statuses")},
        ),
    )
}
SLACK = PROVIDERS["slack"]
#: A tuple, so membership tests accept stored values that may be unhashable.
RULE_PROVIDERS = tuple(
    source for source, provider in PROVIDERS.items() if provider.kind == "connection_rule"
)
#: The rule providers whose rules may be saved and started.
LIVE_RULE_PROVIDERS = tuple(source for source in RULE_PROVIDERS if PROVIDERS[source].live)
_logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class WatcherTarget:
    project_id: str
    connection_id: str
    kind: WatcherKind
    # The header's provider; not part of the document's key.
    provider: str | None = field(default=None, compare=False)


def _header_settings(prompt: str) -> dict[str, Any] | None:
    """The settings of *prompt*'s watcher header, read only within its bound."""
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
    return config if isinstance(config, dict) else None


def watcher_target(prompt: str) -> WatcherTarget | None:
    """Read a bounded header; the document, rather than its text, proves ownership."""
    config = _header_settings(prompt)
    if config is None or not isinstance(target := config.get("factoryTarget"), dict):
        return None
    source, project = config.get("source"), target.get("projectId")
    binding, rule = target.get("bindingId"), target.get("ruleId")
    # A Slack link's header names its binding, and a rule's names the rule.
    connection, kind = (rule, "connection_rule") if binding is None else (binding, "slack_binding")
    provider = PROVIDERS.get(source) if isinstance(source, str) else None
    if provider is None or provider.kind != kind:
        return None
    if not isinstance(project, str) or not isinstance(connection, str):
        return None
    if parse_id(project) != project or parse_id(connection) != connection:
        return None
    return WatcherTarget(project, connection, kind, provider.source)


def watcher_scope(prompt: str) -> str | None:
    """The channel or source *prompt*'s watcher header watches."""
    config = _header_settings(prompt)
    scope = config.get("scope") if config is not None else None
    return scope if isinstance(scope, str) else None


def watcher_header(config: Mapping[str, Any]) -> str:
    """The header line :func:`watcher_target` reads, with markup characters escaped."""
    text = json.dumps(config, separators=(",", ":"), ensure_ascii=False)
    return _HEADER_PREFIX + text.replace("<", "\\u003c").replace(">", "\\u003e") + " -->\n"


def is_connection_watcher(
    prompt: str, project_id: str, connection_id: str, kind: WatcherKind
) -> bool:
    """Whether *prompt*'s header names the watcher of this connection."""
    return watcher_target(prompt) == WatcherTarget(project_id, connection_id, kind)


def document_provider(kind: str, payload: Mapping[str, Any]) -> ConnectionProvider | None:
    """A *kind* document's provider: the kind's only one, or the one its payload names."""
    candidates = [provider for provider in PROVIDERS.values() if provider.kind == kind]
    if len(candidates) == 1:
        return candidates[0]
    return next((p for p in candidates if p.source == payload.get("provider")), None)


def target_provider(target: WatcherTarget) -> ConnectionProvider:
    """The provider *target* names, or its kind's only provider."""
    provider = PROVIDERS.get(target.provider) if target.provider else None
    provider = provider or document_provider(target.kind, {})
    if provider is None:
        raise ValueError(f"A {target.kind} target names its provider")
    return provider


def first_line_source(provider: ConnectionProvider, scope: Mapping[str, Any]) -> str | None:
    """The source a rule's first lines name, from its stored *scope*, or None without one."""
    definition = provider.first_line
    name = None if definition is None else definition.source_field or provider.source_name
    source = scope.get(name) if name is not None else None
    if definition is None or not isinstance(source, str):
        return None
    return source if re.fullmatch(definition.source_pattern, source) else None


def first_line_text(
    provider: ConnectionProvider,
    source: str,
    number: str,
    event: str,
    url: str,
    token: str | None = None,
) -> str:
    """A forward's first line, which the prompt also writes with placeholders; *token* is the
    event's own id, for an event that has one."""
    if provider.first_line is None:
        raise ValueError(f"{provider.name} has no rule watcher")
    line = f"{provider.name} {source}{provider.first_line.separator}{number} {event}"
    return f"{line} {url}" if token is None else f"{line} {token} {url}"


def connection_label(provider: ConnectionProvider) -> str:
    """How messages name one of *provider*'s connections, such as "Slack link"."""
    return f"{provider.name} {provider.noun}"


def start_failed_reason(provider: ConnectionProvider, reason: str) -> str:
    """Why a watcher's first start gave up, for health and the fire path alike."""
    return (
        f"The {provider.name} manager's sandbox didn't start: {reason}. Use Repair to try again."
    )


def lead_not_started_reason(provider: ConnectionProvider) -> str:
    """Why a watcher can't be set up or run while the project's Lead isn't running."""
    return f"Start the Lead, then try again: the {provider.name} manager runs beside it."


def manager_mutation_guard(request: Any, task: Any, action: str) -> Callable[[Any], None] | None:
    """Lock a watcher's Automations changes to its connection; None when nothing is locked."""
    target = watcher_target(task.prompt)
    factory = getattr(request.app.state, "factory", None)
    if (
        target is None
        or factory is None
        or not factory.may_be_enabled()
        or not factory.enabled_for(task.user_id)
    ):
        return None
    from omnigent.factory.beta.watcher_ownership import watcher_lock

    return watcher_lock(factory, task, target, action)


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
        "Use Connections to pause, resume, repair or disconnect it."
    )


def unverified_ownership() -> dict[str, Any]:
    """The ``managed_by`` of a marked task whose ownership the server can't verify."""
    return {"kind": UNVERIFIED, "message": managed_task_message(None)}


def unverified_watchers(tasks: list[Any]) -> dict[str, dict[str, Any]]:
    """Marked tasks whose ownership wasn't read; the guard refuses changes to them."""
    return {task.id: unverified_ownership() for task in tasks if watcher_target(task.prompt)}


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
