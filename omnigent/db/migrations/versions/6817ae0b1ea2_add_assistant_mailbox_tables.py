"""add the assistant mailbox tables

Revision ID: 6817ae0b1ea2
Revises: 4e9b1d7a3c52
Create Date: 2026-12-04 00:00:00.000000

Adds a person's assistant mailbox, which holds everything addressed to their
assistant that isn't the person:

- ``assistant_mailboxes``: one row per owner, with the counter that numbers the
  owner's rows (``next_seq``) and the doorbell's state. The sweeper finds rows by
  ``ring_due_at``.
- ``assistant_mail``: the rows themselves, keyed by owner and ``seq``. What a row
  says is one storage envelope (compressed JSON behind a two-byte header naming it
  plaintext or ciphertext) in a bounded binary column; the other columns order,
  route and deduplicate.

``workspace_id`` leads each primary key, there are no foreign keys (schema Rule
R032), and no column has a SQL default: the application supplies every value.

Additive and unused by earlier releases, so the schema can ship before the code
that writes it. Each step checks the live schema first, so a run interrupted part
way, as MySQL's non-transactional DDL can leave it, succeeds when retried. To
roll back to a build without this revision, first downgrade to
``4e9b1d7a3c52`` with a build that knows it; the downgrade drops both tables and
the mail in them.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.mysql import VARBINARY
from sqlalchemy.dialects.mysql import VARCHAR as MySQLVarchar

from omnigent.db.db_models import Uuid16

revision: str = "6817ae0b1ea2"
down_revision: str | None = "4e9b1d7a3c52"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Largest stored envelope, the database guide's per-value limit. A BLOB on
# PostgreSQL and SQLite, whose binary types have no length; a VARBINARY of exactly
# the cap on MySQL. The application also checks the cap on every write.
_ENVELOPE_BYTES = 16_383
_ENVELOPE = sa.LargeBinary().with_variant(VARBINARY(_ENVELOPE_BYTES), "mysql")
# Owner ids compare exactly on MySQL, whose default collation ignores case and accents.
_OWNER = sa.String(128).with_variant(
    MySQLVarchar(128, charset="utf8mb4", collation="utf8mb4_0900_bin"), "mysql"
)

_SQLITE_FAMILY = frozenset({"sqlite", "cloudflare_d1"})
# SQLite enforces neither declared lengths nor types; these bound what it stores.
_MAILBOX_SQLITE_CHECKS: tuple[tuple[str, str], ...] = (
    ("length(CAST(owner_user_id AS BLOB)) <= 512", "ck_assistant_mailboxes_owner_bytes"),
    ("typeof(workspace_id) = 'integer'", "ck_assistant_mailboxes_workspace_id_integer"),
    (
        "session_id IS NULL OR length(CAST(session_id AS BLOB)) = 16",
        "ck_assistant_mailboxes_session_id_uuid",
    ),
)
_MAIL_SQLITE_CHECKS: tuple[tuple[str, str], ...] = (
    ("length(CAST(owner_user_id AS BLOB)) <= 512", "ck_assistant_mail_owner_bytes"),
    (
        "dedupe_key IS NULL OR length(CAST(dedupe_key AS BLOB)) <= 512",
        "ck_assistant_mail_dedupe_key_bytes",
    ),
    ("length(CAST(content AS BLOB)) <= 16383", "ck_assistant_mail_content_bytes"),
    ("typeof(workspace_id) = 'integer'", "ck_assistant_mail_workspace_id_integer"),
    ("typeof(seq) = 'integer'", "ck_assistant_mail_seq_integer"),
    ("length(CAST(thread_id AS BLOB)) = 16", "ck_assistant_mail_thread_id_uuid"),
    (
        "counterpart_session_id IS NULL OR length(CAST(counterpart_session_id AS BLOB)) = 16",
        "ck_assistant_mail_counterpart_uuid",
    ),
)


def _sqlite_checks(checks: tuple[tuple[str, str], ...]) -> list[sa.CheckConstraint]:
    """The SQLite-only CHECKs, or none on databases that enforce column types."""
    if op.get_bind().dialect.name not in _SQLITE_FAMILY:
        return []
    return [sa.CheckConstraint(expr, name=name) for expr, name in checks]


# Each index: name, table, columns, unique.
_INDEXES: tuple[tuple[str, str, list[str], bool], ...] = (
    # The sweeper's global discovery of mailboxes due a look.
    (
        "ix_assistant_mailboxes_ring_due",
        "assistant_mailboxes",
        ["ring_due_at", "workspace_id", "owner_user_id"],
        False,
    ),
    # Unread rows due for reading, for a read and the next ring time.
    (
        "ix_assistant_mail_unread",
        "assistant_mail",
        ["workspace_id", "owner_user_id", "read_at", "deliver_at"],
        False,
    ),
    # One sender's recent rows, for its hourly limit and its open thread.
    (
        "ix_assistant_mail_counterpart",
        "assistant_mail",
        ["workspace_id", "owner_user_id", "counterpart_session_id", "created_at"],
        False,
    ),
    # The sweeper's global discovery of overdue replies.
    (
        "ix_assistant_mail_reply_due",
        "assistant_mail",
        ["reply_due_at", "workspace_id", "owner_user_id", "seq"],
        False,
    ),
    # A notice for one event is written once per owner.
    (
        "uq_assistant_mail_dedupe_key",
        "assistant_mail",
        ["workspace_id", "owner_user_id", "dedupe_key"],
        True,
    ),
)


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def _indexes(table: str) -> set[str]:
    return {
        name for index in sa.inspect(op.get_bind()).get_indexes(table) if (name := index["name"])
    }


def upgrade() -> None:
    """Create ``assistant_mailboxes`` and ``assistant_mail`` with their indexes."""
    tables = _tables()
    if "assistant_mailboxes" not in tables:
        op.create_table(
            "assistant_mailboxes",
            # Tenant partition key (0 = default); leads the primary key.
            sa.Column("workspace_id", sa.BigInteger(), nullable=False),
            sa.Column("owner_user_id", _OWNER, nullable=False),
            # The seq the owner's next row gets.
            sa.Column("next_seq", sa.BigInteger(), nullable=False),
            # The assistant session the doorbell last rang.
            sa.Column("session_id", Uuid16(), nullable=True),
            # Unix epoch seconds: when the sweeper next looks, when the ring in flight
            # went out, and when the doorbell gave up.
            sa.Column("ring_due_at", sa.BigInteger(), nullable=True),
            sa.Column("ring_started_at", sa.BigInteger(), nullable=True),
            sa.Column("ring_attempts", sa.SmallInteger(), nullable=False),
            sa.Column("unreachable_at", sa.BigInteger(), nullable=True),
            sa.Column("updated_at", sa.BigInteger(), nullable=False),
            sa.PrimaryKeyConstraint("workspace_id", "owner_user_id"),
            *_sqlite_checks(_MAILBOX_SQLITE_CHECKS),
        )
    if "assistant_mail" not in tables:
        op.create_table(
            "assistant_mail",
            sa.Column("workspace_id", sa.BigInteger(), nullable=False),
            sa.Column("owner_user_id", _OWNER, nullable=False),
            sa.Column("seq", sa.BigInteger(), autoincrement=False, nullable=False),
            # ASSISTANT_MAIL_KIND: message=1, notice=2, reminder=3, nudge=4, brief=5, sent=6.
            sa.Column("kind", sa.SmallInteger(), nullable=False),
            sa.Column("thread_id", Uuid16(), nullable=False),
            sa.Column("counterpart_session_id", Uuid16(), nullable=True),
            # Text, sender, references and notice or send details, as one envelope.
            sa.Column("content", _ENVELOPE, nullable=False),
            sa.Column("held", sa.SmallInteger(), nullable=False),
            sa.Column("dedupe_key", sa.String(128), nullable=True),
            # Unix epoch seconds.
            sa.Column("created_at", sa.BigInteger(), nullable=False),
            sa.Column("deliver_at", sa.BigInteger(), nullable=False),
            # When a read last returned the row, and when the assistant acknowledged it.
            sa.Column("returned_at", sa.BigInteger(), nullable=True),
            sa.Column("read_at", sa.BigInteger(), nullable=True),
            sa.Column("reply_due_at", sa.BigInteger(), nullable=True),
            sa.Column("replied_at", sa.BigInteger(), nullable=True),
            sa.CheckConstraint("kind IN (1, 2, 3, 4, 5, 6)", name="ck_assistant_mail_kind"),
            sa.CheckConstraint("held IN (0, 1)", name="ck_assistant_mail_held"),
            sa.PrimaryKeyConstraint("workspace_id", "owner_user_id", "seq"),
            *_sqlite_checks(_MAIL_SQLITE_CHECKS),
        )
    for name, table, columns, unique in _INDEXES:
        if name not in _indexes(table):
            op.create_index(name, table, columns, unique=unique)


def downgrade() -> None:
    """Drop both tables and their indexes."""
    tables = _tables()
    for name, table, _columns, _unique in reversed(_INDEXES):
        if table in tables and name in _indexes(table):
            op.drop_index(name, table_name=table)
    for table in ("assistant_mail", "assistant_mailboxes"):
        if table in tables:
            op.drop_table(table)
