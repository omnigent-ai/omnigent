"""Built-in trigger check adapters for the GitHub and Jira trigger templates.

Each adapter asks the source's search tool for anything in the trigger's scope created
(or, for coarse events, updated) since the check's window. Conditions are never sent, so a
"new" answer can be wrong in the safe direction: the poll is sent and the agent decides.
A scope or event this module does not express exactly gets no check.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from omnigent.server.scheduled.trigger_check import (
    TRIGGER_CHECK_PAGE_SIZE,
    CheckResult,
    PlannedCall,
    is_ambiguous_tool_name,
    register_trigger_check_adapter,
    tool_shape,
    trigger_check_adapter,
)

GITHUB_SOURCE = "github"
JIRA_SOURCE = "jira"

# The GitHub search tools of the official GitHub MCP server, by their bare names. The
# issue tool returns only issues for a query without an is: qualifier, so pull requests
# use the pull request tool when the server lists it.
_GITHUB_SEARCH_TOOL = "search_issues"
_GITHUB_PULLS_TOOL = "search_pull_requests"
# The JQL search tool of the Jira vendor's MCP server, by its bare name.
_JQL_SEARCH_TOOL = "searchJiraIssuesUsingJql"

# GitHub events → (qualifier the prompt's search adds, qualifier-by-time field). Review
# requests are found by update time, since a request does not create anything. "any" has
# no entry: one search cannot cover both issues and pull requests, so it is polled normally.
_GITHUB_EVENTS: dict[str, tuple[str, str]] = {
    "issue": ("is:issue", "created"),
    "pr": ("is:pr", "created"),
    "review": ("is:pr", "updated"),
}
# Jira events → the JQL time field. Assignments are found by update time.
_JIRA_EVENTS: dict[str, str] = {"created": "created", "assigned": "updated"}

# The scope encodings the template compilers produce: a comma list of owner/repo names.
_GITHUB_REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_GITHUB_OPERATORS = (None, "is", "in")
_JIRA_OPERATORS = (None, "is", "in")
# Jira's pagination fields that, when set, say more results exist beyond this page.
_JIRA_NEXT_PAGE_FIELDS = ("nextPageToken", "nextPage")


def _scope_entries(config: Mapping[str, Any]) -> list[str] | None:
    """The comma-separated entries of the scope, or ``None`` when it is not a non-empty string."""
    scope = config.get("scope")
    if not isinstance(scope, str):
        return None
    entries = [part.strip() for part in scope.split(",") if part.strip()]
    return entries or None


def _event(config: Mapping[str, Any], events: Mapping[str, Any]) -> Any | None:
    event = config.get("event")
    return events.get(event) if isinstance(event, str) else None


def _parse_output(output: Any) -> Any | None:
    """The JSON value of a tool's output, or ``None`` when it is not JSON."""
    if not isinstance(output, str):
        return output
    try:
        return json.loads(output)
    except ValueError:
        return None


def _is_count_or_absent(value: Any) -> bool:
    """Whether a count field is missing or an integer, so it can be trusted."""
    return value is None or (isinstance(value, int) and not isinstance(value, bool))


def _github_string(value: datetime) -> str:
    """A search timestamp in the UTC form GitHub search reads, e.g. ``2030-01-01T12:00:00Z``."""
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _jql_string(value: str) -> str:
    """A JQL string literal, escaped the way the trigger template's JQL compiler escapes it."""
    return '"' + value.strip().replace("\\", "\\\\").replace('"', '\\"') + '"'


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _github_key(item: Any, versioned: bool) -> str | None:
    """A GitHub item's key: its URL, else its node ID, else its repository and number.

    A versioned key appends the item's ``updated_at``, so a later update is a new key.
    """
    if not isinstance(item, Mapping):
        return None
    key = _text(item.get("html_url")) or _text(item.get("node_id"))
    if key is None:
        repository, number = _text(item.get("repository_url")), item.get("number")
        if repository is None or not isinstance(number, int) or isinstance(number, bool):
            return None
        key = f"{repository}#{number}"
    if not versioned:
        return key
    updated = _text(item.get("updated_at"))
    return None if updated is None else f"{key}@{updated}"


def _jira_key(issue: Any, versioned: bool) -> str | None:
    """A Jira issue's key: its key, else its ID, with its update time when versioned."""
    if not isinstance(issue, Mapping):
        return None
    key = _text(issue.get("key")) or _text(issue.get("id"))
    if key is None or not versioned:
        return key
    fields = issue.get("fields")
    updated = _text(fields.get("updated")) if isinstance(fields, Mapping) else None
    updated = updated or _text(issue.get("updated"))
    return None if updated is None else f"{key}@{updated}"


