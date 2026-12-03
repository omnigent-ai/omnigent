"""Reading a board's tickets stage by stage, past one page and up to a cap."""

from __future__ import annotations

from uuid import uuid4

from omnigent.entities.project_ticket import CreateTicket, TicketActor, UpdateTicket
from omnigent.server.project_ticket_pages import board_stages, tickets_in_stages
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from omnigent.stores.project_ticket_store import ProjectTicketStore


async def test_stages_are_read_in_order_past_one_page_and_counted_past_the_cap(db_uri) -> None:
    projects = SqlAlchemyProjectStore(db_uri)
    tickets = ProjectTicketStore(db_uri)
    project = projects.create(uuid4().hex, "Board", "alice")
    owner = TicketActor("alice")
    titles: dict[str, list[str]] = {"in_progress": [], "review": [], "done": []}
    for stage_id, count in (("in_progress", 5), ("review", 3), ("done", 2)):
        for number in range(count):
            title = f"{stage_id} {number}"
            ticket = tickets.create(project.id, CreateTicket(title=title), owner)
            tickets.update(project.id, ticket["id"], UpdateTicket(stage_id=stage_id), owner)
            titles[stage_id].append(title)

    assert [stage["id"] for stage in await board_stages(tickets, project)] == [
        "open",
        "in_progress",
        "review",
        "done",
    ]
    # Pages of two, so each stage takes several reads; the cap stops partway through Working.
    capped = await tickets_in_stages(
        tickets, project, ["review", "in_progress"], cap=6, page_size=2
    )
    # Within a stage, tickets created in the same second are ordered by ID.
    read = [row["title"] for row in capped.rows]
    assert sorted(read[:3]) == titles["review"]
    assert len(set(read[3:])) == 3 and set(read[3:]) <= set(titles["in_progress"])
    assert capped.totals == {"review": 3, "in_progress": 5} and capped.truncated

    everything = await tickets_in_stages(
        tickets, project, ["review", "in_progress"], cap=100, page_size=2
    )
    assert len(everything.rows) == 8 and not everything.truncated

    # A cap of zero reads only the counts, even for stages it reaches after the cap.
    counted = await tickets_in_stages(tickets, project, ["done", "open"], cap=0)
    assert counted.rows == [] and counted.totals == {"done": 2, "open": 0}
