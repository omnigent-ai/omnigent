"""Add bounded, enveloped file-comment replies.

Revision ID: 4d8e2b7f1a63
Revises: 2f989bb985f7

Deploy schema before reply writers. Running older processes ignore this additive
table, but this revision is the binary rollback floor: older binaries refuse
unknown revisions at startup (omnigent.db.utils). Stop reply writers and downgrade
schema to 2f989bb985f7 with this build before starting an older binary. Downgrade
drops all replies; export any needed data first.

The body is an encryption-capable envelope, including framing and metadata,
bounded to 16,383 stored bytes. The new table has no defaults or foreign keys.
Parent comments carry reply_count and latest-author metadata, maintained under
the parent lock so listings and cap checks never scan a whole thread. The count
on this existing table defaults to zero for legacy writers and rows.
The primary-key prefix supports thread/conversation cleanup; the thread index
supports (created_at, id) pagination. Author indexes on replies and on comment
summaries bound identity remapping. SQLite/D1 CHECKs enforce types and bounds.
Each direction inspects every object, so committed but unstamped DDL can be retried.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.mysql import VARBINARY

from omnigent.db.db_models import Uuid16

revision: str = "4d8e2b7f1a63"
down_revision: str | None = "2f989bb985f7"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def _binary(length: int) -> sa.types.TypeEngine[bytes]:
    """Stored type of the model's ``EnvelopedText``, frozen for this revision."""
    return sa.LargeBinary().with_variant(VARBINARY(length), "mysql")


_INDEXES = (
    (
        "comment_replies",
        "ix_comment_replies_thread",
        ["workspace_id", "conversation_id", "comment_id", "created_at", "id"],
    ),
    (
        "comment_replies",
        "ix_comment_replies_author",
        ["workspace_id", "created_by", "conversation_id", "comment_id", "id"],
    ),
    (
        "comments",
        "ix_comments_last_reply_author",
        ["workspace_id", "last_reply_created_by", "conversation_id", "id"],
    ),
)
# Summary column -> (CHECK name, SQLite/D1 only) pairs, in creation order.
_SUMMARY_CHECKS = {
    "reply_count": (
        ("ck_comments_reply_count", False),
        ("ck_comments_reply_count_integer", True),
    ),
    "last_reply_author_kind": (("ck_comments_last_reply_author_kind", False),),
    "last_reply_created_by": (("ck_comments_last_reply_created_by_bytes", True),),
    "last_reply_created_at": (("ck_comments_last_reply_created_at_integer", True),),
}


def _comment_columns() -> set[str]:
    return {column["name"] for column in sa.inspect(op.get_bind()).get_columns("comments")}