class GithubSearchAdapter:
    """Checks GitHub search for issues or pull requests created or updated since the window."""

    def plan(
        self,
        config: Mapping[str, Any],
        tools: Sequence[Mapping[str, Any]],
        since: datetime,
        _now: datetime,
        /,
    ) -> PlannedCall | None:
        event = _event(config, _GITHUB_EVENTS)
        repos = _scope_entries(config)
        if event is None or repos is None or config.get("scopeOperator") not in _GITHUB_OPERATORS:
            return None
        if not all(_GITHUB_REPO.match(repo) for repo in repos):
            return None
        kind, time_field = event
        # An ambiguous pull request tool declines the check; it never falls back to issues.
        if kind == "is:pr" and is_ambiguous_tool_name(tools, _GITHUB_PULLS_TOOL):
            return None
        pulls = tool_shape(tools, _GITHUB_PULLS_TOOL) if kind == "is:pr" else None
        if pulls is not None and "query" in pulls.properties:
            shape = pulls
        else:
            shape = tool_shape(tools, _GITHUB_SEARCH_TOOL)
        if shape is None or "query" not in shape.properties:
            return None
        parts = [f"repo:{repo}" for repo in repos]
        parts.append(kind)
        parts.append(f"{time_field}:>={_github_string(since)}")
        arguments: dict[str, Any] = {"query": " ".join(parts)}
        page_size: int | None = None
        for name in ("perPage", "per_page"):
            if name in shape.properties:
                arguments[name] = TRIGGER_CHECK_PAGE_SIZE
                page_size = TRIGGER_CHECK_PAGE_SIZE
                break
        if not shape.required <= arguments.keys():
            return None
        return PlannedCall(shape.name, arguments, page_size, versioned=time_field == "updated")

    def items(self, output: Any, _since: datetime, call: PlannedCall, /) -> CheckResult | None:
        parsed = _parse_output(output)
        if isinstance(parsed, list):
            raw, total = parsed, None
        elif isinstance(parsed, dict):
            raw = parsed.get("items")
            total = parsed.get("total_count")
            if not isinstance(raw, list) or not _is_count_or_absent(total):
                return None
        else:
            return None
        keys = [_github_key(item, call.versioned) for item in raw]
        if any(key is None for key in keys):
            return None
        if total is not None:
            # A count below the items returned contradicts itself, so nothing can be said.
            if total < len(raw):
                return None
            complete = total == len(raw)
        else:
            complete = call.page_size is not None and len(raw) < call.page_size
        if isinstance(parsed, dict) and parsed.get("incomplete_results") is True:
            complete = False
        return CheckResult(tuple(key for key in keys if key is not None), complete)


class JiraSearchAdapter:
    """Checks Jira JQL search for tickets created or updated since the window."""

    def plan(
        self,
        config: Mapping[str, Any],
        tools: Sequence[Mapping[str, Any]],
        since: datetime,
        now: datetime,
    ) -> PlannedCall | None:
        shape = tool_shape(tools, _JQL_SEARCH_TOOL)
        if shape is None or "jql" not in shape.properties:
            return None
        time_field = _event(config, _JIRA_EVENTS)
        projects = _scope_entries(config)
        operator = config.get("scopeOperator")
        if time_field is None or projects is None or operator not in _JIRA_OPERATORS:
            return None
        if operator != "in" and len(projects) == 1:
            project_clause = f"project = {_jql_string(projects[0])}"
        else:
            project_clause = f"project in ({', '.join(map(_jql_string, projects))})"
        # Relative minutes, because Jira reads absolute times in the user's time zone.
        minutes = max(1, math.ceil((now - since).total_seconds() / 60) + 1)
        arguments: dict[str, Any] = {"jql": f"{project_clause} AND {time_field} >= -{minutes}m"}
        page_size: int | None = None
        if "maxResults" in shape.properties:
            arguments["maxResults"] = TRIGGER_CHECK_PAGE_SIZE
            page_size = TRIGGER_CHECK_PAGE_SIZE
        if "searchResultMode" in shape.properties:
            arguments["searchResultMode"] = "issues"
        if not shape.required <= arguments.keys():
            return None
        return PlannedCall(shape.name, arguments, page_size, versioned=time_field == "updated")

    def items(self, output: Any, _since: datetime, call: PlannedCall, /) -> CheckResult | None:
        parsed = _parse_output(output)
        if not isinstance(parsed, dict):
            return None
        issues = parsed.get("issues")
        total = parsed.get("total")
        is_last = parsed.get("isLast")
        if not isinstance(issues, list) or not _is_count_or_absent(total):
            return None
        # Counts and flags that contradict the returned page leave nothing to decide on.
        if total is not None and total < len(issues):
            return None
        if is_last is True and total is not None and total != len(issues):
            return None
        keys = [_jira_key(issue, call.versioned) for issue in issues]
        if any(key is None for key in keys):
            return None
        if is_last is True:
            complete = True
        elif total is not None:
            complete = total == len(issues)
        else:
            complete = call.page_size is not None and len(issues) < call.page_size
        # An explicit "more pages" marker is never complete, whatever the page length.
        has_next_page = any(_text(parsed.get(field)) for field in _JIRA_NEXT_PAGE_FIELDS)
        if is_last is False or has_next_page:
            complete = False
        return CheckResult(tuple(key for key in keys if key is not None), complete)


def register_builtin_trigger_check_adapters() -> None:
    """Register the GitHub and Jira adapters, leaving a source that is already registered alone.

    Safe to call more than once, so the server can call it from every wiring path.
    """
    for source, adapter in (
        (GITHUB_SOURCE, GithubSearchAdapter()),
        (JIRA_SOURCE, JiraSearchAdapter()),
    ):
        if trigger_check_adapter(source) is None:
            register_trigger_check_adapter(source, adapter)
