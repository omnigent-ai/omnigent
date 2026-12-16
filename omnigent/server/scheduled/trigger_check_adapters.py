"""Built-in trigger check adapters for the GitHub, Jira, Slack and Linear trigger templates.

The GitHub, Jira and Linear adapters ask the source's search or list tool for anything in the
trigger's scope created (or, for coarse events, updated) since the check's window. The Slack
adapter searches each channel for messages posted since the window's start, thread replies
included. Conditions are never sent, so a "new" answer can be wrong in the safe direction: the
poll is sent and the agent decides. A scope or event this module does not express exactly gets
no check.

Linear: one call per team key. An unknown team key reads as an empty result, the same as the
manager's own search would see.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, TypeGuard

from omnigent.server.scheduled.trigger_check import (
    TRIGGER_CHECK_MAX_CALLS,
    TRIGGER_CHECK_PAGE_SIZE,
    CheckResult,
    PlannedCall,
    is_ambiguous_tool_name,
    register_trigger_check_adapter,
    result_within_bounds,
    tool_shape,
    trigger_check_adapter,
)

GITHUB_SOURCE = "github"
JIRA_SOURCE = "jira"
SLACK_SOURCE = "slack"
LINEAR_SOURCE = "linear"

# The GitHub search tools of the official GitHub MCP server, by their bare names. The
# issue tool returns only issues for a query without an is: qualifier, so pull requests
# use the pull request tool when the server lists it.
_GITHUB_SEARCH_TOOL = "search_issues"
_GITHUB_PULLS_TOOL = "search_pull_requests"
# The JQL search tool of the Jira vendor's MCP server, by its bare name.
_JQL_SEARCH_TOOL = "searchJiraIssuesUsingJql"
# The message search of Slack's MCP server, by its bare name. It covers thread replies too.
_SLACK_SEARCH_TOOL = "slack_search_public_and_private"
# The issue lister of Linear's hosted MCP server, by its bare name.
_LINEAR_LIST_TOOL = "list_issues"
# Linear team keys, as the template's scope takes them (for example "ENG").
_LINEAR_TEAM_KEY = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,15}$")
# Slack channel IDs (public, private, group) and channel names, as the scope takes them.
_SLACK_CHANNEL_ID = re.compile(r"^[CG][A-Z0-9]{6,}$")
_SLACK_CHANNEL_NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,79}$")
# The search modifier this adapter writes for a channel, and the pattern that reads it back.
_SLACK_FILTER = re.compile(r"^in:(?:<#([CG][A-Z0-9]{6,})>|#([a-z0-9][a-z0-9._-]{0,79}))$")
# Slack's rendered search result. Quoted message content starts with "> ", and the field
# patterns below apply only to lines that do not, so a quoted marker never counts.
_SLACK_SEARCH_HEADER = re.compile(r"^# Search Results for:")
_SLACK_EMPTY_BODY = "No results found."
_SLACK_MESSAGES_HEADER = re.compile(r"^## Messages \((\d+) results?\)\s*$")
_SLACK_RESULT_HEADER = re.compile(r"^### Result (\d+) of (\d+)\s*$")
_SLACK_CHANNEL_LINE = re.compile(r"^Channel: (\S.*?) \(ID: ([A-Z0-9]+)\)\s*$")
_SLACK_MESSAGE_TS = re.compile(r"^Message_ts: (\d+\.\d+)\s*$")
_SLACK_NO_MORE = "End of results - No more pages available."
_SLACK_MORE = re.compile(r"^For the next page of results use cursor `[^`]+`$")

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
_SLACK_OPERATORS = (None, "is", "in")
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


def _is_type(value: Any, expected: type | tuple[type, ...]) -> bool:
    """Whether a JSON value has one of the expected types. A boolean is never a number."""
    kinds = expected if isinstance(expected, tuple) else (expected,)
    if isinstance(value, bool):
        return bool in kinds
    return isinstance(value, kinds)


def _well_typed(parsed: Mapping[str, Any], fields: Mapping[str, tuple[Any, bool]]) -> bool:
    """Whether every metadata field an adapter consults, when present, has its expected type.

    Each field maps to ``(expected types, nullable)``. An absent field is fine, and a present
    JSON null is fine only when the field is nullable. Any other present value of the wrong
    type makes the reply unrecognized, so the check is unknown rather than read as complete.
    Every adapter validates its completeness fields through this one rule.
    """
    for name, (expected, nullable) in fields.items():
        if name not in parsed:
            continue
        value = parsed[name]
        if value is None and nullable:
            continue
        if not _is_type(value, expected):
            return False
    return True


def _records(values: Any) -> TypeGuard[list[Mapping[str, Any]]]:
    """Whether a list holds only JSON objects; any other item is unrecognized."""
    return isinstance(values, list) and all(isinstance(value, Mapping) for value in values)


def _has_token(value: Any) -> bool:
    """Whether a pagination token or number is present, so more results may exist."""
    return value is not None and value != ""


# The completeness metadata each reply is read for, with the type each field must have.
_GITHUB_REPLY_FIELDS: dict[str, tuple[Any, bool]] = {
    "items": (list, False),
    "total_count": (int, False),
    "incomplete_results": (bool, False),
}
_JIRA_REPLY_FIELDS: dict[str, tuple[Any, bool]] = {
    "issues": (list, False),
    "total": (int, False),
    "isLast": (bool, False),
    "nextPageToken": (str, True),
    "nextPage": ((int, str), True),
}
_LINEAR_REPLY_FIELDS: dict[str, tuple[Any, bool]] = {
    "issues": (list, False),
    "hasNextPage": (bool, False),
    "cursor": (str, True),
}


# The reply fields each adapter's ``items`` reads, which are all a runner sends back: item
# identities, the times a versioned key needs, and the completeness metadata above.
_GITHUB_ITEM_FIELDS: dict[str, Any] = {
    "html_url": True,
    "node_id": True,
    "repository_url": True,
    "number": True,
    "updated_at": True,
}
# GitHub's search may also reply with a bare list of items, which this same selection covers.
GITHUB_REPLY_SELECTION: dict[str, Any] = {
    **dict.fromkeys(_GITHUB_REPLY_FIELDS, True),
    "items": _GITHUB_ITEM_FIELDS,
    **_GITHUB_ITEM_FIELDS,
}
JIRA_REPLY_SELECTION: dict[str, Any] = {
    **dict.fromkeys(_JIRA_REPLY_FIELDS, True),
    "issues": {"key": True, "id": True, "updated": True, "fields": {"updated": True}},
}
SLACK_REPLY_SELECTION: dict[str, Any] = {"results": True, "pagination_info": True}
LINEAR_REPLY_SELECTION: dict[str, Any] = {
    **dict.fromkeys(_LINEAR_REPLY_FIELDS, True),
    "issues": {"id": True},
}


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

    def search_tool_names(self, config: Mapping[str, Any]) -> tuple[str, ...]:
        event = _event(config, _GITHUB_EVENTS)
        if event is None:
            return ()
        kind, _ = event
        if kind == "is:pr":
            return (_GITHUB_PULLS_TOOL, _GITHUB_SEARCH_TOOL)
        return (_GITHUB_SEARCH_TOOL,)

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
        return PlannedCall(
            shape.name,
            arguments,
            page_size,
            versioned=time_field == "updated",
            reply_fields=GITHUB_REPLY_SELECTION,
        )

    def items(self, output: Any, _since: datetime, call: PlannedCall, /) -> CheckResult | None:
        parsed = _parse_output(output)
        if isinstance(parsed, list):
            raw, total, incomplete = parsed, None, False
        elif isinstance(parsed, dict) and _well_typed(parsed, _GITHUB_REPLY_FIELDS):
            raw = parsed.get("items")
            total = parsed.get("total_count")
            incomplete = parsed.get("incomplete_results") is True
        else:
            return None
        if not _records(raw):
            return None
        keys = [_github_key(item, call.versioned) for item in raw]
        if any(key is None for key in keys):
            return None
        if not result_within_bounds([key for key in keys if key is not None], call):
            return None
        if total is not None:
            # A count below the items returned contradicts itself, so nothing can be said.
            if total < len(raw):
                return None
            complete = total == len(raw)
        else:
            complete = call.page_size is not None and len(raw) < call.page_size
        if incomplete:
            complete = False
        return CheckResult(tuple(key for key in keys if key is not None), complete)


class JiraSearchAdapter:
    """Checks Jira JQL search for tickets created or updated since the window."""

    def search_tool_names(self, config: Mapping[str, Any]) -> tuple[str, ...]:
        return () if _event(config, _JIRA_EVENTS) is None else (_JQL_SEARCH_TOOL,)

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
        return PlannedCall(
            shape.name,
            arguments,
            page_size,
            versioned=time_field == "updated",
            reply_fields=JIRA_REPLY_SELECTION,
        )

    def items(self, output: Any, _since: datetime, call: PlannedCall, /) -> CheckResult | None:
        parsed = _parse_output(output)
        if not isinstance(parsed, dict):
            return None
        if not _well_typed(parsed, _JIRA_REPLY_FIELDS):
            return None
        issues = parsed.get("issues")
        total = parsed.get("total")
        is_last = parsed.get("isLast")
        if not _records(issues):
            return None
        keys = [_jira_key(issue, call.versioned) for issue in issues]
        if any(key is None for key in keys):
            return None
        if not result_within_bounds([key for key in keys if key is not None], call):
            return None
        # Counts and flags that contradict the returned page leave nothing to decide on.
        if total is not None and total < len(issues):
            return None
        if is_last is True and total is not None and total != len(issues):
            return None
        if is_last is True:
            complete = True
        elif total is not None:
            complete = total == len(issues)
        else:
            complete = call.page_size is not None and len(issues) < call.page_size
        # An explicit "more pages" marker is never complete, whatever the page length.
        has_next_page = any(_has_token(parsed.get(field)) for field in _JIRA_NEXT_PAGE_FIELDS)
        if is_last is False or has_next_page:
            complete = False
        return CheckResult(tuple(key for key in keys if key is not None), complete)


def _slack_channel_modifier(entry: str) -> str | None:
    """The search modifier for one scope entry, a channel ID or a channel name, else ``None``."""
    if _SLACK_CHANNEL_ID.match(entry):
        return f"in:<#{entry}>"
    name = entry.removeprefix("#")
    return f"in:#{name}" if _SLACK_CHANNEL_NAME.match(name) else None


def _slack_scope_of_call(call: PlannedCall) -> tuple[str | None, str | None] | None:
    """The (channel ID, channel name) a planned search names; one of them is ``None``."""
    filters = call.arguments.get("filters")
    match = _SLACK_FILTER.match(filters) if isinstance(filters, str) else None
    return None if match is None else (match.group(1), match.group(2))


def _slack_pagination_complete(pagination: str) -> bool | None:
    """Whether the result is the last page, or ``None`` for wording this adapter does not know."""
    sentence = pagination.strip()
    if sentence == _SLACK_NO_MORE:
        return True
    return False if _SLACK_MORE.match(sentence) else None


def _slack_result_keys(
    results: str, scope: tuple[str | None, str | None], page_size: int
) -> tuple[str, ...] | None:
    """The message keys of a rendered search result, or ``None`` if any part is not understood."""
    lines = results.split("\n")
    if not _SLACK_SEARCH_HEADER.match(lines[0]):
        return None
    body = [line for line in lines[1:] if line.strip()]
    if body == [_SLACK_EMPTY_BODY]:
        return ()
    messages = _SLACK_MESSAGES_HEADER.match(body[0]) if body else None
    if messages is None:
        return None
    total = int(messages.group(1))
    if total > page_size:
        return None
    blocks: list[list[str]] = []
    for line in body[1:]:
        result = _SLACK_RESULT_HEADER.match(line)
        if result is not None:
            index, of = int(result.group(1)), int(result.group(2))
            if of != total or index != len(blocks) + 1:
                return None
            blocks.append([])
        elif blocks:
            blocks[-1].append(line)
        else:
            return None
    if len(blocks) != total:
        return None
    channel_id, channel_name = scope
    keys: list[str] = []
    for block in blocks:
        fields = [line for line in block if not line.startswith(">")]
        stamps = [m.group(1) for line in fields if (m := _SLACK_MESSAGE_TS.match(line))]
        channels = [m for line in fields if (m := _SLACK_CHANNEL_LINE.match(line))]
        if len(stamps) != 1 or len(channels) != 1:
            return None
        block_name, block_id = channels[0].group(1), channels[0].group(2)
        if channel_id is not None and block_id != channel_id:
            return None
        if channel_name is not None and block_name != f"#{channel_name}":
            return None
        keys.append(f"{block_id}:{stamps[0]}")
    return tuple(keys)


class SlackSearchAdapter:
    """Checks Slack search for messages posted in each scoped channel since the window's start."""

    def search_tool_names(self, config: Mapping[str, Any]) -> tuple[str, ...]:
        return () if config.get("event") != "posted" else (_SLACK_SEARCH_TOOL,)

    def plan(
        self,
        config: Mapping[str, Any],
        tools: Sequence[Mapping[str, Any]],
        since: datetime,
        _now: datetime,
        /,
    ) -> tuple[PlannedCall, ...] | None:
        if config.get("event") != "posted" or config.get("scopeOperator") not in _SLACK_OPERATORS:
            return None
        entries = _scope_entries(config)
        if entries is None or len(entries) > TRIGGER_CHECK_MAX_CALLS:
            return None
        modifiers: list[str] = []
        for entry in entries:
            modifier = _slack_channel_modifier(entry)
            if modifier is None:
                return None
            modifiers.append(modifier)
        shape = tool_shape(tools, _SLACK_SEARCH_TOOL)
        if shape is None or not {"filters", "after"} <= shape.properties:
            return None
        # Each optional argument is sent only when the schema declares it. The search
        # covers the window's start onward, oldest messages last; no keywords or other filters.
        optional: dict[str, Any] = {
            "limit": TRIGGER_CHECK_PAGE_SIZE,
            "sort": "timestamp",
            "sort_dir": "desc",
            "response_format": "detailed",
            "include_context": False,
            "include_bots": True,
            "natural_language_query": "",
        }
        shared = {key: value for key, value in optional.items() if key in shape.properties}
        shared["after"] = str(math.floor(since.timestamp()))
        if not shape.required <= {"filters", *shared}:
            return None
        page_size = TRIGGER_CHECK_PAGE_SIZE if "limit" in shape.properties else None
        return tuple(
            PlannedCall(
                shape.name,
                {**shared, "filters": modifier},
                page_size,
                reply_fields=SLACK_REPLY_SELECTION,
            )
            for modifier in modifiers
        )

    def items(self, output: Any, _since: datetime, call: PlannedCall, /) -> CheckResult | None:
        parsed = _parse_output(output)
        if not isinstance(parsed, dict):
            return None
        results, pagination = parsed.get("results"), parsed.get("pagination_info")
        scope = _slack_scope_of_call(call)
        if not (isinstance(results, str) and isinstance(pagination, str)) or scope is None:
            return None
        complete = _slack_pagination_complete(pagination)
        page_size = call.page_size if call.page_size is not None else TRIGGER_CHECK_PAGE_SIZE
        keys = _slack_result_keys(results, scope, page_size)
        if complete is None or keys is None:
            return None
        if not result_within_bounds(keys, call):
            return None
        return CheckResult(keys, complete)


