"""Ticket privacy, wait/session interpretation and bounded database work."""

import contextlib
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest
import sqlalchemy as sa

from omnigent.db.db_models import (
    PROJECT_TICKET_EVENT_PAYLOAD_MAX_STORED_BYTES,
    SqlProjectTicket,
    SqlProjectTicketCounter,
    SqlProjectTicketEvent,
    workspace_scope,
)
from omnigent.db.envelope import seal_envelopes
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory import ticket_store, tickets
from omnigent.factory.access import FactoryCaller
from omnigent.factory.runtime import FactoryRuntime
from omnigent.factory.share_provider import SqlProjectShareProvider
from omnigent.factory.ticket_store import (
    EventActor,
    SqlAlchemyProjectTicketStore,
    TicketStoreError,
)
from omnigent.server.auth import LEVEL_EDIT, LEVEL_MANAGE, LEVEL_READ
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.project_store.access import DefaultProjectAccessProvider
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests._helpers.factory_followups import saved_ticket_digest
from tests._helpers.statements import recorded_statements
from tests.server.conftest import _sqlite_db_template as _sqlite_db_template
from tests.server.conftest import mock_llm as mock_llm
from tests.server.conftest import runtime_init as runtime_init
from tests.server.routes.test_factory_routes import AS_ALICE
from tests.server.routes.test_factory_routes import server as server
from tests.server.test_project_access_provider import ALICE

ACTOR = EventActor(user_id=ALICE)


@pytest.fixture
def store(db_uri: str, project: str) -> Any:
    with workspace_scope(0):
        SqlAlchemyProjectStore(db_uri).create(project, "Ticket contracts", ALICE)
        yield SqlAlchemyProjectTicketStore(db_uri)


@pytest.fixture
def ticket(store: Any, project: str) -> Any:
    return _create(store, project)


