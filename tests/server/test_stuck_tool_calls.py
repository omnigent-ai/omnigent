"""A session stuck on one tool call is labelled for the board and reported to its router once."""

import json
import time

from omnigent.entities.conversation import (
    FunctionCallData,
    FunctionCallOutputData,
    NewConversationItem,
)
from omnigent.server import stuck_tool_calls
from omnigent.server.routes._sessions.common import _session_status_cache
from omnigent.server.stuck_tool_calls import (
    RESOLVED_PREFIX,
    STUCK_AFTER_S,
    STUCK_ALERT_LABEL_KEY,
    STUCK_LABEL_KEY,
    StuckToolCallCheck,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from tests.server.routes.test_project_intake import _project
from tests.server.routes.test_projects_crud import ALICE, _as_user
from tests.server.routes.test_projects_crud import multi_user_app as multi_user_app
from tests.server.routes.test_projects_crud import multi_user_client as multi_user_client
from tests.server.routes.test_projects_crud import project_agents as project_agents


def _call(store: SqlAlchemyConversationStore, session_id: str, name: str, arguments: dict) -> None:
    data = FunctionCallData(
        agent="claude", name=name, arguments=json.dumps(arguments), call_id=f"call-{session_id}"
    )
    store.append(
        session_id, [NewConversationItem(type="function_call", response_id="r", data=data)]
    )


async def test_a_session_stuck_on_one_tool_call_is_labelled_and_its_router_told_once(
    multi_user_app, multi_user_client, db_uri, tmp_path, monkeypatch
):
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path))
    project = await _project(multi_user_client, ALICE, "Stuck factory")
    lead = project["main_session_id"]
    store = SqlAlchemyConversationStore(db_uri)
    worker = store.create_conversation(project_id=project["id"]).id
    delegating = store.create_conversation(project_id=project["id"]).id
    unfiled = store.create_conversation().id
    _call(store, worker, "Bash", {"command": "cat   -"})
    _call(store, lead, "Bash", {"command": "sleep 99999"})
    _call(store, delegating, "Task", {"prompt": "Review it"})
    _call(store, unfiled, "Bash", {"command": "cat"})
    for session_id in (worker, lead, delegating, unfiled):
        monkeypatch.setitem(_session_status_cache, session_id, "running")
    sent: list[tuple[str, str]] = []

    async def capture(self, session_id: str, text: str, user_id: str | None, **_: str) -> None:
        sent.append((session_id, text))

    monkeypatch.setattr(StuckToolCallCheck, "_send", capture)

    def label(session_id: str) -> str | None:
        return (store.get_conversation(session_id).labels or {}).get(STUCK_LABEL_KEY)

    check = StuckToolCallCheck(multi_user_app)
    started = time.time()
    await check.check_once(now=started)
    await check.check_once(now=started + STUCK_AFTER_S - 60)
    assert [label(sid) for sid in (worker, lead)] == [None, None]

    await check.check_once(now=started + STUCK_AFTER_S + 60)
    assert label(worker).startswith("tool call: Bash `cat -`, ")
    # A stuck Lead is labelled; a sub-agent's call and a session in no project aren't.
    assert label(lead).startswith("tool call: Bash `sleep 99999`, ")
    assert (label(delegating), label(unfiled)) == (None, None)
    # Only the worker's router hears, once: the Lead can't act on its own alert.
    [(router, text)] = sent
    assert router == lead
    assert "Bash `cat -`" in text and f'sys_session_interrupt(session_id="{worker}")' in text
    await check.check_once(now=started + STUCK_AFTER_S + 600)
    assert len(sent) == 1

    # The call returns: the session is no longer stuck.
    output = FunctionCallOutputData(call_id=f"call-{worker}", output="")
    store.append(
        worker, [NewConversationItem(type="function_call_output", response_id="r", data=output)]
    )
    await check.check_once(now=started + STUCK_AFTER_S + 660)
    assert label(worker) is None
    # The router hears that its alert no longer applies.
    assert sent[1][0] == lead and f"[{RESOLVED_PREFIX}] Session `{worker[:8]}`" in sent[1][1]
    assert "moved on after 31 min" in sent[1][1]

    # A label set before a restart still clears once that session stops running.
    monkeypatch.setitem(_session_status_cache, lead, "idle")
    await StuckToolCallCheck(multi_user_app).check_once(now=started + STUCK_AFTER_S + 720)
    assert label(lead) is None
    assert json.loads(stuck_tool_calls._state_path().read_text()) == []


