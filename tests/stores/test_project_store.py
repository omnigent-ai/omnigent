"""Tests for :class:`SqlAlchemyProjectStore`.

Exercises ``create``, ``get``, ``list``, ``update`` and ``delete`` against a
real SQLite database, covering owner scoping and per-owner name uniqueness.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import mysql, sqlite
from sqlalchemy.exc import IntegrityError

import omnigent.factory.ticket_store as ticket_store_module
import omnigent.stores.project_store.sqlalchemy_store as project_store_module
from omnigent.db.db_models import (
    ConversationBase,
    OmnigentBase,
    SqlProject,
    SqlProjectShare,
    SqlProjectTicketCounter,
)
from omnigent.db.query_context import current_query_name
from omnigent.db.utils import create_small_pool_engine, run_write_transaction
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.factory.ticket_store import EventActor, SqlAlchemyProjectTicketStore
from omnigent.stores.project_store.access import DefaultProjectAccessProvider
from omnigent.stores.project_store.sqlalchemy_store import (
    SqlAlchemyProjectStore,
    _ticket_counter_storage_exists,
    _ticket_number_schema_ready,
)
from tests._helpers.statements import is_write_statement, recorded_statements


# projects.id is a Uuid16 column (16 raw bytes) read back as bare 32-char hex.
# ``_uid`` maps a readable seed to a deterministic bare-hex UUID so tests stay
# legible while the store still round-trips real UUIDs.
def _uid(seed: str) -> str:
    """Deterministic bare 32-char hex UUID string from a short readable seed."""
    return uuid.uuid5(uuid.NAMESPACE_DNS, seed).hex


@pytest.fixture()
def store(db_uri: str) -> SqlAlchemyProjectStore:
    """A fresh :class:`SqlAlchemyProjectStore` backed by the test SQLite DB.

    :param db_uri: Per-test SQLite URI from the root conftest fixture.
    :returns: A ready-to-use :class:`SqlAlchemyProjectStore` instance.
    """
    return SqlAlchemyProjectStore(db_uri)


def _factory_project(store: SqlAlchemyProjectStore, seed: str = "factory-delete") -> str:
    project_id = _uid(seed)
    store.create(project_id, seed, "owner@example.test")
    with store._engine.begin() as connection:
        connection.execute(
            sa.update(SqlProject)
            .where(SqlProject.id == project_id)
            .values(config='{"factory":{}}')
        )
    return project_id


def test_session_filing_serializes_with_project_deletion(store: SqlAlchemyProjectStore) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from omnigent.factory.file_lifecycle import FactoryFileLifecycle
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
    from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore

    project_id = _factory_project(store)
    conversations = SqlAlchemyConversationStore(store.storage_location)
    member = conversations.create_conversation()
    missing_project = _uid("missing-project")
    with recorded_statements(engines=[store._engine]) as statements:
        assert conversations.set_conversation_project(member.id, missing_project)
    filed = conversations.get_conversation(member.id)
    assert filed is not None and filed.project_id == missing_project
    assert not any("FROM projects" in sql for sql in statements), statements
    checked_owners: list[str | None] = []
    enabled_owners = {"owner@example.test"}

    def owner_enabled(owner_id: str | None) -> bool:
        checked_owners.append(owner_id)
        return owner_id in enabled_owners

    with pytest.raises(OmnigentError, match="Project not found"):
        conversations.set_conversation_project(
            member.id, _uid("gone"), fence_project=owner_enabled
        )
    assert conversations.set_conversation_project(
        member.id, project_id, fence_project=owner_enabled
    )
    assert checked_owners == ["owner@example.test"]
    assert conversations.set_conversation_project(member.id, None)
    FactoryFileLifecycle(
        SqlAlchemyFileStore(store.storage_location), store.storage_location
    ).mark_project_deleting(project_id)
    enabled_owners.clear()
    assert conversations.set_conversation_project(
        member.id, project_id, fence_project=owner_enabled
    )
    assert conversations.set_conversation_project(member.id, None)
    enabled_owners.add("owner@example.test")
    with pytest.raises(OmnigentError, match="deletion is in progress"):
        conversations.set_conversation_project(member.id, project_id, fence_project=owner_enabled)
    assert checked_owners == ["owner@example.test"] * 3
    probed, release, admitted, finished = (Event() for _ in range(4))

    def hold_after_lock(_conn, _cursor, statement, _params, _ctx, _many):
        if (current_query_name() or "").endswith(
            "delete_project"
        ) and "FROM projects" in statement:
            probed.set()
            assert release.wait(10)

    def file_member() -> bool:
        admitted.set()
        try:
            return conversations.set_conversation_project(
                member.id, project_id, fence_project=owner_enabled
            )
        finally:
            finished.set()

    sa.event.listen(store._engine, "after_cursor_execute", hold_after_lock)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            deleting = pool.submit(store.delete, project_id, user_id="owner@example.test")
            try:
                assert probed.wait(10)
                filing = pool.submit(file_member)
                assert admitted.wait(10)
                assert not finished.wait(0.1)
            finally:
                release.set()
            assert deleting.result(timeout=10)
            with pytest.raises(OmnigentError, match="Project not found"):
                filing.result(timeout=10)
    finally:
        release.set()
        sa.event.remove(store._engine, "after_cursor_execute", hold_after_lock)
    current = conversations.get_conversation(member.id)
    assert current is not None and not current.archived and current.project_id is None
    assert store.get(project_id, user_id="owner@example.test") is None


def test_delete_factory_project_keeps_default_sql(store: SqlAlchemyProjectStore) -> None:
    project_id = _factory_project(store)
    assert store.ticket_numbers_ready()
    with store._engine.begin() as connection:
        connection.execute(
            sa.insert(SqlProjectShare).values(
                workspace_id=0,
                project_id=project_id,
                user_id="member@example.test",
                level=1,
                created_at=1,
            )
        )
        connection.execute(
            sa.insert(SqlProjectTicketCounter).values(
                workspace_id=0, project_id=project_id, last_number=41
            )
        )
    commits: list[sa.Connection] = []
    record_commit = commits.append
    sa.event.listen(store._engine, "commit", record_commit)
    try:
        with recorded_statements(engines=[store._engine]) as statements:
            assert store.delete(project_id, user_id="owner@example.test")
    finally:
        sa.event.remove(store._engine, "commit", record_commit)
    assert len(commits) == 1
    dialect = store._engine.dialect.name
    lock = "" if dialect == "sqlite" else " FOR UPDATE"
    limit = " LIMIT ? OFFSET ?" if dialect == "sqlite" else " LIMIT ?"
    hint = " FORCE INDEX (PRIMARY)" if dialect == "mysql" else ""
    preference_key = "key" if dialect in {"postgresql", "cockroachdb"} else '"key"'
    expected = (
        ["PRAGMA foreign_keys = ON", "PRAGMA busy_timeout = 20000", "BEGIN IMMEDIATE"]
        if dialect == "sqlite"
        else []
    ) + [
        "SELECT projects.workspace_id AS projects_workspace_id, projects.id AS projects_id, "
        "projects.name AS projects_name, projects.user_id AS projects_user_id, "
        "projects.created_at AS projects_created_at, projects.updated_at AS projects_updated_at, "
        "projects.config AS projects_config FROM projects "
        "WHERE projects.workspace_id = ? AND projects.id = ?" + lock,
        "SELECT count(*) AS count_1 FROM (SELECT project_tickets.id AS id FROM project_tickets"
        + hint
        + " WHERE project_tickets.workspace_id = ? AND project_tickets.project_id = ?"
        + limit
        + ") AS anon_1",
        "SELECT project_identities.id FROM project_identities"
        + hint
        + " WHERE project_identities.workspace_id = ? AND project_identities.project_id = ? "
        "ORDER BY project_identities.id" + limit,
        "SELECT project_shares.user_id FROM project_shares "
        "WHERE project_shares.workspace_id = ? AND project_shares.project_id = ?" + limit,
        "DELETE FROM preferences WHERE preferences.workspace_id = ? "
        "AND preferences.user_id IN (?) "
        f"AND preferences.{preference_key} = ?",
        "DELETE FROM project_shares WHERE project_shares.workspace_id = ? "
        "AND project_shares.project_id = ? AND project_shares.user_id IN (?)",
        "DELETE FROM preferences WHERE preferences.workspace_id = ? AND preferences.user_id = ? "
        f"AND preferences.{preference_key} = ?",
        "DELETE FROM project_ticket_counters WHERE project_ticket_counters.workspace_id = ? "
        "AND project_ticket_counters.project_id = ?",
        "DELETE FROM projects WHERE projects.workspace_id = ? AND projects.id = ?",
    ]
    # Normalize driver bind syntax and casts; preserve the SQL, hints and order.
    assert [
        " ".join(
            re.sub(r"%\([^)]+\)s(?:::[A-Z]+)?|%s", "?", sql).replace("`key`", '"key"').split()
        )
        for sql in statements
    ] == expected
    with store._engine.begin() as connection:
        assert (
            connection.scalar(sa.select(sa.func.count()).select_from(SqlProjectTicketCounter)) == 0
        )


def test_delete_factory_project_skips_unavailable_sql_grants(db_uri: str) -> None:
    store = SqlAlchemyProjectStore(
        db_uri,
        access_provider=DefaultProjectAccessProvider(),
        sql_grants_ready=lambda: False,
    )
    project_id = _factory_project(store)
    with recorded_statements(engines=[store._engine]) as statements:
        assert store.delete(project_id, user_id="owner@example.test")
    assert statements
    assert not any("project_shares" in sql for sql in statements)
    assert not any("preferences.user_id IN" in sql for sql in statements)


def test_delete_skips_factory_tables_until_they_are_ready(db_uri: str) -> None:
    ready = False
    store = SqlAlchemyProjectStore(db_uri, factory_tables_ready=lambda: ready)
    with recorded_statements(engines=[store._engine]) as readiness_statements:
        assert not store.ticket_numbers_ready()
    assert not any("project_ticket" in sql for sql in readiness_statements)
    project_id = _factory_project(store)
    with recorded_statements(engines=[store._engine]) as deferred:
        assert store.delete(project_id, user_id="owner@example.test")
    store.create(project_id, "ordinary", "owner@example.test")
    with recorded_statements(engines=[store._engine]) as ordinary:
        assert store.delete(project_id, user_id="owner@example.test")
    assert deferred == ordinary
    assert not any(
        table in sql
        for sql in deferred
        for table in ("project_tickets", "project_identities", "project_shares", "preferences")
    )
    ready = True
    project_id = _factory_project(store)
    with recorded_statements(engines=[store._engine]) as available:
        assert store.delete(project_id, user_id="owner@example.test")
    assert any("project_tickets" in sql for sql in available)
    assert any("project_identities" in sql for sql in available)
    assert any("project_shares" in sql for sql in available)


def test_delete_skips_ticket_counter_until_number_schema_is_ready(db_uri: str) -> None:
    store = SqlAlchemyProjectStore(db_uri, ticket_numbers_ready=lambda: False)
    project_id = _factory_project(store, "number-schema-not-ready")
    with recorded_statements(engines=[store._engine]) as statements:
        assert store.delete(project_id, user_id="owner@example.test")
    assert not any("project_ticket_counters" in sql for sql in statements)


def test_factory_project_delete_refreshes_explicit_number_readiness(db_uri: str) -> None:
    ready = False
    reads: list[bool] = []

    def numbers_ready() -> bool:
        reads.append(ready)
        return ready

    store = SqlAlchemyProjectStore(db_uri, ticket_numbers_ready=numbers_ready)
    project_id = _factory_project(store, "refreshed-number-readiness-delete")
    assert not store.ticket_numbers_ready()
    ready = True
    with store._engine.begin() as connection:
        connection.execute(
            sa.insert(SqlProjectTicketCounter).values(
                workspace_id=0, project_id=project_id, last_number=7
            )
        )

    assert store.delete(project_id, user_id="owner@example.test")
    assert reads == [False, True]
    with store._engine.begin() as connection:
        assert (
            connection.scalar(sa.select(sa.func.count()).select_from(SqlProjectTicketCounter)) == 0
        )


def test_factory_project_delete_detects_number_schema_lazily(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SqlAlchemyProjectStore(db_uri)
    project_id = _factory_project(store, "lazy-number-schema-delete")
    monkeypatch.setattr(store, "_detect_ticket_numbers_ready", lambda **_kwargs: False)
    assert not store.ticket_numbers_ready()

    writer = SqlAlchemyProjectStore(db_uri)
    with store._engine.begin() as connection:
        connection.execute(
            sa.insert(SqlProjectTicketCounter).values(
                workspace_id=0, project_id=project_id, last_number=7
            )
        )
    detect = store._ticket_counter_ready_for_delete
    calls = 0

    def counted_detect(connection: sa.Connection) -> bool:
        nonlocal calls
        calls += 1
        assert connection is not None
        return detect(connection)

    monkeypatch.setattr(store, "_ticket_counter_ready_for_delete", counted_detect)
    assert store.delete(project_id, user_id="owner@example.test")
    assert calls == 1
    with writer._engine.begin() as connection:
        assert (
            connection.scalar(sa.select(sa.func.count()).select_from(SqlProjectTicketCounter)) == 0
        )


def test_factory_project_delete_rolls_back_on_transient_counter_storage_error(
    store: SqlAlchemyProjectStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_id = _factory_project(store, "transient-number-schema-delete")
    with store._engine.begin() as connection:
        connection.execute(
            sa.insert(SqlProjectTicketCounter).values(
                workspace_id=0, project_id=project_id, last_number=7
            )
        )

    detect = _ticket_counter_storage_exists
    calls = 0

    def fail_once(connection: sa.Connection, *, raise_on_sql_error: bool = False) -> bool:
        nonlocal calls
        calls += 1
        assert connection is not None
        assert raise_on_sql_error
        if calls == 1:
            raise sa.exc.SQLAlchemyError("transient schema inspection failure")
        return detect(connection, raise_on_sql_error=raise_on_sql_error)

    monkeypatch.setattr(
        "omnigent.stores.project_store.sqlalchemy_store._ticket_counter_storage_exists",
        fail_once,
    )
    with pytest.raises(OmnigentError) as first:
        store.delete(project_id, user_id="owner@example.test")
    assert first.value.code == ErrorCode.CONFLICT
    assert isinstance(first.value.__cause__, sa.exc.SQLAlchemyError)
    with store._engine.begin() as connection:
        assert (
            connection.scalar(
                sa.select(sa.func.count())
                .select_from(SqlProject)
                .where(SqlProject.id == project_id)
            )
            == 1
        )
        assert (
            connection.scalar(
                sa.select(sa.func.count())
                .select_from(SqlProjectTicketCounter)
                .where(SqlProjectTicketCounter.project_id == project_id)
            )
            == 1
        )
    assert store.delete(project_id, user_id="owner@example.test")
    assert calls == 2
    with store._engine.begin() as connection:
        assert (
            connection.scalar(
                sa.select(sa.func.count())
                .select_from(SqlProjectTicketCounter)
                .where(SqlProjectTicketCounter.project_id == project_id)
            )
            == 0
        )


def test_project_store_construction_defers_ticket_number_schema_detection(
    db_uri: str, store: SqlAlchemyProjectStore
) -> None:
    with recorded_statements(engines=[store._engine]) as statements:
        SqlAlchemyProjectStore(db_uri)
    assert not any(
        marker in sql
        for sql in statements
        for marker in ("project_tickets", "project_ticket_counters", "pg_index")
    )


@pytest.mark.parametrize("failure", ["false", "error"])
def test_ticket_number_readiness_backs_off_between_creates_and_caches_success(
    db_uri: str,
    store: SqlAlchemyProjectStore,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    project_id = _uid(f"number-readiness-{failure}")
    store.create(project_id, f"Readiness {failure}", "owner@example.test")
    now = [0.0]
    monkeypatch.setattr(store, "_monotonic", lambda: now[0])
    calls = 0

    def detect(
        connection: sa.Connection | None = None,
        *,
        raise_on_sql_error: bool = False,
    ) -> bool:
        nonlocal calls
        calls += 1
        assert connection is None
        assert raise_on_sql_error
        if calls == 1:
            if failure == "error":
                raise sa.exc.SQLAlchemyError("transient schema inspection failure")
            return False
        return True

    monkeypatch.setattr(store, "_detect_ticket_numbers_ready", detect)
    tickets = SqlAlchemyProjectTicketStore(
        db_uri,
        ticket_numbers_ready=store.ticket_numbers_ready,
    )
    actor = EventActor(user_id="owner@example.test")
    first = tickets.create_ticket(
        project_id,
        title="First",
        description="",
        stage_id="open",
        actor=actor,
    )
    second = tickets.create_ticket(
        project_id,
        title="Second",
        description="",
        stage_id="open",
        actor=actor,
    )
    assert (first.number, second.number) == (None, None)
    assert calls == 1

    now[0] = 60.0
    third = tickets.create_ticket(
        project_id,
        title="Third",
        description="",
        stage_id="open",
        actor=actor,
    )
    fourth = tickets.create_ticket(
        project_id,
        title="Fourth",
        description="",
        stage_id="open",
        actor=actor,
    )
    assert (third.number, fourth.number) == (1, 2)
    assert calls == 2


def test_ticket_number_readiness_finishes_before_create_transaction(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = create_small_pool_engine(db_uri, pool_size=1, pool_timeout=0.1)
    monkeypatch.setattr(
        project_store_module, "get_or_create_engine", lambda *_args, **_kwargs: engine
    )
    monkeypatch.setattr(
        ticket_store_module, "get_or_create_engine", lambda *_args, **_kwargs: engine
    )
    try:
        projects = SqlAlchemyProjectStore(db_uri)
        project_id = _uid("number-readiness-single-connection")
        projects.create(project_id, "Single connection", "owner@example.test")
        tickets = SqlAlchemyProjectTicketStore(
            db_uri,
            ticket_numbers_ready=projects.ticket_numbers_ready,
        )
        actor = EventActor(user_id="owner@example.test")

        first = tickets.create_ticket(
            project_id,
            title="First",
            description="",
            stage_id="open",
            actor=actor,
        )
        second = tickets.create_ticket(
            project_id,
            title="Second",
            description="",
            stage_id="open",
            actor=actor,
        )

        assert (first.number, second.number) == (1, 2)
    finally:
        engine.dispose()


def test_ticket_number_schema_probe_has_a_stable_query_name(store: SqlAlchemyProjectStore) -> None:
    query_names: list[str | None] = []

    def capture(*_args: Any) -> None:
        query_names.append(current_query_name())

    sa.event.listen(store._engine, "before_cursor_execute", capture)
    try:
        assert _ticket_number_schema_ready(store._engine)
    finally:
        sa.event.remove(store._engine, "before_cursor_execute", capture)
    assert query_names and set(query_names) == {
        "omnigent.project_store.inspect_ticket_number_schema"
    }


def test_ticket_counter_storage_probe_has_a_stable_query_name(
    store: SqlAlchemyProjectStore,
) -> None:
    query_names: list[str | None] = []

    def capture(*_args: Any) -> None:
        query_names.append(current_query_name())

    sa.event.listen(store._engine, "before_cursor_execute", capture)
    try:
        assert _ticket_counter_storage_exists(store._engine)
    finally:
        sa.event.remove(store._engine, "before_cursor_execute", capture)
    assert query_names and set(query_names) == {
        "omnigent.project_store.inspect_ticket_counter_storage"
    }


@pytest.mark.parametrize(
    ("last_number_type", "primary_key"),
    [(sa.String(32), ("workspace_id", "project_id")), (sa.BigInteger(), ("workspace_id",))],
    ids=["wrong-type", "wrong-primary-key"],
)
def test_ticket_number_readiness_rejects_incompatible_counter_shape(
    store: SqlAlchemyProjectStore,
    last_number_type: sa.types.TypeEngine[Any],
    primary_key: tuple[str, ...],
) -> None:
    assert _ticket_number_schema_ready(store._engine)
    metadata = sa.MetaData()
    tickets = sa.Table("project_tickets", metadata, autoload_with=store._engine)
    incompatible = sa.Table(
        "project_ticket_counters",
        metadata,
        sa.Column("workspace_id", tickets.c.workspace_id.type, nullable=False),
        sa.Column("project_id", tickets.c.project_id.type, nullable=False),
        sa.Column("last_number", last_number_type, nullable=False),
        sa.PrimaryKeyConstraint(*primary_key),
    )
    try:
        with store._engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
            SqlProjectTicketCounter.__table__.drop(connection)
            incompatible.create(connection)
        assert not _ticket_number_schema_ready(store._engine)
    finally:
        with store._engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
            incompatible.drop(connection, checkfirst=True)
            SqlProjectTicketCounter.__table__.create(connection, checkfirst=True)


def test_ticket_number_readiness_rejects_nonunique_number_index(
    store: SqlAlchemyProjectStore,
) -> None:
    assert _ticket_number_schema_ready(store._engine)
    metadata = sa.MetaData()
    tickets = sa.Table("project_tickets", metadata, autoload_with=store._engine)
    number_index = next(
        (index for index in tickets.indexes if index.name == "uq_project_tickets_number"),
        None,
    ) or sa.Index(
        "uq_project_tickets_number",
        tickets.c.workspace_id,
        tickets.c.project_id,
        tickets.c.number,
        unique=True,
    )
    incompatible = sa.Index(
        "uq_project_tickets_number",
        tickets.c.workspace_id,
        tickets.c.project_id,
        tickets.c.number,
    )
    try:
        with store._engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
            number_index.drop(connection)
            incompatible.create(connection)
        assert not _ticket_number_schema_ready(store._engine)
    finally:
        with store._engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
            incompatible.drop(connection, checkfirst=True)
            number_index.create(connection, checkfirst=True)


def test_ticket_number_readiness_rejects_an_invisible_index(
    store: SqlAlchemyProjectStore,
) -> None:
    dialect = store._engine.dialect.name
    if dialect not in ("cockroachdb", "mysql"):
        pytest.skip("server index-visibility contract")
    assert _ticket_number_schema_ready(store._engine)
    index = "uq_project_tickets_number"

    def set_visible(visible: bool) -> None:
        state = "VISIBLE" if visible else "INVISIBLE"
        statement = f"ALTER TABLE project_tickets ALTER INDEX {index} {state}"
        if dialect == "cockroachdb":
            state = "VISIBLE" if visible else "NOT VISIBLE"
            statement = f"ALTER INDEX project_tickets@{index} {state}"
        with store._engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
            connection.exec_driver_sql(statement)

    set_visible(False)
    try:
        assert not _ticket_number_schema_ready(store._engine)
    finally:
        set_visible(True)
    assert _ticket_number_schema_ready(store._engine)


# ── create / get ──────────────────────────────────────────────────────────


def test_create_returns_project(store: SqlAlchemyProjectStore) -> None:
    """``create`` echoes the fields back and stamps ``created_at``."""
    project = store.create(_uid("p1"), "My Project", "alice@example.com")
    assert project.id == _uid("p1")
    assert project.name == "My Project"
    assert project.user_id == "alice@example.com"
    assert project.created_at > 0
    assert project.updated_at is None


def test_get_returns_created_project(store: SqlAlchemyProjectStore) -> None:
    """``get`` reads back a created project for its owner."""
    store.create(_uid("p1"), "My Project", "alice@example.com")
    got = store.get(_uid("p1"), user_id="alice@example.com")
    assert got is not None
    assert got.name == "My Project"


def test_get_missing_returns_none(store: SqlAlchemyProjectStore) -> None:
    """``get`` returns ``None`` for an unknown id."""
    assert store.get(_uid("nope"), user_id="alice@example.com") is None


def test_get_scoped_to_owner(store: SqlAlchemyProjectStore) -> None:
    """A project owned by someone else reads back as not found."""
    store.create(_uid("p1"), "Alice Project", "alice@example.com")
    assert store.get(_uid("p1"), user_id="bob@example.com") is None


# ── list ──────────────────────────────────────────────────────────────────


def test_list_orders_by_created_at_then_id(store: SqlAlchemyProjectStore) -> None:
    """``list`` orders by ``created_at ASC, id ASC``.

    Both rows are created in the same second here, so the ``id`` tiebreaker
    decides the order — assert against that rather than insertion order.
    """
    store.create(_uid("p1"), "First", "alice@example.com")
    store.create(_uid("p2"), "Second", "alice@example.com")
    listed = store.list(user_id="alice@example.com")
    assert {p.name for p in listed} == {"First", "Second"}
    # Whatever the tie order, it is ascending by (created_at, id).
    keys = [(p.created_at, p.id) for p in listed]
    assert keys == sorted(keys)


def test_list_scoped_to_owner(store: SqlAlchemyProjectStore) -> None:
    """``list`` only returns the requesting owner's projects."""
    store.create(_uid("p1"), "Alice Project", "alice@example.com")
    store.create(_uid("p2"), "Bob Project", "bob@example.com")
    alice = store.list(user_id="alice@example.com")
    assert [p.name for p in alice] == ["Alice Project"]


