"""Add project setup proposals: the Lead's proposed team, mandate, stages and description.

Revision ID: ced30c8515cc
Revises: 556955b32afa

Adds two tables. ``project_setup_proposals`` holds at most one pending proposal per
project, and ``project_setup_roles`` holds the roles it would hire. Nothing else
changes.

Rollback: downgrade drops both tables, discarding any pending proposal. An older
binary never reads them, so it keeps working while they exist.

Each step checks first, so a run interrupted partway can run again.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from omnigent.db.bounded_binary import BoundedBinary
from omnigent.db.db_models import Uuid16

revision: str = "ced30c8515cc"
down_revision: str | None = "556955b32afa"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    tables = set(sa.inspect(op.get_bind()).get_table_names())
    if "project_setup_proposals" not in tables:
        op.create_table(
            "project_setup_proposals",
            sa.Column("workspace_id", sa.BigInteger(), nullable=False),
            sa.Column("project_id", Uuid16(), nullable=False),
            sa.Column("id", Uuid16(), nullable=False),
            sa.Column("reason", BoundedBinary(8191), nullable=False),
            sa.Column("description", BoundedBinary(16383), nullable=True),
            sa.Column("mandate", BoundedBinary(16383), nullable=True),
            sa.Column("stages", BoundedBinary(16383), nullable=True),
            sa.Column("base_hashes", BoundedBinary(1023), nullable=False),
            sa.Column("created_by_user_id", sa.String(256), nullable=True),
            sa.Column("created_by_session_id", Uuid16(), nullable=True),
            sa.Column("created_at", sa.BigInteger(), nullable=False),
            sa.PrimaryKeyConstraint("workspace_id", "project_id"),
        )
    if "project_setup_roles" not in tables:
        op.create_table(
            "project_setup_roles",
            sa.Column("workspace_id", sa.BigInteger(), nullable=False),
            sa.Column("project_id", Uuid16(), nullable=False),
            sa.Column("proposal_id", Uuid16(), nullable=False),
            sa.Column("position", sa.Integer(), nullable=False),
            sa.Column("name", BoundedBinary(1023), nullable=False),
            sa.Column("summary", BoundedBinary(2047), nullable=False),
            sa.Column("instructions", BoundedBinary(16383), nullable=False),
            sa.Column("scope", BoundedBinary(16383), nullable=True),
            sa.PrimaryKeyConstraint("workspace_id", "project_id", "proposal_id", "position"),
        )


def downgrade() -> None:
    tables = set(sa.inspect(op.get_bind()).get_table_names())
    if "project_setup_roles" in tables:
        op.drop_table("project_setup_roles")
    if "project_setup_proposals" in tables:
        op.drop_table("project_setup_proposals")
