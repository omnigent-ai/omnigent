"""Unit tests for the built-in GitHub and Jira trigger check adapters. Synthetic data only."""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from omnigent.server.scheduled import trigger_check as trigger_check_module
from omnigent.server.scheduled.trigger_check import (
    TRIGGER_CHECK_MAX_RECORDS,
    TRIGGER_CHECK_PAGE_SIZE,
    CheckResult,
    PlannedCall,
    project_tool_output,
    register_trigger_check_adapter,
    trigger_check_adapter,
)
from omnigent.server.scheduled.trigger_check_adapters import (
    GITHUB_REPLY_SELECTION,
    JIRA_REPLY_SELECTION,
    LINEAR_REPLY_SELECTION,
    SLACK_REPLY_SELECTION,
    GithubSearchAdapter,
    JiraSearchAdapter,
    LinearIssueAdapter,
    SlackSearchAdapter,
    register_builtin_trigger_check_adapters,
)

SINCE = datetime(2030, 1, 1, 12, 0, tzinfo=UTC)
NOW = SINCE + timedelta(minutes=10, seconds=30)
GITHUB_TOOL = "github__search_issues"
JIRA_TOOL = "atlassian__searchJiraIssuesUsingJql"
ITEM_URL = "https://example.test/owner/repo/issues/1"
PAGE = TRIGGER_CHECK_PAGE_SIZE


@pytest.fixture(autouse=True)
def empty_registry(monkeypatch: pytest.MonkeyPatch) -> dict:
    adapters: dict = {}
    monkeypatch.setattr(trigger_check_module, "_ADAPTERS", adapters)
    return adapters


# Argument types as the real tool schemas declare them: GitHub perPage is a number, Jira
# maxResults and Slack limit are integers, Slack's include flags are booleans, and Linear's
# fields is an array of strings. Any other argument is a string.
_ARGUMENT_TYPES: dict[str, str] = {
    "perPage": "number",
    "per_page": "number",
    "maxResults": "integer",
    "limit": "integer",
    "include_context": "boolean",
    "include_bots": "boolean",
    "fields": "array",
}


def _argument_schema(kind: str) -> dict[str, Any]:
    if kind == "array":
        return {"type": "array", "items": {"type": "string"}}
    return {"type": kind}