def test_list_empty(store: SqlAlchemyProjectStore) -> None:
    """``list`` returns an empty list when the owner has no projects."""
    assert store.list(user_id="alice@example.com") == []


@contextmanager
def _project_reads(store: SqlAlchemyProjectStore) -> Iterator[list[tuple[str, Any]]]:
    """Record each statement on the ``projects`` table with its parameters."""
    reads: list[tuple[str, Any]] = []

    def record(_conn: Any, _cursor: Any, statement: str, parameters: Any, *_args: Any) -> None:
        if "FROM projects" in statement:
            reads.append((statement, parameters))

    sa.event.listen(store._engine, "before_cursor_execute", record)
    try:
        yield reads
    finally:
        sa.event.remove(store._engine, "before_cursor_execute", record)


@contextmanager
def _bound_project_ids(store: SqlAlchemyProjectStore) -> Iterator[list[set[str]]]:
    """Collect the project ids bound into each ``projects`` read, before driver conversion."""
    batches: list[set[str]] = []

    def record(_conn: Any, clause: Any, *_args: Any) -> None:
        compiled = clause.compile() if isinstance(clause, sa.sql.Select) else None
        if compiled is None or "FROM projects" not in str(compiled):
            return
        values = [
            item
            for value in compiled.params.values()
            for item in (value if isinstance(value, list | tuple) else [value])
        ]
        batches.append(
            {
                item
                for item in values
                if isinstance(item, str) and re.fullmatch("[0-9a-f]{32}", item)
            }
        )

    sa.event.listen(store._engine, "before_execute", record)
    try:
        yield batches
    finally:
        sa.event.remove(store._engine, "before_execute", record)


