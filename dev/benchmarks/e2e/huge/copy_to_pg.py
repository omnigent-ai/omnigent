"""Copy a seeded SQLite bench corpus into Postgres (schema via migrations).

seed.py's Postgres path is a per-row store loop (hours for 20k sessions); this
bulk-copies every ORM table instead. SQLite's FTS5 mirror is skipped (Postgres
search uses the trigram indexes the migrations create).

    uv run --no-sync python -m dev.benchmarks.e2e.huge.copy_to_pg \
        sqlite:////tmp/huge/acct20000.db postgresql+psycopg://bench@127.0.0.1:55432/acct20000
"""

from __future__ import annotations

import sys
import time

from sqlalchemy import inspect, select, text

from omnigent.db.db_models import SqlAgent, SqlConversationItem
from omnigent.db.utils import get_or_create_engine
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore

_CHUNK = 2000


def main(src_uri: str, dst_uri: str) -> int:
    for store in (SqlAlchemyConversationStore, SqlAlchemyPermissionStore, SqlAlchemyProjectStore):
        store(dst_uri)  # runs migrations to head
    src = get_or_create_engine(src_uri)
    dst = get_or_create_engine(dst_uri)
    src_tables = set(inspect(src).get_table_names())
    dst_tables = set(inspect(dst).get_table_names())
    tables = {t.name: t for t in SqlConversationItem.metadata.sorted_tables}
    tables.update({t.name: t for t in SqlAgent.metadata.sorted_tables})
    for table in tables.values():
        if table.name not in src_tables or table.name not in dst_tables:
            continue
        started = time.monotonic()
        copied = 0
        with src.connect() as read, dst.begin() as write:
            write.execute(text(f'DELETE FROM "{table.name}"'))
            result = read.execution_options(stream_results=True).execute(select(table))
            while rows := result.fetchmany(_CHUNK):
                write.execute(table.insert(), [dict(r._mapping) for r in rows])
                copied += len(rows)
        if copied:
            print(f"copy_to_pg: {table.name}: {copied} rows in {time.monotonic() - started:.1f}s")
    with dst.begin() as write:
        write.execute(text("ANALYZE"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1], sys.argv[2]))
