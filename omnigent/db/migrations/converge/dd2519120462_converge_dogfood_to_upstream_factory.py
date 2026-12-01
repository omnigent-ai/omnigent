"""Converge a ticket-board dogfood database onto the upstream Factory schema.

Revision ID: dd2519120462
Revises: bfb223ba0a8b
Create Date: 2026-12-01 00:00:00.000000

Fork-only, and kept out of ``versions/`` so startup and test fixtures never apply it.
``omnigent debug dogfood-converge`` applies it after a backup, then stamps upstream
``b6331f2646e7``. The steps live in :mod:`omnigent.db.dogfood_converge`.

Irreversible: the downgrade raises. To go back, restore the backup.
"""

from __future__ import annotations

from collections.abc import Sequence

from omnigent.db import dogfood_converge

revision: str = "dd2519120462"
down_revision: str | None = "bfb223ba0a8b"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Run the converge steps not yet recorded as done."""
    dogfood_converge.upgrade()


def downgrade() -> None:
    """Refuse: the converge drops the branch's tables once it has copied them."""
    raise NotImplementedError("the dogfood converge is irreversible; restore the backup instead")