@pytest.fixture
def service(store: Any, db_uri: str, project: str) -> Any:
    factory = FactoryRuntime(
        db_uri,
        enabled_for=lambda _owner: True,
        access_provider=SqlProjectShareProvider(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
    )
    owner = factory.settings.update(project, actor_user_id=ALICE, changes={"enabled": True})
    try:
        yield factory, FactoryCaller(ALICE, owner, LEVEL_MANAGE)
    finally:
        factory.close()


@contextlib.contextmanager
def queries(store: Any) -> Any:
    captured = []

    def capture(
        _conn: Any, _cursor: Any, _sql: Any, _params: Any, context: Any, _many: Any
    ) -> None:
        if isinstance(context.invoked_statement, sa.sql.Select):
            captured.append(context.invoked_statement)

    sa.event.listen(store._engine, "before_cursor_execute", capture)
    try:
        yield captured
    finally:
        sa.event.remove(store._engine, "before_cursor_execute", capture)


def _filter_columns(store: Any, ticket: Any, *columns: str) -> tuple[Any, ...]:
    with store._session("read_test_filter_columns") as session:
        return tuple(
            session.execute(
                sa.select(*(getattr(SqlProjectTicket, name) for name in columns)).where(
                    SqlProjectTicket.workspace_id == 0,
                    SqlProjectTicket.project_id == ticket.project_id,
                    SqlProjectTicket.id == ticket.id,
                )
            ).one()
        )


def _seed_events(store: Any, ticket: Any, count: int, **columns: Any) -> None:
    with store._engine.begin() as connection:
        template = dict(
            connection.execute(
                sa.select(SqlProjectTicketEvent.__table__)
                .where(SqlProjectTicketEvent.ticket_id == ticket.id)
                .limit(1)
            )
            .mappings()
            .one()
        )
        connection.execute(
            sa.insert(SqlProjectTicketEvent.__table__),
            [
                {
                    **template,
                    "id": uuid.uuid4().hex,
                    "position": index,
                    **{
                        name: value(index) if callable(value) else value
                        for name, value in columns.items()
                    },
                }
                for index in range(1, count + 1)
            ],
        )


def test_service_permissions(db_uri: str) -> None:
    """Guards caller and local owner permissions as a critical security grid."""
    factory = FactoryRuntime(
        db_uri,
        enabled_for=lambda _owner: True,
        access_provider=DefaultProjectAccessProvider(),
        conversation_store=SqlAlchemyConversationStore(db_uri),
    )
    try:
        project = uuid.uuid4().hex
        SqlAlchemyProjectStore(db_uri).create(project, "Permissions", ALICE)
        owned = factory.settings.update(project, actor_user_id=ALICE, changes={"enabled": True})
        owner = FactoryCaller(ALICE, owned, LEVEL_MANAGE)
        filed = tickets.create_ticket(factory, owner, title="Owned")
        actions = [
            (LEVEL_EDIT, tickets.create_ticket, {"title": "Refused"}),
            (LEVEL_EDIT, tickets.comment_on_ticket, {"ticket_id": filed["id"], "text": "Refused"}),
            (LEVEL_EDIT, tickets.update_ticket, {"ticket_id": filed["id"]}),
            (LEVEL_EDIT, tickets.update_ticket, {"ticket_id": uuid.uuid4().hex}),
            (
                LEVEL_EDIT,
                tickets.link_session,
                {"ticket_id": filed["id"], "session_id": uuid.uuid4().hex},
            ),
            (
                LEVEL_EDIT,
                tickets.unlink_session,
                {"ticket_id": filed["id"], "session_id": uuid.uuid4().hex},
            ),
            (LEVEL_READ, tickets.get_ticket, {"ticket_id": filed["id"]}),
            (LEVEL_READ, tickets.list_tickets, {}),
            (LEVEL_READ, tickets.list_events, {"ticket_id": filed["id"]}),
            (LEVEL_READ, tickets.list_sessions, {"ticket_id": filed["id"]}),
            (LEVEL_READ, tickets.related_tickets, {"ticket_id": filed["id"]}),
            (LEVEL_READ, tickets.pull_requests, {"ticket_id": filed["id"]}),
            (LEVEL_READ, tickets.search_tickets, {"query": "Owned"}),
            (LEVEL_READ, tickets.ticket_summary, {}),
            (LEVEL_READ, tickets.ticket_lanes, {"field": "owner"}),
            (LEVEL_READ, tickets.ticket_counts, {"field": "owner", "values": [""]}),
        ]
        for user, level in (
            ("viewer@example.test", LEVEL_READ),
            (None, LEVEL_MANAGE),
            ("visitor@example.test", 0),
        ):
            reader = FactoryCaller(user, owned, level)
            for required, action, args in actions:
                if user is not None and level >= required:
                    action(factory, reader, **args)
                    continue
                with recorded_statements(engines=[factory.tickets._engine]) as statements:
                    with pytest.raises(OmnigentError) as error:
                        action(factory, reader, **args)
                assert error.value.code == ErrorCode.FORBIDDEN
                assert statements == []
        local = uuid.uuid4().hex
        SqlAlchemyProjectStore(db_uri).create(local, "Local work", None)
        local_project = factory.settings.update(
            local, actor_user_id=None, changes={"enabled": True}
        )
        local_owner = FactoryCaller(None, local_project, LEVEL_MANAGE)
        filed = tickets.create_ticket(factory, local_owner, title="Local ticket")
        assert tickets.get_ticket(factory, local_owner, filed["id"])["id"] == filed["id"]
        tickets.comment_on_ticket(factory, local_owner, filed["id"], text="Local comment")
        before = tickets.list_events(factory, local_owner, filed["id"])
        tickets.update_ticket(factory, local_owner, filed["id"])
        assert tickets.list_events(factory, local_owner, filed["id"]) == before
        session_id = uuid.uuid4().hex
        tickets.link_session(factory, local_owner, filed["id"], session_id)
        assert [
            row["session_id"]
            for row in tickets.list_sessions(factory, local_owner, filed["id"])["data"]
        ] == [session_id]
    finally:
        factory.close()


@pytest.mark.parametrize("field,limit", [("comment", 2000), ("title", 3), ("assignee", 256)])
def test_scanner_failure_redacts(
    field: str, limit: int, monkeypatch: pytest.MonkeyPatch, caplog: Any
) -> None:
    """Guards the critical fail-closed privacy grid when the scanner fails."""

    def unavailable(_text: str) -> Any:
        raise RuntimeError("private scanner details")

    monkeypatch.setattr(tickets.redaction, "redact_log_text_with_hits", unavailable)
    caller = FactoryCaller(
        ALICE, SimpleNamespace(id=uuid.uuid4().hex), LEVEL_MANAGE, uuid.uuid4().hex
    )
    found: list[Any] = []
    if field == "assignee":
        with pytest.raises(OmnigentError):
            tickets._scanned_labels(caller, [{"key": "assignee", "value": "role"}], found)
    else:
        assert (
            tickets._scanned(caller, field, "Private text", limit, found) == "[REDACTED]"[:limit]
        )
        assert found == [{"field": field, "rules": [tickets.SCAN_FAILED_RULE]}]
    assert "private" not in caplog.text.lower()


@pytest.mark.parametrize("workspace", [0, 99])
@pytest.mark.parametrize("operation", ["append", "link", "ticket", "project", "interrupted"])
def test_same_id_workspace_isolation(
    store: Any,
    project: str,
    ticket: Any,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    workspace: int,
    operation: str,
) -> None:
    """Guards same-ID isolation and rollback, critical data-safety properties kept as a grid."""
    with workspace_scope(99):
        SqlAlchemyProjectStore(db_uri).create(project, "Other workspace", ALICE)
        other = _create(store, project, "Private workspace")
        with store._engine.begin() as connection:
            for model, column in (
                (SqlProjectTicket, SqlProjectTicket.id),
                (SqlProjectTicketEvent, SqlProjectTicketEvent.ticket_id),
            ):
                assert (
                    connection.execute(
                        sa.update(model)
                        .where(model.workspace_id == 99, column == other.id)
                        .values({column.key: ticket.id})
                    ).rowcount
                    == 1
                )
    session_id = uuid.uuid4().hex

    def snapshot() -> Any:
        return (
            store.get_ticket(project, ticket.id),
            store.list_events(project, ticket.id),
            store.ticket_sessions(project, ticket.id),
        )

    before = {}
    for scope in (0, 99):
        with workspace_scope(scope):
            assert (
                store.link_session(
                    project, ticket.id, session_id, involvement=f"Workspace {scope}"
                )
                is not None
            )
            before[scope] = snapshot()
    with workspace_scope(workspace):
        if operation == "append":
            event = store.append_event(
                project, ticket.id, kind="comment", payload={"text": "Scoped comment"}, actor=ACTOR
            )
            assert event is not None and event.workspace_id == workspace
            assert store.list_events(project, ticket.id).items[-1] == event
            assert store.get_ticket(project, ticket.id).comment_count == 1
        elif operation == "link":
            link = store.link_session(project, ticket.id, session_id, involvement="Updated")
            assert link is not None and link.involvement == "Updated"
            assert store.ticket_sessions(project, ticket.id).items == [link]
        else:
            if operation == "interrupted":
                monkeypatch.setattr(ticket_store, "DELETE_BATCH", 2)
                for _ in range(2):
                    store.append_event(project, ticket.id, kind="comment", payload={}, actor=ACTOR)
                first = store.delete_project_ticket_batch(project)
                assert first == {"deleted": 0, "removed_rows": 2, "remaining": 1}
                committed = snapshot()

                def interrupted(_conn: Any, _cursor: Any, sql: str, *_args: Any) -> None:
                    if (
                        sql.lstrip().upper().startswith("SELECT")
                        and "FROM project_ticket_sessions" in sql
                    ):
                        raise RuntimeError("Interrupted child cleanup")

                sa.event.listen(store._engine, "before_cursor_execute", interrupted)
                try:
                    with pytest.raises(RuntimeError, match="Interrupted child cleanup"):
                        store.delete_project_ticket_batch(project)
                finally:
                    sa.event.remove(store._engine, "before_cursor_execute", interrupted)
                assert snapshot() == committed
            if operation == "ticket":
                assert store.delete_ticket(project, ticket.id)
            else:
                for _ in range(3):
                    progress = store.delete_project_ticket_batch(project)
                    if progress["remaining"] == 0:
                        break
                assert progress["remaining"] == 0
            assert store.get_ticket(project, ticket.id) is None
            assert store.list_events(project, ticket.id).items == []
            assert store.ticket_sessions(project, ticket.id).items == []
    with workspace_scope(99 - workspace):
        assert snapshot() == before[99 - workspace]


@pytest.mark.parametrize("outbox", [False, True])
def test_mysql_range_plans(store: Any, project: str, ticket: Any, outbox: bool) -> None:
    """Guards MySQL index work; source inspection cannot establish an actual execution plan."""
    if store._dialect != "mysql":
        pytest.skip("MySQL execution plans")
    _seed_events(store, ticket, 1000, notification_state=lambda index: 0 if index >= 999 else 1)
    plans = []

    def explain(conn: Any, _cursor: Any, sql: str, args: Any, *_rest: Any) -> None:
        if sql.lstrip().upper().startswith("SELECT") and "project_ticket_events" in sql:
            with conn.connection.cursor() as probe:
                probe.execute("EXPLAIN " + sql, args)
                plans.extend(
                    dict(zip([col[0] for col in probe.description], row, strict=True))
                    for row in probe.fetchall()
                )

    sa.event.listen(store._engine, "before_cursor_execute", explain)
    try:
        if outbox:
            first = store.pending_notifications((0,), limit=1)
            continued = store.pending_notifications((0,), after=first.next_cursor, limit=1)
        else:
            first = store.list_events(project, ticket.id, newest_first=True, limit=1)
            continued = store.list_events(
                project, ticket.id, newest_first=True, after=first.next_cursor, limit=1
            )
    finally:
        sa.event.remove(store._engine, "before_cursor_execute", explain)
    assert first.next_cursor and [event.position for event in continued.items] == [999]
    assert len(plans) == 2
    index = (
        "ix_project_ticket_events_notification" if outbox else "ix_project_ticket_events_position"
    )
    assert all(
        plan["key"] == plan["possible_keys"] == index and plan["type"] in ("ref", "range")
        for plan in plans
    )
    assert all("filesort" not in (plan["Extra"] or "").lower() for plan in plans)


def test_card_session_total_has_bounded_work(store: Any, project: str, ticket: Any) -> None:
    """Guards examined link work as history grows; constant SELECT counts miss full scans."""
    import re

    from omnigent.db.db_models import SqlProjectTicketSession

    cap = 500
    work = []
    steps = [0]

    def tick() -> int:
        steps[0] += 1
        return 0

    def measure(conn: Any, _cursor: Any, sql: str, args: Any, *_rest: Any) -> None:
        if not sql.lstrip().upper().startswith("SELECT") or "project_ticket_sessions" not in sql:
            return
        driver = conn.connection
        with contextlib.closing(driver.cursor()) as probe:
            if store._dialect == "postgresql":
                probe.execute("EXPLAIN (ANALYZE, FORMAT JSON) " + sql, args)
                pending = [probe.fetchone()[0][0]["Plan"]]
                examined = 0
                while pending:
                    node = pending.pop()
                    pending.extend(node.get("Plans", []))
                    if node.get("Relation Name") == "project_ticket_sessions":
                        examined += (
                            node["Actual Rows"] + node.get("Rows Removed by Filter", 0)
                        ) * node["Actual Loops"]
                work.append(examined)
            elif store._dialect == "mysql":
                probe.execute("EXPLAIN ANALYZE " + sql, args)
                plan = probe.fetchone()[0]
                scans = [
                    line for line in plan.splitlines() if " on project_ticket_sessions " in line
                ]
                assert scans, plan
                work.append(
                    sum(
                        float(rows) * int(loops)
                        for line in scans
                        for rows, loops in re.findall(
                            r"actual time=[^)]* rows=([0-9.e+]+) loops=(\d+)", line
                        )
                    )
                )
            else:
                probe.execute("EXPLAIN QUERY PLAN " + sql, args)
                assert any(
                    "SEARCH project_ticket_sessions USING COVERING INDEX" in row[-1]
                    for row in probe.fetchall()
                )
                steps[0] = 0
                driver.set_progress_handler(tick, 1)

    def finish(conn: Any, _cursor: Any, sql: str, *_rest: Any) -> None:
        if (
            store._dialect == "sqlite"
            and sql.lstrip().upper().startswith("SELECT")
            and "project_ticket_sessions" in sql
        ):
            conn.connection.set_progress_handler(None, 0)
            work.append(steps[0])

    for count in (0, 500, 501, 5000):
        with store._engine.begin() as connection:
            connection.execute(
                sa.delete(SqlProjectTicketSession).where(
                    SqlProjectTicketSession.ticket_id == ticket.id
                )
            )
            if count:
                connection.execute(
                    sa.insert(SqlProjectTicketSession),
                    [
                        {
                            "workspace_id": 0,
                            "project_id": project,
                            "ticket_id": ticket.id,
                            "session_id": uuid.uuid4().hex,
                            "created_at": 1,
                        }
                        for _ in range(count)
                    ],
                )
        sa.event.listen(store._engine, "before_cursor_execute", measure)
        sa.event.listen(store._engine, "after_cursor_execute", finish)
        try:
            total = store.card_session_totals(project, [ticket.id]).get(ticket.id, 0)
        finally:
            sa.event.remove(store._engine, "before_cursor_execute", measure)
            sa.event.remove(store._engine, "after_cursor_execute", finish)
        if count > cap + 1:
            assert work[-1] <= work[-2] + (32 if store._dialect == "sqlite" else 0), work
        if store._dialect != "sqlite":
            assert work[-1] <= cap + 1, work
        assert total == min(count, cap + 1)


def _create(store: Any, project: str, title: str = "Contract", **fields: Any) -> Any:
    return store.create_ticket(
        project, title=title, description="", stage_id="open", actor=ACTOR, **fields
    )


def _create_project(store: Any, project: str) -> None:
    SqlAlchemyProjectStore(store._engine.url.render_as_string(hide_password=False)).create(
        project, f"Project {project[:8]}", ALICE
    )


def _digest_event(store: Any, project: str, ticket: Any, **fields: Any) -> Any:
    return store.append_event(
        project,
        ticket.id,
        kind="execution",
        actor=fields.pop("actor", ACTOR),
        payload=fields.pop("payload", {}),
        notification_state=ticket_store.NOTIFICATION_DIGEST_PENDING,
        **fields,
    )


@pytest.mark.parametrize("reserved", [False, True])
@pytest.mark.parametrize("boundary", ["workspace", "author"])
def test_singleton_recipient_on_retry(
    store: Any, project: str, ticket: Any, reserved: bool, boundary: str
) -> None:
    """Guards critical workspace and author checks as a reservation-state grid."""
    event = _digest_event(store, project, ticket)
    recipient = uuid.uuid4().hex
    if reserved:
        store.reserve_notification_singleton(event, session_id=recipient)
    if boundary == "workspace":
        with workspace_scope(99), pytest.raises(ticket_store.EnvelopeWorkspaceError):
            store.reserve_notification_singleton(event, session_id=recipient)
    else:
        forged = replace(event, actor=EventActor(user_id="other@example.test"))
        assert store.reserve_notification_singleton(forged, session_id=recipient) is None


@pytest.mark.parametrize("writer", ["create", "update", "edit", "move"])
@pytest.mark.parametrize(
    "kind,custom,expected",
    [
        ("bug", None, "bug"),
        ("private prose", None, None),
        ("private prose", ["private prose"], None),
        ("bug", ["private prose"], None),
        ("Bug", None, None),
        (" bug ", None, None),
        ("a" * 65, None, None),
        ("incident", ["incident"], "incident"),
        ("b" * 64, ["b" * 64], "b" * 64),
        ("unlisted", ["incident"], None),
        ("none", ["none"], "none"),
        ("none", ["incident"], None),
    ],
)
def test_safe_filter_projections(
    store: Any,
    project: str,
    writer: str,
    kind: str,
    custom: Any,
    expected: Any,
) -> None:
    """Guards the critical writer-by-kind privacy grid across encrypted tags and ORM hooks."""
    from omnigent.db.db_models import SqlProject, SqlProjectTicket
    from omnigent.factory.session_ids import UUID_SESSION_IDS
    from omnigent.factory.work_rules import default_work_rules
    from omnigent.stores.project_store.sqlalchemy_store import encode_config

    role = "a" * 32
    labels = [{"key": "assignee", "value": "identity:" + role}, {"key": "kind", "value": kind}]
    if custom is not None:
        rules = default_work_rules().document()
        rules["kinds"].extend({"id": value, "name": value} for value in custom)
        with store._session_immediate("configure_test_kinds") as session:
            row = session.get(SqlProject, (0, project))
            row.config = encode_config({"factory": {"work_rules": rules}})
    ticket = None
    if writer != "create":
        ticket = _create(store, project, labels=labels, requested_by="BuildBot")
        with store._session_immediate("seed_stale_filter_columns") as session:
            row = session.get(SqlProjectTicket, (0, project, ticket.id))
            row.owner_id = "responsible@example.test"
            row.assignee_id = None
            row.kind = None if expected is not None else "bug"
    if writer == "create":
        ticket = _create(store, project, labels=labels, requested_by="BuildBot")
    elif writer == "update":
        store.update_ticket(project, ticket.id, actor=ACTOR, title="Updated")
    elif writer == "edit":
        store.edit_ticket(
            project,
            ticket.id,
            actor=ACTOR,
            edit=lambda *_args: ticket_store.TicketChange(title="Edited"),
        )
    else:
        with store._session_immediate("move_test_ticket") as session:
            row = session.get(SqlProjectTicket, (0, project, ticket.id), with_for_update=True)
            ticket_store.move_locked_ticket(
                session,
                row,
                "done",
                latest_update="Done",
                payload={},
                actor=ACTOR,
                session_ids=UUID_SESSION_IDS,
            )
    assert _filter_columns(store, ticket, "owner_id", "assignee_id", "kind") == (
        "BuildBot" if writer == "create" else "responsible@example.test",
        role,
        expected,
    )
    assert store.get_ticket(project, ticket.id).labels == labels


def test_legacy_custom_kind_is_persisted_on_create(store: Any, project: str) -> None:
    """Guards legacy allowlisting through the ORM create path, beyond the helper contract."""
    from omnigent.db.db_models import SqlProject
    from omnigent.stores.project_store.sqlalchemy_store import encode_config

    with store._session_immediate("configure_legacy_test_kind") as session:
        row = session.get(SqlProject, (0, project))
        row.config = encode_config({"factory": {"kinds": ["incident"]}})
    ticket = _create(store, project, labels=[{"key": "kind", "value": "incident"}])
    assert _filter_columns(store, ticket, "kind") == ("incident",)


@pytest.mark.parametrize("assignee", ["Role name", "person@example.test"])
def test_removed_filter_projections(store: Any, project: str, ticket: Any, assignee: str) -> None:
    """Guards the critical privacy grid that excludes person data from plaintext role IDs."""
    store.update_ticket(
        project,
        ticket.id,
        actor=ACTOR,
        labels=[{"key": "assignee", "value": "identity:" + "a" * 32}],
    )
    store.update_ticket(
        project, ticket.id, actor=ACTOR, labels=[{"key": "assignee", "value": assignee}]
    )
    assert _filter_columns(store, ticket, "assignee_id") == (None,)


@pytest.mark.parametrize("early", [False, True])
@pytest.mark.parametrize("failed", [False, True])
def test_card_summary_redaction(
    early: bool, failed: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Guards the critical summary privacy grid across clipping and scanner failures."""
    scan = tickets.redaction.redact_log_text_with_hits

    def scan_summary(text: str, **kwargs: Any) -> Any:
        if failed and kwargs.get("hit_prefix_chars") is not None:
            raise RuntimeError("Summary scanner unavailable")
        return scan(text, **kwargs)

    monkeypatch.setattr(tickets.redaction, "redact_log_text_with_hits", scan_summary)
    secret = "gh" + "p_" + "Example0123456789abcdef"
    original = secret + "word " * 60 if early else "word " * 60 + secret
    caller = FactoryCaller(
        ALICE, SimpleNamespace(id=uuid.uuid4().hex), LEVEL_MANAGE, uuid.uuid4().hex
    )
    posted = tickets._comment(caller, original, "human", False)
    summary = tickets._summary(posted, original)
    assert len(summary) == 300 and secret not in summary
    audits = {entry["field"]: entry["rules"] for entry in posted["redacted"]}
    assert audits == (
        {
            "comment": ["github_token"],
            "latest_update": [tickets.SCAN_FAILED_RULE if failed else "github_token"],
        }
        if early
        else {"comment": ["github_token"]}
    )


# The cap on an event's author is server-owned: no payload forges or erases it, a damaged
# stored copy still marks the event capped, and no reader sees the private key.
def test_event_cap_provenance_is_private_and_unforgeable(
    store: Any, project: str, ticket: Any
) -> None:
    # The public view filters an event built before store decoding, and leaves it unchanged.
    payload = {
        "text": "Ready for review",
        ticket_store.ACTOR_LEVEL_CAP_PAYLOAD_KEY: LEVEL_EDIT,
        ticket_store.HANDOFF_PAYLOAD_KEY: {"private": True},
        ticket_store.BATCH_PAYLOAD_KEY: {"private": True},
    }
    event = ticket_store.TicketEvent(
        workspace_id=0,
        project_id=project,
        ticket_id=ticket.id,
        id="event",
        position=0,
        kind="comment",
        actor=ACTOR,
        payload=payload,
        created_at=0,
        notification_state=ticket_store.NOTIFICATION_PENDING,
    )
    assert ticket_store.public_event_payload(event) == {"text": "Ready for review"}
    assert event.payload == payload
    # A payload can't give its author a cap, or drop the cap the author has.
    capped = EventActor(user_id=ALICE, session_id=uuid.uuid4().hex, level_cap=LEVEL_EDIT)
    for kind, actor, written, kept in (
        ("comment", ACTOR, LEVEL_READ, None),
        ("execution", capped, None, LEVEL_EDIT),
    ):
        store.append_event(
            project,
            ticket.id,
            kind=kind,
            payload={"text": "Noted", ticket_store.ACTOR_LEVEL_CAP_PAYLOAD_KEY: written},
            actor=actor,
            latest_update="Noted",
        )
        stored = store.list_events(project, ticket.id, limit=1, newest_first=True).items[0]
        assert stored.actor.level_cap == kept
        assert stored.payload == {"text": "Noted", "ticket_owner_id": ticket.owner_id}
    # A stored cap that can't be read still marks its event as capped, at no level at all.
    comment = store.latest_event(project, ticket.id, "comment")
    assert comment is not None
    damaged = seal_envelopes(
        0,
        [{"text": "Noted", ticket_store.ACTOR_LEVEL_CAP_PAYLOAD_KEY: "editor"}],
        max_stored_bytes=PROJECT_TICKET_EVENT_PAYLOAD_MAX_STORED_BYTES,
        domain="factory",
    )[0]
    with store._engine.begin() as connection:
        connection.execute(
            sa.update(SqlProjectTicketEvent)
            .where(
                SqlProjectTicketEvent.workspace_id == 0,
                SqlProjectTicketEvent.project_id == project,
                SqlProjectTicketEvent.ticket_id == ticket.id,
                SqlProjectTicketEvent.id == comment.id,
            )
            .values(payload=sa.type_coerce(damaged, sa.LargeBinary))
        )
    decoded = store.latest_event(project, ticket.id, "comment")
    assert decoded is not None and decoded.actor.level_cap == 0
    assert decoded.payload == {"text": "Noted"}
    assert ticket_store.public_event_payload(decoded) == {"text": "Noted"}


@pytest.mark.parametrize(
    "workspace,expected,allowed",
    [(0, "queued", True), (0, "pending", False), (99, "queued", None)],
)
def test_outbox_pages_and_state_guards(
    store: Any, project: str, ticket: Any, workspace: int, expected: str, allowed: bool | None
) -> None:
    """Guards critical outbox scope/state cells; empty outbox pages must not issue SQL."""
    pending, queued = ticket_store.NOTIFICATION_PENDING, ticket_store.NOTIFICATION_QUEUED
    event = store.list_events(project, ticket.id).items[0]
    with workspace_scope(99):
        _create_project(store, project)
        foreign = _create(store, project)
        foreign_event = store.list_events(project, foreign.id).items[0]
    with recorded_statements(engines=[store._engine]) as statements:
        assert store.notification_events([]) == {}
        with pytest.raises(ticket_store.EnvelopeWorkspaceError):
            store.notification_events([event, foreign_event])
    assert statements == []
    assert store.set_notification_state(event, queued, expected=pending)
    with workspace_scope(workspace):
        if allowed is None:
            with pytest.raises(TicketStoreError, match="workspace"):
                store.set_notification_state(
                    event, ticket_store.NOTIFICATION_AWAITING_WORKER, expected=queued
                )
        else:
            assert (
                store.set_notification_state(
                    event,
                    ticket_store.NOTIFICATION_AWAITING_WORKER,
                    expected=queued if expected == "queued" else pending,
                )
                is allowed
            )


@pytest.mark.parametrize("operation", ["manifests", "cleanup", "delete"])
def test_bulk_reads_keep_their_project_scope(store: Any, project: str, operation: str) -> None:
    """Guards critical project and workspace predicates as a bulk-operation security grid."""
    for _ in range(3):
        _create(store, project)
    outside_project = uuid.uuid4().hex
    _create_project(store, outside_project)
    outside = _create(store, outside_project)
    with queries(store) as captured:
        if operation == "manifests":
            store.cleanup_notification_batches(project, writers_fenced=True, dry_run=True, limit=1)
        elif operation == "cleanup":
            store.delete_project_ticket_batch(project)
        else:
            store.delete_project_tickets(project, max_tickets=1)
    assert store.get_ticket(outside.project_id, outside.id) == outside
    names = {"project_tickets", "project_ticket_events", "project_ticket_sessions"}
    scoped = []
    for query in captured:
        for select in sa.sql.visitors.iterate(query):
            if isinstance(select, sa.sql.Select) and any(
                getattr(table, "name", None) in names for table in select.get_final_froms()
            ):
                scoped.append(" AND ".join(map(str, select._where_criteria)))
    assert scoped and all("workspace_id" in where and "project_id" in where for where in scoped)


@pytest.mark.parametrize(
    "url", ["https://git.example.com/team/repo", "https://me:pw@github.com/a/b/pull/1"]
)
def test_pull_request_link_path(url: str) -> None:
    """Guards the critical URL privacy grid against credentials and unsupported link paths."""
    from omnigent.factory.ticket_outputs import pull_request_url

    with pytest.raises(OmnigentError) as error:
        pull_request_url(url)
    assert error.value.code == ErrorCode.INVALID_INPUT


def test_ticket_cipher_failure_is_atomic(
    store: Any, project: str, monkeypatch: pytest.MonkeyPatch, caplog: Any
) -> None:
    """Decoder failures must not expose private text in logs, a critical privacy property."""
    from omnigent.db import envelope
    from tests.db.test_envelope import _BatchCipher

    cipher = _BatchCipher()
    monkeypatch.setitem(envelope._ciphers, "factory", cipher)
    store.create_ticket(
        project,
        title="Private title",
        description="Private description",
        stage_id="open",
        actor=ACTOR,
    )
    cipher.damage = 0
    caplog.clear()
    with pytest.raises(envelope.EnvelopeDecodeError):
        store.list_tickets(project)
    assert "Unreadable stored content in project_tickets" in caplog.text
    assert all(
        value not in caplog.text
        for value in ("Private title", "Private description", "damaged item")
    )


@pytest.mark.parametrize("source", ["refresh", "comment", "created_label", "updated_label"])
def test_redacted_ask_boundaries(service: Any, db_uri: str, source: str) -> None:
    """Guards the critical ask privacy grid; scanning and routing use different text views."""
    factory, owner = service
    session = uuid.uuid4().hex
    SqlAlchemyConversationStore(db_uri).create_conversation(
        conversation_id=session, project_id=owner.project.id
    )
    agent = replace(owner, source_session_id=session)
    peer = "peer@example.test"
    SqlProjectShareProvider(db_uri).grant(owner.project, peer, LEVEL_EDIT, actor=ALICE)
    if source == "refresh":
        secret = "gh" + "p_" + "Example0123456789abcdef"
        filed = tickets.create_ticket(
            factory,
            agent,
            title="Repeated ask",
            labels=[{"key": "needs-human", "value": secret + "?"}],
        )
        for suffix in ("", "B", "B"):
            previous = filed["ask"]["position"]
            filed = tickets.update_ticket(
                factory,
                agent,
                filed["id"],
                add_labels=[{"key": "needs-human", "value": secret + suffix + "?"}],
                comment="@peer please review.",
            )
            assert filed["ask"]["responders"] == [peer]
            assert filed["ask"]["position"] > previous
        previous = filed["ask"]["position"]
        filed = tickets.update_ticket(
            factory,
            agent,
            filed["id"],
            add_labels=[{"key": "needs-human", "value": "sk-" + "TestKey123" * 2 + "?"}],
        )
        assert filed["ask"]["position"] > previous
        latest = tickets.list_events(factory, owner, filed["id"])["data"][-1]
        assert latest["kind"] == "ask"
        assert latest["payload"]["redacted"] == [{"field": "label:0", "rules": ["sk_api_key"]}]
        followup = tickets.comment_on_ticket(
            factory, agent, filed["id"], text="Still checking " + secret
        )
        assert followup["comment"]["payload"]["audience"] == "human"
        assert {entry["field"] for entry in followup["comment"]["payload"]["redacted"]} == {
            "comment",
            "latest_update",
        }
    else:
        text = "Notes. " + "x " * (236 if source == "comment" else 116) + "token=x @peer"
        labels = [{"key": "needs-human", "value": "Question" if source == "comment" else text}]
        if source == "created_label":
            filed = tickets.create_ticket(factory, agent, title="Question", labels=labels)
        else:
            ticket = tickets.create_ticket(factory, owner, title="Question")["id"]
            filed = tickets.update_ticket(
                factory,
                agent,
                ticket,
                add_labels=labels,
                comment=text if source == "comment" else None,
            )
        assert filed["ask"]["responders"] == [peer]
        assert "token=[REDACTED]" in filed["ask"]["question"]
    assert "token=x" not in repr(factory.tickets.get_ticket(owner.project.id, filed["id"]))


def test_creation_retries_the_whole_transaction(
    store: Any, project: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Guards whole-transaction replay; only a real rollback exposes duplicate or lost inserts."""

    class SerializationFailure(Exception):
        sqlstate = "40001"

    commits = 0

    def interrupted(_connection: Any) -> None:
        nonlocal commits
        commits += 1
        if commits == 1:
            raise sa.exc.DBAPIError(
                "COMMIT", {}, SerializationFailure(1213, "concurrency conflict"), False
            )

    with monkeypatch.context() as driver:
        if store._dialect != "mysql":
            driver.setattr(store._engine.dialect, "name", "cockroachdb")
        sa.event.listen(store._engine, "commit", interrupted)
        try:
            ticket = _create(store, project)
        finally:
            sa.event.remove(store._engine, "commit", interrupted)
    assert commits == 2 and store.list_tickets(project).items == [ticket]
    assert [(row.kind, row.position) for row in store.list_events(project, ticket.id).items] == [
        ("created", 0)
    ]
    following = _create(store, project)
    assert (ticket.number, following.number) == (1, 2)


def test_ticket_numbers_are_atomic_project_local_and_never_reused(
    store: Any, db_uri: str, project: str
) -> None:
    """Guards the allocation scope and permanent high-water mark across deletion."""
    other = uuid.uuid4().hex
    SqlAlchemyProjectStore(db_uri).create(other, "Other numbering project", ALICE)

    with ThreadPoolExecutor(max_workers=4) as workers:
        created = list(workers.map(lambda index: _create(store, project, str(index)), range(8)))
    assert sorted(ticket.number for ticket in created) == list(range(1, 9))
    assert _create(store, other).number == 1

    with store._engine.begin() as connection:
        connection.execute(
            sa.delete(SqlProjectTicketCounter).where(SqlProjectTicketCounter.project_id == project)
        )
    recovered = _create(store, project)
    assert recovered.number == 9

    highest = recovered
    assert store.delete_ticket(project, highest.id)
    replacement = _create(store, project)
    assert replacement.number == 10
    assert store.get_ticket_by_number(project, highest.number) is None
    assert store.get_ticket_by_number(project, replacement.number) == replacement
    assert store.get_ticket_by_number(other, replacement.number) is None

    while store.delete_project_ticket_batch(project)["remaining"]:
        pass
    assert _create(store, project).number == 11


def test_runtime_honors_ticket_number_schema_readiness(db_uri: str, project: str) -> None:
    """Guards the production wiring that keeps compatibility writers off new storage."""
    with workspace_scope(0):
        SqlAlchemyProjectStore(db_uri).create(project, "Compatibility project", ALICE)
        factory = FactoryRuntime(
            db_uri,
            enabled_for=lambda _owner: True,
            access_provider=DefaultProjectAccessProvider(),
            conversation_store=SqlAlchemyConversationStore(db_uri),
            ticket_numbers_ready=lambda: False,
        )
        try:
            ticket = _create(factory.tickets, project)
            assert ticket.number is None
            assert factory.tickets.get_ticket(project, ticket.id) == ticket
            with factory.tickets._session("check_number_readiness") as session:
                assert (
                    session.scalar(sa.select(sa.func.count()).select_from(SqlProjectTicketCounter))
                    == 0
                )
            with pytest.raises(ticket_store.TicketStoreError, match="schema is not ready"):
                factory.tickets.backfill_ticket_numbers(project)
        finally:
            factory.close()


def test_ticket_number_range_fails_before_ticket_or_event_write(store: Any, project: str) -> None:
    """Guards the no-CHECK contract with a fail-first store boundary."""
    first = _create(store, project)
    with store._engine.begin() as connection:
        connection.execute(
            sa.update(SqlProjectTicketCounter)
            .where(SqlProjectTicketCounter.project_id == project)
            .values(last_number=ticket_store.TICKET_NUMBER_MAX)
        )
        before = {
            "tickets": connection.scalar(sa.select(sa.func.count()).select_from(SqlProjectTicket)),
            "events": connection.scalar(
                sa.select(sa.func.count()).select_from(SqlProjectTicketEvent)
            ),
        }
    with pytest.raises(ticket_store.TicketNumberExhaustedError):
        _create(store, project)
    with store._engine.begin() as connection:
        assert (
            connection.scalar(
                sa.select(SqlProjectTicketCounter.last_number).where(
                    SqlProjectTicketCounter.project_id == project
                )
            )
            == ticket_store.TICKET_NUMBER_MAX
        )
        assert {
            "tickets": connection.scalar(sa.select(sa.func.count()).select_from(SqlProjectTicket)),
            "events": connection.scalar(
                sa.select(sa.func.count()).select_from(SqlProjectTicketEvent)
            ),
        } == before
    assert store.get_ticket(project, first.id).number == first.number


def test_corrupt_ticket_number_state_is_a_server_error(service: Any) -> None:
    factory, owner = service
    filed = tickets.create_ticket(factory, owner, title="First")
    with factory.tickets._engine.begin() as connection:
        connection.execute(
            sa.update(SqlProjectTicketCounter)
            .where(SqlProjectTicketCounter.project_id == owner.project.id)
            .values(last_number=-1)
        )
    with pytest.raises(OmnigentError) as raised:
        tickets.create_ticket(factory, owner, title="Blocked by corrupted state")
    assert raised.value.code == ErrorCode.INTERNAL_ERROR
    assert factory.tickets.get_ticket(owner.project.id, filed["id"]) is not None


def test_missing_parent_create_stays_not_found_without_partial_writes(
    service: Any, db_uri: str
) -> None:
    """Preserves the create response when the authorized project disappears."""
    factory, owner = service
    assert SqlAlchemyProjectStore(db_uri).delete(owner.project.id, user_id=ALICE)

    def counts() -> tuple[int, int, int]:
        with factory.tickets._engine.begin() as connection:
            return (
                connection.scalar(sa.select(sa.func.count()).select_from(SqlProjectTicket)),
                connection.scalar(sa.select(sa.func.count()).select_from(SqlProjectTicketEvent)),
                connection.scalar(sa.select(sa.func.count()).select_from(SqlProjectTicketCounter)),
            )

    before = counts()
    with pytest.raises(OmnigentError) as raised:
        tickets.create_ticket(factory, owner, title="Project disappeared")
    assert raised.value.code == ErrorCode.NOT_FOUND
    assert counts() == before == (0, 0, 0)


def test_ticket_event_owner_context_preserves_author_and_snapshot(service: Any) -> None:
    factory, owner = service
    source = tickets.create_ticket(factory, owner, title="Source")
    created = factory.tickets.list_events(owner.project.id, source["id"]).items[0]
    assert created.payload[ticket_store.TICKET_OWNER_PAYLOAD_KEY] == owner.user_id
    factory.tickets.edit_ticket(
        owner.project.id,
        source["id"],
        actor=owner.actor,
        edit=lambda _project, _ticket, _ask: ticket_store.TicketChange(
            owner_id="next@example.test"
        ),
    )
    actor = EventActor(
        user_id="editor@example.test", session_id=uuid.uuid4().hex, level_cap=LEVEL_EDIT
    )
    factory.tickets.append_event(
        owner.project.id,
        source["id"],
        kind="comment",
        payload={
            "text": "Follow-up needed",
            ticket_store.TICKET_OWNER_PAYLOAD_KEY: "forged@example.test",
        },
        actor=actor,
        latest_update="Follow-up needed",
    )
    events = factory.tickets.list_events(owner.project.id, source["id"]).items
    assert events[0].payload == created.payload
    assert events[-1].payload[ticket_store.TICKET_OWNER_PAYLOAD_KEY] == "next@example.test"
    assert events[-1].actor == actor
    assert ticket_store.public_event_payload(events[-1]) == {
        "text": "Follow-up needed",
        "ticket_owner_id": "next@example.test",
    }


@pytest.mark.parametrize("change", ["owner", "unowned", "access", "missing", "harness", "bundle"])
def test_follow_up_resolves_source_and_authority_in_write_transaction(
    service: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    factory, owner = service
    monkeypatch.setattr(factory, "_project_store", SqlAlchemyProjectStore(db_uri))
    source = tickets.create_ticket(factory, owner, title="Source")
    collaborator = "editor@example.test"
    shares = SqlProjectShareProvider(db_uri)
    shares.grant(owner.project, collaborator, LEVEL_EDIT, actor=ALICE)
    session = uuid.uuid4().hex
    agents = SqlAlchemyAgentStore(db_uri)
    agent = agents.create(
        agent_id=uuid.uuid4().hex, name="Follow-up worker", bundle_location="bundle"
    )
    monkeypatch.setattr(factory, "agent_store", agents)
    SqlAlchemyConversationStore(db_uri).create_conversation(
        conversation_id=session,
        project_id=owner.project.id,
        agent_id=agent.id,
        harness_override="openai-agents",
    )
    caller = replace(owner, user_id=collaborator, level=LEVEL_EDIT, source_session_id=session)
    monkeypatch.setattr(factory, "_session_owner", lambda _conversation: collaborator)
    source_event, _ = saved_ticket_digest(
        factory,
        owner.project.id,
        source["id"],
        session,
        EventActor(user_id=collaborator, session_id=uuid.uuid4().hex),
    )
    from omnigent.db.query_context import current_query_name

    changed = False

    def changed_before_write(_connection: Any, _record: Any, _proxy: Any) -> None:
        nonlocal changed
        if changed or current_query_name() != "omnigent.factory.ticket_store.insert_ticket":
            return
        changed = True
        if change == "access":
            shares.grant(owner.project, collaborator, LEVEL_READ, actor=ALICE)
        elif change == "harness":
            SqlAlchemyConversationStore(db_uri).update_conversation(
                caller.source_session_id, harness_override="codex-native"
            )
        elif change == "bundle":
            agents.update(agent.id, bundle_location="replacement-bundle")
        else:
            with factory.tickets._engine.begin() as connection:
                query = (
                    sa.update(SqlProjectTicket).values(
                        owner_id=collaborator if change == "owner" else None
                    )
                    if change in ("owner", "unowned")
                    else sa.delete(SqlProjectTicket)
                )
                connection.execute(query.where(SqlProjectTicket.id == source["id"]))

    sa.event.listen(factory.tickets._engine, "checkout", changed_before_write)
    try:
        if change in ("owner", "unowned", "harness", "bundle"):
            result = tickets.create_ticket(
                factory,
                caller,
                title="Follow-up",
                source_ticket_id=source["id"],
                follow_up_for="source_owner",
                source_event_id=source_event.id,
            )
            assert (
                result["requested_by"]
                == result["owner_id"]
                == (None if change == "unowned" else collaborator)
            )
        else:
            with pytest.raises(OmnigentError) as raised:
                tickets.create_ticket(
                    factory, caller, title="Refused", source_ticket_id=source["id"]
                )
            assert raised.value.code == (
                ErrorCode.FORBIDDEN if change == "access" else ErrorCode.NOT_FOUND
            )
            page = factory.tickets.list_tickets(owner.project.id)
            assert all(ticket.title != "Refused" for ticket in page.items)
    finally:
        sa.event.remove(factory.tickets._engine, "checkout", changed_before_write)
    assert changed


@pytest.mark.parametrize(
    "case",
    [
        "batch",
        "singleton",
        "system",
        "unverified_batch",
        "unverified_singleton",
        "owner",
        "human",
        "different_actor",
        "other_recipient",
        "singleton_other_recipient",
        "other_source",
        "missing_event",
        "missing_input",
        "pending_input",
        "input_author",
        "old_input",
        "old_event",
        "future_event",
        "unsettled",
        "malformed",
        "no_reservation",
        "explicit_caller",
        "no_evidence",
        "later_user",
        "later_pending_user",
        "later_assistant",
        "later_assistant_input",
        "later_legacy_assistant",
        "later_authored_assistant",
        "window_boundary",
        "window_exhausted",
        "slash_input",
        "terminal_input",
    ],
)
def test_follow_up_requires_reserved_recent_delivery(
    service: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    from omnigent.db.db_models import SqlConversationItem
    from omnigent.entities import MessageData, NewConversationItem
    from omnigent.entities.conversation import SlashCommandData, TerminalCommandData
    from omnigent.factory import follow_ups
    from omnigent.factory.board_scan import SYSTEM_ACTOR
    from omnigent.stores.conversation_store import PENDING_INPUT_RESPONSE_ID

    factory, owner = service
    monkeypatch.setattr(factory, "_project_store", SqlAlchemyProjectStore(db_uri))
    source = tickets.create_ticket(factory, owner, title="Source")
    collaborator = "editor@example.test"
    SqlProjectShareProvider(db_uri).grant(owner.project, collaborator, LEVEL_EDIT, actor=ALICE)
    conversations = SqlAlchemyConversationStore(db_uri)
    recipient = uuid.uuid4().hex
    agents = SqlAlchemyAgentStore(db_uri)
    agent = agents.create(
        agent_id=uuid.uuid4().hex, name="Follow-up worker", bundle_location="bundle"
    )
    monkeypatch.setattr(factory, "agent_store", agents)
    conversations.create_conversation(
        conversation_id=recipient,
        project_id=owner.project.id,
        agent_id=agent.id,
        harness_override="openai-agents",
    )
    monkeypatch.setattr(factory, "_session_owner", lambda _conversation: collaborator)
    caller = replace(owner, user_id=collaborator, level=LEVEL_EDIT, source_session_id=recipient)
    actor = EventActor(user_id=collaborator, session_id=uuid.uuid4().hex)
    if case == "human":
        actor = EventActor(user_id=collaborator)
    elif case == "system":
        actor = EventActor(user_id=collaborator, agent_id=SYSTEM_ACTOR)
    elif case == "owner":
        actor = EventActor(user_id=owner.user_id)
        caller = replace(caller, user_id=owner.user_id)
    if case in ("other_recipient", "singleton_other_recipient"):
        recipient = uuid.uuid4().hex
        conversations.create_conversation(conversation_id=recipient, project_id=owner.project.id)
    event, input_id = saved_ticket_digest(
        factory,
        owner.project.id,
        source["id"],
        recipient,
        actor,
        singleton=case in ("singleton", "singleton_other_recipient", "unverified_singleton"),
        server_delivery=case not in ("unverified_batch", "unverified_singleton"),
    )
    if case in ("other_recipient", "singleton_other_recipient"):
        # Matching input content/id in another session cannot replace its reservation.
        assert caller.source_session_id is not None
        conversations.append(
            caller.source_session_id,
            [
                NewConversationItem(
                    type="message",
                    response_id="delivered-turn",
                    stable_id=input_id,
                    data=MessageData(role="user", content=[]).model_copy(
                        update={"ticket_delivery": caller.source_session_id}
                    ),
                    created_by=actor.user_id,
                )
            ],
        )
    if case.startswith(("later_", "window_")):
        count = (
            follow_ups.RECENT_INPUT_ITEMS - (case == "window_boundary")
            if case.startswith("window_")
            else 1
        )
        conversations.append(
            recipient,
            [
                NewConversationItem(
                    type="message",
                    response_id=PENDING_INPUT_RESPONSE_ID
                    if case == "later_pending_user"
                    else "subsequent-turn",
                    data=MessageData(
                        role="user"
                        if case in ("later_user", "later_pending_user")
                        else "assistant",
                        agent=None if case in ("later_user", "later_pending_user") else "agent",
                        content=[],
                    ).model_copy(
                        update={
                            "execution_input": (
                                None
                                if case == "later_legacy_assistant"
                                else case == "later_assistant_input"
                            )
                        }
                    ),
                    created_by=actor.user_id
                    if case in ("later_user", "later_pending_user", "later_authored_assistant")
                    else None,
                )
                for _ in range(count)
            ],
        )
    if case in ("slash_input", "terminal_input"):
        conversations.append(
            recipient,
            [
                NewConversationItem(
                    type="slash_command" if case == "slash_input" else "terminal_command",
                    response_id="subsequent-turn",
                    data=SlashCommandData(agent="agent", name="skill", arguments="")
                    if case == "slash_input"
                    else TerminalCommandData(kind="input", input="pwd"),
                    created_by=actor.user_id,
                )
            ],
        )
    if case == "different_actor":
        caller = replace(caller, user_id=owner.user_id)
    if case == "other_source":
        source = tickets.create_ticket(factory, owner, title="Another source")
    if case == "old_input":
        saved = conversations.get_item(recipient, input_id)
        assert saved is not None
        monkeypatch.setattr(follow_ups, "now_epoch", lambda: saved.created_at + 301)
    if case in ("old_event", "future_event", "unsettled", "malformed", "no_reservation"):
        with factory.tickets._session_immediate("prepare_followup_event") as session:
            row = ticket_store.get_envelope_row(
                session,
                SqlProjectTicketEvent,
                (0, event.project_id, event.ticket_id, event.id),
            )
            if case == "old_event":
                row.created_at -= follow_ups.EVENT_MAX_AGE_SECONDS + 1
            elif case == "future_event":
                row.created_at += 30
            elif case == "unsettled":
                row.notification_state = ticket_store.NOTIFICATION_BATCH_PENDING
            else:
                payload = dict(row.payload)
                if case == "malformed":
                    payload[ticket_store.BATCH_PAYLOAD_KEY] = {"version": "bad"}
                else:
                    payload.pop(ticket_store.BATCH_PAYLOAD_KEY)
                row.payload = payload
                ticket_store.flush_envelope_rows(session)
    if case in ("missing_input", "pending_input", "input_author"):
        with factory.tickets._engine.begin() as connection:
            statement = (
                sa.delete(SqlConversationItem)
                if case == "missing_input"
                else sa.update(SqlConversationItem).values(
                    **(
                        {"response_id": PENDING_INPUT_RESPONSE_ID}
                        if case == "pending_input"
                        else {"created_by": "other@example.test"}
                    )
                )
            )
            connection.execute(
                statement.where(
                    SqlConversationItem.conversation_id == recipient,
                    SqlConversationItem.id == input_id,
                )
            )
    with recorded_statements(db_uri) as statements:
        result = tickets.create_ticket(
            factory,
            caller,
            title="Follow-up",
            source_ticket_id=source["id"],
            source_event_id=None
            if case == "no_evidence"
            else (uuid.uuid4().hex if case == "missing_event" else event.id),
            follow_up_for="caller" if case == "explicit_caller" else None,
        )
    verified = case in (
        "batch",
        "singleton",
        "system",
        "owner",
        "later_assistant",
        "window_boundary",
    )
    assert (
        result["requested_by"]
        == result["owner_id"]
        == (source["owner_id"] if verified else caller.user_id)
    )
    created = factory.tickets.list_events(owner.project.id, result["id"], limit=1).items[0]
    assert created.actor == caller.actor
    assert created.payload["follow_up_for"] == ("source_owner" if verified else "caller")
    assert created.payload.get("source_event_id") == (event.id if verified else None)
    event_reads = [sql for sql in statements if "FROM project_ticket_events" in sql]
    # _with_ask reads the newly created ticket; proof adds at most one keyed event read.
    assert len(event_reads) <= (1 if case in ("explicit_caller", "no_evidence") else 2)
    input_reads = [sql for sql in statements if "FROM conversation_items" in sql]
    assert len(input_reads) <= (0 if case in ("explicit_caller", "no_evidence") else 2)
    assert all(
        "ORDER BY conversation_items.position DESC" in sql and "LIMIT" in sql
        for sql in input_reads
    )


def test_ticket_number_backfill_is_bounded_ordered_and_resumable(
    store: Any, project: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Guards restart-safe legacy assignment without an unbounded NULL scan."""
    created = [_create(store, project, str(index)) for index in range(5)]
    with store._engine.begin() as connection:
        connection.execute(
            sa.update(SqlProjectTicket)
            .where(SqlProjectTicket.project_id == project)
            .values(number=None)
        )
        connection.execute(
            sa.delete(SqlProjectTicketCounter).where(SqlProjectTicketCounter.project_id == project)
        )

    # Let selection finish, then cross the deadline between per-row writes.
    ticks = [0.0, 0.0, 0.0, 0.0, 0.0, 2.0]
    store._monotonic = lambda: ticks.pop(0) if len(ticks) > 1 else ticks[0]
    first = store.backfill_ticket_numbers(project, limit=5)
    assert (first.scanned, first.assigned) == (1, 1)
    assert first.next_cursor is not None

    store._monotonic = lambda: 0.0
    cursor = first.next_cursor
    pages = [first]
    while True:
        progress = store.backfill_ticket_numbers(project, after=cursor, limit=2)
        pages.append(progress)
        if progress.next_cursor is None:
            break
        cursor = progress.next_cursor
    assert [(page.scanned, page.assigned) for page in pages] == [
        (1, 1),
        (2, 2),
        (2, 2),
        (0, 0),
    ]
    ordered = sorted(created, key=lambda ticket: (ticket.created_at, ticket.id))
    assert [store.get_ticket(project, ticket.id).number for ticket in ordered] == list(range(1, 6))
    assert store.backfill_ticket_numbers(project).assigned == 0

    mixed = ordered[2]
    with store._engine.begin() as connection:
        connection.execute(
            sa.update(SqlProjectTicket).where(SqlProjectTicket.id == mixed.id).values(number=None)
        )
    mixed_progress = store.backfill_ticket_numbers(project)
    assert (mixed_progress.scanned, mixed_progress.assigned) == (5, 1)
    assert store.get_ticket(project, mixed.id).number == 6

    rolled_back = ordered[3:]
    with store._engine.begin() as connection:
        connection.execute(
            sa.update(SqlProjectTicket)
            .where(SqlProjectTicket.id.in_(ticket.id for ticket in rolled_back))
            .values(number=None)
        )

    reserve = ticket_store._reserve_ticket_numbers
    reservations = 0

    def fail_after_first_update(*args: Any, **kwargs: Any) -> range:
        nonlocal reservations
        numbers = reserve(*args, **kwargs)
        reservations += 1
        if reservations == 2:
            raise RuntimeError("injected backfill failure")
        return numbers

    with monkeypatch.context() as fault:
        fault.setattr(ticket_store, "_reserve_ticket_numbers", fail_after_first_update)
        with pytest.raises(RuntimeError, match="injected backfill failure"):
            store.backfill_ticket_numbers(project)
    with store._engine.begin() as connection:
        assert list(
            connection.scalars(
                sa.select(SqlProjectTicket.number)
                .where(SqlProjectTicket.id.in_(ticket.id for ticket in rolled_back))
                .order_by(SqlProjectTicket.created_at, SqlProjectTicket.id)
            )
        ) == [None, None]
        assert (
            connection.scalar(
                sa.select(SqlProjectTicketCounter.last_number).where(
                    SqlProjectTicketCounter.project_id == project
                )
            )
            == 6
        )
    retry = store.backfill_ticket_numbers(project)
    assert retry.assigned == 2
    assert [store.get_ticket(project, ticket.id).number for ticket in rolled_back] == [7, 8]


@pytest.mark.parametrize("field", ["title", "description"])
@pytest.mark.parametrize("changed", [False, True])
def test_agent_audits_describe_only_changed_fields(
    service: Any, db_uri: str, field: str, changed: bool
) -> None:
    """Guards the critical changed-field privacy grid across scanning, storage and audit views."""
    factory, owner = service
    session = uuid.uuid4().hex
    SqlAlchemyConversationStore(db_uri).create_conversation(
        conversation_id=session, project_id=owner.project.id
    )
    agent = replace(owner, source_session_id=session)
    secret = "gh" + "p_" + "Example0123456789abcdef"
    text = "Rotate " + secret
    values = {"title": "Clean", "description": "Clean", field: "Original" if changed else text}
    filed = tickets.create_ticket(factory, agent, **values)
    tickets.update_ticket(
        factory,
        agent,
        filed["id"],
        **{field: text},
        add_labels=[{"key": "area", "value": "login"}],
    )
    stored = factory.tickets.get_ticket(owner.project.id, filed["id"])
    history = tickets.list_events(factory, owner, filed["id"])["data"]
    assert secret not in repr(stored) and secret not in repr(history)
    assert getattr(stored, field) == "Rotate [REDACTED]"
    assert history[-1]["payload"].get("redacted", []) == (
        [{"field": field, "rules": ["github_token"]}] if changed else []
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("view", ["ticket", "list", "stage", "owner", "route"])
async def test_views_never_read_private_role_instructions(
    service: Any, server: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch, view: str
) -> None:
    """Guards the critical view privacy grid that must never read private role instructions."""
    from omnigent.db import envelope
    from tests.db.test_envelope import _BatchCipher

    factory, owner = service
    cipher = _BatchCipher()
    monkeypatch.setitem(envelope._ciphers, "factory", cipher)
    role = factory.identities.create_identity(
        owner.project.id,
        name="Builder",
        actor_user_id=ALICE,
        instructions="private-role-instructions",
        session_overrides={"model": "private-role-overrides"},
    )
    filed = tickets.create_ticket(
        factory, owner, title="Assigned", labels=[{"key": "assignee", "value": role.name}]
    )
    if view == "route":
        from tests.server.test_project_access_provider import _seed_session

        client, _, _ = await server("factory")
        linked = _seed_session(db_uri, ALICE)
        SqlAlchemyConversationStore(db_uri).set_conversation_project(linked, owner.project.id)
        factory.tickets.link_session(owner.project.id, filed["id"], linked)
        factory.identities.set_active_session(owner.project.id, role.id, linked)
    assert factory._stores["usage_delivery"].flush()
    decrypted: list[Any] = []
    decrypt = cipher.decrypt_many

    def record(workspace: Any, items: Any) -> Any:
        values = decrypt(workspace, items)
        decrypted.extend(values)
        return values

    monkeypatch.setattr(cipher, "decrypt_many", record)
    with recorded_statements(engines=[factory.tickets._engine]) as statements:
        if view == "route":
            response = await client.get(
                f"/v1/projects/{owner.project.id}/tickets", headers=AS_ALICE
            )
            assert response.status_code == 200, response.text
            assert response.json()["data"][0]["card_status"]["agents"][0]["name"] == "Builder"
        elif view == "ticket":
            tickets.get_ticket(factory, owner, filed["id"])
        else:
            filters = (
                {"stage_id": filed["stage_id"]}
                if view == "stage"
                else {"owner": ALICE}
                if view == "owner"
                else {}
            )
            tickets.list_tickets(factory, owner, **filters)
    assert not any(
        isinstance(value, bytes)
        and (b"private-role-instructions" in value or b"private-role-overrides" in value)
        for value in decrypted
    )
    assert all(
        "project_identities.instructions" not in sql
        and "project_identities.session_overrides" not in sql
        for sql in statements
    ), [
        sql
        for sql in statements
        if "project_identities.instructions" in sql
        or "project_identities.session_overrides" in sql
    ]


@pytest.mark.parametrize("reverse", [False, True])
def test_sqlite_deep_activity_seek(store: Any, project: str, ticket: Any, reverse: bool) -> None:
    """Guards SQLite seek work; source inspection cannot measure combined cursor predicates."""
    if store._dialect != "sqlite":
        pytest.skip("SQLite query-plan and work contract")
    _seed_events(store, ticket, 1900)
    first = store.list_events(project, ticket.id, since_position=1799, limit=1)
    assert first.items[0].position == 1800 and first.next_cursor is not None
    steps = 0
    reads: list[tuple[str, Any]] = []
    raw_connections: set[Any] = set()

    def tick() -> int:
        nonlocal steps
        steps += 1
        return 0

    def measure(conn: Any, _cursor: Any, sql: str, params: Any, *_args: Any) -> None:
        if sql.lstrip().upper().startswith("SELECT") and "FROM project_ticket_events" in sql:
            reads.append((sql, params))
            raw = conn.connection.driver_connection
            raw_connections.add(raw)
            raw.set_progress_handler(tick, 1)

    costs = []
    for since in (None, 0, 1800) if not reverse else (None, 0):
        steps = 0
        sa.event.listen(store._engine, "before_cursor_execute", measure)
        try:
            page = store.list_events(
                project,
                ticket.id,
                after=first.next_cursor,
                since_position=since,
                limit=3,
                newest_first=reverse,
            )
        finally:
            sa.event.remove(store._engine, "before_cursor_execute", measure)
            for raw in raw_connections:
                raw.set_progress_handler(None, 0)
        assert [row.position for row in page.items] == (
            [1799, 1798, 1797] if reverse else [1801, 1802, 1803]
        )
        assert steps > 0
        costs.append(steps)
        sql, params = reads[-1]
        with store._engine.connect() as connection:
            plan = str(connection.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, params).all())
        assert "ix_project_ticket_events_position" in plan
    assert all(cost <= costs[0] * 2 + 200 for cost in costs[1:]), costs


def test_cleanup_sees_committed_children(store: Any, project: str, db_uri: str) -> None:
    """Guards MySQL cleanup snapshots; forced commits expose hidden private orphan rows."""
    if store._engine.dialect.name == "sqlite":
        pytest.skip("SQLite serializes writers before candidate selection.")
    ticket = _create(store, project, "Concurrent children")
    writer = SqlAlchemyProjectTicketStore(db_uri)
    committed = False

    def commit_children(conn: Any, cursor: Any, statement: str, *args: Any) -> None:
        nonlocal committed
        if (
            not committed
            and "FROM project_tickets" in statement
            and "ORDER BY project_tickets.id" in statement
            and "FOR UPDATE" not in statement
        ):
            # This read has established the cleanup snapshot, but no ticket is locked yet.
            assert conn.in_transaction()
            committed = True
            assert writer.link_session(project, ticket.id, uuid.uuid4().hex) is not None
            assert (
                writer.append_event(
                    project,
                    ticket.id,
                    kind="comment",
                    payload={"text": "Concurrent"},
                    actor=ACTOR,
                )
                is not None
            )

    sa.event.listen(store._engine, "after_cursor_execute", commit_children)
    try:
        progress = store.delete_project_ticket_batch(project)
    finally:
        sa.event.remove(store._engine, "after_cursor_execute", commit_children)
    assert committed and progress["deleted"] == 1
    assert store.get_ticket(project, ticket.id) is None
    with store._session("check_cleanup_children") as session:
        for model, _ in ticket_store._CHILDREN:
            assert (
                session.scalar(
                    sa.select(sa.func.count())
                    .select_from(model)
                    .where(*ticket_store._child_filter(model, (0, project, ticket.id)))
                )
                == 0
            )
    assert progress == {"deleted": 1, "removed_rows": 4, "remaining": 0}


def _interleave_at_commit(store: Any, first: Any, second: Any, *, child_gap: bool = False) -> Any:
    """Hold the first operation after its commit until its contender has finished."""
    from sqlalchemy.orm import Session

    committed, entered, finished = (threading.Event() for _ in range(3))
    local = threading.local()

    def begin(session: Any) -> None:
        if (
            not child_gap
            and session.get_bind().engine is store._engine
            and getattr(local, "first", False)
            and not getattr(local, "started", False)
        ):
            local.started = True
            committed.set()
            assert entered.wait(20), "The contender did not enter its transaction"

    def observe(_conn: Any, _cursor: Any, sql: str, *_args: Any) -> None:
        if getattr(local, "second", False):
            entered.set()
        if getattr(local, "first", False) and "FROM project_ticket_sessions" in sql:
            local.children = True

    def hold(session: Any) -> None:
        if (
            session.get_bind().engine is store._engine
            and getattr(local, "first", False)
            and not getattr(local, "held", False)
            and (not child_gap or getattr(local, "children", False))
        ):
            local.held = True
            committed.set()
            assert finished.wait(20), "The competing write did not finish"

    def run_first() -> Any:
        local.first = True
        with workspace_scope(0):
            return first()

    def run_second() -> Any:
        local.second = True
        try:
            assert committed.wait(20), "The first operation did not reach its commit"
            with workspace_scope(0):
                return second()
        finally:
            finished.set()

    sa.event.listen(Session, "before_commit", begin)
    sa.event.listen(Session, "after_commit", hold)
    sa.event.listen(store._engine, "before_cursor_execute", observe)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            a, b = pool.submit(run_first), pool.submit(run_second)
            return a.result(timeout=30), b.result(timeout=30)
    finally:
        sa.event.remove(Session, "before_commit", begin)
        sa.event.remove(Session, "after_commit", hold)
        sa.event.remove(store._engine, "before_cursor_execute", observe)


@pytest.mark.parametrize("operation", ["append", "link"])
def test_delete_cleans_a_write_between_child_and_parent_passes(
    store: Any, project: str, ticket: Any, operation: str
) -> None:
    """Guards critical orphan safety with a writer committed between the delete's passes."""

    def write() -> Any:
        if operation == "append":
            return store.append_event(project, ticket.id, kind="comment", actor=ACTOR, payload={})
        return store.link_session(project, ticket.id, uuid.uuid4().hex)

    assert store.link_session(project, ticket.id, uuid.uuid4().hex) is not None
    deleted, written = _interleave_at_commit(
        store, lambda: store.delete_ticket(project, ticket.id), write, child_gap=True
    )
    assert deleted and written is not None
    assert store.get_ticket(project, ticket.id) is None
    assert store.list_events(project, ticket.id).items == []
    assert store.ticket_sessions(project, ticket.id).items == []
    assert write() is None


@pytest.mark.parametrize("gate", ["fence", "settlement", "scope"])
def test_notification_rollback_cleanup(store: Any, project: str, gate: str) -> None:
    """Guards critical rollback safety across writer fencing, settlement and cleanup scope."""
    reserved = []
    for workspace, scope in ((0, project), (0, uuid.uuid4().hex), (99, project)):
        with workspace_scope(workspace):
            if workspace != 0 or scope != project:
                _create_project(store, scope)
            filed = _create(store, scope)
            event = _digest_event(store, scope, filed)
            batch = store.reserve_notification_batch(
                [event], session_id="recipient", text="Frozen"
            )
            assert batch is not None
            if gate != "settlement" or len(reserved) > 0:
                assert store.settle_notification_batch(batch, ticket_store.NOTIFICATION_QUEUED)
            reserved.append((event, batch))
    before = store.notification_event(reserved[0][0])
    if gate != "scope":
        with pytest.raises(TicketStoreError, match="fenced" if gate == "fence" else "settle"):
            store.cleanup_notification_batches(project, writers_fenced=gate != "fence")
        assert store.notification_event(reserved[0][0]) == before
    else:
        progress = store.cleanup_notification_batches(project, writers_fenced=True)
        assert progress.manifests == 1
        cleaned = store.notification_event(reserved[0][0])
        assert cleaned.payload == reserved[0][0].payload
        assert cleaned.notification_state == ticket_store.NOTIFICATION_QUEUED
        for event, batch in reserved[1:]:
            with workspace_scope(event.workspace_id):
                assert ticket_store.notification_batch(store.notification_event(event)) == batch


@pytest.mark.parametrize("operation", ["create", "update", "batch", "creation-comment"])
def test_failed_seals_leave_no_partial_writes(
    store: Any, project: str, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    """Guards critical rollback of all fields, events and batch members when the cipher fails."""
    from omnigent.db import envelope
    from omnigent.db.compression import decode
    from tests.db.test_envelope import _BatchCipher

    class FaultCipher(_BatchCipher):
        armed = False

        def encrypt_many(self, workspace_id: int, plaintexts: Any) -> Any:
            if self.armed and any("fail_seal" in decode(value) for value in plaintexts):
                raise RuntimeError("key service unavailable")
            return super().encrypt_many(workspace_id, plaintexts)

    cipher = FaultCipher()
    monkeypatch.setitem(envelope._ciphers, "factory", cipher)
    filed = _create(store, project)
    if operation == "creation-comment":
        events = [
            store.first_event(project, filed.id, "created"),
            store.append_event(
                project, filed.id, kind="comment", actor=ACTOR, payload={"text": "@Lead triage"}
            ),
        ]
    else:
        events = [_digest_event(store, project, filed) for _ in range(2)]
    # Put the failure in the final locked member, so earlier writes must roll back.
    with store._session_immediate("prepare_cipher_fault") as session:
        row = ticket_store.get_envelope_row(
            session,
            SqlProjectTicketEvent,
            (0, project, filed.id, max(events, key=lambda event: event.id).id),
        )
        row.payload = {"fail_seal": True}
        ticket_store.flush_envelope_rows(session)
    events = [store.notification_event(event) for event in events]
    before = store.get_ticket(project, filed.id)
    history = store.list_events(project, filed.id)
    cipher.armed = True
    with pytest.raises(envelope.EnvelopeCipherUnavailableError):
        if operation == "create":
            _create(store, project, payload={"fail_seal": True})
        elif operation == "update":
            store.update_ticket(
                project,
                filed.id,
                actor=ACTOR,
                title="New title",
                description="New description",
                stage_id="done",
                labels=[{"key": "changed", "value": "yes"}],
                payload={"fail_seal": True},
            )
        else:
            store.reserve_notification_batch(
                events,
                session_id="recipient",
                text="Frozen",
                creation_comment=operation == "creation-comment",
            )
    cipher.armed = False
    assert store.get_ticket(project, filed.id) == before
    assert store.list_events(project, filed.id) == history
    assert store.list_tickets(project).items == [before]
    with store._session("check_failed_create") as session:
        assert session.scalar(
            sa.select(sa.func.count())
            .select_from(SqlProjectTicketEvent)
            .where(
                SqlProjectTicketEvent.workspace_id == 0,
                SqlProjectTicketEvent.project_id == project,
            )
        ) == len(history.items)
    if operation == "create":
        assert _create(store, project).number == before.number + 1


@pytest.mark.asyncio
@pytest.mark.parametrize("removed", [False, True], ids=["activity", "removal"])
async def test_unsent_watch_frames_are_retried(service: Any, removed: bool) -> None:
    """Unsent activity and removal frames survive retry on the same watcher."""
    from omnigent.factory.ticket_updates import SocketTickets

    factory, caller = service
    filed = _create(factory.tickets, caller.project.id)
    watcher = SocketTickets(factory, ALICE)
    try:
        watcher.watch({"tickets": [{"project_id": caller.project.id, "ticket_id": filed.id}]})
        if removed:
            factory.tickets.delete_ticket(caller.project.id, filed.id)
        frames = watcher.frames()
        expected = await anext(frames)
        # The transport fails before resuming the generator after its yield.
        with pytest.raises(ConnectionError, match="send failed"):
            await frames.athrow(ConnectionError("send failed"))
        retry = [frame async for frame in watcher.frames()]
        assert retry == [expected]
        assert [frame async for frame in watcher.frames()] == []
    finally:
        watcher.close()


@pytest.mark.parametrize(
    ("reason", "waiting", "kind", "until"),
    [
        (None, None, None, None),
        ("question", "2030-01-01T10:00Z Later", "person", None),
        *[(reason, None, "sign_off", None) for reason in ("product-ok", "risk-ok", "owner-ok")],
        ("new-reason", None, "unknown", None),
        (None, "2030-01-01T10:00Z Later", "until", 1893492000),
        (None, "2020-01-01T10:00Z Past", "until", 1577872800),
        *[
            (None, value, "unknown", None)
            for value in ("invalid time", "2030-01-01T10:00", "1960-01-01T10:00Z")
        ],
    ],
)
def test_card_wait_interpretation(reason, waiting, kind, until):
    """Guard timestamp validity and ask precedence without repeating route setup."""
    from omnigent.factory.ticket_card_status import _wait

    row = {"labels": [] if waiting is None else [{"key": "waiting", "value": waiting}]}
    ask = (
        None
        if reason is None
        else {"reason": reason, "responders": ["reader@example.test"], "raised_at": 123}
    )
    result = _wait(row, ask)
    assert result == (
        None
        if kind is None
        else {
            "kind": kind,
            "reason": reason,
            "responders": [] if ask is None else ask["responders"],
            "raised_at": None if ask is None else 123,
            "until": until,
        }
    )


@pytest.mark.parametrize(
    (
        "status",
        "age",
        "pending",
        "blocked",
        "error",
        "archived",
        "background",
        "expected",
        "respond",
    ),
    [
        ("running", 0, 0, None, "", False, False, "running", False),
        ("idle", 0, 0, None, "", False, False, "idle", False),
        ("waiting", 0, 0, None, "", False, False, "waiting", False),
        ("failed", 0, 0, None, "", False, False, "error", False),
        ("running", 91, 0, None, "", False, False, "unknown", False),
        ("idle", 0, 2, None, "", False, False, "waiting for approval", True),
        ("running", 0, 0, "approval", "", False, False, "waiting for approval", True),
        ("idle", 91, 0, None, "disconnected", False, False, "disconnected", False),
        ("idle", 0, 0, None, "error", False, False, "error", False),
        ("running", 0, 1, None, "error", True, False, "archived", False),
        ("idle", 0, 0, None, "", False, True, "running", False),
        ("idle", 91, 0, None, "", False, True, "unknown", False),
    ],
)
def test_card_agent_interpretation(
    status, age, pending, blocked, error, archived, background, expected, respond
):
    """Guard approval, archive, heartbeat and error precedence below the live-access HTTP grid."""
    from omnigent.entities import Conversation
    from omnigent.factory.ticket_card_status import _agent
    from omnigent.stores.conversation_store.activity_error import LATEST_ACTIVITY_ERROR_LABEL_KEY

    now = 2000000000
    session = Conversation(
        id="session",
        created_at=now - 3600,
        updated_at=now - 60,
        root_conversation_id="session",
        title="Builder",
        runner_id="runner",
        runner_last_seen=now - age,
        live_status=status,
        pending_elicitation_count=pending,
        blocked_on=blocked,
        labels={LATEST_ACTIVITY_ERROR_LABEL_KEY: error},
        archived=archived,
        background_work_running=background,
    )
    agent = _agent(session.id, {session.id: session}, {session.id}, {}, {}, None, now)
    assert agent["state"] == expected and agent["can_respond"] is respond
    assert agent["name"] == "Builder" and agent["last_update"] == now - 60
    assert agent["redacted"] is False
