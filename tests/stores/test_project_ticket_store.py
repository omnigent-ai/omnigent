import contextvars
import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy import event, select, update
from sqlalchemy.exc import StatementError

from omnigent.db.db_models import (
    SqlProject,
    SqlProjectTicket,
    SqlProjectTicketEvent,
    SqlProjectTicketStageMoveBuild,
    workspace_scope,
)
from omnigent.db.utils import get_or_create_engine
from omnigent.entities.project_ticket import (
    CommentOnTicket,
    CreateTicket,
    MarkTicketSeen,
    TicketActor,
    UpdateTicket,
    UpdateTicketStages,
    default_ticket_stages,
)
from omnigent.errors import OmnigentError
from omnigent.stores import project_ticket_store
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from omnigent.stores.project_ticket_store import ProjectTicketStore


def _as_read(ticket, *, needs_final_update=False):
    """An edit's ticket as a single-ticket read returns it, with its final-update state."""
    return {**ticket, "final_update": None, "needs_final_update": needs_final_update}


@pytest.fixture
def board(db_uri):
    projects = SqlAlchemyProjectStore(db_uri)
    project = projects.create(uuid4().hex, "Board", "alice")
    return ProjectTicketStore(db_uri), projects, project


def test_two_first_reads_at_once_build_the_stage_moves_once(board):
    """Reads that both find the moves unbuilt don't collide: the second waits, then sees them."""
    tickets, _, project = board
    actor = TicketActor("alice")
    for title in ("One", "Two"):
        made = tickets.create(project.id, CreateTicket(title=title), actor)
        for stage_id in ("in_progress", "done"):
            tickets.update(project.id, made["id"], UpdateTicket(stage_id=stage_id), actor)
    replayed = tickets.stage_histories(project.id, user_id="alice")

    def slow_resolver(_project):
        # Hold each build open, so the second read arrives while the first is building.
        time.sleep(0.5)
        return lambda _move: "user:alice@example.com"

    tickets.set_move_member_resolver(slow_resolver)
    gate = threading.Barrier(2)

    def first_read():
        gate.wait(timeout=10)
        return tickets.stage_histories(project.id, user_id="alice")

    with ThreadPoolExecutor(2) as pool:
        reads = [pool.submit(contextvars.copy_context().run, first_read) for _ in range(2)]
        built = [read.result(timeout=60) for read in reads]
    for histories in built:
        assert {
            ticket_id: [{k: v for k, v in entry.items() if k != "member_key"} for entry in history]
            for ticket_id, history in histories.items()
        } == replayed
    with tickets._session("count_stage_move_builds") as session:
        markers = session.scalars(
            select(SqlProjectTicketStageMoveBuild).where(
                SqlProjectTicketStageMoveBuild.project_id == project.id
            )
        ).all()
    assert len(markers) == 1


def test_only_a_real_edit_or_a_note_for_people_changes_the_card_summary(board):
    tickets, _, project = board
    agent = TicketActor("alice", uuid4().hex, uuid4().hex)
    ticket = tickets.create(
        project.id, CreateTicket(title="Card", labels=[{"key": "kind", "value": "fix"}]), agent
    )

    def update(**fields):
        tickets.update(project.id, ticket["id"], UpdateTicket(**fields), agent)
        return tickets.get(project.id, ticket["id"], user_id="alice")["latest_update"]

    assert update(comment="Ready for you to try.", audience="human") == "Ready for you to try."
    # An agent's note, alone or with values the ticket already has, keeps the summary.
    assert update(comment="Ran the targeted tests.", audience="agents") == "Ready for you to try."
    kept_label = update(
        add_labels=[{"key": "kind", "value": "fix"}], comment="Kept the kind.", audience="agents"
    )
    assert kept_label == "Ready for you to try."
    assert update(title="Card", stage_id="open") == "Ready for you to try."
    # A real change, a note for people and a move each set it.
    assert update(add_labels=[{"key": "kind", "value": "ux"}]) == "Updated the ticket"
    assert update(comment="Back to you.", audience="human") == "Back to you."
    assert update(stage_id="in_progress", comment="Started.", audience="agents").startswith(
        "Moved to "
    )


def _add_open_asks(tickets, project, count: int, *, mixed: bool = True) -> None:
    """*count* tickets in Working with an open ask each: four kinds in turn, or all an agent's."""
    person = TicketActor("alice")
    for index in range(count):
        worker = TicketActor("alice", uuid4().hex, uuid4().hex)
        made = tickets.create(project.id, CreateTicket(title=f"Ask {index}"), person)
        ticket_id = made["id"]

        def edit(actor, ticket_id=ticket_id, **fields):
            tickets.update(project.id, ticket_id, UpdateTicket(**fields), actor)

        kind = index % 4 if mixed else 0
        if kind == 0:  # An agent's question.
            edit(worker, stage_id="in_progress", labels=[{"key": "needs-human"}], comment="Ship?")
            continue
        edit(worker, stage_id="in_progress", comment="Started.")
        if kind == 1:  # A person's question for someone else.
            edit(person, labels=[{"key": "needs-human"}], comment="@bob which region?")
        elif kind == 2:  # Answered, then asked again from another session.
            edit(worker, labels=[{"key": "needs-human"}], comment="Ship it?")
            tickets.comment(project.id, ticket_id, CommentOnTicket(text="Yes."), person)
            again = TicketActor("alice", uuid4().hex, uuid4().hex)
            edit(again, labels=[{"key": "needs-human", "value": "docs"}], comment="Docs?")
        else:  # The question for the human came just before the label.
            question = CommentOnTicket(text="Which date?", audience="human")
            tickets.comment(project.id, ticket_id, question, worker)
            edit(worker, add_labels=[{"key": "needs-human"}])


def _statements_for(db_uri, read) -> tuple[int, dict]:
    """How many statements *read* runs, and what it returns."""
    engine, statements = get_or_create_engine(db_uri), []

    def capture(*_args):
        statements.append(1)

    event.listen(engine, "before_cursor_execute", capture)
    try:
        result = read()
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    return len(statements), result


def test_a_lane_and_the_inbox_read_open_asks_in_a_fixed_number_of_statements(board, db_uri):
    """Each listed ask matches its ticket's own read, and more asks add no statements."""
    tickets, _, project = board

    def lane():
        return tickets.list(project.id, user_id="alice", stage_id="in_progress")

    def inbox():
        return tickets.human_requests(user_id="alice")

    def add_asks(count: int) -> None:
        _add_open_asks(tickets, project, count)

    def statements_for(read) -> tuple[int, dict]:
        return _statements_for(db_uri, read)

    add_asks(4)
    few, page = statements_for(lane)
    few_inbox, _ = statements_for(inbox)
    rows = page["data"]
    assert len(rows) == 4 and all(row["waiting_on"] for row in rows)
    for row in rows:
        single = tickets.get(project.id, row["id"], user_id="alice")
        assert row["waiting_on"] == single["waiting_on"]
    add_asks(12)
    many, page = statements_for(lane)
    many_inbox, _ = statements_for(inbox)
    assert len(page["data"]) == 16
    assert (many, many_inbox) == (few, few_inbox)
    assert many <= 12


def test_open_asks_read_in_chunks_give_the_same_answers_and_one_statement_per_chunk(
    board, db_uri, monkeypatch
):
    """Chunked prefetches return what one query does, one more statement per extra chunk."""
    tickets, _, project = board
    _add_open_asks(tickets, project, 7)
    # Each read counts a fresh lane build, not a page kept from the one before.
    monkeypatch.setattr(project_ticket_store, "_LANE_BUILD_TTL_S", 0)

    def reads() -> tuple[int, int, dict, dict]:
        lane_statements, lane = _statements_for(
            db_uri, lambda: tickets.list(project.id, user_id="alice", stage_id="in_progress")
        )
        inbox_statements, inbox = _statements_for(
            db_uri, lambda: tickets.human_requests(user_id="alice")
        )
        return lane_statements, inbox_statements, lane, inbox

    one_lane, one_inbox, lane, inbox = reads()
    monkeypatch.setattr(project_ticket_store, "OPEN_ASK_READ_CHUNK", 2)
    chunked_lane, chunked_inbox, chunked_page, chunked_requests = reads()
    assert (chunked_page, chunked_requests) == (lane, inbox)
    # 7 open asks make 4 chunks; 2 of the 7 were raised by a person, so 5 raisers make 3.
    assert chunked_lane - one_lane == chunked_inbox - one_inbox == (4 - 1) + (3 - 1)


def test_an_inbox_with_more_open_asks_than_the_expression_limit_still_reads(board):
    """A thousand open asks in one project read in chunks rather than one huge query."""
    tickets, _, project = board
    _add_open_asks(tickets, project, 1000, mixed=False)
    inbox = tickets.human_requests(user_id="alice")
    assert len(inbox["data"]) == project_ticket_store.HUMAN_REQUEST_MAX and inbox["has_more"]


def test_saving_unchanged_values_records_no_activity_and_keeps_the_ask(board):
    tickets, _, project = board
    worker, person = TicketActor("alice", uuid4().hex, uuid4().hex), TicketActor("alice")
    labels = [{"key": "priority", "value": "P1"}, {"key": "needs-human"}]
    ticket = tickets.create(project.id, CreateTicket(title="Card"), worker)
    tickets.update(
        project.id, ticket["id"], UpdateTicket(labels=labels, comment="Ship it?"), worker
    )

    def activity() -> list[dict]:
        return tickets.events(project.id, ticket["id"], user_id="alice")["data"]

    before = activity()
    waiting = tickets.get(project.id, ticket["id"], user_id="alice")["waiting_on"]
    assert waiting is not None
    # A person saves the same labels again, as a full list, as adds and as no-op removes.
    for unchanged in (
        UpdateTicket(labels=labels),
        UpdateTicket(add_labels=[{"key": "priority", "value": "P1"}]),
        UpdateTicket(add_labels=[], remove_labels=["not-there"]),
        UpdateTicket(title="Card", stage_id="open"),
    ):
        saved = tickets.update(project.id, ticket["id"], unchanged, person)
        assert saved["labels"] == labels and saved["waiting_on"] == waiting
    assert activity() == before
    # A real change is still one event, with only what changed.
    tickets.update(
        project.id,
        ticket["id"],
        UpdateTicket(add_labels=[{"key": "priority", "value": "P2"}]),
        person,
    )
    [edit] = activity()[len(before) :]
    assert edit["kind"] == "updated" and set(edit["payload"]["changes"]) == {"labels"}
    assert "stage" not in edit["payload"]


def test_atomic_edits_and_append_only_outputs(board):
    tickets, _, project = board
    actor = TicketActor("alice", uuid4().hex, uuid4().hex)
    ticket = tickets.create(project.id, CreateTicket(title=" Deliver "), actor)
    assert ticket["title"] == "Deliver" and ticket["stage_id"] == "open"
    assert ticket["created_at"] == ticket["updated_at"]
    tickets.update(project.id, ticket["id"], UpdateTicket(title="First"), actor)
    tickets.update(
        project.id,
        ticket["id"],
        UpdateTicket(title="Last", labels=[{"key": "needs-human", "value": "decision"}]),
        actor,
    )
    tickets.comment(
        project.id,
        ticket["id"],
        CommentOnTicket(
            text="Ready for review",
            kind="execution",
            outputs=[
                {"type": "pull_request", "url": "https://git.example.com/org/repo/pull/42/files"},
                {"type": "pull_request", "url": "https://git.example.com/org/repo/pull/42"},
            ],
        ),
        actor,
    )
    result = tickets.get(project.id, ticket["id"], user_id="alice")
    assert result["title"] == "Last" and result["comment_count"] == 1
    assert result["labels"] == [{"key": "needs-human", "value": "decision"}]
    events = tickets.events(project.id, ticket["id"], user_id="alice")["data"]
    assert [e["kind"] for e in events] == [
        "created",
        "updated",
        "updated",
        "execution",
        "output",
        "output",
    ]
    assert [e["position"] for e in events] == list(range(6))
    assert all(
        e["session_id"] == actor.session_id and e["agent_id"] == actor.agent_id for e in events
    )
    assert events[-1]["payload"] == events[-2]["payload"]
    assert events[0]["payload"]["labels"] == []
    assert events[2]["payload"]["changes"]["labels"] == result["labels"]
    assert "tags" not in events[0]["payload"]
    assert "tags" not in events[2]["payload"]["changes"]
    assert (
        _as_read(tickets.update(project.id, ticket["id"], UpdateTicket(labels=None), actor))
        == result
    )
    assert tickets.events(project.id, ticket["id"], user_id="alice")["data"] == events
    done = tickets.update(
        project.id,
        ticket["id"],
        UpdateTicket(stage_id="done", comment="Delivered and tested"),
        actor,
    )
    assert not {"plan", "review_summary", "completion_summary"} & done.keys()
    reopened = tickets.update(
        project.id, ticket["id"], UpdateTicket(stage_id="open", labels=[]), actor
    )
    assert reopened["labels"] == []
    history = tickets.events(project.id, ticket["id"], user_id="alice")["data"]
    assert len(history) == 9
    assert history[-2]["payload"] == {"text": "Delivered and tested", "audience": "human"}


