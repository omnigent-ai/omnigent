"""Shared setup for the beta store tests: test kinds, a settable clock and a gate."""

from __future__ import annotations

import uuid
from collections.abc import Iterator

import pytest

from omnigent.db.db_models import workspace_scope
from omnigent.factory.beta import kinds
from omnigent.factory.beta.kinds import (
    DocKind,
    EventStream,
    Scope,
    WorkQueue,
    external_id,
    key_format,
)
from omnigent.factory.beta.store import SqlAlchemyBetaFactoryStore

#: Test kinds' keys: short readable tokens, so the tests read plainly.
TEST_KEY = key_format(external_id("test_key", "[0-9A-Za-z_.:-]+", "k"))


class FakeClock:
    def __init__(self) -> None:
        self.now = 1_800_000_000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture(autouse=True)
def _beta_registry(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    # High codes, clear of the kinds features register.
    monkeypatch.setitem(kinds.DOC_KINDS, "note", DocKind(code=901, cap=5, key=TEST_KEY))
    monkeypatch.setitem(
        kinds.DOC_KINDS, "seen", DocKind(code=902, cap=50, key=TEST_KEY, ttl_days=30)
    )
    for name, code, scope in (("user_note", 903, Scope.USER), ("ws_note", 904, Scope.WORKSPACE)):
        kind = DocKind(code=code, cap=5, key=TEST_KEY, scope=scope, ttl_days=30)
        monkeypatch.setitem(kinds.DOC_KINDS, name, kind)
    stream = EventStream(code=901, ttl_days=30, day_cap=8, rows_per_second=1.0, burst=6)
    monkeypatch.setitem(kinds.EVENT_STREAMS, "usage", stream)
    jobs = WorkQueue(code=901, max_attempts=3, lease_seconds=60, backoff_seconds=10)
    monkeypatch.setitem(kinds.QUEUES, "jobs", jobs)
    with workspace_scope(0):
        yield


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def closed() -> set[str]:
    return set()


@pytest.fixture
def store(db_uri: str, clock: FakeClock, closed: set[str]) -> Iterator[SqlAlchemyBetaFactoryStore]:
    beta = SqlAlchemyBetaFactoryStore(
        db_uri, gate=lambda project: project not in closed, clock=clock
    )
    yield beta
    beta.close()


@pytest.fixture
def project() -> str:
    return uuid.uuid4().hex