def test_list_page_walks_the_owner_index_with_a_keyset_cursor(
    store: SqlAlchemyProjectStore,
) -> None:
    """Each page is one LIMITed seek after the previous page's ``(created_at, id)``."""
    created = [
        store.create(_uid(f"page-{index}"), f"Page {index}", "alice@example.com")
        for index in range(5)
    ]
    store.create(_uid("page-bob"), "Bob", "bob@example.com")
    expected = [p.id for p in sorted(created, key=lambda p: (p.created_at, p.id))]

    seen: list[str] = []
    after: str | None = None
    with _project_reads(store) as reads:
        while True:
            page, has_more = store.list_page(user_id="alice@example.com", limit=2, after_id=after)
            seen.extend(p.id for p in page)
            if not has_more:
                break
            after = page[-1].id
    assert seen == expected
    pages = [(statement, parameters) for statement, parameters in reads if "LIMIT" in statement]
    assert len(pages) == 3
    if store._engine.dialect.name == "sqlite":
        # Each page fetches limit + 1 rows to learn ``has_more``; SQLite adds ``OFFSET 0``.
        assert all(tuple(parameters)[-2:] == (3, 0) for _, parameters in pages), pages
        statement, parameters = pages[1]
        with store._engine.connect() as connection:
            plan = str(
                connection.exec_driver_sql("EXPLAIN QUERY PLAN " + statement, parameters).all()
            )
        assert "ix_projects_user_id" in plan and "TEMP B-TREE" not in plan, plan


