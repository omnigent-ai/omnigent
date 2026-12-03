"""A project document and the workspace-wide claim it holds: written and deleted
together, taken over only once the holder is gone, and kept in step by the sweep."""

from __future__ import annotations

import dataclasses
import uuid
from typing import Any

import pytest
import sqlalchemy as sa

from omnigent.db import envelope
from omnigent.db.beta_factory_models import SqlBetaFactoryDoc
from omnigent.db.db_models import SqlProject, workspace_scope
from omnigent.db.envelope import EnvelopeCipherUnavailableError
from omnigent.db.utils import get_or_create_engine
from omnigent.factory.beta import cleanup, kinds
from omnigent.factory.beta import store as beta_store
from omnigent.factory.beta.kinds import COUNTER_KIND_CODE, DocKind, HeldBy, Scope
from omnigent.factory.beta.store import (
    WORKSPACE_SCOPE,
    BetaCapError,
    BetaClaimTakenError,
    BetaStoreError,
    Claimed,
    SqlAlchemyBetaFactoryStore,
    day_of,
    paired_kinds,
)
from omnigent.factory.beta.workers import Pacing, run_purge, run_sweep
from tests.db.test_envelope import _XorCipher
from tests.factory._beta_helpers import FakeClock, _docs, _statements
from tests.factory.conftest import TEST_KEY

pytestmark = pytest.mark.usefixtures("_beta_registry")

BINDING, CLAIM = "slack_binding", "slack_channel"
CLAIM_TTL_DAYS = 30


def _live(db_uri: str, *projects: str, workspace: int = 0) -> None:
    with get_or_create_engine(db_uri).begin() as connection:
        for project in projects:
            connection.execute(
                sa.insert(SqlProject).values(
                    workspace_id=workspace, id=project, name=project, created_at=0
                )
            )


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


def _damage(db_uri: str, scope: str, kind: str) -> None:
    """Replace the payloads of *scope*'s *kind* documents with bytes no reader can open."""
    docs = SqlBetaFactoryDoc
    damaged = sa.literal(b"\x01\x00not a compression frame", sa.LargeBinary)
    with get_or_create_engine(db_uri).begin() as connection:
        changed = connection.execute(
            sa.update(docs)
            .where(docs.project_id == scope, docs.kind == _code(kind))
            .values(payload=damaged)
        )
        assert changed.rowcount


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


