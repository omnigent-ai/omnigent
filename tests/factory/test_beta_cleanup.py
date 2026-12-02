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
from omnigent.factory.beta.kinds import DocKind, Scope
from omnigent.factory.beta.store import WORKSPACE_SCOPE, SqlAlchemyBetaFactoryStore, user_scope
from tests.factory.conftest import TEST_KEY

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
    """One document of every kind, an event of every stream and an item of every queue."""
    scopes = {
        Scope.PROJECT: project,
        Scope.USER: user_scope(ALICE),
        Scope.WORKSPACE: WORKSPACE_SCOPE,
    }
    # The fields the Slack channel cleaner follows: binding to channel, channel to project.
    payloads = {
        "slack_binding": {"v": 1, "channel_id": channel},
        "slack_channel": {"v": 1, "project_id": project},
    }
    for name, kind in kinds.DOC_KINDS.items():
        key = channel if name == "slack_channel" else kind.key.example()
        payload = payloads.get(name, {"v": 1})
        assert store.put_doc(scopes[kind.scope], name, key, payload) is True
    for stream in kinds.EVENT_STREAMS:
        assert store.append_events(project, stream, [{"v": 1}]) == 1
    for queue in kinds.QUEUES:
        assert store.enqueue(queue, project, {"v": 1}) is not None


def test_every_kind_outside_a_project_expires_or_has_a_cleaner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert cleanup.uncleaned_kinds() == []
    orphan = DocKind(code=950, cap=1, key=TEST_KEY, scope=Scope.WORKSPACE)
    monkeypatch.setitem(kinds.DOC_KINDS, "orphan", orphan)
    assert cleanup.uncleaned_kinds() == ["orphan"]


def test_a_project_delete_leaves_nothing_of_any_kind_or_stream(
    db_uri: str, closed: set[str], store: SqlAlchemyBetaFactoryStore
) -> None:
    project, other = uuid.uuid4().hex, uuid.uuid4().hex
    _write_everything(store, project, "C0PROJECT")
    _write_everything(store, other, "C0OTHER")
    # A binding whose channel another project has claimed since leaves that claim.
    taken = "C0TAKEN"
    store.put_doc(project, "slack_binding", kinds.ID.example[::-1], {"v": 1, "channel_id": taken})
    store.put_doc(WORKSPACE_SCOPE, "slack_channel", taken, {"v": 1, "project_id": other})

    assert cleanup.delete_project(store, project, max_batches=50) is True

    assert _rows(db_uri, SqlBetaFactoryDoc, project) == 0
    assert _rows(db_uri, SqlBetaFactoryEvent, project) == 0
    claims = {doc.key for doc in store.list_docs(WORKSPACE_SCOPE, "slack_channel").items}
    assert claims == {"C0OTHER", taken}
    # Each removed claim also left the workspace's counters, so it frees its place.
    assert store.put_doc(WORKSPACE_SCOPE, "slack_channel", "C0PROJECT", {"v": 1}) is True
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