def test_owner_page_cursor_is_scalar_ranges_on_mysql() -> None:
    """MySQL gets a seekable ``created_at > c OR (created_at = c AND id > i)`` cursor."""
    after = (1_700_000_000, _uid("cursor"))
    compiled = {
        name: str(
            project_store_module.owner_page_statement(
                name, user_id="alice", limit=3, after=after
            ).compile(dialect=dialect)
        )
        for name, dialect in (("mysql", mysql.dialect()), ("sqlite", sqlite.dialect()))
    }
    assert (
        "projects.created_at > %s OR projects.created_at = %s AND projects.id > %s"
        in (compiled["mysql"])
    )
    assert "(projects.created_at, projects.id) > (?, ?)" in compiled["sqlite"]


def test_get_many_reads_only_the_given_owned_ids_in_batches(
    store: SqlAlchemyProjectStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``get_many`` skips other owners and unknown ids and returns ``list`` order."""
    monkeypatch.setattr(project_store_module, "_ID_BATCH_SIZE", 2)
    owned = [store.create(_uid(f"many-{seed}"), seed, "alice@example.com") for seed in "abc"]
    theirs = store.create(_uid("many-bob"), "Bob", "bob@example.com")
    requested = [owned[2].id, owned[0].id, theirs.id, _uid("many-missing"), owned[0].id]

    with _project_reads(store) as reads, _bound_project_ids(store) as batches:
        found = store.get_many(requested, user_id="alice@example.com")
    assert [p.id for p in found] == [
        p.id for p in sorted([owned[0], owned[2]], key=lambda p: (p.created_at, p.id))
    ]
    assert len(reads) == 2 and all(" IN " in statement for statement, _ in reads)
    bound = set().union(*batches)
    assert owned[1].id not in bound and owned[0].id in bound
    assert store.get_many([], user_id="alice@example.com") == []


def test_get_many_stays_in_the_active_workspace(store: SqlAlchemyProjectStore) -> None:
    """The same id and owner in another workspace is not returned."""
    from omnigent.db.db_models import workspace_scope

    with workspace_scope(101):
        here = store.create(_uid("many-workspace"), "Here", "alice")
    with workspace_scope(102):
        store.create(_uid("many-workspace"), "Elsewhere", "alice")
    with workspace_scope(101):
        assert store.get_many([here.id], user_id="alice") == [here]


@pytest.mark.parametrize("dialect_name", [None, "cloudflare_d1"], ids=["native", "cloudflare_d1"])
@pytest.mark.parametrize("project_count", [99, 100, 200])
def test_get_for_access_respects_statement_bind_limits(
    store: SqlAlchemyProjectStore,
    monkeypatch: pytest.MonkeyPatch,
    dialect_name: str | None,
    project_count: int,
) -> None:
    from omnigent.db.db_models import workspace_scope

    if dialect_name == "cloudflare_d1" and store._engine.dialect.name != "sqlite":
        pytest.skip("D1 bind-limit simulation requires a SQLite backend.")

    projects = [
        store.create(_uid(f"access-{index}"), f"Project {index}", str(index % 2))
        for index in range(project_count - 1)
    ]
    missing_id = _uid("access-missing")
    with workspace_scope(1):
        store.create(missing_id, "Other workspace", None)
    requested = [project.id for project in projects] + [missing_id]
    # Exercise D1's query budget on SQLite, where its statements are executed.
    with monkeypatch.context() as dialect:
        if dialect_name is not None:
            dialect.setattr(store._engine.dialect, "name", dialect_name)
        with _project_reads(store) as reads:
            found = store.get_for_access(requested)
    assert found == {project.id: project for project in projects}
    bind_counts = [len(parameters) for _, parameters in reads]
    assert bind_counts == (
        [min(99, project_count - start) + 1 for start in range(0, project_count, 99)]
        if dialect_name == "cloudflare_d1"
        else [project_count + 1]
    )
    if dialect_name == "cloudflare_d1":
        assert all(count <= 100 for count in bind_counts)
    with _project_reads(store) as reads:
        assert store.get_for_access([]) == {}
        with pytest.raises(ValueError, match="at most 200"):
            store.get_for_access(requested + [_uid(f"extra-{i}") for i in range(201)])
    assert not reads


# ── single-user (None owner) vs multi-user isolation ────────────────────────


def test_none_owner_and_named_owner_are_isolated(store: SqlAlchemyProjectStore) -> None:
    """The single-user ``None`` owner is a distinct scope from any named user.

    A project created in single-user mode (``user_id=None``) must not be
    visible to a named multi-user identity, and vice versa — the same DB can
    hold both without cross-leaking.
    """
    store.create(_uid("solo"), "Solo Project", None)
    store.create(_uid("alice"), "Alice Project", "alice@example.com")

    # Each scope lists only its own.
    assert [p.name for p in store.list(user_id=None)] == ["Solo Project"]
    assert [p.name for p in store.list(user_id="alice@example.com")] == ["Alice Project"]


def test_named_owner_cannot_get_none_owner_project(store: SqlAlchemyProjectStore) -> None:
    """A ``None``-owner project is not found for a named user (and vice versa)."""
    store.create(_uid("solo"), "Solo", None)
    assert store.get(_uid("solo"), user_id="alice@example.com") is None
    assert store.get(_uid("solo"), user_id=None) is not None


def test_named_owner_cannot_mutate_none_owner_project(store: SqlAlchemyProjectStore) -> None:
    """update / delete on a ``None``-owner project are no-ops for a named user."""
    store.create(_uid("solo"), "Solo", None)
    updated = store.update(_uid("solo"), user_id="alice@example.com", name="Hacked")
    assert updated is None
    deleted = store.delete(_uid("solo"), user_id="alice@example.com")
    assert deleted is False
    # Untouched for the real (None) owner.
    assert store.get(_uid("solo"), user_id=None).name == "Solo"


# ── name uniqueness ────────────────────────────────────────────────────────


def test_create_rejects_duplicate_name_per_owner(store: SqlAlchemyProjectStore) -> None:
    """Two projects with the same name for one owner are rejected."""
    store.create(_uid("p1"), "Dup", "alice@example.com")
    with pytest.raises(OmnigentError) as exc:
        store.create(_uid("p2"), "Dup", "alice@example.com")
    assert exc.value.code == ErrorCode.ALREADY_EXISTS


def test_same_name_allowed_across_owners(store: SqlAlchemyProjectStore) -> None:
    """Two different owners may each have a project with the same name."""
    a = store.create(_uid("p1"), "Shared Name", "alice@example.com")
    b = store.create(_uid("p2"), "Shared Name", "bob@example.com")
    assert a.name == b.name == "Shared Name"


def test_duplicate_name_rejected_for_null_owner(store: SqlAlchemyProjectStore) -> None:
    """Single-user mode (NULL owner) enforces name uniqueness in the store.

    ``_name_taken`` is the sole guard for every owner, NULL included — no unique
    index backs it.
    """
    store.create(_uid("p1"), "Solo", None)
    with pytest.raises(OmnigentError) as exc:
        store.create(_uid("p2"), "Solo", None)
    assert exc.value.code == ErrorCode.ALREADY_EXISTS


def test_duplicate_name_lands_when_precheck_is_bypassed(
    store: SqlAlchemyProjectStore,
) -> None:
    """A duplicate name is accepted once ``_name_taken`` is bypassed.

    No unique index covers (workspace_id, user_id, name), so the pre-check is
    the only guard and a concurrent create racing past it lands. Pins that
    accepted cost: both rows exist, each addressable by its own id.

    Monkeypatching ``_name_taken`` to always-miss simulates two concurrent
    creates both passing the check.
    """
    store.create(_uid("p1"), "Dup", "alice@example.com")
    store._name_taken = lambda *a, **k: False  # type: ignore[method-assign]
    store.create(_uid("p2"), "Dup", "alice@example.com")

    assert [p.name for p in store.list(user_id="alice@example.com")] == ["Dup", "Dup"]
    assert store.get(_uid("p1"), user_id="alice@example.com") is not None
    assert store.get(_uid("p2"), user_id="alice@example.com") is not None


def test_primary_key_collision_is_not_masked(store: SqlAlchemyProjectStore) -> None:
    """Reusing an id surfaces as ``IntegrityError``, not ``ALREADY_EXISTS``.

    The PK is the only remaining constraint on this table, and the store must
    not dress its violation up as a name collision.
    """
    store.create(_uid("p1"), "Original", "alice@example.com")
    store._name_taken = lambda *a, **k: False  # type: ignore[method-assign]
    with pytest.raises(IntegrityError):
        store.create(_uid("p1"), "Different name", "alice@example.com")


# ── config (default session settings) ──────────────────────────────────────


def test_create_defaults_to_empty_config(store: SqlAlchemyProjectStore) -> None:
    """A project created without config reads back an empty dict (SQL NULL)."""
    project = store.create(_uid("p1"), "No Config", "alice@example.com")
    assert project.config == {}
    assert store.get(_uid("p1"), user_id="alice@example.com").config == {}


def test_create_persists_config(store: SqlAlchemyProjectStore) -> None:
    """A config passed to ``create`` round-trips through ``get``/``list``."""
    cfg = {"host_id": "host_abc", "workspace": "/work/repo", "model": "claude-opus-4-8"}
    store.create(_uid("p1"), "Configured", "alice@example.com", cfg)
    assert store.get(_uid("p1"), user_id="alice@example.com").config == cfg
    assert store.list(user_id="alice@example.com")[0].config == cfg


def test_update_replaces_config_and_stamps_updated_at(store: SqlAlchemyProjectStore) -> None:
    """Passing a new ``config`` replaces the stored one and stamps updated_at."""
    store.create(_uid("p1"), "P", "alice@example.com", {"host_id": "old"})
    updated = store.update(
        _uid("p1"), user_id="alice@example.com", config={"host_id": "new", "model": "m"}
    )
    assert updated is not None
    assert updated.config == {"host_id": "new", "model": "m"}
    assert updated.updated_at is not None


def test_update_config_none_leaves_it_unchanged(store: SqlAlchemyProjectStore) -> None:
    """``config=None`` (the default) leaves the stored config untouched."""
    store.create(_uid("p1"), "P", "alice@example.com", {"host_id": "keep"})
    # Rename only — config omitted — must not wipe the stored defaults.
    updated = store.update(_uid("p1"), user_id="alice@example.com", name="Renamed")
    assert updated is not None
    assert updated.config == {"host_id": "keep"}


def test_update_empty_config_clears_defaults(store: SqlAlchemyProjectStore) -> None:
    """An explicit ``config={}`` clears the stored defaults (distinct from None)."""
    store.create(_uid("p1"), "P", "alice@example.com", {"host_id": "drop"})
    updated = store.update(_uid("p1"), user_id="alice@example.com", config={})
    assert updated is not None
    assert updated.config == {}
    assert updated.updated_at is not None


def test_update_same_config_is_noop(store: SqlAlchemyProjectStore) -> None:
    """Re-setting the identical config changes nothing, leaving updated_at None."""
    store.create(_uid("p1"), "P", "alice@example.com", {"host_id": "x"})
    updated = store.update(_uid("p1"), user_id="alice@example.com", config={"host_id": "x"})
    assert updated is not None
    assert updated.updated_at is None


def test_update_rejects_a_stale_config_snapshot(
    store: SqlAlchemyProjectStore, db_uri: str
) -> None:
    """A config write cannot race a Factory enable based on its older snapshot."""
    project_id = _uid("stale-config-update")
    snapshot = store.create(project_id, "P", "alice@example.com", {"host_type": "managed"})
    SqlAlchemyFactorySettingsStore(db_uri).update(
        project_id, actor_user_id="alice@example.com", changes={"enabled": True}
    )

    with pytest.raises(OmnigentError) as conflict:
        store.update(
            project_id,
            user_id="alice@example.com",
            config={},
            expected_runtime_config=snapshot.config,
        )

    assert conflict.value.code == ErrorCode.CONFLICT


def test_project_resend_conditional_write_keeps_owner_edit(
    store: SqlAlchemyProjectStore,
) -> None:
    project_id = _uid("placement-resend")
    owner = "owner@example.test"
    checked = {"host_id": _uid("original-host"), "workspace": "/work"}
    project = store.create(project_id, "P", owner, checked)
    owners = {**checked, "host_id": _uid("another-host")}
    store.update(project_id, user_id=owner, config=owners)
    tables = {
        table.name: table
        for base in (OmnigentBase, ConversationBase)
        for table in base.metadata.sorted_tables
    }

    def snapshot() -> dict[str, list[Any]]:
        with store._engine.connect() as connection:
            return {
                name: sorted(connection.execute(sa.select(table)).fetchall(), key=repr)
                for name, table in tables.items()
                if name not in {"hosts", "users"}
            }

    before = snapshot()
    with recorded_statements(engines=[store._engine]) as statements:
        with pytest.raises(OmnigentError) as error:
            store.update(
                project_id,
                user_id=owner,
                name="Stale rename",
                config=checked,
                expected_runtime_config=checked,
            )
    assert error.value.code == ErrorCode.CONFLICT
    assert snapshot() == before
    assert not [sql for sql in statements if is_write_statement(sql)]
    saved = store.get(project_id, user_id=owner)
    assert saved is not None and saved.config == owners and saved.name == project.name


def test_update_runtime_guard_ignores_unrelated_factory_metadata(
    store: SqlAlchemyProjectStore, db_uri: str
) -> None:
    """Concurrent Factory metadata does not block an unrelated project edit."""
    project_id = _uid("runtime-guard-metadata")
    store.create(project_id, "P", "alice@example.com", {"host_type": "managed"})
    settings = SqlAlchemyFactorySettingsStore(db_uri)
    settings.update(project_id, actor_user_id="alice@example.com", changes={"enabled": True})
    snapshot = store.get(project_id, user_id="alice@example.com")
    assert snapshot is not None
    settings.update(project_id, actor_user_id="alice@example.com", changes={"mandate": "Ship"})

    updated = store.update(
        project_id,
        user_id="alice@example.com",
        config={"host_type": "managed", "icon": "folder"},
        expected_runtime_config=snapshot.config,
    )

    assert updated is not None
    assert updated.config["icon"] == "folder"
    assert updated.config["factory"]["mandate"] == "Ship"


def test_create_rejects_oversized_config(store: SqlAlchemyProjectStore) -> None:
    """A config whose serialized form exceeds the cap is rejected on create.

    The value is persisted verbatim and reflected back on every read, so an
    unbounded blob is capped as defense-in-depth (INVALID_INPUT → HTTP 400).
    """
    huge = {"blob": "x" * (64 * 1024 + 1)}
    with pytest.raises(OmnigentError) as exc:
        store.create(_uid("p1"), "Big", "alice@example.com", huge)
    assert exc.value.code == ErrorCode.INVALID_INPUT


def test_update_rejects_oversized_config(store: SqlAlchemyProjectStore) -> None:
    """An oversized config is rejected on update, leaving the row unchanged."""
    store.create(_uid("p1"), "P", "alice@example.com", {"host_id": "keep"})
    huge = {"blob": "x" * (64 * 1024 + 1)}
    with pytest.raises(OmnigentError) as exc:
        store.update(_uid("p1"), user_id="alice@example.com", config=huge)
    assert exc.value.code == ErrorCode.INVALID_INPUT
    # The prior config is untouched (the encode guard fires before any write).
    assert store.get(_uid("p1"), user_id="alice@example.com").config == {"host_id": "keep"}


def test_decode_coerces_non_object_blob_to_empty(store: SqlAlchemyProjectStore) -> None:
    """A stored non-object blob (manual edit / future writer) reads back as {}.

    The encode path only ever writes JSON objects, but ``decode_config`` must
    stay defensive so callers can always treat config as a mapping.
    """
    from sqlalchemy import text as sa_text

    store.create(_uid("p1"), "P", "alice@example.com")
    # Bypass the store to plant a scalar JSON blob directly.
    with store._engine.begin() as conn:
        conn.execute(
            sa_text("UPDATE projects SET config = :c WHERE id = :i"),
            {"c": '"just a string"', "i": _uid("p1")},
        )
    got = store.get(_uid("p1"), user_id="alice@example.com")
    assert got is not None
    assert got.config == {}


# ── update ─────────────────────────────────────────────────────────────────


def test_update_renames_and_stamps_updated_at(store: SqlAlchemyProjectStore) -> None:
    """Renaming changes ``name`` and sets ``updated_at``."""
    store.create(_uid("p1"), "Old", "alice@example.com")
    updated = store.update(_uid("p1"), user_id="alice@example.com", name="New")
    assert updated is not None
    assert updated.name == "New"
    assert updated.updated_at is not None


def test_update_noop_leaves_updated_at_none(store: SqlAlchemyProjectStore) -> None:
    """An update that changes nothing leaves ``updated_at`` untouched."""
    store.create(_uid("p1"), "Same", "alice@example.com")
    updated = store.update(_uid("p1"), user_id="alice@example.com", name="Same")
    assert updated is not None
    assert updated.updated_at is None


def test_update_missing_returns_none(store: SqlAlchemyProjectStore) -> None:
    """Updating an unknown project returns ``None``."""
    updated = store.update(_uid("nope"), user_id="alice@example.com", name="X")
    assert updated is None


def test_update_scoped_to_owner(store: SqlAlchemyProjectStore) -> None:
    """A non-owner cannot rename another user's project."""
    store.create(_uid("p1"), "Alice Project", "alice@example.com")
    updated = store.update(_uid("p1"), user_id="bob@example.com", name="Hacked")
    assert updated is None
    # Unchanged for the real owner.
    assert store.get(_uid("p1"), user_id="alice@example.com").name == "Alice Project"


def test_update_rejects_duplicate_name(store: SqlAlchemyProjectStore) -> None:
    """Renaming onto another of the owner's project names is rejected."""
    store.create(_uid("p1"), "First", "alice@example.com")
    store.create(_uid("p2"), "Second", "alice@example.com")
    with pytest.raises(OmnigentError) as exc:
        store.update(_uid("p2"), user_id="alice@example.com", name="First")
    assert exc.value.code == ErrorCode.ALREADY_EXISTS


# ── delete ─────────────────────────────────────────────────────────────────


def test_delete_removes_project(store: SqlAlchemyProjectStore) -> None:
    """``delete`` removes the project and is idempotent."""
    store.create(_uid("p1"), "Doomed", "alice@example.com")
    deleted = store.delete(_uid("p1"), user_id="alice@example.com")
    assert deleted is True
    assert store.get(_uid("p1"), user_id="alice@example.com") is None
    deleted_again = store.delete(_uid("p1"), user_id="alice@example.com")
    assert deleted_again is False


def test_delete_scoped_to_owner(store: SqlAlchemyProjectStore) -> None:
    """A non-owner cannot delete another user's project."""
    store.create(_uid("p1"), "Alice Project", "alice@example.com")
    deleted = store.delete(_uid("p1"), user_id="bob@example.com")
    assert deleted is False
    assert store.get(_uid("p1"), user_id="alice@example.com") is not None


def test_order_owner_isolation_and_last_write_wins(store: SqlAlchemyProjectStore) -> None:
    """Local and authenticated owners have independent orders and resets."""
    a = store.create(_uid("order-a"), "A", None)
    b = store.create(_uid("order-b"), "B", None)
    other = store.create(_uid("order-other"), "Other", "alice")
    assert store.get_order(user_id=None) is None
    store.save_order([b.id, a.id], user_id=None)
    store.save_order([other.id], user_id="alice")
    assert store.get_order(user_id=None) == [b.id, a.id]
    assert store.get_order(user_id="alice") == [other.id]
    store.save_order([a.id, b.id], user_id=None)
    assert store.get_order(user_id=None) == [a.id, b.id]
    for invalid in ([a.id, a.id], [other.id], ["missing"]):
        with pytest.raises(OmnigentError):
            store.save_order(invalid, user_id=None)
        assert store.get_order(user_id=None) == [a.id, b.id]
    store.save_order([], user_id=None)
    assert store.get_order(user_id=None) == []
    store.save_order(None, user_id=None)
    assert store.get_order(user_id=None) is None
    assert store.get_order(user_id="alice") == [other.id]


def test_order_validates_ownership_by_reading_only_the_submitted_ids(
    store: SqlAlchemyProjectStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Saving an order reads the submitted ids in batches, not every owned project."""
    monkeypatch.setattr(project_store_module, "_ID_BATCH_SIZE", 2)
    ids = [store.create(_uid(f"ordered-{index}"), f"O{index}", None).id for index in range(3)]
    unranked = store.create(_uid("ordered-unranked"), "Unranked", None)

    with _project_reads(store) as reads, _bound_project_ids(store) as batches:
        store.save_order(ids[::-1], user_id=None)
    assert store.get_order(user_id=None) == ids[::-1]
    assert len(reads) == 2 and all(" IN " in statement for statement, _ in reads)
    bound = set().union(*batches)
    assert bound == set(ids) and unranked.id not in bound


def test_order_workspace_isolation(store: SqlAlchemyProjectStore) -> None:
    """An owner's saved IDs and write validation stay inside their workspace."""
    from omnigent.db.db_models import workspace_scope

    with workspace_scope(101):
        project = store.create(_uid("scoped-order"), "A", "alice")
        store.save_order([project.id], user_id="alice")
    with workspace_scope(102):
        assert store.get_order(user_id="alice") is None
        with pytest.raises(OmnigentError):
            store.save_order([project.id], user_id="alice")
        store.save_order([], user_id="alice")
    with workspace_scope(101):
        assert store.get_order(user_id="alice") == [project.id]


def test_order_local_alias_does_not_change_project_ownership(
    store: SqlAlchemyProjectStore,
) -> None:
    """None and local share a preference, but keep their original project scopes."""
    project = store.create(_uid("no-auth"), "Local project", None)
    assert store.get_order(user_id="local") is None
    store.save_order([project.id], user_id=None)
    assert store.get_order(user_id="local") == [project.id]
    with pytest.raises(OmnigentError):
        store.save_order([project.id], user_id="local")
    assert store.get(project.id, user_id=None) is not None
    assert store.get(project.id, user_id="local") is None
    store.save_order(None, user_id="local")
    assert store.get_order(user_id=None) is None


@pytest.mark.parametrize("user_id", [None, "alice"])
def test_order_preserves_authentication_fields(
    store: SqlAlchemyProjectStore, user_id: str | None
) -> None:
    """Saving/resetting preferences leaves an existing account's identity intact."""
    from sqlalchemy.orm import Session

    from omnigent.db.db_models import SqlUser

    preference_user_id = "local" if user_id is None else user_id
    with Session(store._engine) as session:
        session.merge(
            SqlUser(
                workspace_id=0,
                id=preference_user_id,
                is_admin=True,
                password_hash="test-hash",
                created_at=123,
                last_login_at=456,
            )
        )
        session.commit()
    project = store.create(_uid("auth-order"), "A", user_id)
    for order in ([project.id], [], None):
        store.save_order(order, user_id=user_id)
        with Session(store._engine) as session:
            user = session.get(SqlUser, (0, preference_user_id))
            assert user is not None
            assert user.is_admin is True
            assert user.password_hash == "test-hash"
            assert user.created_at == 123
            assert user.last_login_at == 456


def test_order_preferences_do_not_create_accounts(
    store: SqlAlchemyProjectStore,
) -> None:
    """Project preferences can be saved without creating authentication rows."""
    from sqlalchemy.orm import Session

    from omnigent.db.db_models import SqlPreference, SqlUser

    with Session(store._engine) as session:
        user = session.get(SqlUser, (0, "local"))
        if user is not None:
            session.delete(user)
            session.commit()
    assert store.get_order(user_id=None) is None
    store.save_order(None, user_id=None)
    with Session(store._engine) as session:
        assert session.get(SqlUser, (0, "local")) is None
        assert session.get(SqlPreference, (0, "local", "project_order")) is None
    store.save_order([], user_id=None)
    with Session(store._engine) as session:
        assert session.get(SqlUser, (0, "local")) is None
        assert session.get(SqlPreference, (0, "local", "project_order")) is not None


def test_order_updates_preserve_other_preferences(store: SqlAlchemyProjectStore) -> None:
    from sqlalchemy.orm import Session

    from omnigent.db.db_models import SqlPreference

    with Session(store._engine) as session:
        session.add(SqlPreference(workspace_id=0, user_id="local", key="theme", value='"dark"'))
        session.commit()
    assert store.get_order(user_id=None) is None
    for order in (None, [], None, []):
        store.save_order(order, user_id=None)
        with Session(store._engine) as session:
            preference = session.get(SqlPreference, (0, "local", "theme"))
            assert preference is not None
            assert preference.value == '"dark"'


def test_alphabetical_mode_retains_manual_order(store: SqlAlchemyProjectStore) -> None:
    a = store.create(_uid("remember-a"), "A", None)
    b = store.create(_uid("remember-b"), "B", None)
    store.save_order([b.id, a.id], user_id=None)
    for _ in range(2):
        preference = store.save_order(None, user_id=None)
        assert preference == {"sort_mode": "alphabetical", "ordered_project_ids": [b.id, a.id]}
        assert store.get_order(user_id=None) is None
        reopened = SqlAlchemyProjectStore(store.storage_location)
        assert reopened.get_order_preference(user_id=None) == preference
        reopened.save_order(preference["ordered_project_ids"], user_id=None)
        assert reopened.get_order(user_id=None) == [b.id, a.id]


def test_original_array_format_preserves_manual_order(store: SqlAlchemyProjectStore) -> None:
    import json

    from sqlalchemy import update
    from sqlalchemy.orm import Session

    from omnigent.db.db_models import SqlPreference

    project = store.create(_uid("original-format"), "A", None)
    store.save_order([], user_id=None)
    with Session(store._engine) as session:
        session.execute(
            update(SqlPreference)
            .where(
                SqlPreference.workspace_id == 0,
                SqlPreference.user_id == "local",
                SqlPreference.key == "project_order",
            )
            .values(value=json.dumps([project.id]))
        )
        session.commit()
    assert store.get_order(user_id=None) == [project.id]
    assert store.save_order(None, user_id=None) == {
        "sort_mode": "alphabetical",
        "ordered_project_ids": [project.id],
    }


def test_concurrent_order_saves_and_mode_changes_retain_manual_ids(
    store: SqlAlchemyProjectStore,
) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    a = store.create(_uid("concurrent-order-a"), "A", "new-owner")
    b = store.create(_uid("concurrent-order-b"), "B", "new-owner")
    orders = [[a.id, b.id], [b.id, a.id]]
    barrier = Barrier(2)

    def save(ids: list[str]) -> None:
        barrier.wait(timeout=5)
        for _ in range(3):
            store.save_order(ids, user_id="new-owner")
            store.save_order(None, user_id="new-owner")

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(save, orders))
    preference = store.get_order_preference(user_id="new-owner")
    assert preference["sort_mode"] == "alphabetical"
    assert preference["ordered_project_ids"] in orders


def test_order_enforces_compressed_blob_capacity(store: SqlAlchemyProjectStore) -> None:
    """Limit stored bytes while retaining orders whose larger JSON compresses to fit."""
    import json

    from sqlalchemy import func, insert, select
    from sqlalchemy.orm import Session

    from omnigent.db.db_models import SqlPreference, SqlProject
    from omnigent.server.schemas import ProjectOrderRequest

    ids = [_uid(f"large-order-{i}") for i in range(10000)]

    def seed_projects(session: Session) -> None:
        session.execute(
            insert(SqlProject),
            [
                {"workspace_id": 0, "id": id, "name": id, "user_id": "large", "created_at": 0}
                for id in ids
            ],
        )

    run_write_transaction(store._session, "seed_large_project_order", seed_projects)
    request = ProjectOrderRequest(ordered_project_ids=ids)
    with (
        _bound_project_ids(store) as batches,
        pytest.raises(OmnigentError, match="too large") as exc,
    ):
        store.save_order(request.ordered_project_ids, user_id="large")
    assert exc.value.code == ErrorCode.INVALID_INPUT
    # Ownership is checked in primary-key batches of at most 500 submitted ids.
    assert len(batches) == 20 and max(len(batch) for batch in batches) == 500
    assert store.get_order(user_id="large") is None

    fitting_ids = ids[:3000]
    assert len(json.dumps(fitting_ids).encode()) > 65535
    store.save_order(fitting_ids, user_id="large")
    assert store.get_order(user_id="large") == fitting_ids
    with Session(store._engine) as session:
        size = session.scalar(
            select(func.length(SqlPreference.value)).where(
                SqlPreference.workspace_id == 0,
                SqlPreference.user_id == "large",
                SqlPreference.key == "project_order",
            )
        )
    assert size is not None and size <= 65535

    with pytest.raises(OmnigentError, match="too large") as exc:
        store.save_order(request.ordered_project_ids, user_id="large")
    assert exc.value.code == ErrorCode.INVALID_INPUT
    assert store.get_order(user_id="large") == fitting_ids
    assert store.save_order(None, user_id="large") == {
        "sort_mode": "alphabetical",
        "ordered_project_ids": fitting_ids,
    }


@pytest.mark.parametrize(
    "raw",
    [
        b"not json",
        b"null",
        b"\xff",
        b"\x00",
        b"\x00\x01invalid",
        b"\x00\x03{}",
        b'{"sort_mode":"invalid","ordered_project_ids":[]}',
        b'{"sort_mode":"manual","ordered_project_ids":[5]}',
        b'{"sort_mode":"manual","ordered_project_ids":["invalid"]}',
        b'{"sort_mode":"manual","ordered_project_ids":{}}',
        b'{"sort_mode":"manual","ordered_project_ids":null}',
    ],
)
def test_invalid_order_falls_back_and_can_be_replaced(
    store: SqlAlchemyProjectStore, raw: bytes
) -> None:
    from sqlalchemy import LargeBinary, bindparam, update

    from omnigent.db.db_models import SqlPreference

    store.save_order([], user_id=None)
    with store._engine.begin() as connection:
        connection.execute(
            update(SqlPreference)
            .where(
                SqlPreference.workspace_id == 0,
                SqlPreference.user_id == "local",
                SqlPreference.key == "project_order",
            )
            .values(value=bindparam("raw", type_=LargeBinary)),
            {"raw": raw},
        )
    default = {"sort_mode": "alphabetical", "ordered_project_ids": None}
    assert store.get_order_preference(user_id=None) == default
    assert store.get_order(user_id=None) is None
    assert store.save_order(None, user_id=None) == default
    assert store.get_order_preference(user_id=None) == default
    store.save_order([], user_id=None)
    assert store.get_order(user_id=None) == []


def test_order_decoder_bounds_size_and_normalizes_duplicate_ids() -> None:
    import json

    from omnigent.db.compression import encode
    from omnigent.stores.project_store.sqlalchemy_store import _decode_order

    a, b = _uid("decode-a"), _uid("decode-b")
    for preference in ([b, a, b], {"sort_mode": "manual", "ordered_project_ids": [b, a, b]}):
        assert _decode_order(encode(json.dumps(preference))) == {
            "sort_mode": "manual",
            "ordered_project_ids": [b, a],
        }
    for preference in ([a] * 10001, ["x" * (512 * 1024)]):
        assert _decode_order(encode(json.dumps(preference))) == {
            "sort_mode": "alphabetical",
            "ordered_project_ids": None,
        }


def test_apply_order_deduplicates_and_appends_unranked_projects() -> None:
    from omnigent.stores.project_store import apply_project_order

    assert apply_project_order(
        ["b", "c", "a"], ["a", "deleted", "a"], project_id=str, project_name=str
    ) == ["a", "b", "c"]


@pytest.mark.parametrize("user_id", ["alice@example.com", None])
@pytest.mark.parametrize("count", [0, 1, 199, 200, 201, 450])
def test_save_order_batch_and_reset_parity(
    store: SqlAlchemyProjectStore, user_id: str | None, count: int
) -> None:
    from omnigent.server.feature_flags import Feature
    from tests._helpers.import_host_harness import serving_features

    ids = sorted((_uid(f"order-{i}") for i in range(count)), reverse=True)
    if ids:
        with store._engine.begin() as connection:
            connection.execute(
                sa.insert(SqlProject),
                [{"id": pid, "name": pid, "user_id": user_id, "created_at": 0} for pid in ids],
            )

    for features in (set(), {Feature.BOUNDED_STORE_READS_P2}):
        with serving_features(features):
            # Start each save in alphabetical mode so a skipped write cannot pass.
            assert store.get_order(user_id=user_id) is None
            with _bound_project_ids(store) as batches:
                saved = store.save_order(ids.copy(), user_id=user_id)
            size = 200 if features else project_store_module._ID_BATCH_SIZE
            assert batches == [set(ids[i : i + size]) for i in range(0, count, size)]
            assert saved == {"sort_mode": "manual", "ordered_project_ids": ids}
            assert store.get_order_preference(user_id=user_id) == saved
            assert store.get_order(user_id=user_id) == ids

            with _project_reads(store) as reads:
                reset = store.save_order(None, user_id=user_id)
            assert reads == []
            assert reset == {"sort_mode": "alphabetical", "ordered_project_ids": ids}
            assert store.get_order_preference(user_id=user_id) == reset
            assert store.get_order(user_id=user_id) is None


@pytest.mark.parametrize("user_id", ["alice@example.com", None])
def test_save_order_invalid_second_batch_preserves_preference(
    store: SqlAlchemyProjectStore, user_id: str | None
) -> None:
    from omnigent.db.db_models import current_workspace_id, workspace_scope
    from omnigent.server.feature_flags import Feature
    from tests._helpers.import_host_harness import serving_features

    ids = [_uid(f"valid-{i}") for i in range(200)]
    with store._engine.begin() as connection:
        connection.execute(
            sa.insert(SqlProject),
            [{"id": pid, "name": pid, "user_id": user_id, "created_at": 0} for pid in ids],
        )
    foreign = store.create(_uid("foreign"), "Foreign", "bob@example.com")
    with workspace_scope(current_workspace_id() + 1):
        elsewhere = store.create(_uid("elsewhere"), "Elsewhere", user_id)

    invalid = [foreign.id, elsewhere.id, _uid("missing"), ids[0], "f" * 31 + "g"]
    if user_id is not None:
        # Equality with a NULL owner produces SQL NULL, not a boolean false.
        invalid.append(store.create(_uid("local"), "Local", None).id)
    previous = store.save_order([ids[1], ids[0]], user_id=user_id)
    for last_id in invalid:
        for features in (set(), {Feature.BOUNDED_STORE_READS_P2}):
            with serving_features(features), pytest.raises(OmnigentError) as error:
                store.save_order([*ids, last_id], user_id=user_id)
            assert error.value.code == ErrorCode.INVALID_INPUT
            assert error.value.message == "Invalid project order"
            assert store.get_order_preference(user_id=user_id) == previous


@pytest.mark.parametrize("user_id", ["alice@example.com", None])
def test_save_order_sqlite_primary_key_without_statistics(
    store: SqlAlchemyProjectStore, user_id: str | None
) -> None:
    from omnigent.server.feature_flags import Feature
    from tests._helpers.import_host_harness import serving_features

    if store._engine.dialect.name != "sqlite":
        pytest.skip("SQLite query plan")
    ids = [_uid(f"plan-{i}") for i in range(550)]
    with store._engine.begin() as connection:
        connection.execute(
            sa.insert(SqlProject),
            [{"id": pid, "name": pid, "user_id": user_id, "created_at": 0} for pid in ids],
        )
    with serving_features({Feature.BOUNDED_STORE_READS_P2}), _project_reads(store) as reads:
        store.save_order(ids[:450], user_id=user_id)

    assert len(reads) == 3
    with store._engine.connect() as connection:
        assert not sa.inspect(connection).has_table("sqlite_stat1")
        for (sql, params), chunk in zip(
            reads, [ids[:200], ids[200:400], ids[400:450]], strict=True
        ):
            assert [
                bytes(p).hex() for p in params if isinstance(p, (bytes, memoryview))
            ] == sorted(chunk)
            plan = connection.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, params).all()
            details = " ".join(row[3] for row in plan)
            assert "SEARCH projects USING INDEX sqlite_autoindex_projects_1" in details
            assert "workspace_id=? AND id=?" in details
            assert "ix_projects_workspace_user_name" not in details
            assert "ix_projects_user_id" not in details
            assert "SCAN projects" not in details


