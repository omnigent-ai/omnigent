"""Factory keeps a deployment's session ids, uuids or not, through its codec."""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from omnigent.db.db_models import workspace_scope
from omnigent.entities import Conversation
from omnigent.errors import OmnigentError
from omnigent.factory.identity_store import (
    SqlAlchemyProjectIdentityStore,
    collect_lead_session_bindings,
)
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.factory.session_ids import UUID_SESSION_IDS, SessionIdCodec
from omnigent.factory.ticket_store import (
    NOTIFICATION_DIGEST_PENDING,
    EventActor,
    SqlAlchemyProjectTicketStore,
    TicketChange,
    TicketStoreError,
    notification_singleton_recipient,
)
from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY
from omnigent.stores.project_store.access import MAX_LEVELS_BATCH
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests._helpers.statements import recorded_statements
from tests.factory.test_project_settings import _stages

OWNER = "owner@example.com"


class DecimalSessionIds:
    """Decimal session ids with public padding or a prefix, stored as 16 bytes."""

    def __init__(
        self,
        public_width: int = 0,
        public_prefix: str = "",
        public_aliases: dict[int, str] | None = None,
    ) -> None:
        self.public_width = public_width
        self.public_prefix = public_prefix
        self.public_aliases = public_aliases or {}

    def to_stored(self, session_id: str | None) -> str | None:
        for number, alias in self.public_aliases.items():
            if session_id == alias:
                return f"{number:032x}"
        session_id = session_id.removeprefix(self.public_prefix) if session_id else None
        if not session_id or not session_id.isdigit() or int(session_id) >= 1 << 128:
            return None
        return f"{int(session_id):032x}"

    def to_public(self, stored: str) -> str:
        number = int(stored, 16)
        return self.public_aliases.get(
            number, self.public_prefix + str(number).zfill(self.public_width)
        )


DECIMAL = DecimalSessionIds()


@pytest.mark.parametrize("codec", [UUID_SESSION_IDS, DECIMAL], ids=["uuid", "decimal"])
def test_role_binding_checks_are_one_bounded_tenant_scoped_read(
    db_uri: str, codec: SessionIdCodec
) -> None:
    project_id = _project(db_uri)
    identities = SqlAlchemyProjectIdentityStore(db_uri, session_ids=codec)
    session_id = codec.to_public("0" * 30 + "12")
    lead = identities.get_lead(project_id, actor_user_id=OWNER)
    assert identities.set_active_session(project_id, lead.id, session_id)
    conversation = Conversation(
        id=session_id,
        root_conversation_id=session_id,
        project_id=project_id,
        labels={PROJECT_IDENTITY_LABEL_KEY: "orchestrator"},
        created_at=0,
        updated_at=0,
    )
    with recorded_statements(db_uri) as statements:
        assert identities.bound_session_ids([conversation]) == {session_id}
    reads = [sql for sql in statements if sql.lstrip().upper().startswith("SELECT")]
    assert len(reads) == 1, statements
    assert "FROM project_identities" in reads[0]
    assert "project_identities.active_session_id" in reads[0]
    assert "project_identities.instructions" not in reads[0]
    settings = SqlAlchemyFactorySettingsStore(db_uri, session_ids=codec)
    with collect_lead_session_bindings(True):
        assert settings.projects_turned_on({project_id: {"factory": {"enabled": True}}}) == {
            project_id
        }
        with recorded_statements(db_uri) as statements:
            assert identities.bound_session_ids([conversation]) == {session_id}
        assert statements == []
        with workspace_scope(7), recorded_statements(db_uri) as statements:
            assert identities.bound_session_ids([conversation]) == set()
        assert sum(sql.lstrip().upper().startswith("SELECT") for sql in statements) == 1
    assert identities.release_active_session(project_id, lead.id, session_id)
    with collect_lead_session_bindings(True):
        settings.projects_turned_on({project_id: {"factory": {"enabled": True}}})
        with recorded_statements(db_uri) as statements:
            assert identities.bound_session_ids([conversation]) == set()
        assert statements == []
    with recorded_statements(db_uri) as statements:
        assert identities.bound_session_ids([conversation]) == set()
    assert sum(sql.lstrip().upper().startswith("SELECT") for sql in statements) == 1
    with workspace_scope(7), recorded_statements(db_uri) as statements:
        assert identities.bound_session_ids([conversation]) == set()
    reads = [sql for sql in statements if sql.lstrip().upper().startswith("SELECT")]
    assert len(reads) == 1, statements
    assert "FROM project_identities" in reads[0]
    with recorded_statements(db_uri) as statements:
        assert identities.bound_session_ids([]) == set()
        with pytest.raises(ValueError, match="at most"):
            identities.bound_session_ids([conversation] * (MAX_LEVELS_BATCH + 1))
    assert statements == []