def _iso_utc(value: datetime) -> str:
    """An ISO 8601 UTC timestamp, e.g. ``2030-01-01T12:00:00Z``."""
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class LinearIssueAdapter:
    """Checks Linear teams for issues created since the window's start."""

    def search_tool_names(self, config: Mapping[str, Any]) -> tuple[str, ...]:
        return () if config.get("event") != "created" else (_LINEAR_LIST_TOOL,)

    def plan(
        self,
        config: Mapping[str, Any],
        tools: Sequence[Mapping[str, Any]],
        since: datetime,
        _now: datetime,
        /,
    ) -> tuple[PlannedCall, ...] | None:
        if (
            config.get("event") != "created"
            or config.get("scopeOperator") not in _GITHUB_OPERATORS
        ):
            return None
        teams = _scope_entries(config)
        if teams is None or len(teams) > TRIGGER_CHECK_MAX_CALLS:
            return None
        if not all(_LINEAR_TEAM_KEY.match(team) for team in teams):
            return None
        shape = tool_shape(tools, _LINEAR_LIST_TOOL)
        if shape is None or not {"team", "createdAt"} <= shape.properties:
            return None
        base: dict[str, Any] = {"createdAt": _iso_utc(since)}
        page_size: int | None = None
        if "orderBy" in shape.properties:
            base["orderBy"] = "createdAt"
        if "limit" in shape.properties:
            base["limit"] = TRIGGER_CHECK_PAGE_SIZE
            page_size = TRIGGER_CHECK_PAGE_SIZE
        if "fields" in shape.properties:
            base["fields"] = ["id", "createdAt"]
        if not shape.required <= {"team", *base}:
            return None
        return tuple(
            PlannedCall(
                shape.name, {**base, "team": team}, page_size, reply_fields=LINEAR_REPLY_SELECTION
            )
            for team in teams
        )

    def items(self, output: Any, _since: datetime, call: PlannedCall, /) -> CheckResult | None:
        parsed = _parse_output(output)
        if not isinstance(parsed, dict):
            return None
        if not _well_typed(parsed, _LINEAR_REPLY_FIELDS):
            return None
        issues, has_next = parsed.get("issues"), parsed.get("hasNextPage")
        team = call.arguments.get("team")
        if not (_records(issues) and isinstance(has_next, bool) and isinstance(team, str)):
            return None
        if len(issues) > TRIGGER_CHECK_PAGE_SIZE:
            return None
        # A cursor with no further page contradicts the flag, so nothing can be said.
        if has_next is False and parsed.get("cursor"):
            return None
        keys = []
        for issue in issues:
            identifier = issue.get("id")
            if not isinstance(identifier, str) or not identifier:
                return None
            keys.append(f"{team}:{identifier}")
        if not result_within_bounds(keys, call):
            return None
        return CheckResult(tuple(keys), has_next is False)


def register_builtin_trigger_check_adapters() -> None:
    """Register the built-in adapters, leaving a source that is already registered alone.

    GitHub, Jira, Slack and Linear. Safe to call more than once, so the server can call it from
    every wiring path.
    """
    for source, adapter in (
        (GITHUB_SOURCE, GithubSearchAdapter()),
        (JIRA_SOURCE, JiraSearchAdapter()),
        (SLACK_SOURCE, SlackSearchAdapter()),
        (LINEAR_SOURCE, LinearIssueAdapter()),
    ):
        if trigger_check_adapter(source) is None:
            register_trigger_check_adapter(source, adapter)
