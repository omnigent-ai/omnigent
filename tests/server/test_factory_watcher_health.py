"""Stored connection-rule watcher health, evaluated without any store reads."""

from __future__ import annotations

import json
import time
from dataclasses import asdict, replace
from typing import Any

import pytest

from omnigent.entities import Conversation, ScheduledTask
from omnigent.factory.beta.connection_rules import ConnectionRule
from omnigent.factory.beta.watcher_health import (
    MANAGER_OPERATION_TIMEOUT_SECONDS,
    GrantObservation,
    WatcherHealth,
    holds_manager_operation,
    manager_session_matches,
    run_refusal,
    watcher_health,
)
from omnigent.factory.managed_tasks import PROVIDERS, WatcherTarget
from omnigent.factory.session_messaging import MANAGER_TARGET_LABEL
from omnigent.factory.team import TEAM_EXECUTION_UNAVAILABLE
from omnigent.server.auth import RESERVED_USER_LOCAL
from omnigent.stores.conversation_store import SCHEDULED_TASK_ORIGIN_LABEL_KEY
from tests.server.test_factory_connection_rule_ownership import _rule

REPAIR = WatcherHealth("needs_repair", "repair_watcher")


def watcher_prompt(rule: ConnectionRule) -> str:
    """A prompt whose trigger header names *rule*, as a Connections watcher's does."""
    target = {"projectId": rule.project_id, "ruleId": rule.id}
    config = {"source": rule.provider, "factoryTarget": target}
    return f"<!-- omnigent-trigger v1 {json.dumps(config)} -->\nWatch"


@pytest.fixture
def provider() -> str:
    return "jira"


@pytest.fixture
def watcher(provider: str) -> tuple[ConnectionRule, ScheduledTask, Conversation]:
    task = ScheduledTask(
        id="example-watcher",
        name="Rule watcher",
        prompt="",
        rrule="FREQ=HOURLY",
        user_id="owner@example.test",
        agent_id="example-agent",
        timezone="UTC",
        created_at=1,
    )
    rule = _rule("a" * 32, task, provider, "current")
    task = replace(
        task, prompt=watcher_prompt(rule), session_mode="continue", session_id="example-session"
    )
    session = Conversation(
        id="example-session",
        created_at=1,
        updated_at=1,
        root_conversation_id="example-session",
        agent_id=task.agent_id,
        host_id="example-host",
        labels={SCHEDULED_TASK_ORIGIN_LABEL_KEY: task.id},
    )
    return rule, task, session


def _health(
    rule: ConnectionRule,
    task: ScheduledTask | None,
    session: Conversation | None,
    *,
    lead_started: bool = True,
    grant: GrantObservation = "ok",
    can_manage: bool = True,
    task_has_grants: bool = False,
    session_usable: bool | None = None,
) -> WatcherHealth:
    if session_usable is None:
        # The route's continuation check includes this match.
        target = f"{rule.project_id}:{rule.id}"
        session_usable = task is not None and manager_session_matches(task, session, target=target)
    return watcher_health(
        PROVIDERS[rule.provider],
        {**rule.extra, **asdict(rule)},
        task,
        session,
        target=WatcherTarget(rule.project_id, rule.id, "connection_rule"),
        lead_started=lambda: lead_started,
        task_has_grants=task_has_grants,
        session_usable=session_usable,
        grant=grant,
        can_manage=can_manage,
    )


@pytest.mark.parametrize(
    "provider,owner_team",
    [("jira", None), ("linear", None), ("github", None), ("pagerduty", None), ("github", "team")],
)
def test_healthy_is_pure_and_ignores_unknown_grant(watcher: Any, owner_team: str | None) -> None:
    rule, task, session = watcher
    task = replace(task, owner_team=owner_team)
    before = [asdict(value) for value in (rule, task, session)]
    healthy = WatcherHealth("healthy", reason=TEAM_EXECUTION_UNAVAILABLE if owner_team else None)
    assert _health(rule, task, session) == healthy
    assert _health(rule, task, session, grant="unknown") == healthy
    assert [asdict(value) for value in (rule, task, session)] == before


@pytest.mark.parametrize("lead_started", [False, True])
def test_missing_task_needs_repair(watcher: Any, lead_started: bool) -> None:
    rule, _, _ = watcher
    expected = REPAIR if lead_started else replace(REPAIR, state="lead_not_started")
    assert _health(rule, None, None, lead_started=lead_started) == expected