def _project(db_uri: str, *, enabled: bool = True) -> str:
    project_id = uuid.uuid4().hex
    SqlAlchemyProjectStore(db_uri).create(project_id, f"Board {project_id[:6]}", OWNER)
    if enabled:
        SqlAlchemyFactorySettingsStore(db_uri).update(
            project_id, actor_user_id=OWNER, changes={"enabled": True}
        )
    return project_id


def test_a_deployments_session_ids_round_trip_through_every_factory_store(
    db_uri: str,
) -> None:
    project_id = _project(db_uri)
    tickets = SqlAlchemyProjectTicketStore(db_uri, session_ids=DECIMAL)
    settings = SqlAlchemyFactorySettingsStore(db_uri, session_ids=DECIMAL)
    identities = SqlAlchemyProjectIdentityStore(db_uri, session_ids=DECIMAL)
    agent = EventActor(user_id=OWNER, session_id="42", agent_id=uuid.uuid4().hex)
    ticket = tickets.create_ticket(
        project_id, title="Fix it", description="", stage_id="review", actor=agent
    )
    [created] = tickets.list_events(project_id, ticket.id).items
    assert created.actor.session_id == "42"
    updated = tickets.update_ticket(project_id, ticket.id, actor=agent, title="Renamed")
    assert updated is not None and updated.title == "Renamed"
    assert tickets.latest_event(project_id, ticket.id, "updated").actor.session_id == "42"
    appended = tickets.append_event(project_id, ticket.id, kind="comment", payload={}, actor=agent)
    assert appended is not None and appended.actor.session_id == "42"
    [filtered] = tickets.list_events_of_kind(project_id, ticket.id, "comment").items
    assert filtered.id == appended.id and filtered.actor.session_id == "42"

    # Compact metadata uses the deployment codec, then keeps its public id opaque.
    candidate = tickets.append_event(
        project_id,
        ticket.id,
        kind="created",
        payload={"title": "Compact"},
        actor=agent,
        notification_state=NOTIFICATION_DIGEST_PENDING,
    )
    assert candidate is not None
    reserved = tickets.reserve_notification_singleton(candidate, session_id="00012")
    assert reserved is not None
    assert notification_singleton_recipient(reserved) == "12"
    replay = tickets.reserve_notification_singleton(candidate, session_id="17")
    assert replay == reserved
    [loaded] = [
        event
        for event in tickets.list_events(project_id, ticket.id).items
        if event.id == candidate.id
    ]
    assert notification_singleton_recipient(loaded) == "12"
    assert loaded.actor == agent and loaded.created_at == candidate.created_at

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


def test_a_session_id_the_codec_cant_store_is_refused_not_dropped(db_uri: str) -> None:
    project_id = _project(db_uri)
    tickets = SqlAlchemyProjectTicketStore(db_uri, session_ids=DECIMAL)
    settings = SqlAlchemyFactorySettingsStore(db_uri, session_ids=DECIMAL)
    identities = SqlAlchemyProjectIdentityStore(db_uri, session_ids=DECIMAL)
    person = EventActor(user_id=OWNER)
    ticket = tickets.create_ticket(
        project_id, title="Fix it", description="", stage_id="review", actor=person
    )
    a_uuid = "a" * 32
    with pytest.raises(TicketStoreError):
        tickets.link_session(project_id, ticket.id, a_uuid)
    [created] = tickets.list_events(project_id, ticket.id).items
    with pytest.raises(TicketStoreError):
        tickets.reserve_notification_singleton(created, session_id=a_uuid)
    with pytest.raises(TicketStoreError):
        tickets.append_event(
            project_id, ticket.id, kind="comment", payload={}, actor=EventActor(session_id=a_uuid)
        )
    # Stage moves reject actor sessions the codec cannot store.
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
