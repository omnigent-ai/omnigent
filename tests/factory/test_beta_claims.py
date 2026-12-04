"""A project document and the workspace-wide claim it holds: written and deleted
together, taken over only once the holder is gone, and kept in step by the sweep."""

from __future__ import annotations

import dataclasses
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

import pytest
import sqlalchemy as sa

from omnigent.db import envelope
from omnigent.db.beta_factory_models import SqlBetaFactoryDoc
from omnigent.db.db_models import SqlProject, workspace_scope
from omnigent.db.utils import get_or_create_engine
from omnigent.factory import background
from omnigent.factory.beta import cleanup, kinds
from omnigent.factory.beta import store as beta_store
from omnigent.factory.beta.kinds import COUNTER_KIND_CODE, DocKind, HeldBy, Scope
from omnigent.factory.beta.store import (
    WORKSPACE_SCOPE,
    BetaCapError,
    BetaClaimTakenError,
    BetaStoreError,
    BetaUnreadableCounterError,
    Claimed,
    PurgeBatch,
    SqlAlchemyBetaFactoryStore,
    cipher_unavailable,
    day_of,
    paired_kinds,
)
from omnigent.factory.beta.workers import Pacing, run_purge, run_sweep
from tests.db.test_envelope import _BatchCipher, _XorCipher
from tests.factory._beta_helpers import FakeClock, _cipher_down, _docs, _statements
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


def _damage(db_uri: str, scope: str, kind: str, payload: dict[str, Any] | None = None) -> None:
    """Replace the payloads of *scope*'s *kind* documents with *payload*, or with bytes
    no reader can open."""
    docs = SqlBetaFactoryDoc
    damaged = payload or sa.literal(b"\x01\x00not a compression frame", sa.LargeBinary)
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


def _encrypted(monkeypatch: pytest.MonkeyPatch, cipher: Any = None) -> Any:
    """Encrypt what's written from now on, with *cipher* or a new one; returns it."""
    cipher = cipher or _XorCipher()
    monkeypatch.setitem(envelope._ciphers, envelope.FACTORY_ENVELOPE_DOMAIN, cipher)
    return cipher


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


@pytest.mark.parametrize("batched", [False, True])
def test_claims_renew_and_links_move_with_a_separate_factory_key(
    db_uri: str,
    store: SqlAlchemyBetaFactoryStore,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
    batched: bool,
) -> None:
    cipher_type = _BatchCipher if batched else _XorCipher
    monkeypatch.setitem(
        envelope._ciphers, envelope.DEFAULT_ENVELOPE_DOMAIN, cipher_type("default")
    )
    monkeypatch.setitem(
        envelope._ciphers, envelope.FACTORY_ENVELOPE_DOMAIN, cipher_type("factory")
    )
    holder, taker, binding = (uuid.uuid4().hex for _ in range(3))
    _live(db_uri, holder, taker)
    assert _link(store, holder, binding, "C0FIRST") == Claimed(took_over=False)
    original_expiry = _expiry(db_uri, "C0FIRST")

    clock.now += 29 * 86_400
    assert store.sweep_claims(CLAIM) == PurgeBatch(0, 1, None)
    assert _expiry(db_uri, "C0FIRST") == day_of(clock.now) + CLAIM_TTL_DAYS
    assert _expiry(db_uri, "C0FIRST") != original_expiry
    clock.now += 2 * 86_400
    assert run_purge(store, holder="worker") == 0
    with pytest.raises(BetaClaimTakenError):
        _link(store, taker, uuid.uuid4().hex, "C0FIRST")

    assert _link(store, holder, binding, "C0SECOND") == Claimed(took_over=False)
    assert _expiry(db_uri, "C0FIRST") is None
    assert _claims(store) == {"C0SECOND": {"v": 1, "project_id": holder, "holder_key": binding}}
    assert _unlink(store, holder, binding) == {"v": 1, "channel_id": "C0SECOND"}
    assert _claims(store) == {}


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

            def fail_second(self: SqlAlchemyBetaFactoryStore, *args: Any, **kwargs: Any) -> None:
                calls.append(args)
                if len(calls) == 2:
                    raise RuntimeError("the database went away")
                upsert(self, *args, **kwargs)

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
    holder, taker, other, third, vague = (uuid.uuid4().hex for _ in range(5))
    _live(db_uri, holder, taker, other, third, vague)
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

    # A binding that can be read but doesn't say which channel it names may still hold
    # one, so its claim is kept.
    _link(store, vague, uuid.uuid4().hex, "C0VAGUE")
    _damage(db_uri, vague, BINDING, {"v": 1})
    with pytest.raises(BetaClaimTakenError):
        _link(store, taker, uuid.uuid4().hex, "C0VAGUE")
    assert _claims(store)["C0VAGUE"]["project_id"] == vague

    moved = uuid.uuid4().hex
    _live(db_uri, moved)
    _link(store, moved, uuid.uuid4().hex, "C0MOVED")
    _damage(db_uri, moved, BINDING, {"v": 1, "channel_id": "C0ELSEWHERE"})
    replacement = uuid.uuid4().hex
    assert _link(store, taker, replacement, "C0MOVED") == Claimed(took_over=True)
    assert _claims(store)["C0MOVED"] == {
        "v": 1,
        "project_id": taker,
        "holder_key": replacement,
    }

    # Unsupported and malformed binding versions leave ownership undecidable.
    for version in (2, None):
        for matching in (True, False):
            future = uuid.uuid4().hex
            _live(db_uri, future)
            channel = "C0FUTURE" + str(version or 0) + str(int(matching))
            _link(store, future, uuid.uuid4().hex, channel)
            _damage(
                db_uri,
                future,
                BINDING,
                {"v": version, "channel_id": channel if matching else "C0ELSEWHERE"},
            )
            before = _claims(store)[channel]
            with pytest.raises(BetaClaimTakenError):
                _link(store, taker, uuid.uuid4().hex, channel)
            assert _claims(store)[channel] == before


