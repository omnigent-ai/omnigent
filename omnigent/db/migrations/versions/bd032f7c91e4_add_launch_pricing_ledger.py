"""Add launch admission, artifact ownership and usage receipt tables.

Revision ID: bd032f7c91e4
Revises: 3fd40a1aedd8, c51f8d9a27b6
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import context, op

from omnigent.db.bounded_binary import BoundedBinary
from omnigent.db.db_models import Uuid16

revision: str = "bd032f7c91e4"
down_revision: tuple[str, ...] = ("3fd40a1aedd8", "c51f8d9a27b6")
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def _tables() -> tuple[sa.Table, ...]:
    metadata = sa.MetaData()
    admissions = sa.Table(
        "omnigent_launch_pricing_admissions",
        metadata,
        sa.Column("workspace_id", sa.BigInteger(), primary_key=True, nullable=False),
        sa.Column("conversation_id", Uuid16(), primary_key=True, nullable=False),
        sa.Column("id", Uuid16(), nullable=False),
        sa.Column("runner_id", sa.String(64), nullable=False),
        sa.Column("sequence", sa.BigInteger(), nullable=False),
        sa.Column("current_context_id", Uuid16(), nullable=True),
        sa.Column("closed", sa.Boolean(), nullable=False),
    )
    contexts = sa.Table(
        "omnigent_launch_pricing_contexts",
        metadata,
        sa.Column("workspace_id", sa.BigInteger(), primary_key=True, nullable=False),
        sa.Column("conversation_id", Uuid16(), primary_key=True, nullable=False),
        sa.Column("id", Uuid16(), primary_key=True, nullable=False),
        sa.Column("invocation_id", Uuid16(), nullable=False),
        sa.Column("admission_id", Uuid16(), nullable=False),
        sa.Column("runner_id", sa.String(64), nullable=False),
        sa.Column("sequence", sa.BigInteger(), nullable=False),
        sa.Column("identity_digest", BoundedBinary(32), nullable=False),
        sa.Column("state", sa.SmallInteger(), nullable=False),
        sa.Column("write_finished", sa.Boolean(), nullable=False),
        sa.Column("checkpoint", BoundedBinary(8192), nullable=False),
        sa.Column("cleanup_at", sa.BigInteger(), nullable=True),
        sa.Index(
            "uq_launch_pricing_invocation",
            "workspace_id",
            "conversation_id",
            "invocation_id",
            unique=True,
        ),
        sa.Index(
            "ix_launch_pricing_cleanup",
            "cleanup_at",
            "workspace_id",
            "conversation_id",
            "id",
        ),
    )
    receipts = sa.Table(
        "omnigent_launch_usage_receipts",
        metadata,
        sa.Column("workspace_id", sa.BigInteger(), primary_key=True, nullable=False),
        sa.Column("conversation_id", Uuid16(), primary_key=True, nullable=False),
        sa.Column("context_id", Uuid16(), primary_key=True, nullable=False),
        sa.Column("report_key", BoundedBinary(32), primary_key=True, nullable=False),
    )
    return admissions, contexts, receipts


def _ensure_table(table: sa.Table) -> None:
    connection = op.get_bind()
    if context.is_offline_mode():
        table.create(connection, checkfirst=False)
        return
    inspector = sa.inspect(connection)
    if not inspector.has_table(table.name):
        table.create(connection, checkfirst=False)
        return
    columns = {column["name"]: column for column in inspector.get_columns(table.name)}
    if set(columns) != set(table.c.keys()):
        raise RuntimeError(f"Existing {table.name} has incompatible columns")
    for expected in table.c:
        actual = columns[expected.name]
        expected_type = expected.type.compile(dialect=connection.dialect)
        if connection.dialect.name == "cockroachdb" and isinstance(actual["type"], sa.BLOB):
            if isinstance(expected.type, (Uuid16, BoundedBinary)):
                expected_type = sa.BLOB().compile(dialect=connection.dialect)
        if (
            actual["type"].compile(dialect=connection.dialect) != expected_type
            or actual["nullable"] != expected.nullable
            or actual["default"] is not None
        ):
            raise RuntimeError(f"Existing {table.name}.{expected.name} has an incompatible schema")
    expected_pk = [column.name for column in table.primary_key]
    if inspector.get_pk_constraint(table.name)["constrained_columns"] != expected_pk:
        raise RuntimeError(f"Existing {table.name} has an incompatible primary key")
    indexes = {index["name"]: index for index in inspector.get_indexes(table.name)}
    for expected_index in table.indexes:
        existing_index = indexes.get(expected_index.name)
        if existing_index is None:
            expected_index.create(connection)
        elif existing_index["column_names"] != [
            column.name for column in expected_index.columns
        ] or bool(existing_index["unique"]) != bool(expected_index.unique):
            raise RuntimeError(f"Existing {expected_index.name} has an incompatible schema")


def upgrade() -> None:
    """Resume partial DDL only when every existing definition matches."""
    for table in _tables():
        _ensure_table(table)


def downgrade() -> None:
    """Remove the unused ledger before activation; active history needs retention review."""
    for table in reversed(_tables()):
        op.drop_table(table.name)
