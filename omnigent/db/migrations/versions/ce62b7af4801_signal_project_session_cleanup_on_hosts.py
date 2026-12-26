"""Signal deferred project session cleanup on the existing host row."""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from omnigent.db.db_models import Uuid16, sqlite_value_checks

revision: str = "ce62b7af4801"
down_revision: str | None = "f8b7d6a5c4e3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_COLUMN = "project_session_cleanup_generation"


def _publish_schema_changes() -> None:
    if not op.get_context().as_sql and op.get_bind().dialect.name == "cockroachdb":
        op.get_bind().commit()
        op.get_bind().execute(sa.text("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE"))


def upgrade() -> None:
    """Existing and newly registered hosts start without a cleanup signal."""
    _publish_schema_changes()
    if not op.get_context().as_sql and _COLUMN in {
        column["name"] for column in sa.inspect(op.get_bind()).get_columns("hosts")
    }:
        return
    # Alembic does not apply a column-level CHECK's dialect predicate in ADD COLUMN.
    checks = (
        sqlite_value_checks("hosts", uuids=(_COLUMN,))
        if op.get_bind().dialect.name in ("sqlite", "cloudflare_d1")
        else ()
    )
    op.add_column(
        "hosts",
        sa.Column(
            _COLUMN,
            Uuid16(),
            *checks,
            nullable=True,
            comment="NULL when this host has no pending project session cleanup signal.",
        ),
    )
    _publish_schema_changes()


def downgrade() -> None:
    """Remove the wakeup signal after consumers have stopped."""
    _publish_schema_changes()
    if not op.get_context().as_sql and _COLUMN not in {
        column["name"] for column in sa.inspect(op.get_bind()).get_columns("hosts")
    }:
        return
    dialect = op.get_bind().dialect.name
    with op.batch_alter_table("hosts") as batch:
        if dialect in ("sqlite", "cloudflare_d1"):
            batch.drop_constraint(f"ck_hosts_{_COLUMN}_uuid", type_="check")
        batch.drop_column(_COLUMN)
    _publish_schema_changes()
