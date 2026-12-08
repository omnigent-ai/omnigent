"""Escalation ladder of the project reliability loop, against in-memory fakes."""

from __future__ import annotations

import dataclasses
import json
import time
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import pytest

from omnigent.entities.project_ticket import DEFAULT_STAGE_NAMES
from omnigent.host.frames import HostDiskVolume
from omnigent.server import project_memory_review as memory_review
from omnigent.server import project_reliability as reliability
from omnigent.server.host_registry import HostRegistry

STAGES = [
    {"id": "open", "name": "Pending"},
    {"id": "in_progress", "name": "Working"},
    {"id": "done", "name": "Verified"},
]
MINUTE = 60.0


@dataclass
class FakeConv:
    id: str
    updated_at: int
    next_position: int = 5
    live_status: str | None = "idle"
    archived: bool = False
    labels: dict[str, str] = field(default_factory=dict)
    project_id: str = "p1"
    side_chat_parent_id: str | None = None
    title: str | None = None
    created_at: int = 0
    agent_id: str | None = "agent-1"


class FakeConversations:
    def __init__(self) -> None:
        self.convs: dict[str, FakeConv] = {}
        self.pending: dict[str, list[Any]] = {}
        self.items: dict[str, list[SimpleNamespace]] = {}

    def add_item(self, session_id: str, kind: str) -> None:
        """Append a session's own output, a message sent to it, or a queued input."""
        rows = self.items.setdefault(session_id, [])
        own = SimpleNamespace(type="function_call", response_id="resp", data=SimpleNamespace())
        to_it = SimpleNamespace(role="user")
        sent = SimpleNamespace(type="message", response_id="resp", data=to_it)
        queued = SimpleNamespace(type="message", response_id="pending_input", data=sent.data)
        item = {"own": own, "sent": sent, "queued": queued}[kind]
        rows.append(SimpleNamespace(**vars(item), id=f"{session_id}-{len(rows)}"))
        # Like the store, every append takes the session's next position.
        if session_id in self.convs:
            self.convs[session_id].next_position += 1

    def list_items(
        self, session_id: str, *, limit: int = 100, order: str = "asc", **_: Any
    ) -> Any:
        rows = self.items.get(session_id, [])
        rows = rows[::-1] if order == "desc" else rows
        return SimpleNamespace(data=rows[:limit])

    def get_conversation(self, session_id: str) -> FakeConv | None:
        return self.convs.get(session_id)

    def list_pending_inputs(self, session_id: str) -> list[Any]:
        return self.pending.get(session_id, [])

    def get_conversations(self, ids: list[str]) -> dict[str, FakeConv]:
        return {i: self.convs[i] for i in ids if i in self.convs}

    def list_side_chat_ids(self, parent_id: str, **_: Any) -> list[str]:
        return [c.id for c in self.convs.values() if c.side_chat_parent_id == parent_id]

    def list_side_chat_ids_by_parent(
        self, parent_ids: list[str], **_: Any
    ) -> dict[str, list[str]]:
        return {parent_id: self.list_side_chat_ids(parent_id) for parent_id in parent_ids}

    def update_conversation(self, session_id: str, *, archived: bool) -> None:
        self.convs[session_id].archived = archived

    def set_labels(self, session_id: str, labels: dict[str, str]) -> None:
        self.convs[session_id].labels.update(labels)


class FakeInputs:
    def __init__(self, conversations: FakeConversations) -> None:
        self.conversations = conversations
        self.sent: list[tuple[str, str]] = []

    async def enqueue(self, session_id: str, event: Any, **_: Any) -> None:
        self.sent.append((session_id, event.data["content"][0]["text"]))
        self.conversations.convs[session_id].next_position += 1

    async def deliver_pending(self, app: Any, session_id: str) -> bool:
        return True


class FakeTickets:
    def __init__(self, tickets: list[dict[str, Any]], links: dict[str, list[str]]) -> None:
        self.tickets, self.links = tickets, links
        self.board_stages: list[dict[str, Any]] = STAGES
        self.notes: list[tuple[str, str]] = []
        self.events_by_ticket: dict[str, list[dict[str, Any]]] = {}
        # Tickets people filed that nobody picked up, as the store finds them.
        self.untriaged_tickets: list[dict[str, Any]] = []

    def stages(self, project_id: str, **_: Any) -> dict[str, Any]:
        return {"stages": self.board_stages}

    def list(
        self,
        project_id: str,
        *,
        stage_id: str | None = None,
        after: str | None = None,
        limit: int = 50,
        updated_since: int | None = None,
        ticket_ids: Any = None,
        **_: Any,
    ) -> dict[str, Any]:
        """Like the store: oldest first, at most a page of 100, paged with *after*."""
        order = {ticket["id"]: index for index, ticket in enumerate(self.tickets)}
        rows = [
            ticket
            for ticket in self.tickets
            if (stage_id is None or ticket["stage_id"] == stage_id)
            and (updated_since is None or int(ticket.get("updated_at") or 0) >= updated_since)
            and (ticket_ids is None or ticket["id"] in ticket_ids)
            and (after is None or order[ticket["id"]] > order[after])
        ]
        page = rows[: min(limit, 100)]
        return {
            "stages": self.board_stages,
            "data": page,
            "has_more": len(rows) > len(page),
            "last_id": page[-1]["id"] if page else None,
            "total": len(rows),
        }

    def untriaged(self, project_id: str, *, before: int, **_: Any) -> list[dict[str, Any]]:
        return [t for t in self.untriaged_tickets if t["created_at"] <= before]

    def sessions(self, project_id: str, ticket_id: str, **_: Any) -> dict[str, Any]:
        return {"data": [{"session_id": sid} for sid in self.links.get(ticket_id, [])]}

    def events(self, project_id: str, ticket_id: str, **_: Any) -> dict[str, Any]:
        return {"data": self.events_by_ticket.get(ticket_id, []), "has_more": False}

    def update(self, project_id: str, ticket_id: str, body: Any, actor: Any) -> dict[str, Any]:
        ticket = next(t for t in self.tickets if t["id"] == ticket_id)
        ticket["labels"] = [label.model_dump() for label in body.labels]
        ticket["updated_at"] = int(time.time())
        self.events_by_ticket.setdefault(ticket_id, []).append(
            {
                "kind": "updated",
                "session_id": actor.session_id,
                "agent_id": actor.agent_id,
                "created_at": ticket["updated_at"],
                "payload": {"changes": {"labels": ticket["labels"]}},
            }
        )
        return dict(ticket)

    def comment(self, project_id: str, ticket_id: str, body: Any, actor: Any) -> dict[str, Any]:
        assert body.audience == "agents" or body.text.startswith("Reliability check: this ticket")
        self.events_by_ticket.setdefault(ticket_id, []).append(
            {**_comment(None, body.text, body.audience), "agent_id": actor.agent_id}
        )
        assert actor.agent_id == reliability.LOOP_AGENT_ID and actor.session_id is None
        self.notes.append((ticket_id, body.text))
        # Like the store, the returned row predates the write's updated_at stamp.
        ticket = next(t for t in self.tickets if t["id"] == ticket_id)
        before, ticket["updated_at"] = ticket["updated_at"], int(time.time())
        return {"updated_at": before}


@pytest.fixture()
def world(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> SimpleNamespace:
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path))
    # The session sweep has its own tests; these fakes don't model run history.
    monkeypatch.setenv("OMNIGENT_SESSION_RETENTION_KEEP", "0")
    conversations = FakeConversations()
    conversations.convs["lead"] = FakeConv("lead", updated_at=0)
    conversations.convs["worker"] = FakeConv("worker", updated_at=0)
    inputs = FakeInputs(conversations)
    tickets = FakeTickets(
        [{"id": "t1", "title": "Alpha", "stage_id": "in_progress", "updated_at": 1}],
        {"t1": ["worker", "lead"]},
    )
    project = SimpleNamespace(
        id="p1",
        name="Alpha project",
        user_id=None,
        main_session_id="lead",
        retired_main_session_ids=[],
        config={"reliability": {"stall_minutes": 10, "step_minutes": 5}},
    )
    identities: list[Any] = []
    projects = SimpleNamespace(
        get=lambda *a, **k: project,
        list_main_sessions=list,
        list_identities=lambda *a, **k: list(identities),
    )
    inbox = SimpleNamespace(created=[])
    inbox.create = inbox.created.append
    app = SimpleNamespace(
        state=SimpleNamespace(
            project_ticket_notifications=SimpleNamespace(
                inputs=inputs, tickets=tickets, projects=projects
            ),
            permission_store=None,
            inbox_item_store=inbox,
        )
    )
    restarts: list[str] = []

    async def restart(session_id: str, user_id: Any) -> bool:
        restarts.append(session_id)
        return True

    async def lead_ok(*_: Any) -> bool:
        return True

    def new_loop() -> reliability.ReliabilityLoop:
        fresh = reliability.ReliabilityLoop(app)
        monkeypatch.setattr(fresh, "_restart", restart)
        monkeypatch.setattr(fresh, "_check_lead", lead_ok)
        return fresh

    return SimpleNamespace(
        loop=new_loop(),
        new_loop=new_loop,
        projects=projects,
        inputs=inputs,
        tickets=tickets,
        conversations=conversations,
        restarts=restarts,
        identities=identities,
        inbox=inbox,
    )


async def test_stalled_worker_is_nudged_restarted_then_escalated(world: SimpleNamespace) -> None:
    await world.loop.check_project("p1", None, now=5 * MINUTE)
    assert world.inputs.sent == []  # below the 10-minute threshold
    await world.loop.check_project("p1", None, now=11 * MINUTE)
    assert [sid for sid, _ in world.inputs.sent] == ["worker"]
    await world.loop.check_project("p1", None, now=13 * MINUTE)
    assert len(world.inputs.sent) == 1  # step cooldown: no double nudge
    await world.loop.check_project("p1", None, now=17 * MINUTE)
    assert world.restarts == ["worker"]
    await world.loop.check_project("p1", None, now=23 * MINUTE)
    assert world.inputs.sent[-1][0] == "lead" and "Alpha" in world.inputs.sent[-1][1]
    await world.loop.check_project("p1", None, now=40 * MINUTE)
    assert sum(sid == "lead" for sid, _ in world.inputs.sent) == 1
    assert [text.split(",")[0] for _, text in world.tickets.notes] == [
        "Reliability check: step 1/3",
        "Reliability check: step 2/3",
        "Reliability check: step 3/3",
        "Reliability check: this ticket is waiting on you: nothing has moved for 39 min",
    ]


