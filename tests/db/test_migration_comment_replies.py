"""Reply schema bounds apply to migrations and metadata-created databases."""

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.operations import Operations
from alembic.runtime.migration import HeadMaintainer, MigrationContext
from sqlalchemy.exc import IntegrityError

from omnigent.db.cockroachdb import _crdb_server_version, _prepare_crdb_schema_transaction
from omnigent.db.db_models import SqlComment, SqlCommentReply
from omnigent.db.envelope import EnvelopedText, seal_text
from omnigent.db.utils import (
    _build_alembic_config,
    _get_current_db_revision,
    get_or_create_engine,
)
from tests.db.test_migration_scheduled_tasks import _migrate_on_one_connection

_PREVIOUS = "2f989bb985f7"


@pytest.mark.parametrize("source", ["migration", "model"])
def test_comment_reply_schema(tmp_path: Path, source: str) -> None:
    uri = f"sqlite:///{tmp_path / 'replies.db'}"
    engine = sa.create_engine(uri)
    config = _build_alembic_config(uri)
    legacy = {
        "workspace_id": 0,
        "conversation_id": b"c" * 16,
        "id": b"p" * 16,
        "path": "file.py",
        "start_index": 0,
        "end_index": 1,
        "body": b"Question",
        "status": 1,
        "created_at": 1,
        "updated_at": 1_000_000,
    }
    try:
        if source == "migration":
            # The comment predates the upgrade, so the summary comes from the migration.
            with engine.begin() as connection:
                config.attributes["connection"] = connection
                command.upgrade(config, _PREVIOUS)
                previous = sa.Table("comments", sa.MetaData(), autoload_with=connection)
                connection.execute(previous.insert().values(**legacy))
                command.upgrade(config, "4d8e2b7f1a63")
        else:
            SqlCommentReply.__table__.create(engine)
            SqlComment.__table__.create(engine)
        inspector = sa.inspect(engine)
        assert inspector.get_pk_constraint("comment_replies")["constrained_columns"] == [
            "workspace_id",
            "conversation_id",
            "comment_id",
            "id",
        ]
        assert not inspector.get_foreign_keys("comment_replies")
        assert all(
            column["default"] is None for column in inspector.get_columns("comment_replies")
        )
        indexes = {
            index["name"]: index["column_names"]
            for table in ("comment_replies", "comments")
            for index in inspector.get_indexes(table)
        }
        assert indexes == {
            "ix_comment_replies_thread": [
                "workspace_id",
                "conversation_id",
                "comment_id",
                "created_at",
                "id",
            ],
            "ix_comment_replies_author": [
                "workspace_id",
                "created_by",
                "conversation_id",
                "comment_id",
                "id",
            ],
            "ix_comments_conversation_updated": [
                "workspace_id",
                "conversation_id",
                "updated_at",
                "id",
            ],
        }
        comments = sa.Table("comments", sa.MetaData(), autoload_with=engine)
        with engine.begin() as connection:
            if source == "model":
                connection.execute(comments.insert().values(**legacy))
            stored = connection.execute(sa.select(*(comments.c[name] for name in legacy))).one()
            assert stored._asdict() == legacy
            summary = connection.execute(
                sa.select(
                    comments.c.reply_count,
                    comments.c.last_reply_author_kind,
                    comments.c.last_reply_created_at,
                )
            ).one()
            assert tuple(summary) == (0, None, None)
        for fields in (
            {"reply_count": -1},
            {"reply_count": 1.5},
            {"last_reply_author_kind": 3},
            {"last_reply_created_at": "yesterday"},
        ):
            with pytest.raises(IntegrityError), engine.begin() as connection:
                connection.execute(comments.update().values(**fields))
        table = sa.Table("comment_replies", sa.MetaData(), autoload_with=engine)
        row = {
            "workspace_id": 0,
            "conversation_id": b"c" * 16,
            "comment_id": b"p" * 16,
            "id": b"r" * 16,
            "author_kind": 1,
            "body": seal_text("Question?"),
            "created_by": None,
            "created_at": 1234567890123456,
        }
        with engine.begin() as connection:
            connection.execute(table.insert().values(**row))
            body = sa.column("body", EnvelopedText(16_383))
            assert (
                connection.execute(sa.select(body).select_from(table)).scalar_one() == "Question?"
            )
        # Raw writes must obey SQLite's otherwise unenforced types and byte bounds.
        invalid = [
            ("workspace_id", "tenant"),
            ("workspace_id", 1.5),
            ("conversation_id", b"short"),
            ("comment_id", b"short"),
            ("id", b"short"),
            ("author_kind", 3),
            ("body", b"x" * 16_384),
            ("body", "text"),
            ("created_by", "é" * 257),
            ("created_at", "yesterday"),
        ]
        for field, value in invalid:
            with pytest.raises(IntegrityError), engine.begin() as connection:
                connection.exec_driver_sql(
                    "INSERT INTO comment_replies VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    tuple({**row, "id": b"s" * 16, field: value}.values()),
                )
        if source == "migration":
            with engine.begin() as connection:
                config.attributes["connection"] = connection
                command.downgrade(config, _PREVIOUS)
            assert _get_current_db_revision(engine) == _PREVIOUS
            # Rollback keeps every row and object except the fingerprint index.
            assert _reply_schema_present(engine)
            assert not sa.inspect(engine).has_index(*_FINGERPRINT_INDEX)
            with engine.connect() as connection:
                assert connection.execute(sa.select(table.c.id)).scalar_one() == row["id"]
            with engine.begin() as connection:
                config.attributes["connection"] = connection
                command.upgrade(config, _REVISION)
            assert _reply_schema_present(engine)
            assert sa.inspect(engine).has_index(*_FINGERPRINT_INDEX)
            restored = sa.Table("comments", sa.MetaData(), autoload_with=engine)
            with engine.connect() as connection:
                kept = sa.select(*(restored.c[name] for name in legacy))
                assert connection.execute(kept).one()._asdict() == legacy
                assert connection.execute(sa.select(table.c.id)).scalar_one() == row["id"]
    finally:
        engine.dispose()


