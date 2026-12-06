"""Add the A2UI surface registry.

Revision ID: a21c0e5f7a01
Revises: 7a1d9c4e82b6

Adds ``a2ui_surfaces``: one row per A2UI surface instance a session renders,
holding its revision, the state the server validates the next batch against,
and recent operation ids for retries. The transcript's
``a2ui_surface_mutation`` items stay the record clients draw from. Adds
``a2ui_session_heads``: one row per session that renders, locked by each batch
so a session's surface writes run one at a time across replicas, holding the
session's per-minute change window.

``workspace_id`` leads the primary key, there are no foreign keys (Rule R032)
and no SQL defaults. Every binary value is capped at 16,383 bytes.

``conversation_items.type`` loses its CHECK, so code 12 (the
``a2ui_surface_mutation`` item type), and any item type after it, needs no
migration. Dropping a CHECK is a metadata change on PostgreSQL, MySQL and
CockroachDB; SQLite rebuilds the table. Split conversation databases are never
migrated, so A2UI stays off on a server that has one.

Capacity: on SQLite and D1, dropping the CHECK rebuilds ``conversation_items``,
copying every row into a new table and rebuilding its indexes, whether or not
A2UI is on. It needs free disk about the table's size and blocks writes while it
copies, so on a large database run it in a maintenance window. D1 runs the
rebuild's statements one at a time, so one can stop part way. A rerun drops the
partial copy left by a rebuild that stopped before dropping the table. If the
table is gone, a rerun refuses: rename ``_alembic_tmp_conversation_items``, the
complete copy, to ``conversation_items`` and create the indexes the previous
revision gives that table, then rerun. A rebuild that stopped after the rename
can leave indexes missing in the same way. The downgrade's
CHECK restore rebuilds it again on SQLite; on PostgreSQL it validates every row
under an ACCESS EXCLUSIVE lock, and on MySQL it copies the table.

Deployment order: run this migration first. It is additive, and servers
already running never write code 12, so it can ship before the release that
renders A2UI surfaces; as after any migration, a build from before it won't
start against the migrated database. Then deploy the A2UI release to every
server sharing the database, and only then turn its ``a2ui`` feature on.

Rollback: a release that can't decode code 12 fails to open any session holding
an A2UI item, even with ``a2ui`` off. Before running one, turn ``a2ui`` off and
purge each session that rendered a surface: while ``ROLLBACK_SESSIONS`` returns
rows, run ``ROLLBACK_PURGE`` for each with its ``workspace_id`` and
``conversation_id``. That deletes the session's items of type 12 and later
through ``ix_conversation_items_conv_type_position``, then its registry rows and
its waiters and actions (from ``a21c0e5f7a02``), its heads row last, so an
interrupted purge resumes. Then do the same while ``ROLLBACK_COPIED_SESSIONS``
returns rows: forks and side chats copy a session's items but have no heads
row, and only a scan of ``conversation_items`` finds them. Clearing the registry
matters too: a later roll-forward would otherwise list live surfaces whose items
are gone, holding their ids and the open-surface quota. Going back to a build
from before this migration also needs this downgrade, which refuses while an
item of type 12 or later remains, then drops both tables and restores the CHECK
on codes 1-11.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.mysql import VARBINARY, VARCHAR

from omnigent.db.db_models import Uuid16

revision: str = "a21c0e5f7a01"
down_revision: str | Sequence[str] | None = "7a1d9c4e82b6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_SQLITE_FAMILY = frozenset({"sqlite", "cloudflare_d1"})
_POSTGRES_FAMILY = frozenset({"postgresql", "cockroachdb"})
_ITEM_TYPE_CHECK = "ck_conversation_items_type"
# The copy a SQLite-family batch rebuild fills before it replaces the table.
_REBUILD_COPY = "_alembic_tmp_conversation_items"
_A2UI_ITEM_TYPE = 12
# The rollback purge (see Rollback): sessions to purge, a few at a time, and the
# statements that purge one, bound to its workspace_id and conversation_id.
ROLLBACK_SESSIONS = "SELECT workspace_id, conversation_id FROM a2ui_session_heads LIMIT 100"
ROLLBACK_COPIED_SESSIONS = (
    "SELECT DISTINCT workspace_id, conversation_id FROM conversation_items"
    f" WHERE type >= {_A2UI_ITEM_TYPE} LIMIT 100"
)
_ONE_SESSION = "workspace_id = :workspace_id AND conversation_id = :conversation_id"
ROLLBACK_PURGE = (
    f"DELETE FROM conversation_items WHERE {_ONE_SESSION} AND type >= {_A2UI_ITEM_TYPE}",
    f"DELETE FROM a2ui_surfaces WHERE {_ONE_SESSION}",
    # The action ledger, which a21c0e5f7a02 adds in the same release.
    f"DELETE FROM a2ui_waiters WHERE {_ONE_SESSION}",
    f"DELETE FROM a2ui_actions WHERE {_ONE_SESSION}",
    f"DELETE FROM a2ui_session_heads WHERE {_ONE_SESSION}",
)
_ITEMS = sa.table("conversation_items", sa.column("type"))
# No index leads with type: this reads until it finds one, at worst the whole table,
# which restoring the CHECK reads anyway.
_NEWER_ITEM_EXISTS = sa.select(_ITEMS.c.type).where(_ITEMS.c.type >= _A2UI_ITEM_TYPE).limit(1)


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


def _item_types_batch() -> Any:
    """A batch on ``conversation_items``: SQLite rebuilds it, others alter in place."""
    sqlite = op.get_bind().dialect.name in _SQLITE_FAMILY
    return op.batch_alter_table("conversation_items", recreate="always" if sqlite else "auto")


def _item_type_condition(max_code: int) -> str:
    return f"type IN ({', '.join(str(code) for code in range(1, max_code + 1))})"


def _drop_item_type_check() -> None:
    """Drop the CHECK, which a rerun of an interrupted upgrade may find already gone."""
    if op.get_context().dialect.name in _POSTGRES_FAMILY:
        # IF EXISTS, not reflection, which could miss the CHECK and skip the drop.
        op.execute(f"ALTER TABLE conversation_items DROP CONSTRAINT IF EXISTS {_ITEM_TYPE_CHECK}")
        return
    # MySQL commits each DDL statement, and D1 each request, so a rerun may follow a
    # drop that landed; reflection there reads the table's own definition. A D1
    # rebuild that stopped part way is undone first (see _undo_partial_rebuild).
    if _has_item_type_check():
        with _item_types_batch() as batch:
            batch.drop_constraint(_ITEM_TYPE_CHECK, type_="check")


def _restore_item_type_check(max_code: int) -> None:
    """Restore the CHECK; PostgreSQL's transactional DDL never leaves it half-restored."""
    if op.get_context().dialect.name not in _POSTGRES_FAMILY and _has_item_type_check():
        return
    with _item_types_batch() as batch:
        batch.create_check_constraint(_ITEM_TYPE_CHECK, _item_type_condition(max_code))


