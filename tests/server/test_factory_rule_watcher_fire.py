"""Guard a rule watcher's fire, also on older servers via the frozen _base_watcher_target copy."""

from __future__ import annotations

import json
import re
from dataclasses import replace
from typing import Any

import pytest
import sqlalchemy as sa

from omnigent.db.db_models import SqlScheduledTask
from omnigent.db.utils import get_or_create_engine
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory import slack_trigger
from omnigent.factory.beta import slack_forwarding
from omnigent.factory.beta.connection_rules import ConnectionRuleStore
from omnigent.factory.managed_tasks import PROVIDERS, WatcherTarget
from omnigent.factory.session_messaging import MANAGER_TARGET_LABEL, forwarding_destination
from omnigent.factory.ticket_store import parse_id
from omnigent.server.auth import LEVEL_READ
from tests._helpers.statements import is_write_statement, recorded_statements
from tests.server.test_factory_beta import ALICE, BOB
from tests.server.test_factory_beta_slack_link import _features, _fire, _manager
from tests.server.test_factory_beta_slack_link import make as make
from tests.server.test_factory_connection_rule_save import _body, rule_project, save, watchers

_BASE_HEADER = re.compile(r"<!-- omnigent-trigger v1 ([^\n]*) -->\n")


def _base_watcher_target(prompt: str) -> WatcherTarget | None:
    """A frozen copy of watcher_target from servers that don't read ruleId: a binding wins."""
    match = _BASE_HEADER.match(prompt)
    try:
        config = json.loads(match[1]) if match else None
    except ValueError:
        return None
    if not isinstance(config, dict) or not isinstance(target := config.get("factoryTarget"), dict):
        return None
    source, project = config.get("source"), target.get("projectId")
    binding, rule = target.get("bindingId"), target.get("ruleId")
    if binding is not None:
        if source != "slack":
            return None
        connection, kind = binding, "slack_binding"
    else:
        connection, kind = rule, "connection_rule"
    if not isinstance(project, str) or not isinstance(connection, str):
        return None
    if parse_id(project) != project or parse_id(connection) != connection:
        return None
    known = PROVIDERS.get(source) if isinstance(source, str) else None
    provider = source if known is not None and known.kind == kind else None
    return WatcherTarget(project, connection, kind, provider)


def _on_an_older_server(monkeypatch: pytest.MonkeyPatch) -> None:
    # The fire check recognizes a manager through slack_trigger's parser, the forward check
    # through slack_forwarding's.
    monkeypatch.setattr(slack_trigger, "watcher_target", _base_watcher_target)
    monkeypatch.setattr(slack_forwarding, "watcher_target", _base_watcher_target)


async def rule_watcher(make: Any, db_uri: str) -> tuple[Any, str, Any]:
    app, client, project = await rule_project(make, db_uri)
    response = await save(client, project, _body())
    assert response.status_code == 200, response.text
    [task] = watchers(app)
    return app, project, task


