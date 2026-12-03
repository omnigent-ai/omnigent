"""Factory keeps a deployment's session ids, uuids or not, through its codec."""

from __future__ import annotations

import ast
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from omnigent.db.db_models import workspace_scope
from omnigent.errors import OmnigentError
from omnigent.factory.identity_store import SqlAlchemyProjectIdentityStore
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.factory.session_ids import UUID_SESSION_IDS
from omnigent.factory.stages import default_stages
from omnigent.factory.ticket_store import (
    EventActor,
    SqlAlchemyProjectTicketStore,
    TicketChange,
    TicketStoreError,
)
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore

OWNER = "owner@example.com"


class DecimalSessionIds:
    """Session ids that are decimal numbers, stored as their 16 bytes."""

    def to_stored(self, session_id: str | None) -> str | None:
        if not session_id or not session_id.isdigit() or int(session_id) >= 1 << 128:
            return None
        return f"{int(session_id):032x}"

    def to_public(self, stored: str) -> str:
        return str(int(stored, 16))


DECIMAL = DecimalSessionIds()


def _project(db_uri: str, *, enabled: bool = True) -> str:
    project_id = uuid.uuid4().hex
    SqlAlchemyProjectStore(db_uri).create(project_id, f"Board {project_id[:6]}", OWNER)
    if enabled:
        SqlAlchemyFactorySettingsStore(db_uri).update(
            project_id, actor_user_id=OWNER, changes={"enabled": True}
        )
    return project_id


def _stages(*ids: str) -> dict[str, object]:
    names = {stage.id: stage.name for stage in default_stages().stages}
    return {"stages": [{"id": stage_id, "name": names[stage_id]} for stage_id in ids]}


def _round_trips(tickets: Any, settings: Any, identities: Any, project_id: str) -> None:
    """Decimal session ids come back as written from every place Factory keeps one."""
    agent = EventActor(user_id=OWNER, session_id="42", agent_id=uuid.uuid4().hex)
    ticket = tickets.create_ticket(
        project_id, title="Fix it", description="", stage_id="review", actor=agent
    )
    [created] = tickets.list_events(project_id, ticket.id).items
    assert created.actor.session_id == "42"
    appended = tickets.append_event(project_id, ticket.id, kind="comment", payload={}, actor=agent)
    assert appended is not None and appended.actor.session_id == "42"

    # Links page in stored order with decimal cursors, and unlink by decimal id.
    for session_id in ("17", "3", "123456789012345678901234567890"):
        linked = tickets.link_session(project_id, ticket.id, session_id)
        assert linked is not None and linked.session_id == session_id
    first = tickets.ticket_sessions(project_id, ticket.id, limit=2)
    assert [link.session_id for link in first.items] == ["3", "17"]
    assert first.next_cursor == "17"
    rest = tickets.ticket_sessions(project_id, ticket.id, after=first.next_cursor, limit=2)
    assert [link.session_id for link in rest.items] == ["123456789012345678901234567890"]
    assert tickets.linked_ticket_sessions(project_id, ticket.id, ["17", "3", "99"]) == {"17", "3"}
    newest = tickets.ticket_sessions(project_id, ticket.id, limit=1, newest_first=True)
    seen = [link.session_id for link in newest.items]
    while newest.next_cursor is not None:
        newest = tickets.ticket_sessions(
            project_id, ticket.id, limit=1, newest_first=True, after=newest.next_cursor
        )
        seen.extend(link.session_id for link in newest.items)
    assert len(seen) == 3 and set(seen) == {"17", "3", "123456789012345678901234567890"}
    assert tickets.unlink_session(project_id, ticket.id, "17") is True
    assert tickets.unlink_session(project_id, ticket.id, "17") is False

    def edit(project: Any, current: Any, latest: Any) -> TicketChange:
        assert latest.actor.session_id == "42"
        return TicketChange(title="Updated", comment={"text": "Reply"}, events=[("execution", {})])

    changed = tickets.edit_ticket(
        project_id, ticket.id, actor=agent, edit=edit, latest_kind="comment"
    )
    assert changed is not None
    assert all(event.actor.session_id == "42" for event in changed[1])
    assert all(
        event.actor.session_id == "42"
        for event in tickets.recent_events(project_id, ticket.id, "comment", before=100)
    )
    # A stage edit's move records its actor's session too.
    settings.update_stages(
        project_id,
        actor=agent,
        document=_stages("open", "done"),
        moves={"in_progress": "done", "review": "done"},
    )
    moved = tickets.latest_event(project_id, ticket.id, "updated")
    assert moved is not None and moved.actor.session_id == "42"

    made = identities.create_identity(
        project_id, actor_user_id=OWNER, name="Helper", created_by_session_id="9"
    )
    assert made.created_by_session_id == "9"
    assert identities.set_active_session(project_id, made.id, "12") is True
    current = identities.get_identity(project_id, made.id)
    assert current is not None and current.active_session_id == "12"
    assert current.created_by_session_id == "9"
    listed = {item.id: item for item in identities.list_identities(project_id).items}
    assert listed[made.id].active_session_id == "12"
    assert not identities.set_active_session(project_id, made.id, "14", expected="13")
    assert not identities.set_active_session(project_id, made.id, "14", expected="invalid")
    assert identities.set_active_session(project_id, made.id, "14", expected="12")
    assert identities.set_active_session(project_id, made.id, None, expected="14")
    assert identities.get_identity(project_id, made.id).active_session_id is None


