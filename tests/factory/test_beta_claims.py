"""Binding/claim lifecycle and lock ordering use the real store."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
import sqlalchemy as sa

from omnigent.db.beta_factory_models import SqlBetaFactoryDoc
from omnigent.db.utils import get_or_create_engine
from omnigent.factory.beta import kinds
from omnigent.factory.beta import store as beta_store
from omnigent.factory.beta.kinds import COUNTER_KIND_CODE
from omnigent.factory.beta.store import (
    WORKSPACE_SCOPE,
    Claimed,
    SqlAlchemyBetaFactoryStore,
    day_of,
)
from tests.factory._beta_helpers import FakeClock

pytestmark = pytest.mark.usefixtures("_beta_registry")

BINDING, CLAIM = "slack_binding", "slack_channel"
CLAIM_TTL_DAYS = 30


def _link(store: SqlAlchemyBetaFactoryStore, project: str, binding: str, channel: str) -> Any:
    payload = {"v": 1, "channel_id": channel}
    return store.put_with_claim(project, BINDING, binding, payload, claim_kind=CLAIM)


def _unlink(store: SqlAlchemyBetaFactoryStore, project: str, binding: str) -> Any:
    return store.delete_with_claim(project, BINDING, binding, claim_kind=CLAIM)


def _claims(store: SqlAlchemyBetaFactoryStore) -> dict[str, dict[str, Any]]:
    return {doc.key: doc.payload for doc in store.list_docs(WORKSPACE_SCOPE, CLAIM).items}


def _code(kind: str) -> int:
    return kinds.DOC_KINDS[kind].code


def _counted(db_uri: str, scope: str, kind: str, workspace: int = 0) -> int:
    """The store's own count of *scope*'s *kind* documents."""
    key = _code(kind).to_bytes(2, "big")
    docs = SqlBetaFactoryDoc
    stmt = sa.select(docs.payload).where(
        docs.workspace_id == workspace,
        docs.project_id == scope,
        docs.kind == COUNTER_KIND_CODE,
        docs.doc_key == key,
    )
    with get_or_create_engine(db_uri).connect() as connection:
        payload = connection.execute(stmt).scalar()
    return 0 if payload is None else payload["n"]


def _expiry(db_uri: str, channel: str, workspace: int = 0) -> int | None:
    """The stored expiry day of *channel*'s claim, or ``None`` when it has no claim."""
    docs = SqlBetaFactoryDoc
    stmt = sa.select(docs.expires_day).where(
        docs.workspace_id == workspace,
        docs.project_id == WORKSPACE_SCOPE,
        docs.kind == _code(CLAIM),
        docs.doc_key == channel.encode(),
    )
    with get_or_create_engine(db_uri).connect() as connection:
        return connection.execute(stmt).scalar()


def test_a_binding_and_its_claim_are_written_moved_and_deleted_together(
    db_uri: str, store: SqlAlchemyBetaFactoryStore, project: str, clock: FakeClock
) -> None:
    """Moving or deleting a real binding keeps its claim and document counters consistent."""
    binding = uuid.uuid4().hex
    assert _link(store, project, binding, "C0FIRST") == Claimed(took_over=False)
    # Writing it again keeps the claim it holds.
    assert _link(store, project, binding, "C0FIRST") == Claimed(took_over=False)
    claim = {"v": 1, "project_id": project, "holder_key": binding}
    assert _claims(store) == {"C0FIRST": claim}
    assert _expiry(db_uri, "C0FIRST") == day_of(clock.now) + CLAIM_TTL_DAYS
    # Naming another channel moves the claim, releasing the first.
    assert _link(store, project, binding, "C0SECOND") == Claimed(took_over=False)
    assert _claims(store) == {"C0SECOND": claim}
    assert _counted(db_uri, WORKSPACE_SCOPE, CLAIM) == 1

    assert _unlink(store, project, binding) == {"v": 1, "channel_id": "C0SECOND"}
    assert _claims(store) == {} and store.get_doc(project, BINDING, binding) is None
    assert _counted(db_uri, WORKSPACE_SCOPE, CLAIM) == _counted(db_uri, project, BINDING) == 0
    assert _unlink(store, project, binding) is None


def test_a_moved_binding_locks_both_claims_before_any_counter(
    store: SqlAlchemyBetaFactoryStore, project: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A binding move locks both claim keys before changing shared counters."""
    binding = uuid.uuid4().hex
    _link(store, project, binding, "C0FIRST")
    order: list[str] = []
    locked, move = beta_store._locked_payload, SqlAlchemyBetaFactoryStore._move_counter

    def lock(session: Any, pk: Any) -> Any:
        order.append(pk[-1].right.value.decode())
        return locked(session, pk)

    def count(self: SqlAlchemyBetaFactoryStore, *args: Any) -> None:
        order.append("counter")
        move(self, *args)

    monkeypatch.setattr(beta_store, "_locked_payload", lock)
    monkeypatch.setattr(SqlAlchemyBetaFactoryStore, "_move_counter", count)
    assert _link(store, project, binding, "C0SECOND") == Claimed(took_over=False)
    assert order[:3] == [binding, "C0SECOND", "C0FIRST"]
    assert set(order[3:]) == {"counter"}