def test_unseen_activity_counts_others_after_the_forward_only_marker(board):
    tickets, _, project = board
    owner = TicketActor("alice")
    agent = TicketActor("alice", uuid4().hex, uuid4().hex)
    mine = tickets.create(project.id, CreateTicket(title="Mine"), owner)
    theirs = tickets.create(project.id, CreateTicket(title="Theirs"), agent)
    tickets.comment(project.id, mine["id"], CommentOnTicket(text="Own note"), owner)
    tickets.comment(
        project.id,
        mine["id"],
        CommentOnTicket(
            text="Done",
            kind="execution",
            outputs=[{"type": "link", "url": "https://example.com/evidence"}],
            audience="human",
        ),
        agent,
    )
    tickets.update(project.id, mine["id"], UpdateTicket(stage_id="review"), agent)
    ids = [mine["id"], theirs["id"]]

    unseen = tickets.unseen_activity(project.id, ids, user_id="alice")
    # Only human-facing comments by others count; creation, stage moves and own notes don't.
    assert unseen[theirs["id"]] == {
        "viewer_seen_position": None,
        "new_comment_count": 0,
        "first_new_position": None,
    }
    assert unseen[mine["id"]] == {
        "viewer_seen_position": None,
        "new_comment_count": 1,
        "first_new_position": 2,
    }

    assert tickets.mark_seen(
        project.id, mine["id"], MarkTicketSeen(seen_position=2), user_id="alice"
    ) == {"viewer_seen_position": 2}
    tickets.comment(project.id, mine["id"], CommentOnTicket(text="Agent note"), agent)
    assert tickets.unseen_activity(project.id, ids, user_id="alice")[mine["id"]] == {
        "viewer_seen_position": 2,
        "new_comment_count": 0,
        "first_new_position": None,
    }
    # The marker never moves backwards and clamps to the latest activity: the agent
    # note at position 5 (created, own note, execution, its output, stage move, note).
    assert tickets.mark_seen(
        project.id, mine["id"], MarkTicketSeen(seen_position=0), user_id="alice"
    ) == {"viewer_seen_position": 2}
    assert tickets.mark_seen(
        project.id, mine["id"], MarkTicketSeen(seen_position=99), user_id="alice"
    ) == {"viewer_seen_position": 5}
    with pytest.raises(OmnigentError):
        tickets.mark_seen(project.id, mine["id"], MarkTicketSeen(seen_position=4), user_id="bob")
    with pytest.raises(OmnigentError):
        tickets.unseen_activity(project.id, ids, user_id="bob")


def test_labels_project_existing_storage_and_history_without_rewriting_it(board, db_uri):
    tickets, _, project = board
    actor = TicketActor("alice", uuid4().hex, uuid4().hex)
    ticket = tickets.create(
        project.id,
        CreateTicket(title="Keep tags in authored text", labels=[{"key": "area"}]),
        actor,
    )
    tickets.link_session(project.id, ticket["id"], actor.session_id, "attach", actor)
    labels = [{"key": "needs-human", "value": "Keep café 🦊 tags"}, {"key": "area", "value": ""}]
    expected = tickets.update(
        project.id,
        ticket["id"],
        UpdateTicket(
            labels=labels,
            stage_id="review",
            description="Keep `tags` in this description.",
            comment="**Tags**\n\nKeep this authored text.",
        ),
        actor,
    )
    expected_history = tickets.events(project.id, ticket["id"], user_id="alice")["data"]
    table = SqlProjectTicket.__table__
    assert "tags" in table.columns and "labels" not in table.columns
    assert SqlProjectTicket.labels.property.columns[0] is table.c.tags
    engine = get_or_create_engine(db_uri)
    with engine.begin() as connection:
        connection.execute(table.update().where(table.c.id == ticket["id"]).values(tags=labels))
        for entry in expected_history:
            payload = deepcopy(entry["payload"])
            if entry["kind"] == "created":
                payload["tags"] = payload.pop("labels")
            elif entry["kind"] == "updated" and "labels" in payload.get("changes", {}):
                payload["changes"]["tags"] = payload["changes"].pop("labels")
            connection.execute(
                update(SqlProjectTicketEvent)
                .where(SqlProjectTicketEvent.id == entry["id"])
                .values(payload=payload)
            )
    with engine.connect() as connection:
        raw_ticket = connection.exec_driver_sql("SELECT * FROM project_tickets").all()
        raw_events = connection.exec_driver_sql(
            "SELECT * FROM project_ticket_events ORDER BY position"
        ).all()
    for _ in range(2):
        assert tickets.get(project.id, ticket["id"], user_id="alice") == _as_read(expected)
        listed = tickets.list(project.id, user_id="alice")["data"]
        assert [{**row, "latest_comment": None} for row in listed] == [
            {**expected, "latest_comment": None}
        ]
        assert listed[0]["latest_comment"]["text"] == expected["latest_update"]
        assert (
            tickets.events(project.id, ticket["id"], user_id="alice")["data"] == expected_history
        )
    with tickets._session("check_history_projection") as session:
        rows = session.scalars(
            select(SqlProjectTicketEvent)
            .where(SqlProjectTicketEvent.ticket_id == ticket["id"])
            .order_by(SqlProjectTicketEvent.position)
            .limit(10)
        ).all()
        for row, expected_event in zip(rows, expected_history, strict=True):
            saved_payload = deepcopy(row.payload)
            assert project_ticket_store._event(row) == expected_event
            assert row.payload == saved_payload
    with engine.connect() as connection:
        assert connection.exec_driver_sql("SELECT * FROM project_tickets").all() == raw_ticket
        assert (
            connection.exec_driver_sql(
                "SELECT * FROM project_ticket_events ORDER BY position"
            ).all()
            == raw_events
        )


def test_failed_event_write_rolls_back_ticket_and_link_changes(board, monkeypatch):
    tickets, _, project = board
    actor = TicketActor("alice")
    ticket = tickets.create(project.id, CreateTicket(title="Original"), actor)
    worker = uuid4().hex
    tickets.link_session(project.id, ticket["id"], worker, "attach", actor, involvement="Planning")

    def reject(*args, **kwargs):
        raise RuntimeError("event storage unavailable")

    monkeypatch.setattr(tickets, "_append", reject)
    with pytest.raises(RuntimeError, match="event storage"):
        tickets.update(project.id, ticket["id"], UpdateTicket(title="Lost edit"), actor)
    with pytest.raises(RuntimeError, match="event storage"):
        tickets.link_session(
            project.id, ticket["id"], worker, "attach", actor, involvement="Building"
        )
    assert tickets.get(project.id, ticket["id"], user_id="alice")["title"] == "Original"
    assert (
        tickets.sessions(project.id, ticket["id"], user_id="alice")["data"][0]["involvement"]
        == "Planning"
    )
    assert len(tickets.events(project.id, ticket["id"], user_id="alice")["data"]) == 2


def test_storage_envelope_bound_rolls_back_the_event(board):
    tickets, _, project = board
    actor = TicketActor("alice")
    ticket = tickets.create(project.id, CreateTicket(title="Original"), actor)
    # Multibyte values are poorly compressible, unlike a repeated test string.
    rng = random.Random(0)
    labels = [
        {
            "key": str(i),
            "value": "".join(chr(0x10000 + rng.randrange(0x10000)) for _ in range(256)),
        }
        for i in range(20)
    ]
    with pytest.raises(StatementError):
        tickets.update(project.id, ticket["id"], UpdateTicket(labels=labels), actor)
    assert tickets.get(project.id, ticket["id"], user_id="alice")["labels"] == []
    assert len(tickets.events(project.id, ticket["id"], user_id="alice")["data"]) == 1


def test_project_owner_tenant_and_ticket_boundaries(board):
    tickets, projects, project = board
    ticket = tickets.create(project.id, CreateTicket(title="Private"), TicketActor("alice"))
    other = projects.create(uuid4().hex, "Other", "alice")
    with pytest.raises(OmnigentError, match="Project not found"):
        tickets.get(project.id, ticket["id"], user_id="bob")
    with pytest.raises(OmnigentError, match="Ticket not found"):
        tickets.get(other.id, ticket["id"], user_id="alice")
    with workspace_scope(9), pytest.raises(OmnigentError, match="Project not found"):
        tickets.get(project.id, ticket["id"], user_id="alice")
    with pytest.raises(OmnigentError, match="not found"):
        tickets.get("invalid", ticket["id"], user_id="alice")
    with pytest.raises(OmnigentError, match="cannot be deleted"):
        projects.delete(project.id, user_id="alice")
    assert projects.get(project.id, user_id="alice") is not None


def test_response_summary_counts_labels_across_stages_and_projects(board):
    tickets, projects, project = board
    actor = TicketActor("alice")
    assert tickets.summary(project.id, user_id="alice") == {
        "needs_response_count": 0,
        "is_complete": True,
        "latest_created_at": None,
    }
    flagged = []
    for stage, value in (("open", "approval"), ("in_progress", ""), ("done", None)):
        ticket = tickets.create(
            project.id,
            CreateTicket(title=stage, labels=[{"key": "needs-human", "value": value}]),
            actor,
        )
        tickets.update(project.id, ticket["id"], UpdateTicket(stage_id=stage), actor)
        flagged.append(ticket["id"])
    tickets.create(
        project.id,
        CreateTicket(title="Unflagged", labels=[{"key": "note", "value": "needs-human"}]),
        actor,
    )
    other = projects.create(uuid4().hex, "Other", "alice")
    tickets.create(other.id, CreateTicket(title="Other", labels=[{"key": "needs-human"}]), actor)
    with workspace_scope(9):
        projects.create(project.id, "Other workspace", "alice")
        tickets.create(
            project.id, CreateTicket(title="Other", labels=[{"key": "needs-human"}]), actor
        )
        assert tickets.summary(project.id, user_id="alice")["needs_response_count"] == 1
    assert tickets.summary(project.id, user_id="alice")["needs_response_count"] == 3
    tickets.update(project.id, flagged[0], UpdateTicket(labels=[]), actor)
    assert tickets.summary(project.id, user_id="alice")["needs_response_count"] == 2
    with pytest.raises(OmnigentError, match="Project not found"):
        tickets.summary(project.id, user_id="bob")
    with workspace_scope(10), pytest.raises(OmnigentError, match="Project not found"):
        tickets.summary(project.id, user_id="alice")


def test_response_summary_reports_a_bounded_indexed_partial_count(board, db_uri, monkeypatch):
    tickets, _, project = board
    for index in range(3):
        tickets.create(
            project.id,
            CreateTicket(title=str(index), labels=[{"key": "needs-human"}]),
            TicketActor("alice"),
        )
    monkeypatch.setattr(project_ticket_store, "TICKET_SUMMARY_SCAN_MAX", 2)
    engine = get_or_create_engine(db_uri)
    queries = []

    def capture(_connection, _cursor, statement, parameters, _context, _many):
        if "project_tickets" in statement:
            queries.append((statement, parameters))

    event.listen(engine, "before_cursor_execute", capture)
    try:
        summary = tickets.summary(project.id, user_id="alice")
        assert summary["needs_response_count"] == 2
        assert summary["is_complete"] is False
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    assert len(queries) == 1
    statement, parameters = queries[0]
    assert "LIMIT" in statement
    assert parameters[-2] == 3
    with engine.connect() as connection:
        plan = connection.exec_driver_sql("EXPLAIN QUERY PLAN " + statement, parameters).all()
    assert any("SEARCH" in row[3] and "ix_project_tickets_created" in row[3] for row in plan)
    assert not any("TEMP B-TREE" in row[3] for row in plan)


