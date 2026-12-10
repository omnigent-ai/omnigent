"""``set_session_usage(..., daily_cost=...)`` writes usage and the owner's daily cost together.

A native usage report whose cost grows writes both in one transaction, so it commits once. Its
lock order follows ``add_daily_cost``: the account rows first (``require_active_account``), then
the session's usage row, then the user's day row. Run these with ``OMNIGENT_TEST_DB_URI`` set to
exercise MySQL or PostgreSQL row locks, as the stores-mysql CI job does.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from functools import partial
from threading import Barrier
from typing import Any, Literal

import pytest

from omnigent.db import utils as db_utils
from omnigent.db.account_authority import target_account_scope
from omnigent.db.db_models import current_workspace_id, workspace_scope
from omnigent.stores.conversation_store import DailyCostDelta
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

USER = "alice@example.com"
DAY = "2026-06-05"


def test_usage_and_daily_cost_land_together(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    session_id = conversation_store.create_conversation().id

    with target_account_scope(USER, None):
        conversation_store.set_session_usage(
            session_id, {"total_cost_usd": 0.5}, daily_cost=DailyCostDelta(USER, DAY, 0.5)
        )

    saved = conversation_store.get_conversation(session_id)
    assert saved is not None and saved.session_usage == {"total_cost_usd": 0.5}
    assert conversation_store.get_daily_cost(USER, DAY) == pytest.approx(0.5)


def test_failed_daily_cost_write_keeps_the_previous_usage(
    conversation_store: SqlAlchemyConversationStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = conversation_store.create_conversation().id
    conversation_store.set_session_usage(session_id, {"total_cost_usd": 0.25})

    def fail(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("day row write failed")

    monkeypatch.setattr(conversation_store, "_add_daily_cost_rows", fail)
    with pytest.raises(RuntimeError, match="day row write failed"):
        conversation_store.set_session_usage(
            session_id, {"total_cost_usd": 0.75}, daily_cost=DailyCostDelta(USER, DAY, 0.5)
        )

    saved = conversation_store.get_conversation(session_id)
    assert saved is not None and saved.session_usage == {"total_cost_usd": 0.25}
    assert conversation_store.get_daily_cost(USER, DAY) == 0.0


def test_concurrent_writers_of_one_account_never_deadlock(
    conversation_store: SqlAlchemyConversationStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every writer of these rows runs at once for one account; none deadlocks or fails.

    The writers:

    - single-transaction usage + daily-cost writes from several sessions (native reports);
    - ``add_daily_cost`` (relay turns);
    - ``set_daily_ask_approved`` (policy approvals);
    - ``set_session_usage`` without a daily cost (the policy engine's usage record);
    - ``increment_session_usage`` (relay usage).

    On MySQL a deadlock victim is retried, and each retry is recorded. None may be recorded.
    The day row exists before the writers start. Concurrent first inserts of a day row can
    collide on MySQL's generic SELECT-then-INSERT path, a race that is separate from lock order.
    """
    store = conversation_store
    workspace_id = current_workspace_id()
    sessions = [store.create_conversation().id for _ in range(4)]
    with target_account_scope(USER, None):
        store.add_daily_cost(USER, DAY, 0.01)
    retries: list[tuple[str, str]] = []
    record = db_utils.record_transaction_retry

    def counted(operation: str, outcome: Literal["exhausted", "scheduled"]) -> None:
        retries.append((operation, outcome))
        record(operation, outcome)

    monkeypatch.setattr(db_utils, "record_transaction_retry", counted)
    rounds = 25

    def native_report(session_id: str) -> None:
        for step in range(1, rounds + 1):
            with target_account_scope(USER, None):
                store.set_session_usage(
                    session_id,
                    {"total_cost_usd": 0.01 * step},
                    daily_cost=DailyCostDelta(USER, DAY, 0.01),
                )

    def relay_daily_cost() -> None:
        for _ in range(rounds):
            with target_account_scope(USER, None):
                store.add_daily_cost(USER, DAY, 0.01)

    def ask_approvals() -> None:
        for step in range(1, rounds + 1):
            store.set_daily_ask_approved(USER, DAY, 0.05 * step)

    def engine_usage(session_id: str) -> None:
        for step in range(rounds):
            store.set_session_usage(session_id, {"input_tokens": step})

    def relay_usage(session_id: str) -> None:
        for _ in range(rounds):
            store.increment_session_usage(session_id, {"input_tokens": 1})

    jobs = [
        *(partial(native_report, session_id) for session_id in sessions),
        relay_daily_cost,
        ask_approvals,
        *(partial(engine_usage, session_id) for session_id in sessions[:2]),
        *(partial(relay_usage, session_id) for session_id in sessions[2:]),
    ]
    ready = Barrier(len(jobs), timeout=30)

    def run(job: Any) -> None:
        with workspace_scope(workspace_id):
            ready.wait()
            job()

    with ThreadPoolExecutor(max_workers=len(jobs)) as executor:
        # list() re-raises the first writer error.
        list(executor.map(run, jobs))

    assert retries == []
    assert store.get_daily_cost_state(USER, DAY)["ask_approved_usd"] == pytest.approx(
        0.05 * rounds
    )