def _undo_partial_rebuild() -> None:
    """Clear what a stopped SQLite-family rebuild of ``conversation_items`` left.

    Copying ends with dropping the table and renaming the copy into its place.
    Before the drop the table is intact, so the partial copy is discarded; after
    it, the copy is the only data, so the rerun refuses rather than guess.
    """
    if op.get_context().dialect.name not in _SQLITE_FAMILY or not _has_table(_REBUILD_COPY):
        return
    if not _has_table("conversation_items"):
        raise RuntimeError(
            f"An earlier run stopped while rebuilding conversation_items: rename {_REBUILD_COPY}"
            " to conversation_items and recreate its indexes, then rerun; see this migration's"
            " capacity notes"
        )
    op.drop_table(_REBUILD_COPY)


def _offline() -> bool:
    """Whether this run writes SQL instead of executing it."""
    return bool(op.get_context().as_sql)


def _has_table(table: str) -> bool:
    """Whether ``table`` exists; offline SQL assumes the schema this revision starts from."""
    return not _offline() and sa.inspect(op.get_bind()).has_table(table)


def _has_index(table: str, index: str) -> bool:
    return _has_table(table) and index in {
        found["name"] for found in sa.inspect(op.get_bind()).get_indexes(table)
    }


def _has_item_type_check() -> bool:
    return _offline() or _ITEM_TYPE_CHECK in {
        check["name"]
        for check in sa.inspect(op.get_bind()).get_check_constraints("conversation_items")
    }


def _publish_earlier_schema_changes() -> None:
    """Commit pending schema changes on CockroachDB, which can't drop a check it is adding.

    Offline SQL has no connection to commit, so a generated script keeps one transaction.
    """
    if _offline():
        return
    bind = op.get_bind()
    if bind.dialect.name == "cockroachdb":
        bind.commit()
        bind.execute(sa.text("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE"))


def upgrade() -> None:
    """Create the surface registry, its index and the session heads; drop the type CHECK."""
    # An upgrade that also runs the migration adding the check holds it unpublished.
    _publish_earlier_schema_changes()
    _undo_partial_rebuild()
    # MySQL commits each statement, so a rerun after an interruption skips what's done.
    _drop_item_type_check()
    if not _has_table("a2ui_session_heads"):
        _create_session_heads()
    if not _has_table("a2ui_surfaces"):
        _create_surfaces()
    if not _has_index("a2ui_surfaces", "ix_a2ui_surfaces_status"):
        _create_surfaces_index()


