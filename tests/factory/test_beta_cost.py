"""Real spend queries retain bounded reads and sortable day windows."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from contextvars import ContextVar
from typing import Any

import pytest

from omnigent.db.db_models import DEFAULT_WORKSPACE_ID
from omnigent.db.envelope import (
    FACTORY_ENVELOPE_DOMAIN,
    EnvelopeCipherUnavailableError,
    set_envelope_cipher,
)
from omnigent.factory.background import set_background_scope
from omnigent.factory.beta import cost, hooks
from omnigent.factory.beta.cost import spend, total_key
from omnigent.factory.beta.store import (
    BetaStoreError,
    SqlAlchemyBetaFactoryStore,
    day_of,
)
from tests._helpers.statements import recorded_statements
from tests.db.test_envelope import _XorCipher
from tests.factory.conftest import FakeClock
from tests.factory.test_notifications import _Board


@pytest.fixture(autouse=True)
def _refusals(monkeypatch: pytest.MonkeyPatch) -> Counter[str]:
    counted: Counter[str] = Counter()
    monkeypatch.setattr(hooks, "REFUSED", counted)
    return counted


def _selects(statements: list[str]) -> list[str]:
    return [statement for statement in statements if statement.lstrip().startswith("SELECT")]


def test_spend_reads_the_window_as_one_range(
    store: SqlAlchemyBetaFactoryStore,
    project: str,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Spend reads one bounded SQL range and excludes documents outside its day window."""
    today = day_of(clock.now)
    for day in (today - 3, today - 2, today - 1, today, today + 1):
        store.add_to_totals(
            project,
            "cost_day",
            {total_key(day, "a"): day - today + 10, total_key(day, "b"): 1},
            field="micros",
        )
    read: list[str] = []
    decode = store._doc

    def note_read(project_hex: str, kind: str, row: Any, *payload: Any) -> Any:
        read.append(row.doc_key.decode())
        return decode(project_hex, kind, row, *payload)

    monkeypatch.setattr(store, "_doc", note_read)
    with recorded_statements(engines=[store._engine]) as statements:
        result = spend(store, project, days=2, now=clock.now)
    assert result["by_day"] == [
        {"day": today - 1, "micros": 10},
        {"day": today, "micros": 11},
    ]
    assert result["total_micros"] == 21 and type(result["total_micros"]) is int
    assert (result["first_day"], result["last_day"]) == (today - 1, today)
    assert result["unit"] == "micro_usd" and result["approximate"] is True
    assert result["approximation_reasons"] == ["lossy_collection"]
    # One query, and the documents of days before and after the window are never read.
    selects = _selects(statements)
    assert len(selects) == 1 and "LIMIT" in selects[0].upper()
    assert read == [total_key(day, root) for day in (today - 1, today) for root in "ab"]
    assert spend(store, project, days=400, now=clock.now)["total_micros"] == 7 + 8 + 9 + 10 + 4
    for days in (0, -1, 401):
        with pytest.raises(BetaStoreError):
            spend(store, project, days=days, now=clock.now)


def test_days_of_different_lengths_keep_their_order(
    store: SqlAlchemyBetaFactoryStore,
    project: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Day 10000 has one more digit than day 9999. Without the zero padding, "10000:"
    # would sort before "9999:", and a range from one to the other would hold nothing.
    """Zero-padded day keys preserve spend window order across a digit boundary."""
    monkeypatch.setattr(cost, "PAGE_MAX", 1)
    store.add_to_totals(
        project,
        "cost_day",
        {total_key(day, "root"): day - 9_997 for day in (9_998, 9_999, 10_000, 10_001)},
        field="micros",
    )
    assert total_key(9_999, "root") == "009999:root"
    with recorded_statements(engines=[store._engine]) as statements:
        result = spend(store, project, days=2, now=10_000 * 86_400 + 1)
    assert result["by_day"] == [{"day": 9_999, "micros": 2}, {"day": 10_000, "micros": 3}]
    assert result["total_micros"] == 5 and len(_selects(statements)) == 2


_principal: ContextVar[int | None] = ContextVar("test_cost_principal", default=None)


@contextmanager
def _principal_scope(workspace_id: int) -> Iterator[None]:
    """The background principal a deployment's provider enters for a workspace."""
    token = _principal.set(workspace_id)
    try:
        yield
    finally:
        _principal.reset(token)


class _PrincipalCipher(_XorCipher):
    """A key service that refuses to seal a payload without a background principal."""

    def encrypt(self, plaintext: bytes) -> tuple[dict[str, str], bytes]:
        if _principal.get() is None:
            raise EnvelopeCipherUnavailableError("no principal")
        return super().encrypt(plaintext)


def test_a_flush_writes_its_totals_under_the_background_scope(db_uri: str) -> None:
    """The flush thread has no request, so it enters the background scope like other workers."""
    board = _Board(db_uri)
    runtime = board.factory
    project = board.project()
    session = board.conversations.get_conversation(board.session(project))
    assert session is not None
    runtime.start_beta_hooks()
    set_envelope_cipher(_PrincipalCipher("factory"), domain=FACTORY_ENVELOPE_DOMAIN)
    set_background_scope(_principal_scope)
    try:
        runtime.cost_delta(session, None, 0.25)
        assert runtime._stores["cost_buffer"].flush() == 1
        with _principal_scope(DEFAULT_WORKSPACE_ID):
            assert cost.spend(runtime.beta, project.id)["total_micros"] == 250_000
    finally:
        set_background_scope(None)
        set_envelope_cipher(None, domain=FACTORY_ENVELOPE_DOMAIN)
        runtime.close()


def test_a_scope_that_cannot_open_drops_only_its_own_totals(db_uri: str) -> None:
    """A provider outage counts that chunk as dropped; the flush goes on to the next project."""
    board = _Board(db_uri)
    runtime = board.factory
    projects = [board.project(), board.project()]
    sessions = [board.conversations.get_conversation(board.session(p)) for p in projects]
    entries: list[int] = []

    def provider(workspace_id: int) -> AbstractContextManager[None]:
        entries.append(workspace_id)
        if len(entries) == 1:
            raise EnvelopeCipherUnavailableError("key service unavailable")
        return nullcontext()

    runtime.start_beta_hooks()
    set_background_scope(provider)
    try:
        for session in sessions:
            assert session is not None
            runtime.cost_delta(session, None, 0.25)
        buffer = runtime._stores["cost_buffer"]
        assert buffer.flush() == 1
        assert buffer.dropped == 1 and len(entries) == 2
        written = [cost.spend(runtime.beta, p.id)["total_micros"] for p in projects]
        assert sorted(written) == [0, 250_000]
    finally:
        set_background_scope(None)
        runtime.close()
