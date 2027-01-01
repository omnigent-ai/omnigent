"""Guard provider occurrence identity, authorized scope and durable page acceptance."""

from copy import deepcopy
from dataclasses import replace
from typing import Any, get_args

import pytest

from omnigent.factory.connectors import github, jira, linear, pagerduty
from omnigent.factory.connectors.types import (
    CAPABILITIES,
    Capability,
    CheckpointState,
    PageResult,
    ProviderResponseError,
    RuleProvider,
    ScopeDeniedError,
    WatchSpec,
    interrupted_page,
    matching_occurrences,
    timestamp,
    unseen_occurrences,
)
from omnigent.factory.managed_tasks import RULE_PROVIDERS

TIME = "2026-01-01T00:00:00Z"
URL = "https://example.com/items/1"


def provider_page(provider: str, *, empty: bool = False, status: int = 200) -> PageResult:
    """Synthetic boundary payloads keep each provider's native response shape."""
    if provider == "jira":
        return jira.parse_page(
            {
                "issues": []
                if empty
                else [
                    {
                        "id": "issue-1",
                        "key": "TASK-1",
                        "fields": {
                            "project": {"id": "source-1"},
                            "summary": "Example issue",
                            "created": TIME,
                            "assignee": {"accountId": "person-1"},
                            "labels": ["urgent"],
                        },
                        "changelog": {"total": 0, "maxResults": 10, "histories": []},
                    }
                ]
            },
            provider_instance="tenant-1",
            browse_base_url="https://example.com",
            status=status,
        )
    if provider == "linear":
        return linear.parse_page(
            {
                "data": {
                    "issues": {
                        "nodes": []
                        if empty
                        else [
                            {
                                "id": "issue-1",
                                "identifier": "TASK-1",
                                "team": {"id": "source-1"},
                                "title": "Example issue",
                                "url": URL,
                                "createdAt": TIME,
                                "assignee": {"id": "person-1"},
                            }
                        ],
                        "pageInfo": {"hasNextPage": False, "endCursor": None},
                    }
                }
            },
            provider_instance="tenant-1",
            status=status,
        )
    if provider == "github":
        return github.parse_page(
            provider_instance="tenant-1",
            repository_id=1,
            status=status,
            issues=[]
            if empty
            else [
                {
                    "id": 10,
                    "number": 1,
                    "title": "Example issue",
                    "html_url": URL,
                    "created_at": TIME,
                    "user": {"id": "person-1"},
                }
            ],
        )
    return pagerduty.parse_page(
        {
            "incidents": []
            if empty
            else [
                {
                    "id": "incident-1",
                    "service": {"id": "source-1"},
                    "title": "Example incident",
                    "html_url": URL,
                    "created_at": TIME,
                    "status": "resolved",
                    "alert_counts": {"all": 4},
                }
            ]
        },
        provider_instance="tenant-1",
        status=status,
    )


@pytest.mark.parametrize("provider", ["jira", "linear", "github", "pagerduty"])
def test_provider_scope_matching_and_replay(provider: Any) -> None:
    """Tenant, source, event and filter mismatches must not admit unrelated evidence."""
    page = provider_page(provider)
    (occurrence,) = page.occurrences
    watch = WatchSpec(
        provider, "tenant-1", frozenset({occurrence.source_id}), frozenset({occurrence.event})
    )
    assert matching_occurrences(watch, page.occurrences) == page.occurrences
    for mismatch in (
        replace(watch, provider_instance="tenant-2"),
        replace(watch, source_ids=frozenset({"other-source"})),
        replace(watch, source_ids=frozenset()),
        replace(watch, events=frozenset()),
    ):
        assert matching_occurrences(mismatch, page.occurrences) == ()
    rejected = ["status", "assignee_id", "label"]
    if provider == "github":
        author_mismatch = replace(watch, filters={"author_id": "other-person"})
        assert matching_occurrences(author_mismatch, page.occurrences) == ()
    else:
        rejected.append("author_id")
    for key in rejected:
        with pytest.raises(ValueError, match="Unsupported filter"):
            replace(watch, filters={key: "poll-state"})
    assert provider_page(provider, status=429).retry_reason == "rate_limited"
    accepted = frozenset(item.identity for item in page.occurrences)
    assert unseen_occurrences(provider_page(provider).occurrences, accepted) == ()
    assert unseen_occurrences(page.occurrences * 2, frozenset()) == page.occurrences
    assert provider_page(provider, empty=True).occurrences == ()
    for status in (401, 403, 404):
        with pytest.raises(ScopeDeniedError):
            provider_page(provider, empty=True, status=status)


