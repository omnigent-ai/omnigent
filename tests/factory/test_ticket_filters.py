"""Write-through filter projections for every ticket writer."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import select, update

from omnigent.db.db_models import SqlProjectTicket
from omnigent.factory import ticket_store
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.factory.session_ids import UUID_SESSION_IDS
from omnigent.factory.ticket_store import (
    EventActor,
    SqlAlchemyProjectTicketStore,
    TicketChange,
    move_locked_ticket,
    owner_filter_id,
)
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests._helpers.statements import recorded_statements

OWNER = "owner@example.test"
ACTOR = EventActor(user_id=OWNER)
ROLE = "a" * 32


@pytest.fixture
def tickets(db_uri: str) -> SqlAlchemyProjectTicketStore:
    return SqlAlchemyProjectTicketStore(db_uri)


@pytest.fixture
def project(db_uri: str) -> str:
    project_id = uuid.uuid4().hex
    SqlAlchemyProjectStore(db_uri).create(project_id, "Board", OWNER)
    SqlAlchemyFactorySettingsStore(db_uri).update(
        project_id, actor_user_id=OWNER, changes={"enabled": True}
    )
    return project_id


def _create(
    tickets: SqlAlchemyProjectTicketStore,
    project: str,
    labels: list[dict[str, str]],
    *,
    requested_by: str = OWNER,
) -> str:
    return tickets.create_ticket(
        project,
        title="Work",
        description="",
        stage_id="open",
        actor=ACTOR,
        requested_by=requested_by,
        labels=labels,
    ).id


def _columns(tickets: SqlAlchemyProjectTicketStore, project: str, ticket: str) -> tuple[Any, ...]:
    with tickets._session("inspect_ticket_filters") as session:
        return tuple(
            session.execute(
                select(
                    SqlProjectTicket.owner_id, SqlProjectTicket.assignee_id, SqlProjectTicket.kind
                ).where(
                    SqlProjectTicket.workspace_id == ticket_store.current_workspace_id(),
                    SqlProjectTicket.project_id == project,
                    SqlProjectTicket.id == ticket,
                )
            ).one()
        )


@pytest.mark.parametrize("writer", ["create", "update", "edit", "move"])
@pytest.mark.parametrize("requested_by", [OWNER.upper(), "BuildBot", "buildbot", "none"])
def test_every_writer_keeps_only_the_owner_filter(
    tickets: SqlAlchemyProjectTicketStore,
    project: str,
    writer: str,
    requested_by: str,
) -> None:
    labels = [{"key": "kind", "value": "bug"}, {"key": "assignee", "value": f"identity:{ROLE}"}]
    ticket = _create(
        tickets, project, labels if writer == "create" else [], requested_by=requested_by
    )
    if writer != "create":
        with tickets._session_immediate("seed_missing_owner_filter") as session:
            session.execute(update(SqlProjectTicket).values(owner_id=None))
    if writer == "update":
        tickets.update_ticket(project, ticket, actor=ACTOR, labels=labels)
    elif writer == "edit":
        tickets.edit_ticket(
            project, ticket, actor=ACTOR, edit=lambda *args: TicketChange(labels=labels)
        )
    elif writer == "move":
        with tickets._session_immediate("move_ticket") as session:
            row = session.get(SqlProjectTicket, (0, project, ticket), with_for_update=True)
            assert row is not None
            row.labels = labels
            move_locked_ticket(
                session,
                row,
                "done",
                latest_update="Done",
                payload={},
                actor=ACTOR,
                session_ids=UUID_SESSION_IDS,
            )
    assert _columns(tickets, project, ticket) == (requested_by, None, None)
    assert tickets.get_ticket(project, ticket).labels == labels


@pytest.mark.parametrize(
    "value,expected",
    [
        (None, None),
        ("", None),
        ("none", "none"),
        ("NONE", "NONE"),
        ("BuildBot", "BuildBot"),
        ("buildbot", "buildbot"),
        ("Équipe", "Équipe"),
        ("équipe", "équipe"),
        (OWNER.upper(), OWNER.upper()),
        ("none@example.test", "none@example.test"),
    ],
)
def test_owner_filter_id_preserves_canonical_identity(
    value: str | None, expected: str | None
) -> None:
    assert owner_filter_id(value) == expected


@pytest.mark.parametrize("labels", [[], [{"key": "kind", "value": "bug"}]])
def test_projection_write_avoids_extra_flush_and_unused_project_read(
    tickets: SqlAlchemyProjectTicketStore, project: str, labels: list[dict[str, str]]
) -> None:
    ticket = _create(tickets, project, [])
    with recorded_statements(engines=[tickets._engine]) as statements:
        tickets.update_ticket(project, ticket, actor=ACTOR, title="Updated", labels=labels)
    assert sum(statement.startswith("UPDATE project_tickets") for statement in statements) == 1
    project_reads = [statement for statement in statements if "FROM projects" in statement]
    assert project_reads == []
    assert _columns(tickets, project, ticket) == (OWNER, None, None)


def test_legacy_missing_label_value_survives_a_write(
    tickets: SqlAlchemyProjectTicketStore, project: str
) -> None:
    ticket = _create(tickets, project, [])
    with tickets._session_immediate("seed_legacy_label") as session:
        row = session.get(SqlProjectTicket, (0, project, ticket))
        row.labels = [{"key": "kind"}]
    tickets.update_ticket(project, ticket, actor=ACTOR, title="Renamed")
    assert _columns(tickets, project, ticket)[2] is None
    assert tickets.get_ticket(project, ticket).labels == [{"key": "kind"}]