async def test_a_reply_without_ticket_progress_skips_the_restart(world: SimpleNamespace) -> None:
    await world.loop.check_project("p1", None, now=11 * MINUTE)
    world.conversations.convs["worker"].next_position += 3
    world.conversations.convs["worker"].updated_at = int(12 * MINUTE)
    await world.loop.check_project("p1", None, now=17 * MINUTE)
    assert world.restarts == [] and world.inputs.sent[-1][0] == "lead"
    assert "replied to the nudge" in world.inputs.sent[-1][1]


async def test_ticket_activity_resets_the_ladder(world: SimpleNamespace) -> None:
    await world.loop.check_project("p1", None, now=11 * MINUTE)
    world.tickets.tickets[0]["updated_at"] = 2**40
    await world.loop.check_project("p1", None, now=17 * MINUTE)
    assert world.restarts == [] and "t1" not in world.loop.state["p1"].tickets


async def test_running_or_disabled_work_is_left_alone(world: SimpleNamespace) -> None:
    world.conversations.convs["worker"].live_status = "running"
    await world.loop.check_project("p1", None, now=60 * MINUTE)
    world.conversations.convs["worker"].live_status = "idle"
    project = world.loop.app.state.project_ticket_notifications.projects.get()
    project.config = {"reliability": {"enabled": False}}
    await world.loop.check_project("p1", None, now=90 * MINUTE)
    assert world.inputs.sent == [] and world.tickets.notes == []


async def test_dead_worker_skips_the_nudge(world: SimpleNamespace) -> None:
    world.conversations.convs["worker"].live_status = "failed"
    await world.loop.check_project("p1", None, now=11 * MINUTE)
    assert world.restarts == ["worker"]


def test_settings_defaults_and_overrides() -> None:
    config = reliability.settings(
        {"reliability": {"stall_minutes": 2, "stage_minutes": {"review": 90}, "step_minutes": -1}}
    )
    assert config.threshold("in_progress") == 120 and config.threshold("review") == 5400
    assert config.step_s == 15 * 60 and config.enabled
    off = reliability.settings(
        {"reliability": {"stage_minutes": {"verified": 0, "merged": False, "review": -3}}}
    )
    assert off.unwatched_stages == {"verified", "merged"}
    assert off.threshold("review") == 30 * 60  # invalid values keep the default


async def test_an_unwatched_stage_gets_no_ladder_but_wake_ups_still_fire(world) -> None:
    # A stage that only waits on a push, like Verified, is switched off with 0 minutes.
    project = world.projects.get()
    project.config["reliability"]["stage_minutes"] = {"in_progress": 0}
    for minute in (11, 17, 23, 40):
        await world.loop.check_project("p1", None, now=minute * MINUTE)
    assert world.inputs.sent == [] and world.tickets.notes == [] and world.restarts == []
    _wait_label(world, 60 * MINUTE)
    await world.loop.check_project("p1", None, now=61 * MINUTE)
    assert [sid for sid, _ in world.inputs.sent] == ["lead"]


def _wait_label(world: SimpleNamespace, wake_at: float, note: str = "release is out") -> None:
    from datetime import UTC, datetime

    when = datetime.fromtimestamp(wake_at, UTC).isoformat()
    world.tickets.tickets[0]["labels"] = [
        {"key": "keep", "value": None},
        {"key": "waiting", "value": f"{when} {note}"},
    ]


async def test_a_waiting_ticket_is_left_alone_then_woken_once(world: SimpleNamespace) -> None:
    _wait_label(world, 60 * MINUTE)
    for minute in (11, 20, 40, 59):
        await world.loop.check_project("p1", None, now=minute * MINUTE)
    assert world.inputs.sent == [] and world.tickets.notes == [] and world.restarts == []
    await world.loop.check_project("p1", None, now=61 * MINUTE)
    await world.loop.check_project("p1", None, now=62 * MINUTE)
    # No setter is known, so the lead is woken, once, and the label is cleared.
    assert [sid for sid, _ in world.inputs.sent] == ["lead"]
    assert "release is out" in world.inputs.sent[0][1]
    assert world.tickets.tickets[0]["labels"] == [{"key": "keep", "value": None}]


async def test_a_missed_wake_up_resumes_the_ladder(world: SimpleNamespace) -> None:
    _wait_label(world, 30 * MINUTE)
    # The server was down through the wake time and the 10-minute grace.
    await world.loop.check_project("p1", None, now=45 * MINUTE)
    assert world.inputs.sent == [] and "was missed" in world.tickets.notes[-1][1]
    await world.loop.check_project("p1", None, now=46 * MINUTE)
    assert [sid for sid, _ in world.inputs.sent] == ["worker"]


# Statements of a pass over a project's finished tickets once it has read them all:
# with none waiting, and with one carrying a `waiting` label.
IDLE_STATEMENTS = 2
WAITING_STATEMENTS = 6


def _shipped_waiting(wake_at: float, note: str) -> list[dict[str, Any]]:
    from datetime import UTC, datetime

    when = datetime.fromtimestamp(wake_at, UTC).isoformat()
    return [{"key": "keep", "value": None}, {"key": "waiting", "value": f"{when} {note}"}]


def _wake_ups(world: SimpleNamespace) -> list[tuple[str, str]]:
    return [(sid, text) for sid, text in world.inputs.sent if "[Wake-up]" in text]


async def test_a_wake_up_set_on_a_finished_ticket_fires_once_and_clears_its_label(world) -> None:
    world.tickets.tickets[:] = [
        {"id": "s1", "title": "Shipped", "stage_id": "done", "updated_at": 1}
    ]
    await world.loop.check_project("p1", None, now=1 * MINUTE)
    # Set after the loop first read the finished tickets, like a check after a release.
    shipped = world.tickets.tickets[0]
    shipped["labels"] = _shipped_waiting(60 * MINUTE, "redeploy is live")
    shipped["updated_at"] = int(time.time())
    for minute in (20, 59):
        await world.loop.check_project("p1", None, now=minute * MINUTE)
    assert world.inputs.sent == [] and world.tickets.notes == []
    for minute in (61, 62, 90):
        await world.loop.check_project("p1", None, now=minute * MINUTE)
    # No setter is known, so the lead is woken, once, and only the label is removed.
    assert [(sid, "redeploy is live" in text) for sid, text in _wake_ups(world)] == [
        ("lead", True)
    ]
    assert shipped["labels"] == [{"key": "keep", "value": None}]
    assert world.restarts == [] and "was missed" not in str(world.tickets.notes)


async def test_a_finished_tickets_wake_up_missed_while_the_server_was_down_still_fires(
    world,
) -> None:
    world.tickets.tickets[:] = [
        {
            "id": "s1",
            "title": "Shipped",
            "stage_id": "done",
            "updated_at": 1,
            "labels": _shipped_waiting(30 * MINUTE, "redeploy is live"),
        }
    ]
    # The first pass after a restart, long past the wake time and its grace.
    await world.loop.check_project("p1", None, now=300 * MINUTE)
    assert [sid for sid, _ in _wake_ups(world)] == ["lead"]
    assert world.tickets.tickets[0]["labels"] == [{"key": "keep", "value": None}]
    await world.loop.check_project("p1", None, now=310 * MINUTE)
    # A finished ticket has no ladder to resume: nobody is nudged afterwards.
    assert world.inputs.sent == _wake_ups(world) and world.restarts == []


async def test_a_pass_reads_finished_tickets_once_then_only_the_changed_and_waiting_ones(
    world, db_uri
) -> None:
    from uuid import uuid4

    from sqlalchemy import event, update

    from omnigent.db.db_models import SqlProjectTicket
    from omnigent.db.utils import get_or_create_engine
    from omnigent.entities.project_ticket import CreateTicket, TicketActor, UpdateTicket
    from omnigent.server.project_ticket_pages import board_stages
    from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
    from omnigent.stores.project_ticket_store import ProjectTicketStore

    store, projects = ProjectTicketStore(db_uri), SqlAlchemyProjectStore(db_uri)
    world.loop.app.state.project_ticket_notifications.tickets = store
    engine, actor = get_or_create_engine(db_uri), TicketActor("alice")
    config = reliability.settings({})

    def age(project: Any) -> None:
        """Every ticket of *project* finished a week ago and untouched since."""
        with engine.begin() as connection:
            connection.execute(
                update(SqlProjectTicket)
                .where(SqlProjectTicket.project_id == project.id)
                .values(stage_id="done", updated_at=int(time.time()) - 7 * 86400)
            )

    def board(finished: int) -> Any:
        project = projects.create(uuid4().hex, f"Board {finished}", "alice")
        for index in range(finished):
            store.create(project.id, CreateTicket(title=f"Shipped {index}"), actor)
        age(project)
        return project

    async def statements(project: Any, state: Any) -> int:
        stages = await board_stages(store, project)
        counted: list[str] = []

        def count(_connection: Any, _cursor: Any, statement: str, *_: Any) -> None:
            # SQLite's per-connection pragmas aren't the pass's own reads.
            if not statement.lstrip().upper().startswith("PRAGMA"):
                counted.append(statement)

        event.listen(engine, "before_cursor_execute", count)
        try:
            await world.loop._check_finished_waits(project, state, config, stages, time.time())
        finally:
            event.remove(engine, "before_cursor_execute", count)
        return len(counted)

    passes = {}
    for finished in (3, 150):
        project, state = board(finished), reliability.ProjectState()
        passes[finished] = [await statements(project, state) for _ in range(3)]
    # Only the first pass reads every finished ticket; later ones cost the same however many.
    assert passes[150][0] > passes[3][0]
    assert passes[3][1:] == passes[150][1:] == [IDLE_STATEMENTS] * 2

    # A `waiting` label set on one of them is found, then re-read by itself each pass.
    shipped = store.list(project.id, user_id="alice", stage_id="done", limit=1)["data"][0]
    wake = _shipped_waiting(time.time() + 86400, "redeploy is live")
    store.update(project.id, shipped["id"], UpdateTicket(labels=wake), actor)
    await statements(project, state)
    assert state.finished_waits == {shipped["id"]}
    age(project)
    assert [await statements(project, state) for _ in range(2)] == [WAITING_STATEMENTS] * 2
    assert state.finished_waits == {shipped["id"]}


