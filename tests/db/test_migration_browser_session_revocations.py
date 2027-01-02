"""Tests for the browser_session_revocations migration (78e50b68412e).

Verifies the table's shape (``workspace_id`` leading the primary key, the
purge index, no foreign keys, no SQL defaults, 64-bit epoch columns) on the
configured test database, that a downgrade drops it cleanly, and that each
direction can be retried after its DDL committed without the revision stamp,
but never over a table or index of another definition.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import cast

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.runtime.migration import HeadMaintainer
from sqlalchemy.engine import Engine
from sqlalchemy.engine.interfaces import ReflectedColumn
from sqlalchemy.exc import DBAPIError, IntegrityError

from omnigent.db.db_models import SqlBrowserSessionRevocation
from omnigent.db.utils import (
    _build_alembic_config,
    _crdb_server_version,
    _get_current_db_revision,
    _prepare_crdb_schema_transaction,
    clear_engine_cache,
    get_or_create_engine,
    is_cockroachdb,
)
from tests.db.test_migration_scheduled_tasks import _migrate_on_one_connection

_MODEL = cast(sa.Table, SqlBrowserSessionRevocation.__table__)
_TABLE = "browser_session_revocations"
_EXPIRY_INDEX = "ix_browser_session_revocations_expires_at"
_REVISION = "78e50b68412e"
_PREVIOUS_HEAD = "c41f7a92d5b6"
# Past the 32-bit signed limit (2038-01-19), e.g. a login plus a long lifetime.
_BEYOND_INT32 = 2**31 + 3600


def _is_64_bit(engine: Engine, column: ReflectedColumn) -> bool:
    if not is_cockroachdb(engine.dialect.name):
        return isinstance(column["type"], sa.BigInteger)
    # The CockroachDB dialect reflects every integer width as INT.
    with engine.connect() as conn:
        data_type = conn.execute(
            sa.text(
                "SELECT data_type FROM information_schema.columns "
                "WHERE table_schema = current_schema() AND table_name = :table "
                "AND column_name = :column"
            ),
            {"table": _TABLE, "column": column["name"]},
        ).scalar_one()
    return data_type == "bigint"


@pytest.fixture
def db_engine(db_uri: str) -> Engine:
    """The migrated test database (SQLite, or the ``OMNIGENT_TEST_DB_URI`` backend)."""
    return get_or_create_engine(db_uri)


@pytest.fixture
def restored_engine(db_engine: Engine) -> Iterator[Engine]:
    """The same database, returned to head once the test has moved its revision."""
    yield db_engine
    _migrate_on_one_connection(db_engine, "head")


def test_table_shape(db_engine: Engine) -> None:
    """Columns, primary key, purge index and no foreign keys."""
    inspector = sa.inspect(db_engine)
    columns = {c["name"]: c for c in inspector.get_columns(_TABLE)}
    assert set(columns) == {"workspace_id", "sid", "user_id", "revoked_at", "expires_at"}
    assert not any(c["nullable"] for c in columns.values())
    assert inspector.get_pk_constraint(_TABLE)["constrained_columns"] == ["workspace_id", "sid"]
    indexes = {i["name"]: i["column_names"] for i in inspector.get_indexes(_TABLE)}
    assert indexes[_EXPIRY_INDEX] == [
        "workspace_id",
        "expires_at",
        "sid",
    ]
    assert inspector.get_foreign_keys(_TABLE) == []


def test_no_column_has_a_sql_default(db_engine: Engine) -> None:
    """A new table declares no SQL DEFAULT; the application supplies every value."""
    columns = sa.inspect(db_engine).get_columns(_TABLE)

    assert {c["name"]: c.get("default") for c in columns} == dict.fromkeys(
        ("workspace_id", "sid", "user_id", "revoked_at", "expires_at")
    )
    with db_engine.connect() as conn, pytest.raises(DBAPIError):
        conn.execute(
            sa.text(
                f"INSERT INTO {_TABLE} (sid, user_id, revoked_at, expires_at) "
                "VALUES ('sid-a', 'alice', 1, 2)"
            )
        )


def test_epoch_columns_hold_times_past_2038(db_engine: Engine) -> None:
    """``revoked_at`` and ``expires_at`` are 64-bit and round-trip a post-2038 time."""
    columns = {c["name"]: c for c in sa.inspect(db_engine).get_columns(_TABLE)}
    for name in ("revoked_at", "expires_at"):
        assert _is_64_bit(db_engine, columns[name]), name

    with db_engine.begin() as conn:
        conn.execute(
            sa.text(
                f"INSERT INTO {_TABLE} (workspace_id, sid, user_id, revoked_at, expires_at) "
                "VALUES (0, 'sid-a', 'alice', :now, :later)"
            ),
            {"now": 1_790_000_000, "later": _BEYOND_INT32},
        )
        stored = conn.execute(sa.text(f"SELECT expires_at FROM {_TABLE}")).scalar_one()

    assert stored == _BEYOND_INT32


def test_sqlite_checks_match_the_model_and_bound_every_column(tmp_path: Path) -> None:
    """SQLite enforces no lengths or types, so the migrated table's own CHECKs must."""
    migrated = get_or_create_engine(f"sqlite:///{tmp_path / 'migrated.db'}")
    from_model = sa.create_engine(f"sqlite:///{tmp_path / 'model.db'}")
    row = {"workspace_id": 0, "sid": "s", "user_id": "alice", "revoked_at": 1, "expires_at": 2}
    insert = sa.text(
        f"INSERT INTO {_TABLE} (workspace_id, sid, user_id, revoked_at, expires_at) "
        "VALUES (:workspace_id, :sid, :user_id, :revoked_at, :expires_at)"
    )
    try:
        _MODEL.create(from_model)
        migrated_checks, model_checks = (
            {check["name"]: check["sqltext"] for check in inspector.get_check_constraints(_TABLE)}
            for inspector in (sa.inspect(migrated), sa.inspect(from_model))
        )
        assert len(migrated_checks) == len(row)
        assert migrated_checks == model_checks
        for column, value in {
            "workspace_id": "not a number",
            "sid": "s" * 257,
            "user_id": "u" * 513,
            "revoked_at": "not a number",
            "expires_at": "not a number",
        }.items():
            with pytest.raises(IntegrityError, match="CHECK"), migrated.begin() as conn:
                conn.execute(insert, {**row, column: value})
        # The longest values the columns declare still fit, at four bytes a character.
        with migrated.begin() as conn:
            conn.execute(insert, {**row, "sid": "😀" * 64, "user_id": "😀" * 128})
    finally:
        from_model.dispose()
        migrated.dispose()
        clear_engine_cache()