def _create_session_heads() -> None:
    op.create_table(
        "a2ui_session_heads",
        # Tenant partition key (0 = default); leads the primary key.
        sa.Column("workspace_id", sa.BigInteger(), nullable=False),
        sa.Column("conversation_id", Uuid16(), nullable=False),
        # Unix epoch seconds.
        sa.Column("created_at", sa.BigInteger(), nullable=False),
        # JSON envelope.
        sa.Column("recent_mutation_times", _binary(2_048), nullable=False),
        sa.PrimaryKeyConstraint("workspace_id", "conversation_id"),
        *_sqlite_checks(
            "a2ui_session_heads",
            text_chars={},
            binary_bytes={"recent_mutation_times": 2_048},
            uuids=("conversation_id",),
            integers=("workspace_id", "created_at"),
        ),
    )


def _create_surfaces() -> None:
    op.create_table(
        "a2ui_surfaces",
        # Tenant partition key (0 = default); leads the primary key.
        sa.Column("workspace_id", sa.BigInteger(), nullable=False),
        sa.Column("conversation_id", Uuid16(), nullable=False),
        sa.Column("instance_id", Uuid16(), nullable=False),
        # Exact comparison on MySQL, whose default collation ignores case and accents.
        sa.Column(
            "surface_id",
            sa.String(128).with_variant(
                VARCHAR(128, charset="utf8mb4", collation="utf8mb4_0900_bin"), "mysql"
            ),
            nullable=False,
        ),
        # live (1) or closed (2); no CHECK, so a new status needs no migration.
        sa.Column("status", sa.SmallInteger(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("committed_revision", sa.Integer(), nullable=False),
        # tool (1) or mcp (2).
        sa.Column("producer_kind", sa.SmallInteger(), nullable=False),
        sa.Column("producer_name", sa.String(128), nullable=False),
        # Text envelope: producer text, encrypted with the state when a cipher is set.
        # The createSurface title, else the surface id, so never NULL.
        sa.Column("title", _binary(1_024), nullable=False),
        sa.Column("anchor_item_id", Uuid16(), nullable=True),
        # JSON envelopes.
        sa.Column("state", _binary(16_383), nullable=False),
        sa.Column("committed_state", _binary(16_383), nullable=True),
        sa.Column("op_ids", _binary(16_383), nullable=False),
        # Unix epoch seconds.
        sa.Column("pending_since", sa.BigInteger(), nullable=True),
        sa.Column("created_at", sa.BigInteger(), nullable=False),
        sa.Column("closed_at", sa.BigInteger(), nullable=True),
        sa.PrimaryKeyConstraint("workspace_id", "conversation_id", "instance_id"),
        *_sqlite_checks(
            "a2ui_surfaces",
            text_chars={"surface_id": 128, "producer_name": 128},
            binary_bytes={
                "title": 1_024,
                "state": 16_383,
                "committed_state": 16_383,
                "op_ids": 16_383,
            },
            uuids=("conversation_id", "instance_id", "anchor_item_id"),
            integers=(
                "workspace_id",
                "status",
                "revision",
                "committed_revision",
                "producer_kind",
                "pending_since",
                "created_at",
                "closed_at",
            ),
        ),
    )


def _create_surfaces_index() -> None:
    # A session's live surfaces, and its recently closed ones for the rate cap.
    op.create_index(
        "ix_a2ui_surfaces_status",
        "a2ui_surfaces",
        ["workspace_id", "conversation_id", "status", "closed_at", "instance_id"],
        unique=False,
    )


def downgrade() -> None:
    """Drop the surface registry and the heads, and restore the type CHECK.

    Refuses while an item of type 12 or later remains: older releases can't read
    one, and the restored CHECK would refuse it.
    """
    if _offline():
        raise RuntimeError("Downgrade requires a live connection to check for A2UI items")
    _undo_partial_rebuild()
    if op.get_bind().execute(_NEWER_ITEM_EXISTS).first():
        raise RuntimeError(
            f"Delete the conversation items with type >= {_A2UI_ITEM_TYPE} before downgrading;"
            " see this migration's rollback notes"
        )
    # A round trip in one transaction would otherwise add a check it is still dropping.
    _publish_earlier_schema_changes()
    if _has_index("a2ui_surfaces", "ix_a2ui_surfaces_status"):
        op.drop_index("ix_a2ui_surfaces_status", table_name="a2ui_surfaces")
    for table in ("a2ui_surfaces", "a2ui_session_heads"):
        if _has_table(table):
            op.drop_table(table)
    _restore_item_type_check(_A2UI_ITEM_TYPE - 1)