async def test_the_newest_tickets_on_a_large_board_are_still_woken_and_nudged(world) -> None:
    from datetime import UTC, datetime

    # More finished tickets than one page of the board, all older than the open work.
    shipped = [
        {"id": f"s{number}", "title": f"Shipped {number}", "stage_id": "done", "updated_at": 1}
        for number in range(120)
    ]
    wake_at = datetime.fromtimestamp(10 * MINUTE, UTC).isoformat()
    newest = {
        "id": "t2",
        "title": "Beta",
        "stage_id": "in_progress",
        "updated_at": 1,
        "labels": [{"key": "waiting", "value": f"{wake_at} release is out"}],
    }
    world.tickets.tickets[:] = [*shipped, world.tickets.tickets[0], newest]
    await world.loop.check_project("p1", None, now=11 * MINUTE)
    # The stalled ticket's worker is nudged, and the newest ticket's wait wakes the lead.
    assert sorted(sid for sid, _ in world.inputs.sent) == ["lead", "worker"]
    assert any("release is out" in text for sid, text in world.inputs.sent if sid == "lead")
    assert newest["labels"] == []


async def test_a_change_to_a_finished_ticket_prompts_one_periodic_review(world) -> None:
    world.tickets.tickets[:] = [
        {"id": "s1", "title": "Shipped", "stage_id": "done", "updated_at": 1}
    ]
    hour = 60 * MINUTE
    for hours in (0, 5, 10):
        await world.loop.check_project("p1", None, now=hours * hour)
    reviews = [sid for sid, text in world.inputs.sent if "Periodic review" in text]
    assert reviews == ["lead"]  # nothing changed after the first review
    world.tickets.tickets[0]["updated_at"] = int(time.time()) + 60
    await world.loop.check_project("p1", None, now=15 * hour)
    assert [sid for sid, text in world.inputs.sent if "Periodic review" in text] == ["lead"] * 2


async def test_an_overlong_wait_asks_the_lead_once(world: SimpleNamespace) -> None:
    _wait_label(world, 200 * 3600)
    state = world.loop.state.setdefault("p1", reliability.ProjectState(started_at=0))
    await world.loop.check_project("p1", None, now=MINUTE)
    state.waits["t1"].set_at = 0
    for hours in (73, 74):
        await world.loop.check_project("p1", None, now=hours * 3600)
    confirms = [sid for sid, text in world.inputs.sent if "confirm the wait" in text]
    assert confirms == ["lead"]
    assert all(sid == "lead" for sid, _ in world.inputs.sent)  # the worker is never pinged


@pytest.mark.parametrize(
    "labels",
    [
        [{"key": "needs-human", "value": None}],
        [{"key": "approved", "value": "a" * 40}, {"key": "risk", "value": "migration"}],
    ],
)
async def test_a_ticket_waiting_on_the_owner_is_left_alone(world, labels) -> None:
    world.tickets.tickets[0]["labels"] = labels
    for minute in (11, 20, 40, 90):
        await world.loop.check_project("p1", None, now=minute * MINUTE)
    assert world.inputs.sent == [] and world.tickets.notes == [] and world.restarts == []
    # Once the owner answers, the stall checks resume from the ticket's update.
    world.tickets.tickets[0]["labels"] = []
    world.tickets.tickets[0]["updated_at"] = int(100 * MINUTE)
    await world.loop.check_project("p1", None, now=105 * MINUTE)
    assert world.inputs.sent == []
    await world.loop.check_project("p1", None, now=111 * MINUTE)
    assert [sid for sid, _ in world.inputs.sent] == ["worker"]


async def test_a_long_owner_wait_reminds_the_lead_once(world) -> None:
    world.tickets.tickets[0]["labels"] = [{"key": "needs-human", "value": None}]
    for hours in (0, 23, 25, 30, 50):
        await world.loop.check_project("p1", None, now=hours * 3600 + MINUTE)
    owner = [text for sid, text in world.inputs.sent if "waiting on the owner" in text]
    assert len(owner) == 1 and world.tickets.notes == []


def _comment(session_id: str | None, text: str, audience: str = "human") -> dict[str, Any]:
    return {
        "kind": "comment",
        "session_id": session_id,
        "agent_id": None,
        "created_at": 0,
        "payload": {"text": text, "audience": audience},
    }


@pytest.mark.parametrize(
    ("events", "expected"),
    [
        ([_comment("worker", "Should I push the branch?")], "ask"),
        ([_comment("worker", "Decision needed: A or B")], "ask"),
        ([_comment("worker", "Plan ready: https://example.com/doc?id=1")], "maybe"),
        ([_comment("worker", "Should I push?", audience="agents")], None),
        ([_comment("lead", "Should I push?")], None),
        ([_comment("worker", "Should I push?"), _comment(None, "Yes")], None),
        (
            [
                _comment("worker", "Should I push?"),
                {
                    "kind": "updated",
                    "session_id": "worker",
                    "payload": {"changes": {"labels": []}},
                },
            ],
            None,
        ),
        (
            [
                _comment("worker", "Should I push?"),
                {
                    **_comment(None, "Reliability check: step 1/3"),
                    "agent_id": reliability.LOOP_AGENT_ID,
                },
            ],
            "ask",
        ),
        ([_comment("worker", "Should I use X?"), _comment("worker", "Using X", "agents")], None),
        ([_comment("worker", "Should I use X?"), _comment("lead", "Owner says use X")], None),
    ],
)
def test_implied_owner_wait(events, expected) -> None:
    found = reliability.implied_owner_wait(events, {"lead"})
    assert (found[0] if found else None) == expected


async def test_an_unlabeled_question_is_parked_without_nudging(world) -> None:
    world.tickets.events_by_ticket["t1"] = [_comment("worker", "May I open the PR?")]
    for minute in (11, 17, 23, 40, 90):
        await world.loop.check_project("p1", None, now=minute * MINUTE)
    assert world.inputs.sent == [] and world.restarts == []
    assert [label["key"] for label in world.tickets.tickets[0]["labels"]] == ["needs-human"]
    assert len(world.tickets.notes) == 1 and "question to you" in world.tickets.notes[0][1]


async def test_an_open_update_to_the_owner_is_nudged_once_then_parked(world) -> None:
    world.tickets.events_by_ticket["t1"] = [_comment("worker", "Plan ready for review.")]
    await world.loop.check_project("p1", None, now=11 * MINUTE)
    assert len(world.inputs.sent) == 1 and "needs-human" in world.inputs.sent[0][1]
    for minute in (17, 23, 40):
        await world.loop.check_project("p1", None, now=minute * MINUTE)
    assert len(world.inputs.sent) == 1 and world.restarts == []
    assert world.tickets.tickets[0]["labels"] == [{"key": "needs-human", "value": None}]


async def test_a_stuck_ticket_is_parked_once_after_one_cycle(world) -> None:
    world.tickets.tickets[0]["labels"] = [{"key": "keep", "value": None}]
    for minute in (11, 17, 23, 29, 35, 60, 120):
        await world.loop.check_project("p1", None, now=minute * MINUTE)
    assert sum(sid == "lead" for sid, _ in world.inputs.sent) == 1
    assert [label["key"] for label in world.tickets.tickets[0]["labels"]] == [
        "keep",
        "needs-human",
    ]
    parked = [text for _, text in world.tickets.notes if "waiting on you" in text]
    assert len(parked) == 1 and len(world.tickets.notes) == 4


async def test_a_later_agent_note_clears_an_earlier_question(world) -> None:
    world.tickets.events_by_ticket["t1"] = [
        _comment("worker", "Should I use X?"),
        _comment("worker", "Using X", audience="agents"),
    ]
    await world.loop.check_project("p1", None, now=11 * MINUTE)
    assert [sid for sid, _ in world.inputs.sent] == ["worker"]
    assert "needs-human" not in str(world.tickets.tickets[0].get("labels"))


async def test_a_restart_mid_cycle_resumes_the_ladder(world) -> None:
    await world.loop.check_project("p1", None, now=11 * MINUTE)
    assert [sid for sid, _ in world.inputs.sent] == ["worker"]
    restarted = world.new_loop()  # a new server process reads the saved ladders
    await restarted.check_project("p1", None, now=13 * MINUTE)
    await restarted.check_project("p1", None, now=17 * MINUTE)
    nudges = [text for _, text in world.inputs.sent if "has had no activity" in text]
    assert len(nudges) == 1  # no second nudge
    assert world.restarts == ["worker"]
    assert [text.split(",")[0] for _, text in world.tickets.notes] == [
        "Reliability check: step 1/3",
        "Reliability check: step 2/3",
    ]


async def test_saved_ladders_are_dropped_with_activity_or_the_project(world) -> None:
    await world.loop.check_project("p1", None, now=11 * MINUTE)
    world.tickets.tickets[0]["updated_at"] = 2**40
    await world.loop.check_project("p1", None, now=12 * MINUTE)
    assert "t1" not in world.new_loop().state.get("p1", reliability.ProjectState()).tickets
    world.tickets.tickets[0]["updated_at"] = 1
    await world.loop.check_project("p1", None, now=30 * MINUTE)
    assert "t1" in world.new_loop().state["p1"].tickets
    await world.loop.check_all(now=31 * MINUTE)  # the project no longer has a lead or was deleted
    assert world.new_loop().state == {}


def test_an_unreadable_ladder_file_is_ignored(world) -> None:
    path = reliability._state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('{"p1": {"tickets": {"t1": {"step": "x"}}}}')
    assert world.new_loop().state == {}


