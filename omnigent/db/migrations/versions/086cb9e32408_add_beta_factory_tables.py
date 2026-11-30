"""Add the beta Factory tables.

Revision ID: 086cb9e32408
Revises: d708d1f74e10
Create Date: 2026-11-30 00:00:00.000000

Adds three generic, isolated tables that hold beta Factory features' data as
versioned payloads, so most feature changes need no schema change:

- ``beta_factory_docs``: small documents per ``(project, kind, key)``, with an
  optional expiry day for the purge job.
- ``beta_factory_events``: insert-only event streams per project, bucketed by
  day so reads take a bounded day range and the purge job drops old days.
- ``beta_factory_queue``: leased background work, claimed in bounded batches of
  due rows and deleted when done.

These follow "Beta tables" in ``docs/DATABASE_BEST_PRACTICES.md``: no foreign
keys to any table, no reads from core code, and a breaking change makes a new
``_v2`` table instead of altering one of these. ``workspace_id`` leads every
primary key and no column has a SQL default. No existing table changes.

Deployment order: nothing reads the tables until the beta Factory code ships,
and only for owners with the ``factory_beta`` feature on, so this schema can
deploy first. An older server started after it refuses the revision it doesn't
know.

Rollback: stop the servers that have this revision, downgrade to
``d708d1f74e10`` with one of their builds, then start the older release. The
downgrade drops the three tables and all beta data in them. Beta data may be
lost at any time, so that loss is accepted.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.mysql import VARBINARY

from omnigent.db.db_models import Uuid16

revision: str = "086cb9e32408"
down_revision: str | None = "d708d1f74e10"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_SQLITE_FAMILY = frozenset({"sqlite", "cloudflare_d1"})


def _binary(max_bytes: int) -> sa.types.TypeEngine[bytes]:
    """A BLOB on PostgreSQL and SQLite, and a VARBINARY of exactly the cap on MySQL.

    The application also checks the cap on every write.
    """
    return sa.LargeBinary().with_variant(VARBINARY(max_bytes), "mysql")


def _sqlite_checks(
    table: str,
    *,
    binary_bytes: dict[str, int],
    uuids: tuple[str, ...],
    integers: tuple[str, ...],
) -> list[sa.CheckConstraint]:
    """CHECKs bounding what SQLite and D1 store, which enforce neither lengths nor types.

    Empty on other databases, which enforce the column types.
    """
    if op.get_bind().dialect.name not in _SQLITE_FAMILY:
        return []
    bounds = [
        *(
            (column, f"length(CAST({column} AS BLOB)) <= {limit}", "bytes")
            for column, limit in binary_bytes.items()
        ),
        *((column, f"length(CAST({column} AS BLOB)) = 16", "uuid") for column in uuids),
        *((column, f"typeof({column}) = 'integer'", "integer") for column in integers),
    ]
    return [
        sa.CheckConstraint(
            f"{column} IS NULL OR {condition}", name=f"ck_{table}_{column}_{suffix}"
        )
        for column, condition, suffix in bounds
    ]


def upgrade() -> None:
    """Create the three beta Factory tables and their indexes."""
    op.create_table(
        "beta_factory_docs",
        # Tenant partition key (0 = default); leads the primary key.
        sa.Column("workspace_id", sa.BigInteger(), nullable=False),
        # The owning project, or a reserved all-zero ID for workspace scope.
        sa.Column("project_id", Uuid16(), nullable=False),
        # Document kind code from the beta kind registry.
        sa.Column("kind", sa.SmallInteger(), nullable=False),
        sa.Column("doc_key", _binary(128), nullable=False),
        # {"v": n, ...} as one storage envelope.
        sa.Column("payload", _binary(16_383), nullable=False),
        sa.Column("updated_at", sa.BigInteger(), nullable=False),
        # Days since the epoch (UTC) to purge after; NULL lives with the project.
        sa.Column("expires_day", sa.Integer(), nullable=True),
        sa.PrimaryKeyConstraint("workspace_id", "project_id", "kind", "doc_key"),
        *_sqlite_checks(
            "beta_factory_docs",
            binary_bytes={"doc_key": 128, "payload": 16_383},
            uuids=("project_id",),
            integers=("workspace_id", "kind", "updated_at", "expires_day"),
        ),
    )
    # The purge job's bounded batches of expired documents, oldest day first.
    op.create_index(
        "ix_beta_factory_docs_expiry",
        "beta_factory_docs",
        ["expires_day", "workspace_id", "project_id", "kind", "doc_key"],
        unique=False,
    )

    op.create_table(
        "beta_factory_events",
        sa.Column("workspace_id", sa.BigInteger(), nullable=False),
        sa.Column("project_id", Uuid16(), nullable=False),
        # Stream code from the beta kind registry.
        sa.Column("stream", sa.SmallInteger(), nullable=False),
        # Days since the epoch (UTC).
        sa.Column("day", sa.Integer(), nullable=False),
        # Time-ordered UUID.
        sa.Column("id", Uuid16(), nullable=False),
        sa.Column("payload", _binary(4_096), nullable=False),
        sa.Column("created_at", sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint("workspace_id", "project_id", "stream", "day", "id"),
        *_sqlite_checks(
            "beta_factory_events",
            binary_bytes={"payload": 4_096},
            uuids=("project_id", "id"),
            integers=("workspace_id", "stream", "day", "created_at"),
        ),
    )
    # The purge job's bounded batches of old days, across projects.
    op.create_index(
        "ix_beta_factory_events_purge",
        "beta_factory_events",
        ["day", "workspace_id", "project_id", "stream", "id"],
        unique=False,
    )

    op.create_table(
        "beta_factory_queue",
        sa.Column("workspace_id", sa.BigInteger(), nullable=False),
        # Queue code from the beta kind registry.
        sa.Column("queue", sa.SmallInteger(), nullable=False),
        sa.Column("id", Uuid16(), nullable=False),
        sa.Column("project_id", Uuid16(), nullable=False),
        # Unix epoch seconds: when the work may run, and until when a worker holds it.
        sa.Column("due_at", sa.BigInteger(), nullable=False),
        sa.Column("lease_until", sa.BigInteger(), nullable=True),
        sa.Column("attempts", sa.SmallInteger(), nullable=False),
        sa.Column("payload", _binary(8_192), nullable=False),
        sa.Column("created_at", sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint("workspace_id", "queue", "id"),
        *_sqlite_checks(
            "beta_factory_queue",
            binary_bytes={"payload": 8_192},
            uuids=("id", "project_id"),
            integers=("workspace_id", "queue", "due_at", "lease_until", "attempts", "created_at"),
        ),
    )
    # A worker's bounded claim of one queue's due rows, earliest first.
    op.create_index(
        "ix_beta_factory_queue_due",
        "beta_factory_queue",
        ["workspace_id", "queue", "due_at", "id"],
        unique=False,
    )


def downgrade() -> None:
    """Drop the three beta Factory tables and all beta data in them."""
    op.drop_index("ix_beta_factory_queue_due", table_name="beta_factory_queue")
    op.drop_table("beta_factory_queue")
    op.drop_index("ix_beta_factory_events_purge", table_name="beta_factory_events")
    op.drop_table("beta_factory_events")
    op.drop_index("ix_beta_factory_docs_expiry", table_name="beta_factory_docs")
    op.drop_table("beta_factory_docs")
