"""Index shared file references without rewriting files or blob keys.

Revision ID: 4f6a7b8c9d0e
Revises: 7a1d9c4e82b6

Apply before enabling the file lifecycle protocol. Compatibility downgrade keeps
the additive index; physical removal requires separate staged cleanup. Roll back
with a revision-aware build before using an older binary that rejects this revision.
"""

import sqlalchemy as sa
from alembic import op

revision: str = "4f6a7b8c9d0e"
down_revision: str | None = "7a1d9c4e82b6"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None

_INDEX = "ix_files_workspace_blob_key_id"
_COLUMNS = ["workspace_id", "blob_key", "id"]


def _publish_schema_changes() -> None:
    """Publish each CockroachDB schema step in its own serializable transaction."""
    bind = op.get_bind()
    if bind.dialect.name == "cockroachdb":
        bind.commit()
        bind.execute(sa.text("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE"))


def upgrade() -> None:
    _publish_schema_changes()
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        with op.get_context().autocommit_block():
            existing = bind.execute(
                sa.text(
                    "SELECT i.indisvalid, n.nspname FROM pg_index i "
                    "JOIN pg_class c ON c.oid = i.indexrelid "
                    "JOIN pg_namespace n ON n.oid = c.relnamespace "
                    "WHERE i.indrelid = to_regclass(:table) AND c.relname = :name"
                ),
                {"table": "files", "name": _INDEX},
            ).one_or_none()
            if existing is not None and not existing[0]:
                op.drop_index(
                    _INDEX, table_name="files", schema=existing[1], postgresql_concurrently=True
                )
            if existing is None or not existing[0]:
                op.create_index(_INDEX, "files", _COLUMNS, postgresql_concurrently=True)
    elif not sa.inspect(bind).has_index("files", _INDEX):
        op.create_index(_INDEX, "files", _COLUMNS)
        _publish_schema_changes()


def downgrade() -> None:
    # Retain the additive access path for application rollback.
    pass