def test_downgrade_drops_table(tmp_path: Path) -> None:
    """Downgrading one step removes the table; re-upgrade restores it."""
    uri = f"sqlite:///{tmp_path / 'downgrade.db'}"
    engine = get_or_create_engine(uri)
    try:
        assert _TABLE in sa.inspect(engine).get_table_names()
        config = _build_alembic_config(uri)
        with engine.begin() as conn:
            config.attributes["connection"] = conn
            command.downgrade(config, _PREVIOUS_HEAD)
        assert _TABLE not in sa.inspect(engine).get_table_names()
        with engine.begin() as conn:
            config.attributes["connection"] = conn
            command.upgrade(config, _REVISION)
        assert _TABLE in sa.inspect(engine).get_table_names()
    finally:
        engine.dispose()
        clear_engine_cache()


@contextmanager
def _schema_change(engine: Engine) -> Iterator[sa.Connection]:
    """A transaction for one schema change, at the isolation CockroachDB requires."""
    with engine.connect() as conn:
        if is_cockroachdb(engine.dialect.name):
            _prepare_crdb_schema_transaction(conn, _crdb_server_version(engine))
        yield conn
        conn.commit()


def _lose_stamp(engine: Engine, revision: str) -> None:
    """Leave the schema as it is and set the revision, as when the stamp was not saved."""
    with engine.begin() as conn:
        conn.execute(sa.text("UPDATE alembic_version SET version_num = :rev"), {"rev": revision})