@pytest.mark.parametrize(
    "changes",
    [
        {"id": "displaced-watcher"},
        {"user_id": "other@example.test"},
        {"prompt": "edited"},
        {"state": "deleted"},
        {"state": "completed"},
        {"session_id": None},
        {"project_id": "example-project"},
        # A team task's problem wins over why this server refuses its runs.
        {"owner_team": "team", "prompt": "edited"},
    ],
)
def test_invalid_task_needs_repair(watcher: Any, changes: dict[str, Any]) -> None:
    rule, task, session = watcher
    assert _health(rule, replace(task, **changes), session) == REPAIR


@pytest.mark.parametrize("held_by", ["no_task", "current", "displaced"])
@pytest.mark.parametrize("expired", [False, True])
def test_an_operation_in_progress_is_starting_until_it_expires(
    watcher: Any, held_by: str, expired: bool
) -> None:
    rule, task, session = watcher
    started_at = int(time.time()) - (MANAGER_OPERATION_TIMEOUT_SECONDS if expired else 0)
    rule = replace(rule, manager_operation={"token": "example", "started_at": started_at})
    observed = {"no_task": None, "current": task, "displaced": replace(task, id="other")}[held_by]
    health = _health(rule, observed, session if observed is not None else None)
    if held_by == "displaced":
        # An operation never hides a task the connection doesn't name.
        assert health == REPAIR
    elif expired:
        reason = "A previous repair did not finish; click Repair. Polling is held."
        assert health == replace(REPAIR, reason=reason)
    else:
        reason = "Repair is in progress; polling is held."
        assert health == WatcherHealth("starting", reason=reason)


def test_local_principal_owns_ownerless_watcher(watcher: Any) -> None:
    rule, task, session = watcher
    account = replace(rule.account_ref, principal_user_id=RESERVED_USER_LOCAL)
    healthy = _health(replace(rule, account_ref=account), replace(task, user_id=None), session)
    assert healthy == WatcherHealth("healthy")


def test_header_must_name_this_rule(watcher: Any) -> None:
    rule, task, session = watcher
    other = replace(rule, id="b" * 32)
    assert _health(rule, replace(task, prompt=watcher_prompt(other)), session) == REPAIR


@pytest.mark.parametrize(
    "observations",
    [
        {"task_has_grants": True},
        {"session_usable": False},
    ],
)
def test_external_safety_observations_need_repair(
    watcher: Any, observations: dict[str, Any]
) -> None:
    rule, task, session = watcher
    assert _health(rule, task, session, **observations) == REPAIR


@pytest.mark.parametrize(
    "changes",
    [
        {"id": "different-session"},
        {"archived": True},
        {"project_id": "different-project"},
        {"parent_conversation_id": "parent-session"},
        {"agent_id": "different-agent"},
        {"labels": {}},
        {"labels": {SCHEDULED_TASK_ORIGIN_LABEL_KEY: "different-watcher"}},
        {"host_id": None},
    ],
)
def test_unusable_session_needs_repair(watcher: Any, changes: dict[str, Any]) -> None:
    rule, task, session = watcher
    assert _health(rule, task, replace(session, **changes)) == REPAIR


def test_missing_session_needs_repair(watcher: Any) -> None:
    rule, task, _ = watcher
    assert _health(rule, task, None) == REPAIR


def test_session_target_label(watcher: Any) -> None:
    rule, task, session = watcher
    for target, expected in (
        (f"{rule.project_id}:{rule.id}", WatcherHealth("healthy")),
        ("wrong-target", REPAIR),
    ):
        labeled = replace(session, labels={**session.labels, MANAGER_TARGET_LABEL: target})
        assert _health(rule, task, labeled) == expected


@pytest.mark.parametrize("desired_state,task_state", [("active", "paused"), ("paused", "active")])
def test_state_mismatch_needs_repair(watcher: Any, desired_state: str, task_state: str) -> None:
    rule, task, session = watcher
    rule = replace(rule, desired_state=desired_state)
    paused = "This Jira watcher is paused; Repair in Connections resumes it."
    expected = replace(REPAIR, reason=paused if task_state == "paused" else None)
    assert _health(rule, replace(task, state=task_state), session) == expected


def test_paused_precedes_lead_recovery(watcher: Any) -> None:
    rule, task, session = watcher
    assert _health(
        replace(rule, desired_state="paused"),
        replace(task, state="paused"),
        session,
        lead_started=False,
    ) == WatcherHealth("paused")


