"""Deleting a project removes every beta kind and stream it wrote, wherever it lives."""

from __future__ import annotations

import uuid
from collections.abc import Iterator

import pytest
import sqlalchemy as sa

from omnigent.db import envelope
from omnigent.db.beta_factory_models import SqlBetaFactoryDoc, SqlBetaFactoryEvent
from omnigent.db.db_models import workspace_scope
from omnigent.db.envelope import EnvelopeCipherUnavailableError
from omnigent.db.utils import get_or_create_engine
from omnigent.factory.beta import cleanup, kinds
from omnigent.factory.beta.kinds import Scope
from omnigent.factory.beta.store import WORKSPACE_SCOPE, SqlAlchemyBetaFactoryStore
from tests.db.test_envelope import _XorCipher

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
        Scope.USER: store.ensure_user_scope(ALICE),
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
            doc = store.get_doc(store.get_user_scope(ALICE), name, kind.key.example())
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


@pytest.mark.parametrize("unavailable_read", [1, 2])
def test_cleanup_preserves_both_documents_until_the_cipher_recovers(
    db_uri: str,
    store: SqlAlchemyBetaFactoryStore,
    monkeypatch: pytest.MonkeyPatch,
    unavailable_read: int,
) -> None:
    project, channel = uuid.uuid4().hex, "C0PROJECT"
    cipher = _XorCipher()
    monkeypatch.setattr(envelope, "_cipher", cipher)
    store.put_doc(project, "slack_binding", kinds.ID.example, {"v": 1, "channel_id": channel})
    store.put_doc(WORKSPACE_SCOPE, "slack_channel", channel, {"v": 1, "project_id": project})
    before = [_rows(db_uri, SqlBetaFactoryDoc, scope) for scope in (project, WORKSPACE_SCOPE)]
    decrypt, calls = cipher.decrypt, 0

    def unavailable(metadata: dict[str, str], ciphertext: bytes) -> bytes:
        nonlocal calls
        calls += 1
        if calls == unavailable_read:
            raise EnvelopeCipherUnavailableError("cipher temporarily unavailable")
        return decrypt(metadata, ciphertext)

    with monkeypatch.context() as patch:
        patch.setattr(cipher, "decrypt", unavailable)
        with pytest.raises(EnvelopeCipherUnavailableError):
            cleanup.delete_project(store, project, max_batches=50)
    assert [
        _rows(db_uri, SqlBetaFactoryDoc, scope) for scope in (project, WORKSPACE_SCOPE)
    ] == before
    assert calls == unavailable_read
    assert store.get_doc(project, "slack_binding", kinds.ID.example) is not None
    assert store.get_doc(WORKSPACE_SCOPE, "slack_channel", channel) is not None

    assert cleanup.delete_project(store, project, max_batches=50) is True
    assert store.get_doc(project, "slack_binding", kinds.ID.example) is None
    assert store.get_doc(WORKSPACE_SCOPE, "slack_channel", channel) is None


@pytest.mark.parametrize("damaged_kind", ["slack_binding", "slack_channel"])
def test_cleanup_still_removes_the_owner_when_a_payload_is_damaged(
    db_uri: str, store: SqlAlchemyBetaFactoryStore, damaged_kind: str
) -> None:
    project, channel = uuid.uuid4().hex, "C0PROJECT"
    store.put_doc(project, "slack_binding", kinds.ID.example, {"v": 1, "channel_id": channel})
    store.put_doc(WORKSPACE_SCOPE, "slack_channel", channel, {"v": 1, "project_id": project})
    with get_or_create_engine(db_uri).begin() as connection:
        connection.execute(
            sa.update(SqlBetaFactoryDoc)
            .where(SqlBetaFactoryDoc.kind == kinds.DOC_KINDS[damaged_kind].code)
            .values(payload=sa.type_coerce(b"damaged", sa.LargeBinary))
        )
    assert cleanup.delete_project(store, project, max_batches=50) is True
    assert _rows(db_uri, SqlBetaFactoryDoc, project) == 0
    assert _rows(db_uri, SqlBetaFactoryDoc, WORKSPACE_SCOPE) > 0