def _recorded_sids(engine: Engine) -> list[str]:
    with engine.connect() as conn:
        return list(conn.execute(sa.text(f"SELECT sid FROM {_TABLE}")).scalars())


@pytest.mark.parametrize("committed", ["table", "table-and-index"])
def test_upgrade_resumes_after_unstamped_ddl(restored_engine: Engine, committed: str) -> None:
    """A rerun keeps the table and its rows, and builds the index if that is missing."""
    engine = restored_engine
    with engine.begin() as conn:
        conn.execute(
            sa.text(
                f"INSERT INTO {_TABLE} (workspace_id, sid, user_id, revoked_at, expires_at) "
                "VALUES (0, 'sid-a', 'alice', 1, 2)"
            )
        )
    if committed == "table":
        (expiry_index,) = _MODEL.indexes
        with _schema_change(engine) as conn:
            expiry_index.drop(conn)
        assert not sa.inspect(engine).has_index(_TABLE, _EXPIRY_INDEX)
    _lose_stamp(engine, _PREVIOUS_HEAD)

    _migrate_on_one_connection(engine, _REVISION)

    assert _get_current_db_revision(engine) == _REVISION
    assert sa.inspect(engine).has_index(_TABLE, _EXPIRY_INDEX)
    assert _recorded_sids(engine) == ["sid-a"]