def _tool(
    name: str,
    properties: list[str],
    required: list[str] | None = None,
    types: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """A tool schema as the runner lists it: the input schema under ``parameters``."""
    declared = {**_ARGUMENT_TYPES, **(types or {})}
    return {
        "name": name,
        "parameters": {
            "type": "object",
            "properties": {
                prop: _argument_schema(declared.get(prop, "string")) for prop in properties
            },
            "required": required or [],
        },
    }


def _github_tools(properties=("query", "perPage"), required=("query",)) -> list[dict]:
    return [_tool(GITHUB_TOOL, list(properties), list(required))]


def _jira_tools(properties=("jql", "maxResults", "searchResultMode"), required=("jql",)):
    return [_tool(JIRA_TOOL, list(properties), list(required))]


def _github_config(event: str = "issue", scope: str = "owner/repo, other/repo2", **extra):
    return {"source": "github", "event": event, "scope": scope, **extra}


def _jira_config(event: str = "created", scope: str = "ES, OPS", **extra):
    return {"source": "jira", "event": event, "scope": scope, **extra}


def _call(page_size: int | None = PAGE, *, versioned: bool = False) -> PlannedCall:
    """The planned call that produced an output, as the adapter's ``items`` receives it."""
    return PlannedCall("source__search", {}, page_size, versioned=versioned)


# GitHub planning


@pytest.mark.parametrize(
    ("event", "expected"),
    [
        (
            "issue",
            "repo:owner/repo repo:other/repo2 is:issue created:>=2030-01-01T12:00:00Z",
        ),
        ("pr", "repo:owner/repo repo:other/repo2 is:pr created:>=2030-01-01T12:00:00Z"),
        (
            "review",
            "repo:owner/repo repo:other/repo2 is:pr updated:>=2030-01-01T12:00:00Z",
        ),
    ],
)
def test_github_plans_a_scope_and_time_query_per_event(event: str, expected: str) -> None:
    planned = GithubSearchAdapter().plan(_github_config(event), _github_tools(), SINCE, NOW)

    # Review requests are found by update time, so their keys must carry the update time.
    versioned = "updated:>=" in expected
    assert planned == PlannedCall(
        GITHUB_TOOL,
        {"query": expected, "perPage": PAGE},
        PAGE,
        versioned=versioned,
        reply_fields=GITHUB_REPLY_SELECTION,
    )


def test_github_uses_the_snake_case_page_size_when_that_is_the_schema() -> None:
    tools = _github_tools(properties=("query", "per_page"))

    planned = GithubSearchAdapter().plan(_github_config(), tools, SINCE, NOW)

    assert planned is not None
    assert set(planned.arguments) == {"query", "per_page"}
    assert planned.arguments["per_page"] == PAGE
    assert planned.page_size == PAGE


def test_github_requests_no_page_size_the_schema_does_not_have() -> None:
    tools = _github_tools(properties=("query",))

    planned = GithubSearchAdapter().plan(_github_config(), tools, SINCE, NOW)

    assert planned is not None
    assert set(planned.arguments) == {"query"}
    assert planned.page_size is None


@pytest.mark.parametrize(
    ("tools", "config"),
    [
        pytest.param(
            _github_tools(properties=("query", "cursor"), required=("query", "cursor")),
            _github_config(),
            id="unfillable-required-argument",
        ),
        pytest.param(_github_tools(), _github_config("any"), id="any-is-polled-normally"),
        pytest.param(_github_tools(), _github_config(scope="acme"), id="org-scope-not-owner-repo"),
        pytest.param(
            _github_tools(), _github_config(scope="owner/repo; is:open"), id="unsafe-entry"
        ),
        pytest.param(
            [_tool("unrelated__search_issues", ["query", "perPage"], ["query"]), *_github_tools()],
            _github_config(),
            id="duplicate-issue-tool-listed-first",
        ),
        pytest.param(
            [*_github_tools(), _tool("other__search_issues", ["query", "perPage"], ["query"])],
            _github_config(),
            id="duplicate-issue-tool-listed-last",
        ),
        pytest.param(
            [
                *_github_tools(),
                _tool("github__search_pull_requests", ["query"], ["query"]),
                _tool("other__search_pull_requests", ["query"], ["query"]),
            ],
            _github_config("pr"),
            id="duplicate-pull-request-tool-declines-rather-than-falling-back",
        ),
    ],
)
def test_github_declines_what_it_cannot_express_exactly(tools, config) -> None:
    assert GithubSearchAdapter().plan(config, tools, SINCE, NOW) is None


# GitHub items


def _issue(number: int) -> dict[str, Any]:
    return {"html_url": f"https://example.test/owner/repo/issues/{number}"}


PULL_REQUEST_URL = "https://example.test/example-org/example-repo/pull/7"
ISSUE_URL = "https://example.test/example-org/example-repo/issues/8"
REPOSITORY_URL = "https://example.test/api/v3/repos/example-org/example-repo"
# The shape the official GitHub MCP server returns for search_issues, reduced to the fields
# the adapter reads plus the ones it ignores. A query with is:pr returns pull requests.
PULL_REQUEST_SEARCH_RESULT = json.dumps(
    {
        "total_count": 1,
        "incomplete_results": False,
        "items": [
            {
                "html_url": PULL_REQUEST_URL,
                "node_id": "PR_example_7",
                "number": 7,
                "repository_url": REPOSITORY_URL,
                "title": "Example pull request",
                "state": "open",
                "created_at": "2030-01-01T12:05:00Z",
                "updated_at": "2030-01-01T12:05:00Z",
                "pull_request": {"url": REPOSITORY_URL + "/pulls/7"},
            }
        ],
    }
)
ISSUE_SEARCH_RESULT = json.dumps(
    {
        "total_count": 1,
        "incomplete_results": False,
        "items": [
            {
                "html_url": ISSUE_URL,
                "node_id": "I_example_8",
                "number": 8,
                "repository_url": REPOSITORY_URL,
                "title": "Example issue",
                "state": "open",
                "created_at": "2030-01-01T12:05:00Z",
                "updated_at": "2030-01-01T12:05:00Z",
                "assignee": None,
                "assignees": [],
                "labels": [{"name": "example-label"}],
            }
        ],
    }
)


# Replies the adapter reads into a usable or incomplete result.
@pytest.mark.parametrize(
    ("output", "page_size", "expected"),
    [
        pytest.param(
            json.dumps({"total_count": 1, "items": [_issue(1)]}),
            PAGE,
            CheckResult((_issue(1)["html_url"],), True),
            id="counted-and-complete",
        ),
        pytest.param(
            json.dumps({"total_count": 2, "items": [_issue(1)]}),
            PAGE,
            CheckResult((_issue(1)["html_url"],), False),
            id="count-exceeds-items",
        ),
        pytest.param(
            json.dumps({"total_count": 0, "items": []}),
            PAGE,
            CheckResult((), True),
            id="empty-and-counted",
        ),
        pytest.param(
            json.dumps({"items": [{"node_id": "N1"}]}),
            PAGE,
            CheckResult(("N1",), True),
            id="no-count-short-page",
        ),
        pytest.param(
            json.dumps({"total_count": 1, "incomplete_results": True, "items": [_issue(1)]}),
            PAGE,
            CheckResult((_issue(1)["html_url"],), False),
            id="incomplete-results-flag",
        ),
        pytest.param(
            json.dumps({"items": [{"node_id": "N1"}]}),
            None,
            CheckResult(("N1",), False),
            id="no-count-and-no-page-size",
        ),
        pytest.param(
            json.dumps({"items": [{"node_id": f"N{n}"} for n in range(PAGE)]}),
            PAGE,
            CheckResult(tuple(f"N{n}" for n in range(PAGE)), False),
            id="no-count-full-page",
        ),
        pytest.param(
            json.dumps([{"repository_url": "https://example.test/r/x", "number": 7}]),
            PAGE,
            CheckResult(("https://example.test/r/x#7",), True),
            id="top-level-list-keyed-by-repository-and-number",
        ),
        pytest.param(
            PULL_REQUEST_SEARCH_RESULT,
            PAGE,
            CheckResult((PULL_REQUEST_URL,), True),
            id="pull-request-search-result",
        ),
        pytest.param(
            ISSUE_SEARCH_RESULT,
            PAGE,
            CheckResult((ISSUE_URL,), True),
            id="issue-search-result",
        ),
    ],
)
def test_github_items_read_usable_and_incomplete_results(output, page_size, expected) -> None:
    assert GithubSearchAdapter().items(output, SINCE, _call(page_size)) == expected


# Replies the adapter refuses rather than misread.
@pytest.mark.parametrize(
    ("output", "page_size", "expected"),
    [
        pytest.param(
            json.dumps({"total_count": 1, "items": [_issue(1), _issue(2)]}),
            PAGE,
            None,
            id="count-below-items-is-contradictory",
        ),
        pytest.param(
            json.dumps({"total_count": 1, "items": [{"title": "no key"}]}),
            PAGE,
            None,
            id="item-without-a-key",
        ),
        pytest.param(
            '{"total_count": 0, "items": [], "incomplete_results": "true"}',
            PAGE,
            None,
            id="reproduced-string-incomplete-flag",
        ),
        pytest.param(
            '{"total_count": 1.0, "items": [{"html_url": "https://example.test/r/1"}]}',
            PAGE,
            None,
            id="count-as-a-float",
        ),
        pytest.param(
            '{"total_count": 0, "items": [], "incomplete_results": 1}',
            PAGE,
            None,
            id="flag-as-a-number",
        ),
        pytest.param(
            '{"total_count": 1, "items": [{"html_url": 5}]}',
            PAGE,
            None,
            id="numeric-key-is-not-accepted",
        ),
        pytest.param('{"total_count": "0", "items": []}', PAGE, None, id="string-count"),
        pytest.param('{"total_count": true, "items": []}', PAGE, None, id="boolean-count"),
    ],
)
def test_github_items_refuses_malformed_replies(output, page_size, expected) -> None:
    assert GithubSearchAdapter().items(output, SINCE, _call(page_size)) == expected


def test_github_refuses_pages_longer_than_the_one_it_asked_for() -> None:
    page = [_issue(number) for number in range(PAGE + 1)]
    adapter = GithubSearchAdapter()

    # A count claiming completeness cannot certify a truncated view of a larger page.
    assert (
        adapter.items(json.dumps({"total_count": len(page), "items": page}), SINCE, _call(PAGE))
        is None
    )
    # Without pagination metadata the page length alone refuses the reply.
    assert adapter.items(json.dumps({"items": page}), SINCE, _call(PAGE)) is None
    # Without a requested page size, the absolute record bound still refuses a huge page.
    huge_page = [_issue(number) for number in range(TRIGGER_CHECK_MAX_RECORDS + 1)]
    assert (
        adapter.items(
            json.dumps({"total_count": len(huge_page), "items": huge_page}), SINCE, _call(None)
        )
        is None
    )
    # Keys beyond the byte bound are refused, not truncated.
    huge = [{"html_url": "https://example.test/owner/repo/issues/" + "x" * 20_000}]
    assert adapter.items(json.dumps({"total_count": 1, "items": huge}), SINCE, _call(PAGE)) is None


def test_jira_refuses_pages_longer_than_the_one_it_asked_for() -> None:
    page = [_ticket(f"ES-{number}") for number in range(PAGE + 1)]
    adapter = JiraSearchAdapter()

    assert (
        adapter.items(json.dumps({"total": len(page), "issues": page}), SINCE, _call(PAGE)) is None
    )
    assert adapter.items(json.dumps({"issues": page}), SINCE, _call(PAGE)) is None
    huge_page = [_ticket(f"ES-{number}") for number in range(TRIGGER_CHECK_MAX_RECORDS + 1)]
    assert (
        adapter.items(
            json.dumps({"total": len(huge_page), "issues": huge_page}), SINCE, _call(None)
        )
        is None
    )
    huge = [{"key": "ES-" + "x" * 20_000}]
    assert adapter.items(json.dumps({"total": 1, "issues": huge}), SINCE, _call(PAGE)) is None


def test_linear_refuses_keys_beyond_the_byte_bound() -> None:
    issues = [{"id": "x" * 20_000}]

    assert (
        LinearIssueAdapter().items(
            json.dumps({"issues": issues, "hasNextPage": False}), SINCE, LINEAR_CALL
        )
        is None
    )


def _github_pulls_tool(properties=("query", "perPage"), required=("query",)) -> dict:
    return _tool("github__search_pull_requests", list(properties), list(required))


@pytest.mark.parametrize("event", ["pr", "review"])
def test_pull_request_events_use_the_pull_request_tool_when_listed(event) -> None:
    tools = [*_github_tools(), _github_pulls_tool()]

    planned = GithubSearchAdapter().plan(_github_config(event), tools, SINCE, NOW)

    assert planned is not None
    assert planned.tool_name == "github__search_pull_requests"
    assert "is:pr" in planned.arguments["query"]


@pytest.mark.parametrize(
    "tools",
    [
        pytest.param(_github_tools(), id="pull-request-tool-not-listed"),
        pytest.param(
            [*_github_tools(), _github_pulls_tool(properties=("q",), required=())],
            id="pull-request-tool-without-query",
        ),
    ],
)
@pytest.mark.parametrize("event", ["pr", "review"])
def test_pull_request_events_fall_back_to_the_issue_tool_with_is_pr(tools, event) -> None:
    planned = GithubSearchAdapter().plan(_github_config(event), tools, SINCE, NOW)

    assert planned is not None and planned.tool_name == GITHUB_TOOL
    assert "is:pr" in planned.arguments["query"]


def test_issue_events_never_use_the_pull_request_tool() -> None:
    tools = [*_github_tools(), _github_pulls_tool()]

    planned = GithubSearchAdapter().plan(_github_config("issue"), tools, SINCE, NOW)

    assert planned is not None and planned.tool_name == GITHUB_TOOL
    assert "is:issue" in planned.arguments["query"]


# Jira planning


@pytest.mark.parametrize(
    ("event", "scope", "operator", "jql"),
    [
        ("created", "ES, OPS", "in", 'project in ("ES", "OPS") AND created >= -12m'),
        ("assigned", "ES, OPS", "in", 'project in ("ES", "OPS") AND updated >= -12m'),
        ("created", "ES", None, 'project = "ES" AND created >= -12m'),
        ("created", "ES", "is", 'project = "ES" AND created >= -12m'),
        ("created", "ES", "in", 'project in ("ES") AND created >= -12m'),
        (
            "created",
            r'Team "A"\B',
            None,
            r'project = "Team \"A\"\\B" AND created >= -12m',
        ),
    ],
)
def test_jira_plans_a_project_and_relative_time_clause(event, scope, operator, jql) -> None:
    config = _jira_config(
        event, scope, **({} if operator is None else {"scopeOperator": operator})
    )

    planned = JiraSearchAdapter().plan(config, _jira_tools(), SINCE, NOW)

    # 10.5 minutes ago rounds up to 11, plus one minute of margin: 12.
    assert planned == PlannedCall(
        JIRA_TOOL,
        {"jql": jql, "maxResults": PAGE, "searchResultMode": "issues"},
        PAGE,
        versioned=" updated " in jql,
        reply_fields=JIRA_REPLY_SELECTION,
    )


def test_jira_never_expresses_less_than_one_minute() -> None:
    planned = JiraSearchAdapter().plan(_jira_config(), _jira_tools(), NOW, NOW)

    assert planned is not None and planned.arguments["jql"].endswith("created >= -1m")


def test_jira_adds_only_the_arguments_its_schema_declares() -> None:
    tools = _jira_tools(properties=("jql",), required=("jql",))

    planned = JiraSearchAdapter().plan(_jira_config(), tools, SINCE, NOW)

    assert planned == PlannedCall(
        JIRA_TOOL,
        {"jql": 'project in ("ES", "OPS") AND created >= -12m'},
        None,
        reply_fields=JIRA_REPLY_SELECTION,
    )


@pytest.mark.parametrize(
    ("tools", "config"),
    [
        pytest.param(
            _jira_tools(properties=("jql", "cloudId"), required=("jql", "cloudId")),
            _jira_config(),
            id="unfillable-required-argument",
        ),
        pytest.param(
            [*_jira_tools(), _tool("other__searchJiraIssuesUsingJql", ["jql"], ["jql"])],
            _jira_config(),
            id="duplicate-jql-tool",
        ),
    ],
)
def test_jira_declines_what_it_cannot_express_exactly(tools, config) -> None:
    assert JiraSearchAdapter().plan(config, tools, SINCE, NOW) is None


# Jira items


def _ticket(key: str) -> dict[str, Any]:
    return {"key": key}


# Replies the adapter reads into a usable or incomplete result.
@pytest.mark.parametrize(
    ("output", "page_size", "expected"),
    [
        pytest.param(
            json.dumps({"issues": [_ticket("ES-1")], "total": 1}),
            PAGE,
            CheckResult(("ES-1",), True),
            id="counted-and-complete",
        ),
        pytest.param(
            json.dumps({"issues": [_ticket("ES-1")], "total": 5}),
            PAGE,
            CheckResult(("ES-1",), False),
            id="total-exceeds-issues",
        ),
        pytest.param(
            json.dumps({"issues": [_ticket("ES-1")], "isLast": True}),
            PAGE,
            CheckResult(("ES-1",), True),
            id="last-page-flag",
        ),
        pytest.param(
            json.dumps({"issues": [_ticket("ES-1")], "isLast": False, "total": 5}),
            PAGE,
            CheckResult(("ES-1",), False),
            id="not-last-and-counted-short",
        ),
        pytest.param(
            json.dumps({"issues": [_ticket("ES-1")]}),
            PAGE,
            CheckResult(("ES-1",), True),
            id="short-page-without-count",
        ),
        pytest.param(
            json.dumps({"issues": [_ticket("ES-1")]}),
            None,
            CheckResult(("ES-1",), False),
            id="no-count-and-no-page-size",
        ),
        pytest.param(
            json.dumps({"issues": [{"id": "10001"}], "total": 1}),
            PAGE,
            CheckResult(("10001",), True),
            id="keyed-by-id-when-no-key",
        ),
        pytest.param(
            json.dumps({"issues": [], "total": 0}),
            PAGE,
            CheckResult((), True),
            id="empty-and-counted",
        ),
        pytest.param(
            json.dumps({"isLast": False, "issues": []}),
            PAGE,
            CheckResult((), False),
            id="explicit-not-last-with-no-issues",
        ),
        pytest.param(
            json.dumps({"issues": [_ticket("ES-1")], "nextPageToken": "page-2"}),
            PAGE,
            CheckResult(("ES-1",), False),
            id="next-page-token-means-more-results",
        ),
        pytest.param(
            json.dumps({"issues": [], "nextPage": 2}),
            PAGE,
            CheckResult((), False),
            id="reproduced-number-next-page-means-more",
        ),
        pytest.param(
            json.dumps({"issues": [], "nextPageToken": None, "total": 0}),
            PAGE,
            CheckResult((), True),
            id="null-token-means-no-more-pages",
        ),
    ],
)
def test_jira_items_read_usable_and_incomplete_results(output, page_size, expected) -> None:
    assert JiraSearchAdapter().items(output, SINCE, _call(page_size)) == expected


# Replies the adapter refuses rather than misread.
@pytest.mark.parametrize(
    ("output", "page_size", "expected"),
    [
        pytest.param(json.dumps({"issues": [{"summary": "no key"}]}), PAGE, None, id="no-key"),
        pytest.param(
            json.dumps({"isLast": True, "total": 5, "issues": []}),
            PAGE,
            None,
            id="last-page-that-contradicts-its-total",
        ),
        pytest.param(
            json.dumps({"issues": [_ticket("ES-1")], "total": 0}),
            PAGE,
            None,
            id="total-below-issues-is-contradictory",
        ),
        pytest.param(
            json.dumps({"issues": [], "isLast": "false"}),
            PAGE,
            None,
            id="reproduced-string-last-flag",
        ),
        pytest.param(
            json.dumps({"issues": [], "isLast": 0}), PAGE, None, id="last-flag-as-number"
        ),
        pytest.param(json.dumps({"issues": [], "total": True}), PAGE, None, id="total-as-boolean"),
        pytest.param(
            json.dumps({"issues": [], "nextPageToken": 5}), PAGE, None, id="token-as-number"
        ),
        pytest.param(
            json.dumps({"issues": [], "nextPage": True}), PAGE, None, id="next-page-as-boolean"
        ),
        pytest.param(
            json.dumps({"issues": [], "nextPage": {"n": 2}}), PAGE, None, id="next-page-as-object"
        ),
        pytest.param(
            json.dumps({"issues": [{"key": 10001}]}), PAGE, None, id="numeric-key-is-not-accepted"
        ),
        pytest.param('{"issues": [], "total": "0"}', PAGE, None, id="string-total"),
    ],
)
def test_jira_items_refuses_malformed_replies(output, page_size, expected) -> None:
    assert JiraSearchAdapter().items(output, SINCE, _call(page_size)) == expected


# Registration


def test_builtin_adapters_register_once_and_survive_a_second_call(empty_registry) -> None:
    register_builtin_trigger_check_adapters()
    register_builtin_trigger_check_adapters()

    assert isinstance(trigger_check_adapter("github"), GithubSearchAdapter)
    assert isinstance(trigger_check_adapter("jira"), JiraSearchAdapter)
    assert isinstance(trigger_check_adapter("slack"), SlackSearchAdapter)
    assert isinstance(trigger_check_adapter("linear"), LinearIssueAdapter)
    assert set(empty_registry) == {"github", "jira", "slack", "linear"}


def test_a_deployment_adapter_registered_first_is_kept(empty_registry) -> None:
    class Deployment:
        def plan(self, config, tools, since, now):
            return None

        def items(self, output, since, page_size):
            return None

    deployment = Deployment()
    register_trigger_check_adapter("github", deployment)

    register_builtin_trigger_check_adapters()

    assert trigger_check_adapter("github") is deployment
    assert isinstance(trigger_check_adapter("jira"), JiraSearchAdapter)


# Versioned keys: update-based events report an object once per update, not once ever.


def test_github_review_keys_carry_the_update_time() -> None:
    item = {"html_url": ITEM_URL, "updated_at": "2030-01-01T12:05:00Z"}
    output = json.dumps({"total_count": 1, "items": [item]})

    result = GithubSearchAdapter().items(output, SINCE, _call(PAGE, versioned=True))

    assert result == CheckResult((f"{ITEM_URL}@2030-01-01T12:05:00Z",), True)


@pytest.mark.parametrize(
    "item",
    [
        pytest.param({"html_url": ITEM_URL}, id="no-update-time"),
        pytest.param({"html_url": "", "updated_at": "2030-01-01T12:05:00Z"}, id="empty-url"),
        pytest.param({"updated_at": "2030-01-01T12:05:00Z"}, id="no-url"),
    ],
)
def test_github_versioned_items_without_a_key_or_update_time_cannot_be_told(item) -> None:
    output = json.dumps({"total_count": 1, "items": [item]})

    assert GithubSearchAdapter().items(output, SINCE, _call(PAGE, versioned=True)) is None


def test_github_creation_keys_are_identities_even_with_an_update_time() -> None:
    item = {"html_url": ITEM_URL, "updated_at": "2030-01-01T12:05:00Z"}
    output = json.dumps({"total_count": 1, "items": [item]})

    result = GithubSearchAdapter().items(output, SINCE, _call(PAGE, versioned=False))

    assert result == CheckResult((ITEM_URL,), True)


def test_jira_assigned_keys_carry_the_update_time_from_fields_or_top_level() -> None:
    nested = {"key": "ES-1", "fields": {"updated": "2030-01-01T12:05:00.000+0000"}}
    top = {"key": "ES-2", "updated": "2030-01-01T12:06:00.000+0000"}
    output = json.dumps({"issues": [nested, top], "total": 2})

    result = JiraSearchAdapter().items(output, SINCE, _call(PAGE, versioned=True))

    assert result == CheckResult(
        ("ES-1@2030-01-01T12:05:00.000+0000", "ES-2@2030-01-01T12:06:00.000+0000"), True
    )


def test_jira_versioned_keys_without_an_update_time_cannot_be_told() -> None:
    output = json.dumps({"issues": [{"key": "ES-1"}], "total": 1})

    assert JiraSearchAdapter().items(output, SINCE, _call(PAGE, versioned=True)) is None


# Slack: one message search per channel, parsed from the rendered result of Slack's MCP server.

SLACK_TOOL = "slack__slack_search_public_and_private"
SLACK_CHANNEL = "C0123456789"
SLACK_OTHER_CHANNEL = "C0987654321"
SLACK_NAME = "example-room"
SLACK_NO_MORE = "End of results - No more pages available."
SLACK_MORE = "For the next page of results use cursor `c-example`"
SLACK_STAMP = "1800000100.000100"
SLACK_EMPTY_RESULTS = "# Search Results for: \n\nNo results found.\n"
SLACK_PROPERTIES = (
    "filters",
    "after",
    "limit",
    "sort",
    "sort_dir",
    "response_format",
    "include_context",
    "include_bots",
    "natural_language_query",
)
SLACK_AFTER = str(int(SINCE.timestamp()))
SLACK_CALL = PlannedCall(
    SLACK_TOOL, {"filters": f"in:<#{SLACK_CHANNEL}>", "after": SLACK_AFTER}, PAGE
)
SLACK_NAME_CALL = PlannedCall(
    SLACK_TOOL, {"filters": f"in:#{SLACK_NAME}", "after": SLACK_AFTER}, PAGE
)


def _slack_tools(properties=SLACK_PROPERTIES, required=("filters", "after")):
    return [_tool(SLACK_TOOL, list(properties), list(required))]


def _slack_config(scope: str = SLACK_CHANNEL, event: str = "posted", **extra):
    return {"source": "slack", "event": event, "scope": scope, **extra}


def _slack_block(stamp: str, text: str, channel: str = SLACK_CHANNEL) -> list[str]:
    """One result block as Slack's search renders it: the channel, sender, timestamp, and quote."""
    return [
        f"Channel: #{SLACK_NAME} (ID: {channel})",
        "From: Example Person <person@example.test> (ID: U0123456789) ",
        "Time: 2030-01-15 07:00:00 PST",
        f"Message_ts: {stamp}",
        f"Permalink: [link](https://example.test/archives/{channel}/p{stamp.replace('.', '')})",
        "Text: ",
        f"> {text}",
    ]


def _slack_output(*blocks: list[str], total: int | None = None, pagination=SLACK_NO_MORE) -> str:
    """The tool's JSON output for a page of result blocks; ``total`` overrides the stated count."""
    count = len(blocks) if total is None else total
    lines = ["# Search Results for: ", "", f"## Messages ({count} results)"]
    for index, block in enumerate(blocks, start=1):
        lines += [f"### Result {index} of {count}", *block, ""]
    return json.dumps({"results": "\n".join(lines), "pagination_info": pagination})


def _slack_raw(*lines: str, pagination=SLACK_NO_MORE) -> str:
    """The tool's JSON output with the result text given line by line."""
    return json.dumps({"results": "\n".join(lines), "pagination_info": pagination})


def test_slack_plans_one_bounded_search_per_channel() -> None:
    planned = SlackSearchAdapter().plan(_slack_config(), _slack_tools(), SINCE, NOW)

    assert planned == (
        PlannedCall(
            SLACK_TOOL,
            {
                "filters": f"in:<#{SLACK_CHANNEL}>",
                "after": SLACK_AFTER,
                "limit": PAGE,
                "sort": "timestamp",
                "sort_dir": "desc",
                "response_format": "detailed",
                "include_context": False,
                "include_bots": True,
                "natural_language_query": "",
            },
            PAGE,
            reply_fields=SLACK_REPLY_SELECTION,
        ),
    )


def test_slack_sends_only_the_arguments_its_schema_declares() -> None:
    [call] = SlackSearchAdapter().plan(
        _slack_config(), _slack_tools(properties=("filters", "after")), SINCE, NOW
    )

    assert call.arguments == {"filters": f"in:<#{SLACK_CHANNEL}>", "after": SLACK_AFTER}
    assert call.page_size is None


def test_slack_window_start_is_whole_seconds_rounded_down() -> None:
    since = SINCE + timedelta(milliseconds=900)
    [call] = SlackSearchAdapter().plan(_slack_config(), _slack_tools(), since, NOW)

    assert call.arguments["after"] == SLACK_AFTER


@pytest.mark.parametrize("scope", [SLACK_NAME, f"#{SLACK_NAME}"], ids=["bare-name", "hash-name"])
def test_slack_plans_a_channel_name_with_or_without_its_hash(scope: str) -> None:
    [call] = SlackSearchAdapter().plan(_slack_config(scope), _slack_tools(), SINCE, NOW)

    assert call.arguments["filters"] == f"in:#{SLACK_NAME}"


def test_slack_plans_every_channel_of_a_small_scope_in_order() -> None:
    scope = f"{SLACK_CHANNEL}, #{SLACK_NAME}, {SLACK_OTHER_CHANNEL}"
    planned = SlackSearchAdapter().plan(_slack_config(scope), _slack_tools(), SINCE, NOW)

    assert [call.arguments["filters"] for call in planned] == [
        f"in:<#{SLACK_CHANNEL}>",
        f"in:#{SLACK_NAME}",
        f"in:<#{SLACK_OTHER_CHANNEL}>",
    ]


@pytest.mark.parametrize(
    ("tools", "config"),
    [
        pytest.param(_slack_tools(), _slack_config("U0123456789"), id="user-id"),
        pytest.param(_slack_tools(), _slack_config("D0123456789"), id="dm-id"),
        pytest.param(_slack_tools(), _slack_config(event="dm"), id="dm-event"),
        pytest.param(_slack_tools(), _slack_config(event="group_dm"), id="group-dm-event"),
        pytest.param(
            _slack_tools(),
            _slack_config(", ".join(f"C000000{n}" for n in range(6))),
            id="over-the-call-bound",
        ),
        pytest.param(
            _slack_tools(required=("filters", "after", "keywords")),
            _slack_config(),
            id="unfillable-required-argument",
        ),
        pytest.param(
            [
                *_slack_tools(),
                _tool("other__slack_search_public_and_private", ["filters", "after"], ["filters"]),
            ],
            _slack_config(),
            id="ambiguous-tool",
        ),
    ],
)
def test_slack_declines_what_it_cannot_check_exactly(tools, config) -> None:
    assert SlackSearchAdapter().plan(config, tools, SINCE, NOW) is None


def test_slack_no_results_is_complete_with_no_keys() -> None:
    assert SlackSearchAdapter().items(
        _slack_raw(SLACK_EMPTY_RESULTS.rstrip("\n")), SINCE, SLACK_CALL
    ) == CheckResult((), True)


def test_slack_reads_each_message_key_by_channel_and_timestamp_including_thread_replies() -> None:
    # A thread reply is an ordinary result, so the search returns it alongside top-level messages.
    output = _slack_output(
        _slack_block("1800000300.000100", "Newest"),
        _slack_block("1800000200.000100", "Thread reply"),
        _slack_block(SLACK_STAMP, "Oldest"),
    )

    assert SlackSearchAdapter().items(output, SINCE, SLACK_CALL) == CheckResult(
        (
            f"{SLACK_CHANNEL}:1800000300.000100",
            f"{SLACK_CHANNEL}:1800000200.000100",
            f"{SLACK_CHANNEL}:{SLACK_STAMP}",
        ),
        True,
    )


def test_slack_a_name_scope_keys_messages_by_their_channel_id() -> None:
    output = _slack_output(_slack_block(SLACK_STAMP, "text"))

    assert SlackSearchAdapter().items(output, SINCE, SLACK_NAME_CALL) == CheckResult(
        (f"{SLACK_CHANNEL}:{SLACK_STAMP}",), True
    )


def test_slack_a_next_page_is_incomplete() -> None:
    output = _slack_output(_slack_block(SLACK_STAMP, "Only this page"), pagination=SLACK_MORE)

    assert SlackSearchAdapter().items(output, SINCE, SLACK_CALL) == CheckResult(
        (f"{SLACK_CHANNEL}:{SLACK_STAMP}",), False
    )


def test_slack_fields_this_adapter_does_not_read_are_tolerated() -> None:
    block = [*_slack_block(SLACK_STAMP, "text"), "Reactions: example"]

    assert SlackSearchAdapter().items(_slack_output(block), SINCE, SLACK_CALL) == CheckResult(
        (f"{SLACK_CHANNEL}:{SLACK_STAMP}",), True
    )


def test_slack_quoted_markers_in_message_content_are_never_counted() -> None:
    block = [
        *_slack_block(SLACK_STAMP, "text"),
        "> Channel: #example-room (ID: C0987654321)",
        "> Message_ts: 1800000999.000100",
    ]

    assert SlackSearchAdapter().items(_slack_output(block), SINCE, SLACK_CALL) == CheckResult(
        (f"{SLACK_CHANNEL}:{SLACK_STAMP}",), True
    )


@pytest.mark.parametrize(
    "output",
    [
        pytest.param(
            _slack_output(_slack_block(SLACK_STAMP, "text"), total=2), id="count-above-blocks"
        ),
        pytest.param(
            _slack_output(_slack_block(SLACK_STAMP, "text"), total=0), id="count-below-blocks"
        ),
        pytest.param(
            _slack_raw(
                "# Search Results for: ",
                "",
                "## Messages (2 results)",
                "### Result 1 of 2",
                *_slack_block(SLACK_STAMP, "one"),
                "### Result 3 of 2",
                *_slack_block("1800000200.000100", "two"),
            ),
            id="index-gap",
        ),
        pytest.param(
            _slack_raw(
                "# Search Results for: ",
                "",
                "## Messages (2 results)",
                "### Result 1 of 3",
                *_slack_block(SLACK_STAMP, "one"),
                "### Result 2 of 2",
                *_slack_block("1800000200.000100", "two"),
            ),
            id="wrong-total-in-a-header",
        ),
        pytest.param(
            _slack_output(
                *[_slack_block(f"1800000{n:03d}.000100", f"text {n}") for n in range(PAGE + 1)]
            ),
            id="above-the-requested-size",
        ),
        pytest.param(
            _slack_output([*_slack_block(SLACK_STAMP, "t"), "Message_ts: 1800000200.000100"]),
            id="two-message-timestamps",
        ),
        pytest.param(
            _slack_raw(
                "# Search Results for: ",
                "",
                "## Messages (1 results)",
                "Example Person: a concise line with no result blocks",
            ),
            id="concise-body-without-result-blocks",
        ),
    ],
)
def test_slack_results_that_do_not_account_for_every_message_are_unknown(output: str) -> None:
    assert SlackSearchAdapter().items(output, SINCE, SLACK_CALL) is None


def test_slack_a_channel_other_than_the_planned_one_is_unknown() -> None:
    output = _slack_output(_slack_block(SLACK_STAMP, "text", channel=SLACK_OTHER_CHANNEL))

    assert SlackSearchAdapter().items(output, SINCE, SLACK_CALL) is None


def test_slack_a_channel_name_other_than_the_planned_one_is_unknown() -> None:
    block = _slack_block(SLACK_STAMP, "text")
    block[0] = f"Channel: #other-room (ID: {SLACK_CHANNEL})"

    assert SlackSearchAdapter().items(_slack_output(block), SINCE, SLACK_NAME_CALL) is None


@pytest.mark.parametrize(
    "pagination",
    [
        pytest.param("More results may be available.", id="other-wording"),
        pytest.param("For the next page of results use cursor", id="cursor-without-value"),
    ],
)
def test_slack_unknown_pagination_wording_is_unknown(pagination: str) -> None:
    output = _slack_output(_slack_block(SLACK_STAMP, "text"), pagination=pagination)

    assert SlackSearchAdapter().items(output, SINCE, SLACK_CALL) is None


@pytest.mark.parametrize(
    "output",
    [
        pytest.param(
            json.dumps({"results": 3, "pagination_info": SLACK_NO_MORE}), id="results-type"
        ),
        pytest.param(json.dumps({"results": SLACK_EMPTY_RESULTS}), id="no-pagination"),
    ],
)
def test_slack_output_that_is_not_the_rendered_shape_is_unknown(output: str) -> None:
    assert SlackSearchAdapter().items(output, SINCE, SLACK_CALL) is None


# Linear: one team's issues created since the window's start, read with one call per team key.

LINEAR_TOOL = "linear__list_issues"
LINEAR_TEAM = "ENG"
LINEAR_CALL = PlannedCall(
    LINEAR_TOOL, {"team": LINEAR_TEAM, "createdAt": "2030-01-01T12:00:00Z"}, 20
)


def _linear_tools(
    properties=("team", "createdAt", "orderBy", "limit", "fields", "state"),
    required=(),
):
    # Linear declares its limit as a number, unlike the integer limits of Slack and Jira.
    return [_tool(LINEAR_TOOL, list(properties), list(required), {"limit": "number"})]


def _linear_config(scope: str = LINEAR_TEAM, event: str = "created", **extra):
    return {"source": "linear", "event": event, "scope": scope, **extra}


def test_linear_plans_one_bounded_list_per_team() -> None:
    planned = LinearIssueAdapter().plan(_linear_config(), _linear_tools(), SINCE, NOW)

    assert planned == (
        PlannedCall(
            LINEAR_TOOL,
            {
                "team": LINEAR_TEAM,
                "createdAt": "2030-01-01T12:00:00Z",
                "orderBy": "createdAt",
                "limit": PAGE,
                "fields": ["id", "createdAt"],
            },
            PAGE,
            reply_fields=LINEAR_REPLY_SELECTION,
        ),
    )


def test_linear_plans_every_team_of_a_small_scope_in_order() -> None:
    planned = LinearIssueAdapter().plan(_linear_config("ENG, OPS"), _linear_tools(), SINCE, NOW)

    assert [call.arguments["team"] for call in planned] == ["ENG", "OPS"]


def test_linear_sends_only_the_arguments_its_schema_declares() -> None:
    tools = _linear_tools(properties=("team", "createdAt"))

    [call] = LinearIssueAdapter().plan(_linear_config(), tools, SINCE, NOW)

    assert call.arguments == {"team": LINEAR_TEAM, "createdAt": "2030-01-01T12:00:00Z"}
    assert call.page_size is None


@pytest.mark.parametrize(
    ("tools", "config"),
    [
        pytest.param(
            _linear_tools(required=("cycleId",)),
            _linear_config(),
            id="unfillable-required-argument",
        ),
        pytest.param(
            [*_linear_tools(), _tool("other__list_issues", ["team", "createdAt"], [])],
            _linear_config(),
            id="ambiguous-tool-name",
        ),
        pytest.param(
            _linear_tools(),
            _linear_config(", ".join(f"T{n}" for n in range(6))),
            id="over-the-call-bound",
        ),
    ],
)
def test_linear_declines_what_it_cannot_check_exactly(tools, config) -> None:
    assert LinearIssueAdapter().plan(config, tools, SINCE, NOW) is None


def test_linear_empty_window_is_complete_with_no_keys() -> None:
    output = json.dumps({"issues": [], "hasNextPage": False})

    assert LinearIssueAdapter().items(output, SINCE, LINEAR_CALL) == CheckResult((), True)


def test_linear_a_page_with_more_results_is_incomplete() -> None:
    output = json.dumps(
        {
            "issues": [
                {
                    "id": "ENG-101",
                    "uuid": "00000000-0000-4000-8000-000000000101",
                    "createdAt": "2030-01-15T07:00:00.000Z",
                    "title": "Synthetic issue",
                }
            ],
            "hasNextPage": True,
            "cursor": "c-example",
        }
    )

    assert LinearIssueAdapter().items(output, SINCE, LINEAR_CALL) == CheckResult(
        ("ENG:ENG-101",), False
    )


def test_linear_reduced_fields_are_read_by_identifier() -> None:
    output = json.dumps(
        {
            "issues": [
                {"id": "ENG-102", "createdAt": "2030-01-15T07:05:00.000Z"},
                {"id": "ENG-101", "createdAt": "2030-01-15T07:00:00.000Z"},
            ],
            "hasNextPage": False,
        }
    )

    assert LinearIssueAdapter().items(output, SINCE, LINEAR_CALL) == CheckResult(
        ("ENG:ENG-102", "ENG:ENG-101"), True
    )


@pytest.mark.parametrize(
    "output",
    [
        pytest.param(
            json.dumps({"issues": [], "hasNextPage": False, "cursor": "c-example"}),
            id="cursor-without-a-next-page",
        ),
        pytest.param(
            json.dumps(
                {"issues": [{"createdAt": "2030-01-15T07:00:00.000Z"}], "hasNextPage": False}
            ),
            id="missing-id",
        ),
        pytest.param(json.dumps({"issues": [{"id": ""}], "hasNextPage": False}), id="empty-id"),
        pytest.param(json.dumps({"issues": [], "hasNextPage": "no"}), id="flag-not-a-boolean"),
        pytest.param(
            json.dumps({"issues": [], "hasNextPage": True, "cursor": 5}),
            id="cursor-as-a-number",
        ),
        pytest.param(
            json.dumps({"issues": [], "hasNextPage": False, "cursor": 5}),
            id="cursor-as-a-number-without-a-next-page",
        ),
        pytest.param(
            json.dumps({"issues": [{"id": 101}], "hasNextPage": False}),
            id="numeric-id-is-not-accepted",
        ),
        pytest.param(
            json.dumps(
                {"issues": [{"id": f"ENG-{n}"} for n in range(PAGE + 1)], "hasNextPage": False}
            ),
            id="over-the-requested-page",
        ),
    ],
)
def test_linear_unexpected_results_are_unknown(output) -> None:
    assert LinearIssueAdapter().items(output, SINCE, LINEAR_CALL) is None


# Projection: the runner sends back only each adapter's reply fields, which must decide
# exactly as the whole reply does, for well-formed and malformed replies alike.
_LARGE_BODY = "x" * 4096
_REPLY_SELECTIONS = {
    GithubSearchAdapter: GITHUB_REPLY_SELECTION,
    JiraSearchAdapter: JIRA_REPLY_SELECTION,
    LinearIssueAdapter: LINEAR_REPLY_SELECTION,
    SlackSearchAdapter: SLACK_REPLY_SELECTION,
}
_GITHUB_ITEM = {
    "html_url": "https://example.test/owner/repo/issues/1",
    "node_id": "I_1",
    "number": 1,
    "updated_at": "2030-01-15T07:00:00Z",
    "body": _LARGE_BODY,
    "user": {"login": "example"},
}


@pytest.mark.parametrize(
    ("adapter", "call", "reply", "definite"),
    [
        pytest.param(
            GithubSearchAdapter(),
            _call(versioned=True),
            {"total_count": 1, "incomplete_results": False, "items": [_GITHUB_ITEM]},
            True,
            id="github-object",
        ),
        pytest.param(GithubSearchAdapter(), _call(), [_GITHUB_ITEM], True, id="github-bare-list"),
        pytest.param(
            GithubSearchAdapter(),
            _call(),
            {"total_count": "1", "items": [_GITHUB_ITEM]},
            False,
            id="github-mistyped-count",
        ),
        pytest.param(
            GithubSearchAdapter(),
            _call(),
            {"items": [{"repository_url": "https://example.test/r", "number": 2, "body": "b"}]},
            True,
            id="github-repository-key",
        ),
        pytest.param(
            JiraSearchAdapter(),
            _call(versioned=True),
            {
                "issues": [
                    {
                        "key": "ES-1",
                        "fields": {"updated": "2030-01-15T07:00:00Z", "description": _LARGE_BODY},
                    }
                ],
                "isLast": False,
                "nextPageToken": "token",
            },
            True,
            id="jira-next-page",
        ),
        pytest.param(
            JiraSearchAdapter(),
            _call(),
            {"issues": [{"id": "10001", "fields": []}], "total": 1},
            True,
            id="jira-fields-not-an-object",
        ),
        pytest.param(
            LinearIssueAdapter(),
            LINEAR_CALL,
            {"issues": [{"id": "ENG-1", "title": _LARGE_BODY}], "hasNextPage": False},
            True,
            id="linear",
        ),
        pytest.param(
            LinearIssueAdapter(),
            LINEAR_CALL,
            {"issues": [], "hasNextPage": False, "cursor": "c"},
            False,
            id="linear-contradicting-cursor",
        ),
        pytest.param(
            SlackSearchAdapter(),
            SLACK_CALL,
            {
                **json.loads(_slack_output(_slack_block(SLACK_STAMP, "hello"))),
                "messages": [_LARGE_BODY],
            },
            True,
            id="slack",
        ),
    ],
)
def test_an_adapter_decides_the_same_on_its_projected_reply(
    adapter, call, reply, definite
) -> None:
    selection = _REPLY_SELECTIONS[type(adapter)]
    whole = json.dumps(reply)

    projected = project_tool_output(whole, selection)

    decision = adapter.items(whole, SINCE, call)
    assert (decision is not None) is definite
    assert adapter.items(projected, SINCE, call) == decision
    assert _LARGE_BODY not in projected, "fields the adapter never reads are dropped"
