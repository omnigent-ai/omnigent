"""Migration ``d8dd558fda70`` admits the comment level (5) in session_permissions."""

from __future__ import annotations

from importlib import import_module

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.migration import MigrationContext
from alembic.operations import Operations

from omnigent.db.cockroachdb import _crdb_server_version, _prepare_crdb_schema_transaction
from omnigent.db.utils import _build_alembic_config, get_or_create_engine

_TABLE = "session_permissions"
_CHECK = "ck_session_permissions_level"
_TEMP_TABLE = f"_alembic_tmp_{_TABLE}"
_PREVIOUS = "c41f7a92d5b6"
_REVISION = "d8dd558fda70"
_MIGRATION = "omnigent.db.migrations.versions.d8dd558fda70_session_permissions_comment_level"
_CONVERSATION = bytes([7]) * 16
_OTHER_CONVERSATION = bytes([8]) * 16
# A MySQL CHECK violation is an OperationalError (3819); other backends raise IntegrityError.
_CHECK_VIOLATION = (sa.exc.IntegrityError, sa.exc.OperationalError)


def _migrate(engine: sa.Engine, revision: str, *, downgrade: bool = False) -> None:
    config = _build_alembic_config(engine.url.render_as_string(hide_password=False))
    with engine.connect() as connection:
        if engine.dialect.name == "cockroachdb":
            _prepare_crdb_schema_transaction(connection, _crdb_server_version(engine))
        config.attributes["connection"] = connection
        (command.downgrade if downgrade else command.upgrade)(config, revision)
        connection.commit()


def _insert(
    engine: sa.Engine, rows: list[tuple[int, str, int]], conversation: bytes = _CONVERSATION
) -> None:
    table = sa.Table(_TABLE, sa.MetaData(), autoload_with=engine)
    with engine.begin() as connection:
        connection.execute(
            table.insert(),
            [
                {
                    "workspace_id": workspace_id,
                    "user_id": user_id,
                    "conversation_id": conversation,
                    "level": level,
                }
                for workspace_id, user_id, level in rows
            ],
        )


def _levels(engine: sa.Engine) -> dict[tuple[int, str, bytes], int]:
    with engine.connect() as connection:
        rows = connection.execute(
            sa.text(f"SELECT workspace_id, user_id, conversation_id, level FROM {_TABLE}")
        )
        return {
            (row.workspace_id, row.user_id, bytes(row.conversation_id)): row.level for row in rows
        }


def test_comment_level_round_trips_through_migration(db_uri: str) -> None:
    engine = get_or_create_engine(db_uri)
    batch_size = import_module(_MIGRATION)._BATCH_SIZE
    # Enough comment grants to cross batch boundaries, spread over two workspaces,
    # interleaved with grants the downgrade must leave alone.
    seeded = [(0, "owner@example.com", 4), (17, "reader@example.com", 1)]
    seeded += [(i % 2 * 17, f"c{i:05d}@example.com", 5) for i in range(2 * batch_size + 3)]
    seeded += [(0, f"e{i:05d}@example.com", 2) for i in range(5)]
    # One user holds a comment grant and an edit grant on two conversations of the
    # same workspace: the downgrade demotes only the comment row.
    comment_on_conversation = [(0, "dual@example.com", 5)]
    edit_on_other_conversation = [(0, "dual@example.com", 2)]
    mysql_plans: list[str] = []
    postgres_plans: dict[str, str] = {}

    def explain(conn, cursor, statement, parameters, context, executemany):
        dialect = engine.dialect.name
        is_continuation = statement.startswith(f"SELECT {_TABLE}.workspace_id") and (
            "WHERE" in statement
        )
        if dialect == "mysql" and is_continuation and not mysql_plans:
            mysql_plans.append(
                conn.exec_driver_sql("EXPLAIN ANALYZE " + statement, parameters).scalar_one()
            )
        elif dialect == "postgresql" and (
            is_continuation or statement.startswith(f"UPDATE {_TABLE} SET level")
        ):
            # Plan only (no ANALYZE: the UPDATE must not run twice). With sequential
            # scans priced out, a predicate the index can't seek shows up as a Filter.
            kind = "update" if executemany else "select"
            params = parameters[0] if executemany else parameters
            conn.exec_driver_sql("SET enable_seqscan = off")
            try:
                rows = conn.exec_driver_sql("EXPLAIN " + statement, params).all()
            finally:
                conn.exec_driver_sql("RESET enable_seqscan")
            # Keep the deepest batch: its cursor has the most earlier rows behind it.
            postgres_plans[kind] = "\n".join(row[0] for row in rows)

    try:
        _insert(engine, seeded)
        _insert(engine, comment_on_conversation)
        _insert(engine, edit_on_other_conversation, conversation=_OTHER_CONVERSATION)
        if engine.dialect.name == "mysql":
            # A later revision's index drop reloads InnoDB's persisted statistics,
            # which still count the just-seeded table as empty; plan against the
            # row count a live table's statistics carry.
            with engine.begin() as connection:
                connection.exec_driver_sql(f"ANALYZE TABLE {_TABLE}")

        sa.event.listen(engine, "before_cursor_execute", explain)
        try:
            _migrate(engine, _PREVIOUS, downgrade=True)
        finally:
            sa.event.remove(engine, "before_cursor_execute", explain)
        if engine.dialect.name == "mysql":
            # Continuation batches must be primary-key range reads, not full scans.
            assert mysql_plans
            assert f"index range scan on {_TABLE} using primary" in mysql_plans[0].lower()
        if engine.dialect.name == "postgresql":
            # The cursor is an index condition, so rows scanned per batch stay
            # bounded however deep the cursor is; each demotion is a key lookup.
            select_plan, update_plan = postgres_plans["select"], postgres_plans["update"]
            assert "Index Cond" in select_plan and "Filter" not in select_plan, select_plan
            assert "Index Cond" in update_plan and "Seq Scan" not in update_plan, update_plan
        expected = {
            (workspace_id, user_id, _CONVERSATION): 1 if level == 5 else level
            for workspace_id, user_id, level in seeded
        }
        expected[(0, "dual@example.com", _CONVERSATION)] = 1
        expected[(0, "dual@example.com", _OTHER_CONVERSATION)] = 2
        # Downgrade keeps each commenter's access as read rather than deleting it.
        assert _levels(engine) == expected
        with pytest.raises(_CHECK_VIOLATION):
            _insert(engine, [(0, "rejected@example.com", 5)])

        _migrate(engine, _REVISION)
        _insert(engine, [(0, "second-commenter@example.com", 5)])
        assert _levels(engine)[(0, "second-commenter@example.com", _CONVERSATION)] == 5
        with pytest.raises(_CHECK_VIOLATION):
            _insert(engine, [(0, "unknown@example.com", 6)])
    finally:
        _migrate(engine, "head")


