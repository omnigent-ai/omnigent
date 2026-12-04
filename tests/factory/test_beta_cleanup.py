"""Deleting a project removes every beta kind and stream it wrote, wherever it lives."""

from __future__ import annotations

import uuid
from collections.abc import Iterator

import pytest
import sqlalchemy as sa

from omnigent.db.beta_factory_models import SqlBetaFactoryDoc, SqlBetaFactoryEvent
from omnigent.db.db_models import workspace_scope
from omnigent.db.utils import get_or_create_engine
from omnigent.factory.beta import cleanup, kinds
from omnigent.factory.beta.kinds import Scope
from omnigent.factory.beta.store import (
    WORKSPACE_SCOPE,
    SqlAlchemyBetaFactoryStore,
    paired_kinds,
)

ALICE = "alice@example.com"


@pytest.fixture(autouse=True)
def _beta_registry() -> Iterator[None]:
    """The registry as shipped, so every real kind and stream is written and deleted."""
    with workspace_scope(0):
        yield


def _rows(db_uri: str, model: type, scope_id: str) -> int:
    with get_or_create_engine(db_uri).connect() as connection:
        count = sa.select(sa.func.count()).select_from(model).where(model.project_id == scope_id)
        return connection.execute(count).scalar_one()


def _scopes(store: SqlAlchemyBetaFactoryStore, project: str) -> dict[Scope, str]:
    user = store.ensure_user_scope(ALICE)
    assert user is not None
    return {Scope.PROJECT: project, Scope.USER: user, Scope.WORKSPACE: WORKSPACE_SCOPE}


def _claim_key(project: str) -> str:
    """The key of the claims *project*'s documents hold."""
    return "C" + project[:10].upper()


def _write_everything(store: SqlAlchemyBetaFactoryStore, project: str) -> None:
    """Every key shape of every kind, an event of every stream and an item of every queue.

    Each claim is written with the document that holds it, through the paired write.
    """
    scopes = _scopes(store, project)
    for name, kind in kinds.DOC_KINDS.items():
        if (holder := kind.held_by) is not None:
            key = kinds.DOC_KINDS[holder.kind].key.example()
            payload = {"v": 1, holder.key_field: _claim_key(project)}
            assert store.put_with_claim(project, holder.kind, key, payload, claim_kind=name)
        elif name not in paired_kinds():
            for shape in kind.key.shapes:
                key = ":".join(part.example for part in shape)
                assert store.put_doc(scopes[kind.scope], name, key, {"v": 1}) is True
    for stream in kinds.EVENT_STREAMS:
        assert store.append_events(project, stream, [{"v": 1}]) == 1
    for queue in kinds.QUEUES:
        assert store.enqueue(queue, project, {"v": 1}) is not None


def test_a_project_delete_leaves_nothing_of_any_kind_or_stream(
    db_uri: str, closed: set[str], store: SqlAlchemyBetaFactoryStore
) -> None:
    project, other = uuid.uuid4().hex, uuid.uuid4().hex
    _write_everything(store, project)
    _write_everything(store, other)

    assert cleanup.delete_project(store, project, max_batches=50) is True

    assert _rows(db_uri, SqlBetaFactoryDoc, project) == 0
    assert _rows(db_uri, SqlBetaFactoryEvent, project) == 0
    # Kinds kept outside the project expire on their own, the project's claims included.
    scopes = _scopes(store, project)
    for name, kind in kinds.DOC_KINDS.items():
        if kind.scope is not Scope.PROJECT:
            key = _claim_key(project) if kind.held_by is not None else kind.key.example()
            doc = store.get_doc(scopes[kind.scope], name, key)
            assert doc is not None and doc.expires_day is not None
    # Queue items go when a worker claims them, since the deleted project's gate is closed.
    closed.add(project)
    for queue in kinds.QUEUES:
        assert [item.project_id for item in store.claim(queue)] == [other]
        assert store.claim(queue) == []
    # The other project kept everything.
    assert _rows(db_uri, SqlBetaFactoryEvent, other) == len(kinds.EVENT_STREAMS)
    for name, kind in kinds.DOC_KINDS.items():
        if kind.scope is Scope.PROJECT:
            assert store.get_doc(other, name, kind.key.example()) is not None


def test_a_large_cleanup_stops_at_its_batches_for_the_sweep_to_finish(
    db_uri: str, store: SqlAlchemyBetaFactoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.factory.beta import store as beta_store

    monkeypatch.setattr(beta_store, "DELETE_BATCH", 1)
    project = uuid.uuid4().hex
    _write_everything(store, project)
    assert cleanup.delete_project(store, project, max_batches=2) is False
    while cleanup.delete_project_batch(store, project):
        pass
    assert _rows(db_uri, SqlBetaFactoryDoc, project) == 0