def test_jira_historical_assignment_and_truncation() -> None:
    """Assignment history stays distinct across reassignments and stable across project moves."""
    issue = {
        "id": "issue-1",
        "key": "TASK-2",
        "fields": {
            "project": {"id": "source-1"},
            "summary": "Reassigned issue",
            "created": TIME,
            "assignee": {"accountId": "person-2"},
        },
        "changelog": {
            "total": 3,
            "maxResults": 3,
            "histories": [
                {
                    "id": str(index),
                    "created": TIME,
                    "items": [{"fieldId": "assignee", "to": person}],
                }
                for index, person in enumerate(("person-1", "person-2", "person-1"))
            ],
        },
    }
    payload = {"issues": [issue], "startAt": 0, "total": 2}
    kwargs = {"provider_instance": "tenant-1", "browse_base_url": "https://example.com"}
    page = jira.parse_page(payload, **kwargs)
    watch = WatchSpec(
        "jira",
        "tenant-1",
        frozenset({"source-1"}),
        frozenset({"assignee_changed"}),
        {"assignee_id": "person-1"},
    )
    matching = matching_occurrences(watch, page.occurrences)
    assert [item.occurrence_id for item in matching] == ["0", "2"]
    assert len({item.identity for item in matching}) == 2
    assert page.next_cursor == "1"
    assert (
        unseen_occurrences(
            jira.parse_page(payload, **kwargs).occurrences,
            frozenset(item.identity for item in page.occurrences),
        )
        == ()
    )
    issue["fields"]["project"]["id"] = "source-2"
    moved_page = jira.parse_page(payload, **kwargs)
    original_assignments = tuple(
        item for item in page.occurrences if item.event == "assignee_changed"
    )
    moved_assignments = tuple(
        item for item in moved_page.occurrences if item.event == "assignee_changed"
    )
    assert len(moved_assignments) == 3
    assert [item.identity for item in moved_assignments] == [
        item.identity for item in original_assignments
    ]
    assert all(item.source_id == "source-2" for item in moved_assignments)
    assert all(item.occurred_at == timestamp(TIME) for item in moved_assignments)
    assert (
        unseen_occurrences(
            moved_assignments, frozenset(item.identity for item in original_assignments)
        )
        == ()
    )
    moved = moved_page.occurrences[0]
    assert unseen_occurrences((moved,), frozenset({page.occurrences[0].identity})) == ()
    assert moved.source_id == "source-2"
    issue["changelog"]["maxResults"] = 2
    page = jira.parse_page(payload, **kwargs)
    assert page.coverage_gap == "incomplete_jira_changelog"
    assert len(page.occurrences) == 1
    assert page.confirmed_cursor("previous", durably_accepted=True) == "previous"
    del issue["changelog"]
    assert jira.parse_page(payload, **kwargs).coverage_gap