_REVISION = "4d8e2b7f1a63"
_REPLY_OBJECTS = (
    ("comment_replies", "ix_comment_replies_thread"),
    ("comment_replies", "ix_comment_replies_author"),
)
# Downgrade drops this one index; every other object stays.
_FINGERPRINT_INDEX = ("comments", "ix_comments_conversation_updated")


def _reply_schema_present(engine: sa.Engine) -> bool:
    """Whether every object this revision owns exists; asserts none is left half-done."""
    inspector = sa.inspect(engine)
    columns = {column["name"] for column in inspector.get_columns("comments")}
    summary = {
        "reply_count",
        "last_reply_author_kind",
        "last_reply_created_at",
    }
    found = [summary <= columns, inspector.has_table("comment_replies")] + [
        inspector.has_table(table) and inspector.has_index(table, name)
        for table, name in _REPLY_OBJECTS
    ]
    assert len(set(found)) == 1, found
    assert summary <= columns or not summary & columns
    return found[0]


_SUMMARY = {
    "reply_count": ("ck_comments_reply_count", "ck_comments_reply_count_integer"),
    "last_reply_author_kind": ("ck_comments_last_reply_author_kind",),
    "last_reply_created_at": ("ck_comments_last_reply_created_at_integer",),
}


@contextmanager
def _schema_change(engine: sa.Engine) -> Iterator[tuple[Operations, sa.Connection]]:
    """One committed schema-change transaction, SERIALIZABLE on CockroachDB as it requires."""
    with engine.connect() as connection:
        if engine.dialect.name == "cockroachdb":
            _prepare_crdb_schema_transaction(connection, _crdb_server_version(engine))
        yield Operations(MigrationContext.configure(connection)), connection
        connection.commit()


