"""A project document and its workspace-scope claim: written together, or not at all."""

from __future__ import annotations

import dataclasses
import uuid
from typing import Any

import pytest
import sqlalchemy as sa

from omnigent.db.beta_factory_models import SqlBetaFactoryDoc
from omnigent.db.db_models import SqlProject
from omnigent.db.utils import get_or_create_engine
from omnigent.factory.beta import cleanup, kinds
from omnigent.factory.beta.kinds import COUNTER_KIND_CODE, DocKind, OwnedBy, Scope
from omnigent.factory.beta.store import (
    WORKSPACE_SCOPE,
    BetaCapError,
    BetaClaimTakenError,
    BetaStoreError,
    Claimed,
    SqlAlchemyBetaFactoryStore,
    paired_kinds,
)
from tests.factory.conftest import TEST_KEY
from tests.factory.test_beta_store import _statements

BINDING, CLAIM = "slack_binding", "slack_channel"


def _live(db_uri: str, *projects: str) -> None:
    with get_or_create_engine(db_uri).begin() as connection:
        for project in projects:
            connection.execute(
                sa.insert(SqlProject).values(id=project, name=project, created_at=0)
            )


def _link(store: SqlAlchemyBetaFactoryStore, project: str, binding: str, channel: str) -> Any:
    payload = {"v": 1, "channel_id": channel}
    return store.put_with_reverse_doc(project, BINDING, binding, payload, reverse_kind=CLAIM)


def _claims(store: SqlAlchemyBetaFactoryStore) -> dict[str, dict[str, Any]]:
    return {doc.key: doc.payload for doc in store.list_docs(WORKSPACE_SCOPE, CLAIM).items}


def _code(kind: str) -> int:
    return kinds.DOC_KINDS[kind].code


def _counted(db_uri: str, scope: str, kind: str) -> int:
    """The store's own count of *scope*'s *kind* documents."""
    key = _code(kind).to_bytes(2, "big")
    docs = SqlBetaFactoryDoc
    stmt = sa.select(docs.payload).where(
        docs.project_id == scope, docs.kind == COUNTER_KIND_CODE, docs.doc_key == key
    )
    with get_or_create_engine(db_uri).connect() as connection:
        payload = connection.execute(stmt).scalar()
    return 0 if payload is None else payload["n"]


def test_a_binding_and_its_claim_are_written_moved_and_deleted_together(
    db_uri: str, store: SqlAlchemyBetaFactoryStore, project: str
) -> None:
    binding = uuid.uuid4().hex
    assert _link(store, project, binding, "C0FIRST") == Claimed(took_over=False)
    # Writing it again keeps the claim it holds.
    assert _link(store, project, binding, "C0FIRST") == Claimed(took_over=False)
    claim = {"v": 1, "project_id": project, "owner_key": binding}
    assert _claims(store) == {"C0FIRST": claim}
    # Naming another channel moves the claim, releasing the first.
    assert _link(store, project, binding, "C0SECOND") == Claimed(took_over=False)
    assert _claims(store) == {"C0SECOND": claim}
    assert _counted(db_uri, WORKSPACE_SCOPE, CLAIM) == 1

    removed = store.delete_with_reverse_doc(project, BINDING, binding, reverse_kind=CLAIM)
    assert removed == {"v": 1, "channel_id": "C0SECOND"}
    assert _claims(store) == {} and store.get_doc(project, BINDING, binding) is None
    assert _counted(db_uri, WORKSPACE_SCOPE, CLAIM) == _counted(db_uri, project, BINDING) == 0
    assert store.delete_with_reverse_doc(project, BINDING, binding, reverse_kind=CLAIM) is None


