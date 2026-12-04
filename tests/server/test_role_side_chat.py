"""Server-side lineage check behind the role side-chat refusal."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from starlette.requests import Request

from omnigent.entities.project import PROJECT_IDENTITY_LABEL_KEY
from omnigent.errors import OmnigentError
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.server.role_side_chat import (
    refuse_role_side_chat,
    refuse_role_side_chat_message,
    role_side_chat_of,
)
from omnigent.server.slack_responder import calling_responder_lineage
from omnigent.stores.conversation_store import (
    SCHEDULED_TASK_RUN_LABEL_KEY,
    SIDE_CHAT_SOURCE_LABEL_KEY,
    SLACK_RESPONDER_LABEL_KEY,
)

PROJECT = "a" * 32
LEAD, PM, OTHER = "1" * 32, "2" * 32, "3" * 32


def _session(session_id: str, **fields: Any) -> SimpleNamespace:
    defaults = {
        "project_id": PROJECT,
        "labels": {},
        "side_chat_parent_id": None,
        "parent_conversation_id": None,
    }
    return SimpleNamespace(id=session_id, **{**defaults, **fields})


class _Conversations:
    def __init__(self, *sessions: SimpleNamespace) -> None:
        self.rows = {session.id: session for session in sessions}

    def get_conversation(self, session_id: str) -> SimpleNamespace | None:
        return self.rows.get(session_id)


class _Projects:
    project = SimpleNamespace(id=PROJECT, main_session_id=LEAD, user_id=None, lead_charter="")
    identity = SimpleNamespace(id="pm", name="PM", active_session_id=PM, instructions="")

    def get(self, project_id: str, *, user_id: str | None) -> SimpleNamespace | None:
        return self.project if project_id == PROJECT else None

    def get_identity(self, project_id: str, identity_id: str, *, user_id: str | None) -> Any:
        return self.identity if identity_id == "pm" else None


def _request(source: str) -> Request:
    header = (ORCHESTRATION_SOURCE_HEADER.lower().encode(), source.encode())
    return Request({"type": "http", "headers": [header]})


def _side_chat(session_id: str, source: str) -> SimpleNamespace:
    return _session(session_id, labels={SIDE_CHAT_SOURCE_LABEL_KEY: source})


SESSIONS = _Conversations(
    _session(LEAD),
    _session(PM, labels={PROJECT_IDENTITY_LABEL_KEY: "pm"}),
    _session(OTHER),
    _side_chat("4" * 32, LEAD),
    _side_chat("5" * 32, PM),
    _side_chat("6" * 32, OTHER),
    _session("7" * 32, parent_conversation_id="5" * 32),  # sub-agent of the PM's side chat
    _side_chat("8" * 32, "4" * 32),  # side chat of the Lead's side chat
)


@pytest.mark.parametrize(
    ("caller", "role"),
    [
        ("4" * 32, (LEAD, "Lead")),
        ("5" * 32, (PM, "PM")),
        ("7" * 32, (PM, "PM")),
        ("8" * 32, (LEAD, "Lead")),
        ("6" * 32, None),
        (LEAD, None),
        (PM, None),
    ],
)
def test_role_side_chat_follows_parents_and_side_chat_sources(
    caller: str, role: tuple[str, str] | None
) -> None:
    found = role_side_chat_of(
        _request(caller), user_id=None, conversations=SESSIONS, projects=_Projects()
    )
    assert (None if found is None else (found.role_session_id, found.role_name)) == role


def test_refusals_spare_the_role_and_lead_targets() -> None:
    stores = {"user_id": None, "conversations": SESSIONS, "projects": _Projects()}
    with pytest.raises(OmnigentError, match="side chat of the project's PM"):
        refuse_role_side_chat(_request("5" * 32), action="Creating tickets", **stores)
    refuse_role_side_chat(_request(PM), action="Creating tickets", **stores)
    refuse_role_side_chat(Request({"type": "http", "headers": []}), action="x", **stores)
    for target in (PM, LEAD):
        refuse_role_side_chat_message(_request("5" * 32), target, **stores)
    with pytest.raises(OmnigentError, match="may message only"):
        refuse_role_side_chat_message(_request("5" * 32), OTHER, **stores)


RESPONDER = "9" * 32
RESPONDER_SESSIONS = _Conversations(
    *SESSIONS.rows.values(),
    _session(RESPONDER, labels={SLACK_RESPONDER_LABEL_KEY: f"{'b' * 32}:1790000001.000100"}),
    _session("c" * 32, parent_conversation_id=RESPONDER),  # its sub-agent
    _side_chat("d" * 32, RESPONDER),  # a side chat of it
)


@pytest.mark.parametrize("caller", [RESPONDER, "c" * 32, "d" * 32])
def test_a_slack_responder_reads_and_asks_the_lead_but_writes_nothing(caller: str) -> None:
    stores = {"user_id": None, "conversations": RESPONDER_SESSIONS, "projects": _Projects()}
    found = calling_responder_lineage(_request(caller), RESPONDER_SESSIONS)
    assert found is not None
    assert (found.session_id, found.thread_ts) == (RESPONDER, "1790000001.000100")
    with pytest.raises(OmnigentError, match="refused for a Slack thread's responder"):
        refuse_role_side_chat(_request(caller), action="Creating tickets", **stores)
    refuse_role_side_chat_message(_request(caller), LEAD, **stores)
    for target in (PM, OTHER, RESPONDER):
        with pytest.raises(OmnigentError, match="may message only the project's Lead"):
            refuse_role_side_chat_message(_request(caller), target, **stores)
    # Sessions outside a responder's lineage are untouched.
    assert calling_responder_lineage(_request(OTHER), RESPONDER_SESSIONS) is None
    refuse_role_side_chat(_request(OTHER), action="Creating tickets", **stores)


RUN = "9" * 32


class _ScheduledTasks:
    """Runs and tasks keyed by ID, as the scheduled-task store returns them."""

    def __init__(self, *, status: str = "running", bound: str = "pm", recorded: str | None = RUN):
        self.run = SimpleNamespace(
            id="run-1", scheduled_task_id="task-1", status=status, conversation_id=recorded
        )
        self.task = SimpleNamespace(id="task-1", project_identity_id=bound)

    def get_run(self, run_id: str) -> SimpleNamespace | None:
        return self.run if run_id == self.run.id else None

    def get(self, task_id: str) -> SimpleNamespace | None:
        return self.task if task_id == self.task.id else None


def _run_request(source: str, scheduled_tasks: _ScheduledTasks | None) -> Request:
    header = (ORCHESTRATION_SOURCE_HEADER.lower().encode(), source.encode())
    app = SimpleNamespace(state=SimpleNamespace(scheduled_task_store=scheduled_tasks))
    return Request({"type": "http", "headers": [header], "app": app})


RUN_SIDE_CHAT = "d" * 32
RUN_SESSIONS = _Conversations(
    *SESSIONS.rows.values(),
    _session(RUN, labels={SIDE_CHAT_SOURCE_LABEL_KEY: PM, SCHEDULED_TASK_RUN_LABEL_KEY: "run-1"}),
    _session("a" * 31 + "b", parent_conversation_id=RUN),  # sub-agent of the run
    _side_chat(RUN_SIDE_CHAT, RUN),  # side chat opened from the run's chat
    _session("e" * 32, parent_conversation_id=RUN_SIDE_CHAT),  # its sub-agent
)


@pytest.mark.parametrize("caller", [RUN, "a" * 31 + "b"])
def test_a_running_run_of_the_roles_automation_holds_the_role(caller: str) -> None:
    """It files tickets, moves stages and messages anyone, like the role's main session."""
    stores = {"user_id": None, "conversations": RUN_SESSIONS, "projects": _Projects()}
    for status in ("starting", "running"):
        request = _run_request(caller, _ScheduledTasks(status=status))
        assert role_side_chat_of(request, **stores) is None
        refuse_role_side_chat(request, action="Creating tickets", **stores)
        refuse_role_side_chat_message(request, OTHER, **stores)
    # Before dispatch records the session, the run label alone ties the run to it.
    refuse_role_side_chat(
        _run_request(caller, _ScheduledTasks(status="starting", recorded=None)),
        action="Creating tickets",
        **stores,
    )


