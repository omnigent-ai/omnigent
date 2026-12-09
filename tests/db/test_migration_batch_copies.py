"""Copies an interrupted SQLite batch rebuild leaves behind, dropped only when safe.

The migration environment runs :func:`drop_interrupted_batch_copies` before every
migration; ``test_migration_assistant_mail_actions`` covers that path end to end.
"""

from __future__ import annotations

import logging
from pathlib import Path

import pytest
import sqlalchemy as sa

from omnigent.db.utils import clear_engine_cache, drop_interrupted_batch_copies


def test_a_copy_goes_only_when_its_table_is_still_there(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'copies.db'}")
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE assistant_mail (id INTEGER)")
        conn.exec_driver_sql("INSERT INTO assistant_mail VALUES (1)")
        # A rebuild of an existing table, one of a table that is gone, and a look-alike.
        for name in ("_alembic_tmp_assistant_mail", "_alembic_tmp_vanished", "_alembic_tmpXmail"):
            conn.exec_driver_sql(f'CREATE TABLE "{name}" (id INTEGER)')
        conn.exec_driver_sql('INSERT INTO "_alembic_tmp_vanished" VALUES (2)')

    with caplog.at_level(logging.WARNING, logger="omnigent.db.utils"), engine.connect() as conn:
        drop_interrupted_batch_copies(conn)
        # Its own work is committed, so a migration run after it starts outside a transaction.
        assert not conn.in_transaction()

    with engine.connect() as conn:
        tables = set(sa.inspect(conn).get_table_names())
        original = conn.exec_driver_sql("SELECT id FROM assistant_mail").scalars().all()
        kept = conn.exec_driver_sql('SELECT id FROM "_alembic_tmp_vanished"').scalars().all()
    assert "_alembic_tmp_assistant_mail" not in tables and original == [1]
    # Its table is gone, so the copy may hold the only rows: kept, and said loudly.
    assert kept == [2]
    assert "_alembic_tmpXmail" in tables
    [kept_log] = [record for record in caplog.records if "_alembic_tmp_vanished" in record.message]
    assert kept_log.levelno == logging.ERROR
    assert "run the migration again" in kept_log.message
    engine.dispose()
    clear_engine_cache()
