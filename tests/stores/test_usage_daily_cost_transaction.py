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
from uuid import uuid4

import pytest
from sqlalchemy import event

from omnigent.db import utils as db_utils
from omnigent.db.account_authority import target_account_scope
from omnigent.db.db_models import current_workspace_id, workspace_scope
from omnigent.db.utils import get_or_create_engine
from omnigent.server.accounts_store import SqlAlchemyAccountStore
from omnigent.stores.conversation_store import DailyCostDelta
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

USER = "alice@example.com"
DAY = "2026-06-05"


def test_usage_and_daily_cost_land_together_in_one_commit(
    conversation_store: SqlAlchemyConversationStore, db_uri: str
) -> None:
    session_id = conversation_store.create_conversation().id
    commits: list[object] = []
    engine = get_or_create_engine(db_uri)

    def count(connection: object) -> None:
        commits.append(connection)

    event.listen(engine, "commit", count)
    try:
        with target_account_scope(USER, None):
            conversation_store.set_session_usage(
                session_id, {"total_cost_usd": 0.5}, daily_cost=DailyCostDelta(USER, DAY, 0.5)
            )
    finally:
        event.remove(engine, "commit", count)

    assert len(commits) == 1

    saved = conversation_store.get_conversation(session_id)
    assert saved is not None and saved.session_usage == {"total_cost_usd": 0.5}
    assert conversation_store.get_daily_cost(USER, DAY) == pytest.approx(0.5)


def test_usage_growth_is_measured_against_the_stored_row(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    session_id = conversation_store.create_conversation().id
    keys = ("input_tokens", "output_tokens")
    # No usage stored yet: the whole report is growth.
    first = conversation_store.set_session_usage(
        session_id, {"input_tokens": 100}, growth_keys=keys
    )
    assert first == {"input_tokens": 100, "output_tokens": 0}
    later = {"input_tokens": 150, "output_tokens": 20}
    assert conversation_store.set_session_usage(session_id, later, growth_keys=keys) == {
        "input_tokens": 50,
        "output_tokens": 20,
    }
    # A session deleted before the write stores nothing, so nothing grew.
    assert conversation_store.increment_session_usage(uuid4().hex, {"input_tokens": 1}) == {}
    assert conversation_store.set_session_usage(
        uuid4().hex, {"input_tokens": 500}, growth_keys=keys
    ) == {"input_tokens": 0, "output_tokens": 0}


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
    conversation_store: SqlAlchemyConversationStore, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every writer of these rows runs at once for one account; none deadlocks or fails.

    The writers:

    - single-transaction usage + daily-cost writes from several sessions (native reports);
    - ``add_daily_cost`` (relay turns);
    - ``set_daily_ask_approved`` (policy approvals);
    - ``set_session_usage`` without a daily cost (the policy engine's usage record);
    - ``increment_session_usage`` (relay usage).

    The account exists, so every daily-cost writer locks its row first, as in production with
    accounts. On MySQL a deadlock victim is retried, and each retry is recorded. None may be
    recorded, and every cost increment must land, the day row's first insert included.
    """
    store = conversation_store
    workspace_id = current_workspace_id()
    account = SqlAlchemyAccountStore(db_uri).create_user_with_password("alice", "test-hash")
    user, generation = account.id, account.account_generation
    sessions = [store.create_conversation().id for _ in range(4)]
    retries: list[tuple[str, str]] = []
    record = db_utils.record_transaction_retry

    def counted(operation: str, outcome: Literal["exhausted", "scheduled"]) -> None:
        retries.append((operation, outcome))
        record(operation, outcome)

    monkeypatch.setattr(db_utils, "record_transaction_retry", counted)
    rounds = 25

    def native_report(session_id: str) -> None:
        for step in range(1, rounds + 1):
            with target_account_scope(user, generation):
                store.set_session_usage(
                    session_id,
                    {"total_cost_usd": 0.01 * step},
                    daily_cost=DailyCostDelta(user, DAY, 0.01),
                )

    def relay_daily_cost() -> None:
        for _ in range(rounds):
            with target_account_scope(user, generation):
                store.add_daily_cost(user, DAY, 0.01)

    def ask_approvals() -> None:
        for step in range(1, rounds + 1):
            with target_account_scope(user, generation):
                store.set_daily_ask_approved(user, DAY, 0.05 * step)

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
    # 4 sessions' native reports and the relay writer, 0.01 USD each.
    state = store.get_daily_cost_state(user, DAY)
    assert state["cost_usd"] == pytest.approx(0.01 * 5 * rounds)
    assert state["ask_approved_usd"] == pytest.approx(0.05 * rounds)
