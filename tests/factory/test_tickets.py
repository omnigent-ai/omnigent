"""Factory's ticket service: levels, stages under the project lock, labels, comments and
final updates, assignees that follow a rename, and bounded search."""

from __future__ import annotations

import threading
import time
import uuid
from collections.abc import Callable, Iterator
from typing import Any

import pytest
from sqlalchemy import select

from omnigent.db.db_models import SqlProjectTicket
from omnigent.entities import Project
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory import project_settings, ticket_store, tickets
from omnigent.factory.access import FactoryCaller
from omnigent.factory.identity_store import LEAD_IDENTITY_UUID
from omnigent.factory.runtime import FactoryRuntime
from omnigent.factory.ticket_store import EventActor
from omnigent.server.auth import LEVEL_EDIT, LEVEL_MANAGE, LEVEL_READ
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.project_store.access import DefaultProjectAccessProvider
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore

OWNER = "owner@example.com"
PEER = "peer@example.com"
FINAL = (
    "The login page no longer times out for people on slow connections. We raised the "
    "session timeout and added a retry, so a dropped request now recovers by itself. "
    "Nothing changes for anyone else, and the evidence is in the linked pull request."
)


@pytest.fixture
def factory(db_uri: str) -> Iterator[FactoryRuntime]:
    runtime = FactoryRuntime(
        db_uri,
        enabled_for=lambda _owner: True,
        access_provider=DefaultProjectAccessProvider(),
        conversation_store=SqlAlchemyConversationStore(db_uri),
    )
    yield runtime
    runtime.close()


def _project(db_uri: str, factory: FactoryRuntime, owner: str | None = OWNER) -> Project:
    project_id = uuid.uuid4().hex
    SqlAlchemyProjectStore(db_uri).create(project_id, f"Board {project_id[:6]}", owner)
    project = factory.settings.update(project_id, actor_user_id=owner, changes={"enabled": True})
    assert project is not None
    return project


@pytest.fixture
def project(db_uri: str, factory: FactoryRuntime) -> Project:
    return _project(db_uri, factory)


def _as(project: Project, level: int | None = None, *, agent: bool = False) -> FactoryCaller:
    """The owner, who holds MANAGE, or with *level* a peer who holds that."""
    user, held = (OWNER, LEVEL_MANAGE) if level is None else (PEER, level)
    return FactoryCaller(user, project, held, uuid.uuid4().hex if agent else None)


def _refused(call: Callable[[], object], code: str = ErrorCode.FORBIDDEN) -> OmnigentError:
    with pytest.raises(OmnigentError) as refused:
        call()
    assert refused.value.code == code
    return refused.value


def _file(factory: FactoryRuntime, project: Project, title: str = "Fix the login") -> str:
    return tickets.create_ticket(factory, _as(project), title=title)["id"]


def _actions(factory: FactoryRuntime, project: Project) -> list[tuple[int, Any]]:
    """Each service call with the least level it needs."""
    ticket = _file(factory, project)
    done = _file(factory, project, "Shipped")
    tickets.update_ticket(factory, _as(project), done, stage_id="done")
    session = uuid.uuid4().hex
    return [
        (LEVEL_READ, lambda c: tickets.get_ticket(factory, c, ticket)),
        (LEVEL_READ, lambda c: tickets.list_tickets(factory, c, stage_id="open")),
        (LEVEL_READ, lambda c: tickets.list_events(factory, c, ticket)),
        (LEVEL_READ, lambda c: tickets.list_sessions(factory, c, ticket)),
        (LEVEL_READ, lambda c: tickets.related_tickets(factory, c, ticket)),
        (LEVEL_READ, lambda c: tickets.search_tickets(factory, c, "login")),
        (LEVEL_EDIT, lambda c: tickets.create_ticket(factory, c, title="Filed")),
        (LEVEL_EDIT, lambda c: tickets.comment_on_ticket(factory, c, ticket, text="Hi")),
        (
            LEVEL_EDIT,
            lambda c: tickets.create_ticket(
                factory, c, title="Labeled", labels=[{"key": "area", "value": "login"}]
            ),
        ),
        (LEVEL_EDIT, lambda c: tickets.create_ticket(factory, c, title="Late", stage_id="review")),
        (LEVEL_EDIT, lambda c: tickets.update_ticket(factory, c, ticket, title="Retitled")),
        (LEVEL_EDIT, lambda c: tickets.update_ticket(factory, c, ticket)),
        (
            LEVEL_EDIT,
            lambda c: tickets.comment_on_ticket(factory, c, done, text=FINAL, final=True),
        ),
        (LEVEL_EDIT, lambda c: tickets.link_session(factory, c, ticket, session)),
        (LEVEL_EDIT, lambda c: tickets.unlink_session(factory, c, ticket, session)),
    ]


def test_each_action_needs_its_level(factory: FactoryRuntime, project: Project) -> None:
    # Commenting and filing need EDIT; there's no level between READ and EDIT.
    below = {LEVEL_EDIT: LEVEL_READ}
    for level, action in _actions(factory, project):
        if level in below:
            caller = _as(project, below[level])
            message = _refused(lambda action=action, caller=caller: action(caller)).message
            assert "access to the project" in message
        action(_as(project, level))


def test_nobody_is_anonymous_but_a_single_user_owner(
    db_uri: str, factory: FactoryRuntime, project: Project
) -> None:
    anonymous = FactoryCaller(None, project, LEVEL_MANAGE)
    for _level, action in _actions(factory, project):
        _refused(lambda action=action: action(anonymous))
    single_user = _project(db_uri, factory, owner=None)
    for _level, action in _actions(factory, single_user):
        action(FactoryCaller(None, single_user, LEVEL_MANAGE))


def test_an_empty_update_answers_only_those_allowed(
    factory: FactoryRuntime, project: Project
) -> None:
    ticket = _file(factory, project)
    for caller in (_as(project, LEVEL_READ), FactoryCaller(None, project, LEVEL_MANAGE)):
        _refused(lambda caller=caller: tickets.update_ticket(factory, caller, ticket))
        _refused(lambda caller=caller: tickets.update_ticket(factory, caller, uuid.uuid4().hex))
    before = tickets.get_ticket(factory, _as(project), ticket)
    assert tickets.update_ticket(factory, _as(project, LEVEL_EDIT), ticket) == before
    # Values equal to the current ones record nothing either.
    same = tickets.update_ticket(factory, _as(project), ticket, title=before["title"])
    assert same == before
    _refused(
        lambda: tickets.update_ticket(factory, _as(project), uuid.uuid4().hex, title="x"),
        ErrorCode.NOT_FOUND,
    )


@pytest.mark.parametrize("requester", [OWNER, "BuildBot", "none"])
def test_tickets_start_in_the_initial_stage_and_move_only_to_the_projects_stages(
    factory: FactoryRuntime, project: Project, requester: str
) -> None:
    owner = FactoryCaller(requester, project, LEVEL_EDIT)
    created = tickets.create_ticket(factory, owner, title="  Fix the login  ")
    assert (created["title"], created["stage_id"], created["requested_by"]) == (
        "Fix the login",
        "open",
        requester,
    )
    [event] = tickets.list_events(factory, owner, created["id"])["data"]
    assert event["kind"] == "created" and event["payload"]["stage"]["id"] == "open"
    _refused(
        lambda: tickets.create_ticket(factory, owner, title="x", stage_id="nope"),
        ErrorCode.INVALID_INPUT,
    )
    moved = tickets.update_ticket(
        factory, _as(project, LEVEL_EDIT), created["id"], stage_id="review"
    )
    assert (moved["stage_id"], moved["latest_update"]) == ("review", "Moved to Review")
    assert moved["requested_by"] == requester
    with factory.tickets._session("inspect_owner_projection") as session:
        assert (
            session.scalar(
                select(SqlProjectTicket.owner_id).where(SqlProjectTicket.id == created["id"])
            )
            == requester
        )
    move = tickets.list_events(factory, owner, created["id"])["data"][-1]["payload"]
    assert move["changes"] == {"stage_id": "review"}
    assert (move["stage"]["id"], move["previous_stage"]["id"]) == ("review", "open")
    _refused(
        lambda: tickets.update_ticket(factory, owner, created["id"], stage_id="nope"),
        ErrorCode.INVALID_INPUT,
    )
    in_stage = tickets.list_tickets(factory, owner, stage_id="review", limit=500)
    assert [ticket["id"] for ticket in in_stage["data"]] == [created["id"]]


def test_label_edits_apply_to_the_labels_as_they_are(
    factory: FactoryRuntime, project: Project
) -> None:
    owner = _as(project)
    ticket = tickets.create_ticket(
        factory, owner, title="t", labels=[{"key": "kind", "value": "bug"}, {"key": "area"}]
    )["id"]
    tickets.update_ticket(factory, owner, ticket, add_labels=[{"key": "size", "value": "s"}])
    # A second edit made without seeing the first keeps it.
    after = tickets.update_ticket(
        factory,
        owner,
        ticket,
        add_labels=[{"key": "kind", "value": "feature"}],
        remove_labels=["area"],
    )
    assert after["labels"] == [
        {"key": "kind", "value": "feature"},
        {"key": "size", "value": "s"},
    ]
    for edit in (
        {"add_labels": [{"key": "kind"}], "remove_labels": ["kind"]},
        {"add_labels": [{"key": f"k{index}"} for index in range(19)]},
        {"add_labels": [{"key": "k"}, {"key": "k"}]},
        {"add_labels": [{"key": " "}]},
    ):
        _refused(
            lambda edit=edit: tickets.update_ticket(factory, owner, ticket, **edit),
            ErrorCode.INVALID_INPUT,
        )