def _outage(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Encrypt what's written from now on; the returned call makes it unreadable for now."""
    cipher = _XorCipher()
    monkeypatch.setattr(envelope, "_cipher", cipher)

    def unavailable(_metadata: dict[str, str], _ciphertext: bytes) -> bytes:
        raise EnvelopeCipherUnavailableError("the key service is down")

    return lambda patch: patch.setattr(cipher, "decrypt", unavailable)


def _sweep(store: SqlAlchemyBetaFactoryStore) -> int:
    return run_sweep(store, holder="worker", sleep=lambda _seconds: None)


def test_a_binding_and_its_claim_are_written_moved_and_deleted_together(
    db_uri: str, store: SqlAlchemyBetaFactoryStore, project: str, clock: FakeClock
) -> None:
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
    holder, taker, other, third = (uuid.uuid4().hex for _ in range(4))
    _live(db_uri, holder, taker, other, third)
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
    assert _claims(store)["C0SHARED"] == {"v": 1, "project_id": taker, "holder_key": taken}
    # Cleaning up the deleted project later leaves the claim it lost.
    assert cleanup.delete_project(store, holder, max_batches=5) is True
    assert _claims(store)["C0SHARED"]["project_id"] == taker

    # A claim whose binding is lost or damaged for good, with its project still there,
    # is taken over too.
    lost = (SqlBetaFactoryDoc.project_id == other) & (SqlBetaFactoryDoc.kind == _code(BINDING))
    _link(store, other, uuid.uuid4().hex, "C0LOST")
    with get_or_create_engine(db_uri).begin() as connection:
        assert connection.execute(sa.delete(SqlBetaFactoryDoc).where(lost)).rowcount == 1
    _link(store, third, uuid.uuid4().hex, "C0DAMAGED")
    _damage(db_uri, third, BINDING)
    for channel in ("C0LOST", "C0DAMAGED"):
        assert _link(store, taker, uuid.uuid4().hex, channel) == Claimed(took_over=True)
        assert _claims(store)[channel]["project_id"] == taker


def test_a_damaged_claim_is_refused_until_it_expires(
    db_uri: str, store: SqlAlchemyBetaFactoryStore, clock: FakeClock
) -> None:
    """Nobody can tell who holds a damaged claim, so it's kept from everyone, its
    holder included, until the purge removes it by its stored expiry day."""
    holder, taker = uuid.uuid4().hex, uuid.uuid4().hex
    _live(db_uri, holder, taker)
    binding = uuid.uuid4().hex
    _link(store, holder, binding, "C0DAMAGED")
    _damage(db_uri, WORKSPACE_SCOPE, CLAIM)

    for project, key in ((taker, uuid.uuid4().hex), (holder, binding)):
        with pytest.raises(BetaClaimTakenError):
            _link(store, project, key, "C0DAMAGED")
    # The sweep neither renews nor releases it.
    expires = _expiry(db_uri, "C0DAMAGED")
    clock.now += 86_400
    assert _sweep(store) == 0 and _expiry(db_uri, "C0DAMAGED") == expires
    # Unlinking removes the binding and leaves the claim.
    assert _unlink(store, holder, binding) == {"v": 1, "channel_id": "C0DAMAGED"}
    assert _expiry(db_uri, "C0DAMAGED") == expires

    clock.now += CLAIM_TTL_DAYS * 86_400
    assert run_purge(store, holder="worker") == 1
    assert _counted(db_uri, WORKSPACE_SCOPE, CLAIM) == 0
    assert _link(store, taker, uuid.uuid4().hex, "C0DAMAGED") == Claimed(took_over=False)


def test_nothing_is_decided_while_the_cipher_is_unavailable(
    db_uri: str,
    store: SqlAlchemyBetaFactoryStore,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A takeover, an unlink and the sweep all leave both documents as they are."""
    fail = _outage(monkeypatch)
    holder, taker = uuid.uuid4().hex, uuid.uuid4().hex
    _live(db_uri, holder, taker)
    binding = uuid.uuid4().hex
    _link(store, holder, binding, "C0HELD")
    clock.now += 86_400
    before = _docs(db_uri, WORKSPACE_SCOPE, _code(CLAIM)), _docs(db_uri, holder, _code(BINDING))

    with monkeypatch.context() as patch:
        fail(patch)
        with pytest.raises(EnvelopeCipherUnavailableError):
            _link(store, taker, uuid.uuid4().hex, "C0HELD")
        with pytest.raises(EnvelopeCipherUnavailableError):
            _unlink(store, holder, binding)
        assert _sweep(store) == 0
    assert store.list_docs(taker, BINDING).items == []
    assert (
        _docs(db_uri, WORKSPACE_SCOPE, _code(CLAIM)),
        _docs(db_uri, holder, _code(BINDING)),
    ) == (before)

    # Once the cipher is back, the sweep renews the claim and the unlink goes through.
    assert _sweep(store) == 0
    assert _expiry(db_uri, "C0HELD") == day_of(clock.now) + CLAIM_TTL_DAYS
    assert _unlink(store, holder, binding) == {"v": 1, "channel_id": "C0HELD"}
    assert _claims(store) == {}


def test_plain_writes_refuse_a_claim_and_the_kind_that_holds_it(
    store: SqlAlchemyBetaFactoryStore, project: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pairs come from the registry, so a pair added later is refused the same way."""
    holder = DocKind(code=905, cap=5, key=TEST_KEY)
    claim = DocKind(
        code=906,
        cap=5,
        key=TEST_KEY,
        scope=Scope.WORKSPACE,
        ttl_days=30,
        held_by=HeldBy("pair_holder", "target"),
    )
    monkeypatch.setitem(kinds.DOC_KINDS, "pair_holder", holder)
    monkeypatch.setitem(kinds.DOC_KINDS, "pair_claim", claim)
    paired = paired_kinds()
    assert paired == {BINDING, CLAIM, "pair_holder", "pair_claim"}
    scopes = {Scope.PROJECT: project, Scope.WORKSPACE: WORKSPACE_SCOPE}
    for name in paired:
        kind = kinds.DOC_KINDS[name]
        scope, key = scopes[kind.scope], kind.key.example()
        with pytest.raises(BetaStoreError, match=f"^{name} documents are written and deleted"):
            store.put_doc(scope, name, key, {"v": 1, "channel_id": "C0X", "target": "k"})
        with pytest.raises(BetaStoreError, match=f"^{name} documents are written and deleted"):
            store.delete_doc(scope, name, key)

    # The paired writes still change them.
    payload = {"v": 1, "target": "k"}
    assert store.put_with_claim(project, "pair_holder", "o", payload, claim_kind="pair_claim")
    assert [doc.key for doc in store.list_docs(WORKSPACE_SCOPE, "pair_claim").items] == ["k"]
    assert store.delete_with_claim(project, "pair_holder", "o", claim_kind="pair_claim") == payload
    assert store.list_docs(WORKSPACE_SCOPE, "pair_claim").items == []


def test_paired_writes_are_gated_by_the_project_and_check_their_input(
    store: SqlAlchemyBetaFactoryStore, project: str, closed: set[str]
) -> None:
    binding = uuid.uuid4().hex
    for payload in ({"v": 1}, {"v": 1, "channel_id": "general chat"}):
        with pytest.raises(BetaStoreError):
            store.put_with_claim(project, BINDING, binding, payload, claim_kind=CLAIM)
    with pytest.raises(BetaStoreError, match="aren't held by"):
        store.put_with_claim(
            project, "mandate_proposal", binding, {"v": 1, "channel_id": "C0X"}, claim_kind=CLAIM
        )

    closed.add(project)
    with _statements([store._engine]) as statements:
        assert _link(store, project, binding, "C0GATED") is None
        assert _unlink(store, project, binding) is None
    assert statements == []


def test_the_sweep_renews_held_claims_and_releases_those_whose_holder_is_gone(
    db_uri: str, store: SqlAlchemyBetaFactoryStore, clock: FakeClock
) -> None:
    live, deleted, unbound, moved, damaged = (uuid.uuid4().hex for _ in range(5))
    _live(db_uri, live, unbound, moved, damaged)
    for project, channel in (
        (live, "C0LIVE"),
        (deleted, "C0DELETED"),
        (unbound, "C0UNBOUND"),
        (moved, "C0MOVED"),
        (damaged, "C0DAMAGED"),
    ):
        _link(store, project, uuid.uuid4().hex, channel)
    docs = SqlBetaFactoryDoc
    bindings = docs.kind == _code(BINDING)
    with get_or_create_engine(db_uri).begin() as connection:
        # A binding that's gone, and one that names another channel now.
        connection.execute(sa.delete(docs).where(bindings, docs.project_id == unbound))
        connection.execute(
            sa.update(docs)
            .where(bindings, docs.project_id == moved)
            .values(payload={"v": 1, "channel_id": "C0ELSEWHERE"})
        )
    _damage(db_uri, damaged, BINDING)
    written = day_of(clock.now) + CLAIM_TTL_DAYS

    # The same day, a held claim's expiry is already current, so nothing is written for it.
    # The sweep also clears the deleted project's own rows: its binding and two counters.
    with _statements([store._engine]) as statements:
        assert _sweep(store) == 4 + 3
    assert list(_claims(store)) == ["C0LIVE"] and _expiry(db_uri, "C0LIVE") == written
    assert _counted(db_uri, WORKSPACE_SCOPE, CLAIM) == 1
    renewals = [s for s in statements if s.startswith("UPDATE beta_factory_docs SET expires_day")]
    assert renewals == []

    # A day later it's renewed, and it's never released while its binding names it.
    clock.now += 86_400
    assert _sweep(store) == 0
    assert _expiry(db_uri, "C0LIVE") == written + 1
    clock.now += (CLAIM_TTL_DAYS + 5) * 86_400
    assert _sweep(store) == 0 and run_purge(store, holder="worker") == 0
    assert list(_claims(store)) == ["C0LIVE"]

    # Without the sweep, a claim expires 30 days after its last renewal.
    clock.now += (CLAIM_TTL_DAYS + 1) * 86_400
    assert run_purge(store, holder="worker") == 1
    assert _claims(store) == {} and _counted(db_uri, WORKSPACE_SCOPE, CLAIM) == 0


def test_the_sweep_walks_each_workspace_s_claims_in_pages_and_resumes(
    db_uri: str,
    store: SqlAlchemyBetaFactoryStore,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(beta_store, "DELETE_BATCH", 2)
    monkeypatch.setattr(beta_store, "SWEEP_PAGE_MAX", 2)
    channels = {0: ["C0A", "C0B", "C0C"], 4: ["C4A"], 9: ["C9A", "C9B"]}
    gone = uuid.uuid4().hex
    for workspace, names in channels.items():
        with workspace_scope(workspace):
            for channel in names:
                _link(store, gone, uuid.uuid4().hex, channel)
    # Workspaces between them hold other beta rows, but no claims.
    for workspace in (1, 2, 3, 6):
        with workspace_scope(workspace):
            store.put_doc(uuid.uuid4().hex, "note", "k", {"v": 1})
            store.put_doc(WORKSPACE_SCOPE, "ws_note", "k", {"v": 1})
    kept = uuid.uuid4().hex
    _live(db_uri, kept, workspace=9)
    with workspace_scope(9):
        _link(store, kept, uuid.uuid4().hex, "C9KEPT")

    pages: list[tuple[int, str | None]] = []
    sweep_claims = store.sweep_claims

    def recorded(claim_kind: str, after: str | None = None) -> Any:
        pages.append((beta_store.current_workspace_id(), after))
        return sweep_claims(claim_kind, after)

    monkeypatch.setattr(store, "sweep_claims", recorded)
    elapsed = [0.0]

    def monotonic() -> float:
        elapsed[0] += 1
        return elapsed[0]

    def left() -> int:
        return sum(_counted(db_uri, WORKSPACE_SCOPE, CLAIM, workspace) for workspace in channels)

    # Each run's budget covers a few steps, so the walk takes several runs, each
    # resuming where the last one stopped.
    runs = 0
    while left() > 1:
        runs += 1
        assert runs < 60
        run_sweep(
            store,
            holder="worker",
            pacing=Pacing(budget_seconds=12, slow_batch_seconds=60),
            monotonic=monotonic,
            sleep=lambda _seconds: None,
        )
    assert runs > 1
    assert [workspace for workspace, _ in pages] == [0, 0, 4, 9, 9]
    assert [after for _, after in pages] == [None, b"C0B".hex(), None, None, b"C9B".hex()]
    for workspace in channels:
        with workspace_scope(workspace):
            assert list(_claims(store)) == (["C9KEPT"] if workspace == 9 else [])
            expected = 1 if workspace == 9 else 0
            assert _counted(db_uri, WORKSPACE_SCOPE, CLAIM, workspace) == expected