@pytest.mark.parametrize("user_id", ["alice@example.com", None])
def test_save_order_flag_off_sql_budget(
    store: SqlAlchemyProjectStore, user_id: str | None
) -> None:
    from tests._helpers.import_host_harness import serving_features

    size = project_store_module._ID_BATCH_SIZE
    assert size == 500
    ids = [_uid(f"legacy-{i}") for i in range(size + 1)]
    with store._engine.begin() as connection:
        connection.execute(
            sa.insert(SqlProject),
            [{"id": pid, "name": pid, "user_id": user_id, "created_at": 0} for pid in ids],
        )

    with serving_features(set()), recorded_statements(engines=[store._engine]) as statements:
        store.save_order(ids, user_id=user_id)

    assert all("FORCE INDEX" not in sql.upper() for sql in statements)
    sql = [
        " ".join(re.sub(r"%\([^)]+\)s(?:::[A-Z]+)?|%s", "?", statement).split())
        for statement in statements
    ]
    if store._engine.dialect.name == "sqlite":
        assert sql[:3] == [
            "PRAGMA foreign_keys = ON",
            "PRAGMA busy_timeout = 20000",
            "BEGIN IMMEDIATE",
        ]
        sql = sql[3:]
    if user_id is not None:
        assert "FROM users WHERE users.workspace_id = ? AND users.id = ?" in sql[0]
        sql = sql[1:]
    owner = "IS NULL" if user_id is None else "= ?"
    assert sql[:-1] == [
        "SELECT projects.id FROM projects WHERE projects.workspace_id = ? "
        f"AND projects.id IN ({', '.join(['?'] * count)}) AND projects.user_id {owner}"
        for count in (size, 1)
    ]
    assert sql[-1].startswith("INSERT INTO preferences ")
    assert store.get_order(user_id=user_id) == ids


