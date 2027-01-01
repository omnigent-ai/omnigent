"""Guard a rule's watcher: one rule per source, started, run and retired by Slack's steps."""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import uuid
from dataclasses import replace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
import sqlalchemy as sa
from fastapi import FastAPI
from pydantic import ValidationError

from omnigent.db.db_models import SqlScheduledTask
from omnigent.db.utils import get_or_create_engine
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.beta import connection_rule_reads
from omnigent.factory.beta.connection_rules import (
    RULE_CHANGED,
    ConnectionAccountRef,
    ConnectionRule,
    ConnectionRuleStore,
    connection_owner,
    parse_first_line,
)
from omnigent.factory.beta.rule_watcher import rule_id, rule_payload, rule_target, save_rule
from omnigent.factory.beta.slack_manager import watcher_configuration
from omnigent.factory.connection_ids import browse_url
from omnigent.factory.managed_tasks import (
    PROVIDERS,
    RULE_PROVIDERS,
    first_line_text,
    watcher_target,
)
from omnigent.factory.session_messaging import forwarding_destination
from omnigent.factory.slack_trigger import ManagerPlacement
from omnigent.server.auth import LEVEL_MANAGE, LEVEL_READ, RESERVED_USER_LOCAL
from omnigent.server.feature_flags import Feature, FeatureFlags
from omnigent.server.scheduled.scheduler import ScheduledTaskScheduler
from tests._helpers.factory_team import team_hook
from tests._helpers.home_space import share_project
from tests._helpers.statements import recorded_statements
from tests.factory._beta_helpers import record_project_team
from tests.server.test_factory_beta import ALICE, BOB
from tests.server.test_factory_beta_slack_link import (
    BOUND_CONNECTED_POLL_STATEMENTS,
    SLACK_REFUSALS,
    _accounts,
    _connection_usage,
    _fire,
    _link,
    _manager,
    _reply,
    _team_project,
)
from tests.server.test_factory_beta_slack_link import make as make

REPOSITORY_ID = 1296269
JIRA_SITE = "11111111-2222-3333-4444-555555555555"
UNSUPPORTED = "This server can't run this Jira watcher."
# Each rule provider's instance, stored source scope and an event, as a client saves them.
SOURCES = {
    "github": (
        "github.com",
        {"repository_id": REPOSITORY_ID, "repository": "example/widgets"},
        "issue_opened",
    ),
    "jira": (JIRA_SITE, {"project_id": "10000", "project": "EXAMPLE"}, "issue_created"),
    "linear": ("linear.app", {"team_id": "team-1", "team": "Example"}, "issue_created"),
    "pagerduty": (
        "example.pagerduty.com",
        {"service_id": "PEXAMPLE", "service": "Example"},
        "incident_created",
    ),
}


def _body(request_key: str = "save-1", **changes: Any) -> dict[str, Any]:
    return {
        "request_key": request_key,
        "provider": "github",
        "provider_instance": "github.com",
        "source_scope": {"repository_id": REPOSITORY_ID, "repository": "example/widgets"},
        "connection_ref": "octo",
        "events": ["issue_opened"],
        **changes,
    }


def _rules(project: str, rule: str | None = None) -> str:
    base = f"/v1/projects/{project}/connections/rules"
    return base if rule is None else f"{base}/{rule}"


async def save(
    client: httpx.AsyncClient, project: str, body: dict[str, Any], user: str = ALICE
) -> httpx.Response:
    return await client.post(_rules(project), json=body, headers={"X-Forwarded-Email": user})


def watchers(app: FastAPI) -> list[Any]:
    return [
        task
        for task in app.state.scheduled_task_store.list()
        if (target := watcher_target(task.prompt)) and target.kind == "connection_rule"
    ]


async def rule_project(make: Any) -> tuple[FastAPI, httpx.AsyncClient, str]:
    """A Factory project whose Lead runs on the Owner's connected host."""
    app, client, project, _ = await make(
        "factory", opted_in=True, people=True, executor={"config": {"harness": "claude-native"}}
    )
    return app, client, project


async def team_rule(
    make: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch, **options: Any
) -> Any:
    """Alice's rule on her team's project, its watcher prepared on the team's host."""
    app, client, project = await _team_project(
        make, db_uri, monkeypatch, executor={"config": {"harness": "claude-native"}}, **options
    )
    assert (await save(client, project, _source_body("github"))).status_code == 200
    [rule] = ConnectionRuleStore(app.state.factory.beta).list_by_project(project).items
    [task] = watchers(app)
    return app, client, project, rule, task


def make_live(monkeypatch: pytest.MonkeyPatch, provider: str) -> None:
    """Run *provider*'s rules on this server, as the release that makes it live will."""
    monkeypatch.setitem(PROVIDERS, provider, replace(PROVIDERS[provider], live=True))
    live = tuple(name for name in RULE_PROVIDERS if PROVIDERS[name].live)
    monkeypatch.setattr(connection_rule_reads, "LIVE_RULE_PROVIDERS", live)


def _source_body(provider: str) -> dict[str, Any]:
    instance, scope, event = SOURCES[provider]
    return _body(provider=provider, provider_instance=instance, source_scope=scope, events=[event])


async def saved_rule(
    make: Any, provider: str = "github"
) -> tuple[FastAPI, httpx.AsyncClient, str, ConnectionRule, Any]:
    app, client, project = await rule_project(make)
    response = await save(client, project, _source_body(provider))
    assert response.status_code == 200, response.text
    rule = ConnectionRuleStore(app.state.factory.beta).get(project, response.json()["id"])
    [task] = watchers(app)
    return app, client, project, rule, task


