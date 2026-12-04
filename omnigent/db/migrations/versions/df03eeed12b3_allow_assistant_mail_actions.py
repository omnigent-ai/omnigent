"""allow action rows in assistant_mail

Revision ID: df03eeed12b3
Revises: bea6b585b448
Create Date: 2026-12-04 00:00:00.000000

A person's Activity log lists what their assistant did for them beside the mail it
sent and received, all in one mailbox order. This widens ``assistant_mail.kind``'s
check to the ``action`` code (``7``). The new check has its own name, so the swap is
one transaction on CockroachDB too, and each step checks the live schema first, so a
retry after an interruption succeeds.

Additive: earlier builds never write code 7. The downgrade restores the old check and
refuses while any action row exists; delete those rows (``kind = 7``) first.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import context, op

revision: str = "df03eeed12b3"
down_revision: str | None = "bea6b585b448"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "assistant_mail"
_OLD_CHECK = "ck_assistant_mail_kind"
_NEW_CHECK = "ck_assistant_mail_kinds"
_ACTION = 7


def _check_names() -> set[str]:
    checks = sa.inspect(op.get_bind()).get_check_constraints(_TABLE)
    return {name for check in checks if (name := check["name"]) is not None}


def upgrade() -> None:
    """Replace the kind check with one that allows action rows."""
    checks = _check_names()
    if _NEW_CHECK in checks:
        return
    with op.batch_alter_table(_TABLE) as batch:
        if _OLD_CHECK in checks:
            batch.drop_constraint(_OLD_CHECK, type_="check")
        batch.create_check_constraint(_NEW_CHECK, "kind IN (1, 2, 3, 4, 5, 6, 7)")


def downgrade() -> None:
    """Restore the old kind check, once no action rows are left."""
    checks = _check_names()
    if _NEW_CHECK not in checks:
        return
    if context.is_offline_mode():
        raise RuntimeError("Downgrade requires a live connection to check for action rows")
    mail = sa.table(_TABLE, sa.column("kind"))
    if op.get_bind().execute(sa.select(mail.c.kind).where(mail.c.kind == _ACTION)).first():
        raise RuntimeError("Delete the assistant's action rows (kind = 7) before downgrading")
    with op.batch_alter_table(_TABLE) as batch:
        batch.drop_constraint(_NEW_CHECK, type_="check")
        batch.create_check_constraint(_OLD_CHECK, "kind IN (1, 2, 3, 4, 5, 6)")