def test_upgrade_resumes_after_the_constraint_was_dropped(db_uri: str) -> None:
    """A nontransactional backend can stop between the drop and the re-add."""
    engine = get_or_create_engine(db_uri)
    if engine.dialect.name == "sqlite":
        pytest.skip(
            "SQLite replaces the table with a temporary copy; the interruption tests cover it"
        )
    try:
        _migrate(engine, _PREVIOUS, downgrade=True)
        with engine.connect() as connection:
            # Prepare like _migrate: CockroachDB 23.2 needs a SERIALIZABLE schema
            # transaction, and preparation may commit, so not inside begin().
            if engine.dialect.name == "cockroachdb":
                _prepare_crdb_schema_transaction(connection, _crdb_server_version(engine))
            connection.execute(sa.text(f"ALTER TABLE {_TABLE} DROP CONSTRAINT {_CHECK}"))
            connection.commit()

        _migrate(engine, _REVISION)

        checks = {c["name"] for c in sa.inspect(engine).get_check_constraints(_TABLE)}
        assert _CHECK in checks
        # The widened constraint, not a re-created old one: 5 is admitted, 6 isn't.
        _insert(engine, [(0, "commenter@example.com", 5)])
        with pytest.raises(_CHECK_VIOLATION):
            _insert(engine, [(0, "unknown@example.com", 6)])
    finally:
        _migrate(engine, "head")


@pytest.mark.parametrize("direction", ["upgrade", "downgrade"])
def test_offline_migration_is_refused(direction: str) -> None:
    context = MigrationContext.configure(dialect_name="postgresql", opts={"as_sql": True})
    with Operations.context(context):
        with pytest.raises(RuntimeError, match="requires an online migration"):
            getattr(import_module(_MIGRATION), direction)()


