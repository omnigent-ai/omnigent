"""The retention sweep archives a project's old run sessions and old Leads, never busy ones."""

from __future__ import annotations

import itertools
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest

from omnigent.entities import Conversation
from omnigent.server import session_retention
from omnigent.server.session_retention import SessionRetention
from omnigent.stores.conversation_store import (
    LEAD_PREDECESSOR_LABEL_KEY,
    SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY,
    pinned_label_key,
)

NOW = 1_800_000_000.0
OLD = int(NOW) - 2 * 24 * 3600
PROJECT = "proj_1"


def _session(session_id: str, **changes: Any) -> Conversation:
    """An idle, old session; run sessions carry the scheduler's label, as fires set it."""
    run = session_id.startswith("run")
    conv = Conversation(
        id=session_id,
        created_at=OLD,
        updated_at=OLD,
        root_conversation_id=session_id,
        project_id=PROJECT,
        live_status="idle",
        labels={SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY: "run"} if run else {},
    )
    return replace(conv, **changes)


class _Conversations:
    def __init__(self, sessions: list[Conversation]) -> None:
        self.rows = {conv.id: conv for conv in sessions}

    def get_conversation(self, session_id: str) -> Conversation | None:
        return self.rows.get(session_id)


class _Runs:
    """Each task's runs as their session IDs, newest first, served a page at a time."""

    def __init__(self, runs: dict[str, list[str]]) -> None:
        self.runs = runs
        self.running: set[str] = set()

    def list_runs(
        self, task_id: str, *, limit: int = 100, after_id: str | None = None
    ) -> tuple[list[Any], str | None]:
        rows = [
            SimpleNamespace(id=f"{task_id}:{i}", conversation_id=conv)
            for i, conv in enumerate(self.runs.get(task_id, []))
        ]
        start = 0 if after_id is None else int(after_id.split(":")[1]) + 1
        page = rows[start : start + limit]
        more = start + limit < len(rows)
        return page, (page[-1].id if more else None)

    def get_running_run_by_conversation(self, conversation_id: str) -> object | None:
        return object() if conversation_id in self.running else None

    def has_starting_run_for_conversation(self, conversation_id: str) -> bool:
        return False


class _Projects:
    def __init__(self, role_sessions: list[str]) -> None:
        self.role_sessions = role_sessions

    def list_identities(self, project_id: str, *, user_id: str | None) -> list[Any]:
        return [SimpleNamespace(active_session_id=session) for session in self.role_sessions]


class _Tickets:
    def __init__(self, links: dict[str, str], stages: dict[str, str]) -> None:
        self.links = links
        self.ticket_stages = stages

    def ticket_session_links(self, project_id: str, *, user_id: str | None) -> list[Any]:
        return [(ticket, session, 0) for session, ticket in self.links.items()]

    def ticket_stage_ages(self, project_id: str, *, user_id: str | None) -> list[Any]:
        return [(ticket, stage, 0) for ticket, stage in self.ticket_stages.items()]

    def stages(self, project_id: str, *, user_id: str | None) -> dict[str, Any]:
        return {"stages": [{"id": "open"}, {"id": "working"}, {"id": "done", "is_complete": True}]}


class _Sweep:
    """A sweep over in-memory stores that records what it archives and releases."""

    def __init__(
        self,
        sessions: list[Conversation],
        runs: dict[str, list[str]],
        *,
        main_session_id: str | None = None,
        role_sessions: list[str] | None = None,
        ticket_links: dict[str, str] | None = None,
        ticket_stages: dict[str, str] | None = None,
    ) -> None:
        self.runs = _Runs(runs)
        self.archived: list[str] = []
        self.released: list[str] = []
        self.project = SimpleNamespace(
            id=PROJECT, user_id="owner@example.com", main_session_id=main_session_id
        )
        self.retention = SessionRetention(
            _Conversations(sessions),  # type: ignore[arg-type]
            self.runs,  # type: ignore[arg-type]
            _Projects(role_sessions or []),
            _Tickets(ticket_links or {}, ticket_stages or {}),
            archive=self._archive,
            release=self._release,
        )

    async def _archive(self, session_id: str) -> None:
        self.archived.append(session_id)

    async def _release(self, session_id: str, now: float) -> bool:
        self.released.append(session_id)
        return True

    async def sweep(self, automations: dict[str, Any]) -> session_retention.SweepResult:
        return await self.retention.sweep(self.project, automations, now=NOW)


def _task(task_id: str = "task_1", session_id: str | None = None) -> Any:
    return SimpleNamespace(id=task_id, session_id=session_id)


@pytest.mark.asyncio
async def test_an_automation_keeps_its_newest_five_run_sessions() -> None:
    """Older run sessions are archived; the newest five stay and may give back their runner."""
    newest_first = [f"run_{n}" for n in range(8, 0, -1)]
    sweep = _Sweep([_session(s) for s in newest_first], {"task_1": newest_first})

    result = await sweep.sweep({"task_1": _task()})

    assert sweep.archived == ["run_3", "run_2", "run_1"]
    assert result.archived == sweep.archived
    assert sweep.released == newest_first[:5]


