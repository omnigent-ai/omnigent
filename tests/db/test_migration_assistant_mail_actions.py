"""The migration (df03eeed12b3) that lets ``assistant_mail`` hold action rows."""

from __future__ import annotations

from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from sqlalchemy.exc import DBAPIError

from omnigent.db.utils import _build_alembic_config, clear_engine_cache, get_or_create_engine

_PREVIOUS = "bea6b585b448"
_REVISION = "df03eeed12b3"


def _row(table: sa.Table, seq: int, kind: int) -> sa.Insert:
    return table.insert().values(
        workspace_id=1,
        owner_user_id="alice@example.com",
        seq=seq,
        kind=kind,
        thread_id=b"t" * 16,
        content=b"\x01\x00{}",
        held=0,
        created_at=1,
        deliver_at=1,
    )


def test_actions_are_allowed_and_the_downgrade_waits_for_them_to_go(tmp_path: Path) -> None:
    uri = f"sqlite:///{tmp_path / 'mail.db'}"
    engine = get_or_create_engine(uri)
    mail = sa.Table("assistant_mail", sa.MetaData(), autoload_with=engine)
    with engine.begin() as conn:
        conn.execute(_row(mail, 1, 7))
    with pytest.raises(DBAPIError), engine.begin() as conn:
        conn.execute(_row(mail, 2, 8))

    config = _build_alembic_config(uri)
    with pytest.raises(RuntimeError, match="kind = 7"), engine.begin() as conn:
        config.attributes["connection"] = conn
        command.downgrade(config, _PREVIOUS)
    with engine.begin() as conn:
        conn.execute(mail.delete().where(mail.c.kind == 7))
        config.attributes["connection"] = conn
        command.downgrade(config, _PREVIOUS)
    with pytest.raises(DBAPIError), engine.begin() as conn:
        conn.execute(_row(mail, 3, 7))
    with engine.begin() as conn:
        config.attributes["connection"] = conn
        command.upgrade(config, _REVISION)
        # A retried upgrade finds the new check already there.
        command.upgrade(config, _REVISION)
    with engine.begin() as conn:
        conn.execute(_row(mail, 4, 7))
    engine.dispose()
    clear_engine_cache()