def _remove_reply_schema(engine: sa.Engine, *, keep_summary: bool) -> None:
    """Model a database without this revision's objects, or with only its summary columns."""
    with _schema_change(engine) as (operations, connection):
        if sa.inspect(connection).has_table("comment_replies"):
            operations.drop_table("comment_replies")
        if keep_summary:
            return
        if sa.inspect(connection).has_index("comments", "ix_comments_conversation_updated"):
            operations.drop_index("ix_comments_conversation_updated", table_name="comments")
        checks = {
            check["name"] for check in sa.inspect(connection).get_check_constraints("comments")
        }
        with operations.batch_alter_table("comments") as batch:
            for names in _SUMMARY.values():
                for name in names:
                    if name in checks:
                        batch.drop_constraint(name, type_="check")
            for column in _SUMMARY:
                batch.drop_column(column)


@pytest.mark.parametrize("case", ["fresh", "partial", "index", "downgrade"])
def test_retry_after_failed_version_stamp(
    db_uri: str, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    engine = get_or_create_engine(db_uri)
    downgrading = case == "downgrade"
    start, target = (_REVISION, _PREVIOUS) if downgrading else (_PREVIOUS, _REVISION)
    try:
        _migrate_on_one_connection(engine, _PREVIOUS, downgrade=True)
        _remove_reply_schema(engine, keep_summary=False)
        comments = sa.Table("comments", sa.MetaData(), autoload_with=engine)
        legacy = {
            "workspace_id": 0,
            "conversation_id": b"c" * 16,
            "id": b"p" * 16,
            "path": "file.py",
            "start_index": 0,
            "end_index": 1,
            "body": b"Keep this question",
            "status": 1,
            "created_at": 1,
            "updated_at": 1_000_000,
        }
        with engine.begin() as connection:
            connection.execute(comments.insert().values(**legacy))
        if downgrading:
            _migrate_on_one_connection(engine, start)
        elif case == "partial":
            # Summary columns committed but not the table: upgrade adds only what is missing.
            _migrate_on_one_connection(engine, _REVISION)
            _migrate_on_one_connection(engine, _PREVIOUS, downgrade=True)
            _remove_reply_schema(engine, keep_summary=True)
            assert not sa.inspect(engine).has_table("comment_replies")
        elif case == "index":
            # Tables committed but not their secondary indexes: upgrade creates only those.
            _migrate_on_one_connection(engine, _REVISION)
            _migrate_on_one_connection(engine, _PREVIOUS, downgrade=True)
            missing = (
                ("comment_replies", "ix_comment_replies_author"),
                ("comments", "ix_comments_conversation_updated"),
            )
            with _schema_change(engine) as (operations, connection):
                for table_name, index_name in missing:
                    if sa.inspect(connection).has_index(table_name, index_name):
                        operations.drop_index(index_name, table_name=table_name)
            assert not any(sa.inspect(engine).has_index(*index) for index in missing)
        else:
            assert _reply_schema_present(engine) is downgrading

        def fail_stamp(*args: object, **kwargs: object) -> None:
            raise RuntimeError("version stamp interrupted")

        with monkeypatch.context() as patch:
            patch.setattr(HeadMaintainer, "update_to_step", fail_stamp)
            with pytest.raises(RuntimeError, match="version stamp interrupted"):
                _migrate_on_one_connection(engine, target, downgrade=downgrading)
        assert _get_current_db_revision(engine) == start
        _migrate_on_one_connection(engine, target, downgrade=downgrading)
        assert _get_current_db_revision(engine) == target
        assert _reply_schema_present(engine)
        assert sa.inspect(engine).has_index(*_FINGERPRINT_INDEX) is not downgrading

        # Model committed schema changes whose version stamp was not saved.
        with engine.begin() as connection:
            connection.execute(
                sa.text("UPDATE alembic_version SET version_num = :start"), {"start": start}
            )
        _migrate_on_one_connection(engine, target, downgrade=downgrading)
        assert _get_current_db_revision(engine) == target
        assert _reply_schema_present(engine)
        assert sa.inspect(engine).has_index(*_FINGERPRINT_INDEX) is not downgrading
        restored = sa.Table("comments", sa.MetaData(), autoload_with=engine)
        with engine.connect() as connection:
            row = connection.execute(sa.select(*(restored.c[name] for name in legacy))).one()
        assert row._asdict() == legacy
    finally:
        _migrate_on_one_connection(engine, "head")
