"""Tests for scheduled-task schemas and the dispatch-field migration.

Verifies the migrations create the task tables and the ``scheduled_task_shares``
table with the expected shape, that none carries a database-level foreign key
(schema Rule R032 — the ``agent_id`` / ``conversation_id`` / ``scheduled_task_id``
relationships are application-owned), that ``scheduled_tasks.rrule`` is NOT NULL
and the ``scheduled_task_runs.status`` CHECK is enforced, and that a downgrade
drops the task tables cleanly. Dispatch coverage includes occurrence deduplication,
legacy writers, history preservation, and guarded rollback.
"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager
from importlib import import_module
from io import StringIO
from pathlib import Path
from unittest.mock import Mock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from alembic.util.exc import CommandError
from packaging.version import Version
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DBAPIError, IntegrityError

from omnigent.db.cockroachdb import _crdb_server_version, _prepare_crdb_schema_transaction
from omnigent.db.db_models import (
    ConversationBase,
    OmnigentBase,
    SqlScheduledTask,
    SqlScheduledTaskRun,
    SqlScheduledTaskShare,
)
from omnigent.db.utils import (
    _build_alembic_config,
    _get_current_db_revision,
    _is_serialization_failure,
    clear_engine_cache,
    get_or_create_engine,
)

_PREVIOUS_HEAD = "9d820f91deef"
_DISPATCH_PREVIOUS = "nf12ab34cd56"
_DISPATCH_REVISION = "c8e4f2a6b901"
_COMPLETED_STATE_REVISION = "9e82957bd115"
_SESSION_MODE_PREVIOUS = "b2e4f6a8c013"
_SESSION_MODE_REVISION = "d0a1f879a01d"
_MCP_SERVICES_PREVIOUS = "1ad1db53f99d"
_MCP_SERVICES_REVISION = "f2c6a9d1b3e8"
_COMMENT_ANCHOR_REVISION = "f9b3e6c2a401"
_MCP_SERVICES_MERGE_REVISION = "a7d4c2e9f610"
_KIND_PREVIOUS = "b4e2d7a91c35"
_KIND_REVISION = "27d16059fab9"
_SHARES_PREVIOUS = "a7d4c2e9f610"
_SHARES_REVISION = "a8be64286ffc"
_SMART_ROUTING_PREVIOUS = "d3bda6dbade3"
_SMART_ROUTING_REVISION = "5ab01aaca219"
_TIMER_KIND_REVISION = "bf30d7cbda61"
_RUN_SETTINGS_PREVIOUS = "3fd40a1aedd8"
_RUN_SETTINGS_REVISION = "130b0e8d0e13"
_TIMER_KIND_MIGRATION = "omnigent.db.migrations.versions.bf30d7cbda61_allow_scheduled_task_timers"
_WORKFLOW_ID_REVISION = "47d3e8fc3e25"
_NOTIFICATIONS_REVISION = "8e1a06fad781"
_OWNER_TEAM_PREVIOUS = "oe1a2b3c4d5f"
_OWNER_TEAM_REVISION = "0bd57760efae"
_POLICIES_PREVIOUS = "b06f7f99c355"
_POLICIES_REVISION = "c41f7a92d5b6"
_SCHEMA_PATHS = [
    "migration",
    "metadata",
    pytest.param(
        "configured",
        marks=pytest.mark.skipif(
            not os.environ.get("OMNIGENT_TEST_DB_URI"), reason="needs a configured database"
        ),
    ),
]


@pytest.fixture
def db_engine(tmp_path: Path, request: pytest.FixtureRequest) -> Iterator[Engine]:
    """Create a migrated database or just the task tables from ORM metadata."""
    if getattr(request, "param", "migration") == "configured":
        yield get_or_create_engine(request.getfixturevalue("db_uri"))
        return
    db_path = tmp_path / "test.db"
    uri = f"sqlite:///{db_path}"
    if getattr(request, "param", "migration") == "metadata":
        engine = sa.create_engine(uri)
        SqlScheduledTask.__table__.create(engine)
        SqlScheduledTaskRun.__table__.create(engine)
        SqlScheduledTaskShare.__table__.create(engine)
    else:
        engine = get_or_create_engine(uri)
    try:
        yield engine
    finally:
        engine.dispose()
        clear_engine_cache()


def test_migration_creates_both_tables(db_engine: Engine) -> None:
    """Both ``scheduled_tasks`` and ``scheduled_task_runs`` exist after migrating to head."""
    tables = set(sa.inspect(db_engine).get_table_names())
    assert "scheduled_tasks" in tables
    assert "scheduled_task_runs" in tables


@pytest.mark.parametrize("db_engine", _SCHEMA_PATHS, indirect=True)
def test_scheduled_tasks_columns(db_engine: Engine) -> None:
    """``scheduled_tasks`` has the full expected column set."""
    columns = {c["name"]: c for c in sa.inspect(db_engine).get_columns("scheduled_tasks")}
    for name in ("last_run_at", "created_at", "updated_at", "next_run_at"):
        # The CockroachDB dialect reflects INT8 as SQLAlchemy Integer.
        timestamp_type = sa.Integer if db_engine.dialect.name == "cockroachdb" else sa.BigInteger
        assert isinstance(columns[name]["type"], timestamp_type)
        assert columns[name]["nullable"] is (name != "created_at")
    assert columns["session_mode"]["nullable"] is False
    assert columns["session_id"]["nullable"] is True
    assert columns["source_session_id"]["nullable"] is True
    assert columns["workflow_id"]["nullable"] is True
    assert columns["mcp_services"]["nullable"] is True
    assert columns["policies"]["nullable"] is True
    assert columns["kind"]["nullable"] is False
    assert columns["smart_routing"]["nullable"] is True
    assert columns["owner_team"]["nullable"] is True
    assert columns["notifications"]["nullable"] is False
    for name in ("max_retries", "overlap_mode"):
        assert columns[name]["nullable"] is False
    cols = set(columns)
    assert cols == {
        "workspace_id",
        "id",
        "name",
        "prompt",
        "rrule",
        "user_id",
        "agent_id",
        "account_generation",
        "model_override",
        "reasoning_effort",
        "permission_mode",
        "mcp_services",
        "max_cost_usd",
        "policies",
        "workspace",
        "base_branch",
        "execution_target",
        "host_id",
        "timezone",
        "state",
        "last_run_at",
        "last_run_conversation_id",
        "created_at",
        "updated_at",
        "next_run_at",
        "project_id",
        "delegation_ref",
        "session_mode",
        "session_id",
        "source_session_id",
        "workflow_id",
        "kind",
        "smart_routing",
        "notifications",
        "max_retries",
        "overlap_mode",
        "owner_team",
        "webhook_id",
    }


@pytest.mark.parametrize("db_engine", _SCHEMA_PATHS, indirect=True)
def test_scheduled_task_runs_columns(db_engine: Engine) -> None:
    """``scheduled_task_runs`` has the full expected column set."""
    columns = {c["name"]: c for c in sa.inspect(db_engine).get_columns("scheduled_task_runs")}
    for name in ("scheduled_at", "fired_at", "finished_at", "lease_expires_at"):
        # The CockroachDB dialect reflects INT8 as SQLAlchemy Integer.
        timestamp_type = sa.Integer if db_engine.dialect.name == "cockroachdb" else sa.BigInteger
        assert isinstance(columns[name]["type"], timestamp_type)
        assert columns[name]["nullable"] is (name != "scheduled_at")
    for name in ("trigger_kind", "prompt_dispatch"):
        assert columns[name]["nullable"] is True
    cols = set(columns)
    assert cols == {
        "workspace_id",
        "id",
        "scheduled_task_id",
        "conversation_id",
        "status",
        "scheduled_at",
        "fired_at",
        "finished_at",
        "error",
        "error_code",
        "trigger_key",
        "host_id",
        "lease_expires_at",
        "trigger_kind",
        "prompt_dispatch",
        "event_payload",
    }


def test_workspace_id_leads_primary_keys(db_engine: Engine) -> None:
    """``workspace_id`` is the leading PK member on both tables."""
    insp = sa.inspect(db_engine)
    assert insp.get_pk_constraint("scheduled_tasks")["constrained_columns"] == [
        "workspace_id",
        "id",
    ]
    assert insp.get_pk_constraint("scheduled_task_runs")["constrained_columns"] == [
        "workspace_id",
        "id",
    ]


def test_no_foreign_keys(db_engine: Engine) -> None:
    """None of the scheduled-task tables carries a DB-level FK (schema Rule R032).

    ``agent_id`` / ``last_run_conversation_id`` / ``scheduled_task_id`` /
    ``conversation_id`` are plain columns; referential cleanup is
    application-owned. A FK here would violate the repo-wide standard set by
    ``p1a2b3c4d5e6_remove_all_fks``.
    """
    insp = sa.inspect(db_engine)
    assert insp.get_foreign_keys("scheduled_tasks") == []
    assert insp.get_foreign_keys("scheduled_task_runs") == []
    assert insp.get_foreign_keys("scheduled_task_shares") == []


@pytest.mark.parametrize("db_engine", _SCHEMA_PATHS, indirect=True)
def test_scheduled_task_shares_columns(db_engine: Engine) -> None:
    """``scheduled_task_shares`` has the expected columns, all NOT NULL with no DB default."""
    columns = {c["name"]: c for c in sa.inspect(db_engine).get_columns("scheduled_task_shares")}
    assert set(columns) == {"workspace_id", "scheduled_task_id", "user_id", "level"}
    assert all(column["nullable"] is False for column in columns.values())
    assert all(column["default"] is None for column in columns.values())
    assert columns["user_id"]["type"].length == 128
    if db_engine.dialect.name == "cockroachdb":
        # CockroachDB reflects INT2 as INTEGER and drops the width, so read the stored type.
        with db_engine.connect() as conn:
            stored_type = conn.execute(
                sa.text(
                    "SELECT data_type FROM information_schema.columns "
                    "WHERE table_schema = current_schema() "
                    "AND table_name = 'scheduled_task_shares' AND column_name = 'level'"
                )
            ).scalar_one()
        assert stored_type == "smallint"
    else:
        assert str(columns["level"]["type"]).upper().startswith(("SMALLINT", "INT2"))


@pytest.mark.parametrize("db_engine", _SCHEMA_PATHS, indirect=True)
def test_scheduled_task_shares_primary_key(db_engine: Engine) -> None:
    """The PK is (workspace_id, scheduled_task_id, user_id): one row per grantee per task."""
    pk = sa.inspect(db_engine).get_pk_constraint("scheduled_task_shares")
    assert pk["constrained_columns"] == ["workspace_id", "scheduled_task_id", "user_id"]


@pytest.mark.parametrize("db_engine", _SCHEMA_PATHS, indirect=True)
def test_scheduled_task_shares_rejects_duplicate_grantee(db_engine: Engine) -> None:
    """A second share for the same (workspace, task, user) is rejected; another user is ok."""
    shares = sa.Table("scheduled_task_shares", sa.MetaData(), autoload_with=db_engine)

    def share(user_id: str, level: int) -> sa.Insert:
        return shares.insert().values(
            workspace_id=1, scheduled_task_id=b"a" * 16, user_id=user_id, level=level
        )

    with db_engine.begin() as conn:
        conn.execute(share("alice@example.com", 1))
    with pytest.raises(IntegrityError), db_engine.begin() as conn:
        conn.execute(share("alice@example.com", 2))
    with db_engine.begin() as conn:
        conn.execute(share("bob@example.com", 2))


@pytest.mark.parametrize("db_engine", _SCHEMA_PATHS, indirect=True)
def test_scheduled_task_shares_bounds_grantee_bytes(db_engine: Engine) -> None:
    """Enforces each dialect's grantee size bound.

    SQLite and D1 ignore VARCHAR(128) and cap stored bytes at 512 instead, so
    128 characters of four-byte text (exactly 512 bytes) must still be accepted.
    """
    shares = sa.Table("scheduled_task_shares", sa.MetaData(), autoload_with=db_engine)

    def share(user_id: str) -> sa.Insert:
        return shares.insert().values(
            workspace_id=1, scheduled_task_id=b"a" * 16, user_id=user_id, level=1
        )

    with pytest.raises(DBAPIError), db_engine.begin() as conn:
        conn.execute(share("a" * 513))
    # 129 characters and 513 bytes: over the width everywhere, and over the byte cap on SQLite.
    with pytest.raises(DBAPIError), db_engine.begin() as conn:
        conn.execute(share("😀" * 128 + "a"))
    with db_engine.begin() as conn:
        conn.execute(share("😀" * 128))


@pytest.mark.parametrize("db_engine", _SCHEMA_PATHS, indirect=True)
def test_owner_team_bounds_stored_bytes(db_engine: Engine) -> None:
    """Enforces each dialect's ``owner_team`` size bound, as for a share's grantee."""
    tasks = sa.Table("scheduled_tasks", sa.MetaData(), autoload_with=db_engine)

    def task(owner_team: str) -> sa.Insert:
        return tasks.insert().values(
            id=b"w" * 16,
            name="team task",
            prompt=b"p",
            rrule="FREQ=DAILY;BYHOUR=9",
            agent_id=b"g" * 16,
            timezone="UTC",
            created_at=1,
            owner_team=owner_team,
        )

    for oversized in ("a" * 16_384, "😀" * 128 + "a"):
        with pytest.raises(DBAPIError), db_engine.begin() as conn:
            conn.execute(task(oversized))
    with db_engine.begin() as conn:
        conn.execute(task("😀" * 128))


@pytest.mark.parametrize("column", ["workspace_id", "level"])
@pytest.mark.parametrize("db_engine", _SCHEMA_PATHS, indirect=True)
def test_scheduled_task_shares_rejects_non_integer_codes(db_engine: Engine, column: str) -> None:
    """A non-integer value in an integer column is rejected, even where SQLite would store it."""
    shares = sa.Table("scheduled_task_shares", sa.MetaData(), autoload_with=db_engine)
    row = {"workspace_id": 1, "scheduled_task_id": b"a" * 16, "user_id": "alice", "level": 1}
    row[column] = "not-a-number"
    with pytest.raises(DBAPIError), db_engine.begin() as conn:
        conn.execute(shares.insert().values(**row))


@pytest.mark.parametrize("db_engine", _SCHEMA_PATHS, indirect=True)
def test_expected_indexes(db_engine: Engine) -> None:
    """The scheduled-task tables expose the indexes that back the read paths."""
    insp = sa.inspect(db_engine)
    scheduled_tasks_idx = {i["name"] for i in insp.get_indexes("scheduled_tasks")}
    assert "ix_scheduled_tasks_user_scope" in scheduled_tasks_idx
    scheduled_tasks_idx_cols = {
        i["name"]: list(i["column_names"]) for i in insp.get_indexes("scheduled_tasks")
    }
    assert scheduled_tasks_idx_cols["ix_scheduled_tasks_user_scope"] == [
        "workspace_id",
        "user_id",
        "created_at",
        "id",
    ]
    assert scheduled_tasks_idx_cols["ix_scheduled_tasks_kind_scope"] == [
        "kind",
        "workspace_id",
        "user_id",
        "created_at",
        "id",
    ]
    assert scheduled_tasks_idx_cols["ix_scheduled_tasks_due"] == [
        "state",
        "next_run_at",
        "workspace_id",
        "id",
    ]
    assert "ix_scheduled_tasks_agent_id" not in scheduled_tasks_idx
    # The separate created_at + user_id listing indexes were folded into the
    # single user-scope index above: with the user_id filter pushed into SQL the
    # per-user list is a covered seek, and the boot scan reads whole rows
    # regardless (see migration f4664ca64ea8).
    assert "ix_scheduled_tasks_created_at" not in scheduled_tasks_idx
    assert "ix_scheduled_tasks_user_id" not in scheduled_tasks_idx
    # ix_scheduled_tasks_state was dropped earlier (see migration e5c8b1f4a2d7).
    assert "ix_scheduled_tasks_state" not in scheduled_tasks_idx
    runs_idx = {i["name"] for i in insp.get_indexes("scheduled_task_runs")}
    assert "ix_scheduled_task_runs_scheduled_task_id" in runs_idx
    runs_idx_cols = {
        i["name"]: list(i["column_names"]) for i in insp.get_indexes("scheduled_task_runs")
    }
    assert runs_idx_cols["ix_scheduled_task_runs_scheduled_task_id"] == [
        "workspace_id",
        "scheduled_task_id",
        "scheduled_at",
        "id",
    ]
    assert runs_idx_cols["ix_scheduled_task_runs_expired_claims"] == [
        "status",
        "lease_expires_at",
        "workspace_id",
        "id",
    ]
    # Backs the per-user "shared with me" lookup; non-unique, so it keeps the PK's columns.
    shares_idx = {i["name"]: i for i in insp.get_indexes("scheduled_task_shares")}
    assert shares_idx["ix_scheduled_task_shares_user_id"]["column_names"] == [
        "workspace_id",
        "user_id",
        "scheduled_task_id",
    ]
    assert not shares_idx["ix_scheduled_task_shares_user_id"]["unique"]
    assert runs_idx_cols["ix_scheduled_task_runs_conversation_id"] == [
        "workspace_id",
        "conversation_id",
    ]
    assert runs_idx_cols["ix_scheduled_task_runs_conversation_status"] == [
        "workspace_id",
        "conversation_id",
        "status",
        "id",
    ]
    assert runs_idx_cols["ix_scheduled_task_runs_task_status"] == [
        "workspace_id",
        "scheduled_task_id",
        "status",
        "trigger_kind",
        "scheduled_at",
        "id",
    ]
    unique_keys = {
        key["name"]: key["column_names"]
        for key in insp.get_unique_constraints("scheduled_task_runs")
    }
    assert unique_keys["uq_scheduled_task_runs_occurrence"] == [
        "workspace_id",
        "scheduled_task_id",
        "trigger_key",
    ]


@pytest.mark.parametrize("db_engine", ["migration", "metadata"], indirect=True)
def test_state_default_on_omitted_insert(db_engine: Engine) -> None:
    """A raw insert omitting ``state`` / ``workspace_id`` / ``execution_target``
    / ``session_mode`` / ``kind`` and the retry and overlap settings picks up
    their defaults.

    Only the integer server_defaults are exercised here — all are omitted from
    the insert and must fall back to their defaults, on both the migrated and
    the model-built schema.
    """
    with db_engine.begin() as conn:
        conn.execute(
            sa.text(
                "INSERT INTO scheduled_tasks "
                "(id, name, prompt, rrule, user_id, agent_id, "
                " timezone, created_at) "
                "VALUES (X'00000000000000000000000000000de1', 'n', 'p', "
                "'FREQ=DAILY;BYHOUR=9;BYMINUTE=0', 'u', 'ag_1', 'UTC', 1)"
            )
        )
        state, workspace_id, execution_target, session_mode, session_id, kind = conn.execute(
            sa.text(
                "SELECT state, workspace_id, execution_target, session_mode, session_id, kind "
                "FROM scheduled_tasks WHERE id = X'00000000000000000000000000000de1'"
            )
        ).one()
        run_settings = conn.execute(
            sa.text(
                "SELECT max_retries, overlap_mode "
                "FROM scheduled_tasks WHERE id = X'00000000000000000000000000000de1'"
            )
        ).one()
    assert state == 1  # 1 = 'active'
    assert workspace_id == 0
    assert execution_target == 1  # 1 = 'connected_host'
    assert session_mode == 1  # 1 = 'new'
    assert session_id is None
    assert kind == 1  # 1 = 'automation'
    assert tuple(run_settings) == (0, 1)  # no retries, 1 = 'allow'


def test_execution_target_check_rejects_bad_code(db_engine: Engine) -> None:
    """The ``scheduled_tasks.execution_target`` CHECK rejects codes outside the set.

    execution_target is a stable int code (see enum_codecs
    SCHEDULED_TASK_EXECUTION_TARGET, codes 1-2); a code outside that range must
    fail the CHECK.
    """
    with pytest.raises(IntegrityError):
        with db_engine.begin() as conn:
            conn.execute(
                sa.text(
                    "INSERT INTO scheduled_tasks "
                    "(id, name, prompt, rrule, user_id, agent_id, "
                    " timezone, execution_target, created_at) "
                    "VALUES (X'00000000000000000000000000e6bad0', 'n', 'p', "
                    "'FREQ=DAILY;BYHOUR=9;BYMINUTE=0', 'u', 'ag', 'UTC', 99, 1)"
                )
            )


@pytest.mark.parametrize("db_engine", _SCHEMA_PATHS, indirect=True)
def test_session_mode_check_rejects_bad_code(db_engine: Engine) -> None:
    """Migrated and model-built ``session_mode`` CHECKs both reject codes outside 1-2."""
    tasks = sa.Table("scheduled_tasks", sa.MetaData(), autoload_with=db_engine)
    # MySQL reports CHECK violations as OperationalError (3819).
    with pytest.raises((IntegrityError, sa.exc.OperationalError)), db_engine.begin() as conn:
        conn.execute(
            tasks.insert().values(
                id=b"v" * 16,
                name="bad mode",
                prompt=b"p",
                rrule="FREQ=DAILY;BYHOUR=9",
                agent_id=b"g" * 16,
                timezone="UTC",
                session_mode=3,
                created_at=1,
            )
        )


@pytest.mark.parametrize("db_engine", _SCHEMA_PATHS, indirect=True)
def test_kind_check_rejects_bad_code(db_engine: Engine) -> None:
    """Migrated and model-built ``kind`` CHECKs both accept a timer (3) and reject 4."""
    tasks = sa.Table("scheduled_tasks", sa.MetaData(), autoload_with=db_engine)
    values = {
        "name": "kind",
        "prompt": b"p",
        "rrule": "FREQ=DAILY;BYHOUR=9",
        "agent_id": b"g" * 16,
        "timezone": "UTC",
        "created_at": 1,
    }
    with db_engine.begin() as conn:
        conn.execute(tasks.insert().values(id=b"t" * 16, kind=3, **values))
    # MySQL reports CHECK violations as OperationalError (3819).
    with pytest.raises((IntegrityError, sa.exc.OperationalError)), db_engine.begin() as conn:
        conn.execute(tasks.insert().values(id=b"k" * 16, kind=4, **values))


@pytest.mark.parametrize("db_engine", _SCHEMA_PATHS, indirect=True)
def test_smart_routing_check_rejects_bad_code(db_engine: Engine) -> None:
    """Migrated and model-built ``smart_routing`` CHECKs both reject codes outside 1-2."""
    tasks = sa.Table("scheduled_tasks", sa.MetaData(), autoload_with=db_engine)
    # MySQL reports CHECK violations as OperationalError (3819).
    with pytest.raises((IntegrityError, sa.exc.OperationalError)), db_engine.begin() as conn:
        conn.execute(
            tasks.insert().values(
                id=b"r" * 16,
                name="bad smart routing",
                prompt=b"p",
                rrule="FREQ=DAILY;BYHOUR=9",
                agent_id=b"g" * 16,
                timezone="UTC",
                smart_routing=3,
                created_at=1,
            )
        )


@pytest.mark.parametrize("db_engine", _SCHEMA_PATHS, indirect=True)
def test_overlap_mode_check_rejects_bad_code(db_engine: Engine) -> None:
    """Migrated and model-built ``overlap_mode`` CHECKs both reject codes outside 1-3."""
    tasks = sa.Table("scheduled_tasks", sa.MetaData(), autoload_with=db_engine)
    # MySQL reports CHECK violations as OperationalError (3819).
    with pytest.raises((IntegrityError, sa.exc.OperationalError)), db_engine.begin() as conn:
        conn.execute(
            tasks.insert().values(
                id=b"o" * 16,
                name="bad overlap mode",
                prompt=b"p",
                rrule="FREQ=DAILY;BYHOUR=9",
                agent_id=b"g" * 16,
                timezone="UTC",
                overlap_mode=4,
                created_at=1,
            )
        )


@pytest.mark.parametrize("db_engine", _SCHEMA_PATHS, indirect=True)
def test_max_retries_rejects_non_integers(db_engine: Engine) -> None:
    """A non-integer ``max_retries`` is rejected, even where SQLite would store it."""
    tasks = sa.Table("scheduled_tasks", sa.MetaData(), autoload_with=db_engine)
    row = {
        "id": b"n" * 16,
        "name": "bad retry count",
        "prompt": b"p",
        "rrule": "FREQ=DAILY;BYHOUR=9",
        "agent_id": b"g" * 16,
        "timezone": "UTC",
        "created_at": 1,
        "max_retries": "not-a-number",
    }
    with pytest.raises(DBAPIError), db_engine.begin() as conn:
        conn.execute(tasks.insert().values(**row))


@pytest.mark.parametrize(
    ("column", "codes", "bad_code"),
    [("trigger_kind", (1, 2, 3), 4), ("prompt_dispatch", (1, 2), 3)],
)
@pytest.mark.parametrize("db_engine", _SCHEMA_PATHS, indirect=True)
def test_run_code_columns_accept_only_their_codes(
    db_engine: Engine, column: str, codes: tuple[int, ...], bad_code: int
) -> None:
    """A run stores no code, or one of the column's codes; any other value is rejected."""
    runs = sa.Table("scheduled_task_runs", sa.MetaData(), autoload_with=db_engine)
    row = {"scheduled_task_id": b"a" * 16, "status": 1, "scheduled_at": 1}
    with db_engine.begin() as conn:
        conn.execute(runs.insert().values(id=b"0" * 16, **row))
        for code in codes:
            conn.execute(runs.insert().values(id=bytes([code]) * 16, **row, **{column: code}))
        stored = conn.execute(sa.select(runs.c[column]).order_by(runs.c.id)).scalars().all()
        assert stored == [*codes, None]
    for value in (bad_code, "not-a-number"):
        # MySQL reports CHECK violations as OperationalError (3819).
        with pytest.raises(DBAPIError), db_engine.begin() as conn:
            conn.execute(runs.insert().values(id=b"b" * 16, **row, **{column: value}))