async def _park_on_silence(world: SimpleNamespace) -> None:
    world.conversations.convs["worker"].live_status = "failed"  # e.g. stuck on 502s
    for minute in (11, 17, 23, 29, 35):
        await world.loop.check_project("p1", None, now=minute * MINUTE)
    assert world.tickets.tickets[0]["labels"] == [{"key": "needs-human", "value": None}]


def _keys(world: SimpleNamespace) -> list[str]:
    return [label["key"] for label in world.tickets.tickets[0]["labels"]]


async def test_a_park_clears_when_its_worker_comes_back(world) -> None:
    await _park_on_silence(world)
    await world.loop.check_project("p1", None, now=40 * MINUTE)
    assert _keys(world) == ["needs-human"]  # still dead: nothing moved
    worker = world.conversations.convs["worker"]
    worker.live_status, worker.updated_at = "running", int(time.time()) + 5
    await world.loop.check_project("p1", None, now=45 * MINUTE)
    assert _keys(world) == []
    assert "moving again" in world.tickets.notes[-1][1]


async def test_a_park_clears_when_a_session_moves_the_ticket(world) -> None:
    await _park_on_silence(world)
    world.tickets.events_by_ticket["t1"].append(
        _comment("worker", "Recovered, tests pass", "agents")
    )
    world.tickets.tickets[0]["updated_at"] += 1
    await world.loop.check_project("p1", None, now=45 * MINUTE)
    assert _keys(world) == []


@pytest.mark.parametrize(
    "later",
    [
        _comment("worker", "Should I drop the migration?"),  # a fresh question to the owner
        {  # the worker kept needs-human in its own label edit: the ask is now theirs
            "kind": "updated",
            "session_id": "worker",
            "agent_id": None,
            "payload": {"changes": {"labels": [{"key": "needs-human", "value": None}]}},
        },
    ],
)
async def test_a_park_an_agent_took_over_stays(world, later) -> None:
    await _park_on_silence(world)
    world.tickets.events_by_ticket["t1"].append(later)
    world.tickets.tickets[0]["updated_at"] += 1
    world.conversations.convs["worker"].live_status = "idle"
    world.conversations.convs["worker"].updated_at = int(time.time()) + 5
    await world.loop.check_project("p1", None, now=45 * MINUTE)
    assert _keys(world) == ["needs-human"]


async def test_a_lead_restating_the_park_keeps_it(world) -> None:
    await _park_on_silence(world)
    world.tickets.events_by_ticket["t1"].append(_comment("lead", "Still waiting on the owner"))
    world.tickets.tickets[0]["updated_at"] += 1
    await world.loop.check_project("p1", None, now=45 * MINUTE)
    assert _keys(world) == ["needs-human"]


async def test_an_agent_raised_ask_is_never_cleared(world) -> None:
    world.tickets.tickets[0]["labels"] = [{"key": "needs-human", "value": None}]
    world.tickets.events_by_ticket["t1"] = [
        {
            "kind": "updated",
            "session_id": "worker",
            "agent_id": None,
            "payload": {"changes": {"labels": [{"key": "needs-human", "value": None}]}},
        },
        _comment("worker", "Blocked on 502s, retrying", "agents"),
    ]
    world.conversations.convs["worker"].live_status = "running"
    await world.loop.check_project("p1", None, now=45 * MINUTE)
    assert _keys(world) == ["needs-human"] and world.tickets.notes == []


async def test_a_park_on_a_question_ignores_mere_worker_activity(world) -> None:
    world.tickets.events_by_ticket["t1"] = [_comment("worker", "May I open the PR?")]
    await world.loop.check_project("p1", None, now=11 * MINUTE)
    assert _keys(world) == ["needs-human"]
    world.conversations.convs["worker"].live_status = "running"
    await world.loop.check_project("p1", None, now=20 * MINUTE)
    assert _keys(world) == ["needs-human"]


# A board like this project's: Verified comes after Review, before Merged.
SHIP_STAGES = [
    {"id": "open", "name": "Pending"},
    {"id": "in_progress", "name": "Working"},
    {"id": "code_review", "name": "Review"},
    {"id": "verified", "name": "Verified"},
    {"id": "merged", "name": "Merged"},
]
# The shipped default board, where the stage before Done is Review itself.
DEFAULT_STAGES = [{"id": stage_id, "name": name} for stage_id, name in DEFAULT_STAGE_NAMES.items()]


async def test_work_waiting_to_ship_is_not_chased_but_the_lead_is_reminded_once(world) -> None:
    world.tickets.board_stages = SHIP_STAGES
    world.tickets.tickets[0]["stage_id"] = "verified"

    def ship_reminders():
        return [text for sid, text in world.inputs.sent if "waiting to ship" in text]

    # No nudge, restart or park for the worker of finished work, however long it sits.
    for minute in (11, 17, 23, 40, 23 * 60):
        await world.loop.check_project("p1", None, now=minute * MINUTE)
    assert [sid for sid, _ in world.inputs.sent if sid != "lead"] == []
    assert world.tickets.notes == [] and world.restarts == [] and ship_reminders() == []
    assert world.tickets.tickets[0].get("labels") is None
    # After a day the Lead hears about it once, and not again until the ticket moves.
    await world.loop.check_project("p1", None, now=24 * 60 * MINUTE + 60)
    await world.loop.check_project("p1", None, now=30 * 60 * MINUTE)
    assert len(ship_reminders()) == 1 and "Alpha" in ship_reminders()[0]
    world.tickets.tickets[0]["updated_at"] = int(31 * 60 * MINUTE)
    await world.loop.check_project("p1", None, now=40 * 60 * MINUTE)
    assert len(ship_reminders()) == 1
    await world.loop.check_project("p1", None, now=56 * 60 * MINUTE)
    assert len(ship_reminders()) == 2
    assert [sid for sid, _ in world.inputs.sent if sid != "lead"] == []


@pytest.mark.parametrize("stage_id", ["in_progress", "code_review"])
async def test_the_other_working_stages_on_a_longer_board_are_still_chased(
    world, stage_id
) -> None:
    world.tickets.board_stages = SHIP_STAGES
    world.tickets.tickets[0]["stage_id"] = stage_id
    await world.loop.check_project("p1", None, now=11 * MINUTE)
    assert [sid for sid, _ in world.inputs.sent] == ["worker"]


async def test_review_on_the_default_board_is_still_chased(world) -> None:
    assert [stage["id"] for stage in DEFAULT_STAGES][-2] == "review"
    world.tickets.board_stages = DEFAULT_STAGES
    world.tickets.tickets[0]["stage_id"] = "review"
    await world.loop.check_project("p1", None, now=11 * MINUTE)
    assert [sid for sid, _ in world.inputs.sent] == ["worker"]


async def test_a_worker_stuck_mid_turn_is_reported_to_the_lead_once(world) -> None:
    worker = world.conversations.convs["worker"]
    worker.live_status = "running"
    for minute in (0, 5, 9):
        await world.loop.check_project("p1", None, now=minute * MINUTE)
    assert world.inputs.sent == []  # below the 10-minute threshold
    for minute in (11, 15, 30):
        await world.loop.check_project("p1", None, now=minute * MINUTE)
    reports = [(sid, text) for sid, text in world.inputs.sent if "mid-turn" in text]
    assert [sid for sid, _ in reports] == ["lead"] and "Alpha" in reports[0][1]
    assert len(world.tickets.notes) == 1 and "no new output" in world.tickets.notes[0][1]
    assert world.restarts == []  # the worker is never interrupted


async def test_a_running_worker_with_new_output_is_left_alone(world) -> None:
    worker = world.conversations.convs["worker"]
    worker.live_status = "running"
    for minute in range(0, 40, 4):
        world.conversations.add_item("worker", "own")  # a tool call landed
        await world.loop.check_project("p1", None, now=minute * MINUTE)
    assert world.inputs.sent == [] and world.tickets.notes == []


async def test_messages_sent_to_a_stuck_worker_are_not_its_output(world) -> None:
    world.conversations.convs["worker"].live_status = "running"
    world.conversations.add_item("worker", "own")
    for minute in range(0, 16, 2):
        world.conversations.add_item("worker", "sent" if minute % 4 else "queued")
        await world.loop.check_project("p1", None, now=minute * MINUTE)
    assert [sid for sid, text in world.inputs.sent if "mid-turn" in text] == ["lead"]


def _stall_alerts(world: SimpleNamespace) -> tuple[list[str], list[str]]:
    """The owner's Inbox titles, and the stall messages the lead got."""
    owner = [item.title for item in world.inbox.created]
    lead = [text for sid, text in world.inputs.sent if sid == "lead" and "mid-turn" in text]
    return owner, lead


async def _messages_keep_arriving(world: SimpleNamespace, session_id: str, until: int) -> None:
    """Passes every 2 minutes while people and the board keep writing to *session_id*."""
    for minute in range(0, until, 2):
        world.conversations.add_item(session_id, "queued" if minute % 4 else "sent")
        world.conversations.convs[session_id].updated_at = int(minute * MINUTE)
        await world.loop.check_project("p1", None, now=minute * MINUTE)


async def test_a_lead_stuck_mid_turn_while_messages_arrive_alerts_the_owner_once(world) -> None:
    world.conversations.convs["lead"].live_status = "running"
    world.conversations.add_item("lead", "own")
    await _messages_keep_arriving(world, "lead", until=10)
    assert _stall_alerts(world) == ([], [])  # under the 10-minute threshold
    await _messages_keep_arriving(world, "lead", until=40)
    # The Lead can't nudge itself: only the owner hears, once.
    assert _stall_alerts(world) == (["The Lead in Alpha project may be stuck"], [])
    assert world.inbox.created[0].source_session_id == "lead"