def test_summary_reports_ticket_creation_for_new_ticket_badges(board, monkeypatch):
    tickets, projects, project = board
    actor = TicketActor("alice")
    assert (
        tickets.summary(project.id, user_id="alice", created_after=0)["created_after_count"] == 0
    )
    for created_at in (100, 200, 300):
        monkeypatch.setattr(project_ticket_store, "now_epoch", lambda value=created_at: value)
        tickets.create(project.id, CreateTicket(title=str(created_at)), actor)
    other = projects.create(uuid4().hex, "Other", "alice")
    tickets.create(other.id, CreateTicket(title="Elsewhere"), actor)
    summary = tickets.summary(project.id, user_id="alice", created_after=100)
    assert summary["latest_created_at"] == 300
    assert summary["created_after_count"] == 2
    assert "created_after_count" not in tickets.summary(project.id, user_id="alice")
    assert (
        tickets.summary(project.id, user_id="alice", created_after=300)["created_after_count"] == 0
    )
    assert tickets.summary(
        project.id, user_id="alice", created_after=100, include_responses=False
    ) == {"latest_created_at": 300, "created_after_count": 2}
    empty = projects.create(uuid4().hex, "Empty", "alice")
    assert tickets.summary(empty.id, user_id="alice", include_responses=False) == {
        "latest_created_at": None
    }


def test_members_share_one_summary_scan_until_a_ticket_write(board, monkeypatch):
    """One scan serves every member; access and each person's 'since' count stay their own."""
    tickets, projects, project = board
    projects.add_share(project.id, "carol", user_id="alice")
    alice = TicketActor("alice")
    flagged = None
    for created_at in (100, 200, 300):
        monkeypatch.setattr(project_ticket_store, "now_epoch", lambda value=created_at: value)
        labels = [{"key": "needs-human"}] if created_at == 200 else []
        made = tickets.create(
            project.id, CreateTicket(title=str(created_at), labels=labels), alice
        )
        flagged = made if labels else flagged
    builds: list[object] = []
    real_run = project_ticket_store._lane_flights.run
    monkeypatch.setattr(
        project_ticket_store._lane_flights,
        "run",
        lambda key, build: builds.append(key) or real_run(key, build),
    )

    owner = tickets.summary(project.id, user_id="alice", created_after=150)
    member = tickets.summary(project.id, user_id="carol", created_after=250)
    assert owner == {
        "needs_response_count": 1,
        "is_complete": True,
        "latest_created_at": 300,
        "created_after_count": 2,
    }
    assert member == {**owner, "created_after_count": 1}
    assert len(builds) == 1
    # Without responses it's a scan of its own, also shared.
    for user_id in ("alice", "carol"):
        assert tickets.summary(
            project.id, user_id=user_id, created_after=0, include_responses=False
        ) == {"latest_created_at": 300, "created_after_count": 3}
    assert len(builds) == 2

    # A label change is a ticket write: the next read is scanned again and shows it.
    assert flagged is not None
    tickets.update(project.id, flagged["id"], UpdateTicket(labels=[]), alice)
    assert tickets.summary(project.id, user_id="carol")["needs_response_count"] == 0
    assert len(builds) == 3
    # A removed member is refused at once, though the scan is kept.
    projects.remove_share(project.id, "carol", user_id="alice")
    with pytest.raises(OmnigentError):
        tickets.summary(project.id, user_id="carol")
    assert tickets.summary(project.id, user_id="alice")["needs_response_count"] == 0
    assert len(builds) == 3


def test_a_since_count_past_the_scanned_tickets_still_counts_them_all(board, monkeypatch):
    """When the scan stops short, an older 'since' is counted by the database instead."""
    tickets, _, project = board
    # The scan reads one row past its limit of 2, so the ticket at 50 is never in it.
    for created_at in (50, 100, 200, 300):
        monkeypatch.setattr(project_ticket_store, "now_epoch", lambda value=created_at: value)
        tickets.create(project.id, CreateTicket(title=str(created_at)), TicketActor("alice"))
    monkeypatch.setattr(project_ticket_store, "TICKET_SUMMARY_SCAN_MAX", 2)
    for responses in (True, False):
        counts = {
            since: tickets.summary(
                project.id, user_id="alice", created_after=since, include_responses=responses
            )["created_after_count"]
            for since in (0, 50, 100, 150, 200, 250, 300)
        }
        assert counts == {0: 4, 50: 3, 100: 2, 150: 2, 200: 1, 250: 1, 300: 0}


def test_activity_sessions_are_scoped_bounded_indexed_reads(board, db_uri, monkeypatch):
    tickets, projects, project = board
    actor = TicketActor("alice")
    first, second = [
        tickets.create(project.id, CreateTicket(title=name), actor) for name in ("First", "Second")
    ]
    sessions = sorted(uuid4().hex for _ in range(4))
    for session_id in sessions:
        tickets.link_session(project.id, first["id"], session_id, "attach", actor)
    tickets.link_session(project.id, second["id"], sessions[-1], "attach", actor)
    other = projects.create(uuid4().hex, "Other", "alice")
    foreign = tickets.create(other.id, CreateTicket(title="Elsewhere"), actor)
    tickets.link_session(other.id, foreign["id"], sessions[0], "attach", actor)
    monkeypatch.setattr(project_ticket_store, "TICKET_ACTIVITY_SESSION_MAX", 2)
    engine = get_or_create_engine(db_uri)
    queries = []

    def capture(_connection, _cursor, statement, parameters, _context, _many):
        if "project_ticket_sessions" in statement:
            queries.append((statement, parameters))

    event.listen(engine, "before_cursor_execute", capture)
    try:
        result = tickets.activity_sessions(
            project.id, [first["id"], second["id"], foreign["id"]], user_id="alice"
        )
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    assert result[first["id"]].session_ids == sessions[:2]
    assert result[first["id"]].has_more
    assert result[second["id"]].session_ids == [sessions[-1]]
    assert not result[second["id"]].has_more
    assert result[foreign["id"]].session_ids == []
    assert len(queries) == 1
    with engine.connect() as connection:
        plan = connection.exec_driver_sql(
            "EXPLAIN QUERY PLAN " + queries[0][0], queries[0][1]
        ).all()
    scans = [row[3] for row in plan if "project_ticket_sessions" in row[3]]
    assert len(scans) == 3 and all("SEARCH" in scan and "INDEX" in scan for scan in scans)
    with pytest.raises(OmnigentError, match="Project not found"):
        tickets.activity_sessions(project.id, [first["id"]], user_id="bob")
    with workspace_scope(9), pytest.raises(OmnigentError, match="Project not found"):
        tickets.activity_sessions(project.id, [first["id"]], user_id="alice")


def test_activity_pages_backwards_from_the_newest_with_an_indexed_read(board, db_uri):
    """The newest page, then each earlier one, reads the position index backwards."""
    tickets, _projects, project = board
    actor = TicketActor("alice")
    ticket_id = tickets.create(project.id, CreateTicket(title="Long thread"), actor)["id"]
    for text in ("One", "Two", "Three", "Four"):
        tickets.comment(project.id, ticket_id, CommentOnTicket(text=text), actor)
    engine = get_or_create_engine(db_uri)
    queries = []

    def capture(_connection, _cursor, statement, parameters, _context, _many):
        # The page query: its cursor bounds the position from above.
        if "project_ticket_events" in statement and "position <" in statement:
            queries.append((statement, parameters))

    event.listen(engine, "before_cursor_execute", capture)
    try:
        newest = tickets.events(project.id, ticket_id, user_id="alice", before=2**31 - 1, limit=2)
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    # Each page stays oldest first, and has_more says earlier events remain.
    assert [e["position"] for e in newest["data"]] == [3, 4] and newest["has_more"]
    earlier = tickets.events(project.id, ticket_id, user_id="alice", before=3, limit=2)
    assert [e["position"] for e in earlier["data"]] == [1, 2] and earlier["has_more"]
    oldest = tickets.events(project.id, ticket_id, user_id="alice", before=1, limit=2)
    assert [e["position"] for e in oldest["data"]] == [0] and not oldest["has_more"]
    comments = tickets.events(
        project.id, ticket_id, user_id="alice", before=2**31 - 1, kind="comment", limit=3
    )
    assert [e["payload"]["text"] for e in comments["data"]] == ["Two", "Three", "Four"]
    assert len(queries) == 1
    with engine.connect() as connection:
        plan = connection.exec_driver_sql(
            "EXPLAIN QUERY PLAN " + queries[0][0], queries[0][1]
        ).all()
    assert any(
        "SEARCH" in row[3] and "ix_project_ticket_events_position" in row[3] for row in plan
    )
    assert not any("TEMP B-TREE" in row[3] for row in plan)


def test_pagination_and_outbox_order(board):
    tickets, projects, project = board
    actor = TicketActor("alice")
    created = [tickets.create(project.id, CreateTicket(title=str(i)), actor) for i in range(4)]
    page = tickets.list(project.id, user_id="alice", stage_id="open", limit=2)
    rest = tickets.list(
        project.id, user_id="alice", stage_id="open", after=page["last_id"], limit=2
    )
    assert page["has_more"] and not rest["has_more"]
    assert {row["id"] for row in page["data"] + rest["data"]} == {row["id"] for row in created}
    # The first page counts every match; later pages don't repeat it.
    assert page["total"] == 4 and "total" not in rest
    assert tickets.list(project.id, user_id="alice", stage_id="open")["total"] == 4
    assert tickets.list(project.id, user_id="alice", stage_id="done", limit=2)["total"] == 0
    assert tickets.list(project.id, user_id="alice", limit=1, owned_by="bob")["total"] == 0
    ticket_id = created[0]["id"]
    for text in ("One", "Two", "Three"):
        tickets.comment(project.id, ticket_id, CommentOnTicket(text=text), actor)
    first = tickets.events(project.id, ticket_id, user_id="alice", limit=2)
    last = tickets.events(
        project.id, ticket_id, user_id="alice", after=first["last_position"], limit=2
    )
    assert [e["position"] for e in first["data"] + last["data"]] == [0, 1, 2, 3]
    comments = tickets.events(project.id, ticket_id, user_id="alice", kind="comment", limit=2)
    assert comments["has_more"] and [e["payload"]["text"] for e in comments["data"]] == [
        "One",
        "Two",
    ]
    orchestrator = uuid4().hex
    projects.set_main_session(project.id, orchestrator, user_id="alice")
    tickets.comment(
        project.id,
        ticket_id,
        CommentOnTicket(text="My own update"),
        TicketActor("alice", orchestrator),
    )
    pending = tickets.pending_notifications()
    assert len(pending) == 7
    assert [e["position"] for e in pending if e["ticket_id"] == ticket_id] == [0, 1, 2, 3]
    head = pending[0]
    cursor = (
        head["workspace_id"],
        head["project_id"],
        head["ticket_id"],
        head["position"],
        head["id"],
    )
    assert tickets.pending_notifications(after=cursor) == pending[1:]
    tickets.mark_notified(project.id, head["ticket_id"], head["id"])
    assert len(tickets.pending_notifications()) == 6


async def test_linked_session_deletion_preserves_ticket_and_history(board, db_uri):
    tickets, _, project = board
    conversations = SqlAlchemyConversationStore(db_uri)
    session = conversations.create_conversation(project_id=project.id)
    actor = TicketActor("alice", session.id)
    ticket = tickets.create(project.id, CreateTicket(title="Persistent"), actor)
    tickets.link_session(
        project.id, ticket["id"], session.id, "attach", actor, involvement="Plan the work"
    )
    tickets.link_session(project.id, ticket["id"], session.id, "attach", actor)
    tickets.link_session(
        project.id, ticket["id"], session.id, "attach", actor, involvement="Plan the work"
    )
    assert len(tickets.events(project.id, ticket["id"], user_id="alice")["data"]) == 2
    assert (
        tickets.sessions(project.id, ticket["id"], user_id="alice")["data"][0]["involvement"]
        == "Plan the work"
    )
    tickets.link_session(
        project.id, ticket["id"], session.id, "attach", actor, involvement="Implementing the plan"
    )
    assert (
        tickets.sessions(project.id, ticket["id"], user_id="alice")["data"][0]["involvement"]
        == "Implementing the plan"
    )
    tickets.link_session(project.id, ticket["id"], session.id, "attach", actor, involvement="")
    assert (
        tickets.sessions(project.id, ticket["id"], user_id="alice")["data"][0]["involvement"] == ""
    )
    history = tickets.events(project.id, ticket["id"], user_id="alice")["data"]
    assert [event["payload"].get("action") for event in history] == [
        None,
        "attach",
        "updated",
        "updated",
    ]
    assert [event["payload"]["involvement"] for event in history[1:]] == [
        "Plan the work",
        "Implementing the plan",
        "",
    ]
    assert all(
        event["session_id"] == session.id and event["user_id"] == "alice" for event in history
    )
    await conversations.delete_conversation(session.id)
    assert tickets.get(project.id, ticket["id"], user_id="alice")["stage_id"] == "open"
    assert (
        tickets.events(project.id, ticket["id"], user_id="alice")["data"][0]["session_id"]
        == session.id
    )
    assert (
        tickets.sessions(project.id, ticket["id"], user_id="alice")["data"][0]["session_id"]
        == session.id
    )
    tickets.link_session(project.id, ticket["id"], session.id, "remove", actor)
    assert tickets.sessions(project.id, ticket["id"], user_id="alice")["data"] == []
    assert tickets.events(project.id, ticket["id"], user_id="alice")["data"][:-1] == history