@pytest.mark.asyncio
async def test_a_persons_chat_that_a_task_once_continued_is_never_archived() -> None:
    """Run history also records a chat a task continued before it moved on."""
    newest_first = [*(f"run_{n}" for n in range(6, 1, -1)), "chat_ann", "run_1"]
    sweep = _Sweep([_session(s) for s in newest_first], {"task_1": newest_first})

    await sweep.sweep({"task_1": _task(session_id="conv_elsewhere")})

    assert sweep.archived == ["run_1"]


@pytest.mark.asyncio
async def test_runs_that_continue_one_session_leave_it_alone() -> None:
    """A task that continues one session would break if that session were archived."""
    sweep = _Sweep([_session("conv_task")], {"task_1": ["conv_task"] * 12})

    await sweep.sweep({"task_1": _task(session_id="conv_task")})

    assert sweep.archived == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("changes", "setup"),
    [
        pytest.param(
            {"labels": {SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY: "run", pinned_label_key("o"): "1"}},
            None,
            id="pinned",
        ),
        pytest.param({"live_status": "running"}, None, id="mid-turn"),
        pytest.param({"live_status": "waiting"}, None, id="waiting-on-approval"),
        pytest.param({"pending_elicitation_count": 1}, None, id="question-pending"),
        pytest.param({"background_work_running": True}, None, id="background-work"),
        pytest.param({"updated_at": int(NOW) - 60}, None, id="touched-recently"),
        pytest.param({"project_id": "proj_other"}, None, id="moved-to-another-project"),
        pytest.param({"archived": True}, None, id="already-archived"),
        pytest.param({}, "open-run", id="a-run-is-open-in-it"),
        pytest.param({}, "open-ticket", id="works-on-an-open-ticket"),
        pytest.param({}, "role", id="a-roles-session"),
    ],
)
async def test_a_busy_or_protected_old_session_is_kept(
    changes: dict[str, Any], setup: str | None
) -> None:
    newest_first = [f"run_{n}" for n in range(6, 0, -1)]
    sessions = [_session(s) for s in newest_first[:5]] + [_session("run_1", **changes)]
    sweep = _Sweep(
        sessions,
        {"task_1": newest_first},
        role_sessions=["run_1"] if setup == "role" else [],
        ticket_links={"run_1": "ticket_1"} if setup == "open-ticket" else {},
        ticket_stages={"ticket_1": "working"},
    )
    if setup == "open-run":
        sweep.runs.running.add("run_1")

    await sweep.sweep({"task_1": _task()})

    assert sweep.archived == []


@pytest.mark.asyncio
async def test_a_session_on_a_finished_ticket_can_be_archived() -> None:
    newest_first = [f"run_{n}" for n in range(6, 0, -1)]
    sweep = _Sweep(
        [_session(s) for s in newest_first],
        {"task_1": newest_first},
        ticket_links={"run_1": "ticket_1"},
        ticket_stages={"ticket_1": "done"},
    )

    await sweep.sweep({"task_1": _task()})

    assert sweep.archived == ["run_1"]


@pytest.mark.asyncio
async def test_a_project_keeps_its_five_newest_previous_leads() -> None:
    """Rollover links each Lead to the one it replaced; older ones are archived."""
    leads = [f"lead_{n}" for n in range(8, -1, -1)]  # lead_8 is the current Lead
    sessions = [
        _session(lead, labels={LEAD_PREDECESSOR_LABEL_KEY: previous})
        for lead, previous in itertools.pairwise(leads)
    ] + [_session("lead_0")]
    sweep = _Sweep(sessions, {}, main_session_id="lead_8")

    await sweep.sweep({})

    assert sweep.archived == ["lead_2", "lead_1", "lead_0"]


@pytest.mark.asyncio
async def test_a_sweep_archives_a_bounded_batch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(session_retention, "ARCHIVE_MAX", 2)
    newest_first = [f"run_{n}" for n in range(9, 0, -1)]
    sweep = _Sweep([_session(s) for s in newest_first], {"task_1": newest_first})

    await sweep.sweep({"task_1": _task()})

    assert sweep.archived == ["run_4", "run_3"]


@pytest.mark.asyncio
async def test_keeping_zero_turns_the_sweep_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(session_retention.KEEP_ENV, "0")
    newest_first = [f"run_{n}" for n in range(9, 0, -1)]
    sweep = _Sweep([_session(s) for s in newest_first], {"task_1": newest_first})

    await sweep.sweep({"task_1": _task()})

    assert sweep.archived == [] and sweep.released == []


def test_run_sessions_reads_every_page_up_to_the_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(session_retention, "RUN_PAGE", 2)
    monkeypatch.setattr(session_retention, "RUN_PAGES_MAX", 2)
    runs = _Runs({"task_1": ["a", "a", "b", "c", "d", "e"]})

    assert session_retention.run_sessions(runs, "task_1") == ["a", "b", "c"]  # type: ignore[arg-type]
