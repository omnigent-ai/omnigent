"""Add shared current-grant and grant-event tables.

Revision ID: 7f6a93c2d810
Revises: 9c27d4e8b6a1

Deploy this schema before any grant writer. No application uses these tables yet;
future project-plane writers must atomically update the current record and append
an event whose sequence equals the new revision. Grant kind and status are integer
codes. Original opaque IDs, request IDs, approval/intent and acknowledgement state
stay in the current payload; command, receipt and audit stay in the event payload.
Payloads include their version and all framing within the 16,383-byte storage cap.
Future stores must retain and check original IDs after SHA-256 digest lookups.

Stop all grant writers before downgrading. Downgrade refuses populated tables;
roll back the application while retaining schema and data once grants exist.
Physical removal then needs a separately reviewed retention/cleanup migration.
An older binary may reject this revision, so application rollback needs a build
that recognizes the retained schema. No schema deployment is part of this change.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.mysql import BINARY, VARBINARY

from omnigent.db.db_models import Uuid16

revision: str = "7f6a93c2d810"
down_revision: str | None = "9c27d4e8b6a1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_DIGEST = sa.LargeBinary(32).with_variant(BINARY(32), "mysql")
_PAYLOAD = sa.LargeBinary().with_variant(VARBINARY(16_383), "mysql")


def _sqlite_checks(table: str, integers: tuple[str, ...]) -> list[sa.CheckConstraint]:
    """Bound SQLite/D1 values where declared column types do not enforce bounds."""
    if op.get_bind().dialect.name not in {"sqlite", "cloudflare_d1"}:
        return []
    return [
        sa.CheckConstraint(
            "payload IS NULL OR length(CAST(payload AS BLOB)) <= 16383",
            name=f"ck_{table}_payload_bytes",
        ),
        sa.CheckConstraint(
            "project_id IS NULL OR length(CAST(project_id AS BLOB)) = 16",
            name=f"ck_{table}_project_id_uuid",
        ),
        *(
            sa.CheckConstraint(
                f"{column} IS NULL OR typeof({column}) = 'integer'",
                name=f"ck_{table}_{column}_integer",
            )
            for column in integers
        ),
    ]


def upgrade() -> None:
    op.create_table(
        "project_grants",
        sa.Column("workspace_id", sa.BigInteger(), nullable=False),
        sa.Column("project_id", Uuid16(), nullable=False),
        sa.Column("grant_id_digest", _DIGEST, nullable=False),
        sa.Column("grant_kind", sa.SmallInteger(), nullable=False),
        sa.Column("revision", sa.BigInteger(), nullable=False),
        sa.Column("status", sa.SmallInteger(), nullable=False),
        sa.Column("generation", sa.BigInteger(), nullable=False),
        # NULL means no operation is pending.
        sa.Column("pending_operation_id_digest", _DIGEST, nullable=True),
        sa.Column("payload", _PAYLOAD, nullable=False),
        sa.PrimaryKeyConstraint("workspace_id", "project_id", "grant_id_digest"),
        sa.CheckConstraint(
            "length(grant_id_digest) = 32", name="ck_project_grants_grant_id_digest"
        ),
        sa.CheckConstraint(
            "pending_operation_id_digest IS NULL OR length(pending_operation_id_digest) = 32",
            name="ck_project_grants_pending_operation_id_digest",
        ),
        *_sqlite_checks(
            "project_grants", ("workspace_id", "grant_kind", "revision", "status", "generation")
        ),
    )
    op.create_table(
        "project_grant_events",
        sa.Column("workspace_id", sa.BigInteger(), nullable=False),
        sa.Column("project_id", Uuid16(), nullable=False),
        sa.Column("grant_id_digest", _DIGEST, nullable=False),
        sa.Column("operation_id_digest", _DIGEST, nullable=False),
        sa.Column("sequence", sa.BigInteger(), nullable=False),
        sa.Column("payload", _PAYLOAD, nullable=False),
        sa.PrimaryKeyConstraint(
            "workspace_id", "project_id", "grant_id_digest", "operation_id_digest"
        ),
        sa.CheckConstraint(
            "length(grant_id_digest) = 32", name="ck_project_grant_events_grant_id_digest"
        ),
        sa.CheckConstraint(
            "length(operation_id_digest) = 32", name="ck_project_grant_events_operation_id_digest"
        ),
        *_sqlite_checks("project_grant_events", ("workspace_id", "sequence")),
    )
    op.create_index(
        "uq_project_grant_events_sequence",
        "project_grant_events",
        ["workspace_id", "project_id", "grant_id_digest", "sequence"],
        unique=True,
    )


def downgrade() -> None:
    """Undo only before use; never discard grant state or its operation history."""
    bind = op.get_bind()
    for table_name in ("project_grant_events", "project_grants"):
        row = bind.execute(
            sa.select(sa.literal(1)).select_from(sa.table(table_name)).limit(1)
        ).first()
        if row is not None:
            raise RuntimeError(
                "Grant tables must be empty before downgrade; "
                "retain the schema for application rollback"
            )
    op.drop_index("uq_project_grant_events_sequence", table_name="project_grant_events")
    op.drop_table("project_grant_events")
    op.drop_table("project_grants")