@pytest.mark.parametrize("damage", ["undecodable", "malformed", "unsupported-version"])
def test_a_claim_that_doesn_t_say_who_holds_it_is_refused_until_it_expires(
    db_uri: str, store: SqlAlchemyBetaFactoryStore, clock: FakeClock, damage: str
) -> None:
    """Nobody can tell who holds it, so it's kept from everyone, its holder included,
    until the purge removes it by its stored expiry day. Its binding is still there."""
    holder, taker = uuid.uuid4().hex, uuid.uuid4().hex
    _live(db_uri, holder, taker)
    binding = uuid.uuid4().hex
    _link(store, holder, binding, "C0DAMAGED")
    payloads = {
        "undecodable": None,
        "malformed": {"v": 1},
        # A later version's claim, which may mean something this code can't read.
        "unsupported-version": {"v": 2, "project_id": holder, "holder_key": binding},
    }
    _damage(db_uri, WORKSPACE_SCOPE, CLAIM, payloads[damage])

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
    # The claim and its scope's two counters are deleted together.
    assert run_purge(store, holder="worker") == 3
    assert _counted(db_uri, WORKSPACE_SCOPE, CLAIM) == 0
    assert _link(store, taker, uuid.uuid4().hex, "C0DAMAGED") == Claimed(took_over=False)


