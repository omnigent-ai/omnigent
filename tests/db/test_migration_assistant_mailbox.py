"""The assistant mailbox migration (6817ae0b1ea2) and the models it must match.

Checks both schema paths (the migration and the ORM metadata) for the two tables'
primary keys, indexes and checks, that they have no foreign keys (schema Rule R032),
that the migration leaves one head, and that its downgrade drops them.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.script import ScriptDirectory
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DBAPIError, IntegrityError

from omnigent.db.db_models import SqlAssistantMail, SqlAssistantMailbox
from omnigent.db.utils import _build_alembic_config, clear_engine_cache, get_or_create_engine

_PREVIOUS = "4e9b1d7a3c52"
_REVISION = "6817ae0b1ea2"
_TABLES = ("assistant_mailboxes", "assistant_mail")


@pytest.fixture(params=["migration", "metadata"])
def db_engine(tmp_path: Path, request: pytest.FixtureRequest) -> Iterator[Engine]:
    """A migrated database, or just the two tables from ORM metadata."""
    uri = f"sqlite:///{tmp_path / 'test.db'}"
    if request.param == "metadata":
        engine = sa.create_engine(uri)
        SqlAssistantMailbox.__table__.create(engine)
        SqlAssistantMail.__table__.create(engine)
    else:
        engine = get_or_create_engine(uri)
    try:
        yield engine
    finally:
        engine.dispose()
        clear_engine_cache()


def _mail(table: sa.Table, **values: object) -> sa.Insert:
    row = {
        "workspace_id": 1,
        "owner_user_id": "alice@example.com",
        "seq": 1,
        "kind": 1,
        "thread_id": b"t" * 16,
        "counterpart_session_id": b"s" * 16,
        "content": b"\x01\x00{}",
        "held": 0,
        "dedupe_key": None,
        "created_at": 100,
        "deliver_at": 100,
    }
    return table.insert().values(**{**row, **values})


def test_keys_indexes_and_no_foreign_keys(db_engine: Engine) -> None:
    """Each table leads with workspace_id and owner, and carries the sweeper's indexes."""
    inspector = sa.inspect(db_engine)
    assert inspector.get_pk_constraint("assistant_mailboxes")["constrained_columns"] == [
        "workspace_id",
        "owner_user_id",
    ]
    assert inspector.get_pk_constraint("assistant_mail")["constrained_columns"] == [
        "workspace_id",
        "owner_user_id",
        "seq",
    ]
    mailbox_indexes = {i["name"]: i for i in inspector.get_indexes("assistant_mailboxes")}
    assert mailbox_indexes["ix_assistant_mailboxes_ring_due"]["column_names"] == [
        "ring_due_at",
        "workspace_id",
        "owner_user_id",
    ]
    mail_indexes = {i["name"]: i for i in inspector.get_indexes("assistant_mail")}
    # At least these; later revisions may add more.
    assert {
        "ix_assistant_mail_unread",
        "ix_assistant_mail_counterpart",
        "ix_assistant_mail_reply_due",
        "uq_assistant_mail_dedupe_key",
    } <= set(mail_indexes)
    assert mail_indexes["uq_assistant_mail_dedupe_key"]["unique"]
    assert not mail_indexes["ix_assistant_mail_unread"]["unique"]
    for table in _TABLES:
        assert inspector.get_foreign_keys(table) == []
        columns = inspector.get_columns(table)
        assert all(column["default"] is None for column in columns)


def test_dedupe_key_is_unique_per_owner_and_nulls_repeat(db_engine: Engine) -> None:
    """Two rows can't share a dedupe key in one mailbox; rows without one never collide."""
    mail = sa.Table("assistant_mail", sa.MetaData(), autoload_with=db_engine)
    with db_engine.begin() as conn:
        conn.execute(_mail(mail, seq=1, dedupe_key="undelivered:p1"))
        conn.execute(_mail(mail, seq=2))
        conn.execute(_mail(mail, seq=3))
        conn.execute(
            _mail(mail, seq=1, owner_user_id="bob@example.com", dedupe_key="undelivered:p1")
        )
    with pytest.raises(IntegrityError), db_engine.begin() as conn:
        conn.execute(_mail(mail, seq=4, dedupe_key="undelivered:p1"))


@pytest.mark.parametrize(
    "values",
    [
        {"kind": 99},
        {"held": 2},
        {"seq": "not-a-number"},
        {"thread_id": b"short"},
        {"owner_user_id": "a" * 513},
    ],
)
def test_checks_refuse_out_of_range_values(db_engine: Engine, values: dict[str, object]) -> None:
    """Kind and held codes are closed sets; SQLite also gets type and width checks."""
    mail = sa.Table("assistant_mail", sa.MetaData(), autoload_with=db_engine)
    with pytest.raises(DBAPIError), db_engine.begin() as conn:
        conn.execute(_mail(mail, **values))


def test_one_head_after_this_revision(tmp_path: Path) -> None:
    """The migrations keep a single head, and this revision is on its line."""
    config = _build_alembic_config(f"sqlite:///{tmp_path / 'heads.db'}")
    script = ScriptDirectory.from_config(config)
    (head,) = script.get_heads()
    assert _REVISION in {revision.revision for revision in script.walk_revisions("base", head)}


def test_downgrade_drops_the_tables_and_upgrade_restores_them(tmp_path: Path) -> None:
    uri = f"sqlite:///{tmp_path / 'mailbox.db'}"
    engine = get_or_create_engine(uri)
    assert set(_TABLES) <= set(sa.inspect(engine).get_table_names())

    config = _build_alembic_config(uri)
    with engine.begin() as conn:
        config.attributes["connection"] = conn
        command.downgrade(config, _PREVIOUS)
    assert not set(_TABLES) & set(sa.inspect(engine).get_table_names())

    with engine.begin() as conn:
        config.attributes["connection"] = conn
        command.upgrade(config, _REVISION)
    assert set(_TABLES) <= set(sa.inspect(engine).get_table_names())

    engine.dispose()
    clear_engine_cache()


def _sqlite_indexes(engine: Engine, table: str) -> set[str]:
    with engine.connect() as conn:
        rows = conn.execute(
            sa.text("SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = :table"),
            {"table": table},
        )
        return {name for (name,) in rows}


def test_a_run_interrupted_part_way_succeeds_when_retried(tmp_path: Path) -> None:
    uri = f"sqlite:///{tmp_path / 'retry.db'}"
    engine = get_or_create_engine(uri)
    config = _build_alembic_config(uri)
    with engine.begin() as conn:
        config.attributes["connection"] = conn
        command.downgrade(config, _PREVIOUS)
    # The first run created one table and stopped, before recording its revision.
    SqlAssistantMailbox.__table__.create(engine)

    with engine.begin() as conn:
        config.attributes["connection"] = conn
        command.upgrade(config, _REVISION)
    assert set(_TABLES) <= set(sa.inspect(engine).get_table_names())
    assert {
        "ix_assistant_mail_unread",
        "ix_assistant_mail_counterpart",
        "ix_assistant_mail_reply_due",
        "uq_assistant_mail_dedupe_key",
    } <= _sqlite_indexes(engine, "assistant_mail")

    # A downgrade that stopped after dropping an index finishes on the next run too.
    with engine.begin() as conn:
        conn.execute(sa.text("DROP INDEX ix_assistant_mail_unread"))
    with engine.begin() as conn:
        config.attributes["connection"] = conn
        command.downgrade(config, _PREVIOUS)
    assert not set(_TABLES) & set(sa.inspect(engine).get_table_names())

    engine.dispose()
    clear_engine_cache()