@pytest.mark.parametrize("db_engine", _SCHEMA_PATHS, indirect=True)
def test_session_mode_accepts_a_continued_session(db_engine: Engine) -> None:
    """Migrated and model-built schemas both store a continued session."""
    tasks = sa.Table("scheduled_tasks", sa.MetaData(), autoload_with=db_engine)
    with db_engine.begin() as conn:
        conn.execute(
            tasks.insert().values(
                id=b"s" * 16,
                name="continued",
                prompt=b"p",
                rrule="FREQ=DAILY;BYHOUR=9",
                agent_id=b"g" * 16,
                timezone="UTC",
                session_mode=2,
                session_id=b"c" * 16,
                created_at=1,
            )
        )
        row = conn.execute(sa.select(tasks.c.session_mode, tasks.c.session_id)).one()
    assert (row.session_mode, row.session_id) == (2, b"c" * 16)


def test_rrule_accepts_recurring_row(db_engine: Engine) -> None:
    """A row with ``rrule`` set inserts cleanly (the recurring trigger)."""
    with db_engine.begin() as conn:
        conn.execute(
            sa.text(
                "INSERT INTO scheduled_tasks "
                "(id, name, prompt, rrule, user_id, agent_id, "
                " timezone, created_at) "
                "VALUES (X'0000000000000000000000000000c40e', 'n', 'p', "
                "'FREQ=DAILY;BYHOUR=9;BYMINUTE=0', 'u', 'ag', 'UTC', 1)"
            )
        )