def test_description_stages_and_feedback_change_atomically(board, monkeypatch):
    tickets, _, project = board
    actor = TicketActor("alice")
    ticket = tickets.create(project.id, CreateTicket(title="Build"), actor)
    ticket_id = ticket["id"]
    planning = tickets.update(
        project.id,
        ticket_id,
        UpdateTicket(
            stage_id="review",
            description="## Approach\n\n- [ ] Verified outcome",
            comment="Agreed in chat",
        ),
        actor,
    )
    assert planning["description"].startswith("## Approach")
    assert planning["comment_count"] == 1
    review = tickets.update(
        project.id,
        ticket_id,
        UpdateTicket(
            stage_id="review",
            comment="Tests passed; please check the layout",
            labels=[{"key": "needs-human"}],
        ),
        actor,
    )
    assert review["comment_count"] == 2 and review["stage_id"] == "review"
    append = tickets._append

    def fail_comment(session, project_row, ticket_row, who, kind, payload, **options):
        if kind == "comment":
            raise RuntimeError("feedback unavailable")
        append(session, project_row, ticket_row, who, kind, payload, **options)

    with monkeypatch.context() as patch:
        patch.setattr(tickets, "_append", fail_comment)
        with pytest.raises(RuntimeError, match="feedback unavailable"):
            tickets.update(
                project.id,
                ticket_id,
                UpdateTicket(
                    stage_id="in_progress",
                    comment="Adjust spacing",
                    labels=[],
                ),
                actor,
            )
    assert tickets.get(project.id, ticket_id, user_id="alice") == _as_read(review)
    working = tickets.update(
        project.id,
        ticket_id,
        UpdateTicket(
            stage_id="in_progress",
            comment="Adjust spacing",
            labels=[],
        ),
        actor,
    )
    assert working["description"] == planning["description"]
    assert working["comment_count"] == 3 and working["labels"] == []
    events = tickets.events(project.id, ticket_id, user_id="alice")["data"]
    assert [event["payload"]["text"] for event in events if event["kind"] == "comment"] == [
        "Agreed in chat",
        "Tests passed; please check the layout",
        "Adjust spacing",
    ]
    assert [event["kind"] for event in events[-2:]] == ["updated", "comment"]
    assert events[-1]["payload"] == {"text": "Adjust spacing", "audience": "human"}


def test_related_links_are_symmetric_idempotent_and_paginated(board):
    tickets, _, project = board
    actor = TicketActor("alice")
    center, *others = [
        tickets.create(project.id, CreateTicket(title=str(i)), actor) for i in range(4)
    ]
    for other in others:
        tickets.link_ticket(project.id, center["id"], other["id"], "attach", actor)
        tickets.link_ticket(project.id, other["id"], center["id"], "attach", actor)
        assert (
            tickets.related(project.id, other["id"], user_id="alice")["data"][0]["id"]
            == center["id"]
        )
        assert len(tickets.events(project.id, other["id"], user_id="alice")["data"]) == 2
    page = tickets.related(project.id, center["id"], user_id="alice", limit=2)
    rest = tickets.related(
        project.id, center["id"], user_id="alice", after=page["last_id"], limit=2
    )
    assert page["has_more"] and not rest["has_more"]
    assert {row["id"] for row in page["data"] + rest["data"]} == {row["id"] for row in others}
    tickets.link_ticket(project.id, others[0]["id"], center["id"], "remove", actor)
    tickets.link_ticket(project.id, center["id"], others[0]["id"], "remove", actor)
    assert tickets.related(project.id, others[0]["id"], user_id="alice")["data"] == []
    assert len(tickets.events(project.id, others[0]["id"], user_id="alice")["data"]) == 3
    assert tickets.get(project.id, center["id"], user_id="alice")["stage_id"] == "open"
    assert len(tickets.pending_notifications()) == 12


def test_related_link_boundaries_and_failed_activity_roll_back(board, monkeypatch):
    tickets, projects, project = board
    actor = TicketActor("alice")
    first, second = [
        tickets.create(project.id, CreateTicket(title=str(i)), actor) for i in range(2)
    ]
    foreign_project = projects.create(uuid4().hex, "Other", "alice")
    foreign = tickets.create(foreign_project.id, CreateTicket(title="Outside"), actor)
    for target, who in ((first, actor), (foreign, actor), (second, TicketActor("bob"))):
        with pytest.raises(OmnigentError):
            tickets.link_ticket(project.id, first["id"], target["id"], "attach", who)
    with workspace_scope(9), pytest.raises(OmnigentError):
        tickets.link_ticket(project.id, first["id"], second["id"], "attach", actor)
    append = tickets._append

    def fail_second(session, project_row, ticket_row, who, kind, payload):
        if ticket_row.id == max(first["id"], second["id"]):
            raise RuntimeError("second event failed")
        append(session, project_row, ticket_row, who, kind, payload)

    monkeypatch.setattr(tickets, "_append", fail_second)
    with pytest.raises(RuntimeError, match="second event"):
        tickets.link_ticket(project.id, first["id"], second["id"], "attach", actor)
    for ticket in (first, second):
        assert tickets.related(project.id, ticket["id"], user_id="alice")["data"] == []
        assert len(tickets.events(project.id, ticket["id"], user_id="alice")["data"]) == 1


def test_session_links_remain_independent_of_ticket_edits(board, db_uri):
    tickets, _, project = board
    actor = TicketActor("alice")
    ticket = tickets.create(project.id, CreateTicket(title="Plan"), actor)
    conversations = SqlAlchemyConversationStore(db_uri)
    first, second = [conversations.create_conversation(project_id=project.id) for _ in range(2)]
    for worker in (first, second):
        tickets.link_session(
            project.id, ticket["id"], worker.id, "attach", actor, involvement="Verify the work"
        )
    kept = tickets.update(project.id, ticket["id"], UpdateTicket(title="Work"), actor)
    assert "lead_session_id" not in kept
    assert len(tickets.sessions(project.id, ticket["id"], user_id="alice")["data"]) == 2
    result = tickets.link_session(project.id, ticket["id"], second.id, "remove", actor)
    assert "lead_session_id" not in result
    assert result["title"] == "Work"
    remaining = tickets.sessions(project.id, ticket["id"], user_id="alice")["data"]
    assert len(remaining) == 1
    assert remaining[0]["session_id"] == first.id
    assert remaining[0]["involvement"] == "Verify the work"
    assert tickets.events(project.id, ticket["id"], user_id="alice")["data"][-1]["payload"] == {
        "session_id": second.id,
        "action": "remove",
    }


def test_stage_edit_reorder_start_and_removal_preserve_ticket_content_and_history(board):
    tickets, projects, project = board
    actor = TicketActor("alice")
    ticket = tickets.create(project.id, CreateTicket(title="Original"), actor)
    tickets.update(
        project.id,
        ticket["id"],
        UpdateTicket(description="Approach", comment="Evidence", labels=[{"key": "needs-human"}]),
        actor,
    )
    tickets.comment(project.id, ticket["id"], CommentOnTicket(text="Keep me"), actor)
    worker = uuid4().hex
    tickets.link_session(project.id, ticket["id"], worker, "attach", actor)
    sibling = tickets.create(project.id, CreateTicket(title="Related"), actor)
    tickets.link_ticket(project.id, ticket["id"], sibling["id"], "attach", actor)
    original = tickets.get(project.id, ticket["id"], user_id="alice")
    history = tickets.events(project.id, ticket["id"], user_id="alice")["data"]
    configuration = {
        "stages": [
            {
                "id": "investigating",
                "name": "Investigating",
                "instructions": "Gather evidence",
                "color": "purple",
                "icon": "search",
            },
            {"id": "open", "name": "New", "color": "orange", "icon": "flag"},
            {"id": "resolved", "name": "Resolved", "color": "blue", "icon": "rocket"},
        ],
    }
    saved = tickets.update_stages(project.id, UpdateTicketStages(**configuration), actor)
    assert [stage["id"] for stage in saved["stages"]] == ["investigating", "open", "resolved"]
    assert saved["initial_stage_id"] == "investigating"
    assert [stage["id"] for stage in saved["stages"] if stage["is_complete"]] == ["resolved"]
    assert tickets.get(project.id, ticket["id"], user_id="alice") == original
    created = tickets.create(project.id, CreateTicket(title="New work"), actor)
    assert created["stage_id"] == "investigating"
    assert tickets.events(project.id, created["id"], user_id="alice")["data"][0]["payload"][
        "stage"
    ] == {
        "id": "investigating",
        "name": "Investigating",
        "is_complete": False,
        "color": "purple",
        "icon": "search",
    }
    assert tickets.stages(project.id, user_id="alice", include_usage=True)[
        "occupied_stage_ids"
    ] == ["investigating", "open"]
    # Saving unrelated project session defaults cannot overwrite the board configuration.
    projects.update(project.id, user_id="alice", config={"workspace": "/work/project"})
    assert tickets.stages(project.id, user_id="alice") == saved
    assert saved["stages"][0]["color"] == "purple" and saved["stages"][0]["icon"] == "search"
    configuration["stages"].pop(1)
    with pytest.raises(OmnigentError, match="contains tickets"):
        tickets.update_stages(project.id, UpdateTicketStages(**configuration), actor)
    assert tickets.stages(project.id, user_id="alice") == saved
    tickets.update_stages(
        project.id, UpdateTicketStages(**configuration, moves={"open": "resolved"}), actor
    )
    moved = tickets.get(project.id, ticket["id"], user_id="alice")
    assert moved["stage_id"] == "resolved"
    assert "completion_summary" not in moved
    assert tickets.get(project.id, sibling["id"], user_id="alice")["stage_id"] == "resolved"
    for field in ("id", "title", "description", "labels", "comment_count"):
        assert moved[field] == original[field]
    assert (
        tickets.sessions(project.id, ticket["id"], user_id="alice")["data"][0]["session_id"]
        == worker
    )
    assert (
        tickets.related(project.id, ticket["id"], user_id="alice")["data"][0]["id"]
        == sibling["id"]
    )
    events = tickets.events(project.id, ticket["id"], user_id="alice")["data"]
    assert events[:-1] == history
    assert events[-1]["payload"]["previous_stage"]["name"] == "New"
    assert events[-1]["payload"]["previous_stage"]["color"] == "orange"
    assert events[-1]["payload"]["previous_stage"]["icon"] == "flag"
    assert events[-1]["payload"]["stage"]["name"] == "Resolved"
    assert events[-1]["payload"]["stage"]["color"] == "blue"
    assert events[-1]["payload"]["stage"]["icon"] == "rocket"
    assert events[-1]["payload"]["reason"] == "stage_removed"
    assert events[-1]["notification_pending"] is True
    renamed = tickets.stages(project.id, user_id="alice")
    renamed["stages"][0]["name"] = "Research"
    for stage in renamed["stages"]:
        stage.update(color=None, icon=None)
    tickets.update_stages(project.id, UpdateTicketStages(**renamed), actor)
    assert all(
        stage["color"] is None and stage["icon"] is None
        for stage in tickets.stages(project.id, user_id="alice")["stages"]
    )
    assert tickets.events(project.id, ticket["id"], user_id="alice")["data"] == events
    assert tickets.get(project.id, ticket["id"], user_id="alice")["stage_id"] == "resolved"