@pytest.mark.parametrize("down", ["decrypt", "counter", "encrypt"])
def test_nothing_is_decided_while_the_cipher_is_unavailable(
    db_uri: str,
    store: SqlAlchemyBetaFactoryStore,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
    down: str,
) -> None:
    """A link, an unlink and the sweep leave every document as it is, and each refusal
    still says the cipher was unavailable, whichever step met the outage."""
    cipher = _encrypted(monkeypatch)
    holder, taker = uuid.uuid4().hex, uuid.uuid4().hex
    _live(db_uri, holder, taker)
    binding = uuid.uuid4().hex
    _link(store, holder, binding, "C0HELD")
    abandoned = uuid.uuid4().hex
    _live(db_uri, abandoned)
    for channel in ("C0ABANDONED1", "C0ABANDONED2"):
        _link(store, abandoned, uuid.uuid4().hex, channel)
    docs = SqlBetaFactoryDoc
    with get_or_create_engine(db_uri).begin() as connection:
        connection.execute(sa.delete(docs).where(docs.project_id == abandoned))
    clock.now += 86_400

    def stored() -> list[Any]:
        scopes = ((WORKSPACE_SCOPE, CLAIM), (holder, BINDING), (taker, BINDING))
        return [_docs(db_uri, scope, _code(kind)) for scope, kind in scopes] + [
            _counted(db_uri, scope, kind) for scope, kind in scopes
        ]

    before = stored()
    attempts = [
        lambda: _link(store, taker, uuid.uuid4().hex, "C0NEW"),
        lambda: _unlink(store, holder, binding),
    ]
    if down == "decrypt":
        # Only a failed decrypt stops the lookup of who holds the channel.
        attempts.append(lambda: _link(store, taker, uuid.uuid4().hex, "C0HELD"))
    with monkeypatch.context() as patch:
        _cipher_down(patch, cipher, down)
        for attempt in attempts:
            with pytest.raises(Exception) as refused:
                attempt()
            assert cipher_unavailable(refused.value), refused.value
    assert stored() == before

    with monkeypatch.context() as patch:
        if down == "decrypt":
            _cipher_down(patch, cipher, down)
        else:
            count = store._count
            calls = 0

            def fail_after_first_release(*args: Any, **kwargs: Any) -> Any:
                nonlocal calls
                result = count(*args, **kwargs)
                calls += 1
                if calls == 1:
                    _cipher_down(patch, cipher, down)
                return result

            patch.setattr(store, "_count", fail_after_first_release)
        assert _sweep(store) == 0
    assert stored() == before

    # Once the cipher is back, the sweep renews the claim and the unlink goes through.
    assert _sweep(store) == 2
    assert _expiry(db_uri, "C0HELD") == day_of(clock.now) + CLAIM_TTL_DAYS
    assert _unlink(store, holder, binding) == {"v": 1, "channel_id": "C0HELD"}
    assert _claims(store) == {}


def test_a_damaged_counter_is_not_mistaken_for_an_outage(
    db_uri: str, store: SqlAlchemyBetaFactoryStore, project: str
) -> None:
    """Only an unreachable cipher is an outage. A counter that's damaged for good is
    still refused as it was."""
    _link(store, project, uuid.uuid4().hex, "C0FIRST")
    docs = SqlBetaFactoryDoc
    damaged = sa.literal(b"\x01\x00not a compression frame", sa.LargeBinary)
    with get_or_create_engine(db_uri).begin() as connection:
        counters = (docs.project_id == WORKSPACE_SCOPE) & (docs.kind == COUNTER_KIND_CODE)
        assert connection.execute(sa.update(docs).where(counters).values(payload=damaged)).rowcount
    with pytest.raises(BetaUnreadableCounterError) as refused:
        _link(store, project, uuid.uuid4().hex, "C0SECOND")
    assert not cipher_unavailable(refused.value)
    assert list(_claims(store)) == ["C0FIRST"]