def test_linear_rename_paging_and_graphql_denial() -> None:
    """Mutable titles and identifiers cannot split an immutable Linear item."""
    issue = {
        "id": "issue-1",
        "identifier": "TASK-1",
        "title": "Before",
        "url": URL,
        "createdAt": TIME,
        "team": {"id": "source-1"},
        "labels": None,
    }
    payload: dict[str, Any] = {
        "data": {
            "issues": {"nodes": [issue], "pageInfo": {"hasNextPage": True, "endCursor": "page-2"}}
        }
    }
    first = linear.parse_page(payload, provider_instance="tenant-1")
    issue.update(title="After", identifier="OTHER-2", team={"id": "source-2"})
    second = linear.parse_page(payload, provider_instance="tenant-1")
    assert first.next_cursor == "page-2"
    assert first.occurrences[0].identity == second.occurrences[0].identity
    assert (
        unseen_occurrences(
            second.occurrences, frozenset(item.identity for item in first.occurrences)
        )
        == ()
    )
    assert second.occurrences[0].title == "After"
    assert second.occurrences[0].source_id == "source-2"
    assert second.occurrences[0].attributes["label"] == ()
    payload["data"]["issues"]["pageInfo"] = {"hasNextPage": False, "endCursor": "page-2"}
    assert linear.parse_page(payload, provider_instance="tenant-1").next_cursor is None
    payload["data"]["issues"]["pageInfo"] = {"hasNextPage": True, "endCursor": None}
    assert linear.parse_page(payload, provider_instance="tenant-1").coverage_gap
    for code in (
        "FORBIDDEN",
        "NOT_FOUND",
        "RATELIMITED",
        "INTERNAL_SERVER_ERROR",
        "BAD_USER_INPUT",
        None,
    ):
        error = {"message": "Provider error", "extensions": {"code": code}}
        body = {"data": None, "errors": [error]}
        if code in ("FORBIDDEN", "NOT_FOUND"):
            with pytest.raises(ScopeDeniedError):
                linear.parse_page(body, provider_instance="tenant-1")
        elif code in ("RATELIMITED", "INTERNAL_SERVER_ERROR"):
            result = linear.parse_page(body, provider_instance="tenant-1")
            assert result.retry_reason == (
                "rate_limited" if code == "RATELIMITED" else "provider_unavailable"
            )
            assert result.confirmed_cursor("previous", durably_accepted=True) == "previous"
        else:
            with pytest.raises(ProviderResponseError):
                linear.parse_page(body, provider_instance="tenant-1")


def test_github_pull_overlap_rerequest_and_snapshot() -> None:
    """Pulls are keyed by number, not id; re-requests need distinct event identities."""
    pull = {
        "id": 20,
        "number": 2,
        "title": "Example pull",
        "html_url": URL,
        "created_at": TIME,
        "requested_reviewers": [{"id": 30}],
        "requested_teams": [{"id": 30}],
    }
    issue = dict(pull, id=10, pull_request={"url": URL})
    events = [
        {
            "id": index,
            "event": "review_requested",
            "created_at": TIME,
            "requested_reviewer": {"id": 30},
        }
        for index in (40, 41)
    ]
    kwargs = {
        "provider_instance": "tenant-1",
        "repository_id": 1,
        "issues": [issue],
        "pulls": [pull],
    }
    page = github.parse_page(**kwargs, review_events={2: events}, next_cursor="next")
    assert [item.event for item in page.occurrences] == [
        "pr_opened",
        "review_requested",
        "review_requested",
    ]
    assert {item.item_id for item in page.occurrences} == {"2"}
    assert len({item.identity for item in page.occurrences}) == 3
    assert page.next_cursor == "next"
    snapshot = github.parse_page(**kwargs, outstanding_only=True)
    request = snapshot.occurrences[-1]
    assert request.event == "review_requested_outstanding"
    assert request.occurred_at is None
    assert {item.attributes["reviewer_id"] for item in snapshot.occurrences[1:]} == {
        ("user:30",),
        ("team:30",),
    }
    assert len({item.identity for item in snapshot.occurrences}) == 3
    assert page.occurrences[1].attributes["reviewer_id"] == ("user:30",)
    team_event = dict(events[0], requested_reviewer=None, requested_team={"id": 30})
    team_page = github.parse_page(**kwargs, review_events={2: [team_event]})
    assert team_page.occurrences[-1].attributes["reviewer_id"] == ("team:30",)
    for history in (None, {}, {99: []}):
        incomplete = github.parse_page(**kwargs, review_events=history)
        assert incomplete.coverage_gap == "missing_review_history"
        assert incomplete.confirmed_cursor("previous", durably_accepted=True) == "previous"
    assert github.parse_page(**kwargs, review_events={2: []}).coverage_gap is None
    assert snapshot.coverage_gap is None
    assert (
        unseen_occurrences(
            github.parse_page(**kwargs, review_events={2: events}).occurrences,
            frozenset(item.identity for item in page.occurrences),
        )
        == ()
    )
    # A pull in the issues feed is skipped; the pulls feed carries its occurrences.
    issue_feed_only = github.parse_page(
        provider_instance="tenant-1", repository_id=1, issues=[issue]
    )
    assert (issue_feed_only.occurrences, issue_feed_only.coverage_gap) == ((), None)
    invalid_repository_id: Any = "example/repository"
    with pytest.raises(ValueError, match="numeric repository"):
        github.parse_page(provider_instance="tenant-1", repository_id=invalid_repository_id)