def test_several_end_stages_finish_tickets_and_keep_outcomes_out_of_the_document(board):
    tickets, projects, project = board
    actor = TicketActor("alice")
    stages = [
        {"id": "open", "name": "Open"},
        {"id": "review", "name": "Review"},
        {"id": "merged", "name": "Merged", "is_complete": True},
        {"id": "cancelled", "name": "Cancelled", "is_complete": True, "outcome": "cancelled"},
    ]
    saved = tickets.update_stages(project.id, UpdateTicketStages(stages=stages), actor)
    assert [
        (stage["id"], stage["is_complete"], stage["outcome"]) for stage in saved["stages"]
    ] == [
        ("open", False, None),
        ("review", False, None),
        ("merged", True, "done"),
        ("cancelled", True, "cancelled"),
    ]
    assert saved["review_stage_id"] == "review"
    # The document keeps only fields an older server knows; outcomes live in config.
    with tickets._session("read_stored_stages") as session:
        document = session.scalars(
            select(SqlProject.ticket_stages).where(SqlProject.id == project.id)
        ).one()
    assert all("outcome" not in stage for stage in document["stages"])
    stored = projects.get(project.id, user_id="alice")
    assert stored.config["ticket_outcomes"] == {"cancelled": "cancelled"}
    assert tickets.stages(project.id, user_id="alice") == saved

    dropped = tickets.create(project.id, CreateTicket(title="Dropped"), actor)
    moved = tickets.update(project.id, dropped["id"], UpdateTicket(stage_id="cancelled"), actor)
    assert moved["stage_id"] == "cancelled"
    assert tickets.get(project.id, dropped["id"], user_id="alice")["needs_final_update"] is True
    move = tickets.events(project.id, dropped["id"], user_id="alice")["data"][-1]["payload"]
    assert move["stage"]["is_complete"] is True and move["stage"]["outcome"] == "cancelled"

    # An edit that leaves the flags and outcomes out keeps both, as agents send it.
    renamed = [{"id": stage["id"], "name": stage["name"]} for stage in stages]
    renamed[2]["name"] = "Shipped"
    kept = tickets.update_stages(project.id, UpdateTicketStages(stages=renamed), actor)
    assert [stage["outcome"] for stage in kept["stages"]] == [None, None, "done", "cancelled"]
    assert kept["stages"][2]["name"] == "Shipped"
    # With several end stages, an edit that leaves the flags out and puts a stage after them
    # is refused, rather than quietly turning Merged or Cancelled into an active stage.
    misplaced = [
        [renamed[0], renamed[2], renamed[1], renamed[3]],
        [*renamed, {"id": "qa", "name": "QA"}],
    ]
    for edit in misplaced:
        with pytest.raises(OmnigentError, match="put new stages before the end stages"):
            tickets.update_stages(project.id, UpdateTicketStages(stages=edit), actor)
    assert tickets.stages(project.id, user_id="alice") == kept
    # Put before them, a new stage joins the active ones and both end stages stay.
    added = [*renamed[:2], {"id": "qa", "name": "QA"}, *renamed[2:]]
    grown = tickets.update_stages(project.id, UpdateTicketStages(stages=added), actor)
    assert [stage["id"] for stage in grown["stages"] if stage["is_complete"]] == [
        "merged",
        "cancelled",
    ]
    # The review pin is checked after the end stages are kept, not dropped quietly.
    with pytest.raises(OmnigentError, match="not an end stage"):
        tickets.update_stages(
            project.id,
            UpdateTicketStages(stages=added, pinned_review_stage_id="merged"),
            actor,
        )
    # Explicit flags in the wrong order are refused, not reset.
    with pytest.raises(ValidationError, match="end stages must come after"):
        UpdateTicketStages(stages=[stages[0], stages[2], stages[1], stages[3]])
    # Back to one end stage: the outcome map empties.
    single = tickets.update_stages(
        project.id,
        UpdateTicketStages(
            stages=[
                stages[0],
                stages[1],
                {"id": "cancelled", "name": "Done", "is_complete": True, "outcome": "done"},
            ],
            moves={"merged": "cancelled"},
        ),
        actor,
    )
    assert [stage["outcome"] for stage in single["stages"]] == [None, None, "done"]
    assert "ticket_outcomes" not in projects.get(project.id, user_id="alice").config


def test_finished_since_dates_a_ticket_by_when_it_entered_the_end_stages(board, monkeypatch):
    tickets, _, project = board
    actor = TicketActor("alice")
    clock = {"now": 1_000}
    monkeypatch.setattr(project_ticket_store, "now_epoch", lambda: clock["now"])
    stages = [
        {"id": "open", "name": "Open"},
        {"id": "merged", "name": "Merged", "is_complete": True},
        {"id": "cancelled", "name": "Cancelled", "is_complete": True, "outcome": "cancelled"},
    ]
    tickets.update_stages(project.id, UpdateTicketStages(stages=stages), actor)
    moved = tickets.create(project.id, CreateTicket(title="Merged, then cancelled"), actor)
    reopened = tickets.create(project.id, CreateTicket(title="Reopened, then merged"), actor)
    clock["now"] = 2_000
    for ticket in (moved, reopened):
        tickets.update(project.id, ticket["id"], UpdateTicket(stage_id="merged"), actor)
    clock["now"] = 3_000
    tickets.update(project.id, moved["id"], UpdateTicket(stage_id="cancelled"), actor)
    tickets.update(project.id, reopened["id"], UpdateTicket(stage_id="open"), actor)
    clock["now"] = 4_000
    tickets.update(project.id, reopened["id"], UpdateTicket(stage_id="merged"), actor)

    # Moving between end stages keeps the date it finished; reopening starts a new one.
    assert tickets.completed_since(project.id, 2_000, user_id="alice") == {
        moved["id"],
        reopened["id"],
    }
    assert tickets.completed_since(project.id, 2_500, user_id="alice") == {reopened["id"]}
    assert tickets.completed_since(project.id, 4_001, user_id="alice") == set()


def test_stage_moves_preserve_ordinary_content_and_human_labels(board):
    tickets, _, project = board
    actor = TicketActor("alice")
    configuration = UpdateTicketStages(
        stages=[
            {"id": "done", "name": "Done", "is_complete": False},
            {"id": "verified", "name": "Verified", "is_complete": True},
        ],
        initial_stage_id="done",
    )
    tickets.update_stages(project.id, configuration, actor)
    ticket = tickets.create(
        project.id, CreateTicket(title="Investigate", labels=[{"key": "needs-human"}]), actor
    )
    assert ticket["stage_id"] == "done"
    tickets.update(project.id, ticket["id"], UpdateTicket(stage_id="done"), actor)
    with pytest.raises(OmnigentError):
        tickets.update(
            project.id, ticket["id"], UpdateTicket(stage_id="not-in-this-project"), actor
        )
    completed = tickets.update(project.id, ticket["id"], UpdateTicket(stage_id="verified"), actor)
    assert completed["stage_id"] == "verified"
    assert "completion_summary" not in completed
    assert completed["labels"] == ticket["labels"]
    completed = tickets.update(
        project.id,
        ticket["id"],
        UpdateTicket(stage_id="verified", description="Evidence", comment="Recovery confirmed"),
        actor,
    )
    assert completed["labels"] == ticket["labels"]
    reopened = tickets.update(project.id, ticket["id"], UpdateTicket(stage_id="done"), actor)
    assert reopened["description"] == "Evidence"
    completed = tickets.update(project.id, ticket["id"], UpdateTicket(stage_id="verified"), actor)
    assert completed["description"] == "Evidence"
    assert completed["labels"] == ticket["labels"]
    assert [
        event["payload"]["text"]
        for event in tickets.events(project.id, ticket["id"], user_id="alice")["data"]
        if event["kind"] == "comment"
    ] == ["Recovery confirmed"]


def test_reordering_occupied_stages_needs_no_summary_and_preserves_project_boundaries(board):
    tickets, projects, project = board
    actor = TicketActor("alice")
    ticket = tickets.create(project.id, CreateTicket(title="Not verified"), actor)
    original = tickets.stages(project.id, user_id="alice")
    configuration = {**original, "stages": original["stages"][1:] + original["stages"][:1]}
    saved = tickets.update_stages(project.id, UpdateTicketStages(**configuration), actor)
    assert saved["initial_stage_id"] == "in_progress"
    assert [stage["id"] for stage in saved["stages"] if stage["is_complete"]] == ["open"]
    other = projects.create(uuid4().hex, "Other", "alice")
    tickets.update_stages(
        other.id,
        UpdateTicketStages(
            stages=[{"id": "elsewhere", "name": "Elsewhere"}], initial_stage_id="elsewhere"
        ),
        actor,
    )
    with pytest.raises(OmnigentError, match="Stage does not belong"):
        tickets.update(project.id, ticket["id"], UpdateTicket(stage_id="elsewhere"), actor)
    for operation in (
        lambda: tickets.stages(project.id, user_id="bob"),
        lambda: tickets.update_stages(
            project.id, UpdateTicketStages(**original), TicketActor("bob")
        ),
        lambda: tickets.list(project.id, user_id="alice", stage_id="elsewhere"),
        lambda: tickets.update_stages(
            project.id, UpdateTicketStages(**original, moves={"unknown": "open"}), actor
        ),
    ):
        with pytest.raises(OmnigentError):
            operation()
    with workspace_scope(9), pytest.raises(OmnigentError):
        tickets.update_stages(project.id, UpdateTicketStages(**original), actor)
    assert tickets.stages(project.id, user_id="alice") == saved
    # It sits in the completed stage with no final update yet.
    assert tickets.get(project.id, ticket["id"], user_id="alice") == _as_read(
        ticket, needs_final_update=True
    )


def test_failed_stage_move_and_bounded_edit_roll_back_the_entire_configuration(board, monkeypatch):
    tickets, _, project = board
    actor = TicketActor("alice")
    records = [
        tickets.create(project.id, CreateTicket(title=str(index)), actor) for index in range(3)
    ]
    original = tickets.stages(project.id, user_id="alice")
    change = UpdateTicketStages(
        stages=[{"id": "new", "name": "New"}], initial_stage_id="new", moves={"open": "new"}
    )
    with monkeypatch.context() as patch:
        patch.setattr("omnigent.stores.project_ticket_store.STAGE_EDIT_TICKET_MAX", 2)
        with pytest.raises(OmnigentError, match="smaller groups"):
            tickets.update_stages(project.id, change, actor)
    append = tickets._append
    calls = 0

    def fail_second(*args):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("event write failed")
        append(*args)

    with monkeypatch.context() as patch:
        patch.setattr(tickets, "_append", fail_second)
        with pytest.raises(RuntimeError, match="event write"):
            tickets.update_stages(project.id, change, actor)
    assert tickets.stages(project.id, user_id="alice") == original
    for ticket in records:
        assert tickets.get(project.id, ticket["id"], user_id="alice") == _as_read(ticket)
        assert len(tickets.events(project.id, ticket["id"], user_id="alice")["data"]) == 1


def test_stage_pages_paginate_once_with_the_last_stage_newest_first_and_move_together(board):
    tickets, _, project = board
    actor = TicketActor("alice")
    records = [
        tickets.create(project.id, CreateTicket(title=str(index)), actor) for index in range(6)
    ]

    def pages(stage_id):
        found, after = [], None
        for _ in range(3):
            page = tickets.list(
                project.id, user_id="alice", stage_id=stage_id, after=after, limit=2
            )
            found.extend(page["data"])
            after = page["last_id"]
        assert not page["has_more"]
        return [ticket["id"] for ticket in found]

    oldest_first = [
        ticket["id"]
        for ticket in sorted(records, key=lambda ticket: (ticket["created_at"], ticket["id"]))
    ]
    assert pages("open") == oldest_first
    for ticket in records:
        tickets.update(project.id, ticket["id"], UpdateTicket(stage_id="done"), actor)
    assert pages("done") == oldest_first[::-1]
    tickets.update_stages(
        project.id,
        UpdateTicketStages(
            stages=[{"id": "queued", "name": "Queued"}, {"id": "done", "name": "Done"}],
            initial_stage_id="queued",
            moves={"open": "queued", "in_progress": "queued", "review": "queued"},
        ),
        actor,
    )
    for ticket in records:
        tickets.update(project.id, ticket["id"], UpdateTicket(stage_id="queued"), actor)
    assert len(tickets.list(project.id, user_id="alice", stage_id="queued")["data"]) == 6
    for ticket in records:
        assert tickets.get(project.id, ticket["id"], user_id="alice")["stage_id"] == "queued"