def test_a_deployments_session_ids_round_trip_through_every_factory_store(db_uri: str) -> None:
    project_id = _project(db_uri)
    _round_trips(
        SqlAlchemyProjectTicketStore(db_uri, session_ids=DECIMAL),
        SqlAlchemyFactorySettingsStore(db_uri, session_ids=DECIMAL),
        SqlAlchemyProjectIdentityStore(db_uri, session_ids=DECIMAL),
        project_id,
    )


def test_a_session_id_the_codec_cant_store_is_refused_not_dropped(db_uri: str) -> None:
    project_id = _project(db_uri)
    tickets = SqlAlchemyProjectTicketStore(db_uri, session_ids=DECIMAL)
    settings = SqlAlchemyFactorySettingsStore(db_uri, session_ids=DECIMAL)
    identities = SqlAlchemyProjectIdentityStore(db_uri, session_ids=DECIMAL)
    person = EventActor(user_id=OWNER)
    ticket = tickets.create_ticket(
        project_id, title="Fix it", description="", stage_id="review", actor=person
    )
    a_uuid = uuid.uuid4().hex
    with pytest.raises(TicketStoreError):
        tickets.link_session(project_id, ticket.id, a_uuid)
    with pytest.raises(TicketStoreError):
        tickets.append_event(
            project_id, ticket.id, kind="comment", payload={}, actor=EventActor(session_id=a_uuid)
        )
    # A stage move used to drop an unreadable actor session; now it refuses it.
    with pytest.raises(TicketStoreError):
        settings.update_stages(
            project_id,
            actor=EventActor(user_id=OWNER, session_id=a_uuid),
            document=_stages("open", "done"),
            moves={"in_progress": "done", "review": "done"},
        )
    with pytest.raises(TicketStoreError):
        tickets.ticket_sessions(project_id, ticket.id, after=a_uuid)
    with pytest.raises(OmnigentError):
        identities.create_identity(
            project_id, actor_user_id=OWNER, name="Helper", created_by_session_id=a_uuid
        )
    made = identities.create_identity(project_id, actor_user_id=OWNER, name="Other")
    assert identities.set_active_session(project_id, made.id, a_uuid) is False
    # The default still reads uuids in any spelling, and only those.
    assert UUID_SESSION_IDS.to_stored(str(uuid.UUID(a_uuid))) == a_uuid
    assert UUID_SESSION_IDS.to_stored("42") is None


def test_session_columns_never_bypass_the_codec() -> None:
    parsers = {"parse_id", "_require_id", "normalize_uuid", "uuid_to_bytes"}
    factory = Path(__file__).resolve().parents[2] / "omnigent" / "factory"
    violations = []
    for path in sorted(factory.rglob("*.py")):
        if path.name == "session_ids.py":
            continue
        for node in ast.walk(ast.parse(path.read_text())):
            if not isinstance(node, ast.Call):
                continue
            name = getattr(node.func, "id", None) or getattr(node.func, "attr", None)
            if name not in parsers:
                continue
            for argument in [*node.args, *(keyword.value for keyword in node.keywords)]:
                identifier = getattr(argument, "id", None) or getattr(argument, "attr", "")
                if identifier.endswith("session_id"):
                    violations.append(f"{path.name}:{node.lineno}: {ast.unparse(node)}")
    assert violations == []


@pytest.fixture(autouse=True)
def _default_workspace() -> Iterator[None]:
    with workspace_scope(0):
        yield