def test_save_order_mysql_primary_index_hint_only_when_enabled(
    store: SqlAlchemyProjectStore,
) -> None:
    from omnigent.server.feature_flags import Feature
    from tests._helpers.import_host_harness import serving_features

    user_id = "alice@example.com"
    project = store.create(_uid("hint"), "Hint", user_id)
    queries: list[str] = []

    def compile_mysql(_connection: Any, clause: Any, *_args: Any) -> None:
        if isinstance(clause, sa.sql.Select):
            sql = str(clause.compile(dialect=mysql.dialect()))
            if "FROM projects" in sql:
                queries.append(" ".join(sql.split()))

    sa.event.listen(store._engine, "before_execute", compile_mysql)
    try:
        with serving_features(set()) as active:
            store.save_order([project.id], user_id=user_id)
            active.add(Feature.BOUNDED_STORE_READS_P2)
            store.save_order([project.id], user_id=user_id)
    finally:
        sa.event.remove(store._engine, "before_execute", compile_mysql)
    legacy, bounded = queries
    assert "FORCE INDEX" not in legacy
    assert "FROM projects FORCE INDEX (PRIMARY) WHERE" in bounded


def test_save_order_d1_raw_bind_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    import json
    import sqlite3
    from contextlib import closing

    import httpx
    import respx
    from sqlalchemy_cloudflare_d1.dialect import CloudflareD1Dialect

    from omnigent.db.db_models import SqlPreference, SqlUser
    from omnigent.server.feature_flags import Feature
    from tests._helpers.import_host_harness import serving_features
    from tests.db.test_d1_fts_dialect import _D1_BASE, _TXN_KEYWORDS, _d1_response

    user_id = "alice@example.com"
    ids = [_uid(f"d1-{i}") for i in range(105)]
    chunks: list[int] = []

    def raw(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        sql = body["sql"]
        params = body.get("params") or []
        assert len(params) <= 100, sql
        if "FROM projects" in sql:
            assert user_id in params and 0 in params
            chunks.append(len(params) - 2)
        if sql.split()[0].upper() in _TXN_KEYWORDS:
            return httpx.Response(200, json=_d1_response([], []))
        cursor = backing.execute(sql, params)
        columns = [column[0] for column in cursor.description or ()]
        return httpx.Response(200, json=_d1_response(columns, cursor.fetchall()))

    monkeypatch.setenv("CF_D1_BASE_URL", _D1_BASE)
    with (
        closing(sqlite3.connect(":memory:", isolation_level=None)) as backing,
        respx.mock as router,
    ):
        router.post(f"{_D1_BASE}/raw").mock(side_effect=raw)
        engine = sa.create_engine("cloudflare_d1://acct:token@db")
        try:
            assert isinstance(engine.dialect, CloudflareD1Dialect)
            for model in (SqlProject, SqlPreference, SqlUser):
                model.__table__.create(engine)
            with engine.begin() as connection:
                connection.execute(
                    sa.insert(SqlProject),
                    [{"id": pid, "name": pid, "user_id": user_id, "created_at": 0} for pid in ids],
                )

            # Use the HTTP-backed engine without running unrelated schema migrations.
            monkeypatch.setattr(
                project_store_module, "get_or_create_engine", lambda *a, **kw: engine
            )
            store = SqlAlchemyProjectStore(str(engine.url))
            with serving_features({Feature.BOUNDED_STORE_READS_P2}):
                saved = store.save_order(ids.copy(), user_id=user_id)
            assert chunks == [98, 7]
            assert saved == {"sort_mode": "manual", "ordered_project_ids": ids}
            assert store.get_order_preference(user_id=user_id) == saved
        finally:
            engine.dispose()