def _jira_rule(project: str, **changes: Any) -> ConnectionRule:
    """A Jira rule as a server that runs Jira watchers would store it."""
    return ConnectionRule(
        id=rule_id(project, JIRA_SITE, "jira:10000"),
        project_id=project,
        provider="jira",
        provider_instance=JIRA_SITE,
        source_scope={"project_id": "10000", "project": "EXAMPLE"},
        scope_key="jira:10000",
        account_ref=ConnectionAccountRef("example", ALICE),
        events=["issue_created"],
        filters={},
        desired_state="active",
        revision=1,
        created_by=ALICE,
        created_at=1,
        request_key="jira-1",
        **changes,
    )


@pytest.mark.asyncio
async def test_the_owner_saves_one_rule_per_source_whose_watcher_runs_beside_the_lead(
    make: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, client, project = await rule_project(make)
    factory = app.state.factory
    # The Owner fields come from the caller, whatever the body says.
    forged = {"created_by": BOB, "account_ref": {"principal_user_id": BOB}}
    response = await save(client, project, _body(**forged))
    assert response.status_code == 200, response.text
    rules = ConnectionRuleStore(factory.beta)
    rule = rules.get(project, response.json()["id"])
    assert rule is not None
    key = f"github:{REPOSITORY_ID}"
    assert rule.id == rule_id(project, "github.com", key)
    assert (rule.scope_key, rule.created_by, rule.account_ref.principal_user_id) == (
        key,
        ALICE,
        ALICE,
    )
    [task] = watchers(app)
    assert (rule.manager_task_id, rule.manager_operation) == (task.id, None)
    built = watcher_configuration(rule_target(rule), rule_payload(rule))
    assert built is not None
    assert {name: getattr(task, name) for name in built[1]} == built[1]
    assert task.overlap_mode == "skip"
    lead = factory.live_router_session(factory.project(project))
    assert (task.state, task.project_id, task.host_id) == ("active", None, lead.host_id)
    assert response.json()["health"]["state"] == "healthy"
    # The watcher's session reaches the Lead only as this rule's receipt.
    source = factory.conversation_store.get_conversation(task.session_id)
    found = forwarding_destination(factory, app.state.scheduled_task_store, source)
    assert found is not None and found.forward is not None and found.delivery is None
    assert (found.session_id, found.forward.rule.id, found.forward.task_id) == (
        lead.id,
        rule.id,
        task.id,
    )

    retried = await save(client, project, _body())
    assert (retried.status_code, retried.json().get("id")) == (200, rule.id), retried.text
    # The repository's stable id names the source, so a renamed one is the same source.
    renamed = {"repository_id": REPOSITORY_ID, "repository": "example/renamed"}
    second = await save(client, project, _body("save-2", source_scope=renamed))
    assert second.status_code == 409, second.text
    assert second.json()["error"]["message"] == "This project already has a rule for that source"
    # Whatever its events, a second rule on the source is refused before any start.
    other = replace(rule, request_key="save-3", events=["pr_opened"])
    with pytest.raises(OmnigentError, match="already has a rule for that source"):
        save_rule(
            factory,
            factory.project(project),
            other,
            ("unused", ()),
            ManagerPlacement(),
            None,
            ALICE,
        )
    assert [item.id for item in rules.list_by_project(project).items] == [rule.id]
    assert [watcher.id for watcher in watchers(app)] == [task.id]
    # The same name under another id is another repository, which its watcher reads by its id.
    named = {"repository_id": REPOSITORY_ID + 1, "repository": "example/widgets"}
    third = await save(client, project, _body("save-4", source_scope=named))
    assert (third.status_code, third.json().get("id") == rule.id) == (200, False), third.text
    [other] = [watcher for watcher in watchers(app) if watcher.id != task.id]
    assert f"repositories/{REPOSITORY_ID}/issues" in task.prompt
    assert f"repositories/{REPOSITORY_ID + 1}/issues" in other.prompt

    # A Delete that lands after a retry found the watcher's task stays done.
    found = connection_rule_reads.saved_watcher
    checked, deleted = threading.Event(), threading.Event()

    def found_before_the_delete(runtime: Any, saving: ConnectionRule) -> bool:
        assert found(runtime, saving)
        checked.set()
        assert deleted.wait(10)
        return True

    monkeypatch.setattr(connection_rule_reads, "saved_watcher", found_before_the_delete)
    pending = asyncio.create_task(save(client, project, _body()))
    assert await asyncio.to_thread(checked.wait, 10)
    removed = await client.delete(_rules(project, rule.id), headers={"X-Forwarded-Email": ALICE})
    deleted.set()
    assert removed.status_code == 200, removed.text
    late = await pending
    assert (late.status_code, late.json()["error"]["message"]) == (409, RULE_CHANGED)
    assert [item.id for item in rules.list_by_project(project).items] == [third.json()["id"]]
    assert [watcher.id for watcher in watchers(app)] == [other.id]
    # A save after the Delete places and starts the watcher again.
    monkeypatch.setattr(connection_rule_reads, "saved_watcher", found)
    fresh = await save(client, project, _body())
    assert (fresh.status_code, fresh.json().get("id")) == (200, rule.id), fresh.text
    restored = rules.get(project, rule.id)
    assert restored is not None and restored.manager_task_id not in (None, task.id)
    assert sorted(watcher.id for watcher in watchers(app)) == sorted(
        [restored.manager_task_id, other.id]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "provider",
    [name for name in RULE_PROVIDERS if "site_url" not in PROVIDERS[name].url_scope_fields],
)
async def test_a_client_sent_site_url_is_dropped_where_links_dont_use_it(
    make: Any, provider: str
) -> None:
    app, client, project = await rule_project(make)
    instance, scope, event = SOURCES[provider]
    sent = {**scope, "site_url": "https://example.test"}
    body = _body(provider=provider, provider_instance=instance, source_scope=sent, events=[event])
    response = await save(client, project, body)
    rules = ConnectionRuleStore(app.state.factory.beta).list_by_project(project).items
    definition = PROVIDERS[provider]
    if definition.live:
        assert response.status_code == 200, response.text
        assert [rule.source_scope for rule in rules] == [scope]
    else:
        # A provider this server can't run is refused before anything is stored.
        refusal = f"This server can't run this {definition.name} watcher."
        assert (response.status_code, response.json()["error"]["message"]) == (409, refusal)
        assert (rules, app.state.scheduled_task_store.list()) == ([], [])


@pytest.mark.asyncio
async def test_a_jira_rule_keeps_the_site_its_forwards_link_to(
    make: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Jira rule keeps its site, so its forwards' links can be built; a site that isn't a
    Jira Cloud address is refused before anything is stored."""
    make_live(monkeypatch, "jira")
    app, client, project = await rule_project(make)
    instance, scope, event = SOURCES["jira"]
    body = _body(provider="jira", provider_instance=instance, events=[event])
    other = {**scope, "site_url": "https://jira.example.test"}
    refused = await save(client, project, {**body, "source_scope": other})
    assert (refused.status_code, refused.json()["error"]["message"]) == (
        400,
        "Give the source's site_url as Jira writes it",
    )
    site = {**scope, "site_url": "https://example.atlassian.net"}
    response = await save(client, project, {**body, "source_scope": site})
    assert response.status_code == 200, response.text
    beta = app.state.factory.beta
    rule = ConnectionRuleStore(beta).get(project, response.json()["id"])
    assert rule is not None and rule.source_scope == site
    url = browse_url(site["site_url"], "EXAMPLE-1")
    line = first_line_text(PROVIDERS["jira"], "EXAMPLE", "1", event, url, "10001")
    occurrence = parse_first_line(rule, line)
    assert occurrence is not None
    assert beta.accept_forwarded(rule, rule.manager_task_id, occurrence).receipt is not None


#: Scopes that only name their source, then GitHub repository ids that aren't positive numbers.
_UNKEYED = [
    *((provider, None, 400) for provider in RULE_PROVIDERS),
    *(("github", source_id, 400) for source_id in (str(REPOSITORY_ID), 0, -1)),
    # The body's schema refuses a bool before the save reads it.
    ("github", True, 422),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("provider", "source_id", "status"), _UNKEYED)
async def test_a_save_without_its_sources_stable_id_stores_nothing(
    make: Any, provider: str, source_id: object, status: int
) -> None:
    """A rule is keyed by its source's stable id, so a scope that only names the source, or a
    GitHub repository id that isn't a positive number, is refused before the live check, and
    nothing is stored."""
    app, client, project = await rule_project(make)
    instance, scope, event = SOURCES[provider]
    name = PROVIDERS[provider].source_name
    sent = {name: scope[name]} if source_id is None else {**scope, "repository_id": source_id}
    body = _body(provider=provider, provider_instance=instance, source_scope=sent, events=[event])
    response = await save(client, project, body)
    assert response.status_code == status, response.text
    if status == 400:
        message = "Give the source's instance and stable id"
        assert response.json()["error"]["message"] == message
    assert ConnectionRuleStore(app.state.factory.beta).list_by_project(project).items == []
    assert app.state.scheduled_task_store.list() == []


ASSIGNEE = {"assignee_id": "5b10ac8d82e05b22cc7d4ef5"}
#: A rule's provider, events and filters, and the refusal that names what it can't take, if any.
_NARROWED = {
    "other_filter": (
        "jira",
        ["assignee_changed"],
        {"status": "Done"},
        "Jira assignee_changed events can't be narrowed by status",
    ),
    # Jira's watcher reads no assignee filter yet, so no stored value can reach its prompt.
    "its_filter": (
        "jira",
        ["assignee_changed"],
        ASSIGNEE,
        "This server can't narrow Jira rules by assignee_id",
    ),
    "an_event_without_it": (
        "jira",
        ["issue_created", "assignee_changed"],
        ASSIGNEE,
        "Jira issue_created events can't be narrowed by assignee_id",
    ),
    **{
        f"account_relative_{value}": (
            "jira",
            ["assignee_changed"],
            {"assignee_id": value},
            f"Give the assignee_id filter an account's stable id, not {value}",
        )
        for value in ("me", "currentUser()", "@me")
    },
    "numeric_author": ("github", ["issue_opened"], {"author_id": "583231"}, None),
    # The watcher is told the value, so it must be the whole id and nothing more.
    **{
        f"malformed_author_{name}": (
            "github",
            ["issue_opened"],
            {"author_id": value},
            "Give the author_id filter an account's stable id",
        )
        for name, value in {
            "newline": "583231\nx",
            "space": "x y",
            "zero": "0",
            "40_digits": "1" * 40,
        }.items()
    },
    "numeric_reviewer": ("github", ["review_requested"], {"reviewer_id": "583231"}, None),
    # A team's id names no user, and only a user is a requested reviewer.
    "team_reviewer": (
        "github",
        ["review_requested"],
        {"reviewer_id": "team:30"},
        "Give the reviewer_id filter an account's stable id",
    ),
}


@pytest.mark.parametrize("case", list(_NARROWED))
def test_a_rule_takes_only_filters_that_narrow_each_of_its_events_by_an_id(case: str) -> None:
    """Each filter must narrow every event and be one its watcher reads, by one account's whole
    id, as the watcher can't tell whose "me" a save meant. A refusal names what it can't take."""
    provider, events, filters, refusal = _NARROWED[case]
    body = json.dumps({**_source_body(provider), "events": events, "filters": filters})
    if refusal is None:
        assert connection_rule_reads.RuleBody.model_validate_json(body).filters == filters
        return
    with pytest.raises(ValidationError) as refused:
        connection_rule_reads.RuleBody.model_validate_json(body)
    assert [error["msg"] for error in refused.value.errors()] == [f"Value error, {refusal}"]


@pytest.mark.asyncio
async def test_a_rules_filter_is_stored_and_its_watcher_reads_it(make: Any) -> None:
    """A filter the rule's events take is stored and told to its watcher, as a reviewer's is to
    a review request watcher. One they don't take gets a 422 that names it, an event the
    provider doesn't have gets the save's 409, and neither stores anything."""
    app, client, project = await rule_project(make)
    author = {"author_id": "583231"}
    response = await save(client, project, _body(filters=author))
    assert response.status_code == 200, response.text
    assert (response.json()["filters"], response.json()["health"]["state"]) == (author, "healthy")
    rules = ConnectionRuleStore(app.state.factory.beta)
    rule = rules.get(project, response.json()["id"])
    assert rule is not None and rule.filters == author
    [task] = watchers(app)
    narrowing = PROVIDERS["github"].filters["author_id"].text.format(value="583231")
    assert f"leave them out.\n\n{narrowing}\n\n" in task.prompt
    other = {"repository_id": REPOSITORY_ID + 1, "repository": "example/tools"}
    body = _body("save-2", source_scope=other, filters={"assignee_id": "583231"})
    refused = await save(client, project, body)
    assert refused.status_code == 422, refused.text
    message = "Value error, GitHub issue_opened events can't be narrowed by assignee_id"
    assert [error["msg"] for error in refused.json()["detail"]] == [message]
    unknown = await save(
        client, project, _body("save-3", source_scope=other, events=["issue_closed"])
    )
    assert (unknown.status_code, unknown.json()["error"]["message"]) == (
        409,
        "GitHub rules can't watch issue_closed",
    )
    assert [item.id for item in rules.list_by_project(project).items] == [rule.id]
    assert [item.id for item in app.state.scheduled_task_store.list()] == [task.id]
    # Its watcher is told whose review requests to forward; applying that is its own job.
    reviewed = {"repository_id": REPOSITORY_ID + 2, "repository": "example/reviews"}
    reviewer = {"reviewer_id": "583231"}
    body = _body("save-4", source_scope=reviewed, events=["review_requested"], filters=reviewer)
    assert (await save(client, project, body)).status_code == 200
    [reviews] = [watcher for watcher in watchers(app) if watcher.id != task.id]
    assert "requested_reviewer.id in the API, is 583231; a request for a team" in reviews.prompt


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["github", "jira"])
async def test_a_retried_save_reports_a_failed_start_for_repair_to_recover(
    make: Any, monkeypatch: pytest.MonkeyPatch, provider: str
) -> None:
    make_live(monkeypatch, provider)
    app, client, project = await rule_project(make)
    factory = app.state.factory
    create = factory.slack_manager_create_session
    failures = [OmnigentError("The Lead's host is unreachable", code=ErrorCode.CONFLICT)]

    def fails_once(task: Any, owner: Any) -> Any:
        if failures:
            raise failures.pop()
        return create(task, owner)

    # The start stores its task's id, then fails to prepare the watcher's session.
    monkeypatch.setattr(factory, "slack_manager_create_session", fails_once)
    failed = await save(client, project, _source_body(provider))
    assert failed.status_code == 409, failed.text
    # As for a Slack link, a retry whose task exists returns the stored rule, which needs Repair.
    retried = await save(client, project, _source_body(provider))
    assert retried.status_code == 200, retried.text
    assert retried.json()["health"]["state"] == "needs_repair"
    assert len(watchers(app)) == 1
    repaired = await client.post(_rules(project, retried.json()["id"]) + "/repair")
    assert repaired.json()["health"]["state"] == "healthy", repaired.text
    [task] = watchers(app)
    assert (task.state, task.session_id is not None) == ("active", True)


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["github", "jira"])
async def test_a_retried_save_starts_again_when_its_watchers_task_was_never_created(
    make: Any, monkeypatch: pytest.MonkeyPatch, provider: str
) -> None:
    make_live(monkeypatch, provider)
    app, client, project = await rule_project(make)
    tasks = app.state.scheduled_task_store
    create = tasks.create
    failures = [OmnigentError("Example task store failure", code=ErrorCode.CONFLICT)]

    def fails_once(*args: Any, **kwargs: Any) -> Any:
        if failures:
            raise failures.pop()
        return create(*args, **kwargs)

    # The start stores its task's id, then fails to create the task.
    monkeypatch.setattr(tasks, "create", fails_once)
    body = _source_body(provider)
    failed = await save(client, project, body)
    assert failed.status_code == 409, failed.text
    # As for a Slack link, a retry whose task is missing starts the watcher again.
    retried = await save(client, project, body)
    assert retried.status_code == 200, retried.text
    assert retried.json()["health"]["state"] == "healthy"
    [task] = watchers(app)
    assert (task.state, task.session_id is not None) == ("active", True)

    async def no_host(*_: Any, **__: Any) -> None:
        return None

    # A retry whose task exists checks no host, so it answers while the Lead is away.
    monkeypatch.setattr(app.state.factory, "slack_manager_check_host", no_host)
    again = await save(client, project, body)
    assert (again.status_code, again.json().get("id")) == (200, retried.json()["id"]), again.text
    assert [watcher.id for watcher in watchers(app)] == [task.id]


@pytest.mark.asyncio
async def test_a_single_user_servers_rule_is_saved_under_its_local_owner(make: Any) -> None:
    """An ownerless project's rule belongs to the local user, the owner disclosure reads."""
    app, client, project, _ = await make(
        "factory", opted_in=True, executor={"config": {"harness": "claude-native"}}
    )
    response = await client.post(_rules(project), json=_body())
    assert response.status_code == 200, response.text
    record = app.state.factory.project(project)
    rule = ConnectionRuleStore(app.state.factory.beta).get(project, response.json()["id"])
    assert record.user_id is None and connection_owner(record).id == RESERVED_USER_LOCAL
    assert (rule.account_ref.principal_user_id, rule.created_by) == (RESERVED_USER_LOCAL,) * 2


@pytest.mark.asyncio
async def test_a_jira_rule_is_refused_by_repair_and_by_a_second_save(make: Any) -> None:
    """The routes refuse a Jira rule before any task exists; the shared steps' rows cover its
    start, Resume and fire."""
    app, client, project = await rule_project(make)
    factory, tasks = app.state.factory, app.state.scheduled_task_store
    rules = ConnectionRuleStore(factory.beta)
    # A rule a Jira-capable server stored is refused by Repair before any task exists.
    rule = _jira_rule(project)
    assert rules.put(rule)
    repaired = await client.post(_rules(project, rule.id) + "/repair")
    assert (repaired.status_code, repaired.json()["error"]["message"]) == (409, UNSUPPORTED)
    assert tasks.list() == []
    # A second rule on its source is refused whatever its events, before any start.
    other = replace(rule, request_key="jira-2", events=["assignee_changed"])
    with pytest.raises(OmnigentError, match="already has a rule for that source"):
        save_rule(
            factory,
            factory.project(project),
            other,
            ("unused", ()),
            ManagerPlacement(),
            None,
            ALICE,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["github", "jira"])
async def test_pause_resume_repair_and_delete_change_the_watcher_through_its_rule(
    make: Any, monkeypatch: pytest.MonkeyPatch, provider: str
) -> None:
    make_live(monkeypatch, provider)
    app, client, project, rule, task = await saved_rule(make, provider)
    tasks, url = app.state.scheduled_task_store, _rules(project, rule.id)
    paused = await client.post(url + "/pause")
    assert paused.status_code == 200, paused.text
    assert (paused.json()["desired_state"], paused.json()["health"]["state"]) == (
        "paused",
        "paused",
    )
    assert tasks.get(task.id).state == "paused"
    # While this server can't run the provider, Resume leaves its watcher paused.
    monkeypatch.setitem(PROVIDERS, provider, replace(PROVIDERS[provider], live=False))
    held = await client.post(url + "/resume")
    assert (held.status_code, tasks.get(task.id).state) == (200, "paused"), held.text
    make_live(monkeypatch, provider)
    resumed = await client.post(url + "/resume")
    assert resumed.json()["health"]["state"] == "healthy", resumed.text
    assert tasks.get(task.id).state == "active"
    # An edited watcher reads as needing Repair, which restores its rule's configuration.
    tasks.update(task.id, rrule="FREQ=MINUTELY;INTERVAL=5")
    assert (await client.get(url)).json()["health"]["state"] == "needs_repair"
    # Repair carries the last reply's checkpoint into the replacement's first run only.
    checked = "2026-01-01T00:00:00Z"
    _reply(app, task.session_id, f"Done.\n\nCHECKED_THROUGH: {checked}")
    repaired = await client.post(url + "/repair")
    assert repaired.json()["health"]["state"] == "healthy", repaired.text
    [current] = watchers(app)
    assert current.rrule == task.rrule
    prompts: list[str] = []
    await _fire(app, current, prompts=prompts)
    await _fire(app, current, prompts=prompts)
    tag, name = f"omnigent-{provider}-checkpoint", PROVIDERS[provider].name
    note = (
        f"<{tag}>\nThe manager this one replaces checked {name} through CHECKED_THROUGH: "
        f"{checked}. Do not forward items at or before it, unless your own record is later.\n"
        f"</{tag}>"
    )
    assert prompts == [f"{current.prompt}\n\n{note}", current.prompt]
    # A future checkpoint is ignored, so the next Repair carries the earlier one again.
    _reply(app, current.session_id, "Done.\n\nCHECKED_THROUGH: 2999-01-01T00:00:00Z")
    assert (await client.post(url + "/repair")).status_code == 200
    [current] = watchers(app)
    prompts.clear()
    await _fire(app, current, prompts=prompts)
    assert prompts == [f"{current.prompt}\n\n{note}"]
    deleted = await client.delete(url)
    assert deleted.json() == {"object": "connection_rule", "id": rule.id, "deleted": True}
    assert (watchers(app), tasks.get(current.id)) == ([], None)
    assert (await client.get(url)).status_code == 404
    assert (await client.delete(url)).status_code == 404
    # The save and the Delete each count once, by provider; the other changes and a
    # second Delete count nothing.
    assert _connection_usage(app, project) == [
        ("connection.added", {"provider": provider}),
        ("connection.removed", {"provider": provider}),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("who", SLACK_REFUSALS)
async def test_rule_controls_refuse_callers_without_the_creators_controls(
    make: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch, who: str
) -> None:
    """Below Manager, off a team or from a session, every rule control refuses with no change."""
    from tests.server.routes.test_factory_routes import _from_agent

    level, team, status = SLACK_REFUSALS[who]
    app, client, project, rule, task = await team_rule(make, db_uri, monkeypatch)
    if level is not None:
        share_project(db_uri, project, BOB, level)
    if team == "personal":
        app.state.factory.factory_team = None
        record_project_team(db_uri, project, None)
    elif team != "team":
        team_hook(app.state.factory, None, error=RuntimeError("teams unavailable"))
    rules, tasks = ConnectionRuleStore(app.state.factory.beta), app.state.scheduled_task_store
    url = _rules(project, rule.id)
    bob = _from_agent(db_uri, BOB) if who == "managers_session" else {"X-Forwarded-Email": BOB}
    if who in ("editor", "viewer"):
        # A person below Manager reads the reduced view.
        seen = (await client.get(url, headers=bob)).json()
        assert "source_scope" not in seen and seen["can_manage"] is False
    other = _body("save-2", source_scope={"repository_id": 1, "repository": "example/other"})

    def stored() -> tuple[Any, ...]:
        return rules.get(project, rule.id), tasks.get(task.id), len(watchers(app))

    before = stored()
    for method, path, body in (
        ("POST", _rules(project), other),
        ("POST", url + "/repair", None),
        ("POST", url + "/pause", None),
        ("POST", url + "/resume", None),
        ("PUT", url + "/reply-settings", {"allow_lead_reply": False, "ask_ticket_link": False}),
        ("DELETE", url, None),
    ):
        response = await client.request(method, path, json=body, headers=bob)
        assert response.status_code == status, (method, path, response.text)
        assert stored() == before, (method, path)


def _rule_requests(project: str, rule_id: str) -> list[tuple[str, str, Any]]:
    """A page, a rule, each write on it, then an empty page."""
    url = _rules(project, rule_id)
    other = _body("save-2", source_scope={"repository_id": 1, "repository": "example/other"})
    return [
        ("GET", _rules(project), None),
        ("GET", url, None),
        ("POST", _rules(project), other),
        ("POST", url + "/repair", None),
        ("POST", url + "/pause", None),
        ("POST", url + "/resume", None),
        ("PUT", url + "/reply-settings", {"allow_lead_reply": False, "ask_ticket_link": False}),
        ("DELETE", url, None),
        ("GET", _rules(project) + "?provider=jira", None),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("team", [False, True], ids=["personal", "team"])
async def test_each_rule_request_reads_a_team_rows_team_once(
    make: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch, team: bool
) -> None:
    """A personal project's row has no team, so no rule request asks the team hook. A team
    project's request reads its team once, and an empty page not at all; a save or Repair
    reads it once more, to prepare the watcher's session on the team's host."""
    app, client, project, rule, _ = await (
        team_rule(make, db_uri, monkeypatch) if team else saved_rule(make)
    )
    hook, calls = app.state.factory.factory_team or (lambda _found: None), []
    app.state.factory.factory_team = lambda found: calls.append(found.id) or hook(found)
    for method, path, body in _rule_requests(project, rule.id):
        calls.clear()
        response = await client.request(method, path, json=body)
        assert response.is_success, (method, path, response.text)
        prepares = method == "POST" and not path.endswith(("/pause", "/resume"))
        reads = 0 if not team or "provider=jira" in path else 2 if prepares else 1
        assert calls == [project] * reads, (method, path)


@pytest.mark.asyncio
@pytest.mark.parametrize("owner_team", [None, "team-a"], ids=["personal", "team"])
async def test_a_watchers_fire_reads_a_team_rows_team_once(
    make: Any, db_uri: str, owner_team: str | None
) -> None:
    """A watcher's fire reads its project's team once for a team's row, in its preflight,
    and asks no team hook for a personal row."""
    from omnigent.factory.team import FactoryTeam

    app, _client, project, _rule, task = await saved_rule(make)
    calls = team_hook(
        app.state.factory, FactoryTeam("team-a", "principal@example.test", "team-host")
    )
    record_project_team(db_uri, project, owner_team)
    await _fire(app, task)
    assert calls == ([project] if owner_team else [])


@pytest.mark.asyncio
async def test_a_team_managers_rule_changes_act_as_its_owner_with_accounts(
    make: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Manager's request carries their own account, so their changes to the owner's rule
    watcher run in the owner's account scope and are recorded as theirs. Their new rule is the
    owner's, its watcher prepared on the team's host, where this server leaves it paused."""
    from tests.factory.test_beta_usage import _events

    auth, accounts, headers = _accounts(db_uri)
    app, client, project, rule, task = await team_rule(
        make,
        db_uri,
        monkeypatch,
        auth_provider=auth,
        account_store=accounts,
        headers=headers(ALICE),
    )
    share_project(db_uri, project, BOB, LEVEL_MANAGE)
    tasks, url, bob = app.state.scheduled_task_store, _rules(project, rule.id), headers(BOB)
    # A Manager reads the owner's full view.
    assert (await client.get(url, headers=bob)).json() == (await client.get(url)).json()
    # Resume keeps a team's watcher paused until it runs as its team.
    for action, state in (("pause", "paused"), ("resume", "active")):
        changed = await client.post(f"{url}/{action}", headers=bob)
        assert changed.status_code == 200, changed.text
        assert (changed.json()["desired_state"], tasks.get(task.id).state) == (state, "paused")
        assert changed.json()["can_manage"] is True
    settings = {"allow_lead_reply": False, "ask_ticket_link": False}
    assert (await client.post(url + "/repair", headers=bob)).status_code == 200
    saved = await client.put(url + "/reply-settings", json=settings, headers=bob)
    assert saved.status_code == 200, saved.text
    deleted = await client.delete(url, headers=bob)
    assert deleted.status_code == 200, deleted.text
    assert (watchers(app), tasks.get(task.id)) == ([], None)
    added = await client.post(_rules(project), json=_body("save-2"), headers=bob)
    assert added.status_code == 200, added.text
    assert (added.json()["desired_state"], added.json()["can_manage"]) == ("active", True)
    # The Manager's rule and its watcher are the owner's, prepared on the team's host.
    [found] = ConnectionRuleStore(app.state.factory.beta).list_by_project(project).items
    assert (found.account_ref.principal_user_id, found.created_by) == (ALICE, ALICE)
    team, watcher = app.state.factory.factory_team(None), tasks.get(found.manager_task_id)
    assert (watcher.user_id, watcher.owner_team) == (ALICE, "team-a")
    assert watcher.host_id == team.host_id
    events = _events(app.state.factory, project)
    added_by = sorted(event["user_id"] for event in events if event["name"] == "connection.added")
    assert added_by == [ALICE, BOB]
    # This server prepares a team's watcher but leaves it paused; the deployment runs it.
    assert watcher.state == "paused" and tasks.list_runs(watcher.id) == ([], None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "placement",
    [None, ManagerPlacement(execution_target="managed_sandbox")],
    ids=["no-lead", "sandbox-lead"],
)
async def test_a_watcher_with_no_place_to_run_saves_nothing(
    make: Any, monkeypatch: pytest.MonkeyPatch, placement: Any
) -> None:
    app, client, project = await rule_project(make)

    async def place(*_: Any, **__: Any) -> Any:
        return placement

    monkeypatch.setattr(app.state.factory, "slack_manager_check_host", place)
    response = await save(client, project, _body())
    assert response.status_code == 409, response.text
    assert ConnectionRuleStore(app.state.factory.beta).list_by_project(project).items == []
    assert watchers(app) == []
    if placement is None:
        # A rule and a Slack link say the same thing while the Lead isn't running.
        linked = (await _link(client, project)).json()
        assert [response.json()["error"]["message"], linked["manager_reason"]] == [
            f"Start the Lead, then try again: the {name} manager runs beside it."
            for name in ("GitHub", "Slack")
        ]
        assert linked["manager_state"] == "lead_not_started"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("step", "cancels"), [("save", 0), ("save", 1), ("save", 2), ("repair", 1)]
)
async def test_a_save_or_repair_registers_its_watcher_with_a_legacy_scheduler(
    make: Any, monkeypatch: pytest.MonkeyPatch, step: str, cancels: int
) -> None:
    app, client, project = await rule_project(make)
    # With durable dispatch off, this scheduler loads tasks only when it starts.
    scheduler = ScheduledTaskScheduler(app.state.scheduled_task_store, AsyncMock())
    app.state.scheduled_task_dispatch_enabled = False
    app.state.scheduled_task_scheduler = scheduler
    loop = asyncio.get_running_loop()
    request: list[asyncio.Task[httpx.Response]] = []
    executor = app.state.factory.slack_manager_executor
    run = executor.run

    async def cancelled_after_the_write(func: Any, *args: Any, **kwargs: Any) -> Any:
        def write(*inner: Any, **named: Any) -> Any:
            written = func(*inner, **named)
            # The client goes away once the watcher is stored, and is cancelled again while
            # its request waits for the save.
            loop.call_soon_threadsafe(request[0].cancel)
            if cancels > 1:
                loop.call_soon_threadsafe(loop.call_soon, request[0].cancel)
            return written

        return await run(write, *args, **kwargs)

    await scheduler.start()
    try:
        first = (await save(client, project, _body())).json()["id"] if step == "repair" else None
        replaced = [task.id for task in watchers(app)]
        if cancels:
            monkeypatch.setattr(executor, "run", cancelled_after_the_write)
        sent = (
            client.post(_rules(project, first) + "/repair")
            if first
            else save(client, project, _body())
        )
        request.append(asyncio.create_task(sent))
        if cancels:
            with pytest.raises(asyncio.CancelledError):
                await request[0]
        else:
            response = await request[0]
            assert response.status_code == 200, response.text
        [task] = watchers(app)
        assert task.id not in replaced and scheduler.next_run_at(task.id) is not None
    finally:
        scheduler.stop()


@pytest.mark.asyncio
async def test_a_save_that_fails_after_its_request_is_cancelled_logs_the_failure(
    make: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _, client, project = await rule_project(make)
    loop = asyncio.get_running_loop()
    request: list[asyncio.Task[httpx.Response]] = []

    def fails_after_the_client_goes_away(*_: Any) -> None:
        loop.call_soon_threadsafe(request[0].cancel)
        raise RuntimeError("Synthetic save failure")

    monkeypatch.setattr(connection_rule_reads, "save_rule", fails_after_the_client_goes_away)
    request.append(asyncio.create_task(save(client, project, _body())))
    with caplog.at_level(logging.WARNING, connection_rule_reads.__name__):
        with pytest.raises(asyncio.CancelledError):
            await request[0]
    [record] = [
        record for record in caplog.records if record.name == connection_rule_reads.__name__
    ]
    assert str(record.exc_info[1]) == "Synthetic save failure"


class _OwnerOff(FeatureFlags):
    """Factory on for everyone but the project's owner."""

    def enabled(self, feature: Feature) -> bool:
        return feature is Feature.FACTORY or super().enabled(feature)

    def enabled_for(self, feature: Feature, user_id: str | None) -> bool:
        return user_id != ALICE if feature is Feature.FACTORY else super().enabled(feature)


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["github", "jira"])
async def test_a_fire_continues_the_watchers_session_with_its_saved_prompt_only(
    make: Any, monkeypatch: pytest.MonkeyPatch, provider: str
) -> None:
    make_live(monkeypatch, provider)
    app, _, _, _, task = await saved_rule(make, provider)
    _, scope, event = SOURCES[provider]
    source = scope[PROVIDERS[provider].source_name]
    poll = str(PROVIDERS[provider].events[event].poll).format(**scope, source=source)
    # The first run looks the source up the way its poll reads it, never by its name.
    lookup = f"first look up the {PROVIDERS[provider].source_name} read-only"
    assert poll in task.prompt and lookup in task.prompt
    prompts: list[str] = []
    delivered, run = await _fire(app, task, prompts=prompts)
    assert delivered == [(task.session_id, task.prompt)]
    # A Slack manager's sender note would tell a GitHub watcher about Slack senders.
    assert prompts == [task.prompt]
    assert run.status != "skipped", run.error
    # Real polls are minutes apart, so each one writes its last_run_at stamp.
    app.state.scheduled_task_store.update(task.id, last_run_at=1)
    with recorded_statements(engines=[sa.Engine]) as statements:
        delivered, _ = await _fire(app, task)
    # A rule's poll runs the statements a Slack manager's does.
    queries = [sql for sql in statements if not sql.startswith("PRAGMA")]
    assert (len(delivered), len(queries)) == (1, BOUND_CONNECTED_POLL_STATEMENTS), queries


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("closed", "state"),
    [
        ("owner_off", "active"),
        ("paused", "active"),
        ("operation", "active"),
        ("shared", "paused"),
        ("another_owner", "active"),
        ("busy", "active"),
    ],
)
async def test_a_closed_rule_watcher_runs_no_turn(
    make: Any, db_uri: str, closed: str, state: str
) -> None:
    app, _, project, rule, task = await saved_rule(make)
    factory, tasks = app.state.factory, app.state.scheduled_task_store
    if closed == "owner_off":
        app.state.feature_flags = _OwnerOff()
    elif closed in ("paused", "operation"):
        changes = (
            {"desired_state": "paused"}
            if closed == "paused"
            else {
                "manager_operation": {"token": uuid.uuid4().hex, "started_at": factory.beta.now()}
            }
        )
        factory.beta.update_claim_metadata(
            project, "connection_rule", rule.id, changes, claim_kind=None
        )
    elif closed == "shared":
        # Shared while its header was edited away, then given its header back.
        tasks.update(task.id, prompt="Watch")
        app.state.permission_store.ensure_user(BOB)
        app.state.permission_store.grant_for_scheduled_task(BOB, task.id, LEVEL_READ)
        task = tasks.update(task.id, prompt=task.prompt)
    elif closed == "another_owner":
        app.state.permission_store.ensure_user(BOB)
        with get_or_create_engine(db_uri).begin() as connection:
            connection.execute(
                sa.update(SqlScheduledTask)
                .where(SqlScheduledTask.id == task.id)
                .values(user_id=BOB)
            )
        task = tasks.get(task.id)
    else:
        # Run now while the last run still works: a skip-mode watcher skips it, unpaused.
        factory.conversation_store.set_session_live_status(task.session_id, "running")
    with recorded_statements(engines=[sa.Engine]) as statements:
        delivered, run = await _fire(app, task)
    assert (delivered, run.status) == ([], "skipped"), run.error
    beta = [sql for sql in statements if "beta_factory" in sql]
    # Off for the project's owner reads nothing of Factory's.
    assert closed != "owner_off" or beta == [], beta
    assert tasks.get(task.id).state == state


@pytest.mark.asyncio
async def test_a_busy_slack_manager_still_runs(make: Any) -> None:
    app, _, _, _, task = await _manager(make)
    app.state.factory.conversation_store.set_session_live_status(task.session_id, "running")
    delivered, run = await _fire(app, task)
    assert (len(delivered), run.status) == (1, "succeeded"), run.error