def test_owner_filter_pages_only_that_owners_tickets(board):
    tickets, _, project = board
    actor = TicketActor("alice")
    mine = [
        tickets.create(project.id, CreateTicket(title=f"mine {index}"), actor)["id"]
        for index in range(3)
    ]
    tickets.create(project.id, CreateTicket(title="theirs"), actor, requested_by="bob")

    first = tickets.list(project.id, user_id="alice", stage_id="open", limit=2, owned_by="alice")
    rest = tickets.list(
        project.id,
        user_id="alice",
        stage_id="open",
        limit=2,
        after=first["last_id"],
        owned_by="alice",
    )
    paged = [ticket["id"] for ticket in first["data"] + rest["data"]]
    assert first["has_more"] and not rest["has_more"]
    # Same-second creations order by random id, so compare membership, not order.
    assert len(paged) == len(set(paged)) == 3 and set(paged) == set(mine)
    bobs = tickets.list(project.id, user_id="alice", owned_by="bob")["data"]
    assert [ticket["title"] for ticket in bobs] == ["theirs"]
    assert len(tickets.list(project.id, user_id="alice")["data"]) == 4


def test_project_delete_with_tickets_removes_ticket_history_only_when_asked(board, db_uri):
    tickets, projects, project = board
    actor = TicketActor("alice")
    first, second = [
        tickets.create(project.id, CreateTicket(title=title), actor) for title in ("A", "B")
    ]
    tickets.link_ticket(project.id, first["id"], second["id"], "attach", actor)
    worker = SqlAlchemyConversationStore(db_uri).create_conversation(project_id=project.id)
    tickets.link_session(project.id, first["id"], worker.id, "attach", actor)
    tickets.mark_seen(project.id, first["id"], MarkTicketSeen(seen_position=0), user_id="alice")
    other = projects.create(uuid4().hex, "Other", "alice")
    kept = tickets.create(other.id, CreateTicket(title="Kept"), actor)

    with pytest.raises(OmnigentError, match="cannot be deleted"):
        projects.delete(project.id, user_id="alice")
    assert projects.delete(project.id, user_id="alice", delete_tickets=True) is True

    assert projects.get(project.id, user_id="alice") is None
    # Only the other project's ticket and its creation event remain.
    remaining = {"project_tickets": 1, "project_ticket_events": 1}
    with get_or_create_engine(db_uri).connect() as connection:
        for table in (
            "project_tickets",
            "project_ticket_events",
            "project_ticket_sessions",
            "project_ticket_reads",
            "project_ticket_links",
        ):
            count = connection.exec_driver_sql(f"SELECT COUNT(*) FROM {table}").scalar()
            assert count == remaining.get(table, 0), table
    assert tickets.get(other.id, kept["id"], user_id="alice")["title"] == "Kept"


def test_reliability_loop_notes_are_agent_notes_that_never_wake_anyone(board):
    from omnigent.server.project_reliability import LOOP_AGENT_ID

    tickets, _, project = board
    ticket = tickets.create(project.id, CreateTicket(title="Waiting"), TicketActor("alice"))
    tickets.comment(
        project.id,
        ticket["id"],
        CommentOnTicket(text="Reliability check: woke the worker.", audience="agents"),
        TicketActor("alice", agent_id=LOOP_AGENT_ID),
    )
    pending = [
        event
        for event in tickets.project_pending_notifications(project.id)
        if event["kind"] == "comment"
    ]
    assert [(event["urgent"], event["agent_id"]) for event in pending] == [(False, LOOP_AGENT_ID)]


def test_a_routed_persons_comment_clears_needs_human_but_keeps_routing_to_the_asker(board):
    tickets, _, project = board
    worker = TicketActor("alice", uuid4().hex, uuid4().hex)
    owner = TicketActor("alice")
    ticket = tickets.create(project.id, CreateTicket(title="Decide"), worker)
    tickets.update(
        project.id,
        ticket["id"],
        UpdateTicket(labels=[{"key": "kind", "value": "ux"}, {"key": "needs-human"}]),
        worker,
    )
    # An agent's own comment leaves the ask open.
    tickets.comment(project.id, ticket["id"], CommentOnTicket(text="Ship A or B?"), worker)
    assert len(tickets.human_requests(user_id="alice")["data"]) == 1

    answered = tickets.comment(project.id, ticket["id"], CommentOnTicket(text="B"), owner)

    assert answered["labels"] == [{"key": "kind", "value": "ux"}]
    assert tickets.human_requests(user_id="alice")["data"] == []
    events = tickets.events(project.id, ticket["id"], user_id="alice")["data"]
    comment, cleared = events[-2], events[-1]
    assert comment["payload"]["cleared_needs_human"] is True
    assert cleared["payload"]["cleared_by_comment"] is True
    context = tickets.person_comment_context(project.id, ticket["id"], comment["position"])
    assert context["asker"] == worker.session_id
    assert context["completed"] is False
    assert context["in_review"] is False
    # The default board's Review stage routes a person's comment there to the Reviewer.
    tickets.update(project.id, ticket["id"], UpdateTicket(stage_id="review"), owner)
    reviewing = tickets.comment(project.id, ticket["id"], CommentOnTicket(text="Looks off"), owner)
    position = tickets.events(project.id, reviewing["id"], user_id="alice")["data"][-1]["position"]
    assert tickets.person_comment_context(project.id, ticket["id"], position)["in_review"] is True
    done = default_ticket_stages().stages[-1].id
    tickets.update(project.id, ticket["id"], UpdateTicket(stage_id=done), owner)
    later = tickets.comment(project.id, ticket["id"], CommentOnTicket(text="One more fix"), owner)
    position = tickets.events(project.id, later["id"], user_id="alice")["data"][-1]["position"]
    assert tickets.person_comment_context(project.id, ticket["id"], position)["completed"] is True

    # A person's follow-up on an ask they raised themselves doesn't clear it.
    tickets.update(
        project.id,
        ticket["id"],
        UpdateTicket(labels=[{"key": "needs-human"}], comment="Asking the team"),
        owner,
    )
    tickets.comment(project.id, ticket["id"], CommentOnTicket(text="Any news?"), owner)
    assert tickets.get(project.id, ticket["id"], user_id="alice")["labels"] == [
        {"key": "needs-human"}
    ]


def test_a_persons_sign_off_label_answers_the_ask_but_an_agents_does_not(board):
    tickets, _, project = board
    worker = TicketActor("alice", uuid4().hex, uuid4().hex)
    owner = TicketActor("alice")
    ticket = tickets.create(project.id, CreateTicket(title="Risky"), worker)
    asked = [{"key": "risk", "value": "auth"}, {"key": "needs-human"}]
    tickets.update(project.id, ticket["id"], UpdateTicket(labels=asked), worker)

    # An agent adding a sign-off (the route refuses it; the store still mustn't treat it
    # as an answer) leaves the ask open.
    tickets.update(
        project.id, ticket["id"], UpdateTicket(labels=[*asked, {"key": "push-ok"}]), worker
    )
    assert len(tickets.human_requests(user_id="alice")["data"]) == 1

    # The owner removes needs-human themselves while adding risk-ok: the asker is still found.
    signed = tickets.update(
        project.id,
        ticket["id"],
        UpdateTicket(labels=[asked[0], {"key": "push-ok"}, {"key": "risk-ok"}]),
        owner,
    )
    assert {label["key"] for label in signed["labels"]} == {"risk", "push-ok", "risk-ok"}
    event = tickets.events(project.id, ticket["id"], user_id="alice")["data"][-1]
    assert event["payload"]["gate_labels_added"] == ["risk-ok"]
    assert event["payload"]["answered_ask"] is True
    assert "cleared_by_label" not in event["payload"]
    context = tickets.person_comment_context(project.id, ticket["id"], event["position"])
    assert context["asker"] == worker.session_id
    assert tickets.human_requests(user_id="alice")["data"] == []


def test_each_requested_sign_off_is_given_independently(board, db_uri):
    tickets, projects, project = board
    projects.update(project.id, user_id="alice", config={"product_approvers": ["carol"]})
    projects.add_share(project.id, "carol", user_id="alice")
    worker = TicketActor("alice", uuid4().hex, uuid4().hex)
    owner, approver = TicketActor("alice"), TicketActor("carol")

    def offers(ticket_id: str, viewer: str) -> list[str]:
        from types import SimpleNamespace

        from omnigent.server.product_approval import sign_offs_for

        read = tickets.get(project.id, ticket_id, user_id="alice")
        config = projects.get(project.id, user_id="alice").config
        routing = SimpleNamespace(user_id="alice", config=config)
        return [offer["key"] for offer in sign_offs_for(routing, read, viewer)]

    def labels_of(ticket_id: str) -> set[str]:
        return {
            label["key"] for label in tickets.get(project.id, ticket_id, user_id="alice")["labels"]
        }

    # Bob's risky feature asks for both risk-ok (the owner's) and product-ok (approvers').
    asked = [{"key": "kind", "value": "feature"}, {"key": "risk", "value": "auth"}]
    ticket = tickets.create(
        project.id, CreateTicket(title="Both", labels=asked), worker, requested_by="bob"
    )["id"]
    tickets.update(project.id, ticket, UpdateTicket(add_labels=[{"key": "needs-human"}]), worker)
    assert offers(ticket, "alice") == ["risk-ok", "product-ok"]

    # Giving risk-ok keeps the ask, and product-ok is still offered.
    tickets.update(project.id, ticket, UpdateTicket(add_labels=[{"key": "risk-ok"}]), owner)
    event = tickets.events(project.id, ticket, user_id="alice")["data"][-1]
    assert event["payload"]["gate_labels_added"] == ["risk-ok"]
    assert "answered_ask" not in event["payload"]
    assert "needs-human" in labels_of(ticket)
    assert offers(ticket, "alice") == ["product-ok"]
    assert len(tickets.human_requests(user_id="alice")["data"]) == 1

    # The last requested sign-off answers the ask.
    tickets.update(project.id, ticket, UpdateTicket(add_labels=[{"key": "product-ok"}]), owner)
    event = tickets.events(project.id, ticket, user_id="alice")["data"][-2]
    assert event["payload"]["gate_labels_added"] == ["product-ok"]
    assert event["payload"]["answered_ask"] is True
    assert "needs-human" not in labels_of(ticket)
    assert tickets.human_requests(user_id="alice")["data"] == []

    # An approver's product-ok, given first, leaves risk-ok offered to the owner and to
    # that approver (who may give it on any ticket).
    other = tickets.create(
        project.id, CreateTicket(title="Approver first", labels=asked), worker, requested_by="bob"
    )["id"]
    tickets.update(project.id, other, UpdateTicket(add_labels=[{"key": "needs-human"}]), worker)
    tickets.update(project.id, other, UpdateTicket(add_labels=[{"key": "product-ok"}]), approver)
    assert "needs-human" in labels_of(other)
    assert offers(other, "alice") == ["risk-ok"] and offers(other, "carol") == ["risk-ok"]
    assert len(tickets.human_requests(user_id="alice")["data"]) == 1