async def test_a_role_stuck_mid_turn_alerts_the_owner_and_the_lead_once(world) -> None:
    reviewer = FakeConv("reviewer", updated_at=0, live_status="running")
    world.conversations.convs["reviewer"] = reviewer
    role = SimpleNamespace(id="r1", name="Reviewer", active_session_id="reviewer")
    world.identities.append(role)
    world.conversations.add_item("reviewer", "own")
    await _messages_keep_arriving(world, "reviewer", until=40)
    owner, lead = _stall_alerts(world)
    assert owner == ["The Reviewer role in Alpha project may be stuck"]
    assert len(lead) == 1 and "Reviewer's session `reviewer`" in lead[0]


async def test_an_idle_lead_or_one_with_output_of_its_own_is_left_alone(world) -> None:
    # Idle with messages piling up: no open turn, so nothing is stuck mid-turn.
    await _messages_keep_arriving(world, "lead", until=40)
    world.conversations.convs["lead"].live_status = "running"
    for minute in range(40, 80, 4):
        world.conversations.add_item("lead", "sent")
        world.conversations.add_item("lead", "own")
        await world.loop.check_project("p1", None, now=minute * MINUTE)
    assert _stall_alerts(world) == ([], [])


GIB = 1024**3


def _host_reports(world: SimpleNamespace, *, owner: str = "local") -> Any:
    """Make the owner's host `dev-box` report its `/home` free space, then run a pass."""
    registry = HostRegistry()
    world.loop.app.state.host_registry = registry
    host = SimpleNamespace(workspace_id=0, host_id="a" * 32, owner=owner, hello=SimpleNamespace())
    host.hello.name = "dev-box"

    async def report(free_gib: float, minute: int, *, reported_minute: int | None = None) -> None:
        volume = HostDiskVolume(
            path="/home", free_bytes=int(free_gib * GIB), total_bytes=1000 * GIB
        )
        at = minute if reported_minute is None else reported_minute
        registry.record_disk_status(host, [volume], now=at * MINUTE)
        await world.loop.check_project("p1", None, now=minute * MINUTE)

    return report


def _disk_alerts(world: SimpleNamespace) -> tuple[list[str], list[str]]:
    """The owner's Inbox titles, and the low-disk messages the lead got."""
    owner = [item.title for item in world.inbox.created]
    lead = [text for sid, text in world.inputs.sent if sid == "lead" and "host dev-box" in text]
    return owner, lead


async def test_a_host_low_on_disk_warns_the_owner_and_the_lead_once_per_level(world) -> None:
    report = _host_reports(world)
    await report(150, 0)
    assert _disk_alerts(world) == ([], [])
    for minute in range(5, 30, 5):
        await report(90, minute)  # under the 100 GiB line of a 1000 GiB disk
    owner, lead = _disk_alerts(world)
    assert owner == ["Disk space is low on host dev-box"] and len(lead) == 1
    assert "`/home` on host dev-box has only 90 GB free of 1000 GB (9%)" in lead[0]
    # A redeploy remembers it was told.
    world.loop = world.new_loop()
    await report(90, 30)
    await report(15, 35)  # under 20 GiB: critical, so warned once more
    owner, lead = _disk_alerts(world)
    assert owner[1:] == ["Disk almost full on host dev-box"] and len(lead) == 2
    await report(110, 40)  # back over the low line, but not clear of it
    await report(90, 45)
    assert [len(alerts) for alerts in _disk_alerts(world)] == [2, 2]
    await report(130, 50)  # clear, so the next drop is a new warning
    await report(90, 55)
    assert [len(alerts) for alerts in _disk_alerts(world)] == [3, 3]
    assert len({item.dedupe_key for item in world.inbox.created}) == 3


async def test_a_stale_report_or_another_users_host_warns_no_one(world) -> None:
    report = _host_reports(world)
    await report(5, 60, reported_minute=30)  # the host went away half an hour ago
    report = _host_reports(world, owner="someone-else")
    await report(5, 60)
    assert _disk_alerts(world) == ([], [])


def test_memory_review_is_off_unless_the_project_turns_it_on() -> None:
    assert not memory_review.review_settings({}).enabled
    assert not memory_review.review_settings({"memory_review": {"enabled": "yes"}}).enabled
    on = memory_review.review_settings({"memory_review": {"enabled": True, "hours": 0.1}})
    assert on.enabled and on.interval_s == 24 * 3600 and on.idle_s == 15 * MINUTE


def _review_world(world) -> tuple[Any, Any, list[Any]]:
    """A project with memory and daily reviews on, and one role, PM, whose items are listed."""
    project = world.projects.get()
    project.config = {
        "reliability": {"enabled": False},
        "memory_review": {"enabled": True, "hours": 24, "idle_minutes": 15},
    }
    world.loop.app.state.memory_store = object()
    world.projects.list_identities = lambda *a, **k: [
        SimpleNamespace(id="pm", name="PM", active_session_id="pm-session")
    ]
    pm = world.conversations.convs["pm-session"] = FakeConv("pm-session", updated_at=1000)
    items: list[Any] = []
    world.conversations.list_items = lambda *a, **k: SimpleNamespace(data=items[::-1][:20])
    return project, pm, items


def _turn(pm: Any, items: list[Any], at: float, *messages: tuple[str, str]) -> None:
    """New messages in the role's session: (role, text) pairs."""
    for role, text in messages:
        content = [{"type": "input_text", "text": text}]
        items.append(
            SimpleNamespace(created_at=int(at), data=SimpleNamespace(role=role, content=content))
        )
    pm.next_position += len(messages)
    pm.updated_at = int(at)


PERSON = ("user", "Can you plan the launch?")
REPLY = ("assistant", "Planned.")
REVIEW = ("user", "[System: Memory review]\nLook back over your work.")
NUDGE = ("user", "[System: Reliability check]\nThe ticket has had no activity.")
WAKE = ("user", "[System: sub-agent claude/helper finished (completed) — 1 result waiting]")


async def test_a_role_reviews_its_memory_once_after_finished_work(world) -> None:
    project, pm, items = _review_world(world)
    hour = 60 * MINUTE

    def reviews() -> list[str]:
        return [text for sid, text in world.inputs.sent if sid == "pm-session"]

    # Turning reviews on reviews nothing done before: an idle role is left alone.
    await world.loop.check_project("p1", None, now=1000 + 16 * MINUTE)
    await world.loop.check_project("p1", None, now=1000 + 25 * hour)
    assert reviews() == []
    # New work, once it has sat idle, gets a review.
    _turn(pm, items, 1000 + 25 * hour, PERSON, REPLY)
    await world.loop.check_project("p1", None, now=1000 + 25 * hour + 10 * MINUTE)
    assert reviews() == []
    review_at = 1000 + 25 * hour + 16 * MINUTE
    await world.loop.check_project("p1", None, now=review_at)
    assert len(reviews()) == 1 and reviews()[0].startswith("[System: Memory review]\n")
    # The review's own turn isn't new work, even after a restart; a rename isn't either.
    _turn(pm, items, review_at, REVIEW, REPLY)
    await world.loop.check_project("p1", None, now=review_at + MINUTE)
    restarted = world.new_loop()
    pm.updated_at = int(review_at + 2 * hour)  # renamed
    await restarted.check_project("p1", None, now=review_at + 26 * hour)
    assert len(reviews()) == 1
    # New work after the interval gets the next review.
    _turn(pm, items, review_at + 27 * hour, PERSON, REPLY)
    second_at = review_at + 27 * hour + 16 * MINUTE
    await restarted.check_project("p1", None, now=second_at)
    assert len(reviews()) == 2 and "since your last memory review" in reviews()[1]
    # A person writing during the review isn't absorbed: the next review covers it.
    _turn(pm, items, second_at, REVIEW, PERSON, REPLY)
    await restarted.check_project("p1", None, now=second_at + MINUTE)
    await restarted.check_project("p1", None, now=second_at + 25 * hour)
    assert len(reviews()) == 3
    # Turning it off forgets the schedule.
    project.config["memory_review"] = {"enabled": False}
    await restarted.check_project("p1", None, now=second_at + 26 * hour)
    assert restarted.state["p1"].memory_reviews == {}


async def test_the_servers_own_notes_are_not_new_work_for_a_review(world) -> None:
    _, pm, items = _review_world(world)
    hour = 60 * MINUTE
    await world.loop.check_project("p1", None, now=1000.0)  # the baseline

    def reviews() -> int:
        return sum(1 for sid, _ in world.inputs.sent if sid == "pm-session")

    # Only reliability nudges and the role's replies to them: nothing to remember.
    _turn(pm, items, 1000 + hour, NUDGE, REPLY)
    _turn(pm, items, 1000 + 2 * hour, NUDGE, REPLY)
    await world.loop.check_project("p1", None, now=1000 + 30 * hour)
    assert reviews() == 0
    # A sub-agent's result is the role's own work going on, so it counts.
    _turn(pm, items, 1000 + 31 * hour, WAKE, REPLY)
    await world.loop.check_project("p1", None, now=1000 + 31 * hour + 16 * MINUTE)
    assert reviews() == 1


async def test_a_review_saved_before_positions_gets_a_baseline_not_a_review(
    world, tmp_path
) -> None:
    import json

    _, pm, items = _review_world(world)
    _turn(pm, items, 900, PERSON, REPLY)
    # A review an older server saved, with no position: its role has done nothing since.
    saved = {
        "p1": {
            "tickets": {},
            "escalated": [],
            "memory_reviews": {"pm": {"at": 500.0, "activity_at": 900}},
        }
    }
    reliability._state_path().parent.mkdir(parents=True, exist_ok=True)
    reliability._state_path().write_text(json.dumps(saved))
    loop = world.new_loop()
    assert loop.state["p1"].memory_reviews["pm"].position == memory_review.NEEDS_BASELINE

    await loop.check_project("p1", None, now=1000 + 30 * 60 * MINUTE)

    assert world.inputs.sent == []
    assert loop.state["p1"].memory_reviews["pm"].position == pm.next_position