def test_related_tickets_are_bounded_and_read_by_key(
    factory: FactoryRuntime, project: Project
) -> None:
    owner = _as(project)
    ticket, other = _file(factory, project), _file(factory, project, "Other")
    gone = uuid.uuid4().hex
    tickets.update_ticket(factory, owner, ticket, related_ids=[other, gone, other])
    assert [item["id"] for item in tickets.related_tickets(factory, owner, ticket)["data"]] == [
        other
    ]
    more = _file(factory, project, "More")
    tickets.update_ticket(factory, owner, ticket, related_ids=[other, gone, more])
    found, cursor, pages = [], None, 0
    while True:
        page = tickets.related_tickets(factory, owner, ticket, after=cursor, limit=1)
        found.extend(item["id"] for item in page["data"])
        pages += 1
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert pages == 3 and found == sorted([other, more])
    _refused(
        lambda: tickets.related_tickets(factory, owner, ticket, after="invalid"),
        ErrorCode.INVALID_INPUT,
    )
    for related in ([ticket], ["not-an-id"], [uuid.uuid4().hex for _ in range(33)]):
        _refused(
            lambda related=related: tickets.update_ticket(
                factory, owner, ticket, related_ids=related
            ),
            ErrorCode.INVALID_INPUT,
        )
    cleared = tickets.update_ticket(factory, owner, ticket, related_ids=[])
    assert cleared["related_ids"] == []


def test_people_write_for_the_human_and_agents_for_agents(
    factory: FactoryRuntime, project: Project
) -> None:
    ticket = _file(factory, project)
    person = tickets.comment_on_ticket(factory, _as(project), ticket, text="Please check")
    assert person["comment"]["payload"] == {"text": "Please check", "audience": "human"}
    assert person["ticket"]["latest_update"] == "Please check"
    agent = tickets.comment_on_ticket(factory, _as(project, agent=True), ticket, text="Note")
    assert agent["comment"]["payload"]["audience"] == "agents"
    # An agent's note doesn't replace what the card shows people.
    assert agent["ticket"]["latest_update"] == "Please check"
    asked = tickets.comment_on_ticket(
        factory, _as(project, agent=True), ticket, text="Which?", audience="human"
    )
    assert asked["ticket"]["latest_update"] == "Which?"
    current = asked["ticket"]
    for unchanged in (
        {},
        {"title": current["title"]},
        {"description": current["description"]},
        {"stage_id": current["stage_id"]},
        {"related_ids": current["related_ids"]},
    ):
        updated = tickets.update_ticket(
            factory, _as(project), ticket, comment="Internal note", audience="agents", **unchanged
        )
        assert updated["latest_update"] == "Which?"
    changed = tickets.update_ticket(
        factory,
        _as(project),
        ticket,
        title="Changed title",
        comment="Internal note",
        audience="agents",
    )
    assert changed["latest_update"] == "Updated the ticket"
    moved = tickets.update_ticket(
        factory,
        _as(project),
        ticket,
        stage_id="review",
        comment="Internal note",
        audience="agents",
    )
    assert moved["latest_update"] == "Moved to Review"
    _refused(
        lambda: tickets.comment_on_ticket(factory, _as(project), ticket, text="x", audience="all"),
        ErrorCode.INVALID_INPUT,
    )


def test_a_final_update_needs_the_completed_stage_and_is_for_the_human(
    factory: FactoryRuntime, project: Project, writer: FactoryCaller
) -> None:
    owner, agent = _as(project), writer
    ticket = _file(factory, project)
    for call in (
        lambda: tickets.comment_on_ticket(factory, owner, ticket, text=FINAL, final=True),
        lambda: tickets.update_ticket(factory, owner, ticket, comment=FINAL, final=True),
        lambda: tickets.update_ticket(
            factory, owner, ticket, stage_id="review", comment=FINAL, final=True
        ),
        lambda: tickets.update_ticket(factory, owner, ticket, stage_id="done", final=True),
        lambda: tickets.update_ticket(
            factory, owner, ticket, stage_id="done", comment="Done.", final=True
        ),
        lambda: tickets.update_ticket(
            factory, owner, ticket, stage_id="done", comment=FINAL, final=True, audience="agents"
        ),
    ):
        _refused(call, ErrorCode.INVALID_INPUT)
    assert tickets.get_ticket(factory, owner, ticket)["stage_id"] == "open"
    # Moving into the completed stage and posting the final update is one write.
    text = f"The deploy key {SECRET} was rotated. {FINAL}"
    redacted = text.replace(SECRET, "[REDACTED]")
    expected = {
        "text": redacted,
        "audience": "human",
        "final": True,
        "redacted": _audit("final_update", "latest_update"),
    }
    done = tickets.update_ticket(factory, agent, ticket, stage_id="done", comment=text, final=True)
    assert done["stage_id"] == "done"
    assert done["latest_update"] == redacted[: tickets.LATEST_UPDATE_MAX_CHARS]
    *_, move, final = tickets.list_events(factory, owner, ticket)["data"]
    assert move["payload"]["changes"] == {"stage_id": "done"}
    assert final["payload"] == expected
    again = tickets.comment_on_ticket(factory, agent, ticket, text=text, final=True)
    assert again["comment"]["payload"] == expected
    assert again["ticket"]["latest_update"] == redacted[: tickets.LATEST_UPDATE_MAX_CHARS]
    assert SECRET not in _stored(factory, project, ticket)


def test_a_ticket_finishes_in_a_done_or_cancelled_end_stage_and_can_be_reopened(
    factory: FactoryRuntime, project: Project
) -> None:
    factory.settings.update_stages(
        project.id,
        actor=EventActor(user_id=OWNER),
        document={
            "stages": [
                {"id": "open", "name": "Open"},
                {"id": "merged", "name": "Merged", "is_complete": True, "outcome": "done"},
                {
                    "id": "cancelled",
                    "name": "Cancelled",
                    "is_complete": True,
                    "outcome": "cancelled",
                },
            ]
        },
        moves={},
    )
    owner, ticket = _as(project), _file(factory, project)
    tickets.update_ticket(factory, owner, ticket, stage_id="merged", comment=FINAL, final=True)
    # Moving between end stages takes a final update too, and records both outcomes.
    tickets.update_ticket(factory, owner, ticket, stage_id="cancelled", comment=FINAL, final=True)
    *_, move, final = tickets.list_events(factory, owner, ticket)["data"]
    assert move["payload"]["previous_stage"]["outcome"] == "done"
    assert move["payload"]["stage"]["outcome"] == "cancelled" and final["payload"]["final"]
    tickets.comment_on_ticket(factory, owner, ticket, text=FINAL, final=True)
    reopened = tickets.update_ticket(factory, owner, ticket, stage_id="open")
    assert reopened["stage_id"] == "open"
    refused = _refused(
        lambda: tickets.comment_on_ticket(factory, owner, ticket, text=FINAL, final=True),
        ErrorCode.INVALID_INPUT,
    )
    assert "only for a ticket in an end stage" in refused.message


@pytest.mark.parametrize("encrypted", [False, True])
def test_a_ticket_finished_when_it_entered_the_end_stages_it_is_in(
    factory: FactoryRuntime, project: Project, monkeypatch: pytest.MonkeyPatch, encrypted: bool
) -> None:
    if encrypted:
        from omnigent.db import envelope
        from tests.db.test_envelope import _BatchCipher

        monkeypatch.setitem(envelope._ciphers, "factory", _BatchCipher())
    clock = iter(range(1_800_000_000, 1_800_100_000, 7))
    monkeypatch.setattr(ticket_store, "now_epoch", lambda: next(clock))
    # Two moves a page, so the latest run of moves into end stages spans pages.
    monkeypatch.setattr(tickets, "COMPLETION_FIRST_PAGE", 2)
    monkeypatch.setattr(tickets, "COMPLETION_PAGE", 2)
    edited = _end_stage_project(factory, project)
    owner = _as(edited)

    def moved(ticket: str, *stages: str) -> int:
        for stage in stages:
            tickets.update_ticket(factory, owner, ticket, stage_id=stage)
        latest = factory.tickets.latest_event(project.id, ticket, "updated")
        assert latest is not None
        return latest.created_at

    def finished(ticket: str) -> int | None:
        return tickets.get_ticket(factory, owner, ticket)["completed_at"]

    def since(at: int) -> list[str]:
        page = tickets.list_tickets(factory, owner, completed_since=at)
        return [row["id"] for row in page["data"]]

    ticket = _file(factory, edited)
    moved(ticket, "review")
    assert finished(ticket) is None
    first = moved(ticket, "merged")
    assert finished(ticket) == first
    old = _file(factory, edited, "Old work")
    old_finish = moved(old, "merged")
    # Other edits, comments and moves between end stages keep the date.
    tickets.update_ticket(factory, owner, ticket, add_labels=[{"key": "kind", "value": "fix"}])
    tickets.comment_on_ticket(factory, owner, ticket, text="Shipped")
    moved(ticket, "dropped", "merged", "dropped")
    assert finished(ticket) == first
    # Reopening clears it, and finishing again starts a new one.
    moved(ticket, "open")
    assert finished(ticket) is None
    second = moved(ticket, "merged")
    assert finished(ticket) == second > first
    # Merged before then and cancelled since doesn't count as finishing since then.
    moved(old, "dropped")
    assert finished(old) == old_finish
    created_done = tickets.create_ticket(factory, owner, title="Filed done", stage_id="merged")
    assert created_done["completed_at"] is None
    assert since(second) == [ticket]
    assert since(old_finish) == [old, ticket]
    assert since(second + 1) == []


