"""Temporary probe: which statement CockroachDB aborts when one session gets concurrent appends."""

import collections
import re
import threading
import time

import pytest
import sqlalchemy as sa

from omnigent.db.db_models import SqlConversation
from omnigent.stores.conversation_store import STARTUP_LABEL
from tests.stores.test_activity_error import _error, _text, _user

VARIANTS = [
    "old-closed",
    "fix-closed",
    "read-closed",
    "old-pending",
    "fix-pending",
    "old-title",
    "fix-title",
] * 8
current = threading.local()


def test_probe(conversation_store, monkeypatch: pytest.MonkeyPatch) -> None:
    store = conversation_store
    engine = store._conv_engine
    seen: collections.Counter = collections.Counter()
    exhausted: list[str] = []
    details: list[str] = []

    @sa.event.listens_for(engine, "handle_error")
    def on_error(ctx) -> None:
        stmt = re.sub(r"\s+", " ", ctx.statement or "<commit/none>")
        reason = re.search(r"\((ABORT_REASON\w+|RETRY\w+)|deadlock", str(ctx.original_exception))
        if len(details) < 12:
            details.append(f"{time.time():.3f} {stmt[:70]} | {str(ctx.original_exception)[:420]}")
        seen[
            (
                getattr(current, "op", "?"),
                stmt[:60] + " ... " + stmt[-50:],
                reason and reason.group(0),
            )
        ] += 1

    def admin(sql: str):
        try:
            return run_admin(sql)
        except sa.exc.SQLAlchemyError as exc:
            print("ADMIN FAILED", sql[:80], str(exc)[:200])
            return []

    def run_admin(sql: str):
        with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
            result = connection.execute(sa.text(sql))
            return result.fetchall() if result.returns_rows else None

    def deadlocks():
        rows = admin(
            "SELECT name, value FROM crdb_internal.node_metrics WHERE name LIKE '%deadlock%'"
        )
        return dict(rows)

    print(
        "\nSETTINGS",
        admin(
            "SELECT variable, value FROM [SHOW ALL CLUSTER SETTINGS]"
            " WHERE variable LIKE '%pipelin%'"
            " OR variable LIKE '%lock_table%' OR variable LIKE '%deadlock%'"
        ),
    )
    for number, variant in enumerate(VARIANTS):
        for key, value in {
            "kv.transaction.write_pipelining.enabled": variant != "nopipe",
            "kv.transaction.write_pipelining.locking_reads.enabled": variant != "nopipelock",
        }.items():
            try:
                admin(f"SET CLUSTER SETTING {key} = {str(value).lower()}")
            except Exception as exc:
                print("SETTING FAILED", key, str(exc)[:200])
        mode, kind = variant.split("-")
        store._locks_by_update = mode != "old"
        plain_lock = type(store)._lock_conversation

        def lock_and_read(session, conversation_id, plain_lock=plain_lock) -> None:
            plain_lock(store, session, conversation_id)
            session.execute(
                sa.select(SqlConversation.id).where(
                    SqlConversation.workspace_id == 0, SqlConversation.id == conversation_id
                )
            )

        store.__dict__.pop("_lock_conversation", None)
        if mode == "read":
            store._lock_conversation = lock_and_read
        writers = 6
        time.sleep(1)
        seen.clear()
        exhausted.clear()
        details.clear()
        before = deadlocks()
        started = time.monotonic()
        took: list[float] = []
        for _ in range(12):
            conv = store.create_conversation()
            store.append(conv.id, [_user("hi")])

            def worker(n: int, conv_id=conv.id, took=took, kind=kind, count=10) -> None:
                for i in range(count):
                    item = _error(response_id=f"w{n}_{i}") if i % 2 else _text("ok")
                    begin = time.monotonic()
                    try:
                        current.op = kind if n % 2 else "append"
                        if current.op == "append":
                            store.append(conv_id, [item])
                        elif kind == "closed":
                            store.set_labels(conv_id, {"omnigent.closed": "true"})
                        elif kind == "pending":
                            store.set_labels(conv_id, {STARTUP_LABEL: "pending"})
                        else:
                            store.update_conversation(conv_id, title=f"t{n}_{i}")
                    except Exception as exc:
                        exhausted.append(f"{current.op}: {exc}"[:300])
                    took.append(time.monotonic() - begin)

            threads = [threading.Thread(target=worker, args=(n,)) for n in range(writers)]
            [t.start() for t in threads]
            [t.join() for t in threads]
        after = deadlocks()
        took.sort()
        print(
            f"\n=== {number} {variant}: {time.monotonic() - started:.1f}s"
            f", 720 appends, lost {len(exhausted)},"
            f" errors {sum(seen.values())}, p50 {took[360]:.3f} max {took[-1]:.3f}"
        )
        print(
            "   deadlock metrics",
            {k: after[k] - before.get(k, 0) for k in after if after[k] != before.get(k, 0)},
        )
        for key, count in seen.most_common(8):
            print("  ", count, key)
        for line in details:
            print("   DETAIL", line)
        for line in exhausted[:2]:
            print("   LOST", line)
        if number == 0 or any("ABORTED" in line for line in details):
            for row in admin(
                "SELECT contending_pretty_key, index_name, contention_type, count(*),"
                " max(contention_duration)"
                " FROM crdb_internal.transaction_contention_events"
                " GROUP BY 1, 2, 3 ORDER BY 4 DESC LIMIT 12"
            ):
                print("   CONTENTION", row)