async def test_the_lead_hears_once_when_a_project_automation_starts_failing(world) -> None:
    project = world.projects.get()
    world.tickets.tickets.clear()
    task = SimpleNamespace(id="task1", name="Weekly refresh", project_id="p1")
    other = SimpleNamespace(id="task2", name="Elsewhere", project_id="p2")
    latest = {"task1": ("failed", "host_offline"), "task2": ("failed", "host_offline")}
    world.loop.app.state.scheduled_task_store = SimpleNamespace(
        # Listed for every owner: a task filed by a member, or owned by the local user as
        # None while the project says "local", still counts.
        list=lambda **owner_filter: [] if owner_filter else [task, other],
        list_latest_run_status_for_tasks=lambda ids: {i: latest[i][0] for i in ids},
        list_latest_run_error_codes_for_tasks=lambda ids: {
            i: latest[i][1] for i in ids if latest[i][1]
        },
    )

    def notices() -> list[str]:
        return [text for sid, text in world.inputs.sent if "automation" in text]

    await world.loop.check_project(project.id, None, now=MINUTE)
    assert len(notices()) == 1 and world.inputs.sent[-1][0] == "lead"
    assert (
        '"Weekly refresh"' in notices()[0]
        and "its host was offline when it was due" in notices()[0]
    )
    assert "omni host enable" in notices()[0] and "Elsewhere" not in notices()[0]
    # Still failing, even after a restart: no second notice for the same streak.
    await world.new_loop().check_project(project.id, None, now=2 * MINUTE)
    assert len(notices()) == 1
    # A good run ends the streak; the next failure is news again.
    latest["task1"] = ("succeeded", None)
    await world.loop.check_project(project.id, None, now=3 * MINUTE)
    latest["task1"] = ("failed", None)
    await world.loop.check_project(project.id, None, now=4 * MINUTE)
    assert len(notices()) == 2 and "it failed" in notices()[1]


async def test_a_restart_only_reports_failures_no_earlier_server_saw(world) -> None:
    from omnigent.server.scheduled.fire import HOST_WAIT_NOTE

    project = world.projects.get()
    world.tickets.tickets.clear()
    start = 1_800_000_000.0
    offline = "connected host 'host_1' is not online on this server"
    names = {"old": "Nightly", "waited": "Hourly", "brief": "Weekly"}
    runs = {
        # Failed a day before this server started; the record of reporting it was lost.
        "old": SimpleNamespace(finished_at=int(start - 86_400), error=offline),
        # Failed after the restart, having waited for its host.
        "waited": SimpleNamespace(finished_at=int(start + 30), error=offline + HOST_WAIT_NOTE),
        # Failed after the restart without waiting, such as a host that dropped mid-start.
        "brief": SimpleNamespace(finished_at=int(start + 40), error=offline),
    }
    for run in runs.values():
        run.fired_at = run.scheduled_at = run.finished_at
    tasks = [SimpleNamespace(id=task_id, name=names[task_id], project_id="p1") for task_id in runs]
    world.loop.app.state.scheduled_task_store = SimpleNamespace(
        list=lambda **owner_filter: [] if owner_filter else tasks,
        list_latest_run_status_for_tasks=lambda ids: dict.fromkeys(ids, "failed"),
        list_latest_run_error_codes_for_tasks=lambda ids: dict.fromkeys(ids, "host_offline"),
        list_runs=lambda task_id, limit: ([runs[task_id]], None),
    )

    def notices() -> list[str]:
        return [text for sid, text in world.inputs.sent if "automation" in text]

    await world.loop.check_project(project.id, None, now=start + 60)
    [notice] = notices()
    assert '"Nightly"' not in notice
    lines = {line.split('"')[1]: line for line in notice.splitlines() if line.startswith("- ")}
    assert set(lines) == {"Hourly", "Weekly"}
    hourly, weekly = lines["Hourly"], lines["Weekly"]
    assert "stayed offline through the few minutes" in hourly
    assert "was offline when it was due" in weekly
    assert "waited" not in weekly
    # The old one counts as told, so neither this server nor the next brings it up.
    await world.loop.check_project(project.id, None, now=start + 120)
    await world.new_loop().check_project(project.id, None, now=start + 180)
    assert len(notices()) == 1


async def test_a_restart_resumes_from_the_database_when_the_file_is_gone(world) -> None:
    rows: dict[str, str] = {}

    def save(states: dict[str, str], removed: list[str], *, now: int) -> None:
        for project_id in removed:
            rows.pop(project_id, None)
        rows.update(states)

    world.projects.list_reliability_states = lambda: dict(rows)
    world.projects.save_reliability_states = save
    now = time.time()
    # Failed just now, so only the saved state keeps a restart from reporting it again.
    run = SimpleNamespace(finished_at=int(now), fired_at=None, scheduled_at=None, error=None)
    task = SimpleNamespace(id="task1", name="Nightly", project_id="p1")
    world.loop.app.state.scheduled_task_store = SimpleNamespace(
        list=lambda **owner_filter: [] if owner_filter else [task],
        list_latest_run_status_for_tasks=lambda ids: {"task1": "failed"},
        list_latest_run_error_codes_for_tasks=lambda ids: {"task1": "host_offline"},
        list_runs=lambda task_id, limit: ([run], None),
    )
    first = world.new_loop()
    await first.check_project("p1", None, now=now)
    sent = len(world.inputs.sent)
    # The stalled ticket's ladder and the failure report.
    assert sent >= 2 and any("just failed to run" in text for _, text in world.inputs.sent)
    assert json.loads(rows["p1"]) == reliability._dump_ladders(first.state)["p1"]

    # The server restarts on a fresh disk: only the database remembers.
    reliability._state_path().unlink()
    restarted = world.new_loop()
    assert reliability._dump_ladders(restarted.state) == reliability._dump_ladders(first.state)
    await restarted.check_project("p1", None, now=now)
    assert len(world.inputs.sent) == sent

    # Without the database, the same restart repeats the reports.
    reliability._state_path().unlink()
    del world.projects.list_reliability_states, world.projects.save_reliability_states
    await world.new_loop().check_project("p1", None, now=now)
    assert len(world.inputs.sent) > sent