def test_damaged_workspace_counters_do_not_stop_claim_renewals(
    db_uri: str,
    store: SqlAlchemyBetaFactoryStore,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for workspace in (4, 9):
        project = uuid.uuid4().hex
        _live(db_uri, project, workspace=workspace)
        with workspace_scope(workspace):
            _link(store, project, uuid.uuid4().hex, "C0HELD")
    docs = SqlBetaFactoryDoc
    with get_or_create_engine(db_uri).begin() as connection:
        connection.execute(
            sa.update(docs)
            .where(
                docs.workspace_id == 4,
                docs.project_id == WORKSPACE_SCOPE,
                docs.kind == COUNTER_KIND_CODE,
            )
            .values(payload=sa.literal(b"\x01\x00not a compression frame", sa.LargeBinary))
        )
    queue_states = []
    sweep_queue = store.sweep_queue

    def queue_swept(state: dict[str, Any]) -> Any:
        queue_states.append(dict(state))
        return sweep_queue(state)

    monkeypatch.setattr(store, "sweep_queue", queue_swept)
    clock.now += 86_400
    assert _sweep(store) == 0
    assert queue_states and all(state["claims_complete"] for state in queue_states)
    for workspace in (4, 9):
        assert _expiry(db_uri, "C0HELD", workspace) == day_of(clock.now) + CLAIM_TTL_DAYS
    with get_or_create_engine(db_uri).connect() as connection:
        rows = connection.execute(
            sa.select(
                docs.workspace_id, sa.type_coerce(docs.payload, sa.LargeBinary), docs.expires_day
            ).where(docs.project_id == WORKSPACE_SCOPE, docs.kind == COUNTER_KIND_CODE)
        ).all()
    assert len(rows) == 4
    assert all(row.expires_day == day_of(clock.now) + CLAIM_TTL_DAYS for row in rows)
    assert all(
        row[1] == b"\x01\x00not a compression frame" for row in rows if row.workspace_id == 4
    )


@pytest.mark.parametrize("down", [None, "decrypt", "encrypt", "create", "enter"])
def test_a_workspace_that_can_t_be_opened_doesn_t_hold_up_the_others(
    db_uri: str,
    store: SqlAlchemyBetaFactoryStore,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    down: str | None,
) -> None:
    """Claims use the background principal and workspace failures do not stop the walk."""
    cipher = _encrypted(monkeypatch)
    gone, live = uuid.uuid4().hex, uuid.uuid4().hex
    principal: ContextVar[int | None] = ContextVar("claim_principal", default=None)
    visited = []

    @contextmanager
    def scope(workspace: int) -> Any:
        if workspace == 4 and down == "enter":
            raise envelope.EnvelopeCipherUnavailableError("private principal details")
        token = principal.set(workspace)
        try:
            yield
        finally:
            principal.reset(token)

    def provider(workspace: int) -> Any:
        visited.append(workspace)
        if workspace == 4 and down == "create":
            raise envelope.EnvelopeCipherUnavailableError("private principal details")
        return scope(workspace)

    monkeypatch.setattr(background, "_provider", provider)
    for workspace in (4, 9):
        _live(db_uri, live, workspace=workspace)
        with workspace_scope(workspace):
            _link(store, gone, uuid.uuid4().hex, "C0GONE")
            _link(store, live, uuid.uuid4().hex, "C0HELD")
    original_expiry = day_of(clock.now) + CLAIM_TTL_DAYS
    clock.now += 86_400
    encrypt, decrypt = cipher.encrypt, cipher.decrypt

    def require_principal(operation: Any, name: str, *args: Any) -> Any:
        workspace = beta_store.current_workspace_id()
        if principal.get() != workspace or (workspace == 4 and down == name):
            raise RuntimeError("the key service is down")
        return operation(*args)

    monkeypatch.setattr(
        cipher, "encrypt", lambda *args: require_principal(encrypt, "encrypt", *args)
    )
    monkeypatch.setattr(
        cipher, "decrypt", lambda *args: require_principal(decrypt, "decrypt", *args)
    )
    queue_states = []
    sweep_queue = store.sweep_queue

    def queue_swept(state: dict[str, Any]) -> Any:
        result = sweep_queue(state)
        queue_states.append(dict(state))
        return result

    monkeypatch.setattr(store, "sweep_queue", queue_swept)
    monkeypatch.setattr(beta_store, "DELETE_BATCH", 1)
    pages = []
    sweep_claims = store.sweep_claims

    def page_swept(*args: Any, **kwargs: Any) -> Any:
        pages.append(beta_store.current_workspace_id())
        return sweep_claims(*args, **kwargs)

    monkeypatch.setattr(store, "sweep_claims", page_swept)
    acquire, release = store.acquire_lease, store.release_lease
    lease_operations = []

    def acquire_without_principal(*args: Any, **kwargs: Any) -> Any:
        assert principal.get() is None
        assert beta_store.current_workspace_id() == 0
        lease_operations.append("acquire")
        return acquire(*args, **kwargs)

    def release_without_principal(*args: Any, **kwargs: Any) -> Any:
        assert principal.get() is None
        assert beta_store.current_workspace_id() == 0
        lease_operations.append("release")
        return release(*args, **kwargs)

    monkeypatch.setattr(store, "acquire_lease", acquire_without_principal)
    monkeypatch.setattr(store, "release_lease", release_without_principal)
    _sweep(store)
    assert lease_operations.count("acquire") > 1 and lease_operations[-1] == "release"
    if down in ("decrypt", "encrypt"):
        assert pages[:2] == [4, 9] and pages.count(4) == 1
    assert _expiry(db_uri, "C0GONE", 9) is None
    assert (_expiry(db_uri, "C0GONE", 4) is not None) == (down is not None)
    for workspace in (4, 9):
        expected = original_expiry + (workspace == 9 or down is None)
        assert _expiry(db_uri, "C0HELD", workspace) == expected
    assert set(visited) == {4, 9} and principal.get() is None
    assert queue_states[-1]["queue_complete"] is True
    if down in ("create", "enter"):
        assert "Background principal unavailable in workspace 4" in caplog.text
        assert "private principal details" not in caplog.text


def test_the_sweep_opens_a_page_s_claims_and_their_holders_with_one_cipher_call_each(
    db_uri: str,
    store: SqlAlchemyBetaFactoryStore,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cipher = _encrypted(monkeypatch, _BatchCipher())
    first, second = uuid.uuid4().hex, uuid.uuid4().hex
    _live(db_uri, first, second)
    for project, channel in ((first, "C0A"), (first, "C0B"), (second, "C0C"), (second, "C0D")):
        _link(store, project, uuid.uuid4().hex, channel)
    clock.now += 86_400
    cipher.calls.clear()

    plans: list[Any] = []

    def explain(conn: Any, _cursor: Any, statement: str, parameters: Any, *_args: Any) -> None:
        if not statement.startswith(
            "SELECT beta_factory_docs.project_id, beta_factory_docs.doc_key,"
        ):
            return
        probe = conn.connection.cursor()
        try:
            probe.execute("EXPLAIN QUERY PLAN " + statement, parameters)
            plans.extend(probe.fetchall())
        finally:
            probe.close()

    sqlite = store._engine.dialect.name == "sqlite"
    if sqlite:
        sa.event.listen(store._engine, "before_cursor_execute", explain)
    try:
        with _statements([store._engine]) as statements:
            assert store.sweep_claims(CLAIM) == PurgeBatch(0, 4, None)
    finally:
        if sqlite:
            sa.event.remove(store._engine, "before_cursor_execute", explain)
    assert cipher.calls == [("decrypt", 0, 4), ("decrypt", 0, 4)]
    lookups = [
        statement
        for statement in statements
        if statement.startswith("SELECT beta_factory_docs.project_id, beta_factory_docs.doc_key,")
    ]
    assert len(lookups) == 1
    lookup = lookups[0]
    if sqlite:
        details = [str(row[-1]) for row in plans]
        searches = [detail for detail in details if "SEARCH" in detail]
        assert searches and all("doc_key=?" in detail for detail in searches), details
        assert not any("SCAN" in detail or "(workspace_id=?)" in detail for detail in details), (
            details
        )
    assert "(beta_factory_docs.project_id, beta_factory_docs.doc_key) IN" not in lookup
    assert lookup.count("beta_factory_docs.workspace_id =") == 2
    assert lookup.count("beta_factory_docs.kind =") == 2
    assert lookup.count("beta_factory_docs.project_id =") == 2
    assert lookup.count("beta_factory_docs.doc_key IN") == 2 and " OR " in lookup
    assert _expiry(db_uri, "C0A") == day_of(clock.now) + CLAIM_TTL_DAYS


def test_a_moved_binding_locks_both_claims_before_any_counter(
    store: SqlAlchemyBetaFactoryStore, project: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The sweep locks claims and then their counters. A write that locked a counter
    first could deadlock against it."""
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


def test_a_claim_written_since_it_was_looked_up_is_never_overwritten(
    db_uri: str, store: SqlAlchemyBetaFactoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A lookup that finds no claim locks nothing, so another project's write can commit
    the claim before this one's. The late write must see it, not replace it."""
    holder, late = uuid.uuid4().hex, uuid.uuid4().hex
    _live(db_uri, holder, late)
    _link(store, holder, uuid.uuid4().hex, "C0RACED")
    locked, missed = beta_store._locked_payload, []

    def looked_up_too_early(session: Any, pk: Any) -> Any:
        found = locked(session, pk)
        if pk[-1].right.value == b"C0RACED" and not missed:
            missed.append(found)
            return None
        return found

    monkeypatch.setattr(beta_store, "_locked_payload", looked_up_too_early)
    with pytest.raises(BetaClaimTakenError):
        _link(store, late, uuid.uuid4().hex, "C0RACED")
    assert len(missed) == 1 and _claims(store)["C0RACED"]["project_id"] == holder
    assert store.list_docs(late, BINDING).items == []
    assert _counted(db_uri, WORKSPACE_SCOPE, CLAIM) == 1 and _counted(db_uri, late, BINDING) == 0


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
        with pytest.raises(BetaStoreError):
            store.add_to_totals(scope, name, {key: 1}, field="n")
        with pytest.raises(BetaStoreError, match=f"^{name} documents are written and deleted"):
            store.reserve_doc(scope, name, key, {"v": 1}, marker=key, limits=())
        with pytest.raises(BetaStoreError, match=f"^{name} documents are written and deleted"):
            store.update_doc(scope, name, key, lambda payload: {**payload, "v": 1})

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
    live, deleted, unbound, moved, damaged, vague = (uuid.uuid4().hex for _ in range(6))
    _live(db_uri, live, unbound, moved, damaged, vague)
    for project, channel in (
        (live, "C0LIVE"),
        (deleted, "C0DELETED"),
        (unbound, "C0UNBOUND"),
        (moved, "C0MOVED"),
        (damaged, "C0DAMAGED"),
        (vague, "C0VAGUE"),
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
    # A binding that can be read but doesn't say which channel it names.
    _damage(db_uri, vague, BINDING, {"v": 1})
    future_channels = []
    for version in (2, None):
        for matching in (True, False):
            future = uuid.uuid4().hex
            _live(db_uri, future)
            channel = "C0FUTURE" + str(version or 0) + str(int(matching))
            _link(store, future, uuid.uuid4().hex, channel)
            _damage(
                db_uri,
                future,
                BINDING,
                {"v": version, "channel_id": channel if matching else "C0ELSEWHERE"},
            )
            future_channels.append(channel)
    written = day_of(clock.now) + CLAIM_TTL_DAYS

    # The same day, a held claim's expiry is already current, so nothing is written for it.
    # The sweep also clears the deleted project's own rows: its binding and two counters.
    with _statements([store._engine]) as statements:
        assert _sweep(store) == 4 + 3
    assert list(_claims(store)) == sorted(["C0LIVE", "C0VAGUE", *future_channels])
    assert _expiry(db_uri, "C0LIVE") == written
    assert _counted(db_uri, WORKSPACE_SCOPE, CLAIM) == 6
    renewals = [s for s in statements if s.startswith("UPDATE beta_factory_docs SET expires_day")]
    assert renewals == []

    # A day later it's renewed, and it's never released while its binding names it. The
    # claim whose binding doesn't say what it names is neither renewed nor released, so
    # it expires.
    clock.now += 86_400
    assert _sweep(store) == 0
    assert _expiry(db_uri, "C0LIVE") == written + 1 and _expiry(db_uri, "C0VAGUE") == written
    assert all(_expiry(db_uri, channel) == written for channel in future_channels)
    counters = _docs(db_uri, WORKSPACE_SCOPE, COUNTER_KIND_CODE)
    assert len(counters) == 2
    assert all(row == ({"v": 1, "n": 6}, written + 1) for row in counters.values())
    clock.now += (CLAIM_TTL_DAYS + 5) * 86_400
    assert _sweep(store) == 0 and run_purge(store, holder="worker") == 5
    assert list(_claims(store)) == ["C0LIVE"]

    # Without the sweep, a claim expires 30 days after its last renewal.
    clock.now += (CLAIM_TTL_DAYS + 1) * 86_400
    assert run_purge(store, holder="worker") == 3
    assert _claims(store) == {} and _counted(db_uri, WORKSPACE_SCOPE, CLAIM) == 0


@pytest.mark.parametrize("mixed_expiry", [False, True])
def test_renewed_claims_keep_counters_out_of_the_purge_expiry_range(
    db_uri: str,
    store: SqlAlchemyBetaFactoryStore,
    project: str,
    clock: FakeClock,
    mixed_expiry: bool,
) -> None:
    _live(db_uri, project)
    _link(store, project, uuid.uuid4().hex, "C0HELD")
    started = clock.now
    later = day_of(started) + 200
    docs = SqlBetaFactoryDoc
    counters = (
        docs.workspace_id == 0,
        docs.project_id == WORKSPACE_SCOPE,
        docs.kind == COUNTER_KIND_CODE,
    )
    if mixed_expiry:
        with get_or_create_engine(db_uri).begin() as connection:
            connection.execute(sa.update(docs).where(*counters).values(expires_day=None))
            connection.execute(
                sa.update(docs)
                .where(*counters, docs.doc_key == beta_store._TOTAL_KEY)
                .values(expires_day=later)
            )
    for elapsed in (1, 29, 31, 61):
        clock.now = started + elapsed * 86_400
        with _statements([store._engine]) as statements:
            assert _sweep(store) == 0
        renewals = [
            statement
            for statement in statements
            if statement.startswith("UPDATE beta_factory_docs SET expires_day")
            and "beta_factory_docs.expires_day IS NULL" in statement
        ]
        assert len(renewals) == 1
        renewal = renewals[0]
        assert "beta_factory_docs.doc_key) IN" not in renewal
        assert all(
            f"beta_factory_docs.{column} =" in renewal
            for column in ("workspace_id", "project_id", "kind")
        )
        assert "beta_factory_docs.doc_key IN" in renewal
        today = day_of(clock.now)
        assert _expiry(db_uri, "C0HELD") == today + CLAIM_TTL_DAYS
        stored = _docs(db_uri, WORKSPACE_SCOPE, COUNTER_KIND_CODE)
        assert len(stored) == 2
        assert all(
            expiry is not None and expiry >= today + CLAIM_TTL_DAYS
            for _, expiry in stored.values()
        )
        if mixed_expiry:
            assert stored[beta_store._TOTAL_KEY][1] == later
        with get_or_create_engine(db_uri).connect() as connection:
            assert (
                connection.execute(
                    sa.select(docs.doc_key).where(*counters, docs.expires_day < today)
                ).all()
                == []
            )
    with get_or_create_engine(db_uri).begin() as connection:
        connection.execute(sa.delete(docs).where(*counters))
    clock.now += 86_400
    assert _sweep(store) == 0
    assert _expiry(db_uri, "C0HELD") == day_of(clock.now) + CLAIM_TTL_DAYS
    assert _docs(db_uri, WORKSPACE_SCOPE, COUNTER_KIND_CODE) == {}


def test_workspace_counters_expire_after_the_last_claim(
    db_uri: str, store: SqlAlchemyBetaFactoryStore, project: str, clock: FakeClock
) -> None:
    _link(store, project, uuid.uuid4().hex, "C0EXPIRES")
    expiry = day_of(clock.now) + CLAIM_TTL_DAYS
    counters = _docs(db_uri, WORKSPACE_SCOPE, COUNTER_KIND_CODE)
    assert len(counters) == 2
    assert all(row == ({"v": 1, "n": 1}, expiry) for row in counters.values())
    clock.now += (CLAIM_TTL_DAYS + 1) * 86_400
    while store.purge_steps()[0]().deleted:
        pass
    assert _claims(store) == {}
    assert _docs(db_uri, WORKSPACE_SCOPE, COUNTER_KIND_CODE) == {}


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
    steps: list[str] = []
    sweep_claims, seek = store.sweep_claims, store.next_claim_workspace

    def recorded(claim_kind: str, after: str | None = None) -> Any:
        pages.append((beta_store.current_workspace_id(), after))
        steps.append("page")
        return sweep_claims(claim_kind, after)

    def sought(claim_kind: str, after: int | None = None) -> Any:
        found = seek(claim_kind, after)
        steps.append("seeks ran out" if found[0] is None and found[1] is not None else "seek")
        return found

    monkeypatch.setattr(store, "sweep_claims", recorded)
    monkeypatch.setattr(store, "next_claim_workspace", sought)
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
            sleep=lambda _seconds: steps.append("pause"),
        )
    assert runs > 1
    # A batch of seeks that finds no claims is paced like any other batch.
    ran_out = [index for index, step in enumerate(steps) if step == "seeks ran out"]
    assert ran_out and all(steps[index + 1] == "pause" for index in ran_out)
    assert [workspace for workspace, _ in pages] == [0, 0, 4, 9, 9]
    assert [after for _, after in pages] == [None, b"C0B".hex(), None, None, b"C9B".hex()]
    for workspace in channels:
        with workspace_scope(workspace):
            assert list(_claims(store)) == (["C9KEPT"] if workspace == 9 else [])
            expected = 1 if workspace == 9 else 0
            assert _counted(db_uri, WORKSPACE_SCOPE, CLAIM, workspace) == expected
