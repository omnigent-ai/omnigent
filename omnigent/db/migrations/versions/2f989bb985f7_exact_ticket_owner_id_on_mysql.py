"""Compare Factory ticket owner ids exactly on MySQL.

Revision ID: 2f989bb985f7
Revises: 7a1d9c4e82b6

MySQL's default collation treats strings that differ only by case, by accents or
by some other characters as equal. Owner ids such as ``Pat@example.com`` and
``pat@example.com`` would then match each other in a filter and fall into one
group. This revision gives ``project_tickets.owner_id`` a binary collation on
MySQL, so each owner id matches only itself. PostgreSQL, CockroachDB and SQLite
already compare these values exactly, and the revision changes nothing there.

No application code depends on exact owner matching yet. Deploy this revision
before any code that does.

On MySQL, changing the collation of this indexed column rebuilds the table. The
ALTER copies ``project_tickets`` and blocks writes to it until the copy finishes;
reads continue during the copy. While the ALTER waits for an exclusive metadata
lock, subsequent reads can queue behind it. The time grows with the number of tickets.

Each direction reads the column's collation first and runs no DDL when the column
already has the collation it wants. A retry after an interruption, or after a
lost version stamp, therefore succeeds.

The downgrade gives the column the table's default collation again, which is
what it had before this revision. First disable features that rely on exact owner
matching, such as Factory, while running a build that knows this revision. Then
downgrade the database. Only then deploy an older server build: older builds
refuse databases stamped with an unknown revision.
"""

import sqlalchemy as sa
from alembic import op

revision: str = "2f989bb985f7"
down_revision: str | None = "7a1d9c4e82b6"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None

_TABLE = "project_tickets"
_COLUMN = "owner_id"
_EXACT_COLLATION = "utf8mb4_0900_bin"


def _collations() -> tuple[str, str]:
    """Return the column's collation and the table's default collation on MySQL."""
    return (
        op.get_bind()
        .execute(
            sa.text(
                "SELECT c.COLLATION_NAME, t.TABLE_COLLATION "
                "FROM information_schema.COLUMNS c "
                "JOIN information_schema.TABLES t "
                "ON t.TABLE_SCHEMA = c.TABLE_SCHEMA AND t.TABLE_NAME = c.TABLE_NAME "
                "WHERE c.TABLE_SCHEMA = DATABASE() AND c.TABLE_NAME = :table "
                "AND c.COLUMN_NAME = :column"
            ),
            {"table": _TABLE, "column": _COLUMN},
        )
        .tuples()
        .one()
    )


def upgrade() -> None:
    if op.get_bind().dialect.name != "mysql":
        return
    column_collation, _ = _collations()
    if column_collation != _EXACT_COLLATION:
        op.execute(
            f"ALTER TABLE {_TABLE} MODIFY {_COLUMN} VARCHAR(256) "
            f"CHARACTER SET utf8mb4 COLLATE {_EXACT_COLLATION} NULL"
        )


def downgrade() -> None:
    if op.get_bind().dialect.name != "mysql":
        return
    column_collation, table_collation = _collations()
    if column_collation != table_collation:
        # A column defined without a character set or collation takes the table's.
        op.execute(f"ALTER TABLE {_TABLE} MODIFY {_COLUMN} VARCHAR(256) NULL")