def test_both_directions_retry_after_a_failed_or_lost_stamp(
    restored_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whether or not the DDL outlived the failed run, running it again finishes it."""
    engine = restored_engine

    def fail_stamp(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("version stamp interrupted")

    for start, target, downgrade in (
        (_REVISION, _PREVIOUS_HEAD, True),
        (_PREVIOUS_HEAD, _REVISION, False),
    ):
        with monkeypatch.context() as patch:
            patch.setattr(HeadMaintainer, "update_to_step", fail_stamp)
            with pytest.raises(RuntimeError, match="version stamp interrupted"):
                _migrate_on_one_connection(engine, target, downgrade=downgrade)
        assert _get_current_db_revision(engine) == start
        _migrate_on_one_connection(engine, target, downgrade=downgrade)
        _lose_stamp(engine, start)
        _migrate_on_one_connection(engine, target, downgrade=downgrade)
        assert _get_current_db_revision(engine) == target
        assert sa.inspect(engine).has_table(_TABLE) is not downgrade


def _columns(**changed: str | None) -> str:
    """The table's column list in SQL, with some columns redefined or left out."""
    columns: dict[str, str | None] = {
        "workspace_id": "BIGINT NOT NULL",
        "sid": "VARCHAR(64) NOT NULL",
        "user_id": "VARCHAR(128) NOT NULL",
        "revoked_at": "BIGINT NOT NULL",
        "expires_at": "BIGINT NOT NULL",
        **changed,
    }
    return ", ".join(f"{name} {kind}" for name, kind in columns.items() if kind is not None)


_KEY = ", PRIMARY KEY (workspace_id, sid)"


@pytest.mark.parametrize(
    ("body", "error"),
    [
        pytest.param(_columns(user_id=None, revoked_at=None) + _KEY, _TABLE, id="missing-columns"),
        pytest.param(_columns(region="VARCHAR(8) NOT NULL") + _KEY, "'region'", id="extra-column"),
        pytest.param(_columns(sid="VARCHAR(8) NOT NULL") + _KEY, "VARCHAR(8)", id="short-sid"),
        pytest.param(_columns(expires_at="SMALLINT NOT NULL") + _KEY, "SMALLINT", id="narrow"),
        pytest.param(_columns(expires_at="BIGINT") + _KEY, "'NULL'", id="nullable"),
        pytest.param(
            _columns(expires_at="BIGINT DEFAULT 0 NOT NULL") + _KEY, "expires_at", id="default"
        ),
        pytest.param(_columns() + ", PRIMARY KEY (sid)", "primary key", id="wrong-key"),
    ],
)
def test_upgrade_refuses_a_table_of_another_definition(
    restored_engine: Engine, body: str, error: str
) -> None:
    """A same-named table that could not hold logouts is reported, not stamped or changed."""
    engine = restored_engine
    _migrate_on_one_connection(engine, _PREVIOUS_HEAD, downgrade=True)
    with _schema_change(engine) as conn:
        conn.execute(sa.text(f"CREATE TABLE {_TABLE} ({body})"))
    try:
        before = [str(column) for column in sa.inspect(engine).get_columns(_TABLE)]
        with pytest.raises(RuntimeError, match=f"^Existing {_TABLE} ") as raised:
            _migrate_on_one_connection(engine, _REVISION)
        assert error in str(raised.value).partition("; expected ")[0]
        assert _get_current_db_revision(engine) == _PREVIOUS_HEAD
        assert [str(column) for column in sa.inspect(engine).get_columns(_TABLE)] == before
        assert not sa.inspect(engine).has_index(_TABLE, _EXPIRY_INDEX)
    finally:
        with _schema_change(engine) as conn:
            conn.execute(sa.text(f"DROP TABLE {_TABLE}"))


def test_upgrade_accepts_a_matching_table_only_with_its_sqlite_checks(
    restored_engine: Engine,
) -> None:
    """The right columns are enough, except on SQLite, where only the CHECKs bound them."""
    engine = restored_engine
    _migrate_on_one_connection(engine, _PREVIOUS_HEAD, downgrade=True)
    with _schema_change(engine) as conn:
        conn.execute(sa.text(f"CREATE TABLE {_TABLE} ({_columns()}{_KEY})"))
    if engine.dialect.name == "sqlite":
        with pytest.raises(RuntimeError, match=f"^Existing {_TABLE} checks is"):
            _migrate_on_one_connection(engine, _REVISION)
        assert _get_current_db_revision(engine) == _PREVIOUS_HEAD
        with _schema_change(engine) as conn:
            conn.execute(sa.text(f"DROP TABLE {_TABLE}"))
    else:
        _migrate_on_one_connection(engine, _REVISION)
        assert sa.inspect(engine).has_index(_TABLE, _EXPIRY_INDEX)


@pytest.mark.parametrize(
    "index",
    [
        pytest.param("INDEX {} ON {} (sid)", id="other-columns"),
        pytest.param("INDEX {} ON {} (expires_at, workspace_id, sid)", id="other-order"),
        pytest.param("UNIQUE INDEX {} ON {} (workspace_id, expires_at, sid)", id="unique"),
    ],
)
def test_upgrade_refuses_an_index_of_another_definition(
    restored_engine: Engine, index: str
) -> None:
    """An expiry index the purge was not designed for is reported, not stamped."""
    engine = restored_engine
    _migrate_on_one_connection(engine, _PREVIOUS_HEAD, downgrade=True)
    with _schema_change(engine) as conn:
        # The table as the model creates it, with only the index below.
        conn.execute(sa.schema.CreateTable(_MODEL))
    with _schema_change(engine) as conn:
        conn.execute(sa.text(f"CREATE {index.format(_EXPIRY_INDEX, _TABLE)}"))
    try:
        with pytest.raises(RuntimeError, match=f"^Existing {_EXPIRY_INDEX} is"):
            _migrate_on_one_connection(engine, _REVISION)
        assert _get_current_db_revision(engine) == _PREVIOUS_HEAD
    finally:
        # The fixture's upgrade creates both again.
        with _schema_change(engine) as conn:
            conn.execute(sa.text(f"DROP TABLE {_TABLE}"))
