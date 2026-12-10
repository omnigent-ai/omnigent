"""Unit tests for the built-in GitHub and Jira trigger check adapters. Synthetic data only."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from omnigent.server.scheduled import trigger_check as trigger_check_module
from omnigent.server.scheduled.trigger_check import (
    TRIGGER_CHECK_PAGE_SIZE,
    CheckResult,
    PlannedCall,
    find_tool_name,
    register_trigger_check_adapter,
    trigger_check_adapter,
)
from omnigent.server.scheduled.trigger_check_adapters import (
    GithubSearchAdapter,
    JiraSearchAdapter,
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


def _tool(name: str, properties: list[str], required: list[str] | None = None) -> dict[str, Any]:
    """A tool schema as the runner lists it: the input schema under ``parameters``."""
    return {
        "name": name,
        "parameters": {
            "type": "object",
            "properties": {prop: {"type": "string"} for prop in properties},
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
        GITHUB_TOOL, {"query": expected, "perPage": PAGE}, PAGE, versioned=versioned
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
        pytest.param([], _github_config(), id="tool-missing"),
        pytest.param(_github_tools(properties=("q",)), _github_config(), id="no-query-argument"),
        pytest.param(
            _github_tools(properties=("query", "cursor"), required=("query", "cursor")),
            _github_config(),
            id="unfillable-required-argument",
        ),
        pytest.param(_github_tools(), _github_config("unknown-event"), id="unknown-event"),
        pytest.param(_github_tools(), _github_config("any"), id="any-is-polled-normally"),
        pytest.param(_github_tools(), _github_config(scope="acme"), id="org-scope-not-owner-repo"),
        pytest.param(_github_tools(), _github_config(scope=" , "), id="empty-scope"),
        pytest.param(
            _github_tools(), _github_config(scopeOperator="contains"), id="unsupported-operator"
        ),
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
            json.dumps({"total_count": 1, "items": [_issue(1), _issue(2)]}),
            PAGE,
            None,
            id="count-below-items-is-contradictory",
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
            json.dumps({"total_count": 1, "items": [{"title": "no key"}]}),
            PAGE,
            None,
            id="item-without-a-key",
        ),
        pytest.param("No results found.", PAGE, None, id="not-json"),
        pytest.param('{"other": 1}', PAGE, None, id="no-items"),
        pytest.param('{"total_count": "0", "items": []}', PAGE, None, id="string-count"),
        pytest.param('{"total_count": true, "items": []}', PAGE, None, id="boolean-count"),
    ],
)
def test_github_items_read_keys_and_completeness(output, page_size, expected) -> None:
    assert GithubSearchAdapter().items(output, SINCE, _call(page_size)) == expected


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


def test_a_fallback_pull_request_search_result_is_read_by_its_html_urls() -> None:
    # search_issues with is:pr is the fallback when the pull request tool is not listed.
    planned = GithubSearchAdapter().plan(_github_config("pr"), _github_tools(), SINCE, NOW)

    assert planned is not None and "is:pr" in planned.arguments["query"]
    assert GithubSearchAdapter().items(PULL_REQUEST_SEARCH_RESULT, SINCE, planned) == CheckResult(
        (PULL_REQUEST_URL,), True
    )


def test_an_issue_search_result_is_read_by_its_html_urls() -> None:
    planned = GithubSearchAdapter().plan(_github_config("issue"), _github_tools(), SINCE, NOW)

    assert planned is not None and "is:issue" in planned.arguments["query"]
    assert GithubSearchAdapter().items(ISSUE_SEARCH_RESULT, SINCE, planned) == CheckResult(
        (ISSUE_URL,), True
    )


def test_find_tool_name_refuses_a_name_listed_twice() -> None:
    tools = [*_github_tools(), _tool("other__search_issues", ["query"], ["query"])]

    assert find_tool_name(tools, "search_issues") is None
    assert find_tool_name(_github_tools(), "search_issues") == GITHUB_TOOL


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
    )


def test_jira_adds_only_the_arguments_its_schema_declares() -> None:
    tools = _jira_tools(properties=("jql",), required=("jql",))

    planned = JiraSearchAdapter().plan(_jira_config(), tools, SINCE, NOW)

    assert planned == PlannedCall(
        JIRA_TOOL, {"jql": 'project in ("ES", "OPS") AND created >= -12m'}, None
    )


def test_jira_never_writes_less_than_one_minute() -> None:
    planned = JiraSearchAdapter().plan(_jira_config(scope="ES"), _jira_tools(), NOW, NOW)

    assert planned is not None and planned.arguments["jql"].endswith("created >= -1m")


@pytest.mark.parametrize(
    ("tools", "config"),
    [
        pytest.param([], _jira_config(), id="tool-missing"),
        pytest.param(_jira_tools(properties=("query",)), _jira_config(), id="no-jql-argument"),
        pytest.param(
            _jira_tools(properties=("jql", "cloudId"), required=("jql", "cloudId")),
            _jira_config(),
            id="unfillable-required-argument",
        ),
        pytest.param(_jira_tools(), _jira_config("resolved"), id="unknown-event"),
        pytest.param(_jira_tools(), _jira_config(scope=" , "), id="empty-scope"),
        pytest.param(
            _jira_tools(), _jira_config(scopeOperator="contains"), id="unsupported-operator"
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
        pytest.param(json.dumps({"issues": [{"summary": "no key"}]}), PAGE, None, id="no-key"),
        pytest.param(
            json.dumps({"isLast": False, "issues": []}),
            PAGE,
            CheckResult((), False),
            id="explicit-not-last-with-no-issues",
        ),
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
            json.dumps({"issues": [_ticket("ES-1")], "nextPageToken": "page-2"}),
            PAGE,
            CheckResult(("ES-1",), False),
            id="next-page-token-means-more-results",
        ),
        pytest.param(json.dumps({"total": 3}), PAGE, None, id="no-issues-list"),
        pytest.param("Found 1 issue.", PAGE, None, id="not-json"),
        pytest.param("[]", PAGE, None, id="top-level-list"),
        pytest.param('{"issues": [], "total": "0"}', PAGE, None, id="string-total"),
    ],
)
def test_jira_items_read_keys_and_completeness(output, page_size, expected) -> None:
    assert JiraSearchAdapter().items(output, SINCE, _call(page_size)) == expected


# Registration


def test_builtin_adapters_register_once_and_survive_a_second_call(empty_registry) -> None:
    register_builtin_trigger_check_adapters()
    register_builtin_trigger_check_adapters()

    assert isinstance(trigger_check_adapter("github"), GithubSearchAdapter)
    assert isinstance(trigger_check_adapter("jira"), JiraSearchAdapter)
    assert set(empty_registry) == {"github", "jira"}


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


def test_github_versioned_keys_without_an_update_time_cannot_be_told() -> None:
    output = json.dumps({"total_count": 1, "items": [{"html_url": ITEM_URL}]})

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
