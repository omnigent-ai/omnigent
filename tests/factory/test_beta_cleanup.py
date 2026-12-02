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
    Claimed,
    SqlAlchemyBetaFactoryStore,
    paired_kinds,
    user_scope,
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


def _write_everything(store: SqlAlchemyBetaFactoryStore, project: str, channel: str) -> None:
    """One document of every kind, an event of every stream and an item of every queue.

    Each owned kind is written with its owner, through the paired write; *channel* is
    the owned document's key.
    """
    scopes = {
        Scope.PROJECT: project,
        Scope.USER: user_scope(ALICE),
        Scope.WORKSPACE: WORKSPACE_SCOPE,
    }
    for name, kind in kinds.DOC_KINDS.items():
        if (owner := kind.owned_by) is not None:
            key = kinds.DOC_KINDS[owner.kind].key.example()
            payload = {"v": 1, owner.key_field: channel}
            assert store.put_with_reverse_doc(project, owner.kind, key, payload, reverse_kind=name)
        elif name not in paired_kinds():
            assert store.put_doc(scopes[kind.scope], name, kind.key.example(), {"v": 1}) is True
    for stream in kinds.EVENT_STREAMS:
        assert store.append_events(project, stream, [{"v": 1}]) == 1
    for queue in kinds.QUEUES:
        assert store.enqueue(queue, project, {"v": 1}) is not None


def test_a_project_delete_leaves_nothing_of_any_kind_or_stream(
    db_uri: str, closed: set[str], store: SqlAlchemyBetaFactoryStore
) -> None:
    project, other = uuid.uuid4().hex, uuid.uuid4().hex
    _write_everything(store, project, "C0PROJECT")
    _write_everything(store, other, "C0OTHER")
    # A binding whose channel another project has claimed since leaves that claim. The
    # other project could take it over because this one has no projects row.
    taken = "C0TAKEN"
    for owner, binding in ((project, kinds.ID.example[::-1]), (other, uuid.uuid4().hex)):
        payload = {"v": 1, "channel_id": taken}
        store.put_with_reverse_doc(
            owner, "slack_binding", binding, payload, reverse_kind="slack_channel"
        )

    assert cleanup.delete_project(store, project, max_batches=50) is True

    assert _rows(db_uri, SqlBetaFactoryDoc, project) == 0
    assert _rows(db_uri, SqlBetaFactoryEvent, project) == 0
    claims = {doc.key for doc in store.list_docs(WORKSPACE_SCOPE, "slack_channel").items}
    assert claims == {"C0OTHER", taken}
    # The removed claim is gone, not left behind: another project claims the channel afresh.
    payload = {"v": 1, "channel_id": "C0PROJECT"}
    claimed = store.put_with_reverse_doc(
        other, "slack_binding", uuid.uuid4().hex, payload, reverse_kind="slack_channel"
    )
    assert claimed == Claimed(took_over=False)
    # Kinds kept outside the project expire on their own.
    for name, kind in kinds.DOC_KINDS.items():
        if kind.scope is Scope.USER:
            doc = store.get_doc(user_scope(ALICE), name, kind.key.example())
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
    _write_everything(store, project, "C0PROJECT")
    assert cleanup.delete_project(store, project, max_batches=2) is False
    while cleanup.delete_project_batch(store, project):
        pass
    assert _rows(db_uri, SqlBetaFactoryDoc, project) == 0
    assert store.list_docs(WORKSPACE_SCOPE, "slack_channel").items == []