def upgrade() -> None:
    """Create replies and initialize summaries on existing comments."""
    sqlite_family = op.get_bind().dialect.name in ("sqlite", "cloudflare_d1")
    count_checks = [
        sa.CheckConstraint(
            "reply_count >= 0 AND reply_count <= 32767", name="ck_comments_reply_count"
        )
    ]
    identity_checks = []
    timestamp_checks = []
    if sqlite_family:
        count_checks.append(
            sa.CheckConstraint(
                "typeof(reply_count) = 'integer'", name="ck_comments_reply_count_integer"
            )
        )
        identity_checks.append(
            sa.CheckConstraint(
                "last_reply_created_by IS NULL OR "
                "length(CAST(last_reply_created_by AS BLOB)) <= 512",
                name="ck_comments_last_reply_created_by_bytes",
            )
        )
        timestamp_checks.append(
            sa.CheckConstraint(
                "last_reply_created_at IS NULL OR typeof(last_reply_created_at) = 'integer'",
                name="ck_comments_last_reply_created_at_integer",
            )
        )
    summary_columns = [
        sa.Column(
            "reply_count", sa.SmallInteger(), *count_checks, nullable=False, server_default="0"
        ),
        sa.Column(
            "last_reply_author_kind",
            sa.SmallInteger(),
            sa.CheckConstraint(
                "last_reply_author_kind IS NULL OR last_reply_author_kind IN (1, 2)",
                name="ck_comments_last_reply_author_kind",
            ),
            nullable=True,
        ),
        sa.Column("last_reply_created_by", sa.String(128), *identity_checks, nullable=True),
        sa.Column("last_reply_created_at", sa.BigInteger(), *timestamp_checks, nullable=True),
    ]
    present = _comment_columns()
    for column in summary_columns:
        if column.name not in present:
            op.add_column("comments", column)
    constraints = [
        sa.CheckConstraint("author_kind IN (1, 2)", name="ck_comment_replies_author_kind")
    ]
    if op.get_bind().dialect.name in ("sqlite", "cloudflare_d1"):
        constraints.extend(
            [
                sa.CheckConstraint(
                    "typeof(workspace_id) = 'integer'",
                    name="ck_comment_replies_workspace_id_integer",
                ),
                sa.CheckConstraint(
                    "typeof(conversation_id) = 'blob' AND length(conversation_id) = 16",
                    name="ck_comment_replies_conversation_id_bytes",
                ),
                sa.CheckConstraint(
                    "typeof(comment_id) = 'blob' AND length(comment_id) = 16",
                    name="ck_comment_replies_comment_id_bytes",
                ),
                sa.CheckConstraint(
                    "typeof(id) = 'blob' AND length(id) = 16", name="ck_comment_replies_id_bytes"
                ),
                sa.CheckConstraint(
                    "typeof(body) = 'blob' AND length(body) <= 16383",
                    name="ck_comment_replies_body_bytes",
                ),
                sa.CheckConstraint(
                    "created_by IS NULL OR (typeof(created_by) = 'text' "
                    "AND length(CAST(created_by AS BLOB)) <= 512)",
                    name="ck_comment_replies_created_by_bytes",
                ),
                sa.CheckConstraint(
                    "typeof(created_at) = 'integer'", name="ck_comment_replies_created_at_integer"
                ),
            ]
        )
    if not sa.inspect(op.get_bind()).has_table("comment_replies"):
        _create_replies_table(constraints)
    for table, name, columns in _INDEXES:
        if not sa.inspect(op.get_bind()).has_index(table, name):
            op.create_index(name, table, columns)


def _create_replies_table(constraints: list[sa.CheckConstraint]) -> None:
    op.create_table(
        "comment_replies",
        sa.Column("workspace_id", sa.BigInteger(), nullable=False),
        sa.Column("conversation_id", Uuid16(), nullable=False),
        sa.Column("comment_id", Uuid16(), nullable=False),
        sa.Column("id", Uuid16(), nullable=False),
        sa.Column("author_kind", sa.SmallInteger(), nullable=False),
        sa.Column("body", _binary(16_383), nullable=False),
        sa.Column("created_by", sa.String(128), nullable=True),
        sa.Column("created_at", sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint("workspace_id", "conversation_id", "comment_id", "id"),
        *constraints,
    )


def downgrade() -> None:
    """Drop replies after all reply writers have stopped; each step skips absent objects."""
    bind = op.get_bind()
    sqlite_family = bind.dialect.name in ("sqlite", "cloudflare_d1")
    if bind.dialect.name == "sqlite" and not getattr(
        bind.connection.driver_connection, "in_transaction", False
    ):
        # Keep every drop, the batch table rebuild and the version stamp in one transaction.
        bind.exec_driver_sql("BEGIN")
    for table, name, _columns in reversed(_INDEXES):
        inspector = sa.inspect(bind)
        if inspector.has_table(table) and inspector.has_index(table, name):
            op.drop_index(name, table_name=table)
    if sa.inspect(bind).has_table("comment_replies"):
        op.drop_table("comment_replies")
    present = _comment_columns()
    dropped = [name for name in _SUMMARY_CHECKS if name in present]
    if not dropped:
        return
    with op.batch_alter_table("comments") as batch:
        for column in dropped:
            for check, sqlite_only in _SUMMARY_CHECKS[column]:
                if sqlite_family or not sqlite_only:
                    batch.drop_constraint(check, type_="check")
        for column in reversed(dropped):
            batch.drop_column(column)