def test_interrupted_downgrade_resumes_without_touching_other_grants(db_uri: str) -> None:
    engine = get_or_create_engine(db_uri)
    batch_size = import_module(_MIGRATION)._BATCH_SIZE
    seeded = [(0, f"c{i:05d}@example.com", 5) for i in range(2 * batch_size + 3)]
    seeded += [(0, "owner@example.com", 4), (17, "editor@example.com", 2)]
    updates = 0

    def fail_second_batch(conn, cursor, statement, parameters, context, executemany):
        nonlocal updates
        if statement.startswith(f"UPDATE {_TABLE} SET level"):
            updates += 1
            if updates == 2:
                raise RuntimeError("interrupted second batch")

    try:
        _insert(engine, seeded)
        sa.event.listen(engine, "before_cursor_execute", fail_second_batch)
        try:
            with pytest.raises(RuntimeError, match="interrupted second batch"):
                _migrate(engine, _PREVIOUS, downgrade=True)
        finally:
            sa.event.remove(engine, "before_cursor_execute", fail_second_batch)
        partial = _levels(engine)
        assert partial[(0, "owner@example.com", _CONVERSATION)] == 4
        assert partial[(17, "editor@example.com", _CONVERSATION)] == 2
        # The first batch committed before the interruption; the rest is untouched.
        commenters = [level for (_, user, _), level in partial.items() if user.startswith("c")]
        assert commenters.count(1) == batch_size
        assert commenters.count(5) == len(commenters) - batch_size == batch_size + 3

        _migrate(engine, _PREVIOUS, downgrade=True)

        expected = {
            (ws, user, _CONVERSATION): 1 if level == 5 else level for ws, user, level in seeded
        }
        assert _levels(engine) == expected
        with pytest.raises(_CHECK_VIOLATION):
            _insert(engine, [(0, "rejected@example.com", 5)])
    finally:
        _migrate(engine, "head")


def _revision(engine: sa.Engine) -> str:
    with engine.connect() as connection:
        return connection.execute(sa.text("SELECT version_num FROM alembic_version")).scalar_one()


def test_upgrade_retries_after_interruption_before_rename(db_uri: str) -> None:
    engine = get_or_create_engine(db_uri)
    if engine.dialect.name != "sqlite":
        pytest.skip("Only SQLite rebuilds the table through a temporary copy")
    seeded = [
        (0, "owner@example.com", 4),
        (17, "reader@example.com", 1),
        (0, "editor@example.com", 2),
    ]
    try:
        _migrate(engine, _PREVIOUS, downgrade=True)
        _insert(engine, seeded)

        def interrupt_before_rename(conn, cursor, statement, parameters, context, executemany):
            if statement.startswith(f"ALTER TABLE {_TEMP_TABLE} RENAME"):
                raise RuntimeError("interrupted before rename")

        sa.event.listen(engine, "before_cursor_execute", interrupt_before_rename)
        try:
            with pytest.raises(RuntimeError, match="interrupted before rename"):
                _migrate(engine, _REVISION)
        finally:
            sa.event.remove(engine, "before_cursor_execute", interrupt_before_rename)
        # The rollback must discard the temporary copy, or the retry collides with it.
        assert _TEMP_TABLE not in sa.inspect(engine).get_table_names()
        assert _revision(engine) == _PREVIOUS

        _migrate(engine, _REVISION)

        assert _revision(engine) == _REVISION
        assert _levels(engine) == {(ws, user, _CONVERSATION): level for ws, user, level in seeded}
        _insert(engine, [(0, "commenter@example.com", 5)])
        with pytest.raises(_CHECK_VIOLATION):
            _insert(engine, [(0, "unknown@example.com", 6)])
    finally:
        _migrate(engine, "head")


def test_downgrade_retries_after_interruption_before_rename(db_uri: str) -> None:
    engine = get_or_create_engine(db_uri)
    if engine.dialect.name != "sqlite":
        pytest.skip("Only SQLite rebuilds the table through a temporary copy")
    seeded = [
        (0, "owner@example.com", 4),
        (0, "commenter@example.com", 5),
        (17, "editor@example.com", 2),
    ]
    try:
        _insert(engine, seeded)

        def interrupt_before_rename(conn, cursor, statement, parameters, context, executemany):
            if statement.startswith(f"ALTER TABLE {_TEMP_TABLE} RENAME"):
                raise RuntimeError("interrupted before rename")

        sa.event.listen(engine, "before_cursor_execute", interrupt_before_rename)
        try:
            with pytest.raises(RuntimeError, match="interrupted before rename"):
                _migrate(engine, _PREVIOUS, downgrade=True)
        finally:
            sa.event.remove(engine, "before_cursor_execute", interrupt_before_rename)
        # The rollback must discard the temporary copy, or the retry collides with it.
        assert _TEMP_TABLE not in sa.inspect(engine).get_table_names()
        assert _revision(engine) == _REVISION

        _migrate(engine, _PREVIOUS, downgrade=True)

        assert _revision(engine) == _PREVIOUS
        expected = {
            (ws, user, _CONVERSATION): 1 if level == 5 else level for ws, user, level in seeded
        }
        assert _levels(engine) == expected
        with pytest.raises(_CHECK_VIOLATION):
            _insert(engine, [(0, "rejected@example.com", 5)])
    finally:
        _migrate(engine, "head")
