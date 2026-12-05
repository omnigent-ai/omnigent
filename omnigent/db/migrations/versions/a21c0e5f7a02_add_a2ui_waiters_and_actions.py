"""Add the A2UI waiter and action ledger.

Revision ID: a21c0e5f7a02
Revises: a21c0e5f7a01

Adds ``a2ui_waiters``, one row per ``wait=true`` render waiting for the user's
first action on its surfaces, and ``a2ui_actions``, the ledger of user actions
on surfaces keyed by the client's ``action_id``. An action moves from accepted
to claimed (as a tool result or a message) to delivered; an undelivered claim
past ``claim_expires_at`` is recovered by a server sweep.

``workspace_id`` leads each primary key, there are no foreign keys (Rule R032)
and no SQL defaults. Every binary value is capped below 16,384 bytes. The
recovery index leads with ``claim_expires_at`` because the sweep runs across
sessions; delivered actions clear it, so the sweep scans only due rows.

Additive and unused by earlier releases, so this schema can ship before the
application code that reads it. Downgrade drops both tables and every waiter
and action row. It refuses first, as the registry downgrade it leads to does,
while a conversation item of type 12 or later remains: follow
``a21c0e5f7a01``'s rollback notes, so a refusal there can't come after this
downgrade already dropped the ledger.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.mysql import VARBINARY
from sqlalchemy.dialects.mysql import VARCHAR as MySQLVarchar

from omnigent.db.db_models import Uuid16

revision: str = "a21c0e5f7a02"
down_revision: str | Sequence[str] | None = "a21c0e5f7a01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_SQLITE_FAMILY = frozenset({"sqlite", "cloudflare_d1"})
# The first A2UI conversation item type; the registry downgrade refuses while one remains.
_A2UI_ITEM_TYPE = 12
_ITEMS = sa.table("conversation_items", sa.column("type"))
_NEWER_ITEM_EXISTS = sa.select(_ITEMS.c.type).where(_ITEMS.c.type >= _A2UI_ITEM_TYPE).limit(1)


def _exact_name() -> sa.types.TypeEngine[str]:
    """A 128-character identifier compared exactly, also on MySQL."""
    return sa.String(128).with_variant(
        MySQLVarchar(128, charset="utf8mb4", collation="utf8mb4_0900_bin"), "mysql"
    )


def _binary(max_bytes: int) -> sa.types.TypeEngine[bytes]:
    """A BLOB on PostgreSQL and SQLite, and a VARBINARY of exactly the cap on MySQL.

    The application also checks the cap on every write.
    """
    return sa.LargeBinary().with_variant(VARBINARY(max_bytes), "mysql")


def _sqlite_checks(
    table: str,
    *,
    text_chars: dict[str, int],
    binary_bytes: dict[str, int],
    uuids: tuple[str, ...],
    integers: tuple[str, ...],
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
            for column, chars in text_chars.items()
        ),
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


def _offline() -> bool:
    return bool(op.get_context().as_sql)


def _has_table(table: str) -> bool:
    """Whether ``table`` exists; offline SQL assumes the schema this revision starts from."""
    return not _offline() and sa.inspect(op.get_bind()).has_table(table)


def _has_index(table: str, index: str) -> bool:
    return _has_table(table) and index in {
        found["name"] for found in sa.inspect(op.get_bind()).get_indexes(table)
    }


# Each index as (table, name, columns), in creation order.
_INDEXES = (
    # A session's open waiters, oldest first, for the first action on their surfaces.
    (
        "a2ui_waiters",
        "ix_a2ui_waiters_status",
        ["workspace_id", "conversation_id", "status", "created_at", "waiter_id"],
    ),
    # Across sessions, the open waiters that expired, for the sweep to close.
    (
        "a2ui_waiters",
        "ix_a2ui_waiters_expiry",
        ["status", "expires_at", "workspace_id", "conversation_id", "waiter_id"],
    ),
    # An instance's actions: the cursor, and the buttons consumed at a revision.
    (
        "a2ui_actions",
        "ix_a2ui_actions_instance",
        [
            "workspace_id",
            "conversation_id",
            "instance_id",
            "revision",
            "component_id",
            "action_id",
        ],
    ),
    # Across sessions, the undelivered claims due for recovery, soonest first.
    (
        "a2ui_actions",
        "ix_a2ui_actions_due",
        ["claim_expires_at", "workspace_id", "conversation_id", "action_id"],
    ),
)


def upgrade() -> None:
    """Create the waiter and action tables and their indexes.

    MySQL commits each statement, so a rerun after an interruption skips what's done.
    """
    for table, create in (("a2ui_waiters", _create_waiters), ("a2ui_actions", _create_actions)):
        if not _has_table(table):
            create()
    for table, index, columns in _INDEXES:
        if not _has_index(table, index):
            op.create_index(index, table, columns, unique=False)


def _create_waiters() -> None:
    op.create_table(
        "a2ui_waiters",
        # Tenant partition key (0 = default); leads the primary key.
        sa.Column("workspace_id", sa.BigInteger(), nullable=False),
        sa.Column("conversation_id", Uuid16(), nullable=False),
        sa.Column("waiter_id", Uuid16(), nullable=False),
        # JSON envelope of the surface instance ids.
        sa.Column("instance_ids", _binary(2_048), nullable=False),
        # open (1), claimed (2) or closed (3); no CHECK, so a new status needs no migration.
        sa.Column("status", sa.SmallInteger(), nullable=False),
        sa.Column("action_id", Uuid16(), nullable=True),
        # Unix epoch seconds.
        sa.Column("expires_at", sa.BigInteger(), nullable=False),
        sa.Column("created_at", sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint("workspace_id", "conversation_id", "waiter_id"),
        *_sqlite_checks(
            "a2ui_waiters",
            text_chars={},
            binary_bytes={"instance_ids": 2_048},
            uuids=("conversation_id", "waiter_id", "action_id"),
            integers=("workspace_id", "status", "expires_at", "created_at"),
        ),
    )


def _create_actions() -> None:
    op.create_table(
        "a2ui_actions",
        # Tenant partition key (0 = default); leads the primary key.
        sa.Column("workspace_id", sa.BigInteger(), nullable=False),
        sa.Column("conversation_id", Uuid16(), nullable=False),
        sa.Column("action_id", Uuid16(), nullable=False),
        sa.Column("instance_id", Uuid16(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("component_id", _exact_name(), nullable=False),
        sa.Column("name", _exact_name(), nullable=False),
        # JSON envelope of the submitted context.
        sa.Column("payload", _binary(16_383), nullable=False),
        # JSON envelope of the producer's field labels at that revision.
        sa.Column("field_labels", _binary(8_192), nullable=False),
        sa.Column("submitted_by", sa.String(128), nullable=True),
        # accepted (1), claimed (2), delivered (3) or undeliverable (4).
        sa.Column("status", sa.SmallInteger(), nullable=False),
        # tool_result (1) or message (2).
        sa.Column("delivery", sa.SmallInteger(), nullable=False),
        sa.Column("may_duplicate", sa.Boolean(), nullable=False),
        # Failed message posts so far, for the retry backoff.
        sa.Column("failed_deliveries", sa.Integer(), nullable=False),
        # Unix epoch seconds; cleared once delivered or undeliverable.
        sa.Column("claim_expires_at", sa.BigInteger(), nullable=True),
        # The claim's fencing token, bumped on every change of claim.
        sa.Column("lease", sa.Integer(), nullable=False),
        sa.Column("waiter_id", Uuid16(), nullable=True),
        # Actions accepted on the instance, this one included.
        sa.Column("action_cursor", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.BigInteger(), nullable=False),
        sa.Column("delivered_at", sa.BigInteger(), nullable=True),
        sa.PrimaryKeyConstraint("workspace_id", "conversation_id", "action_id"),
        *_sqlite_checks(
            "a2ui_actions",
            text_chars={"component_id": 128, "name": 128, "submitted_by": 128},
            binary_bytes={"payload": 16_383, "field_labels": 8_192},
            uuids=("conversation_id", "action_id", "instance_id", "waiter_id"),
            integers=(
                "workspace_id",
                "revision",
                "status",
                "delivery",
                "failed_deliveries",
                "claim_expires_at",
                "lease",
                "action_cursor",
                "created_at",
                "delivered_at",
            ),
        ),
    )


def downgrade() -> None:
    """Drop the action and waiter tables with their rows; a rerun skips what's gone.

    Refuses, before any change, while an item of type 12 or later remains.
    """
    if _offline():
        raise RuntimeError("Downgrade requires a live connection to check for A2UI items")
    if op.get_bind().execute(_NEWER_ITEM_EXISTS).first():
        raise RuntimeError(
            f"Delete the conversation items with type >= {_A2UI_ITEM_TYPE} before downgrading;"
            " see a21c0e5f7a01's rollback notes"
        )
    for table, index, _ in reversed(_INDEXES):
        if _has_index(table, index):
            op.drop_index(index, table_name=table)
    for table in ("a2ui_actions", "a2ui_waiters"):
        if _has_table(table):
            op.drop_table(table)