@pytest.mark.parametrize("failure", ["claim-cap", "binding-cap", "binding-error"])
def test_a_failed_write_of_either_document_leaves_neither(
    db_uri: str,
    store: SqlAlchemyBetaFactoryStore,
    project: str,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    """The claim is written first and the binding second; either can fail."""
    first = uuid.uuid4().hex
    _link(store, project, first, "C0FIRST")
    with monkeypatch.context() as patch:
        if failure == "binding-error":
            upsert, calls = SqlAlchemyBetaFactoryStore._upsert, []

            def fail_second(self: SqlAlchemyBetaFactoryStore, *args: Any) -> None:
                calls.append(args)
                if len(calls) == 2:
                    raise RuntimeError("the database went away")
                upsert(self, *args)

            patch.setattr(SqlAlchemyBetaFactoryStore, "_upsert", fail_second)
            expected: type[Exception] = RuntimeError
        else:
            kind = BINDING if failure == "binding-cap" else CLAIM
            patch.setitem(kinds.DOC_KINDS, kind, dataclasses.replace(kinds.DOC_KINDS[kind], cap=1))
            expected = BetaCapError
        with pytest.raises(expected):
            _link(store, project, uuid.uuid4().hex, "C0SECOND")

    assert list(_claims(store)) == ["C0FIRST"]
    assert [doc.key for doc in store.list_docs(project, BINDING).items] == [first]
    assert _counted(db_uri, WORKSPACE_SCOPE, CLAIM) == _counted(db_uri, project, BINDING) == 1


def test_a_claim_is_taken_over_only_once_its_holder_is_gone(
    db_uri: str, store: SqlAlchemyBetaFactoryStore
) -> None:
    holder, taker, other = (uuid.uuid4().hex for _ in range(3))
    _live(db_uri, holder, taker, other)
    held, taken = uuid.uuid4().hex, uuid.uuid4().hex
    _link(store, holder, held, "C0SHARED")

    # Live holders keep their claim, even against another link of their own project.
    for project in (taker, holder):
        with pytest.raises(BetaClaimTakenError):
            _link(store, project, taken, "C0SHARED")
        assert store.get_doc(project, BINDING, taken) is None
    assert _claims(store)["C0SHARED"]["project_id"] == holder

    # The holder's project is deleted, but its rows aren't cleaned up yet.
    with get_or_create_engine(db_uri).begin() as connection:
        connection.execute(sa.delete(SqlProject).where(SqlProject.id == holder))
    assert _link(store, taker, taken, "C0SHARED") == Claimed(took_over=True)
    assert _claims(store)["C0SHARED"] == {"v": 1, "project_id": taker, "owner_key": taken}
    # Cleaning up the deleted project later leaves the claim it lost.
    assert cleanup.delete_project(store, holder, max_batches=5) is True
    assert _claims(store)["C0SHARED"]["project_id"] == taker

    # A claim whose binding was lost, with its project still there, is taken over too.
    _link(store, other, uuid.uuid4().hex, "C0LOST")
    lost = (SqlBetaFactoryDoc.project_id == other) & (SqlBetaFactoryDoc.kind == _code(BINDING))
    with get_or_create_engine(db_uri).begin() as connection:
        assert connection.execute(sa.delete(SqlBetaFactoryDoc).where(lost)).rowcount == 1
    assert _link(store, taker, uuid.uuid4().hex, "C0LOST") == Claimed(took_over=True)
    assert _claims(store)["C0LOST"]["project_id"] == taker


def test_plain_writes_refuse_both_kinds_of_every_owned_pair(
    store: SqlAlchemyBetaFactoryStore, project: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pairs come from the registry, so a pair added later is refused the same way."""
    owner = DocKind(code=905, cap=5, key=TEST_KEY)
    owned = DocKind(
        code=906,
        cap=5,
        key=TEST_KEY,
        scope=Scope.WORKSPACE,
        owned_by=OwnedBy("pair_owner", "target"),
    )
    monkeypatch.setitem(kinds.DOC_KINDS, "pair_owner", owner)
    monkeypatch.setitem(kinds.DOC_KINDS, "pair_owned", owned)
    paired = paired_kinds()
    assert {BINDING, CLAIM, "pair_owner", "pair_owned"} <= paired
    assert not {"note", "ws_note", "mandate_proposal"} & paired
    scopes = {Scope.PROJECT: project, Scope.WORKSPACE: WORKSPACE_SCOPE}
    for name in paired:
        kind = kinds.DOC_KINDS[name]
        scope, key = scopes[kind.scope], kind.key.example()
        with pytest.raises(BetaStoreError, match=f"^{name} documents are written and deleted"):
            store.put_doc(scope, name, key, {"v": 1, "channel_id": "C0X", "target": "k"})
        with pytest.raises(BetaStoreError, match=f"^{name} documents are written and deleted"):
            store.delete_doc(scope, name, key)

    # The paired writes, and the project-delete cleaner, still change them.
    binding = uuid.uuid4().hex
    _link(store, project, binding, "C0PAIRED")
    assert store.delete_with_reverse_doc(project, BINDING, binding, reverse_kind=CLAIM)
    payload = {"v": 1, "target": "k"}
    assert store.put_with_reverse_doc(
        project, "pair_owner", "o", payload, reverse_kind="pair_owned"
    )
    _link(store, project, binding, "C0PAIRED")
    assert set(_claims(store)) == {"C0PAIRED"}
    assert cleanup.delete_project(store, project, max_batches=5) is True
    assert _claims(store) == {} and store.list_docs(project, BINDING).items == []
    assert store.list_docs(WORKSPACE_SCOPE, "pair_owned").items == []


def test_paired_writes_are_gated_by_the_project_and_check_their_input(
    store: SqlAlchemyBetaFactoryStore, project: str, closed: set[str]
) -> None:
    binding = uuid.uuid4().hex
    for payload in ({"v": 1}, {"v": 1, "channel_id": "general chat"}):
        with pytest.raises(BetaStoreError):
            store.put_with_reverse_doc(project, BINDING, binding, payload, reverse_kind=CLAIM)
    with pytest.raises(BetaStoreError, match="aren't owned by"):
        store.put_with_reverse_doc(
            project, "mandate_proposal", binding, {"v": 1, "channel_id": "C0X"}, reverse_kind=CLAIM
        )

    closed.add(project)
    with _statements([store._engine]) as statements:
        assert _link(store, project, binding, "C0GATED") is None
        assert store.delete_with_reverse_doc(project, BINDING, binding, reverse_kind=CLAIM) is None
    assert statements == []