def test_a_stuck_calls_command_shows_as_one_short_line():
    preview = stuck_tool_calls.command_preview
    assert preview('{"command": "grep -r foo\\n  `bar`"}') == "grep -r foo 'bar'"
    assert preview({"cmd": ["git", "status"]}) == "git status"
    assert preview("not json") == "not json"
    assert len(preview({"command": "x" * 500})) == 120


async def test_only_the_server_marks_a_session_stuck(multi_user_client, db_uri):
    """A session can't mark itself stuck to skip reminders, or clear the mark."""
    project = await _project(multi_user_client, ALICE, "Stuck factory")
    store = SqlAlchemyConversationStore(db_uri)
    session_id = project["main_session_id"]
    store.set_labels(session_id, {STUCK_LABEL_KEY: "tool call: Bash `cat`, 30 min"})
    for value in ("tool call: Read `x`, 99 min", ""):
        refused = await multi_user_client.patch(
            f"/v1/sessions/{session_id}",
            json={"labels": {STUCK_LABEL_KEY: value}},
            headers=_as_user(ALICE),
        )
        assert refused.status_code == 400, refused.text
    assert store.get_conversation(session_id).labels[STUCK_LABEL_KEY].endswith("30 min")
    assert STUCK_LABEL_KEY not in store.fork_conversation(session_id).labels


async def test_a_restart_reports_the_same_stuck_call_once_and_an_unread_alert_is_taken_back(
    multi_user_app, multi_user_client, db_uri, tmp_path, monkeypatch
):
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path))
    project = await _project(multi_user_client, ALICE, "Stuck factory")
    lead = project["main_session_id"]
    store = SqlAlchemyConversationStore(db_uri)
    worker = store.create_conversation(project_id=project["id"]).id
    _call(store, worker, "Bash", {"command": "cat"})
    monkeypatch.setitem(_session_status_cache, worker, "running")

    def queued_for_lead() -> list[str]:
        return [item.id for item in store.list_pending_inputs(lead)]

    started = time.time()
    check = StuckToolCallCheck(multi_user_app)
    await check.check_once(now=started)
    await check.check_once(now=started + STUCK_AFTER_S + 60)
    # The Lead has no runner here, so its alert waits in its queue.
    [alert_id] = queued_for_lead()
    assert (
        store.get_conversation(worker)
        .labels[STUCK_ALERT_LABEL_KEY]
        .endswith(f":{lead}:{alert_id}")
    )

    # Each restart starts with no watches; the call it already reported isn't reported again.
    for restart in range(1, 4):
        restarted = StuckToolCallCheck(multi_user_app)
        later = started + restart * (STUCK_AFTER_S + 120)
        await restarted.check_once(now=later)
        await restarted.check_once(now=later + STUCK_AFTER_S + 60)
        assert queued_for_lead() == [alert_id]
        assert STUCK_LABEL_KEY in store.get_conversation(worker).labels

    # The call returns before the Lead read the alert: the alert is taken back, with no note.
    output = FunctionCallOutputData(call_id=f"call-{worker}", output="")
    store.append(
        worker, [NewConversationItem(type="function_call_output", response_id="r", data=output)]
    )
    await restarted.check_once(now=later + STUCK_AFTER_S + 120)
    assert queued_for_lead() == []
    labels = store.get_conversation(worker).labels
    assert STUCK_LABEL_KEY not in labels and STUCK_ALERT_LABEL_KEY not in labels


async def test_only_the_server_records_a_stuck_alert(multi_user_client, db_uri):
    """A session can't forge the alert record, which names a queued input to take back."""
    project = await _project(multi_user_client, ALICE, "Stuck factory")
    session_id = project["main_session_id"]
    refused = await multi_user_client.patch(
        f"/v1/sessions/{session_id}",
        json={"labels": {STUCK_ALERT_LABEL_KEY: "1:1:conv_other:item"}},
        headers=_as_user(ALICE),
    )
    assert refused.status_code == 400, refused.text
    store = SqlAlchemyConversationStore(db_uri)
    store.set_labels(session_id, {STUCK_ALERT_LABEL_KEY: "1:1::"})
    assert STUCK_ALERT_LABEL_KEY not in store.fork_conversation(session_id).labels
