"""Ticket numbers: shared by a workspace's projects, given out in order, never reused.

The migration that adds them is covered in ``tests/db/test_migration_project_ticket_numbers.py``.
"""

from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
from sqlalchemy import update

from omnigent.db.db_models import SqlProjectTicket, workspace_scope
from omnigent.db.utils import get_or_create_engine
from omnigent.entities.project_ticket import (
    CommentOnTicket,
    CreateTicket,
    TicketActor,
    parse_ticket_number,
    ticket_number_ref,
)
from omnigent.errors import OmnigentError
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from omnigent.stores.project_ticket_store import ProjectTicketStore

ALICE = TicketActor("alice")


@pytest.fixture
def board(db_uri):
    projects = SqlAlchemyProjectStore(db_uri)
    return ProjectTicketStore(db_uri), projects, projects.create(uuid4().hex, "Board", "alice")


def _create(tickets, project_id, title="Work"):
    return tickets.create(project_id, CreateTicket(title=title), ALICE)


def test_ticket_references_parse_in_every_written_form():
    assert ticket_number_ref(412) == "T-412"
    for written in ("T-412", "t-412", "T412", "#412", "412", " 412 "):
        assert parse_ticket_number(written) == 412, written
    # A hex ID, a zero, a negative, text and an oversized number aren't references.
    for other in (uuid4().hex, "0", "T-0", "-412", "T-", "ticket 412", "1" * 16, ""):
        assert parse_ticket_number(other) is None, other


def test_numbers_are_shared_by_projects_in_order_and_never_reused(board):
    tickets, projects, project = board
    other = projects.create(uuid4().hex, "Other", "alice")
    numbers = [
        _create(tickets, project_id)["number"] for project_id in (project.id, other.id, project.id)
    ]
    assert numbers == [1, 2, 3]
    listed = tickets.list(other.id, user_id="alice")["data"]
    assert [ticket["number"] for ticket in listed] == [2]

    # Deleting the project holding the highest number doesn't give that number out again.
    dropped = projects.create(uuid4().hex, "Dropped", "alice")
    assert _create(tickets, dropped.id)["number"] == 4
    assert projects.delete(dropped.id, user_id="alice", delete_tickets=True) is True
    assert _create(tickets, project.id)["number"] == 5

    # Another workspace keeps its own sequence.
    with workspace_scope(9):
        elsewhere = projects.create(uuid4().hex, "Elsewhere", "alice")
        assert _create(tickets, elsewhere.id)["number"] == 1
    assert _create(tickets, other.id)["number"] == 6


def test_concurrent_creates_get_distinct_numbers(board):
    tickets, _, project = board
    with ThreadPoolExecutor(max_workers=8) as pool:
        created = list(
            pool.map(lambda index: _create(tickets, project.id, f"T{index}"), range(16))
        )
    assert sorted(ticket["number"] for ticket in created) == list(range(1, 17))


def test_lookup_by_number_needs_access_to_the_project(board):
    tickets, projects, project = board
    ticket = _create(tickets, project.id)
    other = projects.create(uuid4().hex, "Other", "alice")
    found = {"id": ticket["id"], "project_id": project.id, "number": 1}
    assert tickets.resolve_number(1, user_id="alice") == found
    assert tickets.resolve_number(1, user_id="alice", project_id=project.id) == found
    # Someone without the project, another board, and an unused number all read as missing.
    for kwargs in ({"user_id": "bob"}, {"user_id": "alice", "project_id": other.id}):
        with pytest.raises(OmnigentError, match="Ticket not found"):
            tickets.resolve_number(1, **kwargs)
    with pytest.raises(OmnigentError, match="Ticket not found"):
        tickets.resolve_number(2, user_id="alice")
    with workspace_scope(9), pytest.raises(OmnigentError, match="Ticket not found"):
        tickets.resolve_number(1, user_id="alice")


def test_search_finds_a_ticket_by_number_beyond_the_scanned_slice(board):
    tickets, _, project = board
    oldest, middle, newest = [_create(tickets, project.id, f"Work {index}") for index in range(3)]

    # The scan reads only the newest ticket, but the number finds the oldest.
    page = tickets.search(project.id, "T-1", user_id="alice", scan_limit=1)
    assert [row["id"] for row in page["data"]] == [oldest["id"]]
    assert page["data"][0]["match"] == {"field": "number", "snippet": ""}
    page = tickets.search(project.id, "#3", user_id="alice")
    assert [row["id"] for row in page["data"]] == [newest["id"]]
    # A bare number also matches text (and ID prefixes), after the ticket it numbers.
    page = tickets.search(project.id, "2", user_id="alice")
    hits = [(row["id"], row["match"]["field"]) for row in page["data"]]
    assert hits[0] == (middle["id"], "number") and (newest["id"], "title") in hits
    # Later pages don't repeat the numbered ticket.
    seen, after = [], None
    while True:
        page = tickets.search(project.id, "1", user_id="alice", after=after, limit=1, scan_limit=1)
        seen += [row["id"] for row in page["data"]]
        if not page["has_more"]:
            break
        after = page["last_id"]
    assert seen[0] == oldest["id"] and middle["id"] in seen
    assert len(seen) == len(set(seen))


def test_a_ticket_an_older_server_created_is_numbered_on_its_next_write(board, db_uri):
    tickets, _, project = board
    first = _create(tickets, project.id)
    unnumbered = _create(tickets, project.id)
    with get_or_create_engine(db_uri).begin() as connection:
        connection.execute(
            update(SqlProjectTicket)
            .where(SqlProjectTicket.id == unnumbered["id"])
            .values(number=None)
        )
    assert tickets.get(project.id, unnumbered["id"], user_id="alice")["number"] is None
    assert _create(tickets, project.id)["number"] == 3
    tickets.comment(project.id, unnumbered["id"], CommentOnTicket(text="Still here"), ALICE)
    assert tickets.get(project.id, unnumbered["id"], user_id="alice")["number"] == 4
    assert tickets.get(project.id, first["id"], user_id="alice")["number"] == 1
