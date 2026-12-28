"""Guard a rule watcher's fire: gated before any turn, no Slack notes, Run now skipped if busy."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest
import sqlalchemy as sa

from omnigent.db.db_models import SqlScheduledTask
from omnigent.db.utils import get_or_create_engine
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.beta import slack_forwarding
from omnigent.factory.beta.connection_rules import ConnectionRuleStore
from omnigent.factory.session_messaging import forwarding_destination
from tests._helpers.statements import is_write_statement, recorded_statements
from tests.server.test_factory_beta import ALICE, BOB
from tests.server.test_factory_beta_slack_link import _features, _fire, _manager
from tests.server.test_factory_beta_slack_link import make as make
from tests.server.test_factory_connection_rule_save import _body, rule_project, save, watchers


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
    prompts: list[str] = []
    with recorded_statements(engines=[sa.Engine]) as statements:
        delivered, run = await _fire(app, task, prompts=prompts)
    assert delivered == [(task.session_id, task.prompt)]
    # One rule read a run: no Slack link or first-start marker is read for it.
    assert len([sql for sql in statements if "beta_factory" in sql]) == 1
    # A Slack manager's sender note would tell a GitHub watcher about Slack senders.
    assert prompts == [task.prompt]
    assert run.status != "skipped", run.error


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "closed", ["factory_off", "owner_off", "another_owner", "rule_paused", "edited"]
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
    run_only = ("INSERT INTO scheduled_task_runs", "UPDATE scheduled_tasks SET last_run_at=?")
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
        assert run.error_code != "factory_rule_watcher_busy"


@pytest.mark.asyncio
async def test_a_rule_watchers_forward_to_the_lead_is_refused_on_new_and_older_servers(
    make: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, _, task = await rule_watcher(make, db_uri)
    factory, tasks = app.state.factory, app.state.scheduled_task_store
    source = factory.conversation_store.get_conversation(task.session_id)
    # Here the rule's id names no Slack link; an older server reads no target in a rule's
    # header, but the session's target label still refuses the forward.
    for older in (False, True):
        if older:
            monkeypatch.setattr(slack_forwarding, "factory_target", lambda prompt: None)
        with pytest.raises(OmnigentError) as refused:
            forwarding_destination(factory, tasks, source)
        assert refused.value.code == ErrorCode.FORBIDDEN