def test_pagerduty_resolved_incidents_and_followup_alerts() -> None:
    """Resolved-between-polls incidents count once regardless of later alert state."""
    incident = {
        "id": "incident-1",
        "service": {"id": "source-1"},
        "created_at": TIME,
        "title": "Example incident",
        "html_url": URL,
        "status": "triggered",
        "alert_counts": {"all": 2},
    }
    payload = {"incidents": [incident], "more": True, "offset": 0, "limit": 1}
    first = pagerduty.parse_page(payload, provider_instance="tenant-1")
    changed = deepcopy(payload)
    changed["incidents"][0].update(status="resolved", alert_counts={"all": 5})
    second = pagerduty.parse_page(changed, provider_instance="tenant-1")
    assert first.occurrences[0].event == "incident_created"
    watch = WatchSpec(
        "pagerduty", "tenant-1", frozenset({"source-1"}), frozenset({"incident_created"})
    )
    assert matching_occurrences(watch, second.occurrences) == second.occurrences
    assert second.occurrences[0].attributes["status"] == ("resolved",)
    assert first.next_cursor == "1"
    assert unseen_occurrences(second.occurrences, frozenset({first.occurrences[0].identity})) == ()
    assert pagerduty.parse_page(
        dict(payload, incidents=[]), provider_instance="tenant-1"
    ).coverage_gap


@pytest.mark.parametrize("reason", [None, "cursor_expired", "delayed_indexing", "rate_limited"])
def test_checkpoint_confirmation_and_retry(reason: Any) -> None:
    """Unaccepted, expired or indexing-delayed pages must retain the previous cursor."""
    final = PageResult()
    assert final.confirmed_cursor(None, durably_accepted=False) is None
    assert final.confirmed_cursor(None, durably_accepted=True) is CheckpointState.COMPLETE
    page = interrupted_page(reason) if reason else PageResult(next_cursor="next")
    assert page.confirmed_cursor("previous", durably_accepted=False) == "previous"
    assert page.confirmed_cursor("previous", durably_accepted=True) == (
        "previous" if reason else "next"
    )
    if reason == "cursor_expired":
        assert page.coverage_gap == reason
    elif reason:
        assert page.retry_reason == reason


