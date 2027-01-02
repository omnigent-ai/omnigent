"""Persist project session cleanup work for host-owning replicas."""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from omnigent.db.db_models import Uuid16, sqlite_value_checks

revision: str = "f8b7d6a5c4e3"
down_revision: str | None = "4ba762d9ce13"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "project_session_cleanup_intents"
_INDEXES = (
    (
        "ix_project_session_cleanup_host_available",
        ["workspace_id", "host_id", "available_at", "project_id", "session_id"],
    ),
    (
        "ix_project_session_cleanup_host_created",
        ["workspace_id", "host_id", "created_at", "project_id", "session_id"],
    ),
)


def _publish_schema_changes() -> None:
    if not op.get_context().as_sql and op.get_bind().dialect.name == "cockroachdb":
        op.get_bind().commit()
        op.get_bind().execute(sa.text("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE"))


def upgrade() -> None:
    """Add the bounded, workspace-scoped cleanup intent table."""
    _publish_schema_changes()
    offline = op.get_context().as_sql
    if offline or not sa.inspect(op.get_bind()).has_table(_TABLE):
        _create_table()
        _publish_schema_changes()
    for name, columns in _INDEXES:
        if offline or not sa.inspect(op.get_bind()).has_index(_TABLE, name):
            op.create_index(name, _TABLE, columns)
            _publish_schema_changes()


def _create_table() -> None:
    op.create_table(
        _TABLE,
        sa.Column("workspace_id", sa.BigInteger(), nullable=False),
        sa.Column("project_id", Uuid16(), nullable=False),
        sa.Column("host_id", Uuid16(), nullable=False),
        sa.Column("session_id", Uuid16(), nullable=False),
        sa.Column(
            "owner_user_id",
            sa.String(128),
            nullable=True,
            comment="NULL when the project has no account owner.",
        ),
        sa.Column(
            "created_at",
            sa.BigInteger(),
            nullable=False,
            comment="Unix epoch seconds when cleanup was requested.",
        ),
        sa.Column(
            "available_at",
            sa.BigInteger(),
            nullable=False,
            comment="Unix epoch seconds when the intent may next be claimed.",
        ),
        sa.Column(
            "lease_token",
            sa.String(32),
            nullable=True,
            comment="NULL when no worker holds the intent lease.",
        ),
        *sqlite_value_checks(
            "project_session_cleanup_intents",
            text_chars={"owner_user_id": 128, "lease_token": 32},
            uuids=("project_id", "host_id", "session_id"),
            integers=("workspace_id", "created_at", "available_at"),
        ),
        sa.PrimaryKeyConstraint(
            "workspace_id",
            "project_id",
            "host_id",
            "session_id",
            name="pk_project_session_cleanup_intents",
        ),
    )


def downgrade() -> None:
    """Drop the cleanup intent table."""
    _publish_schema_changes()
    if op.get_context().as_sql or sa.inspect(op.get_bind()).has_table(_TABLE):
        op.drop_table(_TABLE)
        _publish_schema_changes()