def test_rrule_is_not_null(db_engine: Engine) -> None:
    """A row omitting ``rrule`` fails the NOT NULL constraint."""
    with pytest.raises(IntegrityError):
        with db_engine.begin() as conn:
            conn.execute(
                sa.text(
                    "INSERT INTO scheduled_tasks "
                    "(id, name, prompt, user_id, agent_id, timezone, "
                    " created_at) "
                    "VALUES (X'000000000000000000000000000000e0', 'n', 'p', "
                    "'u', 'ag', 'UTC', 1)"
                )
            )


def test_state_stored_as_smallint(db_engine: Engine) -> None:
    """The ``scheduled_tasks.state`` column is an integer type, not a VARCHAR."""
    cols = {c["name"]: c for c in sa.inspect(db_engine).get_columns("scheduled_tasks")}
    assert "INT" in str(cols["state"]["type"]).upper()


def test_state_check_rejects_bad_code(db_engine: Engine) -> None:
    """The ``scheduled_tasks.state`` CHECK rejects codes outside the closed set.

    State is stored as a stable int code (see enum_codecs SCHEDULED_TASK_STATE,
    codes 1-4); a code outside that range must fail the CHECK.
    """
    with pytest.raises(IntegrityError):
        with db_engine.begin() as conn:
            conn.execute(
                sa.text(
                    "INSERT INTO scheduled_tasks "
                    "(id, name, prompt, rrule, user_id, agent_id, "
                    " timezone, state, created_at) "
                    "VALUES (X'00000000000000000000000000badc0d', 'n', 'p', "
                    "'FREQ=DAILY;BYHOUR=9;BYMINUTE=0', 'u', 'ag', 'UTC', 99, 1)"
                )
            )


@pytest.mark.parametrize("db_engine", _SCHEMA_PATHS, indirect=True)
def test_state_check_accepts_completed(db_engine: Engine) -> None:
    """Migrated and model-built schemas both accept the completed state."""
    tasks = sa.Table("scheduled_tasks", sa.MetaData(), autoload_with=db_engine)
    with db_engine.begin() as conn:
        conn.execute(
            tasks.insert().values(
                id=b"d" * 16,
                name="ended",
                prompt=b"p",
                rrule="FREQ=DAILY;COUNT=2",
                agent_id=b"g" * 16,
                timezone="UTC",
                state=4,
                created_at=1,
            )
        )
        assert conn.execute(sa.select(tasks.c.state)).scalar_one() == 4


def test_scheduled_task_runs_status_check_rejects_bad_code(db_engine: Engine) -> None:
    """The ``scheduled_task_runs.status`` CHECK rejects codes outside the closed set.

    Status is stored as a stable int code (see enum_codecs
    SCHEDULED_TASK_RUN_STATUS, codes 1-5, plus reserved starting=6); other codes fail
    the CHECK.
    """
    with pytest.raises(IntegrityError):
        with db_engine.begin() as conn:
            conn.execute(
                sa.text(
                    "INSERT INTO scheduled_task_runs "
                    "(id, scheduled_task_id, status, scheduled_at) "
                    "VALUES (X'00000000000000000000000000005bad', "
                    "X'00000000000000000000000000000001', 99, 1)"
                )
            )


@pytest.mark.parametrize("status_code", [5, 6])
@pytest.mark.parametrize("db_engine", _SCHEMA_PATHS, indirect=True)
def test_scheduled_task_runs_status_check_accepts_valid_code(
    db_engine: Engine, status_code: int
) -> None:
    """A valid status code inserts cleanly."""
    runs = sa.Table("scheduled_task_runs", sa.MetaData(), autoload_with=db_engine)
    with db_engine.begin() as conn:
        conn.execute(
            runs.insert().values(
                id=b"1" * 16, scheduled_task_id=b"a" * 16, status=status_code, scheduled_at=1
            )
        )
        assert conn.execute(sa.select(runs.c.status)).scalar_one() == status_code


def test_scheduled_task_runs_status_stored_as_smallint(db_engine: Engine) -> None:
    """The ``status`` column is an integer type, not a VARCHAR."""
    cols = {c["name"]: c for c in sa.inspect(db_engine).get_columns("scheduled_task_runs")}
    assert "INT" in str(cols["status"]["type"]).upper()


@pytest.mark.parametrize(
    ("workspace_id", "task_id", "trigger_key", "scheduled_at", "duplicate"),
    [
        (1, b"a" * 16, "event:source:AbC", 100, True),
        (2, b"a" * 16, "event:source:AbC", 100, False),
        (1, b"b" * 16, "event:source:AbC", 100, False),
        (1, b"a" * 16, "manual:request-1", 100, False),
        (1, b"a" * 16, "event:source:abc", 100, False),
        (1, b"a" * 16, "event:source:AbC", 200, True),
        (1, b"a" * 16, "event:source:AbC ", 100, False),
    ],
)
@pytest.mark.parametrize("db_engine", _SCHEMA_PATHS, indirect=True)
def test_occurrence_uniqueness_is_scoped_to_workspace_and_task(
    db_engine: Engine,
    workspace_id: int,
    task_id: bytes,
    trigger_key: str,
    scheduled_at: int,
    duplicate: bool,
) -> None:
    runs = sa.Table("scheduled_task_runs", sa.MetaData(), autoload_with=db_engine)
    with db_engine.begin() as conn:
        conn.execute(
            runs.insert().values(
                workspace_id=1,
                id=b"1" * 16,
                scheduled_task_id=b"a" * 16,
                status=6,
                scheduled_at=100,
                trigger_key="event:source:AbC",
            )
        )
    second = runs.insert().values(
        workspace_id=workspace_id,
        id=b"2" * 16,
        scheduled_task_id=task_id,
        status=6,
        scheduled_at=scheduled_at,
        trigger_key=trigger_key,
    )
    # MySQL's PAD SPACE collation requires callers to exclude trailing whitespace.
    duplicate |= db_engine.dialect.name == "mysql" and trigger_key.endswith(" ")
    if duplicate:
        with pytest.raises(IntegrityError), db_engine.begin() as conn:
            conn.execute(second)
    else:
        with db_engine.begin() as conn:
            conn.execute(second)


class _RollbackDatabase:
    """A scratch database that this module's rollback tests take turns using.

    The rollback tests never rewind the shared, head-migrated worker database.
    Building a separate database at an old revision is slow, though: CockroachDB
    can only create one at ``head`` and then migrate it down one revision at a
    time. So the module builds one scratch database when a test first needs it
    and lends it to each test in turn. Before each test, it is migrated from the
    revision where the previous test left it to the revision this test starts
    from, which is usually only a few revisions away, and every table is emptied.
    A test that fails may leave a schema that no migration can repair, so its
    database is dropped and the next test builds a new one.

    Only rows are cleared between tests. Autoincrement counters and schema
    changes made by hand carry over to the next test that borrows the database.
    Tests must not rely on fresh counters or leave hand-made schema changes behind.
    """

    def __init__(self, directory: Path) -> None:
        self._sqlite_path = directory / "dispatch.db"
        root_uri = os.environ.get("OMNIGENT_TEST_DB_URI")
        self._admin: Engine | None = None
        if root_uri:
            self._admin = sa.create_engine(root_uri, isolation_level="AUTOCOMMIT")
        self._database: str | None = None
        self._uri = ""
        self._engine: Engine | None = None

    def lend(self, revision: str) -> Engine:
        """Return the database at ``revision`` with no rows in any table."""
        try:
            if self._engine is None:
                self.drop()
                self._engine = self._build(revision)
            else:
                try:
                    with self._engine.begin() as conn:
                        preparer = conn.dialect.identifier_preparer
                        for table in sa.inspect(conn).get_table_names():
                            if table != "alembic_version":
                                conn.execute(sa.text(f"DELETE FROM {preparer.quote(table)}"))
                    self._migrate_to(revision)
                except Exception:
                    logging.getLogger(__name__).warning(
                        "Could not reuse the rollback database at revision %s; rebuilding it",
                        revision,
                        exc_info=True,
                    )
                    self.drop()
                    self._engine = self._build(revision)
        except BaseException:
            self.drop()
            raise
        return self._engine

    def take_back(self, *, reusable: bool) -> None:
        """Close the test's connections, and drop the database unless it can be lent again."""
        if not reusable:
            self.drop()
        elif self._engine is not None:
            self._engine.dispose()

    def drop(self) -> None:
        if self._engine is not None:
            self._engine.dispose()
            self._engine = None
        clear_engine_cache()
        if self._admin is None:
            self._sqlite_path.unlink(missing_ok=True)
        elif self._database is not None:
            quoted = self._admin.dialect.identifier_preparer.quote(self._database)
            cascade = " CASCADE" if self._admin.dialect.name == "cockroachdb" else ""
            with self._admin.connect() as conn:
                conn.execute(sa.text(f"DROP DATABASE {quoted}{cascade}"))
            self._database = None

    def close(self) -> None:
        try:
            self.drop()
        finally:
            if self._admin is not None:
                self._admin.dispose()

    def _build(self, revision: str) -> Engine:
        if self._admin is None:
            self._uri = f"sqlite:///{self._sqlite_path}"
        else:
            name = f"dispatch_{uuid4().hex}"
            quoted = self._admin.dialect.identifier_preparer.quote(name)
            with self._admin.connect() as conn:
                conn.execute(sa.text(f"CREATE DATABASE {quoted}"))
            self._database = name
            self._uri = self._admin.url.set(database=name).render_as_string(hide_password=False)
        engine = sa.create_engine(self._uri)
        config = _build_alembic_config(self._uri)
        if engine.dialect.name != "cockroachdb":
            command.upgrade(config, revision)
            return engine
        if _crdb_server_version(engine) >= Version("24.1"):
            # Create indexes with their new tables instead of separate schema-change jobs.
            with engine.connect().execution_options(isolation_level="SERIALIZABLE") as conn:
                conn.execute(sa.text("SET autocommit_before_ddl = false"))
                conn.commit()
                with conn.begin():
                    OmnigentBase.metadata.create_all(bind=conn)
                    ConversationBase.metadata.create_all(bind=conn)
            command.stamp(config, "head")
        engine.dispose()
        engine = get_or_create_engine(self._uri).execution_options(isolation_level="SERIALIZABLE")
        command.downgrade(config, revision)
        return engine

    def _migrate_to(self, revision: str) -> None:
        """Downgrade when ``revision`` is below every current head, otherwise upgrade."""
        assert self._engine is not None
        config = _build_alembic_config(self._uri)
        script = ScriptDirectory.from_config(config)
        with self._engine.connect() as conn:
            heads = MigrationContext.configure(conn).get_current_heads()
        below_every_head = all(
            revision in {ancestor.revision for ancestor in script.iterate_revisions(head, "base")}
            for head in heads
        )
        (command.downgrade if below_every_head else command.upgrade)(config, revision)