async def test_an_automation_streak_waits_for_a_lead_and_ignores_reliability_off(
    world, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = world.projects.get()
    project.config = {"reliability": {"enabled": False}}
    task = SimpleNamespace(id="task1", name="Weekly refresh", project_id="p1")
    world.loop.app.state.scheduled_task_store = SimpleNamespace(
        list=lambda **_: [task],
        list_latest_run_status_for_tasks=lambda ids: {"task1": "failed"},
        list_latest_run_error_codes_for_tasks=lambda ids: {"task1": "host_offline"},
    )
    router: list[str | None] = [None]

    async def router_session(*_: Any) -> str | None:
        return router[0]

    monkeypatch.setattr(reliability, "router_session_id", router_session)
    await world.loop.check_project("p1", None, now=MINUTE)
    assert world.inputs.sent == []  # no Lead yet: the streak isn't marked told
    router[0] = "lead"
    await world.loop.check_project("p1", None, now=2 * MINUTE)
    assert [sid for sid, _ in world.inputs.sent] == ["lead"]


@pytest.mark.parametrize(
    ("archived", "idle", "state", "prompted", "fallback", "expected"),
    [
        (False, False, (False, False), None, None, None),  # live, nothing to do
        (False, True, (False, False), None, None, "ask_branch"),  # idle: asked to propose
        (False, True, (False, False), 80.0, None, None),  # asked, still within grace
        (False, True, (False, False), 1.0, None, "send_differences"),  # asked, grace over
        (True, False, (False, False), None, None, "send_differences"),  # archived: can't wake
        (False, True, (True, False), 1.0, None, None),  # proposed: waits for the decision
        (False, True, (False, False), 1.0, 90.0, None),  # differences sent: waits too
        (False, False, (True, True), None, None, "retire"),  # decided: retires
        (False, True, None, None, None, "retire"),  # no memory: nothing to merge
        (False, False, None, None, None, None),
    ],
)
def test_a_branch_merges_back_before_it_retires(
    archived, idle, state, prompted, fallback, expected
) -> None:
    from omnigent.server import project_branches as branches

    branch = branches.Branch(
        session_id="b",
        number=1,
        title=None,
        activity_at=0 if idle else 95,
        archived=archived,
        retired=False,
        prompted_at=prompted,
        fallback_at=fallback,
    )
    merge = branches.MergeState(*state) if state is not None else None
    assert branches.next_step(branch, merge, idle_after=60, grace=30, now=100) == expected
    # A branch mid-turn is never retired under itself; it retires once the turn ends.
    if expected == "retire":
        busy = dataclasses.replace(branch, busy=True)
        assert branches.next_step(busy, merge, idle_after=60, grace=30, now=100) is None


async def test_finished_branches_are_asked_merged_and_retired_with_their_copy(
    world, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.server import project_branches as branches

    monkeypatch.setattr(
        "omnigent.server.routes._sessions.orchestration._spawn_archive_stop",
        lambda *a, **k: None,
    )
    project = world.projects.get()
    project.config = {
        "reliability": {"enabled": False},
        "branch_idle_hours": 1,
        "branch_merge_grace_minutes": 10,
    }
    hour = 60 * MINUTE

    def branch(session_id: str, number: int, updated_at: float, **extra: Any) -> FakeConv:
        conv = FakeConv(
            session_id,
            updated_at=int(updated_at),
            side_chat_parent_id="lead",
            labels={branches.BRANCH_NUMBER_LABEL: str(number)},
            **extra,
        )
        world.conversations.convs[session_id] = conv
        return conv

    decided = branch("b1", 1, 10 * hour)
    idle = branch("b2", 2, 0)
    archived = branch("b3", 3, 10 * hour, archived=True)
    unchanged = branch("b4", 4, 10 * hour, archived=True)
    branch("b5", 5, 10 * hour, title="venue search")
    root = "/identities/orchestrator"
    entries = {
        f"{root}/working-state": "Focus: launch.",
        f"{root}/merges/b1": "Outcome: merged",
        f"{root}/branches/b1/working-state": "Focus: launch. Venue booked.",
        f"{root}/branches/b2/working-state": "Focus: launch. Caterer?",
        f"{root}/branches/b3/working-state": "Focus: launch. Budget 5k.",
        f"{root}/branches/b4/working-state": "Focus: launch.",
        f"{root}/branches/b5/working-state": "Focus: launch.",
    }

    class Memory:
        def get(self, actor: Any, path: str) -> Any:
            if path not in entries:
                return None
            return SimpleNamespace(path=path, content=entries[path])

        def write(self, actor: Any, path: str, content: str, description: Any = None) -> None:
            entries[path] = content

        def list(self, actor: Any, path_prefix: str, page_token: Any = None) -> Any:
            found = [SimpleNamespace(path=p) for p in sorted(entries) if p.startswith(path_prefix)]
            return SimpleNamespace(entries=found, next_page_token=None)

        def delete(self, actor: Any, path: str) -> bool:
            return entries.pop(path, None) is not None

        def existing_paths(self, actor: Any, paths: list[str]) -> set[str]:
            return {path for path in paths if path in entries}

    world.loop.app.state.memory_store = Memory()
    world.loop.app.state.memory_available = lambda: True
    await world.loop.check_project("p1", None, now=10.5 * hour)

    sent = dict(world.inputs.sent)
    # Decided: retired, its copy gone and its decision kept.
    assert decided.archived and decided.labels[branches.BRANCH_RETIRED_LABEL] == "1"
    assert f"{root}/branches/b1/working-state" not in entries and f"{root}/merges/b1" in entries
    # Idle and never proposed: asked once to propose, and still listed as merging.
    assert sent["b2"].startswith("[System: Branch merge]\n") and not idle.archived
    assert branches.BRANCH_PROMPTED_LABEL in idle.labels
    # Archived with changes: the Lead gets its differences to decide on.
    assert "+Focus: launch. Budget 5k." in sent["lead"] and "branch_session_id=b3" in sent["lead"]
    assert branches.BRANCH_FALLBACK_LABEL in archived.labels
    # Archived with no changes: decided "no changes" and retired without asking anyone.
    assert unchanged.labels[branches.BRANCH_RETIRED_LABEL] == "1"
    assert entries[f"{root}/merges/b4"].startswith("Outcome: declined")
    listed = branches.team_branches_by_role(
        world.conversations, Memory(), "p1", {"orchestrator": "lead"}
    )["orchestrator"]
    assert [(b["session_id"], b["merging"]) for b in listed] == [
        ("b2", True),
        ("b3", True),
        ("b5", False),
    ]
    # The asked branch gets no second note; past the grace its differences go to the Lead.
    world.inputs.sent.clear()
    await world.loop.check_project("p1", None, now=10.6 * hour)
    assert world.inputs.sent == []
    await world.loop.check_project("p1", None, now=10.8 * hour)
    assert [sid for sid, _ in world.inputs.sent] == ["lead"]
    assert "Caterer?" in world.inputs.sent[0][1]
    # A new branch takes the next number, never a retired one's.
    assert branches.next_branch_number(world.conversations, "lead", "b6") == 6


async def test_the_lead_hears_once_when_an_automation_stops_running_when_expected(world) -> None:
    project = world.projects.get()
    world.tickets.tickets.clear()
    day = 24 * 60 * MINUTE
    start = 1_800_000_000.0

    def daily(task_id: str, name: str, **fields: Any) -> SimpleNamespace:
        return SimpleNamespace(
            id=task_id,
            name=name,
            project_id="p1",
            rrule="FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
            timezone="UTC",
            kind="automation",
            state="active",
            created_at=int(start - 10 * day),
            **fields,
        )

    quiet = daily("task1", "Daily summary", last_run_at=int(start - 3 * day))
    fresh = daily("task2", "Fresh", last_run_at=int(start - day / 2))
    paused = daily("task3", "Paused", last_run_at=int(start - 9 * day))
    paused.state = "paused"
    broken = daily("task4", "Broken", last_run_at=int(start - 5 * day))
    latest = {"task1": "succeeded", "task2": "succeeded", "task3": "succeeded", "task4": "failed"}
    world.loop.app.state.scheduled_task_store = SimpleNamespace(
        list=lambda **owner_filter: [] if owner_filter else [quiet, fresh, paused, broken],
        list_latest_run_status_for_tasks=lambda ids: {i: latest[i] for i in ids},
        list_latest_run_error_codes_for_tasks=lambda ids: {"task4": "host_offline"},
    )

    def notices() -> list[str]:
        return [text for sid, text in world.inputs.sent if "automation" in text.lower()]

    await world.loop.check_project(project.id, None, now=start)
    assert len(notices()) == 1
    message = notices()[0]
    # One message: the failure and the quiet one, each under its own heading.
    assert "just failed to run" in message and '"Broken"' in message
    assert "Automations that haven't run when expected:" in message
    quiet_section = message.split("Automations that haven't run when expected:")[1]
    assert '"Daily summary"' in quiet_section and "every 24 hours" in quiet_section
    # Failing is announced as failing only; fresh and paused ones aren't news.
    assert '"Broken"' not in quiet_section
    assert '"Fresh"' not in message and '"Paused"' not in message
    # Still quiet after a restart: no second notice.
    await world.new_loop().check_project(project.id, None, now=start + MINUTE)
    assert len(notices()) == 1
    # It runs again, then goes quiet again: that's news again, on its own.
    quiet.last_run_at = int(start + day)
    await world.loop.check_project(project.id, None, now=start + day + MINUTE)
    await world.loop.check_project(project.id, None, now=start + 4 * day)
    assert len(notices()) == 2
    assert notices()[1].count("Automations that haven't run when expected:") == 1
    assert "just failed to run" not in notices()[1]


async def test_with_project_memory_off_branches_are_left_alone(world) -> None:
    from omnigent.server import project_branches as branches

    project = world.projects.get()
    project.config = {
        "reliability": {"enabled": False},
        "memory": {"enabled": False},
        "branch_idle_hours": 1,
    }
    world.loop.app.state.memory_store = object()
    idle = FakeConv(
        "b1",
        updated_at=0,
        side_chat_parent_id="lead",
        labels={branches.BRANCH_NUMBER_LABEL: "1"},
    )
    world.conversations.convs["b1"] = idle

    await world.loop.check_project("p1", None, now=10 * 60 * MINUTE)

    # Not asked, merged or archived: it comes back when the project turns memory back on.
    assert world.inputs.sent == [] and not idle.archived
    assert branches.BRANCH_RETIRED_LABEL not in idle.labels


async def test_a_ticket_nobody_picked_up_wakes_the_lead_once_across_a_restart(
    world, monkeypatch
) -> None:
    untriaged = {"id": "t9", "title": "Beta", "stage_id": "open", "labels": [], "created_at": 0}
    world.tickets.untriaged_tickets = [untriaged]

    def triage_turns() -> list[tuple[str, str]]:
        return [(sid, text) for sid, text in world.inputs.sent if "still untriaged" in text]

    await world.loop.check_project("p1", None, now=4 * MINUTE)
    assert triage_turns() == []
    await world.loop.check_project("p1", None, now=5 * MINUTE + 1)
    [(session_id, text)] = triage_turns()
    assert session_id == "lead"
    assert '"Beta" (`t9`), filed 5 min ago: no assignee and no kind' in text
    assert "still untriaged in Pending" in text and "owner's Inbox" in text
    await world.loop.check_project("p1", None, now=7 * MINUTE)
    restarted = world.new_loop()  # a new server process reads the saved state
    await restarted.check_project("p1", None, now=9 * MINUTE)
    assert len(triage_turns()) == 1

    # Picked up, then left untriaged again: the Lead hears about it again.
    world.tickets.untriaged_tickets = []
    await restarted.check_project("p1", None, now=10 * MINUTE)
    world.tickets.untriaged_tickets = [untriaged]
    await restarted.check_project("p1", None, now=11 * MINUTE)
    assert len(triage_turns()) == 2

    # Off: no wake.
    monkeypatch.setenv("OMNIGENT_TICKET_TRIAGE_WAKE_SECONDS", "0")
    world.tickets.untriaged_tickets = [{**untriaged, "id": "t10"}]
    await restarted.check_project("p1", None, now=20 * MINUTE)
    assert len(triage_turns()) == 2


async def test_the_lead_hears_once_when_its_reviewer_has_no_review_stage(
    world, monkeypatch
) -> None:
    reviewer = SimpleNamespace(id="rv", name="Reviewer", active_session_id="worker")
    monkeypatch.setattr(world.projects, "list_identities", lambda *a, **k: [reviewer])
    board = {"stages": STAGES, "review_stage_id": None}
    world.tickets.stages = lambda project_id, **_: board

    def warnings() -> list[str]:
        return [
            text
            for session_id, text in world.inputs.sent
            if session_id == "lead" and "none of its stages hands tickets to it" in text
        ]

    await world.loop.check_project("p1", None, now=MINUTE)
    await world.loop.check_project("p1", None, now=2 * MINUTE)
    assert len(warnings()) == 1 and "review_stage_id" in warnings()[0]
    restarted = world.new_loop()  # a new server process reads the saved state
    await restarted.check_project("p1", None, now=3 * MINUTE)
    assert len(warnings()) == 1
    # Picked, then lost again: the Lead hears about it again.
    board["review_stage_id"] = "in_progress"
    await restarted.check_project("p1", None, now=4 * MINUTE)
    board["review_stage_id"] = None
    await restarted.check_project("p1", None, now=5 * MINUTE)
    assert len(warnings()) == 2
    # Without a Reviewer there's nothing to warn about.
    monkeypatch.setattr(world.projects, "list_identities", lambda *a, **k: [])
    await restarted.check_project("p1", None, now=6 * MINUTE)
    await restarted.check_project("p1", None, now=7 * MINUTE)
    assert len(warnings()) == 2 and not restarted.state["p1"].review_stage_warned


async def test_old_sessions_are_swept_once_per_window_even_with_reliability_off(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Retention is housekeeping, not a nudge, so a project's off switch doesn't stop it."""
    from omnigent.server import session_retention

    swept: list[float] = []

    class _Retention:
        async def sweep(self, project: Any, automations: Any, *, now: float) -> None:
            swept.append(now)

    monkeypatch.setattr(session_retention, "for_app", lambda app: _Retention())
    monkeypatch.setenv(session_retention.SWEEP_SECONDS_ENV, "600")
    project = world.projects.get("p1")
    project.config = {"reliability": {"enabled": False}}

    for minute in (1, 5, 11, 12):
        await world.loop.check_project("p1", None, now=minute * MINUTE)

    assert swept == [1 * MINUTE, 11 * MINUTE]


def _stuck_role(world: SimpleNamespace, name: str, **labels: str) -> None:
    """A role whose session is mid-turn, the board's ticket assigned to it."""
    session_id = name.casefold()
    world.conversations.convs[session_id] = FakeConv(
        session_id, updated_at=0, live_status="running", labels=dict(labels)
    )
    world.identities.append(
        SimpleNamespace(id=f"id-{session_id}", name=name, active_session_id=session_id)
    )
    world.tickets.tickets[0]["labels"] = [{"key": "assignee", "value": name}]


async def test_a_ticket_waiting_on_a_stuck_role_says_so_instead_of_parking(world) -> None:
    _stuck_role(world, "Designer")
    world.conversations.add_item("designer", "own")
    await _messages_keep_arriving(world, "designer", until=60)
    notes = [text for _, text in world.tickets.notes]
    assert len(notes) == 1 and "waiting on Designer" in notes[0]
    assert "mid-turn for 10 min with no output" in notes[0]
    # Not the owner's to answer: no nudges, no needs-human park.
    assert [sid for sid, _ in world.inputs.sent if sid == "worker"] == []
    assert all(label["key"] != "needs-human" for label in world.tickets.tickets[0]["labels"])


async def test_a_session_marked_stuck_on_a_tool_call_holds_its_tickets_at_once(world) -> None:
    _stuck_role(world, "Designer", **{reliability.STUCK_LABEL: "a tool call: bash `cat`"})
    await world.loop.check_project("p1", None, now=12 * MINUTE)
    notes = [text for _, text in world.tickets.notes]
    assert len(notes) == 1 and "is stuck on a tool call: bash `cat`" in notes[0]
    assert world.inputs.sent == []
    # Past the stall threshold the owner hears, but the router isn't told twice.
    for minute in (14, 26, 40):
        await world.loop.check_project("p1", None, now=minute * MINUTE)
    assert _stall_alerts(world) == (["The Designer role in Alpha project may be stuck"], [])


async def test_a_stuck_label_counts_only_while_the_session_is_running(world) -> None:
    _stuck_role(world, "Designer", **{reliability.STUCK_LABEL: "a tool call: bash `cat`"})
    world.conversations.convs["designer"].live_status = "waiting"
    await world.loop.check_project("p1", None, now=12 * MINUTE)
    # The ticket is checked as usual: no "waiting on" note, its worker nudged.
    notes = [text for _, text in world.tickets.notes]
    assert len(notes) == 1 and "nudged `worker`" in notes[0]


# Statements one pass's router and role watch runs against real stores (SQLite pragmas
# excluded): with every watched session idle, and with the Lead and two roles mid-turn.
WATCH_IDLE_STATEMENTS = 9
WATCH_MID_TURN_STATEMENTS = 12


async def test_the_router_and_role_watch_reads_a_fixed_number_of_statements(world, db_uri) -> None:
    from uuid import uuid4

    from sqlalchemy import event

    from omnigent.db.utils import get_or_create_engine
    from omnigent.entities.conversation import FunctionCallData, MessageData, NewConversationItem
    from omnigent.server.routes._sessions.common import _session_status_cache
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
    from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore

    conversations, projects = SqlAlchemyConversationStore(db_uri), SqlAlchemyProjectStore(db_uri)
    notifications = world.loop.app.state.project_ticket_notifications
    notifications.inputs.conversations, notifications.projects = conversations, projects
    project = projects.create(uuid4().hex, "Watch", None)
    sessions = []
    for name in ("Lead", "Reviewer", "Designer"):
        session = conversations.create_conversation(project_id=project.id, agent_id=uuid4().hex)
        sessions.append(session.id)
        if name == "Lead":
            project = projects.set_main_session(project.id, session.id, user_id=None)
            continue
        identity = projects.create_identity(project.id, uuid4().hex, user_id=None, name=name)
        projects.set_identity_session(
            project.id, identity.id, session.id, user_id=None, expected_session_id=None
        )
    call = FunctionCallData(agent="a", name="bash", arguments="{}", call_id="call_1")
    sent = MessageData(role="user", content=[{"type": "input_text", "text": "hello"}])

    def write(count: int) -> None:
        for session_id in sessions:
            conversations.append(
                session_id, [NewConversationItem(type="function_call", response_id="r", data=call)]
            )
            items = [NewConversationItem(type="message", response_id="r", data=sent)] * count
            conversations.append(session_id, items)

    engine = get_or_create_engine(db_uri)

    async def statements(state: reliability.ProjectState) -> int:
        counted: list[str] = []

        def count(_connection: Any, _cursor: Any, statement: str, *_: Any) -> None:
            if not statement.lstrip().upper().startswith("PRAGMA"):
                counted.append(statement)

        event.listen(engine, "before_cursor_execute", count)
        try:
            await world.loop._check_session_stalls(
                project, state, reliability.settings({}), time.time(), identities
            )
        finally:
            event.remove(engine, "before_cursor_execute", count)
        return len(counted)

    state = reliability.ProjectState()
    identities = projects.list_identities(project.id, user_id=None)
    write(3)
    idle = await statements(state)
    try:
        _session_status_cache.update(dict.fromkeys(sessions, "running"))
        few = await statements(state)
        # Many more messages sent to them cost nothing more, and don't count as output.
        write(120)
        many = await statements(state)
    finally:
        for session_id in sessions:
            _session_status_cache.pop(session_id, None)
    assert (idle, few, many) == (WATCH_IDLE_STATEMENTS, *[WATCH_MID_TURN_STATEMENTS] * 2)
    assert {stall.output for stall in state.session_stalls.values()} != {None}
    assert all(not stall.reported for stall in state.session_stalls.values())


async def test_a_stall_that_spans_a_restart_is_reported_once_and_a_new_one_again(world) -> None:
    _stuck_role(world, "Designer")
    world.conversations.add_item("designer", "own")
    world.conversations.convs["worker"].live_status = "running"
    await _messages_keep_arriving(world, "designer", until=14)
    owner, lead = _stall_alerts(world)
    notes = len(world.tickets.notes)
    assert (len(owner), len(lead)) == (1, 1) and notes == 1
    # A redeploy: a new process picks the watches up from the saved ladders.
    world.loop = world.new_loop()
    for minute in range(14, 40, 2):
        world.conversations.add_item("designer", "sent")
        await world.loop.check_project("p1", None, now=minute * MINUTE)
    assert _stall_alerts(world) == (owner, lead) and len(world.tickets.notes) == notes
    # It recovers, then gets stuck again: that's a new stall, reported again.
    world.conversations.add_item("designer", "own")
    for minute in range(40, 56, 2):
        await world.loop.check_project("p1", None, now=minute * MINUTE)
    assert [len(alerts) for alerts in _stall_alerts(world)] == [2, 2]


async def test_a_worker_stuck_across_a_restart_is_reported_to_the_router_once(world) -> None:
    world.conversations.convs["worker"].live_status = "running"
    # Real clock times: the loop's notes stamp the ticket with the time they're written.
    start = time.time()
    for minute in (0, 5, 11):
        await world.loop.check_project("p1", None, now=start + minute * MINUTE)
    world.loop = world.new_loop()
    for minute in (15, 30, 45):
        await world.loop.check_project("p1", None, now=start + minute * MINUTE)
    assert [sid for sid, text in world.inputs.sent if "mid-turn" in text] == ["lead"]


# Statements one ticket's worker check runs per pass against real stores, for each
# extra running worker linked to it (SQLite pragmas excluded).
WORKER_CHECK_BASE_STATEMENTS = 3
WORKER_CHECK_PER_WORKER_STATEMENTS = 4


async def test_the_worker_check_reads_a_fixed_number_of_statements_per_worker(
    world, db_uri
) -> None:
    from uuid import uuid4

    from sqlalchemy import event

    from omnigent.db.utils import get_or_create_engine
    from omnigent.entities.project_ticket import CreateTicket, TicketActor
    from omnigent.server.routes._sessions.common import _session_status_cache
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
    from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
    from omnigent.stores.project_ticket_store import ProjectTicketStore

    conversations, projects = SqlAlchemyConversationStore(db_uri), SqlAlchemyProjectStore(db_uri)
    tickets = ProjectTicketStore(db_uri)
    notifications = world.loop.app.state.project_ticket_notifications
    notifications.inputs.conversations, notifications.tickets = conversations, tickets
    engine, actor, config = (
        get_or_create_engine(db_uri),
        TicketActor(None),
        reliability.settings({}),
    )
    project = projects.create(uuid4().hex, "Workers", None)
    ticket = tickets.create(project.id, CreateTicket(title="Busy"), actor)
    workers: list[str] = []

    async def statements(count: int) -> int:
        while len(workers) < count:
            session = conversations.create_conversation(project_id=project.id)
            tickets.link_session(project.id, ticket["id"], session.id, "attach", actor)
            _session_status_cache[session.id] = "running"
            workers.append(session.id)
        counted: list[str] = []

        def count_statement(_connection: Any, _cursor: Any, statement: str, *_: Any) -> None:
            if not statement.lstrip().upper().startswith("PRAGMA"):
                counted.append(statement)

        event.listen(engine, "before_cursor_execute", count_statement)
        try:
            await world.loop._check_ticket(
                project, reliability.ProjectState(), config, ticket, "Working", set(), time.time()
            )
        finally:
            event.remove(engine, "before_cursor_execute", count_statement)
        return len(counted)

    try:
        one, three = await statements(1), await statements(3)
    finally:
        for session_id in workers:
            _session_status_cache.pop(session_id, None)
    per_worker = (three - one) // 2
    assert (one - per_worker, per_worker, three - one) == (
        WORKER_CHECK_BASE_STATEMENTS,
        WORKER_CHECK_PER_WORKER_STATEMENTS,
        2 * WORKER_CHECK_PER_WORKER_STATEMENTS,
    )
