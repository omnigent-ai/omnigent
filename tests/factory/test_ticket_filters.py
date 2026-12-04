"""Write-through filter projections for every ticket writer."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import select, update

from omnigent.db.db_models import SqlProject, SqlProjectTicket
from omnigent.factory import ticket_store
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.factory.session_ids import UUID_SESSION_IDS
from omnigent.factory.ticket_kinds import is_kind_id, project_kinds
from omnigent.factory.ticket_store import (
    EventActor,
    SqlAlchemyProjectTicketStore,
    TicketChange,
    move_locked_ticket,
    owner_filter_id,
)
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore, encode_config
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


@pytest.mark.parametrize(
    "writer,kind,expected",
    [
        (writer, kind, expected)
        for writer in ("create", "update", "edit", "move")
        for kind, expected in (("bug", "bug"), ("customer_note", None), ("none", "none"))
    ]
    + [("create", kind, None) for kind in ("private prose", "Bug", "a" * 65)],
)
def test_every_writer_only_projects_allowlisted_kinds(
    tickets: SqlAlchemyProjectTicketStore,
    project: str,
    writer: str,
    kind: str,
    expected: str | None,
) -> None:
    if kind == "none":
        with tickets._session_immediate("configure_literal_kind") as session:
            row = session.get(SqlProject, (0, project))
            row.config = encode_config(
                {
                    "factory": {
                        "enabled": True,
                        "kinds": [{"id": "none", "name": "None"}],
                    }
                }
            )
    labels = [{"key": "kind", "value": kind}, {"key": "assignee", "value": f"identity:{ROLE}"}]
    requested_by = {"bug": "BuildBot", "customer_note": "buildbot", "none": "none"}.get(
        kind, OWNER.upper()
    )
    ticket = _create(
        tickets,
        project,
        labels if writer == "create" else [],
        requested_by=requested_by,
    )
    if kind == "none" and writer != "create":
        with tickets._session_immediate("seed_old_literal_projection") as session:
            session.execute(update(SqlProjectTicket).values(owner_id=None, kind=None))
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
    assert _columns(tickets, project, ticket) == (
        requested_by,
        ROLE,
        expected,
    )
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


@pytest.mark.parametrize(
    "value,expected",
    [
        ("bug", True),
        ("none", True),
        ("Bug", False),
        ("", False),
        ("a" * 64, True),
        ("a" * 65, False),
    ],
)
def test_kind_id_requires_valid_syntax(value: str, expected: bool) -> None:
    assert is_kind_id(value) is expected


@pytest.mark.parametrize(
    "assignee", [None, "", "Role name", "person@example.test", ROLE, f"identity:{'Z' * 32}"]
)
def test_removing_labels_clears_columns_and_person_assignees_have_no_role(
    tickets: SqlAlchemyProjectTicketStore, project: str, assignee: str | None
) -> None:
    ticket = _create(
        tickets,
        project,
        [{"key": "kind", "value": "fix"}, {"key": "assignee", "value": f"identity:{ROLE}"}],
    )
    tickets.update_ticket(
        project,
        ticket,
        actor=ACTOR,
        labels=[] if assignee is None else [{"key": "assignee", "value": assignee}],
    )
    assert _columns(tickets, project, ticket) == (OWNER, None, None)


@pytest.mark.parametrize("unlisted_kind", ["bug", "none"])
def test_custom_kind_list_is_used_by_writer(
    tickets: SqlAlchemyProjectTicketStore, project: str, unlisted_kind: str
) -> None:
    with tickets._session_immediate("custom_kinds") as session:
        row = session.get(SqlProject, (0, project))
        row.config = (
            '{"factory":{"enabled":true,"kinds":[{"id":"incident","name":"Incident"},'
            '{"id":"private prose","name":"Legacy"}]}}'
        )
    ticket = _create(tickets, project, [{"key": "kind", "value": "incident"}])
    assert _columns(tickets, project, ticket)[2] == "incident"
    tickets.update_ticket(
        project, ticket, actor=ACTOR, labels=[{"key": "kind", "value": unlisted_kind}]
    )
    assert _columns(tickets, project, ticket)[2] is None
    assert project_kinds({"factory": {"kinds": ["incident", "private prose", 1]}}) == {"incident"}
    assert project_kinds({"factory": {"kinds": "bug"}}) == set()
    assert (
        project_kinds({"factory": {"kinds": [{"name": "bug"}, {"id": 1}, {"id": "Bug"}]}}) == set()
    )


@pytest.mark.parametrize("labels", [[], [{"key": "kind", "value": "bug"}]])
def test_projection_write_avoids_extra_flush_and_unused_project_read(
    tickets: SqlAlchemyProjectTicketStore, project: str, labels: list[dict[str, str]]
) -> None:
    ticket = _create(tickets, project, [])
    with recorded_statements(engines=[tickets._engine]) as statements:
        tickets.update_ticket(project, ticket, actor=ACTOR, title="Updated", labels=labels)
    assert sum(statement.startswith("UPDATE project_tickets") for statement in statements) == 1
    project_reads = [statement for statement in statements if "FROM projects" in statement]
    assert len(project_reads) == bool(labels)
    assert _columns(tickets, project, ticket) == (OWNER, None, "bug" if labels else None)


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


@pytest.mark.parametrize("writer", ["create", "update", "edit", "move"])
def test_each_writer_emits_all_filter_columns(
    tickets: SqlAlchemyProjectTicketStore, project: str, writer: str
) -> None:
    labels = [{"key": "kind", "value": "bug"}, {"key": "assignee", "value": f"identity:{ROLE}"}]
    ticket = None
    if writer != "create":
        ticket = _create(tickets, project, labels)
        with tickets._session_immediate("seed_missing_filter_columns") as session:
            session.execute(
                update(SqlProjectTicket)
                .where(SqlProjectTicket.project_id == project, SqlProjectTicket.id == ticket)
                .values(owner_id=None, assignee_id=None, kind=None)
            )
    with recorded_statements(engines=[tickets._engine]) as statements:
        if writer == "create":
            ticket = _create(tickets, project, labels)
        elif writer == "update":
            tickets.update_ticket(project, ticket, actor=ACTOR, title="Updated")
        elif writer == "edit":
            tickets.edit_ticket(
                project, ticket, actor=ACTOR, edit=lambda *args: TicketChange(title="Updated")
            )
        else:
            with tickets._session_immediate("move_ticket") as session:
                row = session.get(SqlProjectTicket, (0, project, ticket), with_for_update=True)
                assert row is not None
                move_locked_ticket(
                    session,
                    row,
                    "done",
                    latest_update="Done",
                    payload={},
                    actor=ACTOR,
                    session_ids=UUID_SESSION_IDS,
                )
    writes = [
        sql
        for sql in statements
        if sql.startswith(("INSERT INTO project_tickets ", "UPDATE project_tickets "))
    ]
    assert len(writes) == 1
    for column in ("owner_id", "assignee_id", "kind"):
        assert column in writes[0]
    assert _columns(tickets, project, ticket) == (OWNER, ROLE, "bug")