@pytest.mark.asyncio
async def test_a_fire_continues_the_watchers_session_with_its_saved_prompt_only(
    make: Any, db_uri: str
) -> None:
    app, _, task = await rule_watcher(make, db_uri)
    # An hourly fire nearly always finds the project's gate cache expired.
    app.state.factory._gate_cache.clear()
    prompts: list[str] = []
    with recorded_statements(engines=[sa.Engine]) as statements:
        delivered, run = await _fire(app, task, prompts=prompts)
    assert delivered == [(task.session_id, task.prompt)]
    # The rule is read after the preflight's gate, so the project is read once.
    assert len([sql for sql in statements if "FROM projects" in sql]) == 1
    # One rule read a run: no Slack link or first-start marker is read for it.
    assert len([sql for sql in statements if "beta_factory" in sql]) == 1
    # A Slack manager's sender note would tell a GitHub watcher about Slack senders.
    assert prompts == [task.prompt]
    assert run.status != "skipped", run.error
    # The preflight's session check, the first label read, reads only the keys it needs.
    labels = [sql for sql in statements if sql.startswith("SELECT conversation_labels")]
    # SQLite and PostgreSQL quote the reserved column name "key", and MySQL uses backticks.
    assert re.search(r'conversation_labels\.[`"]?key[`"]? IN \(', labels[0]), labels[0]
    # The busy and session checks reuse that read: only delivery reads the session row again.
    rows = [sql for sql in statements if sql.startswith("SELECT conversations.workspace_id, ")]
    activity = "SELECT conversations.id, conversations.updated_at, "
    assert len(rows) == 3 and not [sql for sql in statements if sql.startswith(activity)], rows


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "closed",
    [
        "factory_off",
        "owner_off",
        "beta_unready",
        "another_owner",
        "rule_paused",
        "edited",
        "retargeted",
        "shared",
    ],
)
async def test_a_closed_gate_or_paused_rule_runs_no_turn_and_writes_no_session(
    make: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch, closed: str
) -> None:
    app, project, task = await rule_watcher(make, db_uri)
    factory = app.state.factory
    if closed == "factory_off":
        _features(app, "-factory")
    elif closed == "owner_off":
        enabled = factory._enabled_for
        monkeypatch.setattr(factory, "_enabled_for", lambda user: user != ALICE and enabled(user))
    elif closed == "beta_unready":
        # The deployment reports beta storage as not ready yet.
        monkeypatch.setattr(factory, "_beta_ready", lambda: False)
    elif closed == "another_owner":
        app.state.permission_store.ensure_user(BOB)
        with get_or_create_engine(db_uri).begin() as connection:
            connection.execute(
                sa.update(SqlScheduledTask)
                .where(SqlScheduledTask.id == task.id)
                .values(user_id=BOB)
            )
        task = app.state.scheduled_task_store.get(task.id)
    elif closed == "edited":
        task = app.state.scheduled_task_store.update(task.id, rrule="FREQ=MINUTELY;INTERVAL=5")
    elif closed == "retargeted":
        # The session's target label names another connection's watcher.
        factory.conversation_store.set_labels(task.session_id, {MANAGER_TARGET_LABEL: "p:r"})
    elif closed == "shared":
        # Shared while unlocked, with its header edited away, then given its header back.
        tasks = app.state.scheduled_task_store
        tasks.update(task.id, prompt="Watch")
        app.state.permission_store.ensure_user(BOB)
        app.state.permission_store.grant_for_scheduled_task(BOB, task.id, LEVEL_READ)
        task = tasks.update(task.id, prompt=task.prompt)
    else:
        rules = ConnectionRuleStore(factory.beta)
        [rule] = rules.list_by_project(project).items
        paused = replace(rule, desired_state="paused", revision=rule.revision + 1)
        assert rules.put(paused, expected_revision=rule.revision)
    with recorded_statements(engines=[sa.Engine]) as statements:
        delivered, run = await _fire(app, task)
    assert (delivered, run.status) == ([], "skipped"), run.error
    writes = [sql for sql in statements if is_write_statement(sql)]
    # Only the skipped run and its time are written; the session and the watcher are left alone.
    run_only = ("INSERT INTO scheduled_task_runs", "UPDATE scheduled_tasks SET last_run_at")
    assert all(sql.startswith(run_only) for sql in writes), writes
    beta = [sql for sql in statements if "beta_factory" in sql]
    # Off for everyone reads nothing of Factory's; otherwise one rule read at most.
    assert len(beta) <= (0 if closed == "factory_off" else 1), beta
    assert app.state.scheduled_task_store.get(task.id).state == "active"


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["rule", "slack"])
async def test_run_now_skips_a_busy_rule_watcher_but_not_a_busy_slack_manager(
    make: Any, db_uri: str, kind: str
) -> None:
    if kind == "rule":
        app, _, task = await rule_watcher(make, db_uri)
    else:
        app, _, _, _, task = await _manager(make)
    app.state.factory.conversation_store.set_session_live_status(task.session_id, "running")
    delivered, run = await _fire(app, task)
    if kind == "rule":
        assert (delivered, run.status) == ([], "skipped")
        assert run.error_code == "factory_rule_watcher_busy"
    else:
        # A Slack manager's runs behave as before this check.
        assert (len(delivered), run.status) == (1, "succeeded"), run.error


@pytest.mark.asyncio
@pytest.mark.parametrize("factory", ["off", "on"])
async def test_an_older_server_skips_the_watcher_with_factory_off_and_pauses_it_with_it_on(
    make: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch, factory: str
) -> None:
    app, _, task = await rule_watcher(make, db_uri)
    _on_an_older_server(monkeypatch)
    if factory == "off":
        _features(app, "-factory")
    with recorded_statements(engines=[sa.Engine]) as statements:
        delivered, run = await _fire(app, task)
    assert (delivered, run.status) == ([], "skipped"), run.error
    beta = [sql for sql in statements if "beta_factory" in sql]
    stored = app.state.scheduled_task_store.get(task.id)
    assert stored is not None
    if factory == "off":
        # Skipped before the owner lookup: nothing of the owner's, the project's or Factory's.
        reads = [sql for sql in statements if "FROM users" in sql or "FROM projects" in sql]
        assert (run.error_code, beta, reads) == ("factory_disabled", [], [])
        assert stored.state == "active"
    else:
        # The missing Slack link is its one Factory read; the older server pauses the watcher.
        assert run.error is not None and "no longer available" in run.error
        assert (len(beta), stored.state) == (1, "paused"), beta


@pytest.mark.asyncio
async def test_a_rule_watchers_forward_reaches_the_lead_but_older_servers_refuse_it(
    make: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, project, task = await rule_watcher(make, db_uri)
    factory, tasks = app.state.factory, app.state.scheduled_task_store
    source = factory.conversation_store.get_conversation(task.session_id)
    [rule] = ConnectionRuleStore(factory.beta).list_by_project(project).items
    # On every server, the label lets the session message only lead or orchestrator.
    assert source.labels.get(MANAGER_TARGET_LABEL) == f"{project}:{rule.id}"
    lead = factory.live_router_session(factory.project(project))
    destination = forwarding_destination(factory, tasks, source)
    assert destination is not None and destination.session_id == lead.id
    # An older server reads the rule's id as a Slack link's, and no such link exists.
    _on_an_older_server(monkeypatch)
    with pytest.raises(OmnigentError) as refused:
        forwarding_destination(factory, tasks, source)
    assert refused.value.code == ErrorCode.FORBIDDEN
