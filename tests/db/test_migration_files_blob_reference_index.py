"""The additive blob index upgrades existing rows and survives compatibility rollback."""

import importlib
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock, call

import pytest
import sqlalchemy as sa
from alembic import command
from sqlalchemy.exc import DBAPIError

from omnigent.db.db_models import SqlFile
from omnigent.db.utils import _build_alembic_config
from tests.db.test_migration_beta_events_purge_index import _migrate
from tests.db.test_migration_beta_events_purge_index import engine as engine


def test_postgresql_repairs_failed_build_and_preserves_shared_rows(
    db_uri: str, engine: sa.Engine
) -> None:
    if engine.dialect.name != "postgresql":
        pytest.skip("PostgreSQL concurrent index recovery")
    index = "ix_files_workspace_blob_key_id"
    _migrate(db_uri, engine, command.downgrade, "7a1d9c4e82b6")
    rows = [
        {
            "workspace_id": 7,
            "id": digit * 32,
            "blob_key": "a" * 32,
            "created_at": 1,
            "filename": "shared.txt",
            "bytes": 5,
        }
        for digit in ("a", "b")
    ]
    with engine.begin() as connection:
        connection.execute(SqlFile.__table__.insert(), rows)
    validity = sa.text(
        "SELECT indexrelid, indisvalid FROM pg_index WHERE indexrelid = to_regclass(:name)"
    )
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
        connection.execute(sa.text(f"DROP INDEX CONCURRENTLY {index}"))
        with pytest.raises(DBAPIError):
            connection.execute(
                sa.text(f"CREATE UNIQUE INDEX CONCURRENTLY {index} ON files (blob_key)")
            )
        assert connection.execute(validity, {"name": index}).one()[1] is False
    _migrate(db_uri, engine, command.upgrade, "4f6a7b8c9d0e")
    found = {item["name"]: item for item in sa.inspect(engine).get_indexes("files")}[index]
    assert found["column_names"] == ["workspace_id", "blob_key", "id"]
    assert not found["unique"]
    with engine.connect() as connection:
        repaired = connection.execute(validity, {"name": index}).one()
        assert repaired[1] is True
        columns = [SqlFile.__table__.c[name] for name in rows[0]]
        assert [
            dict(row._mapping)
            for row in connection.execute(sa.select(*columns).order_by(SqlFile.id))
        ] == rows
    # A valid index survives compatibility rollback and is reused on retry.
    _migrate(db_uri, engine, command.downgrade, "7a1d9c4e82b6")
    _migrate(db_uri, engine, command.upgrade, "4f6a7b8c9d0e")
    with engine.connect() as connection:
        assert connection.execute(validity, {"name": index}).one() == repaired


@pytest.mark.parametrize("valid", [None, True, False])
def test_postgresql_concurrent_index_retry(
    monkeypatch: pytest.MonkeyPatch, valid: bool | None
) -> None:
    migration = importlib.import_module(
        "omnigent.db.migrations.versions.4f6a7b8c9d0e_add_files_blob_reference_index"
    )
    operations = Mock()
    bind = operations.get_bind.return_value
    bind.dialect.name = "postgresql"
    bind.execute.return_value.one_or_none.return_value = (
        None if valid is None else (valid, "public")
    )
    operations.get_context.return_value.autocommit_block.side_effect = nullcontext
    monkeypatch.setattr(migration, "op", operations)
    migration.upgrade()
    operations.get_context.return_value.autocommit_block.assert_called_once_with()
    query, parameters = bind.execute.call_args.args
    assert "i.indrelid = to_regclass(:table)" in str(query)
    assert parameters == {"table": "files", "name": "ix_files_workspace_blob_key_id"}
    ddl = [entry for entry in operations.mock_calls if entry[0] in {"drop_index", "create_index"}]
    expected = []
    if valid is False:
        expected.append(
            call.drop_index(
                "ix_files_workspace_blob_key_id",
                table_name="files",
                schema="public",
                postgresql_concurrently=True,
            )
        )
    if valid is not True:
        expected.append(
            call.create_index(
                "ix_files_workspace_blob_key_id",
                "files",
                ["workspace_id", "blob_key", "id"],
                postgresql_concurrently=True,
            )
        )
    assert ddl == expected


def test_blob_index_upgrade_retry_and_compatibility_downgrade(tmp_path: Path) -> None:
    uri = f"sqlite:///{tmp_path / 'files.db'}"
    engine = sa.create_engine(uri)
    config = _build_alembic_config(uri)

    def migrate(revision: str, *, down: bool = False) -> None:
        with engine.begin() as connection:
            config.attributes["connection"] = connection
            (command.downgrade if down else command.upgrade)(config, revision)

    def indexes() -> dict[str, list[str | None]]:
        return {
            item["name"]: item["column_names"] for item in sa.inspect(engine).get_indexes("files")
        }

    try:
        migrate("7a1d9c4e82b6")
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    "INSERT INTO files (workspace_id, id, created_at, filename, bytes) "
                    "VALUES (0, :id, 1, 'legacy.txt', 5)"
                ),
                {"id": bytes.fromhex("1234567890abcdef1234567890abcdef")},
            )
        for _ in range(2):
            migrate("4f6a7b8c9d0e")
            assert indexes()["ix_files_workspace_blob_key_id"] == [
                "workspace_id",
                "blob_key",
                "id",
            ]
            with engine.connect() as connection:
                assert connection.execute(
                    sa.text("SELECT filename, blob_key FROM files")
                ).all() == [("legacy.txt", None)]
            migrate("7a1d9c4e82b6", down=True)
            assert "ix_files_workspace_blob_key_id" in indexes()
        migrate("hh2c3d4e5f6a", down=True)
        assert "blob_key" not in {
            column["name"] for column in sa.inspect(engine).get_columns("files")
        }
        assert "ix_files_workspace_blob_key_id" not in indexes()
        migrate("4f6a7b8c9d0e")
        assert indexes()["ix_files_workspace_blob_key_id"] == ["workspace_id", "blob_key", "id"]
    finally:
        engine.dispose()
