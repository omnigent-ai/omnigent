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


def upgrade() -> None:
    """Add the bounded, workspace-scoped cleanup intent table."""
    op.create_table(
        "project_session_cleanup_intents",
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
    op.create_index(
        "ix_project_session_cleanup_host_available",
        "project_session_cleanup_intents",
        ["workspace_id", "host_id", "available_at", "project_id", "session_id"],
    )
    op.create_index(
        "ix_project_session_cleanup_host_created",
        "project_session_cleanup_intents",
        ["workspace_id", "host_id", "created_at", "project_id", "session_id"],
    )


def downgrade() -> None:
    """Drop the cleanup intent table."""
    op.drop_index(
        "ix_project_session_cleanup_host_created", table_name="project_session_cleanup_intents"
    )
    op.drop_index(
        "ix_project_session_cleanup_host_available", table_name="project_session_cleanup_intents"
    )
    op.drop_table("project_session_cleanup_intents")
