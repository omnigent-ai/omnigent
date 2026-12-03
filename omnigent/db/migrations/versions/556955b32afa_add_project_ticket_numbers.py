"""Give every project ticket a short number, shared by all of a workspace's projects.

Revision ID: 556955b32afa
Revises: 2559190c1924

Adds ``project_tickets.number`` and the ``project_ticket_counters`` table. Existing
tickets are numbered 1, 2, 3, ... in each workspace, in creation order and then by ID.
Each workspace's counter starts after its last number, and a unique index on
``(workspace_id, number)`` keeps numbers from repeating.

Rollback: an older binary refuses to start on this revision, so downgrade first.
Downgrade drops the index, the table and the column, discarding every number;
upgrading again numbers tickets from creation order. An older server that was already
running when this ran keeps working, since it never writes the new column. A ticket
it creates has no number until the new binary next writes it.

Each step checks first, so a run interrupted after MySQL or SQLite committed some of
it can run again. Numbering resumes after each workspace's highest number.
"""

from __future__ import annotations

from itertools import batched

import sqlalchemy as sa
from alembic import op

from omnigent.db.db_models import Uuid16

revision: str = "556955b32afa"
down_revision: str | None = "2559190c1924"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None

_TICKETS = "project_tickets"
_COUNTERS = "project_ticket_counters"
_COLUMN = "number"
_INDEX = "ux_project_tickets_number"
_BATCH = 500

_tickets = sa.table(
    _TICKETS,
    sa.column("workspace_id", sa.BigInteger()),
    sa.column("project_id", Uuid16()),
    sa.column("id", Uuid16()),
    sa.column("created_at", sa.BigInteger()),
    sa.column(_COLUMN, sa.BigInteger()),
)
_counters = sa.table(
    _COUNTERS,
    sa.column("workspace_id", sa.BigInteger()),
    sa.column("last_number", sa.BigInteger()),
)


def _commit_cockroach_step(connection: sa.Connection) -> None:
    # The CockroachDB migration caller owns the transaction, so Alembic can't autocommit
    # it, and CockroachDB won't write a column added earlier in the same transaction.
    if connection.dialect.name == "cockroachdb":
        connection.commit()
        connection.execute(sa.text("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE"))


def _has_column(connection: sa.Connection) -> bool:
    return _COLUMN in {column["name"] for column in sa.inspect(connection).get_columns(_TICKETS)}


def _has_index(connection: sa.Connection) -> bool:
    return _INDEX in {index["name"] for index in sa.inspect(connection).get_indexes(_TICKETS)}


def _number_tickets(connection: sa.Connection) -> dict[int, int]:
    """Number every unnumbered ticket after its workspace's highest number.

    :returns: Each workspace's highest number afterwards.
    """
    highest: dict[int, int] = {
        workspace: int(number or 0)
        for workspace, number in connection.execute(
            sa.select(_tickets.c.workspace_id, sa.func.max(_tickets.c.number)).group_by(
                _tickets.c.workspace_id
            )
        )
    }
    unnumbered = connection.execute(
        sa.select(_tickets.c.workspace_id, _tickets.c.project_id, _tickets.c.id)
        .where(_tickets.c.number.is_(None))
        .order_by(_tickets.c.workspace_id, _tickets.c.created_at, _tickets.c.id)
    ).all()
    assign = (
        _tickets.update()
        .where(
            _tickets.c.workspace_id == sa.bindparam("ticket_workspace"),
            _tickets.c.project_id == sa.bindparam("ticket_project"),
            _tickets.c.id == sa.bindparam("ticket_id"),
        )
        .values({_COLUMN: sa.bindparam("ticket_number")})
    )
    for page in batched(unnumbered, _BATCH):
        rows = []
        for workspace, project_id, ticket_id in page:
            highest[workspace] = highest.get(workspace, 0) + 1
            rows.append(
                {
                    "ticket_workspace": workspace,
                    "ticket_project": project_id,
                    "ticket_id": ticket_id,
                    "ticket_number": highest[workspace],
                }
            )
        connection.execute(assign, rows)
        _commit_cockroach_step(connection)
    return highest


def _seed_counters(connection: sa.Connection, highest: dict[int, int]) -> None:
    """Start each workspace's counter after its highest number, keeping a higher one."""
    current = dict(
        connection.execute(sa.select(_counters.c.workspace_id, _counters.c.last_number))
        .tuples()
        .all()
    )
    for workspace, number in highest.items():
        if workspace not in current:
            connection.execute(
                _counters.insert().values(workspace_id=workspace, last_number=number)
            )
        elif current[workspace] < number:
            connection.execute(
                _counters.update()
                .where(_counters.c.workspace_id == workspace)
                .values(last_number=number)
            )


def upgrade() -> None:
    """Add the column and the counters, number existing tickets, then index the numbers."""
    connection = op.get_bind()
    if not _has_column(connection):
        op.add_column(_TICKETS, sa.Column(_COLUMN, sa.BigInteger(), nullable=True))
    _commit_cockroach_step(connection)
    if _COUNTERS not in sa.inspect(connection).get_table_names():
        op.create_table(
            _COUNTERS,
            # Not auto-incrementing, so MySQL stores workspace 0 as given.
            sa.Column("workspace_id", sa.BigInteger(), nullable=False, autoincrement=False),
            sa.Column("last_number", sa.BigInteger(), nullable=False),
            sa.PrimaryKeyConstraint("workspace_id"),
        )
    _commit_cockroach_step(connection)
    _seed_counters(connection, _number_tickets(connection))
    _commit_cockroach_step(connection)
    if not _has_index(connection):
        op.create_index(_INDEX, _TICKETS, ["workspace_id", _COLUMN], unique=True)
    _commit_cockroach_step(connection)


def downgrade() -> None:
    """Drop the index, the counters and the numbers."""
    connection = op.get_bind()
    if _has_index(connection):
        op.drop_index(_INDEX, table_name=_TICKETS)
    _commit_cockroach_step(connection)
    if _COUNTERS in sa.inspect(connection).get_table_names():
        op.drop_table(_COUNTERS)
    _commit_cockroach_step(connection)
    if _has_column(connection):
        # A SQLite rebuild interrupted after its copy leaves this table behind.
        if f"_alembic_tmp_{_TICKETS}" in sa.inspect(connection).get_table_names():
            op.drop_table(f"_alembic_tmp_{_TICKETS}")
        with op.batch_alter_table(_TICKETS) as batch:
            batch.drop_column(_COLUMN)
    _commit_cockroach_step(connection)
