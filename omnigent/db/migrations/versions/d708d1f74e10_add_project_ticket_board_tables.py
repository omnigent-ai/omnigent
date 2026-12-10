"""Add the project ticket board tables.

Revision ID: d708d1f74e10
Revises: 47d3e8fc3e25
Create Date: 2026-11-30 00:00:00.000000

Adds five new tables for the project ticket board:

- ``project_tickets``: a project's tickets, listed newest first overall and per
  board stage.
- ``project_ticket_events``: each ticket's append-only activity, read in order,
  by kind, and by the delivery worker's bounded scan of undelivered events.
- ``project_ticket_sessions``: sessions linked to a ticket in the same project.
- ``project_identities``: a project's named, persistent roles, each with a
  sparse overlay on the project's session defaults. The Lead is the row with a
  reserved id, so the primary key allows one Lead per project.
- ``project_shares``: users a project is shared with, read only by the default
  project access provider. Deployments with their own access control leave it
  empty.

User content (titles, descriptions, labels, activity payloads, role names and
instructions) is a storage envelope in a bounded binary column, so a deployment
can encrypt it later without a schema change. A role's session overrides are
compressed JSON in a bounded binary column, like ``projects.config``. ``workspace_id`` leads every
primary key, there are no foreign keys (schema Rule R032), and no column has a
SQL default. No existing table changes.

Deployment order: the tables are new and nothing reads them until the gated
ticket board ships, and only for owners with the ``factory`` feature on. So this
schema can deploy before that code, and servers from before it keep working. An
older server started after it refuses the revision it doesn't know.

Rollback: stop the servers that have this revision, downgrade to
``47d3e8fc3e25`` with one of their builds, then start the older release. The
downgrade drops the five tables and everything in them, so it is safe only
before the board is turned on for anyone.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.mysql import VARBINARY

from omnigent.db.db_models import Uuid16

revision: str = "d708d1f74e10"
down_revision: str | None = "47d3e8fc3e25"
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
    text_chars: dict[str, int] | None = None,
    binary_bytes: dict[str, int] | None = None,
    uuids: tuple[str, ...] = (),
    integers: tuple[str, ...] = (),
) -> list[sa.CheckConstraint]:
    """CHECKs bounding what SQLite and D1 store, which enforce neither lengths nor types.

    Empty on other databases, which enforce the column types. Strings are capped at
    four bytes per declared character.
    """
    if op.get_bind().dialect.name not in _SQLITE_FAMILY:
        return []
    bounds = [
        *(
            (column, f"length(CAST({column} AS BLOB)) <= {chars * 4}", "bytes")
            for column, chars in (text_chars or {}).items()
        ),
        *(
            (column, f"length(CAST({column} AS BLOB)) <= {limit}", "bytes")
            for column, limit in (binary_bytes or {}).items()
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
    """Create the five project ticket board tables and their indexes."""
    op.create_table(
        "project_tickets",
        # Tenant partition key (0 = default); leads the primary key.
        sa.Column("workspace_id", sa.BigInteger(), nullable=False),
        sa.Column("project_id", Uuid16(), nullable=False),
        sa.Column("id", Uuid16(), nullable=False),
        sa.Column("title", _binary(1_024), nullable=False),
        sa.Column("description", _binary(16_383), nullable=False),
        # An ID from the project's stage list in projects.config.
        sa.Column("stage_id", sa.String(64), nullable=False),
        # The ticket's labels envelope.
        sa.Column("tags", _binary(4_096), nullable=False),
        # Up to 32 related ticket IDs, packed as 16 raw bytes each.
        sa.Column("related_ids", _binary(1_024), nullable=True),
        sa.Column("latest_update", _binary(2_048), nullable=False),
        sa.Column("requested_by", sa.String(256), nullable=True),
        sa.Column("comment_count", sa.Integer(), nullable=False),
        sa.Column("next_event_position", sa.Integer(), nullable=False),
        # Unix epoch seconds.
        sa.Column("created_at", sa.BigInteger(), nullable=False),
        sa.Column("updated_at", sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint("workspace_id", "project_id", "id"),
        *_sqlite_checks(
            "project_tickets",
            text_chars={"stage_id": 64, "requested_by": 256},
            binary_bytes={
                "title": 1_024,
                "description": 16_383,
                "tags": 4_096,
                "related_ids": 1_024,
                "latest_update": 2_048,
            },
            uuids=("project_id", "id"),
            integers=(
                "workspace_id",
                "comment_count",
                "next_event_position",
                "created_at",
                "updated_at",
            ),
        ),
    )
    # A project's tickets, newest first.
    op.create_index(
        "ix_project_tickets_created",
        "project_tickets",
        ["workspace_id", "project_id", "created_at", "id"],
        unique=False,
    )
    # One board column: a project's tickets in one stage, newest first.
    op.create_index(
        "ix_project_tickets_stage",
        "project_tickets",
        ["workspace_id", "project_id", "stage_id", "created_at", "id"],
        unique=False,
    )

    op.create_table(
        "project_ticket_events",
        sa.Column("workspace_id", sa.BigInteger(), nullable=False),
        sa.Column("project_id", Uuid16(), nullable=False),
        sa.Column("ticket_id", Uuid16(), nullable=False),
        sa.Column("id", Uuid16(), nullable=False),
        # The event's order within its ticket, from 0.
        sa.Column("position", sa.Integer(), nullable=False),
        # Event kind code, owned by the ticket store.
        sa.Column("kind", sa.SmallInteger(), nullable=False),
        # The person, session and agent that acted; NULL where not applicable.
        sa.Column("user_id", sa.String(128), nullable=True),
        sa.Column("session_id", Uuid16(), nullable=True),
        sa.Column("agent_id", Uuid16(), nullable=True),
        sa.Column("payload", _binary(16_383), nullable=False),
        sa.Column("created_at", sa.BigInteger(), nullable=False),
        # Delivery state code; the only column updated after insert.
        sa.Column("notification_state", sa.SmallInteger(), nullable=False),
        sa.PrimaryKeyConstraint("workspace_id", "project_id", "ticket_id", "id"),
        *_sqlite_checks(
            "project_ticket_events",
            text_chars={"user_id": 128},
            binary_bytes={"payload": 16_383},
            uuids=("project_id", "ticket_id", "id", "session_id", "agent_id"),
            integers=("workspace_id", "position", "kind", "created_at", "notification_state"),
        ),
    )
    # A ticket's activity in order.
    op.create_index(
        "ix_project_ticket_events_position",
        "project_ticket_events",
        ["workspace_id", "project_id", "ticket_id", "position", "id"],
        unique=False,
    )
    # A ticket's latest event of one kind.
    op.create_index(
        "ix_project_ticket_events_kind",
        "project_ticket_events",
        ["workspace_id", "project_id", "ticket_id", "kind", "position", "id"],
        unique=False,
    )
    # The delivery worker's bounded page of undelivered events, across workspaces.
    op.create_index(
        "ix_project_ticket_events_notification",
        "project_ticket_events",
        ["notification_state", "workspace_id", "project_id", "ticket_id", "position", "id"],
        unique=False,
    )

    op.create_table(
        "project_ticket_sessions",
        sa.Column("workspace_id", sa.BigInteger(), nullable=False),
        sa.Column("project_id", Uuid16(), nullable=False),
        sa.Column("ticket_id", Uuid16(), nullable=False),
        sa.Column("session_id", Uuid16(), nullable=False),
        # What the session contributes to the ticket.
        sa.Column("involvement", _binary(2_048), nullable=True),
        sa.Column("created_at", sa.BigInteger(), nullable=False),
        # Per-ticket reads page through this primary-key prefix.
        sa.PrimaryKeyConstraint("workspace_id", "project_id", "ticket_id", "session_id"),
        *_sqlite_checks(
            "project_ticket_sessions",
            binary_bytes={"involvement": 2_048},
            uuids=("project_id", "ticket_id", "session_id"),
            integers=("workspace_id", "created_at"),
        ),
    )

    op.create_table(
        "project_identities",
        sa.Column("workspace_id", sa.BigInteger(), nullable=False),
        sa.Column("project_id", Uuid16(), nullable=False),
        sa.Column("id", Uuid16(), nullable=False),
        sa.Column("name", _binary(1_024), nullable=False),
        sa.Column("instructions", _binary(16_383), nullable=False),
        # Compressed sparse JSON overlay on projects.config for this role's
        # sessions; NULL inherits every project default.
        sa.Column("session_overrides", _binary(16_383), nullable=True),
        # The one session currently working as this role.
        sa.Column("active_session_id", Uuid16(), nullable=True),
        # NULL for a role the owner made, which agents may not edit.
        sa.Column("created_by_session_id", Uuid16(), nullable=True),
        sa.Column("created_at", sa.BigInteger(), nullable=False),
        sa.Column("updated_at", sa.BigInteger(), nullable=True),
        sa.PrimaryKeyConstraint("workspace_id", "project_id", "id"),
        *_sqlite_checks(
            "project_identities",
            binary_bytes={"name": 1_024, "instructions": 16_383, "session_overrides": 16_383},
            uuids=("project_id", "id", "active_session_id", "created_by_session_id"),
            integers=("workspace_id", "created_at", "updated_at"),
        ),
    )
    # A project's roles in creation order.
    op.create_index(
        "ix_project_identities_created",
        "project_identities",
        ["workspace_id", "project_id", "created_at", "id"],
        unique=False,
    )

    op.create_table(
        "project_shares",
        sa.Column("workspace_id", sa.BigInteger(), nullable=False),
        sa.Column("project_id", Uuid16(), nullable=False),
        # String(128) matches session_permissions.user_id.
        sa.Column("user_id", sa.String(128), nullable=False),
        # Permission level code, owned by the access provider; never the owner's.
        sa.Column("level", sa.SmallInteger(), nullable=False),
        sa.Column("created_at", sa.BigInteger(), nullable=False),
        sa.Column("created_by", sa.String(128), nullable=True),
        sa.PrimaryKeyConstraint("workspace_id", "project_id", "user_id"),
        *_sqlite_checks(
            "project_shares",
            text_chars={"user_id": 128, "created_by": 128},
            uuids=("project_id",),
            integers=("workspace_id", "level", "created_at"),
        ),
    )
    # The projects shared with one user, for "shared with me" pages.
    op.create_index(
        "ix_project_shares_user",
        "project_shares",
        ["workspace_id", "user_id", "project_id"],
        unique=False,
    )


def downgrade() -> None:
    """Drop the five project ticket board tables and everything in them."""
    op.drop_index("ix_project_shares_user", table_name="project_shares")
    op.drop_table("project_shares")
    op.drop_index("ix_project_identities_created", table_name="project_identities")
    op.drop_table("project_identities")
    op.drop_table("project_ticket_sessions")
    op.drop_index("ix_project_ticket_events_notification", table_name="project_ticket_events")
    op.drop_index("ix_project_ticket_events_kind", table_name="project_ticket_events")
    op.drop_index("ix_project_ticket_events_position", table_name="project_ticket_events")
    op.drop_table("project_ticket_events")
    op.drop_index("ix_project_tickets_stage", table_name="project_tickets")
    op.drop_index("ix_project_tickets_created", table_name="project_tickets")
    op.drop_table("project_tickets")
