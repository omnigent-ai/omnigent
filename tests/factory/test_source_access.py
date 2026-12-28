"""Security grid for the source-grant contract, and that a page's receipts read back their items;
later changes to the shared classifier or client won't show this module in their diff. Providers
are faked only at their HTTP boundary.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any

import httpx
import pytest

from omnigent.connections import sources
from omnigent.connections.github import GithubConnectionStore
from omnigent.factory.beta import source_access
from omnigent.factory.beta.acceptance import PendingDelivery
from omnigent.factory.beta.connection_rules import ConnectionRuleStore
from omnigent.factory.beta.source_access import Granted, NotVisible, Revoked, Unknown
from omnigent.factory.beta.store import SqlAlchemyBetaFactoryStore
from omnigent.factory.connectors.types import Item, PageResult
from omnigent.factory.runtime import FactoryRuntime
from omnigent.server import provider_reads
from omnigent.server.github_app import GitHubTokenSet
from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore
from tests.factory._beta_helpers import opt_in_runtime
from tests.server.test_factory_connection_rule_ownership import _rule, _task
from tests.server.test_github_store import SecretBox

OWNER = "owner@example.com"
MEMBER = "member@example.com"
TOKEN = "example-access-token"
REPO_API = "https://api.github.com/repos/example/widgets"
CLOUD = "11111111-2222-3333-4444-555555555555"
TITLE = "Checkout fails"


@dataclass(frozen=True)
class Source:
    instance: str
    other_instance: str
    source_id: str
    source_scope: dict[str, Any]
    account: str
    item_id: str
    urls: tuple[str, str]
    #: The source read's body, showing the given source id.
    scope_body: Callable[[str], dict[str, Any]]
    #: The item read's body, inside the source or elsewhere.
    item_body: Callable[[bool], dict[str, Any]]
    item: Item


def _jira_issue(elsewhere: bool) -> dict[str, Any]:
    fields = {
        "summary": TITLE,
        "project": {"id": "20000" if elsewhere else "10000"},
        "labels": ["triage"],
        "assignee": {"accountId": "assignee-1"},
        "status": {"id": "3"},
    }
    return {"id": "10001", "key": "EX-1", "fields": fields}


def _linear_issue(elsewhere: bool) -> dict[str, Any]:
    team = {"id": "team-2" if elsewhere else "team-1"}
    issue = {"title": TITLE, "url": "https://linear.example.com/EX-1", "team": team}
    return {"data": {"issue": {**issue, "assignee": None, "labels": {"nodes": [{"id": "l"}]}}}}


def _pagerduty_incident(elsewhere: bool) -> dict[str, Any]:
    service = {"id": "POTHER" if elsewhere else "PSERVICE"}
    url = "https://example.pagerduty.com/incidents/PINCIDENT"
    return {
        "incident": {"title": TITLE, "html_url": url, "status": "triggered", "service": service}
    }


SOURCES = {
    "github": Source(
        instance="github.com",
        other_instance="ghe.example.com",
        source_id="1296269",
        source_scope={"repository_id": 1296269, "repository": "example/widgets"},
        account="583231",
        item_id="1347",
        urls=(
            "https://api.github.com/repositories/1296269",
            "https://api.github.com/repositories/1296269/issues/1347",
        ),
        scope_body=lambda shown: {"id": int(shown), "url": REPO_API},
        item_body=lambda elsewhere: {
            "title": TITLE,
            "html_url": "https://github.com/example/widgets/issues/1347",
            "repository_url": f"{REPO_API}-moved" if elsewhere else REPO_API,
            "user": {"id": 1},
            "labels": [{"id": 2}],
        },
        item=Item(
            TITLE,
            "https://github.com/example/widgets/issues/1347",
            {"author_id": ("1",), "label": ("2",)},
        ),
    ),
    "jira": Source(
        instance=CLOUD,
        other_instance="99999999-2222-3333-4444-555555555555",
        source_id="10000",
        source_scope={"project_id": "10000", "project": "EX"},
        account="account-1",
        item_id="10001",
        urls=(
            f"https://api.atlassian.com/ex/jira/{CLOUD}/rest/api/3/project/10000",
            f"https://api.atlassian.com/ex/jira/{CLOUD}/rest/api/3/issue/10001",
        ),
        scope_body=lambda shown: {"id": shown, "key": "EX"},
        item_body=_jira_issue,
        item=Item(
            TITLE,
            "https://example.atlassian.net/browse/EX-1",
            {"label": ("triage",), "assignee_id": ("assignee-1",), "status": ("3",)},
        ),
    ),
    "linear": Source(
        instance="org-1",
        other_instance="org-2",
        source_id="team-1",
        source_scope={"team_id": "team-1"},
        account="account-1",
        item_id="issue-1",
        urls=("https://api.linear.app/graphql", "https://api.linear.app/graphql"),
        scope_body=lambda shown: {"data": {"team": {"id": shown}}},
        item_body=_linear_issue,
        item=Item(TITLE, "https://linear.example.com/EX-1", {"assignee_id": (), "label": ("l",)}),
    ),
    "pagerduty": Source(
        instance="example.pagerduty.com",
        other_instance="other.pagerduty.com",
        source_id="PSERVICE",
        source_scope={"service_id": "PSERVICE"},
        account="PUSER",
        item_id="PINCIDENT",
        urls=(
            "https://api.pagerduty.com/services/PSERVICE",
            "https://api.pagerduty.com/incidents/PINCIDENT",
        ),
        scope_body=lambda shown: {"service": {"id": shown}},
        item_body=_pagerduty_incident,
        item=Item(
            TITLE, "https://example.pagerduty.com/incidents/PINCIDENT", {"status": ("triggered",)}
        ),
    ),
}
STORES = {
    "jira": sources.JiraConnectionStore,
    "linear": sources.LinearConnectionStore,
    "pagerduty": sources.PagerDutyConnectionStore,
}
ALL = tuple(SOURCES)
# The shared request code answers these alike for every REST provider.
REST_AND_GRAPHQL = ("jira", "linear")
DENIED = Revoked("provider_denied")
LIMITED = Unknown("rate_limited")
UNAVAILABLE = Unknown("provider_unavailable")
MISMATCH = Unknown("binding_mismatch")


@pytest.fixture
def runtime(
    db_uri: str, project: str, store: SqlAlchemyBetaFactoryStore
) -> Iterator[FactoryRuntime]:
    with opt_in_runtime(db_uri, project, store) as factory:
        yield factory
    provider_reads.clear_pauses()


def _connect(
    db_uri: str, provider: str, *, expires_at: int | None, user: str = OWNER
) -> dict[str, Any]:
    source = SOURCES[provider]
    if provider == "github":
        github = GithubConnectionStore(db_uri, SecretBox("test-key"))
        tokens = GitHubTokenSet(TOKEN, None, expires_at, None, "")
        github.upsert(user, github_login="octocat", github_user_id=583231, tokens=tokens)
        return {provider: github}
    connections = STORES[provider](db_uri, SecretBox("test-key"))
    connections.upsert(
        user,
        account_id=source.account,
        instance=source.instance,
        site_url="https://example.atlassian.net" if provider == "jira" else "",
        access_token=TOKEN,
        token_expires_at=expires_at,
    )
    return {provider: connections}


def _answer(source: Source, answer: Any, request: httpx.Request, ok: dict[str, Any]) -> Any:
    if answer == "timeout":
        raise httpx.ReadTimeout("timed out", request=request)
    if answer == "transport":
        raise httpx.ConnectError("refused", request=request)
    if answer == "not_found":
        answer = "NOT_FOUND" if source.urls[0].endswith("/graphql") else 404
    if answer == "throttled":
        return httpx.Response(403, headers={"x-ratelimit-remaining": "0"}, json={})
    if answer == "secondary":  # GitHub's secondary rate limit says so only in its body
        return httpx.Response(403, json={"message": "You have exceeded a secondary rate limit."})
    if answer == "oversized":  # a throttle, were it read past the size cap
        return httpx.Response(429, json={**ok, "pad": "x" * 8 * 1024 * 1024})
    if answer == "nested":
        # Just deep enough for Python 3.12's JSON decoder to raise RecursionError.
        return httpx.Response(200, content=b"[" * 10_000 + b"]" * 10_000)
    if isinstance(answer, int):
        return httpx.Response(answer, json={})
    if answer.isupper():  # a GraphQL error code
        return httpx.Response(
            200, json={"data": None, "errors": [{"extensions": {"code": answer}}]}
        )
    bodies = {"ok": ok, "elsewhere": source.item_body(True), "other": source.scope_body("42")}
    return httpx.Response(200, json=bodies[answer])


def _provider(
    source: Source, scope_answer: Any, item_answer: Any, seen: list[httpx.Request]
) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        # Read-only: a GET, or a posted GraphQL query.
        assert request.method == "GET" or json.loads(request.content)["query"].startswith("query(")
        assert request.headers["Authorization"] == f"Bearer {TOKEN}"
        assert str(request.url.copy_with(query=None)) == source.urls[len(seen)]
        seen.append(request)
        if len(seen) == 1:
            return _answer(source, scope_answer, request, source.scope_body(source.source_id))
        return _answer(source, item_answer, request, source.item_body(False))

    return httpx.MockTransport(handler)


ROWS = [
    # Provider answers.
    ("granted", ALL, "ok", None, Granted(), 1),
    ("item", ALL, "ok", "ok", "item", 2),
    ("unauthorized", ALL, 401, None, DENIED, 1),
    ("forbidden", ALL, 403, None, DENIED, 1),
    ("scope-not-found", ALL, "not_found", None, Revoked("scope_not_found"), 1),
    ("scope-shows-another-id", ALL, "other", None, Unknown("provider_error"), 1),
    ("item-not-found", ALL, "ok", "not_found", NotVisible(), 2),
    ("item-forbidden", ALL, "ok", 403, NotVisible(), 2),
    ("item-unauthorized", ALL, "ok", 401, DENIED, 2),
    ("item-throttled-403", ALL, "ok", "throttled", LIMITED, 2),
    ("item-graphql-forbidden", ("linear",), "ok", "FORBIDDEN", NotVisible(), 2),
    ("item-elsewhere", ALL, "ok", "elsewhere", NotVisible(), 2),
    ("item-nested-too-deep", ("github",), "ok", "nested", Unknown("provider_error"), 2),
    ("too-many-requests", ALL, 429, None, LIMITED, 1),
    ("throttled-403", ALL, "throttled", None, LIMITED, 1),
    ("secondary-rate-limit", ("github",), "secondary", None, LIMITED, 1),
    ("oversized", ("github",), "oversized", None, Unknown("provider_error"), 1),
    ("graphql-rate-limited", ("linear",), "RATELIMITED", None, LIMITED, 1),
    ("graphql-forbidden", ("linear",), "FORBIDDEN", None, DENIED, 1),
    ("graphql-unrecognized", ("linear",), "INPUT_ERROR", None, Unknown("provider_error"), 1),
    ("graphql-internal", ("linear",), "INTERNAL_SERVER_ERROR", None, UNAVAILABLE, 1),
    ("server-error", REST_AND_GRAPHQL, 503, None, UNAVAILABLE, 1),
    ("timeout", REST_AND_GRAPHQL, "timeout", None, UNAVAILABLE, 1),
    ("transport-error", REST_AND_GRAPHQL, "transport", None, UNAVAILABLE, 1),
    # Local answers, each before any provider call.
    ("instance-mismatch", ALL, "ok", "ok", MISMATCH, 0),
    ("scope-key-mismatch", ALL, "ok", "ok", MISMATCH, 0),
    ("disconnected", ALL, "ok", "ok", Revoked("disconnected"), 0),
    ("other-account", ALL, "ok", "ok", Revoked("account_mismatch"), 0),
    ("expired-token", ALL, "ok", "ok", Unknown("credential_expired"), 0),
    ("gate-closed", ALL, "ok", "ok", Unknown("factory_disabled"), 0),
    ("gate-closed-live-credential", ALL, "ok", "ok", Unknown("factory_disabled"), 0),
    ("member-connection-check", ALL, "ok", None, Revoked("disconnected"), 0),
    ("member-connection-fetch", ALL, "ok", "ok", Revoked("disconnected"), 0),
]


@pytest.mark.parametrize(
    ("provider", "case", "scope_answer", "item_answer", "expected", "calls"),
    [
        pytest.param(provider, row[0], *row[2:], id=f"{provider}-{row[0]}")
        for row in ROWS
        for provider in row[1]
    ],
)
async def test_each_answer_maps_to_one_outcome(
    runtime: FactoryRuntime,
    db_uri: str,
    project: str,
    caplog: pytest.LogCaptureFixture,
    provider: str,
    case: str,
    scope_answer: Any,
    item_answer: Any,
    expected: Any,
    calls: int,
) -> None:
    caplog.set_level("INFO", logger=source_access.__name__)
    source = SOURCES[provider]
    seen: list[httpx.Request] = []
    connections = _connect(db_uri, provider, expires_at=1 if case == "expired-token" else None)
    ask = {
        "runtime": runtime,
        "connections": connections,
        "project_id": project,
        "transport": _provider(source, scope_answer, item_answer, seen),
        "connection_ref": source.account,
        "principal_user_id": OWNER,
        "provider": provider,
        "provider_instance": source.instance,
        "source_scope": source.source_scope,
        "scope_key": f"{provider}:{source.source_id}",
    }
    if case == "instance-mismatch":
        ask["provider_instance"] = source.other_instance
    elif case == "scope-key-mismatch":
        ask["scope_key"] = f"{provider}:42"
    elif case == "disconnected":
        connections[provider].delete(OWNER)
    elif case == "other-account":
        ask["connection_ref"] = "another-account"
    elif case.startswith("gate-closed"):
        runtime.settings.update(project, actor_user_id=None, changes={"enabled": False})
        assert runtime.project(project) is not None
        if case == "gate-closed":
            # With no store to read, reading a credential before the gate answers differently.
            ask["connections"] = {}
    elif case.startswith("member-connection"):
        # Another member's live connection to the same account never stands in for the Owner's.
        _connect(db_uri, provider, expires_at=None, user=MEMBER)
        connections[provider].delete(OWNER)
    if item_answer is None:
        result = await source_access.check_source_grant(**ask)
    else:
        result = await source_access.fetch_source_item(**ask, item_id=source.item_id)
    assert result == (source.item if expected == "item" else expected)
    assert len(seen) == calls
    ours = [r.getMessage() for r in caplog.records if r.name == source_access.__name__]
    assert ours, "every answer is logged"
    for text in (repr(result), *ours):
        for value in (TOKEN, source.item_id, source.instance):
            assert value not in text
    if scope_answer in (429, "throttled", "secondary", "RATELIMITED"):
        # The account's rate limit pauses its next check before any request.
        assert await source_access.check_source_grant(**ask) == LIMITED
        assert len(seen) == calls
    elif scope_answer == "oversized":
        # An oversized answer pauses nothing: the next check reads again.
        ask["transport"] = _provider(source, "ok", None, [])
        assert await source_access.check_source_grant(**ask) == Granted()


def _slowly(read: Callable[..., Any]) -> Callable[..., Any]:
    def slow_read(*args: Any, **kwargs: Any) -> Any:
        time.sleep(0.3)
        return read(*args, **kwargs)

    return slow_read


async def test_the_gate_credential_and_reads_share_one_deadline(
    runtime: FactoryRuntime, db_uri: str, project: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The gate and credential reads take 0.6 s of the 1 s; the item read never gets its 0.6 s.
    monkeypatch.setattr(provider_reads, "READ_DEADLINE_S", 1.0)
    source = SOURCES["github"]
    connections = _connect(db_uri, "github", expires_at=None)
    monkeypatch.setattr(runtime, "beta_open", _slowly(runtime.beta_open))
    monkeypatch.setattr(connections["github"], "get", _slowly(connections["github"].get))
    seen: list[httpx.Request] = []
    cancelled = asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if len(seen) == 1:
            return httpx.Response(200, json=source.scope_body(source.source_id))
        try:
            await asyncio.sleep(0.6)
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return httpx.Response(200, json=source.item_body(False))

    result = await source_access.fetch_source_item(
        runtime=runtime,
        connections=connections,
        project_id=project,
        transport=httpx.MockTransport(handler),
        connection_ref=source.account,
        principal_user_id=OWNER,
        provider="github",
        provider_instance=source.instance,
        source_scope=source.source_scope,
        scope_key=f"github:{source.source_id}",
        item_id=source.item_id,
    )
    assert result == UNAVAILABLE
    assert len(seen) == 2
    assert cancelled.is_set()


def _github_item(number: int, *, pull: bool = False) -> dict[str, Any]:
    item = {
        # GitHub's global id; only the repository-local number reads the item back.
        "id": 1_000_000 + number,
        "number": number,
        "title": TITLE,
        "html_url": f"https://github.com/example/widgets/issues/{number}",
        "repository_url": REPO_API,
        "created_at": "2026-12-27T10:00:00Z",
        "user": {"id": 1},
        "labels": [],
    }
    if pull:
        item["pull_request"] = {"url": f"{REPO_API}/pulls/{number}"}
    return item


def _github_listing(
    listing: dict[str, list[dict[str, Any]]],
    seen: list[httpx.Request],
    repository: str = "1296269",
) -> httpx.MockTransport:
    """Serves each stream's items in pages of the requested size, with a Link rel="last",
    and each item by its number, for one repository only."""

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.headers["Authorization"] == f"Bearer {TOKEN}"
        seen.append(request)
        if request.url.path == f"/repositories/{repository}":
            return httpx.Response(200, json=SOURCES["github"].scope_body(repository))
        if request.url.path.startswith(f"/repositories/{repository}/issues/"):
            by_number = {str(item["number"]): item for items in listing.values() for item in items}
            found = by_number.get(request.url.path.rsplit("/", 1)[-1])
            return httpx.Response(200, json=found) if found else httpx.Response(404, json={})
        query = request.url.params
        assert (query["state"], query["sort"], query["direction"]) == ("all", "created", "asc")
        items = listing[request.url.path.rsplit("/", 1)[-1]]
        size = int(query["per_page"])
        pages = max(1, -(-len(items) // size))
        last = request.url.copy_with(params=query.set("page", str(pages)))
        headers = {"link": f'<{last}>; rel="last"'} if pages > 1 else {}
        number = int(query["page"])
        return httpx.Response(
            200, headers=headers, json=items[(number - 1) * size : number * size]
        )

    return httpx.MockTransport(handler)


def _github_ask(
    runtime: FactoryRuntime,
    connections: dict[str, Any],
    project: str,
    transport: httpx.AsyncBaseTransport,
) -> dict[str, Any]:
    source = SOURCES["github"]
    return {
        "runtime": runtime,
        "connections": connections,
        "project_id": project,
        "transport": transport,
        "connection_ref": source.account,
        "principal_user_id": OWNER,
        "provider": "github",
        "provider_instance": source.instance,
        "source_scope": source.source_scope,
        "scope_key": f"github:{source.source_id}",
    }


def _delivered(result: Any) -> set[tuple[str, str]]:
    return {(occurrence.event, occurrence.item_id) for occurrence in result.occurrences}


async def test_first_pass_starts_at_last_pages_and_the_cursor_resumes_them(
    runtime: FactoryRuntime, db_uri: str, project: str, store: SqlAlchemyBetaFactoryStore
) -> None:
    listing = {
        # Item 4 is a pull in the issues feed, so the issues stream must skip it.
        "issues": [_github_item(1), _github_item(2), _github_item(3), _github_item(4, pull=True)],
        "pulls": [_github_item(5)],
    }
    seen: list[httpx.Request] = []
    ask = _github_ask(
        runtime,
        _connect(db_uri, "github", expires_at=None),
        project,
        _github_listing(listing, seen),
    )

    first = await source_access.fetch_source_page(cursor=None, per_page=2, **ask)

    # The scope read, then each stream's first page for its Link header and its last page.
    # A single-page stream has no rel="last", so its first page is read twice.
    assert [(r.url.path, r.url.params.get("page")) for r in seen] == [
        ("/repositories/1296269", None),
        ("/repositories/1296269/issues", "1"),
        ("/repositories/1296269/issues", "2"),
        ("/repositories/1296269/pulls", "1"),
        ("/repositories/1296269/pulls", "1"),
    ]
    # A full page moves its stream to the next page number; the short pulls page stays.
    assert first.next_cursor == "3:1:2"
    assert (first.coverage_gap, first.retry_reason) == (None, None)
    assert _delivered(first) == {("issue_opened", "3"), ("pr_opened", "5")}

    # Each receipt keeps its item's number, which reads that same item back. Issue 3 in another
    # repository is another item, so a rule in the same project keeps its receipt too.
    other_ask = {
        **ask,
        "transport": _github_listing({"issues": [_github_item(3)], "pulls": []}, seen, "4242"),
        "source_scope": {"repository_id": 4242, "repository": "example/other"},
        "scope_key": "github:4242",
    }
    other = await source_access.fetch_source_page(cursor=None, per_page=2, **other_ask)
    asks = {}
    for page, page_ask, count in ((first, ask, 2), (other, other_ask, 1)):
        rule = _rule(project, _task(SqlAlchemyScheduledTaskStore(db_uri)), "github", "current")
        assert ConnectionRuleStore(store).put(rule, expected_revision=None)
        assert store.accept_page(rule, rule.manager_task_id, page).accepted == count
        asks[rule.id] = page_ask
    seen.clear()
    for doc in store.list_docs(project, "pending_delivery", limit=10).items:
        receipt = PendingDelivery.from_payload(doc.payload)
        url = f"https://github.com/example/widgets/issues/{receipt.item_id}"
        ask_for_rule = asks[receipt.connection_id]
        read = await source_access.fetch_source_item(**ask_for_rule, item_id=receipt.item_id)
        assert read == Item(TITLE, url, {"author_id": ("1",), "label": ()})
    # Each fake serves only its own repository, so every read went to its rule's repository.
    assert sorted(r.url.path for r in seen if "/issues/" in r.url.path) == [
        "/repositories/1296269/issues/3",
        "/repositories/1296269/issues/5",
        "/repositories/4242/issues/3",
    ]

    # Items 6 and 7 are created after the first pass; 7 fills the pulls page.
    listing["issues"].append(_github_item(6))
    listing["pulls"].append(_github_item(7))
    seen.clear()

    second = await source_access.fetch_source_page(cursor=first.next_cursor, per_page=2, **ask)

    assert [r.url.params.get("page") for r in seen] == [None, "3", "1"]
    assert second.next_cursor == "3:2:2"
    assert (second.coverage_gap, second.retry_reason) == (None, None)
    assert _delivered(second) == {("issue_opened", "6"), ("pr_opened", "5"), ("pr_opened", "7")}


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (429, PageResult(retry_reason="rate_limited")),
        (500, PageResult(retry_reason="provider_unavailable")),
        (401, Revoked("provider_denied")),
        (403, Unknown("provider_denied")),
        (404, Unknown("provider_error")),
    ],
)
async def test_a_refused_stream_page_yields_no_cursor(
    runtime: FactoryRuntime, db_uri: str, project: str, status: int, expected: Any
) -> None:
    source = SOURCES["github"]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/repositories/1296269":
            return httpx.Response(200, json=source.scope_body("1296269"))
        return httpx.Response(status, json={})

    ask = _github_ask(
        runtime, _connect(db_uri, "github", expires_at=None), project, httpx.MockTransport(handler)
    )

    # No next cursor, so the stored cursor holds; a 401 is still a revocation.
    result = await source_access.fetch_source_page(cursor="3:1:2", per_page=2, **ask)

    assert result == expected
