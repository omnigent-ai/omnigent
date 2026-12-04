"""Add nullable storage for GitHub issue polling and durable delivery.

Revision ID: 32f4857f0291
Revises: 2f989bb985f7

Deploy this migration before the poller starts writing issue deliveries. Disable
enrollment and drain issue deliveries before rolling back the poller. A schema
downgrade retains these additive columns and their contents.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.mysql import VARBINARY

revision: str = "32f4857f0291"
down_revision: str | None = "2f989bb985f7"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    columns = (
        ("scheduled_tasks", "github_poll_cursor", sa.BigInteger()),
        (
            "scheduled_task_runs",
            "github_issue",
            sa.LargeBinary().with_variant(VARBINARY(12000), "mysql"),
        ),
    )
    for table, name, data_type in columns:
        bind = op.get_bind()
        if name not in {column["name"] for column in sa.inspect(bind).get_columns(table)}:
            op.add_column(table, sa.Column(name, data_type, nullable=True))
            if bind.dialect.name == "cockroachdb":
                bind.commit()
                bind.execute(sa.text("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE"))


def downgrade() -> None:
    # Keep additive data available if the poller is deployed again.
    pass