def _retry_serialization_failure[OperationResult](
    operation: Callable[[], OperationResult],
) -> OperationResult:
    try:
        return operation()
    except DBAPIError as exc:
        if not _is_serialization_failure(exc):
            raise
        logging.getLogger(__name__).warning(
            "Retrying operation after a serialization failure", exc_info=True
        )
    return operation()


def test_rollback_database_close_disposes_admin_when_drop_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("OMNIGENT_TEST_DB_URI", raising=False)
    database = _RollbackDatabase(tmp_path)
    admin = Mock(spec=Engine)
    database._admin = admin
    error = RuntimeError("Database could not be dropped")
    drop = Mock(side_effect=error)
    monkeypatch.setattr(database, "drop", drop)

    with pytest.raises(RuntimeError) as caught:
        database.close()

    assert caught.value is error
    drop.assert_called_once_with()
    admin.dispose.assert_called_once_with()


@pytest.mark.parametrize("reuse", [False, True])
def test_rollback_database_does_not_retry_failed_fresh_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reuse: bool
) -> None:
    monkeypatch.delenv("OMNIGENT_TEST_DB_URI", raising=False)
    database = _RollbackDatabase(tmp_path)
    try:
        if reuse:
            engine = database.lend(_COMPLETED_STATE_REVISION)
            with engine.begin() as conn:
                conn.execute(sa.text("DELETE FROM alembic_version"))
            database.take_back(reusable=True)
        error = RuntimeError("Fresh database could not be built")
        build = Mock(side_effect=error)
        monkeypatch.setattr(database, "_build", build)

        with pytest.raises(RuntimeError) as caught:
            database.lend(_DISPATCH_REVISION)

        assert caught.value is error
        build.assert_called_once_with(_DISPATCH_REVISION)
        assert database._engine is None
        assert not database._sqlite_path.exists()
    finally:
        database.close()


@pytest.mark.parametrize(
    ("error_code", "failures", "expected_attempts"),
    [
        ("40001", 1, 2),
        ("40001", 2, 2),
        ("23505", 1, 1),
    ],
)
def test_rollback_setup_retries_only_one_serialization_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    error_code: str,
    failures: int,
    expected_attempts: int,
) -> None:
    monkeypatch.delenv("OMNIGENT_TEST_DB_URI", raising=False)
    database = _RollbackDatabase(tmp_path)
    revision = ScriptDirectory.from_config(_build_alembic_config("sqlite://")).get_bases()[0]
    attempts = 0

    class DatabaseFailure(Exception):
        sqlstate = error_code

    def fail_commit(_connection: sa.Connection) -> None:
        nonlocal attempts
        attempts += 1
        if attempts <= failures:
            raise DBAPIError("COMMIT", {}, DatabaseFailure(), False)

    def operation() -> Engine:
        return database.lend(revision)

    sa.event.listen(Engine, "commit", fail_commit)
    try:
        if failures < expected_attempts:
            engine = _retry_serialization_failure(operation)
            with engine.connect() as connection:
                assert MigrationContext.configure(connection).get_current_heads() == (revision,)
        else:
            with pytest.raises(DBAPIError) as caught:
                _retry_serialization_failure(operation)
            assert caught.value.orig.sqlstate == error_code
            assert database._engine is None
            assert not database._sqlite_path.exists()
        assert attempts == expected_attempts
    finally:
        sa.event.remove(Engine, "commit", fail_commit)
        database.close()


