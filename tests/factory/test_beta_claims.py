"""Binding/claim lifecycle, cleanup refusals and lock ordering use the real store."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
import sqlalchemy as sa

from omnigent.db.beta_factory_models import SqlBetaFactoryDoc
from omnigent.db.db_models import current_workspace_id
from omnigent.db.envelope import EnvelopeCipherUnavailableError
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
from omnigent.factory.beta.workers import run_sweep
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


@pytest.mark.parametrize("failure", ["refusal", "cipher", "storage"])
def test_cleanup_refusal_skips_one_project_and_still_walks_claims(
    store: SqlAlchemyBetaFactoryStore,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failure: str,
) -> None:
    from omnigent.errors import ErrorCode, OmnigentError

    # Both projects are deleted. Their bindings and claims outlive them.
    refused, healthy = "1" * 32, "2" * 32
    for project_id, channel in ((refused, "C0REFUSED"), (healthy, "C0HEALTHY")):
        store.put_with_claim(
            project_id,
            "slack_binding",
            uuid.uuid4().hex,
            {"v": 1, "channel_id": channel},
            claim_kind="slack_channel",
        )
    for index in range(3):
        store.put_doc(healthy, "note", f"k{index}", {"v": 1})
    # The healthy project takes several delete batches, but preparation happens once.
    monkeypatch.setattr(beta_store, "DELETE_BATCH", 1)
    prepared = []

    def prepare(project_id: str) -> None:
        assert current_workspace_id() == 0
        prepared.append(project_id)
        if failure == "cipher":
            store.list_docs_after_gate(project_id, "slack_binding")
        elif project_id == refused:
            if failure == "storage":
                from sqlalchemy.exc import SQLAlchemyError

                raise SQLAlchemyError("private cleanup details")
            raise OmnigentError("private cleanup details", code=ErrorCode.CONFLICT)

    read_bindings = store.list_docs_after_gate

    def cipher_outage(project_id: str, *args: Any, **kwargs: Any) -> Any:
        if project_id == refused:
            raise EnvelopeCipherUnavailableError("private cleanup details")
        return read_bindings(project_id, *args, **kwargs)

    with monkeypatch.context() as fault:
        if failure == "cipher":
            fault.setattr(store, "list_docs_after_gate", cipher_outage)
        run_sweep(store, holder="cleanup-test", before_delete=prepare, sleep=lambda _seconds: None)
    assert prepared == [refused, healthy]
    assert store.list_docs(refused, "slack_binding").items
    assert store.list_docs(healthy, "slack_binding").items == []
    assert store.list_docs(healthy, "note").items == []
    # Claim cleanup must run even though a refused binding remains.
    for channel in ("C0REFUSED", "C0HEALTHY"):
        assert store.get_doc(WORKSPACE_SCOPE, "slack_channel", channel) is None
    assert refused in caplog.text and "Skipping beta cleanup" in caplog.text
    assert "private cleanup details" not in caplog.text
    # A completed pass resets its cursor, so the refused project is retried next time.
    assert store.acquire_lease("sweep", "cleanup-test", 1) == {}
    run_sweep(
        store, holder="cleanup-test", before_delete=prepared.append, sleep=lambda _seconds: None
    )
    assert prepared == [refused, healthy, refused]
    assert store.list_docs(refused, "slack_binding").items == []