def test_filter_validation_and_timezones() -> None:
    """Filters a selected event cannot emit, and ambiguous timestamps, fail explicitly."""
    with pytest.raises(ValueError, match="setup"):
        WatchSpec("jira", "tenant-1", frozenset(), frozenset(), {"assigned_to_me": "true"})
    with pytest.raises(ValueError, match="Unsupported event"):
        WatchSpec("linear", "tenant-1", frozenset(), frozenset({"assignee_changed"}))
    creation_poll_state = [
        ("github", {event}, key)
        for event in ("issue_opened", "pr_opened")
        for key in ("status", "assignee_id", "label")
    ]
    for provider, events, key in [
        *creation_poll_state,
        ("jira", {"assignee_changed"}, "status"),
        ("github", {"review_requested"}, "label"),
        ("github", {"issue_opened", "review_requested"}, "author_id"),
        ("github", {"pr_opened", "review_requested"}, "reviewer_id"),
    ]:
        with pytest.raises(ValueError, match="Unsupported filter"):
            WatchSpec(provider, "tenant-1", frozenset({"1"}), frozenset(events), {key: "value"})
    for provider, events, key in [
        ("jira", {"assignee_changed"}, "assignee_id"),
        ("github", {"issue_opened", "pr_opened"}, "author_id"),
        ("github", {"review_requested"}, "reviewer_id"),
    ]:
        watch = WatchSpec(provider, "tenant-1", frozenset({"1"}), frozenset(events), {key: "1"})
        assert watch.filters == {key: "1"}
    with pytest.raises(ValueError, match="timezone"):
        timestamp("2026-01-01T00:00:00")


@pytest.mark.parametrize(
    ("provider", "status", "headers", "body", "throttled"),
    [
        ("github", 403, {"X-RateLimit-Remaining": "0"}, {}, True),
        ("github", 403, {"Retry-After": "10"}, {}, True),
        ("github", 403, {}, {"message": "Secondary rate limit exceeded"}, True),
        (
            "github",
            403,
            {"x-ratelimit-remaining": "1"},
            {"message": "Resource not accessible"},
            False,
        ),
        (
            "github",
            401,
            {"x-ratelimit-remaining": "1"},
            {"message": "Resource not accessible"},
            False,
        ),
        (
            "github",
            404,
            {"x-ratelimit-remaining": "1"},
            {"message": "Resource not accessible"},
            False,
        ),
        ("linear", 403, {"x-ratelimit-remaining": "0"}, {}, True),
    ],
)
def test_throttling_preserves_scope_and_checkpoint(
    provider: str, status: int, headers: dict[str, str], body: dict[str, Any], throttled: bool
) -> None:
    """Throttled polls must retain pending events and their accepted checkpoint."""

    def parse_response() -> PageResult:
        if provider == "github":
            return github.parse_page(
                provider_instance="tenant-1",
                repository_id=1,
                status=status,
                headers=headers,
                error_body=body,
            )
        return linear.parse_page(
            body, provider_instance="tenant-1", status=status, headers=headers
        )

    if throttled:
        page = parse_response()
        assert page.retry_reason == "rate_limited"
        assert page.confirmed_cursor("previous", durably_accepted=True) == "previous"
    else:
        with pytest.raises(ScopeDeniedError):
            parse_response()


def test_rule_providers_match_the_provider_table() -> None:
    # The static Literal and the capability map must stay in step with the provider table.
    assert get_args(RuleProvider) == RULE_PROVIDERS == tuple(CAPABILITIES)


def test_capabilities_read_from_the_providers_events_keep_every_field() -> None:
    """Only the outstanding review requests, which no watcher reads, are gone, and setup is
    told that a reviewer filter matches users, not team requests."""
    assert {
        "jira": {
            "issue_created": Capability(True, "Visible issue creation"),
            "assignee_changed": Capability(
                True, "Complete issue changelog required", frozenset({"assignee_id"})
            ),
        },
        "linear": {"issue_created": Capability(True, "Visible team issue creation")},
        "github": {
            "issue_opened": Capability(True, "Visible issue creation", frozenset({"author_id"})),
            "pr_opened": Capability(
                True, "Visible pull request creation", frozenset({"author_id"})
            ),
            "review_requested": Capability(
                True,
                "Review request event history required; reviewer filters match users, "
                "not team requests",
                frozenset({"reviewer_id"}),
            ),
        },
        "pagerduty": {"incident_created": Capability(True, "Incident creation, all statuses")},
    } == CAPABILITIES