def test_concurrent_single_label_changes_both_survive(board):
    import threading

    tickets, _, project = board
    owner = TicketActor("alice")
    ticket = tickets.create(
        project.id, CreateTicket(title="Race", labels=[{"key": "kind", "value": "fix"}]), owner
    )
    start = threading.Barrier(2)

    def add(key: str) -> None:
        start.wait()
        tickets.update(project.id, ticket["id"], UpdateTicket(add_labels=[{"key": key}]), owner)

    threads = [threading.Thread(target=add, args=(key,)) for key in ("approved", "risk-ok")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    keys = {
        label["key"] for label in tickets.get(project.id, ticket["id"], user_id="alice")["labels"]
    }
    assert keys == {"kind", "approved", "risk-ok"}

    # Removing one key and replacing another by key leave every other label alone.
    after = tickets.update(
        project.id,
        ticket["id"],
        UpdateTicket(add_labels=[{"key": "kind", "value": "ux"}], remove_labels=["approved"]),
        owner,
    )
    assert after["labels"] == [{"key": "kind", "value": "ux"}, {"key": "risk-ok"}]
    # A full stale list still replaces everything, which is why the board sends changes.
    stale = tickets.update(
        project.id, ticket["id"], UpdateTicket(labels=[{"key": "kind", "value": "ux"}]), owner
    )
    assert stale["labels"] == [{"key": "kind", "value": "ux"}]


def test_label_changes_are_validated():
    import pytest

    with pytest.raises(ValidationError, match="not both"):
        UpdateTicket(labels=[], add_labels=[{"key": "a"}])
    with pytest.raises(ValidationError, match="both added and removed"):
        UpdateTicket(add_labels=[{"key": "a"}], remove_labels=["a"])
    with pytest.raises(ValidationError, match="unique"):
        UpdateTicket(add_labels=[{"key": "a"}, {"key": "a", "value": "b"}])
    full = [{"key": f"k{index}"} for index in range(20)]
    with pytest.raises(ValueError, match="at most 20"):
        UpdateTicket(add_labels=[{"key": "one-more"}]).labels_after(full)
    assert UpdateTicket(title="t").labels_after(full) is None


def test_a_ticket_says_who_its_open_ask_waits_on_until_it_is_answered(board):
    tickets, _, project = board
    worker = TicketActor("alice", uuid4().hex, uuid4().hex)
    ticket = tickets.create(project.id, CreateTicket(title="Decide"), worker)
    assert tickets.get(project.id, ticket["id"], user_id="alice")["waiting_on"] is None
    tickets.update(
        project.id,
        ticket["id"],
        UpdateTicket(labels=[{"key": "needs-human"}], comment="Weekly digest, yes or no?"),
        worker,
    )
    waiting = tickets.get(project.id, ticket["id"], user_id="alice")["waiting_on"]
    assert {key: waiting[key] for key in ("reason", "responders", "raised_by_user_id")} == {
        "reason": "owner",
        "responders": ["alice"],
        "raised_by_user_id": None,
    }
    # What the ticket's decision box shows: the asker's question, where and when it was raised.
    assert waiting["question"] == "Weekly digest, yes or no?"
    assert waiting["raised_by_session_id"] == worker.session_id
    assert isinstance(waiting["ask_position"], int) and waiting["raised_at"] > 0
    assert tickets.list(project.id, user_id="alice")["data"][0]["waiting_on"] == waiting

    tickets.comment(project.id, ticket["id"], CommentOnTicket(text="B"), TicketActor("alice"))

    assert tickets.list(project.id, user_id="alice")["data"][0]["waiting_on"] is None


def test_list_keeps_the_latest_human_comment_across_later_moves_and_label_edits(board):
    tickets, _, project = board
    person = TicketActor("alice")
    worker = TicketActor("alice", uuid4().hex, uuid4().hex)
    ticket = tickets.create(project.id, CreateTicket(title="Card"), worker)
    untouched = tickets.create(project.id, CreateTicket(title="Quiet"), worker)

    def latest(ticket_id):
        rows = tickets.list(project.id, user_id="alice")["data"]
        return next(row for row in rows if row["id"] == ticket_id)

    assert latest(untouched["id"])["latest_comment"] is None
    tickets.comment(project.id, ticket["id"], CommentOnTicket(text="Ship it Friday"), person)
    shown = latest(ticket["id"])["latest_comment"]
    assert shown["text"] == "Ship it Friday" and shown["by_person"] is True
    assert shown["user_id"] == "alice" and shown["session_id"] is None
    assert shown["created_at"] > 0 and shown["position"] == 1

    # A worker's agent note, a stage move and a label edit don't replace it.
    tickets.comment(project.id, ticket["id"], CommentOnTicket(text="ran tsc"), worker)
    tickets.update(project.id, ticket["id"], UpdateTicket(stage_id="in_progress"), worker)
    tickets.update(project.id, ticket["id"], UpdateTicket(labels=[{"key": "kind"}]), worker)
    row = latest(ticket["id"])
    assert row["latest_update"] != "Ship it Friday"
    assert row["latest_comment"]["text"] == "Ship it Friday"

    # A worker's human-audience comment is the newest one for the human.
    tickets.comment(
        project.id,
        ticket["id"],
        CommentOnTicket(text="Which date works?", audience="human"),
        worker,
    )
    shown = latest(ticket["id"])["latest_comment"]
    assert shown["text"] == "Which date works?" and shown["by_person"] is False
    assert shown["session_id"] == worker.session_id


def test_an_askers_later_agent_note_does_not_replace_the_question(board):
    tickets, _, project = board
    worker = TicketActor("alice", uuid4().hex, uuid4().hex)
    ticket = tickets.create(project.id, CreateTicket(title="Decide"), worker)
    tickets.update(
        project.id,
        ticket["id"],
        UpdateTicket(labels=[{"key": "needs-human"}], comment="Ship on Friday or Monday?"),
        worker,
    )

    def shown():
        waiting = tickets.get(project.id, ticket["id"], user_id="alice")["waiting_on"]
        inbox = tickets.human_requests(user_id="alice")["data"]
        return waiting["question"], [item["question"] for item in inbox]

    asked = tickets.get(project.id, ticket["id"], user_id="alice")["waiting_on"]["ask_position"]
    tickets.comment(
        project.id,
        ticket["id"],
        CommentOnTicket(text="ran the targeted tests", audience="agents"),
        worker,
    )
    # The decision box and the Inbox card keep the real question and its anchor.
    assert shown() == ("Ship on Friday or Monday?", ["Ship on Friday or Monday?"])
    assert (
        tickets.get(project.id, ticket["id"], user_id="alice")["waiting_on"]["ask_position"]
        == asked
    )

    tickets.comment(
        project.id,
        ticket["id"],
        CommentOnTicket(text="Update: Monday is safer. Friday or Monday?", audience="human"),
        worker,
    )
    restated = "Update: Monday is safer. Friday or Monday?"
    assert shown() == (restated, [restated])


def test_an_askers_later_note_that_defaulted_to_the_human_does_not_replace_the_question(board):
    tickets, _, project = board
    worker = TicketActor("alice", uuid4().hex, uuid4().hex)
    ticket = tickets.create(project.id, CreateTicket(title="Decide"), worker)
    tickets.update(
        project.id,
        ticket["id"],
        UpdateTicket(labels=[{"key": "needs-human", "value": "Ship day?"}], comment="Friday?"),
        worker,
    )

    def waiting():
        return tickets.get(project.id, ticket["id"], user_id="alice")["waiting_on"]

    asked = waiting()["ask_position"]
    # While its own ask is open the worker's notes default to the human, but they only
    # report progress: neither a plain comment nor one with an attachment is the question.
    note = tickets.comment(
        project.id, ticket["id"], CommentOnTicket(text="attached verification log"), worker
    )
    assert note["latest_update"] == "attached verification log"
    tickets.comment(
        project.id,
        ticket["id"],
        CommentOnTicket(
            text="screenshot", outputs=[{"type": "link", "url": "https://example.com/log"}]
        ),
        worker,
    )
    tickets.update(project.id, ticket["id"], UpdateTicket(comment="ran tsc"), worker)
    assert (waiting()["question"], waiting()["ask_position"]) == ("Friday?", asked)

    # Changing the needs-human question re-anchors it on the comment sent with the change.
    tickets.update(
        project.id,
        ticket["id"],
        UpdateTicket(
            labels=[{"key": "needs-human", "value": "Ship day, given the freeze?"}],
            comment="Monday, given the freeze?",
        ),
        worker,
    )
    assert waiting()["question"] == "Monday, given the freeze?"
    assert waiting()["ask_position"] > asked


def test_an_asks_question_ignores_an_earlier_resolved_ask(board):
    tickets, _, project = board
    worker = TicketActor("alice", uuid4().hex, uuid4().hex)
    ticket = tickets.create(project.id, CreateTicket(title="Decide"), worker)
    # A question posted just before the label is the ask's question.
    tickets.comment(
        project.id,
        ticket["id"],
        CommentOnTicket(text="Old: which region?", audience="human"),
        worker,
    )
    tickets.update(project.id, ticket["id"], UpdateTicket(labels=[{"key": "needs-human"}]), worker)
    waiting = tickets.get(project.id, ticket["id"], user_id="alice")["waiting_on"]
    assert waiting["question"] == "Old: which region?"

    # That ask resolves; a new one is raised with the comment left as an agent note.
    tickets.update(project.id, ticket["id"], UpdateTicket(labels=[]), worker)
    tickets.update(
        project.id,
        ticket["id"],
        UpdateTicket(
            labels=[{"key": "needs-human"}],
            comment="New: OK to drop the cache?",
            audience="agents",
        ),
        worker,
    )
    waiting = tickets.get(project.id, ticket["id"], user_id="alice")["waiting_on"]
    assert waiting["question"] == "New: OK to drop the cache?"
    inbox = tickets.human_requests(user_id="alice")["data"]
    assert [item["question"] for item in inbox] == ["New: OK to drop the cache?"]


def test_unseen_activity_reuses_an_unchanged_ask_history_and_refreshes_a_changed_one(
    board, monkeypatch
):
    """A ticket's ask spans are replayed once per event position, with the same answers."""
    from omnigent.stores import project_ticket_store as store_module

    tickets, _, project = board
    agent = TicketActor("alice", uuid4().hex, uuid4().hex)
    ticket = tickets.create(project.id, CreateTicket(title="Asks"), agent)
    tickets.update(
        project.id,
        ticket["id"],
        UpdateTicket(labels=[{"key": "needs-human", "value": "Pick one"}]),
        agent,
    )
    # An agent note posted while its own session's ask is open is for the human.
    tickets.comment(
        project.id, ticket["id"], CommentOnTicket(text="Waiting on you", audience="agents"), agent
    )
    replays: list[int] = []
    real = store_module._human_asks
    monkeypatch.setattr(store_module, "_human_asks", lambda rows: replays.append(1) or real(rows))
    first = tickets.unseen_activity(project.id, [ticket["id"]], user_id="alice")
    assert first[ticket["id"]]["new_comment_count"] == 1
    again = tickets.unseen_activity(project.id, [ticket["id"]], user_id="alice")
    assert again == first
    assert len(replays) == 1
    # Closing the ask is a new event: the history is replayed, and a note after it isn't.
    tickets.update(project.id, ticket["id"], UpdateTicket(labels=[]), agent)
    tickets.comment(
        project.id, ticket["id"], CommentOnTicket(text="Moving on", audience="agents"), agent
    )
    after = tickets.unseen_activity(project.id, [ticket["id"]], user_id="alice")
    assert after[ticket["id"]]["new_comment_count"] == 1
    assert len(replays) == 2


def test_activity_sessions_reuse_one_statement_per_page_size(board):
    """Pages of the same size share one built statement and still get their own sessions."""
    tickets, _, project = board
    actor = TicketActor("alice")
    made = [tickets.create(project.id, CreateTicket(title=f"T{n}"), actor) for n in range(4)]
    linked = {ticket["id"]: uuid4().hex for ticket in made}
    for ticket_id, session_id in linked.items():
        tickets.link_session(project.id, ticket_id, session_id, "attach", actor)
    pairs = [[made[0]["id"], made[1]["id"]], [made[2]["id"], made[3]["id"]]]
    results = [tickets.activity_sessions(project.id, ids, user_id="alice") for ids in pairs]
    for ids, result in zip(pairs, results, strict=True):
        assert {ticket_id: result[ticket_id].session_ids for ticket_id in ids} == {
            ticket_id: [linked[ticket_id]] for ticket_id in ids
        }
    assert project_ticket_store._activity_sessions_statement(2) is (
        project_ticket_store._activity_sessions_statement(2)
    )


def test_unseen_activity_reads_each_comments_payload_once(board, monkeypatch):
    """Unread counts decode a comment's payload the first time only, with the same answers."""
    from omnigent.stores import project_ticket_store as store_module

    tickets, projects, project = board
    projects.add_share(project.id, "bob", user_id="alice")
    person = TicketActor("bob")
    worker = TicketActor("alice", uuid4().hex, uuid4().hex)
    ticket = tickets.create(project.id, CreateTicket(title="Long"), person)
    # A long history: people's comments count, worker notes don't, a worker's note to the
    # human does.
    for n in range(120):
        tickets.comment(project.id, ticket["id"], CommentOnTicket(text=f"person {n}"), person)
        tickets.comment(project.id, ticket["id"], CommentOnTicket(text=f"note {n}"), worker)
    for n in range(5):
        tickets.comment(
            project.id,
            ticket["id"],
            CommentOnTicket(text=f"for you {n}", audience="human"),
            worker,
        )
    decoded: list[int] = []
    real = store_module._stated_audience
    monkeypatch.setattr(
        store_module, "_stated_audience", lambda payload: decoded.append(1) or real(payload)
    )
    first = tickets.unseen_activity(project.id, [ticket["id"]], user_id="alice")
    assert first[ticket["id"]]["new_comment_count"] == 125
    assert len(decoded) == 245
    again = tickets.unseen_activity(project.id, [ticket["id"]], user_id="alice")
    assert again == first
    assert len(decoded) == 245
    # A new comment is the only payload read next time.
    tickets.comment(project.id, ticket["id"], CommentOnTicket(text="one more"), person)
    later = tickets.unseen_activity(project.id, [ticket["id"]], user_id="alice")
    assert later[ticket["id"]]["new_comment_count"] == 126
    assert len(decoded) == 246


def test_unseen_counts_reread_only_what_changed_and_match_a_fresh_count(board, monkeypatch):
    """Each viewer's kept counts are reused until their ticket or marker moves, exactly."""
    from omnigent.stores import project_ticket_store as store_module

    tickets, projects, project = board
    projects.add_share(project.id, "bob", user_id="alice")
    person = TicketActor("bob")
    worker = TicketActor("alice", uuid4().hex, uuid4().hex)
    busy = tickets.create(project.id, CreateTicket(title="Busy"), person)
    quiet = tickets.create(project.id, CreateTicket(title="Quiet"), person)
    for n in range(30):
        tickets.comment(project.id, busy["id"], CommentOnTicket(text=f"person {n}"), person)
        tickets.comment(project.id, busy["id"], CommentOnTicket(text=f"note {n}"), worker)
    tickets.comment(project.id, quiet["id"], CommentOnTicket(text="hello"), person)
    ids = [busy["id"], quiet["id"]]
    read_rows: list[int] = []
    real = ProjectTicketStore._stated_audiences
    monkeypatch.setattr(
        ProjectTicketStore,
        "_stated_audiences",
        staticmethod(
            lambda session, project, event_ids: (
                read_rows.append(len(event_ids)) or real(session, project, event_ids)
            )
        ),
    )

    def counts(user_id):
        kept = tickets.unseen_activity(project.id, ids, user_id=user_id)
        store_module._unseen_counts.clear()
        assert tickets.unseen_activity(project.id, ids, user_id=user_id) == kept
        return {ticket_id: kept[ticket_id]["new_comment_count"] for ticket_id in ids}

    # Warm each viewer's kept counts, then nothing changed: no comment is read again.
    tickets.unseen_activity(project.id, ids, user_id="alice")
    tickets.unseen_activity(project.id, ids, user_id="bob")
    read_rows.clear()
    assert (
        tickets.unseen_activity(project.id, ids, user_id="alice")[busy["id"]]["new_comment_count"]
        == 30
    )
    assert read_rows == []
    # A new comment: only it is read, for the viewer who hadn't seen it.
    tickets.comment(project.id, busy["id"], CommentOnTicket(text="one more"), person)
    assert (
        tickets.unseen_activity(project.id, ids, user_id="alice")[busy["id"]]["new_comment_count"]
        == 31
    )
    assert read_rows == [1]
    # An agent note while its session's ask is open counts too, read on its own.
    tickets.update(
        project.id,
        busy["id"],
        UpdateTicket(labels=[{"key": "needs-human", "value": "Pick one"}]),
        worker,
    )
    tickets.comment(
        project.id, busy["id"], CommentOnTicket(text="waiting", audience="agents"), worker
    )
    read_rows.clear()
    assert counts("alice") == {busy["id"]: 32, quiet["id"]: 1}
    assert read_rows[0] == 1
    # Bob wrote the people's comments: he sees only the worker's notes for him.
    assert counts("bob") == {busy["id"]: 1, quiet["id"]: 0}
    # Moving Alice's marker recounts that ticket from the marker on.
    tickets.mark_seen(
        project.id, busy["id"], MarkTicketSeen(seen_position=10_000), user_id="alice"
    )
    assert counts("alice") == {busy["id"]: 0, quiet["id"]: 1}
    assert counts("bob") == {busy["id"]: 1, quiet["id"]: 0}


def test_a_comment_committed_mid_read_is_counted_once(board, db_uri, monkeypatch):
    """A comment landing between the stamp read and the comment read isn't counted twice."""
    from omnigent.stores import project_ticket_store as store_module

    tickets, projects, project = board
    projects.add_share(project.id, "bob", user_id="alice")
    person = TicketActor("bob")
    ticket = tickets.create(project.id, CreateTicket(title="Busy"), person)
    tickets.comment(project.id, ticket["id"], CommentOnTicket(text="first"), person)
    ids = [ticket["id"]]
    assert (
        tickets.unseen_activity(project.id, ids, user_id="alice")[ticket["id"]][
            "new_comment_count"
        ]
        == 1
    )
    tickets.comment(project.id, ticket["id"], CommentOnTicket(text="second"), person)
    other_writer = ProjectTicketStore(db_uri)
    real = ProjectTicketStore._kept_unseen_counts
    landed: list[bool] = []

    def commit_mid_read(*args):
        if not landed:
            landed.append(True)
            other_writer.comment(project.id, ticket["id"], CommentOnTicket(text="mid"), person)
        return real(*args)

    monkeypatch.setattr(ProjectTicketStore, "_kept_unseen_counts", staticmethod(commit_mid_read))
    first = tickets.unseen_activity(project.id, ids, user_id="alice")[ticket["id"]]
    following = tickets.unseen_activity(project.id, ids, user_id="alice")[ticket["id"]]
    store_module._unseen_counts.clear()
    fresh = tickets.unseen_activity(project.id, ids, user_id="alice")[ticket["id"]]
    assert landed == [True]
    # The read that raced the comment counts up to its stamp; the next one adds it once.
    assert first["new_comment_count"] == 2
    assert following == fresh
    assert fresh["new_comment_count"] == 3


def test_only_a_comments_own_audience_is_kept_not_the_author_fallback():
    """Comments without an audience of their own are judged by author on every read."""
    from omnigent.stores import project_ticket_store as store_module

    assert store_module._stated_audience({"audience": "human"}) == "human"
    assert store_module._stated_audience({"audience": "agents"}) == "agents"
    assert store_module._stated_audience({"audience": "elsewhere"}) is None
    assert store_module._stated_audience({"text": "legacy comment"}) is None


def _count_lane_builds(monkeypatch) -> list[int]:
    builds: list[int] = []
    real = ProjectTicketStore._stage_rows

    def counted(self, *args, **kwargs):
        builds.append(1)
        return real(self, *args, **kwargs)

    monkeypatch.setattr(ProjectTicketStore, "_stage_rows", counted)
    return builds


def test_members_share_one_lane_build_until_a_ticket_write(board, monkeypatch):
    """One build serves every member; a write, a removed member and per-viewer marks stay exact."""
    tickets, projects, project = board
    projects.add_share(project.id, "carol", user_id="alice")
    alice, carol = TicketActor("alice"), TicketActor("carol")
    first = tickets.create(project.id, CreateTicket(title="One"), alice)
    tickets.comment(project.id, first["id"], CommentOnTicket(text="From Alice"), alice)
    builds = _count_lane_builds(monkeypatch)

    owner_page = tickets.list(project.id, user_id="alice")
    member_page = tickets.list(project.id, user_id="carol")
    assert member_page == owner_page and len(builds) == 1
    # Each viewer's seen marks are their own, read beside the shared page.
    unseen = {
        who: tickets.unseen_activity(project.id, [first["id"]], user_id=who)[first["id"]]
        for who in ("alice", "carol")
    }
    assert unseen["alice"]["new_comment_count"] == 0
    assert unseen["carol"]["new_comment_count"] == 1
    # A caller annotating its copy, as the route does, changes nobody else's.
    member_page["data"][0]["agents"] = ["mine"]
    member_page["data"].clear()
    assert "agents" not in tickets.list(project.id, user_id="alice")["data"][0]
    assert len(builds) == 1

    # A comment is a ticket write: the next read is rebuilt and shows it.
    tickets.comment(project.id, first["id"], CommentOnTicket(text="From Carol"), carol)
    rebuilt = tickets.list(project.id, user_id="alice")
    assert len(builds) == 2
    assert rebuilt["data"][0]["latest_comment"]["text"] == "From Carol"

    # A member removed from the project is refused at once, though the page is kept.
    projects.remove_share(project.id, "carol", user_id="alice")
    with pytest.raises(OmnigentError):
        tickets.list(project.id, user_id="carol")
    assert tickets.list(project.id, user_id="alice") == rebuilt and len(builds) == 2


def test_members_whose_lanes_went_stale_together_share_one_build(board, monkeypatch):
    """Reads that miss together, as every member's does after a write, run one build."""
    import threading
    import time

    tickets, projects, project = board
    projects.add_share(project.id, "carol", user_id="alice")
    tickets.create(project.id, CreateTicket(title="One"), TicketActor("alice"))
    builds: list[int] = []
    real = ProjectTicketStore._stage_rows

    def held(self, *args, **kwargs):
        builds.append(1)
        # The first build stays open until the other member's read waits on it.
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not any(
            flight.waiters for flight in project_ticket_store._lane_flights._running.values()
        ):
            threading.Event().wait(0.01)
        return real(self, *args, **kwargs)

    monkeypatch.setattr(ProjectTicketStore, "_stage_rows", held)
    pages: dict[str, dict] = {}
    readers = [
        threading.Thread(
            target=lambda who=who: pages.__setitem__(who, tickets.list(project.id, user_id=who))
        )
        for who in ("alice", "carol")
    ]
    for reader in readers:
        reader.start()
    for reader in readers:
        reader.join()
    assert len(builds) == 1
    assert pages["alice"] == pages["carol"]
    # Each member gets a copy to annotate.
    pages["carol"]["data"][0]["agents"] = ["mine"]
    assert "agents" not in pages["alice"]["data"][0]
    assert "agents" not in tickets.list(project.id, user_id="alice")["data"][0]


def test_a_lane_built_across_a_write_or_past_its_time_limit_is_read_again(board, monkeypatch):
    tickets, _, project = board
    owner = TicketActor("alice")
    tickets.create(project.id, CreateTicket(title="One"), owner)
    builds = _count_lane_builds(monkeypatch)
    real = project_ticket_store._ticket_version
    calls: list[int] = []

    def write_during_first_build(workspace_id, project_id):
        version = real(workspace_id, project_id)
        if not calls:
            # Another request's write commits after this read took its version.
            project_ticket_store._bump_ticket_version(workspace_id, project_id)
        calls.append(version)
        return version

    monkeypatch.setattr(project_ticket_store, "_ticket_version", write_during_first_build)
    tickets.list(project.id, user_id="alice")
    tickets.list(project.id, user_id="alice")
    assert len(builds) == 2  # the first build wasn't kept
    tickets.list(project.id, user_id="alice")
    assert len(builds) == 2  # the second was

    later = time.monotonic() + project_ticket_store._LANE_BUILD_TTL_S + 1
    monkeypatch.setattr(project_ticket_store.time, "monotonic", lambda: later)
    tickets.list(project.id, user_id="alice")
    assert len(builds) == 3


def test_owner_filtered_and_dated_lanes_are_kept_apart(board, monkeypatch):
    tickets, projects, project = board
    projects.add_share(project.id, "carol", user_id="alice")
    tickets.create(project.id, CreateTicket(title="Alice's"), TicketActor("alice"))
    tickets.create(project.id, CreateTicket(title="Carol's"), TicketActor("carol"))
    builds = _count_lane_builds(monkeypatch)

    titles = {
        who: [t["title"] for t in tickets.list(project.id, user_id=who, owned_by=who)["data"]]
        for who in ("alice", "carol")
    }
    assert titles == {"alice": ["Alice's"], "carol": ["Carol's"]} and len(builds) == 2
    # A dated read isn't kept, since its window moves with every call.
    tickets.list(project.id, user_id="alice", updated_since=0)
    tickets.list(project.id, user_id="alice", updated_since=0)
    assert len(builds) == 4