def _end_stage_project(factory: FactoryRuntime, project: Project) -> Project:
    """*project* with Review, Merged (done) and Dropped (cancelled) after Open."""
    factory.settings.update_stages(
        project.id,
        actor=EventActor(user_id=OWNER),
        document={
            "stages": [
                {"id": "open", "name": "Open"},
                {"id": "review", "name": "Review"},
                {"id": "merged", "name": "Merged", "is_complete": True, "outcome": "done"},
                {"id": "dropped", "name": "Dropped", "is_complete": True, "outcome": "cancelled"},
            ]
        },
        moves={},
    )
    edited = factory.project(project.id)
    assert edited is not None
    return edited


def test_finished_since_pages_through_a_bounded_read_of_the_board(
    factory: FactoryRuntime, project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = iter(range(1_800_000_000, 1_800_100_000, 7))
    monkeypatch.setattr(ticket_store, "now_epoch", lambda: next(clock))
    project = _end_stage_project(factory, project)
    owner = _as(project)
    finished = []
    for index in range(6):
        ticket = _file(factory, project, f"Ticket {index}")
        if index % 2 == 0:
            tickets.update_ticket(factory, owner, ticket, stage_id="merged")
            finished.append(ticket)
    # An activity budget of one read: each call still gets past one ticket, then stops.
    monkeypatch.setattr(tickets, "COMPLETED_SINCE_EVENT_BUDGET", 1)
    listed, sizes, cursor = [], [], None
    while True:
        page = tickets.list_tickets(factory, owner, completed_since=0, after=cursor, limit=10)
        listed += [row["id"] for row in page["data"]]
        sizes.append(len(page["data"]))
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert listed == finished[::-1]
    # The budget lets each call finish one ticket before it stops.
    assert max(sizes) == 1


def test_finished_since_stops_reading_a_ticket_once_it_finished_too_early(
    factory: FactoryRuntime, project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = iter(range(1_800_000_000, 1_800_100_000, 7))
    monkeypatch.setattr(ticket_store, "now_epoch", lambda: next(clock))
    project = _end_stage_project(factory, project)
    owner = _as(project)
    ticket = _file(factory, project)
    tickets.update_ticket(factory, owner, ticket, stage_id="merged")
    for index in range(30):
        tickets.update_ticket(
            factory, owner, ticket, add_labels=[{"key": "kind", "value": f"k{index}"}]
        )
    since = next(clock)
    tickets.update_ticket(factory, owner, ticket, add_labels=[{"key": "kind", "value": "late"}])
    read: list[int] = []
    recent = factory.tickets.recent_events

    def counted(*args: Any, **kwargs: Any) -> list[ticket_store.TicketEvent]:
        events = recent(*args, **kwargs)
        read.append(len(events))
        return events

    monkeypatch.setattr(factory.tickets, "recent_events", counted)
    assert tickets.list_tickets(factory, owner, completed_since=since)["data"] == []
    # Only the first page: an edit before *since* with no move yet settles it.
    assert read == [tickets.COMPLETION_FIRST_PAGE]


def test_a_finish_date_follows_stage_edits(
    factory: FactoryRuntime, project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = iter(range(1_800_000_000, 1_800_100_000, 7))
    monkeypatch.setattr(ticket_store, "now_epoch", lambda: next(clock))
    project = _end_stage_project(factory, project)
    owner = _as(project)
    merged, reviewing = _file(factory, project, "Merged"), _file(factory, project, "Review")
    tickets.update_ticket(factory, owner, merged, stage_id="merged")
    merged_at = tickets.get_ticket(factory, owner, merged)["completed_at"]
    tickets.update_ticket(factory, owner, reviewing, stage_id="review")
    review_move = factory.tickets.latest_event(project.id, reviewing, "updated")
    assert review_move is not None and merged_at is not None
    # Removing Merged moves its tickets to Dropped, which keeps the date; making Review
    # an end stage finishes its tickets when they moved there.
    factory.settings.update_stages(
        project.id,
        actor=EventActor(user_id=OWNER),
        document={
            "stages": [
                {"id": "open", "name": "Open"},
                {"id": "review", "name": "Review", "is_complete": True, "outcome": "done"},
                {"id": "dropped", "name": "Dropped", "is_complete": True, "outcome": "cancelled"},
            ]
        },
        moves={"merged": "dropped"},
    )
    edited = factory.project(project.id)
    assert edited is not None
    owner = _as(edited)
    assert tickets.get_ticket(factory, owner, merged)["completed_at"] == merged_at
    assert tickets.get_ticket(factory, owner, reviewing)["completed_at"] == review_move.created_at
    listed = tickets.list_tickets(factory, owner, completed_since=0)["data"]
    assert [row["id"] for row in listed] == [reviewing, merged]
    # A ticket at its activity limit moves without an entry, and shows no date.
    tickets.update_ticket(factory, owner, merged, stage_id="review")
    full = factory.tickets.get_ticket(project.id, merged)
    assert full is not None
    monkeypatch.setattr(ticket_store, "TICKET_EVENT_CAP", full.next_event_position)
    factory.settings.update_stages(
        project.id,
        actor=EventActor(user_id=OWNER),
        document={
            "stages": [
                {"id": "open", "name": "Open"},
                {"id": "dropped", "name": "Dropped", "is_complete": True, "outcome": "cancelled"},
            ]
        },
        moves={"review": "dropped"},
    )
    edited = factory.project(project.id)
    assert edited is not None
    assert tickets.get_ticket(factory, _as(edited), merged)["completed_at"] is None


def test_the_summary_counts_delivered_work_by_the_stage_each_ticket_is_in(
    factory: FactoryRuntime, project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    factory.settings.update_stages(
        project.id,
        actor=EventActor(user_id=OWNER),
        document={
            "stages": [
                {"id": "open", "name": "Open"},
                {"id": "merged", "name": "Merged", "is_complete": True, "outcome": "done"},
                {"id": "shipped", "name": "Shipped", "is_complete": True, "outcome": "done"},
                {"id": "dropped", "name": "Dropped", "is_complete": True, "outcome": "cancelled"},
            ]
        },
        moves={},
    )
    edited = factory.project(project.id)
    assert edited is not None
    owner = _as(edited)
    _file(factory, edited, "Still open")
    for stage in ("merged", "merged", "shipped"):
        tickets.update_ticket(factory, owner, _file(factory, edited), stage_id=stage)
    # Done once and cancelled since: it counts where it is now.
    regretted = _file(factory, edited, "Regretted")
    tickets.update_ticket(factory, owner, regretted, stage_id="merged")
    tickets.update_ticket(factory, owner, regretted, stage_id="dropped")
    summary = tickets.ticket_summary(factory, owner)
    assert [
        (row["id"], row["is_complete"], row["outcome"], row["count"]) for row in summary["stages"]
    ] == [
        ("open", False, None, 1),
        ("merged", True, "done", 2),
        ("shipped", True, "done", 1),
        ("dropped", True, "cancelled", 1),
    ]
    assert summary["delivered"] == {"count": 3, "more": False}
    assert summary["cancelled"] == {"count": 1, "more": False}
    # A total past a stage's bound says so, as the stage does.
    monkeypatch.setattr(tickets, "SUMMARY_STAGE_COUNT_MAX", 1)
    capped = tickets.ticket_summary(factory, owner)
    assert capped["delivered"] == {"count": 2, "more": True}


def test_assignees_store_the_role_id_and_show_its_current_name(
    factory: FactoryRuntime, project: Project
) -> None:
    owner = _as(project)
    reviewer = factory.identities.create_identity(project.id, actor_user_id=OWNER, name="Reviewer")
    ticket = tickets.create_ticket(
        factory, owner, title="t", labels=[{"key": "assignee", "value": "  reviewer "}]
    )
    stored = factory.tickets.get_ticket(project.id, ticket["id"])
    assert stored is not None
    assert stored.labels == [{"key": "assignee", "value": f"identity:{reviewer.id}"}]
    shown = {"key": "assignee", "value": "Reviewer", "identity_id": reviewer.id}
    assert ticket["labels"] == [shown]

    # A rename through the identity store carries the role's tickets with it.
    factory.identities.update_identity(
        project.id, reviewer.id, actor_user_id=OWNER, name="Code Reviewer"
    )
    renamed = {**shown, "value": "Code Reviewer"}
    assert tickets.get_ticket(factory, owner, ticket["id"])["labels"] == [renamed]
    [listed] = tickets.list_tickets(factory, owner)["data"]
    assert listed["labels"] == [renamed]
    [created] = tickets.list_events(factory, owner, ticket["id"])["data"]
    assert created["payload"]["labels"] == [renamed]
    # The stored id still resolves, in any spelling, as does the new name.
    dashed = str(uuid.UUID(reviewer.id))
    for value in (f"identity:{reviewer.id}", dashed, "CODE reviewer"):
        assigned = tickets.update_ticket(
            factory, owner, ticket["id"], add_labels=[{"key": "assignee", "value": value}]
        )
        assert assigned["labels"] == [renamed]

    for value, expected in (
        ("Lead", f"identity:{LEAD_IDENTITY_UUID}"),
        ("orchestrator", f"identity:{LEAD_IDENTITY_UUID}"),
        (" Pat@Example.com ", "Pat@Example.com"),
    ):
        tickets.update_ticket(
            factory, owner, ticket["id"], add_labels=[{"key": "assignee", "value": value}]
        )
        stored = factory.tickets.get_ticket(project.id, ticket["id"])
        assert stored is not None and stored.labels == [{"key": "assignee", "value": expected}]
    refused = ("Designer", f"identity:{uuid.uuid4().hex}", uuid.uuid4().hex, "")
    # An email needs one @, a local part and a dotted domain, without whitespace or ":".
    emails = (
        "@",
        "a@b",
        f"identity:{reviewer.id}@x",
        "x@y:z",
        "a@@example.com",
        "a b@example.com",
    )
    for value in (*refused, *emails):
        _refused(
            lambda value=value: tickets.update_ticket(
                factory, owner, ticket["id"], add_labels=[{"key": "assignee", "value": value}]
            ),
            ErrorCode.INVALID_INPUT,
        )

    # A deleted role keeps its id on the ticket and shows as removed.
    tickets.update_ticket(
        factory, owner, ticket["id"], add_labels=[{"key": "assignee", "value": "Code Reviewer"}]
    )
    factory.identities.delete_identity(project.id, reviewer.id, actor_user_id=OWNER)
    assert tickets.get_ticket(factory, owner, ticket["id"])["labels"] == [
        {"key": "assignee", "value": "Removed role", "identity_id": reviewer.id, "removed": True}
    ]


def test_a_full_ticket_is_a_conflict_but_a_lone_stage_move_still_lands(
    factory: FactoryRuntime, project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ticket_store, "TICKET_EVENT_CAP", 6)
    monkeypatch.setattr(ticket_store, "STAGE_MOVE_RESERVE", 2)
    owner = _as(project)
    ticket = _file(factory, project)
    for index in range(3):
        tickets.comment_on_ticket(factory, owner, ticket, text=f"note {index}")
    message = _refused(
        lambda: tickets.comment_on_ticket(factory, owner, ticket, text="one more"),
        ErrorCode.CONFLICT,
    ).message
    assert "activity limit" in message
    # A move batched with an edit gets no reserve.
    _refused(
        lambda: tickets.update_ticket(factory, owner, ticket, stage_id="review", title="x"),
        ErrorCode.CONFLICT,
    )
    assert tickets.update_ticket(factory, owner, ticket, stage_id="review")["stage_id"] == "review"


def test_a_full_ticket_still_gets_the_final_update_posted_with_its_completion(
    factory: FactoryRuntime, project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ticket_store, "TICKET_EVENT_CAP", 8)
    monkeypatch.setattr(ticket_store, "STAGE_MOVE_RESERVE", 3)
    owner = _as(project)
    ticket = _file(factory, project)
    for index in range(3):
        tickets.comment_on_ticket(factory, owner, ticket, text=f"note {index}")
    # One entry short of the reserve, a final update batched with other edits can't use it.
    _refused(
        lambda: tickets.update_ticket(
            factory, owner, ticket, stage_id="done", title="x", comment=FINAL, final=True
        ),
        ErrorCode.CONFLICT,
    )
    tickets.comment_on_ticket(factory, owner, ticket, text="note 3")
    # At the cap minus the reserve, only a stage move and its own final update may land.
    _refused(
        lambda: tickets.comment_on_ticket(factory, owner, ticket, text="one more"),
        ErrorCode.CONFLICT,
    )
    for batched in (
        {"title": "x", "comment": FINAL, "final": True},
        {"comment": "An ordinary note with the move"},
    ):
        _refused(
            lambda batched=batched: tickets.update_ticket(
                factory, owner, ticket, stage_id="done", **batched
            ),
            ErrorCode.CONFLICT,
        )
    done = tickets.update_ticket(
        factory, owner, ticket, stage_id="done", comment=FINAL, final=True
    )
    assert done["stage_id"] == "done" and done["latest_update"] == FINAL[:300]
    *_, move, final = tickets.list_events(factory, owner, ticket)["data"]
    assert (move["position"], final["position"], final["payload"]["final"]) == (5, 6, True)
    _refused(
        lambda: tickets.comment_on_ticket(factory, owner, ticket, text="and another"),
        ErrorCode.CONFLICT,
    )
    alone = _refused(
        lambda: tickets.comment_on_ticket(factory, owner, ticket, text=FINAL, final=True),
        ErrorCode.CONFLICT,
    ).message
    assert "with the move into an end stage" in alone


@pytest.mark.parametrize("write", ["create", "move"])
def test_a_write_into_a_stage_being_removed_waits_for_the_edit(
    factory: FactoryRuntime,
    project: Project,
    monkeypatch: pytest.MonkeyPatch,
    write: str,
) -> None:
    owner = _as(project)
    ticket = _file(factory, project)
    held = threading.Event()
    real_lock = project_settings.lock_stage_tickets

    def hold_the_edit(*args: Any, **kwargs: Any) -> Any:
        # The stage edit holds the project row while the other write starts.
        locked = real_lock(*args, **kwargs)
        held.set()
        time.sleep(0.5)
        return locked

    monkeypatch.setattr(project_settings, "lock_stage_tickets", hold_the_edit)
    outcome: list[object] = []

    def into_review() -> None:
        held.wait(10)
        try:
            if write == "create":
                outcome.append(tickets.create_ticket(factory, owner, title="x", stage_id="review"))
            else:
                outcome.append(tickets.update_ticket(factory, owner, ticket, stage_id="review"))
        except OmnigentError as exc:
            outcome.append(exc)

    racer = threading.Thread(target=into_review)
    racer.start()
    factory.settings.update_stages(
        project.id,
        actor=EventActor(user_id=OWNER),
        document={"stages": [{"id": "open", "name": "Open"}, {"id": "done", "name": "Done"}]},
        moves={"review": "open"},
    )
    racer.join(10)
    [result] = outcome
    assert isinstance(result, OmnigentError) and result.code == ErrorCode.INVALID_INPUT
    stranded = factory.tickets.list_tickets(project.id, stage_id="review")
    assert stranded.items == []


def test_search_reads_titles_and_descriptions_in_bounded_pages(
    factory: FactoryRuntime, project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = iter(range(1_800_000_000, 1_800_001_000))
    monkeypatch.setattr(ticket_store, "now_epoch", lambda: next(clock))
    owner = _as(project)
    title_hit = tickets.create_ticket(factory, owner, title="Login times out")["id"]
    described = tickets.create_ticket(
        factory, owner, title="Slow page", description="The LOGIN form hangs on submit."
    )["id"]
    commented = _file(factory, project, "Unrelated")
    tickets.comment_on_ticket(factory, owner, commented, text="login is broken here too")
    tickets.create_ticket(
        factory, owner, title="Labeled", labels=[{"key": "area", "value": "login"}]
    )

    found = tickets.search_tickets(factory, owner, "login")
    assert [item["id"] for item in found["data"]] == [described, title_hit]
    assert found["data"][0]["match"] == {
        "field": "description",
        "snippet": "The LOGIN form hangs on submit.",
    }
    assert found["next_cursor"] is None
    assert [
        item["id"] for item in tickets.search_tickets(factory, owner, "login form")["data"]
    ] == [described]
    _refused(lambda: tickets.search_tickets(factory, owner, "  "), ErrorCode.INVALID_INPUT)
    _refused(
        lambda: tickets.search_tickets(factory, owner, "login", after="x:y"),
        ErrorCode.INVALID_INPUT,
    )

    # Each call reads a bounded window; its cursor resumes the scan, even mid-page.
    full_scan = tickets.SCAN_MAX
    monkeypatch.setattr(tickets, "SCAN_MAX", 2)
    first = tickets.search_tickets(factory, owner, "login")
    assert first["data"] == [] and first["next_cursor"] is not None
    second = tickets.search_tickets(factory, owner, "login", after=first["next_cursor"])
    assert [item["id"] for item in second["data"]] == [described, title_hit]
    monkeypatch.setattr(tickets, "SCAN_MAX", full_scan)
    one = tickets.search_tickets(factory, owner, "login", limit=1)
    assert [item["id"] for item in one["data"]] == [described]
    rest = tickets.search_tickets(factory, owner, "login", after=one["next_cursor"])
    assert [item["id"] for item in rest["data"]] == [title_hit]


def test_a_retired_role_keeps_its_tickets_but_takes_no_new_ones(
    factory: FactoryRuntime, project: Project
) -> None:
    builder = factory.identities.create_identity(project.id, actor_user_id=OWNER, name="Builder")
    assigned = [{"key": "assignee", "value": "Builder"}]
    ticket = tickets.create_ticket(factory, _as(project), title="t", labels=assigned)["id"]
    retired = factory.settings.set_retired(
        project.id,
        builder.id,
        actor_user_id=OWNER,
        retirement={"retired_at": 1, "reason": "Done"},
    )
    assert retired is not None
    shown = {"key": "assignee", "value": "Builder", "identity_id": builder.id}
    assert tickets.get_ticket(factory, _as(retired), ticket)["labels"] == [
        {**shown, "retired": True}
    ]
    for value in ("builder", f"identity:{builder.id}"):
        message = _refused(
            lambda value=value: tickets.create_ticket(
                factory, _as(retired), title="x", labels=[{"key": "assignee", "value": value}]
            ),
            ErrorCode.INVALID_INPUT,
        ).message
        assert "retired" in message
    restored = factory.settings.set_retired(
        project.id, builder.id, actor_user_id=OWNER, retirement=None
    )
    assert restored is not None
    again = tickets.create_ticket(factory, _as(restored), title="y", labels=assigned)
    assert again["labels"] == [shown]


# ── Secrets in what agents write ────────────────────────────────────────────


@pytest.fixture
def writer(db_uri: str, project: Project) -> FactoryCaller:
    agent = _as(project, agent=True)
    SqlAlchemyConversationStore(db_uri).create_conversation(
        conversation_id=agent.source_session_id, project_id=project.id
    )
    return agent


#: Built from parts so the source holds no token-shaped text.
SECRET = "gh" + "p_" + "Example0123456789abcdef"


def _audit(*fields: str, rule: str = "github_token") -> list[dict[str, Any]]:
    return [{"field": field, "rules": [rule]} for field in fields]


def _events(factory: FactoryRuntime, project: Project, ticket: str) -> list[dict[str, Any]]:
    return tickets.list_events(factory, _as(project), ticket)["data"]


def _stored(factory: FactoryRuntime, project: Project, ticket: str) -> str:
    """Everything stored about *ticket*, as text."""
    return repr(
        (factory.tickets.get_ticket(project.id, ticket), _events(factory, project, ticket))
    )


def test_an_agents_comment_is_stored_redacted_and_audited(
    writer: FactoryCaller,
    factory: FactoryRuntime,
    project: Project,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("INFO", logger=tickets.__name__)
    agent, ticket = writer, _file(factory, project)
    posted = tickets.comment_on_ticket(factory, agent, ticket, text=f"Deploy with {SECRET} now")
    assert posted["comment"]["payload"] == {
        "text": "Deploy with [REDACTED] now",
        "audience": "agents",
        "redacted": _audit("comment"),
    }
    tickets.update_ticket(factory, agent, ticket, comment=f"Also {SECRET}")
    assert _events(factory, project, ticket)[-1]["payload"]["redacted"] == _audit("comment")
    assert SECRET not in _stored(factory, project, ticket)
    assert "github_token" in caplog.text and SECRET not in caplog.text


def test_an_agents_pull_request_link_must_pass_the_secret_scan_whole(
    writer: FactoryCaller, factory: FactoryRuntime, project: Project
) -> None:
    ticket = _file(factory, project)
    leaky = [{"type": "pull_request", "url": f"https://git.example.com/group/{SECRET}/pull/7"}]
    # Canonicalizing lower-cases this path, which alone would hide the mixed-case value.
    mixed = "Ab" * 12 + "0123456789"
    hidden = [{"type": "pull_request", "url": f"https://git.example.com/group/{mixed}/pull/8"}]
    with pytest.raises(OmnigentError, match="secret scan"):
        tickets.update_ticket(factory, writer, ticket, outputs=hidden)
    for write in (
        lambda caller: tickets.comment_on_ticket(
            factory, caller, ticket, text="Opened", outputs=leaky
        ),
        lambda caller: tickets.update_ticket(factory, caller, ticket, outputs=leaky),
    ):
        with pytest.raises(OmnigentError, match="secret scan"):
            write(writer)
    assert SECRET not in _stored(factory, project, ticket)
    assert mixed.lower() not in _stored(factory, project, ticket)
    # A person's link isn't scanned, like the rest of a person's text; it's only canonicalized.
    tickets.update_ticket(factory, _as(project), ticket, outputs=leaky)
    stored = _events(factory, project, ticket)[-1]["payload"]["url"]
    assert stored == f"https://git.example.com/group/{SECRET.lower()}/pull/7"


def test_an_agents_card_summary_is_stored_redacted_and_audited(
    writer: FactoryCaller, factory: FactoryRuntime, project: Project
) -> None:
    agent, ticket = writer, _file(factory, project)
    asked = tickets.comment_on_ticket(
        factory, agent, ticket, text=f"Is {SECRET} the right key?", audience="human"
    )
    assert asked["ticket"]["latest_update"] == "Is [REDACTED] the right key?"
    assert asked["comment"]["payload"]["redacted"] == _audit("comment", "latest_update")
    tickets.update_ticket(
        factory,
        agent,
        ticket,
        add_labels=[{"key": "needs-human", "value": "Question"}],
        comment=f"Is {SECRET} the right key?",
    )
    for follow_up in (False, True):
        if follow_up:
            tickets.comment_on_ticket(factory, agent, ticket, text=f"Still checking {SECRET}")
        payload = next(
            event["payload"]
            for event in reversed(_events(factory, project, ticket))
            if event["kind"] == "comment"
        )
        assert payload["audience"] == "human"
        assert payload["redacted"] == _audit("comment", "latest_update")
    mixed = tickets.comment_on_ticket(
        factory,
        agent,
        ticket,
        text=f"{SECRET} " + "Plain words. " * 25 + "token=x",
        audience="human",
    )
    assert mixed["comment"]["payload"]["redacted"] == [
        {"field": "comment", "rules": ["labeled_secret", "github_token"]},
        {"field": "latest_update", "rules": ["github_token"]},
    ]
    # A secret past the summary's cut doesn't reach the card, so only the comment has it.
    words = "Plain words. " * 25
    late = tickets.comment_on_ticket(
        factory, agent, ticket, text=f"{words}{SECRET}", audience="human"
    )
    assert late["ticket"]["latest_update"] == words[: tickets.LATEST_UPDATE_MAX_CHARS]
    assert late["comment"]["payload"]["redacted"] == _audit("comment")
    assert SECRET not in _stored(factory, project, ticket)


@pytest.mark.parametrize("field", ["title", "description"])
def test_an_agents_text_fields_are_stored_redacted_and_audited(
    writer: FactoryCaller, factory: FactoryRuntime, project: Project, field: str
) -> None:
    filed = tickets.create_ticket(factory, writer, **{"title": "Leak", field: f"Rotate {SECRET}"})
    assert filed[field] == "Rotate [REDACTED]"
    [created] = _events(factory, project, filed["id"])
    assert created["payload"]["redacted"] == _audit(field)
    tickets.update_ticket(factory, writer, filed["id"], **{field: f"Rotated {SECRET}"})
    assert _events(factory, project, filed["id"])[-1]["payload"] == {
        "changes": {field: "Rotated [REDACTED]"},
        "redacted": _audit(field),
    }
    if field == "title":
        # A title that redacts to what's stored isn't written or audited.
        tickets.update_ticket(
            factory,
            writer,
            filed["id"],
            title=f"Rotated {SECRET}",
            add_labels=[{"key": "area", "value": "login"}],
        )
        assert "redacted" not in _events(factory, project, filed["id"])[-1]["payload"]
        longer = tickets.update_ticket(factory, writer, filed["id"], title="token=x " * 20)
        assert longer["title"] == ("token=[REDACTED] " * 20)[: tickets.TITLE_MAX_CHARS]
        assert _events(factory, project, filed["id"])[-1]["payload"]["redacted"] == _audit(
            "title", rule="labeled_secret"
        )
    assert SECRET not in _stored(factory, project, filed["id"])


def test_an_agents_label_values_are_stored_redacted_and_audited(
    writer: FactoryCaller,
    factory: FactoryRuntime,
    project: Project,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = writer
    reviewer = factory.identities.create_identity(project.id, actor_user_id=OWNER, name="Reviewer")
    filed = tickets.create_ticket(
        factory,
        agent,
        title="Needs a decision",
        labels=[
            {"key": "needs-human", "value": f"Is {SECRET} still valid?"},
            {"key": "assignee", "value": "Reviewer"},
        ],
    )
    question, assignee = filed["labels"]
    assert question == {"key": "needs-human", "value": "Is [REDACTED] still valid?"}
    assert assignee["identity_id"] == reviewer.id
    [created] = [
        event for event in _events(factory, project, filed["id"]) if event["kind"] == "created"
    ]
    assert created["payload"]["redacted"] == _audit("label:0")
    tickets.update_ticket(
        factory, agent, filed["id"], add_labels=[{"key": "needs-human", "value": f"{SECRET}?"}]
    )
    last = next(
        event["payload"]
        for event in reversed(_events(factory, project, filed["id"]))
        if event["kind"] == "updated"
    )
    assert last["redacted"] == _audit("label:0")
    assert SECRET not in _stored(factory, project, filed["id"])

    monkeypatch.setattr(
        factory,
        "project_members",
        lambda *_args, **_kwargs: {OWNER: LEVEL_MANAGE, PEER: LEVEL_EDIT},
    )
    previous_ask = tickets.get_ticket(factory, agent, filed["id"])["ask"]
    assert previous_ask["responders"] == [OWNER]
    for secret, recipient in ((SECRET, PEER), (SECRET + "B", OWNER), (SECRET + "B", OWNER)):
        refreshed = tickets.update_ticket(
            factory,
            agent,
            filed["id"],
            add_labels=[{"key": "needs-human", "value": f"{secret}?"}],
            comment=f"@{recipient} please review.",
        )
        assert refreshed["ask"]["responders"] == [recipient]
        assert refreshed["ask"]["position"] > previous_ask["position"]
        assert refreshed["labels"][0]["value"] == "[REDACTED]?"
        assert secret not in _stored(factory, project, filed["id"])
        previous_ask = refreshed["ask"]

    next_secret = "sk-" + "TestKey123" * 2
    before_events = _events(factory, project, filed["id"])
    previous_labels = refreshed["labels"]
    refreshed = tickets.update_ticket(
        factory,
        agent,
        filed["id"],
        add_labels=[{"key": "needs-human", "value": f"{next_secret}?"}],
    )
    assert refreshed["labels"] == previous_labels
    assert refreshed["ask"]["position"] > previous_ask["position"]
    new_events = _events(factory, project, filed["id"])[len(before_events) :]
    assert len(new_events) == 1 and new_events[0]["kind"] == "ask"
    assert new_events[0]["payload"]["redacted"] == _audit("label:0", rule="sk_api_key")
    assert next_secret not in _stored(factory, project, filed["id"])

    clean_assignment = {"key": "assignee", "value": "reviewer@example.test"}
    assigned = tickets.update_ticket(factory, agent, filed["id"], add_labels=[clean_assignment])
    assert clean_assignment in assigned["labels"]

    email = "CaseMix1234567890" * 2 + "@example.test"
    assignee_label = [{"key": "assignee", "value": email}]
    before = tickets.list_tickets(factory, agent)
    before_stored = _stored(factory, project, filed["id"])
    for action in (
        lambda: tickets.create_ticket(factory, agent, title="Assigned", labels=assignee_label),
        lambda: tickets.update_ticket(
            factory, agent, filed["id"], title="Changed", add_labels=assignee_label
        ),
    ):
        with pytest.raises(OmnigentError) as refused:
            action()
        assert refused.value.code == ErrorCode.INVALID_INPUT
        assert email not in str(refused.value)
        assert tickets.list_tickets(factory, agent) == before
        assert _stored(factory, project, filed["id"]) == before_stored

    keyed = tickets.update_ticket(
        factory,
        agent,
        filed["id"],
        add_labels=[{"key": "clean-key", "value": "clean"}, {"key": SECRET, "value": SECRET}],
    )
    assert {"key": SECRET, "value": "[REDACTED]"} in keyed["labels"]
    audit = _events(factory, project, filed["id"])[-1]["payload"]["redacted"]
    assert audit == _audit("label:1")
    assert SECRET not in repr(audit) and "clean-key" not in repr(audit)


def test_an_agents_session_involvement_is_stored_redacted_and_logged(
    writer: FactoryCaller,
    factory: FactoryRuntime,
    project: Project,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("INFO", logger=tickets.__name__)
    ticket, agent_session, person_session = (
        _file(factory, project),
        uuid.uuid4().hex,
        uuid.uuid4().hex,
    )
    tickets.link_session(factory, writer, ticket, agent_session, involvement=f"Used {SECRET}")
    # Linking records no activity entry, so only the post-write log is its audit.
    [logged] = [
        record.getMessage()
        for record in caplog.records
        if "Stored redacted" in record.getMessage()
    ]
    assert "involvement" in logged and "github_token" in logged and SECRET not in logged
    caplog.clear()
    with pytest.raises(OmnigentError):
        tickets.link_session(factory, writer, uuid.uuid4().hex, agent_session, involvement=SECRET)
    assert not any("Stored redacted" in record.getMessage() for record in caplog.records)
    caplog.clear()
    tickets.link_session(
        factory, _as(project), ticket, person_session, involvement=f"Used {SECRET}"
    )
    assert caplog.records == []
    links = tickets.list_sessions(factory, _as(project), ticket)["data"]
    stored = {link["session_id"]: link["involvement"] for link in links}
    assert stored == {agent_session: "Used [REDACTED]", person_session: f"Used {SECRET}"}


def test_an_agents_clean_writes_are_stored_as_written(
    writer: FactoryCaller, factory: FactoryRuntime, project: Project
) -> None:
    agent = writer
    question = {"key": "needs-human", "value": "Which browser?"}
    filed = tickets.create_ticket(
        factory, agent, title="Fix the login", description="It times out.", labels=[question]
    )
    tickets.update_ticket(factory, agent, filed["id"], title="Fix login", comment="Looking")
    tickets.comment_on_ticket(factory, agent, filed["id"], text="Found it", audience="human")
    ticket = tickets.get_ticket(factory, agent, filed["id"])
    assert (ticket["title"], ticket["description"]) == ("Fix login", "It times out.")
    assert (ticket["labels"], ticket["latest_update"]) == ([question], "Found it")
    events = _events(factory, project, filed["id"])
    assert [event["payload"]["text"] for event in events if "text" in event["payload"]] == [
        "Looking",
        "Found it",
    ]
    assert all("redacted" not in event["payload"] for event in events)
    unchanged = tickets.update_ticket(factory, agent, filed["id"], add_labels=[question])
    assert unchanged["ask"]["position"] == ticket["ask"]["position"]
    assert _events(factory, project, filed["id"]) == events


def test_a_persons_writes_are_not_scanned(factory: FactoryRuntime, project: Project) -> None:
    owner = _as(project)
    question = {"key": "needs-human", "value": SECRET}
    filed = tickets.create_ticket(
        factory, owner, title=f"Rotate {SECRET}", description=SECRET, labels=[question]
    )
    assert (filed["title"], filed["description"]) == (f"Rotate {SECRET}", SECRET)
    assert filed["labels"] == [question]
    posted = tickets.comment_on_ticket(factory, owner, filed["id"], text=f"Key {SECRET}")
    assert posted["comment"]["payload"] == {"text": f"Key {SECRET}", "audience": "human"}
    assert posted["ticket"]["latest_update"] == f"Key {SECRET}"
    assert all(
        "redacted" not in event["payload"] for event in _events(factory, project, filed["id"])
    )


def test_a_failed_scan_redacts_all_of_an_agents_text(
    writer: FactoryCaller,
    factory: FactoryRuntime,
    project: Project,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("INFO", logger=tickets.__name__)
    scan = tickets.redaction.redact_log_text_with_hits

    def broken_scan(_text: str) -> tuple[str, tuple[str, ...]]:
        raise RuntimeError(f"scanner unavailable: {SECRET}")

    monkeypatch.setattr(tickets.redaction, "redact_log_text_with_hits", broken_scan)
    ticket = _file(factory, project)
    posted = tickets.comment_on_ticket(
        factory, writer, ticket, text="Deploy notes", audience="human"
    )
    failed = tickets.SCAN_FAILED_RULE
    assert posted["comment"]["payload"] == {
        "text": "[REDACTED]",
        "audience": "human",
        "redacted": _audit("comment", "latest_update", rule=failed),
    }
    # People's writes don't use the scan, so they're stored as written.
    person = tickets.comment_on_ticket(factory, _as(project), ticket, text="Thanks")
    assert person["comment"]["payload"]["text"] == "Thanks"

    before = _stored(factory, project, ticket)
    with pytest.raises(OmnigentError, match="too short"):
        tickets.update_ticket(factory, writer, ticket, stage_id="done", comment=FINAL, final=True)
    assert _stored(factory, project, ticket) == before

    def broken_summary_scan(text: str, *, hit_prefix_chars: int | None = None):
        if hit_prefix_chars is not None:
            raise RuntimeError(f"summary scanner unavailable: {SECRET}")
        return scan(text)

    monkeypatch.setattr(tickets.redaction, "redact_log_text_with_hits", broken_summary_scan)
    posted = tickets.comment_on_ticket(
        factory, writer, ticket, text=f"Deploy notes {SECRET}", audience="human"
    )
    assert posted["comment"]["payload"] == {
        "text": "Deploy notes [REDACTED]",
        "audience": "human",
        "redacted": _audit("comment") + _audit("latest_update", rule=failed),
    }
    assert posted["ticket"]["latest_update"] == "Deploy notes [REDACTED]"
    assert SECRET not in _stored(factory, project, ticket)

    assert "RuntimeError" in caplog.text and SECRET not in caplog.text


@pytest.mark.parametrize("source", ["comment", "created_label", "updated_label"])
def test_redaction_preserves_the_recipient_at_the_question_length_limit(
    writer: FactoryCaller,
    factory: FactoryRuntime,
    project: Project,
    monkeypatch: pytest.MonkeyPatch,
    source: str,
) -> None:
    monkeypatch.setattr(
        factory,
        "project_members",
        lambda *_args, **_kwargs: {OWNER: LEVEL_MANAGE, PEER: LEVEL_EDIT},
    )
    text = "Notes. " + "x " * (236 if source == "comment" else 116) + "token=x @peer"
    labels = [{"key": "needs-human", "value": "Question" if source == "comment" else text}]
    if source == "created_label":
        updated = tickets.create_ticket(factory, writer, title="Question", labels=labels)
    else:
        ticket = _file(factory, project)
        updated = tickets.update_ticket(
            factory,
            writer,
            ticket,
            comment=text if source == "comment" else None,
            add_labels=labels,
        )
    assert updated["ask"]["responders"] == [PEER]
    assert "token=x" not in _stored(factory, project, updated["id"])
    assert "token=[REDACTED]" in updated["ask"]["question"]


def test_involvement_keeps_existing_limit_with_cipher_overhead(
    factory: FactoryRuntime,
    project: Project,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.db import envelope
    from tests.db.test_envelope import _OverheadCipher

    ticket = _file(factory, project)
    session_id = uuid.uuid4().hex
    caller = _as(project)
    monkeypatch.setitem(envelope._ciphers, "factory", _OverheadCipher())
    tickets.link_session(factory, caller, ticket, session_id, involvement="x" * 500)
    with pytest.raises(OmnigentError) as caught:
        tickets.link_session(factory, caller, ticket, session_id, involvement="x" * 501)
    assert caught.value.code == ErrorCode.INVALID_INPUT
    assert tickets.list_sessions(factory, caller, ticket)["data"][0]["involvement"] == "x" * 500


def test_ticket_views_batch_fields_role_names_and_latest_ask(
    factory: FactoryRuntime,
    project: Project,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.db import envelope
    from tests.db.test_envelope import _BatchCipher

    cipher = _BatchCipher()
    monkeypatch.setitem(envelope._ciphers, "factory", cipher)
    role = factory.identities.create_identity(
        project.id, name="Builder", actor_user_id=OWNER, instructions="private-role-instructions"
    )
    decrypted: list[bytes | envelope.EnvelopeDecodeError] = []
    decrypt = cipher.decrypt_many

    def record_decrypt(workspace, items):
        result = decrypt(workspace, items)
        decrypted.extend(result)
        return result

    def refuse_scalar(*_args):
        pytest.fail("ticket views must not decrypt scalar fields")

    monkeypatch.setattr(cipher, "decrypt_many", record_decrypt)
    caller = _as(project)
    filed = tickets.create_ticket(
        factory,
        caller,
        title="Assigned",
        labels=[
            {"key": "assignee", "value": role.name},
            {"key": "needs-human", "value": "Proceed?"},
        ],
    )
    assert factory._stores["usage_delivery"].flush()
    for detail, read in enumerate(
        (
            lambda: tickets.get_ticket(factory, caller, filed["id"]),
            lambda: tickets.list_tickets(factory, caller),
            lambda: tickets.list_tickets(factory, caller, stage_id=filed["stage_id"], owner=OWNER),
            lambda: tickets.list_tickets(factory, caller, owner=OWNER),
        )
    ):
        cipher.calls.clear()
        decrypted.clear()
        with monkeypatch.context() as measured:
            measured.setattr(cipher, "decrypt", refuse_scalar)
            result = read()
        view = result["data"][0] if "data" in result else result
        assert any(label["value"] == "Builder" for label in view["labels"])
        assert [(operation, workspace) for operation, workspace, _count in cipher.calls] == [
            ("decrypt", 0)
        ]
        assert not any(
            isinstance(value, bytes) and b"private-role-instructions" in value
            for value in decrypted
        )
        if detail == 0:
            assert view["ask"]["question"] == "Proceed?"
            assert view["ask"]["position"] == filed["ask"]["position"]
            assert view["ask"]["responders"] == filed["ask"]["responders"]

    unassigned = tickets.create_ticket(factory, caller, title="Unassigned")
    assert factory._stores["usage_delivery"].flush()
    seen = []
    cursor = None
    for _ in range(2):
        cipher.calls.clear()
        with monkeypatch.context() as measured:
            measured.setattr(cipher, "decrypt", refuse_scalar)
            page = tickets.list_tickets(factory, caller, limit=1, after=cursor)
        [view] = page["data"]
        seen.append(view["id"])
        expected_labels = filed["labels"] if view["id"] == filed["id"] else unassigned["labels"]
        assert view["labels"] == expected_labels
        assert [(operation, workspace) for operation, workspace, _ in cipher.calls] == [
            ("decrypt", 0)
        ]
        cursor = page["next_cursor"]
        assert (cursor is None) == (len(seen) == 2)
    assert set(seen) == {filed["id"], unassigned["id"]}


@pytest.mark.parametrize("resolved", [False, True])
@pytest.mark.parametrize("malformed_json", [False, True])
def test_damaged_ask_only_blocks_a_ticket_with_an_open_ask(
    factory: FactoryRuntime,
    project: Project,
    monkeypatch: pytest.MonkeyPatch,
    resolved: bool,
    malformed_json: bool,
) -> None:
    from sqlalchemy import LargeBinary, literal, update

    from omnigent.db import envelope
    from omnigent.db.db_models import (
        PROJECT_TICKET_EVENT_PAYLOAD_MAX_STORED_BYTES,
        SqlProjectTicketEvent,
    )
    from tests.db.test_envelope import _BatchCipher

    monkeypatch.setitem(envelope._ciphers, "factory", _BatchCipher())
    caller = _as(project)
    filed = tickets.create_ticket(
        factory, caller, title="Question", labels=[{"key": "needs-human", "value": "Proceed?"}]
    )
    if resolved:
        tickets.update_ticket(factory, caller, filed["id"], remove_labels=["needs-human"])
    stored = (
        envelope.seal_envelopes(
            0,
            ["not an object"],
            max_stored_bytes=PROJECT_TICKET_EVENT_PAYLOAD_MAX_STORED_BYTES,
            domain="factory",
        )[0]
        if malformed_json
        else b"invalid-envelope"
    )
    with factory.tickets._session("damage_ask_payload") as session:
        result = session.execute(
            update(SqlProjectTicketEvent)
            .where(
                SqlProjectTicketEvent.ticket_id == filed["id"],
                SqlProjectTicketEvent.kind == ticket_store.EVENT_KINDS["ask"],
            )
            .values(payload=literal(stored, type_=LargeBinary))
        )
        assert result.rowcount == 1
    if resolved:
        view = tickets.get_ticket(factory, caller, filed["id"])
        assert view["title"] == "Question" and view["ask"] is None
    else:
        with pytest.raises(envelope.EnvelopeDecodeError):
            tickets.get_ticket(factory, caller, filed["id"])


@pytest.mark.parametrize("assigned", [False, True])
def test_damaged_role_name_only_blocks_views_that_need_roles(
    factory: FactoryRuntime,
    project: Project,
    monkeypatch: pytest.MonkeyPatch,
    assigned: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from sqlalchemy import LargeBinary, literal, update

    from omnigent.db import envelope
    from omnigent.db.db_models import SqlProjectIdentity
    from omnigent.db.envelope_rows import UNREADABLE_ROWS
    from tests.db.test_envelope import _BatchCipher

    monkeypatch.setitem(envelope._ciphers, "factory", _BatchCipher())
    role = factory.identities.create_identity(project.id, name="Builder", actor_user_id=OWNER)
    caller = _as(project)
    filed = tickets.create_ticket(
        factory,
        caller,
        title="Readable ticket",
        labels=[{"key": "assignee", "value": role.name}] if assigned else [],
    )
    with factory.tickets._session("damage_role_name") as session:
        session.execute(
            update(SqlProjectIdentity)
            .where(
                SqlProjectIdentity.project_id == project.id,
                SqlProjectIdentity.id == role.id,
            )
            .values(name=literal(b"invalid-envelope", type_=LargeBinary))
        )
    before = UNREADABLE_ROWS[SqlProjectIdentity.__tablename__]
    caplog.clear()
    for read in (
        lambda: tickets.get_ticket(factory, caller, filed["id"]),
        lambda: tickets.list_tickets(factory, caller),
    ):
        if assigned:
            with pytest.raises(envelope.EnvelopeDecodeError):
                read()
        else:
            result = read()
            view = result["data"][0] if "data" in result else result
            assert view["title"] == "Readable ticket"

    assert UNREADABLE_ROWS[SqlProjectIdentity.__tablename__] == before + (2 if assigned else 0)
    assert ("Unreadable stored content in project_identities" in caplog.text) is assigned
    assert role.name not in caplog.text


@pytest.mark.parametrize(
    "kind", ["bug", "off_list_id", "private prose", "Bug", "a" * 65, "", " bug "]
)
def test_kind_labels_preserved_and_only_listed_ids_projected(
    factory: FactoryRuntime, project: Project, kind: str
) -> None:
    caller = _as(project)
    label = {"key": "kind", "value": kind}
    created = tickets.create_ticket(factory, caller, title="Work", labels=[label])
    assert created["labels"] == [label]
    ticket = _file(factory, project)
    result = tickets.update_ticket(factory, caller, ticket, add_labels=[label])
    assert result["labels"] == [label]
    result = tickets.update_ticket(factory, caller, ticket, title="Retitled")
    assert result["labels"] == [label]
    with factory.tickets._session("inspect_kind_projection") as session:
        rows = session.execute(
            select(SqlProjectTicket.id, SqlProjectTicket.kind).where(
                SqlProjectTicket.project_id == project.id
            )
        )
        expected = "bug" if kind == "bug" else None
        assert dict(rows.all()) == {created["id"]: expected, ticket: expected}


def _newest_ids(listed: list[dict[str, Any]]) -> list[str]:
    ordered = sorted(listed, key=lambda ticket: (ticket["created_at"], ticket["id"]), reverse=True)
    return [ticket["id"] for ticket in ordered]


def _file_without_owner(factory: FactoryRuntime, project: Project) -> str:
    """A ticket no signed-in person asked for, as only the store can file one."""
    ticket = factory.tickets.create_ticket(
        project.id,
        title="Unowned",
        description="",
        stage_id="open",
        actor=EventActor(user_id=OWNER),
        requested_by=None,
    )
    return ticket.id


def test_owner_filters_page_newest_first_and_bind_their_cursors(
    factory: FactoryRuntime, project: Project
) -> None:
    owner, peer = _as(project), _as(project, LEVEL_EDIT)
    filed = [
        tickets.create_ticket(factory, filer, title=title, **stage)
        for filer, title, stage in (
            (owner, "a", {}),
            (owner, "b", {"stage_id": "review"}),
            (owner, "c", {}),
            (peer, "d", {}),
        )
    ]
    reads: list[Callable[[FactoryCaller], object]] = [
        lambda caller: tickets.list_tickets(factory, caller, owner=OWNER),
        lambda caller: tickets.ticket_lanes(factory, caller, "owner"),
        lambda caller: tickets.ticket_counts(factory, caller, "owner", [OWNER]),
    ]
    for read in reads:
        # Filtered reads need a signed-in reader, like every board read.
        _refused(lambda read=read: read(FactoryCaller(None, project, LEVEL_MANAGE)))
    caller = _as(project, LEVEL_READ)
    assert len(tickets.list_tickets(factory, caller)["data"]) == 4

    first = tickets.list_tickets(factory, caller, owner=OWNER, limit=2)
    rest = tickets.list_tickets(factory, caller, owner=OWNER, after=first["next_cursor"], limit=2)
    assert rest["next_cursor"] is None
    assert [ticket["id"] for ticket in first["data"] + rest["data"]] == _newest_ids(filed[:3])
    in_review = tickets.list_tickets(factory, caller, owner=OWNER, stage_id="review")["data"]
    assert [ticket["id"] for ticket in in_review] == [filed[1]["id"]]
    # A cursor resumes only the owner and stage it came from.
    unfiltered = tickets.list_tickets(factory, caller, limit=1)["next_cursor"]
    for mismatched in (
        {"owner": PEER},
        {"owner": OWNER, "stage_id": "open"},
        {"owner": ""},
        {},
    ):
        message = _refused(
            lambda mismatched=mismatched: tickets.list_tickets(
                factory, caller, after=first["next_cursor"], **mismatched
            ),
            ErrorCode.INVALID_INPUT,
        ).message
        assert "different filter" in message
    for refused in (
        {"owner": OWNER, "after": unfiltered},
        {"owner": "a\x00b"},
        {"owner": "x" * 257},
        # The completed_since scan reads unfiltered tickets, so it takes no owner.
        {"owner": OWNER, "completed_since": 0},
        {"owner": "", "completed_since": 0},
    ):
        _refused(
            lambda refused=refused: tickets.list_tickets(factory, caller, **refused),
            ErrorCode.INVALID_INPUT,
        )
    # Owner lanes are the requesters' ids as they are, with no other name.
    assert tickets.ticket_lanes(factory, caller, "owner") == {
        "group": "owner",
        "lanes": [{"value": OWNER}, {"value": PEER}],
        "has_more": False,
        "next_cursor": None,
    }


def test_owner_filters_wait_for_exact_comparisons(
    factory: FactoryRuntime, project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    tickets.create_ticket(factory, _as(project), title="t")
    caller = _as(project, LEVEL_READ)
    monkeypatch.setattr(factory.tickets, "owner_comparisons_exact", lambda: False)
    owner_reads: list[Callable[[], object]] = [
        lambda: tickets.list_tickets(factory, caller, owner=OWNER),
        lambda: tickets.ticket_lanes(factory, caller, "owner"),
        lambda: tickets.ticket_counts(factory, caller, "owner", [OWNER]),
    ]
    for read in owner_reads:
        assert "owner" in _refused(read, ErrorCode.CONFLICT).message
    # A field tickets don't filter on is invalid, even where owner comparisons aren't exact.
    for unknown in (
        lambda: tickets.ticket_lanes(factory, caller, "assignee"),
        lambda: tickets.ticket_counts(factory, caller, "kind", ["bug"]),
    ):
        assert "not a ticket filter" in _refused(unknown, ErrorCode.INVALID_INPUT).message
    # Unfiltered lists don't compare owners, so they keep working.
    assert len(tickets.list_tickets(factory, caller)["data"]) == 1
    monkeypatch.setattr(factory.tickets, "owner_comparisons_exact", lambda: True)
    assert len(tickets.list_tickets(factory, caller, owner=OWNER)["data"]) == 1
    assert tickets.ticket_lanes(factory, caller, "owner")["lanes"] == [{"value": OWNER}]


def test_owner_lanes_and_counts_page_and_cap(
    factory: FactoryRuntime, project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    filed: dict[str, list[str]] = {}
    for filer in (_as(project), _as(project), _as(project, LEVEL_EDIT)):
        ticket = tickets.create_ticket(factory, filer, title="t")
        filed.setdefault(filer.user_id or "", []).append(ticket["id"])
    filed[""] = [_file_without_owner(factory, project) for _ in range(2)]
    caller = _as(project, LEVEL_READ)

    nobody = {"value": "", "no_value": True}
    lanes = tickets.ticket_lanes(factory, caller, "owner")
    assert lanes == {
        "group": "owner",
        "lanes": [{"value": OWNER}, {"value": PEER}, nobody],
        "has_more": False,
        "next_cursor": None,
    }
    # One lane a page: the cursor resumes its group, and the last page holds "no owner".
    with monkeypatch.context() as patch:
        patch.setattr(ticket_store, "FILTER_LANES_MAX", 1)
        first = tickets.ticket_lanes(factory, caller, "owner")
        assert first["lanes"] == [{"value": OWNER}] and first["has_more"]
        second = tickets.ticket_lanes(factory, caller, "owner", after=first["next_cursor"])
        assert second["lanes"] == [{"value": PEER}, nobody] and second["next_cursor"] is None
        refused = [
            # A cursor names its group, so another group's cursor isn't this one's.
            first["next_cursor"].replace("l1.owner.", "l1.other.", 1),
            # Stray characters a decoder would skip don't make another valid cursor.
            first["next_cursor"] + "!!!!",
            "l1.owner.!!",
            "x",
        ]
        for cursor in refused:
            _refused(
                lambda cursor=cursor: tickets.ticket_lanes(factory, caller, "owner", after=cursor),
                ErrorCode.INVALID_INPUT,
            )

    def listed(owner: str) -> set[str]:
        return {
            ticket["id"] for ticket in tickets.list_tickets(factory, caller, owner=owner)["data"]
        }

    assert listed(OWNER) == set(filed[OWNER])
    assert listed(PEER) == set(filed[PEER])
    assert listed("") == set(filed[""])

    monkeypatch.setattr(tickets, "FILTER_COUNT_MAX", 1)
    counts = tickets.ticket_counts(factory, caller, "owner", [OWNER, PEER, ""])
    assert [lane["stages"][0] for lane in counts["lanes"]] == [
        {"id": "open", "count": 1, "more": True},
        {"id": "open", "count": 1, "more": False},
        {"id": "open", "count": 1, "more": True},
    ]
    stage_ids = [stage["id"] for stage in counts["lanes"][0]["stages"]]
    assert stage_ids == ["open", "in_progress", "review", "done"]
    for values in ([], [f"user{n}@example.com" for n in range(9)]):
        _refused(
            lambda values=values: tickets.ticket_counts(factory, caller, "owner", values),
            ErrorCode.INVALID_INPUT,
        )