@pytest.mark.parametrize("broken", [False, True])
@pytest.mark.parametrize("can_manage", [False, True])
def test_revoked_grant_takes_action_priority(watcher: Any, broken: bool, can_manage: bool) -> None:
    rule, task, session = watcher
    health = _health(
        rule,
        None if broken else task,
        session,
        lead_started=False,
        grant="revoked",
        can_manage=can_manage,
    )
    assert health == WatcherHealth("needs_repair", "reconnect_account" if can_manage else None)


@pytest.mark.parametrize("can_manage", [False, True])
def test_lead_recovery_does_not_rebuild_watcher(watcher: Any, can_manage: bool) -> None:
    rule, task, session = watcher
    assert _health(rule, task, session, lead_started=False, can_manage=can_manage) == (
        WatcherHealth("lead_not_started", "delivery_recovery" if can_manage else None)
    )


@pytest.mark.parametrize("mode", ["healthy", "broken", "paused", "revoked"])
def test_read_only_view_has_no_actions_or_identities(watcher: Any, mode: str) -> None:
    rule, task, session = watcher
    if mode == "paused":
        rule, task = replace(rule, desired_state="paused"), replace(task, state="paused")
    grant: GrantObservation = "revoked" if mode == "revoked" else "ok"
    manager = _health(rule, None if mode == "broken" else task, session, grant=grant)
    reader = _health(
        rule, None if mode == "broken" else task, session, can_manage=False, grant=grant
    )
    assert reader == replace(manager, action=None)
    assert set(asdict(reader)) == {"state", "action", "reason"}
    for identity in (task.id, task.session_id, rule.account_ref.principal_user_id):
        if identity is not None:
            assert identity not in repr(reader)


def test_a_paused_watcher_names_its_connection() -> None:
    paused = WatcherHealth("paused")
    assert [run_refusal(PROVIDERS[source], paused) for source in ("slack", "github")] == [
        "This Slack link is paused in Connections.",
        "This GitHub connection is paused in Connections.",
    ]


def test_a_held_operation_is_the_callers_until_it_expires() -> None:
    now = time.time()
    held = {"token": "mine", "started_at": int(now)}
    stale = {**held, "started_at": int(now) - MANAGER_OPERATION_TIMEOUT_SECONDS}
    assert holds_manager_operation({"manager_operation": held}, held, now)
    other = {**held, "token": "other"}
    assert not holds_manager_operation({"manager_operation": other}, held, now)
    assert not holds_manager_operation({"manager_operation": stale}, stale, now)
    assert not holds_manager_operation(None, held, now)


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ("ok", WatcherHealth("healthy")),
        (
            "access_denied",
            WatcherHealth(
                "needs_repair",
                "reconnect_account",
                "Jira refused this watcher's account access to its source.",
            ),
        ),
        (
            "account_mismatch",
            WatcherHealth(
                "needs_repair",
                "reconnect_account",
                "This watcher's Jira tools use another account than this rule's.",
            ),
        ),
        (
            "tools_missing",
            WatcherHealth("needs_repair", "repair_watcher", "This watcher has no Jira tools."),
        ),
        (
            "history_unavailable",
            WatcherHealth(
                "healthy",
                reason="This watcher couldn't read all Jira history since its last check.",
            ),
        ),
        (
            "rate_limited",
            WatcherHealth(
                "healthy", reason="Jira rate limited this watcher; it retries next run."
            ),
        ),
        (
            "timeout",
            WatcherHealth(
                "healthy", reason="A Jira read timed out; the watcher retries next run."
            ),
        ),
    ],
)
def test_a_reported_read_status_changes_only_an_otherwise_healthy_watcher(
    watcher: Any, status: GrantObservation, expected: WatcherHealth
) -> None:
    """An account that can't read needs reconnecting, and a gap only adds why; a watcher's own
    lifecycle problem or pause still shows first."""
    rule, task, session = watcher
    assert _health(rule, task, session, grant=status) == expected
    assert _health(rule, task, session, grant=status, can_manage=False) == replace(
        expected, action=None
    )
    paused = replace(rule, desired_state="paused"), replace(task, state="paused")
    assert _health(*paused, session, grant=status) == WatcherHealth("paused")
    assert _health(rule, task, None, grant=status) == REPAIR
