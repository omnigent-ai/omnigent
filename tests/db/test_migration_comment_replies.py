"""Reply schema bounds apply to migrations and metadata-created databases."""

from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.operations import Operations
from alembic.runtime.migration import HeadMaintainer, MigrationContext
from sqlalchemy.exc import IntegrityError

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
            assert "comment_replies" not in sa.inspect(engine).get_table_names()
            assert not {
                "reply_count",
                "last_reply_author_kind",
                "last_reply_created_at",
            }.intersection(column["name"] for column in sa.inspect(engine).get_columns("comments"))
            downgraded = sa.Table("comments", sa.MetaData(), autoload_with=engine)
            with engine.connect() as connection:
                restored = sa.select(*(downgraded.c[name] for name in legacy))
                assert connection.execute(restored).one()._asdict() == legacy
    finally:
        engine.dispose()


_REVISION = "4d8e2b7f1a63"
_REPLY_OBJECTS = (
    ("comment_replies", "ix_comment_replies_thread"),
    ("comment_replies", "ix_comment_replies_author"),
)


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


@pytest.mark.parametrize("direction", ["upgrade", "downgrade"])
def test_retry_after_failed_version_stamp(
    db_uri: str, monkeypatch: pytest.MonkeyPatch, direction: str
) -> None:
    engine = get_or_create_engine(db_uri)
    upgrading = direction == "upgrade"
    start, target = (_PREVIOUS, _REVISION) if upgrading else (_REVISION, _PREVIOUS)
    try:
        _migrate_on_one_connection(engine, _PREVIOUS, downgrade=True)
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
        _migrate_on_one_connection(engine, start)
        if not upgrading:
            # MySQL commits each DROP CHECK alone; model one that landed before an interruption.
            with engine.begin() as connection:
                operations = Operations(MigrationContext.configure(connection))
                with operations.batch_alter_table("comments") as batch:
                    batch.drop_constraint("ck_comments_reply_count", type_="check")
            assert "ck_comments_reply_count" not in {
                check["name"] for check in sa.inspect(engine).get_check_constraints("comments")
            }

        def fail_stamp(*args: object, **kwargs: object) -> None:
            raise RuntimeError("version stamp interrupted")

        with monkeypatch.context() as patch:
            patch.setattr(HeadMaintainer, "update_to_step", fail_stamp)
            with pytest.raises(RuntimeError, match="version stamp interrupted"):
                _migrate_on_one_connection(engine, target, downgrade=not upgrading)
        assert _get_current_db_revision(engine) == start
        _reply_schema_present(engine)
        _migrate_on_one_connection(engine, target, downgrade=not upgrading)
        assert _get_current_db_revision(engine) == target
        assert _reply_schema_present(engine) is upgrading

        # Model committed schema changes whose version stamp was not saved.
        with engine.begin() as connection:
            connection.execute(
                sa.text("UPDATE alembic_version SET version_num = :start"), {"start": start}
            )
        _migrate_on_one_connection(engine, target, downgrade=not upgrading)
        assert _get_current_db_revision(engine) == target
        assert _reply_schema_present(engine) is upgrading
        restored = sa.Table("comments", sa.MetaData(), autoload_with=engine)
        with engine.connect() as connection:
            row = connection.execute(sa.select(*(restored.c[name] for name in legacy))).one()
        assert row._asdict() == legacy
    finally:
        _migrate_on_one_connection(engine, "head")