@pytest.mark.parametrize(
    "scheduled_tasks",
    [
        pytest.param(_ScheduledTasks(status="succeeded"), id="finished run"),
        pytest.param(_ScheduledTasks(status="failed"), id="failed run"),
        pytest.param(_ScheduledTasks(bound="another-role"), id="another role's automation"),
        pytest.param(_ScheduledTasks(recorded="c" * 32), id="run recorded another session"),
        pytest.param(None, id="server without a scheduler"),
    ],
)
def test_anything_else_in_a_role_side_chat_is_still_refused(
    scheduled_tasks: _ScheduledTasks | None,
) -> None:
    stores = {"user_id": None, "conversations": RUN_SESSIONS, "projects": _Projects()}
    request = _run_request(RUN, scheduled_tasks)
    with pytest.raises(OmnigentError, match="side chat of the project's PM"):
        refuse_role_side_chat(request, action="Creating tickets", **stores)
    with pytest.raises(OmnigentError, match="may message only"):
        refuse_role_side_chat_message(request, OTHER, **stores)


@pytest.mark.parametrize("caller", ["5" * 32, RUN_SIDE_CHAT, "e" * 32])
def test_a_persons_side_chat_is_refused_even_while_a_run_is_going(caller: str) -> None:
    """A side chat of the role, or one opened from the run's chat, gets nothing from the run."""
    stores = {"user_id": None, "conversations": RUN_SESSIONS, "projects": _Projects()}
    with pytest.raises(OmnigentError, match="side chat of the project's PM"):
        refuse_role_side_chat(
            _run_request(caller, _ScheduledTasks()), action="Creating tickets", **stores
        )