def test_rollback_database_rebuilds_after_unreachable_transition(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.delenv("OMNIGENT_TEST_DB_URI", raising=False)
    database = _RollbackDatabase(tmp_path)
    logger = logging.getLogger(__name__)
    # Alembic replaces the root handlers, so capture this logger directly.
    logger.addHandler(caplog.handler)
    try:
        engine = database.lend(_COMPLETED_STATE_REVISION)
        with engine.begin() as conn:
            conn.execute(sa.text("DELETE FROM alembic_version"))
        database.take_back(reusable=True)

        rebuilt = database.lend(_DISPATCH_REVISION)

        warning = next(record for record in caplog.records if record.name == __name__)
        assert warning.levelno == logging.WARNING
        assert _DISPATCH_REVISION in warning.getMessage()
        assert warning.exc_info is not None
        assert isinstance(warning.exc_info[1], CommandError)
        assert "not a valid downgrade target" in str(warning.exc_info[1])
        assert warning.exc_info[2] is not None
        assert rebuilt is not engine
        tasks = sa.Table("scheduled_tasks", sa.MetaData(), autoload_with=rebuilt)
        with rebuilt.begin() as conn:
            assert MigrationContext.configure(conn).get_current_heads() == (_DISPATCH_REVISION,)
            conn.execute(
                tasks.insert().values(
                    id=b"a" * 16,
                    name="fresh",
                    prompt=b"p",
                    rrule="FREQ=DAILY",
                    agent_id=b"g" * 16,
                    timezone="UTC",
                    state=1,
                    created_at=1,
                )
            )
            assert conn.execute(sa.select(sa.func.count()).select_from(tasks)).scalar_one() == 1
    finally:
        logger.removeHandler(caplog.handler)
        database.close()


def test_rollback_database_clears_completed_tasks_before_downgrade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("OMNIGENT_TEST_DB_URI", raising=False)
    database = _RollbackDatabase(tmp_path)
    try:
        engine = database.lend(_COMPLETED_STATE_REVISION)
        tasks = sa.Table("scheduled_tasks", sa.MetaData(), autoload_with=engine)
        with engine.begin() as conn:
            conn.execute(
                tasks.insert().values(
                    id=b"a" * 16,
                    name="ended",
                    prompt=b"p",
                    rrule="FREQ=DAILY;COUNT=2",
                    agent_id=b"g" * 16,
                    timezone="UTC",
                    state=4,
                    created_at=1,
                )
            )
        database.take_back(reusable=True)

        assert database.lend(_DISPATCH_REVISION) is engine
        with engine.connect() as conn:
            assert MigrationContext.configure(conn).get_current_heads() == (_DISPATCH_REVISION,)
            for table_name in sa.inspect(conn).get_table_names():
                if table_name != "alembic_version":
                    table = sa.Table(table_name, sa.MetaData(), autoload_with=conn)
                    assert (
                        conn.execute(sa.select(sa.func.count()).select_from(table)).scalar_one()
                        == 0
                    )
    finally:
        database.close()


@pytest.fixture(scope="module")
def _rollback_database(
    tmp_path_factory: pytest.TempPathFactory, crdb_schema_lock: AbstractContextManager[object]
) -> Iterator[_RollbackDatabase]:
    database = _RollbackDatabase(tmp_path_factory.mktemp("rollback"))
    try:
        yield database
    finally:
        # The module's last test may not hold the schema lock, so take it to drop the database.
        with crdb_schema_lock:
            database.close()


@pytest.fixture
def dispatch_migration_engine(
    _rollback_database: _RollbackDatabase,
    did_test_pass: Callable[[], bool],
    request: pytest.FixtureRequest,
) -> Iterator[Engine]:
    """Lend the module's scratch database at the test's starting revision, with no rows.

    The starting revision defaults to the dispatch revision; tests choose another
    one with indirect parametrization.
    """
    # lend() discards a failed scratch database, including any internally committed DDL.
    engine = _retry_serialization_failure(
        lambda: _rollback_database.lend(getattr(request, "param", _DISPATCH_REVISION)),
    )
    try:
        yield engine
    finally:
        _rollback_database.take_back(reusable=did_test_pass())


def test_dispatch_migration_preserves_history_and_round_trips(
    dispatch_migration_engine: Engine,
) -> None:
    engine = dispatch_migration_engine
    config = _build_alembic_config(engine.url.render_as_string(hide_password=False))

    def downgrade() -> None:
        with engine.begin() as conn:
            config.attributes["connection"] = conn
            command.downgrade(config, _DISPATCH_PREVIOUS)

    def upgrade() -> None:
        with engine.begin() as conn:
            config.attributes["connection"] = conn
            command.upgrade(config, _DISPATCH_REVISION)

    _retry_serialization_failure(downgrade)
    if engine.dialect.name == "cockroachdb":
        with engine.begin() as conn:
            # Existing databases may have been created with default_int_size=4.
            for table_name, fields in (
                ("scheduled_tasks", ("created_at", "last_run_at", "updated_at")),
                ("scheduled_task_runs", ("scheduled_at", "fired_at", "finished_at")),
            ):
                # Recreate empty tables because CRDB cannot narrow indexed columns.
                ddl = conn.execute(sa.text(f"SHOW CREATE TABLE {table_name}")).one()[1]
                for field in fields:
                    assert f"{field} INT8" in ddl
                    ddl = ddl.replace(f"{field} INT8", f"{field} INT4")
                conn.execute(sa.text(f"DROP TABLE {table_name}"))
                conn.execute(sa.text(ddl))
    tasks = sa.Table("scheduled_tasks", sa.MetaData(), autoload_with=engine)
    runs = sa.Table("scheduled_task_runs", sa.MetaData(), autoload_with=engine)
    with engine.begin() as conn:
        conn.execute(
            tasks.insert().values(
                id=b"a" * 16,
                name="daily",
                prompt=b"p",
                rrule="FREQ=DAILY",
                agent_id=b"g" * 16,
                timezone="UTC",
                created_at=2**31 - 1,
                last_run_at=2**31 - 1,
                updated_at=2**31 - 1,
            )
        )
        conn.execute(
            runs.insert(),
            [
                {
                    "id": run_id,
                    "scheduled_task_id": b"a" * 16,
                    "status": 3,
                    "scheduled_at": 2**31 - 1,
                    "fired_at": 2**31 - 1,
                    "finished_at": 2**31 - 1,
                }
                for run_id in (b"1" * 16, b"2" * 16)
            ],
        )
    _retry_serialization_failure(upgrade)
    new_tasks = sa.Table("scheduled_tasks", sa.MetaData(), autoload_with=engine)
    new_runs = sa.Table("scheduled_task_runs", sa.MetaData(), autoload_with=engine)
    for table, columns in (
        (new_tasks, ["next_run_at", "project_id", "delegation_ref"]),
        (new_runs, ["host_id", "trigger_key", "lease_expires_at"]),
    ):
        assert all(table.c[column].nullable for column in columns)
        with engine.connect() as conn:
            rows = conn.execute(sa.select(*(table.c[column] for column in columns))).all()
            assert rows and all(tuple(row) == (None, None, None) for row in rows)
    with engine.begin() as conn:
        for table, fields in (
            (new_tasks, ("created_at", "last_run_at", "updated_at")),
            (new_runs, ("scheduled_at", "fired_at", "finished_at")),
        ):
            query = sa.select(*(table.c[field] for field in fields))
            assert all(tuple(row) == (2**31 - 1,) * 3 for row in conn.execute(query))
            conn.execute(table.update().values(**dict.fromkeys(fields, 2**31 + 100)))
            assert all(tuple(row) == (2**31 + 100,) * 3 for row in conn.execute(query))
            conn.execute(table.update().values(**dict.fromkeys(fields, 2**31 - 1)))
        # An old writer can still insert an occurrence with the same timestamp.
        conn.execute(
            runs.insert().values(
                id=b"3" * 16,
                scheduled_task_id=b"a" * 16,
                status=3,
                scheduled_at=2**31 - 1,
            )
        )
        conn.execute(
            new_tasks.update()
            .where(new_tasks.c.id == b"a" * 16)
            .values(
                next_run_at=2**31 + 100,
                project_id=b"p" * 16,
                delegation_ref="delegations/example",
            )
        )
        conn.execute(
            new_runs.update()
            .where(new_runs.c.id == b"1" * 16)
            .values(
                host_id=b"h" * 16,
                trigger_key="schedule:100",
                lease_expires_at=2**31 + 120,
            )
        )
        assert conn.execute(
            sa.select(
                new_tasks.c.next_run_at,
                new_tasks.c.project_id,
                new_tasks.c.delegation_ref,
            )
        ).one() == (2**31 + 100, b"p" * 16, "delegations/example")
        assert conn.execute(
            sa.select(
                new_runs.c.host_id,
                new_runs.c.trigger_key,
                new_runs.c.lease_expires_at,
            ).where(new_runs.c.id == b"1" * 16)
        ).one() == (b"h" * 16, "schedule:100", 2**31 + 120)
    _retry_serialization_failure(downgrade)
    assert {c["name"] for c in sa.inspect(engine).get_columns("scheduled_tasks")} == set(
        tasks.c.keys()
    )
    assert {c["name"] for c in sa.inspect(engine).get_columns("scheduled_task_runs")} == set(
        runs.c.keys()
    )
    for table_name, fields in (
        ("scheduled_tasks", ("created_at", "last_run_at", "updated_at")),
        ("scheduled_task_runs", ("scheduled_at", "fired_at", "finished_at")),
    ):
        for column in sa.inspect(engine).get_columns(table_name):
            if column["name"] in fields and engine.dialect.name != "cockroachdb":
                assert isinstance(column["type"], sa.Integer)
                assert not isinstance(column["type"], sa.BigInteger)
    with engine.begin() as conn:
        assert conn.execute(sa.select(tasks.c.created_at)).scalar_one() == 2**31 - 1
        assert conn.execute(sa.select(runs.c.scheduled_at)).scalars().all() == [2**31 - 1] * 3
        assert conn.execute(sa.select(runs.c.status)).scalars().all() == [3, 3, 3]
    _retry_serialization_failure(upgrade)


@pytest.mark.parametrize("timestamp", [-(2**31) - 1, 2**31])
def test_dispatch_downgrade_refuses_out_of_range_timestamps(
    dispatch_migration_engine: Engine, timestamp: int
) -> None:
    engine = dispatch_migration_engine
    tasks = sa.Table("scheduled_tasks", sa.MetaData(), autoload_with=engine)
    runs = sa.Table("scheduled_task_runs", sa.MetaData(), autoload_with=engine)
    with engine.begin() as conn:
        conn.execute(
            tasks.insert().values(
                id=b"a" * 16,
                name="daily",
                prompt=b"p",
                rrule="FREQ=DAILY",
                agent_id=b"g" * 16,
                timezone="UTC",
                created_at=1,
            )
        )
        conn.execute(
            runs.insert().values(
                id=b"1" * 16,
                scheduled_task_id=b"a" * 16,
                status=3,
                scheduled_at=1,
            )
        )
    config = _build_alembic_config(engine.url.render_as_string(hide_password=False))
    for table, fields in (
        (tasks, ("created_at", "last_run_at", "updated_at")),
        (runs, ("scheduled_at", "fired_at", "finished_at")),
    ):
        for field in fields:
            with engine.begin() as conn:
                conn.execute(table.update().values(**{field: timestamp}))
            with (
                pytest.raises(RuntimeError, match="timestamps outside signed 32-bit"),
                engine.begin() as conn,
            ):
                config.attributes["connection"] = conn
                command.downgrade(config, _DISPATCH_PREVIOUS)
            with engine.begin() as conn:
                assert conn.execute(sa.select(table.c[field])).scalar_one() == timestamp
                assert (
                    conn.execute(sa.text("SELECT version_num FROM alembic_version")).scalar_one()
                    == _DISPATCH_REVISION
                )
                conn.execute(table.update().values(**{field: 1}))
            assert "next_run_at" in {
                c["name"] for c in sa.inspect(engine).get_columns("scheduled_tasks")
            }
            assert "trigger_key" in {
                c["name"] for c in sa.inspect(engine).get_columns("scheduled_task_runs")
            }


@pytest.mark.parametrize("dialect", ["sqlite", "postgresql", "mysql", "cockroachdb"])
def test_dispatch_downgrade_requires_live_connection(dialect: str) -> None:
    if dialect == "cockroachdb":
        pytest.importorskip("sqlalchemy_cockroachdb")
    config = _build_alembic_config(f"{dialect}://")
    config.output_buffer = StringIO()
    with pytest.raises(RuntimeError, match="Downgrade requires a live connection"):
        command.downgrade(config, f"{_DISPATCH_REVISION}:{_DISPATCH_PREVIOUS}", sql=True)
    assert "ALTER TABLE" not in config.output_buffer.getvalue()


def test_dispatch_downgrade_refuses_starting_runs(dispatch_migration_engine: Engine) -> None:
    db_engine = dispatch_migration_engine
    runs = sa.Table("scheduled_task_runs", sa.MetaData(), autoload_with=db_engine)
    with db_engine.begin() as conn:
        conn.execute(
            runs.insert().values(
                id=b"1" * 16,
                scheduled_task_id=b"a" * 16,
                status=6,
                scheduled_at=1,
            )
        )
    config = _build_alembic_config(db_engine.url.render_as_string(hide_password=False))
    with pytest.raises(RuntimeError, match="Reconcile starting"), db_engine.begin() as conn:
        config.attributes["connection"] = conn
        command.downgrade(config, _DISPATCH_PREVIOUS)
    with db_engine.connect() as conn:
        assert conn.execute(sa.select(runs.c.status)).scalar_one() == 6
        assert (
            conn.execute(sa.text("SELECT version_num FROM alembic_version")).scalar_one()
            == _DISPATCH_REVISION
        )
    assert "trigger_key" in {
        c["name"] for c in sa.inspect(db_engine).get_columns("scheduled_task_runs")
    }


def test_downgrade_drops_both_tables(tmp_path: Path) -> None:
    """Downgrading one step removes both tables; re-upgrade restores them."""
    db_path = tmp_path / "downgrade.db"
    uri = f"sqlite:///{db_path}"
    engine = get_or_create_engine(uri)

    tables = set(sa.inspect(engine).get_table_names())
    assert {"scheduled_tasks", "scheduled_task_runs"} <= tables

    config = _build_alembic_config(uri)
    with engine.begin() as conn:
        config.attributes["connection"] = conn
        command.downgrade(config, _PREVIOUS_HEAD)

    tables = set(sa.inspect(engine).get_table_names())
    assert "scheduled_tasks" not in tables
    assert "scheduled_task_runs" not in tables

    # Re-upgrade restores both tables — proves the upgrade is replayable.
    with engine.begin() as conn:
        config.attributes["connection"] = conn
        command.upgrade(config, "z6a2b3c4d5e6")
    tables = set(sa.inspect(engine).get_table_names())
    assert {"scheduled_tasks", "scheduled_task_runs"} <= tables

    engine.dispose()
    clear_engine_cache()


def test_scheduled_task_shares_downgrade_and_reupgrade(tmp_path: Path) -> None:
    """Downgrading the shares migration drops its table; re-upgrading restores it."""
    uri = f"sqlite:///{tmp_path / 'shares.db'}"
    engine = get_or_create_engine(uri)
    assert "scheduled_task_shares" in sa.inspect(engine).get_table_names()

    config = _build_alembic_config(uri)
    with engine.begin() as conn:
        config.attributes["connection"] = conn
        command.downgrade(config, _SHARES_PREVIOUS)
    assert "scheduled_task_shares" not in sa.inspect(engine).get_table_names()

    with engine.begin() as conn:
        config.attributes["connection"] = conn
        command.upgrade(config, _SHARES_REVISION)
    assert "scheduled_task_shares" in sa.inspect(engine).get_table_names()

    engine.dispose()
    clear_engine_cache()


def test_completed_state_downgrade_requires_live_connection() -> None:
    config = _build_alembic_config("postgresql://")
    config.output_buffer = StringIO()
    with pytest.raises(RuntimeError, match="Downgrade requires a live connection"):
        command.downgrade(config, f"{_COMPLETED_STATE_REVISION}:{_DISPATCH_REVISION}", sql=True)
    assert "ALTER TABLE" not in config.output_buffer.getvalue()


def test_completed_state_migration_round_trips(dispatch_migration_engine: Engine) -> None:
    engine = dispatch_migration_engine
    config = _build_alembic_config(engine.url.render_as_string(hide_password=False))
    with engine.begin() as conn:
        config.attributes["connection"] = conn
        command.upgrade(config, _COMPLETED_STATE_REVISION)
    tasks = sa.Table("scheduled_tasks", sa.MetaData(), autoload_with=engine)
    values = {
        "name": "ended",
        "prompt": b"p",
        "rrule": "FREQ=DAILY;COUNT=2",
        "agent_id": b"g" * 16,
        "timezone": "UTC",
        "created_at": 1,
    }
    with engine.begin() as conn:
        conn.execute(tasks.insert().values(id=b"a" * 16, state=4, **values))
        conn.execute(tasks.insert().values(id=b"b" * 16, state=2, **values))
    with pytest.raises(RuntimeError, match="Reconcile completed"), engine.begin() as conn:
        config.attributes["connection"] = conn
        command.downgrade(config, _DISPATCH_REVISION)
    with engine.connect() as conn:
        assert (
            conn.execute(sa.text("SELECT version_num FROM alembic_version")).scalar_one()
            == _COMPLETED_STATE_REVISION
        )
    # After reconciling, the downgrade restores the narrower check.
    with engine.begin() as conn:
        conn.execute(tasks.update().where(tasks.c.state == 4).values(state=1, next_run_at=None))
    with engine.begin() as conn:
        config.attributes["connection"] = conn
        command.downgrade(config, _DISPATCH_REVISION)
    with engine.begin() as conn:
        assert conn.execute(sa.select(tasks.c.state).order_by(tasks.c.id)).scalars().all() == [
            1,
            2,
        ]
    # MySQL reports CHECK violations as OperationalError (3819).
    with pytest.raises((IntegrityError, sa.exc.OperationalError)), engine.begin() as conn:
        conn.execute(tasks.insert().values(id=b"c" * 16, state=4, **values))
    with engine.begin() as conn:
        config.attributes["connection"] = conn
        command.upgrade(config, _COMPLETED_STATE_REVISION)
    with engine.begin() as conn:
        conn.execute(tasks.insert().values(id=b"c" * 16, state=4, **values))


def _conversation_indexes(engine: Engine) -> dict[str, list[str]]:
    return {
        i["name"]: list(i["column_names"])
        for i in sa.inspect(engine).get_indexes("scheduled_task_runs")
        if i["name"].startswith("ix_scheduled_task_runs_conversation")
    }


@pytest.mark.parametrize("dispatch_migration_engine", [_SESSION_MODE_PREVIOUS], indirect=True)
def test_session_mode_migration_defaults_existing_tasks_and_round_trips(
    dispatch_migration_engine: Engine,
) -> None:
    engine = dispatch_migration_engine
    config = _build_alembic_config(engine.url.render_as_string(hide_password=False))
    values = {
        "name": "nightly",
        "prompt": b"p",
        "rrule": "FREQ=DAILY;BYHOUR=9",
        "agent_id": b"g" * 16,
        "timezone": "UTC",
        "created_at": 1,
    }
    before = sa.Table("scheduled_tasks", sa.MetaData(), autoload_with=engine)
    with engine.begin() as conn:
        conn.execute(before.insert().values(id=b"a" * 16, **values))
    with engine.begin() as conn:
        config.attributes["connection"] = conn
        command.upgrade(config, _SESSION_MODE_REVISION)
    tasks = sa.Table("scheduled_tasks", sa.MetaData(), autoload_with=engine)
    with engine.begin() as conn:
        # A task saved before the migration keeps a new session per run.
        assert conn.execute(sa.select(tasks.c.session_mode, tasks.c.session_id)).one() == (
            1,
            None,
        )
        conn.execute(
            tasks.insert().values(id=b"b" * 16, session_mode=2, session_id=b"c" * 16, **values)
        )
    with engine.begin() as conn:
        config.attributes["connection"] = conn
        command.downgrade(config, _SESSION_MODE_PREVIOUS)
    columns = {c["name"] for c in sa.inspect(engine).get_columns("scheduled_tasks")}
    assert not columns & {"session_mode", "session_id"}
    assert _conversation_indexes(engine) == {
        "ix_scheduled_task_runs_conversation_id": ["workspace_id", "conversation_id"]
    }
    with engine.begin() as conn:
        assert conn.execute(sa.select(sa.func.count()).select_from(before)).scalar_one() == 2
        config.attributes["connection"] = conn
        command.upgrade(config, _SESSION_MODE_REVISION)
    # Both rows come back on a new session per run, with the wider run index beside the old.
    with engine.begin() as conn:
        rows = conn.execute(
            sa.select(tasks.c.id, tasks.c.session_mode, tasks.c.session_id).order_by(tasks.c.id)
        ).all()
    assert [(row.session_mode, row.session_id) for row in rows] == [(1, None), (1, None)]
    assert _conversation_indexes(engine) == {
        "ix_scheduled_task_runs_conversation_id": ["workspace_id", "conversation_id"],
        "ix_scheduled_task_runs_conversation_status": [
            "workspace_id",
            "conversation_id",
            "status",
            "id",
        ],
    }


@pytest.mark.parametrize("dispatch_migration_engine", [_MCP_SERVICES_PREVIOUS], indirect=True)
def test_mcp_services_migration_keeps_existing_tasks_and_round_trips(
    dispatch_migration_engine: Engine,
) -> None:
    engine = dispatch_migration_engine
    config = _build_alembic_config(engine.url.render_as_string(hide_password=False))
    values = {
        "name": "nightly",
        "prompt": b"p",
        "rrule": "FREQ=DAILY;BYHOUR=9",
        "agent_id": b"g" * 16,
        "timezone": "UTC",
        "created_at": 1,
    }
    before = sa.Table("scheduled_tasks", sa.MetaData(), autoload_with=engine)
    with engine.begin() as conn:
        conn.execute(before.insert().values(id=b"a" * 16, **values))
    with engine.begin() as conn:
        config.attributes["connection"] = conn
        command.upgrade(config, _MCP_SERVICES_REVISION)
    tasks = sa.Table("scheduled_tasks", sa.MetaData(), autoload_with=engine)
    widest = '["' + "x" * 4092 + '"]'
    with engine.begin() as conn:
        # A task saved before the migration starts its runs with no MCP selection.
        assert conn.execute(sa.select(tasks.c.mcp_services)).scalar_one() is None
        conn.execute(tasks.insert().values(id=b"b" * 16, mcp_services=widest, **values))
        stored = conn.execute(
            sa.select(tasks.c.mcp_services).where(tasks.c.id == b"b" * 16)
        ).scalar_one()
    assert stored == widest
    with engine.begin() as conn:
        config.attributes["connection"] = conn
        command.downgrade(config, _MCP_SERVICES_PREVIOUS)
    columns = {c["name"] for c in sa.inspect(engine).get_columns("scheduled_tasks")}
    assert "mcp_services" not in columns
    with engine.begin() as conn:
        assert conn.execute(sa.select(sa.func.count()).select_from(before)).scalar_one() == 2
        config.attributes["connection"] = conn
        command.upgrade(config, _MCP_SERVICES_REVISION)
    with engine.begin() as conn:
        assert conn.execute(sa.select(tasks.c.mcp_services)).scalars().all() == [None, None]


@pytest.mark.parametrize("dispatch_migration_engine", [_MCP_SERVICES_PREVIOUS], indirect=True)
@pytest.mark.parametrize(
    "starting_revision",
    [_MCP_SERVICES_PREVIOUS, _MCP_SERVICES_REVISION, _COMMENT_ANCHOR_REVISION],
    ids=["before-both", "mcp-services-branch", "comment-anchor-branch"],
)
def test_merge_reconciles_mcp_services_and_comment_anchor_branches(
    dispatch_migration_engine: Engine, starting_revision: str
) -> None:
    """A database on either branch, or neither, gains both columns and one head."""
    engine = dispatch_migration_engine
    config = _build_alembic_config(engine.url.render_as_string(hide_password=False))
    command.upgrade(config, starting_revision)
    command.upgrade(config, _MCP_SERVICES_MERGE_REVISION)

    inspector = sa.inspect(engine)
    assert "mcp_services" in {c["name"] for c in inspector.get_columns("scheduled_tasks")}
    assert "anchor_metadata" in {c["name"] for c in inspector.get_columns("comments")}
    with engine.connect() as conn:
        assert conn.execute(
            sa.text("SELECT version_num FROM alembic_version")
        ).scalars().all() == [_MCP_SERVICES_MERGE_REVISION]

    command.downgrade(config, _MCP_SERVICES_REVISION)
    with engine.connect() as conn:
        assert set(conn.execute(sa.text("SELECT version_num FROM alembic_version")).scalars()) == {
            _MCP_SERVICES_REVISION,
            _COMMENT_ANCHOR_REVISION,
        }


@pytest.mark.parametrize("dispatch_migration_engine", [_KIND_PREVIOUS], indirect=True)
def test_kind_migration_makes_existing_tasks_automations_and_round_trips(
    dispatch_migration_engine: Engine,
) -> None:
    engine = dispatch_migration_engine
    config = _build_alembic_config(engine.url.render_as_string(hide_password=False))
    values = {
        "name": "nightly",
        "prompt": b"p",
        "rrule": "FREQ=DAILY;BYHOUR=9",
        "agent_id": b"g" * 16,
        "timezone": "UTC",
        "created_at": 1,
    }
    before = sa.Table("scheduled_tasks", sa.MetaData(), autoload_with=engine)
    with engine.begin() as conn:
        conn.execute(before.insert().values(id=b"a" * 16, **values))
    with engine.begin() as conn:
        config.attributes["connection"] = conn
        command.upgrade(config, _KIND_REVISION)
    tasks = sa.Table("scheduled_tasks", sa.MetaData(), autoload_with=engine)
    with engine.begin() as conn:
        # A task saved before the migration is an ordinary automation.
        assert conn.execute(sa.select(tasks.c.kind)).scalar_one() == 1
        conn.execute(tasks.insert().values(id=b"b" * 16, kind=2, **values))
        kinds = dict(conn.execute(sa.select(tasks.c.id, tasks.c.kind)).tuples().all())
    assert kinds == {b"a" * 16: 1, b"b" * 16: 2}
    with engine.begin() as conn:
        config.attributes["connection"] = conn
        command.downgrade(config, _KIND_PREVIOUS)
    columns = {c["name"] for c in sa.inspect(engine).get_columns("scheduled_tasks")}
    assert "kind" not in columns
    with engine.begin() as conn:
        assert conn.execute(sa.select(sa.func.count()).select_from(before)).scalar_one() == 2
        config.attributes["connection"] = conn
        command.upgrade(config, _KIND_REVISION)
    with engine.begin() as conn:
        assert conn.execute(sa.select(tasks.c.kind)).scalars().all() == [1, 1]


@pytest.mark.parametrize("dispatch_migration_engine", [_SMART_ROUTING_PREVIOUS], indirect=True)
def test_smart_routing_migration_leaves_existing_tasks_unset_and_round_trips(
    dispatch_migration_engine: Engine,
) -> None:
    engine = dispatch_migration_engine
    config = _build_alembic_config(engine.url.render_as_string(hide_password=False))
    values = {
        "name": "nightly",
        "prompt": b"p",
        "rrule": "FREQ=DAILY;BYHOUR=9",
        "agent_id": b"g" * 16,
        "timezone": "UTC",
        "created_at": 1,
    }
    before = sa.Table("scheduled_tasks", sa.MetaData(), autoload_with=engine)
    with engine.begin() as conn:
        conn.execute(before.insert().values(id=b"a" * 16, **values))
    with engine.begin() as conn:
        config.attributes["connection"] = conn
        command.upgrade(config, _SMART_ROUTING_REVISION)
    tasks = sa.Table("scheduled_tasks", sa.MetaData(), autoload_with=engine)
    with engine.begin() as conn:
        # A task saved before the migration has no choice yet.
        assert conn.execute(sa.select(tasks.c.smart_routing)).scalar_one() is None
        conn.execute(tasks.insert().values(id=b"b" * 16, smart_routing=1, **values))
        conn.execute(tasks.insert().values(id=b"c" * 16, smart_routing=2, **values))
        choices = dict(conn.execute(sa.select(tasks.c.id, tasks.c.smart_routing)).tuples().all())
    assert choices == {b"a" * 16: None, b"b" * 16: 1, b"c" * 16: 2}
    with engine.begin() as conn:
        config.attributes["connection"] = conn
        command.downgrade(config, _SMART_ROUTING_PREVIOUS)
    columns = {c["name"] for c in sa.inspect(engine).get_columns("scheduled_tasks")}
    assert "smart_routing" not in columns
    with engine.begin() as conn:
        assert conn.execute(sa.select(sa.func.count()).select_from(before)).scalar_one() == 3
        config.attributes["connection"] = conn
        command.upgrade(config, _SMART_ROUTING_REVISION)
    with engine.begin() as conn:
        assert conn.execute(sa.select(tasks.c.smart_routing)).scalars().all() == [None] * 3


@pytest.mark.parametrize("dispatch_migration_engine", [_RUN_SETTINGS_PREVIOUS], indirect=True)
def test_retry_and_overlap_migration_defaults_existing_tasks_and_round_trips(
    dispatch_migration_engine: Engine,
) -> None:
    engine = dispatch_migration_engine
    config = _build_alembic_config(engine.url.render_as_string(hide_password=False))
    values = {
        "name": "nightly",
        "prompt": b"p",
        "rrule": "FREQ=DAILY;BYHOUR=9",
        "agent_id": b"g" * 16,
        "timezone": "UTC",
        "created_at": 1,
    }

    def run_index_names() -> set[str]:
        return {index["name"] for index in sa.inspect(engine).get_indexes("scheduled_task_runs")}

    def run_column_names() -> set[str]:
        return {c["name"] for c in sa.inspect(engine).get_columns("scheduled_task_runs")}

    before = sa.Table("scheduled_tasks", sa.MetaData(), autoload_with=engine)
    runs_before = sa.Table("scheduled_task_runs", sa.MetaData(), autoload_with=engine)
    with engine.begin() as conn:
        conn.execute(before.insert().values(id=b"a" * 16, **values))
        # 4 = 'failed'
        conn.execute(
            runs_before.insert().values(
                id=b"r" * 16, scheduled_task_id=b"a" * 16, status=4, scheduled_at=7
            )
        )
    with engine.begin() as conn:
        config.attributes["connection"] = conn
        command.upgrade(config, _RUN_SETTINGS_REVISION)
    tasks = sa.Table("scheduled_tasks", sa.MetaData(), autoload_with=engine)
    runs = sa.Table("scheduled_task_runs", sa.MetaData(), autoload_with=engine)
    settings = (tasks.c.max_retries, tasks.c.overlap_mode)
    history = (runs.c.status, runs.c.scheduled_at, runs.c.trigger_kind, runs.c.prompt_dispatch)
    with engine.begin() as conn:
        # A task saved before the migration never retries and starts every occurrence.
        assert conn.execute(sa.select(*settings)).one() == (0, 1)
        # Its run keeps its history, with neither marker recorded.
        assert conn.execute(sa.select(*history)).all() == [(4, 7, None, None)]
        conn.execute(tasks.insert().values(id=b"b" * 16, max_retries=3, overlap_mode=3, **values))
        saved = conn.execute(sa.select(*settings).order_by(tasks.c.max_retries)).all()
        assert saved == [(0, 1), (3, 3)]
    assert "ix_scheduled_task_runs_task_status" in run_index_names()
    assert {"trigger_kind", "prompt_dispatch"} <= run_column_names()
    with engine.begin() as conn:
        config.attributes["connection"] = conn
        command.downgrade(config, _RUN_SETTINGS_PREVIOUS)
    columns = {c["name"] for c in sa.inspect(engine).get_columns("scheduled_tasks")}
    assert not columns & {"max_retries", "overlap_mode"}
    assert "ix_scheduled_task_runs_task_status" not in run_index_names()
    assert not run_column_names() & {"trigger_kind", "prompt_dispatch"}
    with engine.begin() as conn:
        assert conn.execute(sa.select(sa.func.count()).select_from(before)).scalar_one() == 2
        assert conn.execute(sa.select(sa.func.count()).select_from(runs_before)).scalar_one() == 1
        config.attributes["connection"] = conn
        command.upgrade(config, _RUN_SETTINGS_REVISION)
    # The downgrade dropped the saved settings, so both rows come back on the defaults.
    with engine.begin() as conn:
        assert conn.execute(sa.select(*settings)).all() == [(0, 1)] * 2
        assert conn.execute(sa.select(*history)).all() == [(4, 7, None, None)]


def test_timer_kind_downgrade_requires_live_connection() -> None:
    config = _build_alembic_config("postgresql://")
    config.output_buffer = StringIO()
    with pytest.raises(RuntimeError, match="Downgrade requires a live connection"):
        command.downgrade(config, f"{_TIMER_KIND_REVISION}:{_SMART_ROUTING_REVISION}", sql=True)
    assert "ALTER TABLE" not in config.output_buffer.getvalue()


def _migrate_on_one_connection(engine: Engine, revision: str, *, downgrade: bool = False) -> None:
    """Migrate the way startup does: one connection, committed once the run finishes.

    The timer-kind migration commits part way on CockroachDB, which a connection
    opened with ``engine.begin()`` refuses.
    """
    config = _build_alembic_config(engine.url.render_as_string(hide_password=False))
    with engine.connect() as connection:
        if engine.dialect.name == "cockroachdb":
            _prepare_crdb_schema_transaction(connection, _crdb_server_version(engine))
        config.attributes["connection"] = connection
        (command.downgrade if downgrade else command.upgrade)(config, revision)
        connection.commit()


@pytest.mark.parametrize("dispatch_migration_engine", [_SMART_ROUTING_REVISION], indirect=True)
def test_timer_kind_migration_round_trips_once_timers_are_gone(
    dispatch_migration_engine: Engine,
) -> None:
    engine = dispatch_migration_engine
    values = {
        "name": "Timer",
        "prompt": b"p",
        "rrule": "FREQ=SECONDLY;INTERVAL=120",
        "agent_id": b"g" * 16,
        "timezone": "UTC",
        "created_at": 1,
    }
    before = sa.Table("scheduled_tasks", sa.MetaData(), autoload_with=engine)
    # Before the migration a timer cannot be stored.
    with pytest.raises((IntegrityError, sa.exc.OperationalError)), engine.begin() as conn:
        conn.execute(before.insert().values(id=b"t" * 16, kind=3, **values))
    _migrate_on_one_connection(engine, _TIMER_KIND_REVISION)
    tasks = sa.Table("scheduled_tasks", sa.MetaData(), autoload_with=engine)
    with engine.begin() as conn:
        conn.execute(tasks.insert().values(id=b"t" * 16, kind=3, **values))
        conn.execute(tasks.insert().values(id=b"a" * 16, kind=1, **values))
    with pytest.raises(RuntimeError, match="Cancel or delete"):
        _migrate_on_one_connection(engine, _SMART_ROUTING_REVISION, downgrade=True)
    with engine.connect() as conn:
        assert (
            conn.execute(sa.text("SELECT version_num FROM alembic_version")).scalar_one()
            == _TIMER_KIND_REVISION
        )
    with engine.begin() as conn:
        conn.execute(tasks.delete().where(tasks.c.kind == 3))
    _migrate_on_one_connection(engine, _SMART_ROUTING_REVISION, downgrade=True)
    indexes = {index["name"] for index in sa.inspect(engine).get_indexes("scheduled_tasks")}
    assert "ix_scheduled_tasks_kind_scope" not in indexes
    with pytest.raises((IntegrityError, sa.exc.OperationalError)), engine.begin() as conn:
        conn.execute(tasks.insert().values(id=b"t" * 16, kind=3, **values))
    with engine.begin() as conn:
        assert conn.execute(sa.select(tasks.c.kind)).scalars().all() == [1]


@pytest.mark.parametrize("dispatch_migration_engine", [_SMART_ROUTING_REVISION], indirect=True)
def test_timer_kind_downgrade_finds_timers_through_the_kind_index(
    dispatch_migration_engine: Engine,
) -> None:
    """The downgrade's check for timers reads one index entry, not the table."""
    engine = dispatch_migration_engine
    _migrate_on_one_connection(engine, _TIMER_KIND_REVISION)
    check = import_module(_TIMER_KIND_MIGRATION)._TIMER_EXISTS.compile(engine)
    assert "LIMIT" in str(check)
    if engine.dialect.name != "sqlite":
        return
    with engine.connect() as connection:
        plan = str(
            connection.exec_driver_sql(
                f"EXPLAIN QUERY PLAN {check}", tuple(check.params.values())
            ).all()
        )
    assert "ix_scheduled_tasks_kind_scope" in plan and "SEARCH" in plan, plan


@pytest.mark.parametrize("dispatch_migration_engine", [_WORKFLOW_ID_REVISION], indirect=True)
def test_notifications_migration_keeps_existing_tasks_notifying_and_round_trips(
    dispatch_migration_engine: Engine,
) -> None:
    engine = dispatch_migration_engine
    values = {
        "name": "nightly",
        "prompt": b"p",
        "rrule": "FREQ=DAILY;BYHOUR=9",
        "agent_id": b"g" * 16,
        "timezone": "UTC",
        "created_at": 1,
    }
    before = sa.Table("scheduled_tasks", sa.MetaData(), autoload_with=engine)
    with engine.begin() as conn:
        conn.execute(before.insert().values(id=b"a" * 16, **values))
    _migrate_on_one_connection(engine, _NOTIFICATIONS_REVISION)
    tasks = sa.Table("scheduled_tasks", sa.MetaData(), autoload_with=engine)
    with engine.begin() as conn:
        # A task saved before the migration, and one written without the column, keep notifying.
        conn.execute(tasks.insert().values(id=b"b" * 16, **values))
        conn.execute(tasks.insert().values(id=b"c" * 16, notifications=False, **values))
        choices = dict(conn.execute(sa.select(tasks.c.id, tasks.c.notifications)).tuples().all())
    assert choices == {b"a" * 16: True, b"b" * 16: True, b"c" * 16: False}
    _migrate_on_one_connection(engine, _WORKFLOW_ID_REVISION, downgrade=True)
    columns = {c["name"] for c in sa.inspect(engine).get_columns("scheduled_tasks")}
    assert "notifications" not in columns
    with engine.begin() as conn:
        assert conn.execute(sa.select(sa.func.count()).select_from(before)).scalar_one() == 3
    _migrate_on_one_connection(engine, _NOTIFICATIONS_REVISION)
    with engine.begin() as conn:
        assert conn.execute(sa.select(tasks.c.notifications)).scalars().all() == [True] * 3


@pytest.mark.parametrize("dispatch_migration_engine", [_OWNER_TEAM_PREVIOUS], indirect=True)
def test_owner_team_migration_leaves_existing_tasks_unowned_and_round_trips(
    dispatch_migration_engine: Engine,
) -> None:
    engine = dispatch_migration_engine
    values = {
        "name": "nightly",
        "prompt": b"p",
        "rrule": "FREQ=DAILY;BYHOUR=9",
        "agent_id": b"g" * 16,
        "timezone": "UTC",
        "created_at": 1,
    }
    before = sa.Table("scheduled_tasks", sa.MetaData(), autoload_with=engine)
    with engine.begin() as conn:
        conn.execute(before.insert().values(id=b"a" * 16, **values))
    _migrate_on_one_connection(engine, _OWNER_TEAM_REVISION)
    tasks = sa.Table("scheduled_tasks", sa.MetaData(), autoload_with=engine)
    with engine.begin() as conn:
        # A task saved before the migration, and one written without the column, have no team.
        conn.execute(tasks.insert().values(id=b"b" * 16, **values))
        conn.execute(tasks.insert().values(id=b"c" * 16, owner_team="platform", **values))
        teams = dict(conn.execute(sa.select(tasks.c.id, tasks.c.owner_team)).tuples().all())
    assert teams == {b"a" * 16: None, b"b" * 16: None, b"c" * 16: "platform"}
    # A compatibility downgrade keeps the column, every stored team and the size bound.
    _migrate_on_one_connection(engine, _OWNER_TEAM_PREVIOUS, downgrade=True)
    with engine.begin() as conn:
        stored = sa.select(tasks.c.id, tasks.c.owner_team)
        assert dict(conn.execute(stored).tuples().all()) == teams
    with pytest.raises(DBAPIError), engine.begin() as conn:
        conn.execute(tasks.update().values(owner_team="a" * 16_384))
    _migrate_on_one_connection(engine, _OWNER_TEAM_REVISION)
    columns = [c["name"] for c in sa.inspect(engine).get_columns("scheduled_tasks")]
    assert columns.count("owner_team") == 1
    with engine.begin() as conn:
        stored = sa.select(tasks.c.id, tasks.c.owner_team)
        assert dict(conn.execute(stored).tuples().all()) == teams


@pytest.mark.parametrize("dispatch_migration_engine", [_OWNER_TEAM_PREVIOUS], indirect=True)
def test_owner_team_migration_reruns_after_an_unsaved_stamp(
    dispatch_migration_engine: Engine,
) -> None:
    engine = dispatch_migration_engine
    config = _build_alembic_config(engine.url.render_as_string(hide_password=False))

    def stamp(revision: str) -> None:
        with engine.connect() as connection:
            config.attributes["connection"] = connection
            command.stamp(config, revision)
            connection.commit()

    # DDL can commit before the revision stamp: the schema moved, the stamp didn't.
    _migrate_on_one_connection(engine, _OWNER_TEAM_REVISION)
    stamp(_OWNER_TEAM_PREVIOUS)
    _migrate_on_one_connection(engine, _OWNER_TEAM_REVISION)
    columns = [c["name"] for c in sa.inspect(engine).get_columns("scheduled_tasks")]
    assert columns.count("owner_team") == 1
    # The downgrade keeps the column, so rerunning it after a lost stamp changes nothing.
    _migrate_on_one_connection(engine, _OWNER_TEAM_PREVIOUS, downgrade=True)
    stamp(_OWNER_TEAM_REVISION)
    _migrate_on_one_connection(engine, _OWNER_TEAM_PREVIOUS, downgrade=True)
    columns = [c["name"] for c in sa.inspect(engine).get_columns("scheduled_tasks")]
    assert columns.count("owner_team") == 1


@pytest.fixture(params=["sqlite", "cloudflare_d1+local_sqlite"])
def owner_team_autocommit_engine(
    tmp_path: Path, request: pytest.FixtureRequest
) -> Iterator[Engine]:
    """SQLite and the D1 shim with every statement committed, at the owner-team revision."""
    # Reuse the local D1 dialect and Alembic registration from the migration tests.
    import_module("tests.db.test_migration_conversation_metadata_sidebar_live_state")
    path = tmp_path / "autocommit.db"
    command.upgrade(_build_alembic_config(f"sqlite:///{path}"), _OWNER_TEAM_REVISION)
    engine = sa.create_engine(f"{request.param}:///{path}").execution_options(
        isolation_level="AUTOCOMMIT"
    )
    try:
        yield engine
    finally:
        engine.dispose()


def _scheduled_tasks_schema_and_rows(engine: Engine) -> dict[str, object]:
    inspector = sa.inspect(engine)
    with engine.connect() as conn:
        rows = [tuple(row) for row in conn.execute(sa.text("SELECT * FROM scheduled_tasks"))]
    return {
        "columns": [
            (column["name"], str(column["type"]), column["nullable"])
            for column in inspector.get_columns("scheduled_tasks")
        ],
        "indexes": sorted(
            (index["name"], tuple(index["column_names"]))
            for index in inspector.get_indexes("scheduled_tasks")
        ),
        "checks": sorted(
            (check.get("name") or "", check["sqltext"])
            for check in inspector.get_check_constraints("scheduled_tasks")
        ),
        "rows": rows,
    }


@pytest.mark.parametrize("event", ["before_cursor_execute", "after_cursor_execute"])
def test_owner_team_downgrade_leaves_the_table_alone_across_interruption(
    owner_team_autocommit_engine: Engine, event: str
) -> None:
    """With every statement committed, as on D1, an interrupted downgrade and its retry
    never rebuild the table, so its columns, indexes, checks and rows stay as they were."""
    engine = owner_team_autocommit_engine
    tasks = sa.Table("scheduled_tasks", sa.MetaData(), autoload_with=engine)
    with engine.connect() as conn:
        conn.execute(
            tasks.insert().values(
                id=b"t" * 16,
                name="nightly",
                prompt=b"p",
                rrule="FREQ=DAILY;BYHOUR=9",
                agent_id=b"g" * 16,
                timezone="UTC",
                created_at=1,
                owner_team="platform",
            )
        )
    upgraded = _scheduled_tasks_schema_and_rows(engine)
    statements: list[str] = []

    def record(_conn: object, _cursor: object, statement: str, *_: object) -> None:
        statements.append(" ".join(statement.replace('"', "").split()).upper())

    def interrupt(_conn: object, _cursor: object, statement: str, *_: object) -> None:
        if statement.upper().startswith("UPDATE ALEMBIC_VERSION"):
            raise RuntimeError("injected version-stamp interruption")

    sa.event.listen(engine, "before_cursor_execute", record)
    sa.event.listen(engine, event, interrupt)
    try:
        with pytest.raises(RuntimeError, match="injected version-stamp interruption"):
            _migrate_on_one_connection(engine, _OWNER_TEAM_PREVIOUS, downgrade=True)
    finally:
        sa.event.remove(engine, event, interrupt)
    try:
        assert _scheduled_tasks_schema_and_rows(engine) == upgraded
        _migrate_on_one_connection(engine, _OWNER_TEAM_PREVIOUS, downgrade=True)
    finally:
        sa.event.remove(engine, "before_cursor_execute", record)
    assert any(statement.startswith("UPDATE ALEMBIC_VERSION") for statement in statements)
    assert not [
        statement
        for statement in statements
        if "SCHEDULED_TASKS" in statement
        and re.match(r"(CREATE|ALTER|DROP|INSERT|UPDATE|DELETE)\b", statement)
    ]
    assert not sa.inspect(engine).has_table("_alembic_tmp_scheduled_tasks")
    assert _scheduled_tasks_schema_and_rows(engine) == upgraded
    with engine.connect() as conn:
        version = conn.execute(sa.text("SELECT version_num FROM alembic_version")).scalar_one()
    assert version == _OWNER_TEAM_PREVIOUS


@pytest.mark.parametrize("dispatch_migration_engine", [_POLICIES_PREVIOUS], indirect=True)
def test_policies_migration_keeps_existing_tasks_and_round_trips(
    dispatch_migration_engine: Engine,
) -> None:
    engine = dispatch_migration_engine
    values = {
        "name": "nightly",
        "prompt": b"p",
        "rrule": "FREQ=DAILY;BYHOUR=9",
        "agent_id": b"g" * 16,
        "timezone": "UTC",
        "created_at": 1,
    }
    before = sa.Table("scheduled_tasks", sa.MetaData(), autoload_with=engine)
    with engine.begin() as conn:
        conn.execute(before.insert().values(id=b"a" * 16, **values))
    _migrate_on_one_connection(engine, _POLICIES_REVISION)
    tasks = sa.Table("scheduled_tasks", sa.MetaData(), autoload_with=engine)
    widest = b"x" * 8_191
    with engine.begin() as conn:
        assert conn.execute(sa.select(tasks.c.policies)).scalar_one() is None
        conn.execute(tasks.insert().values(id=b"b" * 16, policies=widest, **values))
        stored = conn.execute(
            sa.select(tasks.c.policies).where(tasks.c.id == b"b" * 16)
        ).scalar_one()
    assert bytes(stored) == widest
    if engine.dialect.name in {"sqlite", "mysql"}:
        # PostgreSQL and CockroachDB have no bounded binary type; the application caps them.
        with pytest.raises(sa.exc.DBAPIError), engine.begin() as conn:
            conn.execute(tasks.insert().values(id=b"c" * 16, policies=widest + b"x", **values))
    _migrate_on_one_connection(engine, _POLICIES_PREVIOUS, downgrade=True)
    columns = {c["name"] for c in sa.inspect(engine).get_columns("scheduled_tasks")}
    assert "policies" not in columns
    with engine.begin() as conn:
        assert conn.execute(sa.select(sa.func.count()).select_from(before)).scalar_one() == 2
    _migrate_on_one_connection(engine, _POLICIES_REVISION)
    with engine.begin() as conn:
        assert conn.execute(sa.select(tasks.c.policies)).scalars().all() == [None, None]


@pytest.mark.parametrize("dispatch_migration_engine", [_POLICIES_PREVIOUS], indirect=True)
@pytest.mark.parametrize("direction", ["upgrade", "downgrade"])
def test_policies_migration_retries_a_change_whose_version_stamp_was_lost(
    dispatch_migration_engine: Engine, direction: str
) -> None:
    engine = dispatch_migration_engine
    upgrading = direction == "upgrade"
    start, target = (
        (_POLICIES_PREVIOUS, _POLICIES_REVISION)
        if upgrading
        else (_POLICIES_REVISION, _POLICIES_PREVIOUS)
    )
    _migrate_on_one_connection(engine, start)
    _migrate_on_one_connection(engine, target, downgrade=not upgrading)
    # The schema change committed, and its version stamp did not.
    with engine.begin() as conn:
        conn.execute(sa.text("UPDATE alembic_version SET version_num = :start"), {"start": start})

    _migrate_on_one_connection(engine, target, downgrade=not upgrading)

    assert _get_current_db_revision(engine) == target
    columns = {c["name"] for c in sa.inspect(engine).get_columns("scheduled_tasks")}
    assert ("policies" in columns) is upgrading


@pytest.mark.parametrize("event", ["before_cursor_execute", "after_cursor_execute"])
def test_policies_downgrade_leaves_the_table_alone_on_d1_across_interruption(
    tmp_path: Path, event: str
) -> None:
    """D1 commits every statement, so a rebuild cut short would lose the table or its
    indexes. The downgrade and its retry there never touch the table."""
    # Reuse the local D1 dialect and Alembic registration from the migration tests.
    import_module("tests.db.test_migration_conversation_metadata_sidebar_live_state")
    path = tmp_path / "autocommit.db"
    command.upgrade(_build_alembic_config(f"sqlite:///{path}"), _POLICIES_REVISION)
    engine = sa.create_engine(f"cloudflare_d1+local_sqlite:///{path}").execution_options(
        isolation_level="AUTOCOMMIT"
    )
    try:
        tasks = sa.Table("scheduled_tasks", sa.MetaData(), autoload_with=engine)
        with engine.connect() as connection:
            connection.execute(
                tasks.insert().values(
                    id=b"a" * 16,
                    name="nightly",
                    prompt=b"p",
                    rrule="FREQ=DAILY;BYHOUR=9",
                    agent_id=b"g" * 16,
                    timezone="UTC",
                    created_at=1,
                    policies=b"saved",
                )
            )
        upgraded = _scheduled_tasks_schema_and_rows(engine)
        statements: list[str] = []

        def record(_conn: object, _cursor: object, statement: str, *_: object) -> None:
            statements.append(" ".join(statement.replace('"', "").split()).upper())

        def interrupt(_conn: object, _cursor: object, statement: str, *_: object) -> None:
            if statement.upper().startswith("UPDATE ALEMBIC_VERSION"):
                raise RuntimeError("injected version-stamp interruption")

        sa.event.listen(engine, "before_cursor_execute", record)
        sa.event.listen(engine, event, interrupt)
        try:
            with pytest.raises(RuntimeError, match="injected version-stamp interruption"):
                _migrate_on_one_connection(engine, _POLICIES_PREVIOUS, downgrade=True)
        finally:
            sa.event.remove(engine, event, interrupt)
        try:
            assert _scheduled_tasks_schema_and_rows(engine) == upgraded
            _migrate_on_one_connection(engine, _POLICIES_PREVIOUS, downgrade=True)
        finally:
            sa.event.remove(engine, "before_cursor_execute", record)
        assert any(statement.startswith("UPDATE ALEMBIC_VERSION") for statement in statements)
        assert not [
            statement
            for statement in statements
            if "SCHEDULED_TASKS" in statement
            and re.match(r"(CREATE|ALTER|DROP|INSERT|UPDATE|DELETE)\b", statement)
        ]
        assert not sa.inspect(engine).has_table("_alembic_tmp_scheduled_tasks")
        assert _scheduled_tasks_schema_and_rows(engine) == upgraded
        assert _get_current_db_revision(engine) == _POLICIES_PREVIOUS
        # Upgrading again finds the column and adds no second one.
        _migrate_on_one_connection(engine, _POLICIES_REVISION)
        assert _scheduled_tasks_schema_and_rows(engine) == upgraded
    finally:
        engine.dispose()


@pytest.mark.parametrize("dispatch_migration_engine", ["9c27d4e8b6a1"], indirect=True)
def test_webhook_migration_preserves_tasks_and_runs(dispatch_migration_engine: Engine) -> None:
    engine = dispatch_migration_engine
    values = {
        "name": "check",
        "prompt": b"p",
        "rrule": "FREQ=DAILY",
        "agent_id": b"g" * 16,
        "timezone": "UTC",
        "created_at": 1,
    }
    task_id = b"a" * 16
    before = sa.Table("scheduled_tasks", sa.MetaData(), autoload_with=engine)
    history = sa.Table("scheduled_task_runs", sa.MetaData(), autoload_with=engine)
    with engine.begin() as conn:
        conn.execute(before.insert().values(id=task_id, **values))
        conn.execute(
            history.insert().values(
                id=b"r" * 16, scheduled_task_id=task_id, status=1, scheduled_at=1
            )
        )
    _migrate_on_one_connection(engine, "d09bd16e7f2c")
    tasks = sa.Table("scheduled_tasks", sa.MetaData(), autoload_with=engine)
    runs = sa.Table("scheduled_task_runs", sa.MetaData(), autoload_with=engine)
    with engine.begin() as conn:
        assert conn.execute(sa.select(tasks.c.webhook_id)).scalar_one() is None
        assert conn.execute(sa.select(runs.c.event_payload)).scalar_one() is None
        conn.execute(tasks.update().values(webhook_id=b"w" * 16))
        conn.execute(
            tasks.insert().values(id=b"b" * 16, workspace_id=1, webhook_id=b"w" * 16, **values)
        )
        conn.execute(runs.update().values(event_payload=b"x" * 8191))
    with pytest.raises(sa.exc.IntegrityError), engine.begin() as conn:
        conn.execute(tasks.insert().values(id=b"c" * 16, webhook_id=b"w" * 16, **values))
    if engine.dialect.name in {"sqlite", "mysql"}:
        with pytest.raises(sa.exc.DBAPIError), engine.begin() as conn:
            conn.execute(runs.update().values(event_payload=b"x" * 8192))
    _migrate_on_one_connection(engine, "9c27d4e8b6a1", downgrade=True)
    assert not sa.inspect(engine).has_index("scheduled_tasks", "uq_scheduled_tasks_webhook")
    with engine.connect() as conn:
        assert conn.execute(sa.select(history.c.scheduled_task_id)).scalar_one() == task_id
        assert conn.scalar(sa.select(sa.func.count()).select_from(before)) == 2
