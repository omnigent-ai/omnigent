"""Factory keeps a deployment's session ids, uuids or not, through its codec."""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from omnigent.errors import OmnigentError
from omnigent.factory.identity_store import SqlAlchemyProjectIdentityStore
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.factory.session_ids import UUID_SESSION_IDS
from omnigent.factory.ticket_store import (
    NOTIFICATION_DIGEST_PENDING,
    EventActor,
    SqlAlchemyProjectTicketStore,
    TicketChange,
    TicketStoreError,
    notification_singleton_recipient,
)
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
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


@pytest.mark.parametrize(
    "public_width,public_prefix,marker_link",
    [(width, "", None) for width in (0, 53, 54, 60, 61, 64)]
    + [
        (0, ".", None),
        pytest.param(61, "", False, id="raw-marker-without-link"),
        pytest.param(61, "", True, id="raw-marker-with-link"),
    ],
)
def test_attribution_preserves_deployment_session_id_widths(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    public_width: int,
    public_prefix: str,
    marker_link: bool | None,
) -> None:
    """Attribution's composite keys must retain deployment ids across their size boundaries."""
    from types import SimpleNamespace

    from omnigent.factory.beta import attribution_snapshot
    from omnigent.factory.beta.cost import total_key
    from omnigent.factory.beta.store import day_of
    from omnigent.factory.runtime import FactoryRuntime
    from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY
    from omnigent.stores.project_store.access import DefaultProjectAccessProvider

    codec = DecimalSessionIds(
        public_width, public_prefix, {42: "i"} if marker_link is not None else None
    )
    now = 1_800_000_000
    monkeypatch.setattr("omnigent.factory.ticket_store.now_epoch", lambda: now)
    project_id = _project(db_uri)
    tickets = SqlAlchemyProjectTicketStore(db_uri, session_ids=codec)
    made = SqlAlchemyProjectIdentityStore(db_uri, session_ids=codec).create_identity(
        project_id, actor_user_id=OWNER, name="Helper"
    )
    ticket = tickets.create_ticket(
        project_id,
        title="Activity attribution",
        description="",
        stage_id="open",
        actor=EventActor(user_id=OWNER, session_id="42"),
    )
    root_id = codec.to_public("0" * 30 + "2a")
    root = SimpleNamespace(
        id=root_id,
        root_conversation_id=root_id,
        project_id=project_id,
        labels={PROJECT_IDENTITY_LABEL_KEY: made.id},
    )
    family = {root.id: root}
    family.update(
        {
            key: SimpleNamespace(
                id=key, root_conversation_id=root.id, project_id=project_id, labels={}
            )
            for key in (codec.to_public("0" * 31 + "3"), codec.to_public("0" * 30 + "11"))
        }
    )
    other_root_id = codec.to_public(f"{99:032x}")
    if marker_link is not None:
        family[other_root_id] = SimpleNamespace(
            id=other_root_id,
            root_conversation_id=other_root_id,
            project_id=project_id,
            labels={PROJECT_IDENTITY_LABEL_KEY: made.id},
        )
    conversations = SimpleNamespace(
        get_conversations=lambda ids, **kwargs: {key: family[key] for key in ids if key in family},
        on_delete=lambda _callback: lambda: None,
    )
    runtime = FactoryRuntime(
        db_uri,
        enabled_for=lambda _: True,
        session_ids=lambda: codec,
        conversation_store=conversations,
        access_provider=DefaultProjectAccessProvider(),
    )
    try:
        yesterday = (day_of(now) - 1) * 86_400 + 3600
        monkeypatch.setattr("omnigent.factory.ticket_store.now_epoch", lambda: yesterday)
        fallback = tickets.create_ticket(
            project_id,
            title="Fallback attribution",
            description="",
            stage_id="open",
            actor=EventActor(user_id=OWNER),
        )
        if marker_link is not False:
            monkeypatch.setattr("omnigent.factory.ticket_store.now_epoch", lambda: now)
            tickets.link_session(project_id, fallback.id, "3")
            monkeypatch.setattr("omnigent.factory.ticket_store.now_epoch", lambda: yesterday + 60)
            tickets.link_session(project_id, fallback.id, "17")
        if marker_link is not None:
            other_ticket = tickets.create_ticket(
                project_id,
                title="Other root attribution",
                description="",
                stage_id="open",
                actor=EventActor(user_id=OWNER),
            )
            tickets.link_session(project_id, other_ticket.id, other_root_id)
            runtime.beta.add_to_totals(
                project_id,
                "cost_day",
                {total_key(day_of(yesterday), other_root_id): 13},
                field="micros",
            )
        # Non-raw public spellings can occur in ticket activity without cost rows.
        if not public_prefix:
            runtime.beta.add_to_totals(
                project_id, "cost_day", {total_key(day_of(yesterday), root.id): 11}, field="micros"
            )
            runtime.beta.add_to_totals(
                project_id, "cost_day", {total_key(day_of(now), root.id): 17}, field="micros"
            )
        for _ in range(100):
            result = attribution_snapshot.refresh_snapshot(runtime, project_id, days=2, now=now)
            if result["complete"]:
                break
        else:
            pytest.fail("The decimal-id attribution build did not finish")
        generation = result["generation"]
        activity_token = (
            root_id
            if marker_link is None and not public_prefix and public_width <= 53
            else "i:" + "0" * 30 + "2a"
        )
        link_token = (
            root_id
            if marker_link is None and not public_prefix and public_width <= 60
            else "i:" + "0" * 30 + "2a"
        )
        activity_rows = runtime.beta.list_docs(
            project_id, attribution_snapshot.ROWS_KIND, prefix=f"{generation}:a:"
        ).items
        assert f"{generation}:a:{activity_token}:{day_of(now):06d}:{ticket.id}" in {
            row.key for row in activity_rows
        }
        link_rows = runtime.beta.list_docs(
            project_id, attribution_snapshot.ROWS_KIND, prefix=f"{generation}:l:"
        ).items
        assert (
            f"{generation}:l:{link_token}:{fallback.id}" in {row.key for row in link_rows}
        ) == (marker_link is not False)
        total = 41 if marker_link is not None else (0 if public_prefix else 28)
        assert result["total_micros"] == total
        roles = attribution_snapshot.read_snapshot(runtime, project_id, dimension="role", days=2)
        assert roles["items"] == (
            [] if public_prefix else [{"identity_id": made.id, "micros": total}]
        )
        groups = attribution_snapshot.read_snapshot(
            runtime, project_id, dimension="ticket", days=2
        )
        expected = {} if public_prefix else {ticket.id: 17}
        if not public_prefix and marker_link is not False:
            expected[fallback.id] = 11
        if marker_link is not None:
            expected[other_ticket.id] = 13
            assert f"{generation}:l:i:{99:032x}:{other_ticket.id}" in {
                row.key for row in link_rows
            }
        assert {row["ticket_id"]: row["micros"] for row in groups["items"]} == expected
        assert groups["unattributed_role_micros"] == 0
        assert groups["unattributed_ticket_micros"] == (11 if marker_link is False else 0)
        assert sum(expected.values()) + groups["unattributed_ticket_micros"] == total
    finally:
        runtime.close()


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
