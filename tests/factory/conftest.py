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
    external_id,
    key_format,
)
from omnigent.factory.beta.store import SqlAlchemyBetaFactoryStore
from tests._helpers.factory_key import run_factory_decrypt_audit
from tests.factory._beta_helpers import FakeClock

#: Test kinds' keys: short readable tokens, so the tests read plainly.
TEST_KEY = key_format(external_id("test_key", r"\S+", "k"))


@pytest.fixture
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


@pytest.fixture(autouse=True)
def _factory_decrypt_audit(request: pytest.FixtureRequest) -> Iterator[None]:
    """Fail any Factory test whose sealed settings decrypt on an event loop's thread."""
    yield from run_factory_decrypt_audit(request)
