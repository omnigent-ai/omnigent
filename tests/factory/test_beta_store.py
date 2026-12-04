"""The beta Factory store: gated, capped, rate-limited documents and events on their own pool."""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import sys
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
import zstandard

import omnigent
from omnigent.db import envelope
from omnigent.db.account_authority import account_authority_scope
from omnigent.db.beta_factory_models import (
    SqlBetaFactoryDoc,
    SqlBetaFactoryEvent,
    SqlBetaFactoryQueue,
)
from omnigent.db.db_models import (
    SqlPreference,
    SqlUser,
    current_workspace_id,
    workspace_scope,
)
from omnigent.db.envelope import ENVELOPE_FORMAT, EnvelopeCipherUnavailableError
from omnigent.db.utils import get_or_create_engine
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.beta import kinds
from omnigent.factory.beta import store as beta_store
from omnigent.factory.beta.kinds import DocKind, Scope
from omnigent.factory.beta.store import (
    POOL_SIZE,
    USER_SCOPE_PREFIX,
    WORKSPACE_SCOPE,
    BetaCapError,
    BetaRateLimitError,
    BetaStoreError,
    BetaValueTooLargeError,
    SqlAlchemyBetaFactoryStore,
    WorkerLease,
    day_of,
    is_reserved_scope,
    paired_kinds,
)
from omnigent.server.auth import RESERVED_USER_LOCAL
from tests._helpers.statements import recorded_statements
from tests.db.test_envelope import _BatchCipher
from tests.db.test_migration_beta_factory_tables import _imported_modules
from tests.factory._beta_helpers import FakeClock, _docs
from tests.factory.conftest import TEST_KEY

pytestmark = pytest.mark.usefixtures("_beta_registry")


def _pages(fetch: Any) -> list[list[Any]]:
    pages, cursor = [], None
    while True:
        page = fetch(cursor)
        pages.append(page.items)
        if page.next_cursor is None:
            return pages
        cursor = page.next_cursor


def test_documents_replace_by_key_and_list_in_key_order(
    store: SqlAlchemyBetaFactoryStore,
    project: str,
    clock: FakeClock,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for key in ("b", "a:2", "a:1", "c"):
        assert store.put_doc(project, "note", key, {"v": 1, "text": key}) is True
    with get_or_create_engine(db_uri).begin() as connection:
        connection.execute(
            sa.update(SqlBetaFactoryDoc)
            .where(
                SqlBetaFactoryDoc.project_id == project,
                SqlBetaFactoryDoc.doc_key == b"c",
            )
            .values(payload=sa.type_coerce(b"damaged", sa.LargeBinary))
        )
    # A replacement must not even try to open the previous payload.
    with monkeypatch.context() as patch:

        def refuse_old_payload(_stored: bytes) -> None:
            pytest.fail("replacement decoded the previous payload")

        patch.setattr(beta_store, "_opened", refuse_old_payload)
        patch.setattr(beta_store, "_payload", refuse_old_payload)
        assert store.put_doc(project, "note", "c", {"v": 2, "text": "new"}) is True
    doc = store.get_doc(project, "note", "c")
    assert doc is not None and doc.payload == {"v": 2, "text": "new"} and doc.expires_day is None
    pages = _pages(lambda after: store.list_docs(project, "note", after=after, limit=3))
    assert [[doc.key for doc in page] for page in pages] == [["a:1", "a:2", "b"], ["c"]]
    assert [doc.key for doc in store.list_docs(project, "note", prefix="a:").items] == [
        "a:1",
        "a:2",
    ]
    # A range runs from the first key that starts with one prefix through the last key
    # that starts with another, and either end may be left open.
    ranged = store.list_docs(project, "note", first_prefix="a:2", last_prefix="b")
    assert [doc.key for doc in ranged.items] == ["a:2", "b"]
    assert [doc.key for doc in store.list_docs(project, "note", first_prefix="b").items] == [
        "b",
        "c",
    ]
    assert [doc.key for doc in store.list_docs(project, "note", last_prefix="a").items] == [
        "a:1",
        "a:2",
    ]
    store.put_doc(project, "seen", "x", {"v": 1})
    seen = store.get_doc(project, "seen", "x")
    assert seen is not None and seen.expires_day == day_of(clock.now) + 30
    assert store.delete_doc(project, "note", "b") is True
    assert store.delete_doc(project, "note", "b") is False
    with pytest.raises(BetaStoreError):
        store.put_doc(project, "note", "d", {"text": "unversioned"})
    with pytest.raises(BetaStoreError):
        store.put_doc(project, "unknown", "d", {"v": 1})


def test_insert_only_documents_preserve_existing_rows_and_caps(
    store: SqlAlchemyBetaFactoryStore,
    project: str,
    db_uri: str,
    closed: set[str],
) -> None:
    for index in range(5):
        assert store.put_doc(project, "note", f"k{index}", {"v": 2}, insert_only=True)
    before = _docs(db_uri, project, kinds.DOC_KINDS["note"].code)
    with recorded_statements(engines=[store._engine]) as statements:
        assert not store.put_doc(project, "note", "k0", {"v": 1}, insert_only=True)
    assert not any(
        sql.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")) for sql in statements
    )
    assert _docs(db_uri, project, kinds.DOC_KINDS["note"].code) == before
    with pytest.raises(BetaCapError):
        store.put_doc(project, "note", "k5", {"v": 1}, insert_only=True)
    assert {
        key: value[0]["n"]
        for key, value in _docs(db_uri, project, kinds.COUNTER_KIND_CODE).items()
    } == {kinds.DOC_KINDS["note"].code.to_bytes(2, "big"): 5, b"total": 5}
    closed.add(project)
    with recorded_statements(engines=[store._engine]) as statements:
        assert not store.put_doc(project, "note", "new", {"v": 1}, insert_only=True)
    assert statements == []


def test_document_caps_count_new_keys_exactly(
    store: SqlAlchemyBetaFactoryStore,
    project: str,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for index in range(5):
        assert store.put_doc(project, "note", f"k{index}", {"v": 1}, insert_only=True) is True
    assert store.put_doc(project, "note", "k0", {"v": 9}, insert_only=True) is False
    assert store.get_doc(project, "note", "k0").payload == {"v": 1}
    store.put_doc(project, "note", "k0", {"v": 2})
    with pytest.raises(BetaCapError):
        store.put_doc(project, "note", "k5", {"v": 1})
    assert store.delete_doc(project, "note", "k0") is True
    assert store.put_doc(project, "note", "k5", {"v": 1}) is True
    with get_or_create_engine(db_uri).begin() as connection:
        connection.execute(
            sa.update(SqlBetaFactoryDoc)
            .where(
                SqlBetaFactoryDoc.workspace_id == 0,
                SqlBetaFactoryDoc.project_id == project,
                SqlBetaFactoryDoc.kind == 901,
                SqlBetaFactoryDoc.doc_key == b"k1",
            )
            .values(doc_key=b"bad\xff", payload={"text": "no version"})
        )
    page = store.list_docs(project, "note")
    assert page.unreadable == 1 and b"bad\xff" in page.raw_keys
    assert store.delete_doc_by_raw_key(project, "note", b"bad\xff") is True
    assert store.delete_doc_by_raw_key(project, "note", b"bad\xff") is False
    assert store.put_doc(project, "note", "k6", {"v": 1}) is True
    assert store.put_doc(uuid.uuid4().hex, "note", "k6", {"v": 1}) is True

    # Writers race new keys past the cap of 5, and on an empty project they also
    # race to insert each counter row.
    contested, racing = uuid.uuid4().hex, 8
    barrier = threading.Barrier(racing, timeout=30)

    def put(index: int) -> bool:
        with workspace_scope(0):
            barrier.wait()
            try:
                return store.put_doc(contested, "note", f"r{index}", {"v": 1})
            except BetaCapError:
                return False

    with ThreadPoolExecutor(racing) as pool:
        assert sorted(pool.map(put, range(racing))) == [False] * 3 + [True] * 5
    assert len(store.list_docs(contested, "note").items) == 5
    counters = sa.select(SqlBetaFactoryDoc.doc_key, SqlBetaFactoryDoc.payload).where(
        SqlBetaFactoryDoc.project_id == contested,
        SqlBetaFactoryDoc.kind == kinds.COUNTER_KIND_CODE,
    )
    with get_or_create_engine(db_uri).connect() as connection:
        assert dict(connection.execute(counters).tuples().all()) == {
            (901).to_bytes(2, "big"): {"v": 1, "n": 5},
            b"total": {"v": 1, "n": 5},
        }

    monkeypatch.setattr(beta_store, "PROJECT_DOC_CAP", 6)
    assert store.put_doc(project, "seen", "s0", {"v": 1}) is True
    with pytest.raises(BetaCapError):
        store.put_doc(project, "seen", "s1", {"v": 1})
    assert [doc.key for doc in store.list_docs(project, "seen").items] == ["s0"]


def test_each_user_has_a_scope_with_caps_of_their_own(
    store: SqlAlchemyBetaFactoryStore,
) -> None:
    alice, bob = (
        store.ensure_user_scope("alice@example.com"),
        store.ensure_user_scope("bob@example.com"),
    )
    assert alice == store.ensure_user_scope("alice@example.com") and alice != bob
    digest = hashlib.sha256(b"alice@example.com").hexdigest()
    assert alice != USER_SCOPE_PREFIX + digest[:16] and len(alice) == 32
    assert all(
        is_reserved_scope(scope)
        for scope in (alice, store.ensure_user_scope(None), WORKSPACE_SCOPE)
    )
    assert not is_reserved_scope(uuid.uuid4().hex)
    for index in range(5):
        assert store.put_doc(alice, "user_note", f"k{index}", {"v": 1}) is True
    with pytest.raises(BetaCapError):
        store.put_doc(alice, "user_note", "k5", {"v": 1})
    # Keys need no user identifier: the scope already belongs to one user.
    assert store.put_doc(bob, "user_note", "k5", {"v": 1}) is True
    assert [doc.key for doc in store.list_docs(bob, "user_note").items] == ["k5"]


def test_a_missing_user_scope_read_runs_one_select_and_writes_nothing(
    store: SqlAlchemyBetaFactoryStore,
) -> None:
    # Warm the engine before counting application statements.
    with store._engine.connect():
        pass
    with recorded_statements(engines=[store._engine]) as statements:
        scope = store.get_user_scope("new@example.com")
        docs = [] if scope is None else store.list_docs(scope, "user_note").items
    assert scope is None and docs == []
    queries = [statement for statement in statements if not statement.startswith("PRAGMA")]
    assert len(queries) == 1
    assert queries[0].lstrip().upper().startswith("SELECT")
    assert "preferences" in queries[0]


def test_scope_bytes_are_random_and_persist_in_the_users_preference(
    store: SqlAlchemyBetaFactoryStore, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    draws = iter([b"abcdefgh", b"ijklmnop"])
    sizes = []

    def random_bytes(size: int) -> bytes:
        sizes.append(size)
        return next(draws)

    monkeypatch.setattr(beta_store.secrets, "token_bytes", random_bytes)
    alice = store.ensure_user_scope("alice@example.com")
    assert alice == USER_SCOPE_PREFIX + b"abcdefgh".hex()
    assert store.get_user_scope("alice@example.com") == alice
    with recorded_statements(engines=[store._engine]) as statements:
        assert store.ensure_user_scope("alice@example.com") == alice
    queries = [statement for statement in statements if not statement.startswith("PRAGMA")]
    assert len(queries) == 1 and queries[0].lstrip().startswith("SELECT")
    fresh = SqlAlchemyBetaFactoryStore(db_uri, gate=lambda _: True)
    try:
        assert fresh.get_user_scope("alice@example.com") == alice
        # A fresh preference namespace gives the same user an unrelated scope.
        with workspace_scope(2):
            assert fresh.get_user_scope("alice@example.com") is None
            assert (
                fresh.ensure_user_scope("alice@example.com")
                == USER_SCOPE_PREFIX + b"ijklmnop".hex()
            )
    finally:
        fresh.close()
    assert sizes == [8, 8]


@pytest.mark.parametrize(
    "stored",
    [
        "",
        WORKSPACE_SCOPE,
        "f" * 32,
        USER_SCOPE_PREFIX + "A" * 16,
        USER_SCOPE_PREFIX + "g" * 16,
        USER_SCOPE_PREFIX + "a" * 15,
        USER_SCOPE_PREFIX + "a" * 17,
        USER_SCOPE_PREFIX + "a" * 16 + "\n",
    ],
)
def test_invalid_stored_scopes_read_as_missing_and_are_replaced_on_write(
    store: SqlAlchemyBetaFactoryStore,
    db_uri: str,
    stored: str,
) -> None:
    user_id = "alice@example.com"
    engine = get_or_create_engine(db_uri)
    with engine.begin() as connection:
        connection.execute(
            sa.insert(SqlPreference).values(
                workspace_id=0,
                user_id=user_id,
                key="factory_user_scope",
                value=stored,
            )
        )
    assert store.get_user_scope(user_id) is None
    with engine.connect() as connection:
        assert connection.execute(sa.select(SqlPreference.value)).scalar_one() == stored
    scope = store.ensure_user_scope(user_id)
    assert scope is not None and scope != stored
    assert re.fullmatch(USER_SCOPE_PREFIX + r"[0-9a-f]{16}", scope)
    assert store.get_user_scope(user_id) == scope


@pytest.mark.parametrize("state", ["active", "deleted", "missing", "replaced"])
def test_creating_a_user_scope_requires_an_active_account(
    store: SqlAlchemyBetaFactoryStore,
    db_uri: str,
    state: str,
) -> None:
    user_id, generation = "alice@example.com", "a" * 32
    engine = get_or_create_engine(db_uri)
    if state != "missing":
        with engine.begin() as connection:
            connection.execute(
                sa.insert(SqlUser).values(
                    workspace_id=0,
                    id=user_id,
                    account_generation="b" * 32 if state == "replaced" else generation,
                    deleted_at=1 if state == "deleted" else None,
                )
            )
    with account_authority_scope(user_id, generation):
        if state == "active":
            assert store.ensure_user_scope(user_id) is not None
            return
        with pytest.raises(OmnigentError) as error:
            store.ensure_user_scope(user_id)
    assert error.value.code == ErrorCode.UNAUTHORIZED
    assert store.get_user_scope(user_id) is None
    with engine.connect() as connection:
        assert (
            connection.execute(sa.select(sa.func.count()).select_from(SqlPreference)).scalar_one()
            == 0
        )


def test_single_user_mode_uses_the_reserved_preference_namespace(
    store: SqlAlchemyBetaFactoryStore, db_uri: str
) -> None:
    scope = store.ensure_user_scope(None)
    assert scope is not None and store.get_user_scope(None) == scope
    with get_or_create_engine(db_uri).connect() as connection:
        row = connection.execute(
            sa.select(SqlPreference.user_id, SqlPreference.key, SqlPreference.value)
        ).one()
    assert tuple(row) == (RESERVED_USER_LOCAL, "factory_user_scope", scope)


def test_forgetting_a_scope_leaves_only_expiring_documents_and_counters(
    store: SqlAlchemyBetaFactoryStore,
    db_uri: str,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_id = "alice@example.com"
    old = store.ensure_user_scope(user_id)
    assert old is not None
    store.put_doc(old, "user_note", "k", {"v": 1})
    original_expiry = day_of(clock.now) + 30
    table = SqlBetaFactoryDoc
    with get_or_create_engine(db_uri).begin() as connection:
        connection.execute(
            sa.delete(SqlPreference).where(SqlPreference.key == "factory_user_scope")
        )
        assert set(
            connection.execute(
                sa.select(table.expires_day).where(table.project_id == old)
            ).scalars()
        ) == {original_expiry}
    assert store.get_user_scope(user_id) is None
    new = store.ensure_user_scope(user_id)
    assert new is not None and new != old
    assert store.list_docs(new, "user_note").items == []
    clock.now += 31 * 86_400
    # A full walk passes kept counters, then the next walk removes them.
    monkeypatch.setattr(beta_store, "DELETE_BATCH", 1)
    deleted = 0
    for _ in range(2):
        step = store.purge_steps()[0]
        while (batch := step()).scanned:
            deleted += batch.deleted
    assert deleted == 3
    with get_or_create_engine(db_uri).connect() as connection:
        assert (
            connection.execute(
                sa.select(sa.func.count()).select_from(table).where(table.project_id == old)
            ).scalar_one()
            == 0
        )
    assert store.get_user_scope(user_id) == new


@pytest.mark.parametrize("kind", ["user_note", "ws_note"])
def test_replacing_a_reserved_scope_document_keeps_its_counters_until_its_new_expiry(
    store: SqlAlchemyBetaFactoryStore,
    clock: FakeClock,
    db_uri: str,
    kind: str,
) -> None:
    scope = WORKSPACE_SCOPE if kind == "ws_note" else store.ensure_user_scope("alice@example.com")
    assert scope is not None
    for index in range(5):
        store.put_doc(scope, kind, f"k{index}", {"v": 1})
    clock.now += 29 * 86_400
    store.put_doc(scope, kind, "k0", {"v": 2})
    expiry = day_of(clock.now) + 30
    clock.now += 2 * 86_400
    assert store.purge_steps()[0]().deleted == 4
    table = SqlBetaFactoryDoc
    with get_or_create_engine(db_uri).connect() as connection:
        counters = connection.execute(
            sa.select(table.payload, table.expires_day).where(
                table.project_id == scope, table.kind == kinds.COUNTER_KIND_CODE
            )
        ).all()
    assert len(counters) == 2
    assert all(row.payload["n"] == 1 and row.expires_day == expiry for row in counters)
    assert store.get_doc(scope, kind, "k0") is not None
    store.delete_doc(scope, kind, "k0")
    clock.now += 29 * 86_400
    assert store.purge_steps()[0]().deleted == 2
    assert store.purge_steps()[0]().deleted == 0


@pytest.mark.parametrize("kind", ["note", "user_note", "ws_note"])
def test_counter_expiry_on_increments_and_decrements(
    store: SqlAlchemyBetaFactoryStore,
    project: str,
    clock: FakeClock,
    db_uri: str,
    kind: str,
) -> None:
    scope = {
        "note": project,
        "user_note": store.ensure_user_scope("alice@example.com"),
        "ws_note": WORKSPACE_SCOPE,
    }[kind]
    assert scope is not None
    reserved = kind != "note"
    expiry = day_of(clock.now) + 30 if reserved else None
    keys = (kinds.DOC_KINDS[kind].code.to_bytes(2, "big"), beta_store._TOTAL_KEY)
    store.put_doc(scope, kind, "a", {"v": 1})
    assert _docs(db_uri, scope, kinds.COUNTER_KIND_CODE) == {
        key: ({"v": 1, "n": 1}, expiry) for key in keys
    }
    clock.now += 86_400
    store.put_doc(scope, kind, "b", {"v": 1})
    expiry = day_of(clock.now) + 30 if reserved else None
    assert _docs(db_uri, scope, kinds.COUNTER_KIND_CODE) == {
        key: ({"v": 1, "n": 2}, expiry) for key in keys
    }
    clock.now += 86_400
    store.delete_doc(scope, kind, "a")
    assert _docs(db_uri, scope, kinds.COUNTER_KIND_CODE) == {
        key: ({"v": 1, "n": 1}, expiry) for key in keys
    }


def test_a_rewrite_between_purge_batches_keeps_its_place_under_the_caps(
    store: SqlAlchemyBetaFactoryStore,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scope = store.ensure_user_scope("alice@example.com")
    assert scope is not None
    for key in ("a", "b"):
        store.put_doc(scope, "user_note", key, {"v": 1})
    clock.now += 31 * 86_400
    monkeypatch.setattr(beta_store, "DELETE_BATCH", 1)
    step = store.purge_steps()[0]
    assert step().deleted == 0
    assert step().deleted == 0
    assert step().deleted == 1
    assert store.get_doc(scope, "user_note", "a") is None
    assert store.get_doc(scope, "user_note", "b") is not None
    store.put_doc(scope, "user_note", "b", {"v": 2})
    assert store.purge_steps()[0]().deleted == 0
    for index in range(4):
        store.put_doc(scope, "user_note", f"k{index}", {"v": 1})
    with pytest.raises(BetaCapError):
        store.put_doc(scope, "user_note", "too_many", {"v": 1})


@pytest.mark.parametrize("live", [False, True])
def test_purge_reads_a_bounded_page_before_checking_each_counter_scope(
    store: SqlAlchemyBetaFactoryStore,
    clock: FakeClock,
    db_uri: str,
    live: bool,
) -> None:
    scope = store.ensure_user_scope("alice@example.test")
    assert scope is not None
    store.put_doc(scope, "user_note", "a", {"v": 1})
    later = "f" * 32
    store.put_doc(later, "seen", "later", {"v": 1})
    clock.now += 31 * 86400
    if live:
        # Leave counters expired while the document remains live.
        with get_or_create_engine(db_uri).begin() as connection:
            connection.execute(
                sa.update(SqlBetaFactoryDoc)
                .where(SqlBetaFactoryDoc.project_id == scope, SqlBetaFactoryDoc.kind > 0)
                .values(expires_day=day_of(clock.now) + 30)
            )
    limits = []

    def record_limits(
        _conn: Any, _cursor: Any, sql: str, parameters: Any, context: Any, _many: bool
    ) -> None:
        if "ORDER BY beta_factory_docs.expires_day" in sql:
            limits.append(context.compiled.params["param_1"])
        if store._engine.dialect.name == "mysql" and (
            "ORDER BY beta_factory_docs.expires_day" in sql
            or "ORDER BY beta_factory_docs.kind" in sql
        ):
            print("Purge SQL:", sql, "Parameters:", parameters)

    sa.event.listen(store._engine, "before_cursor_execute", record_limits)
    try:
        with recorded_statements(engines=[store._engine]) as statements:
            result = store.purge_steps()[0]()
    finally:
        sa.event.remove(store._engine, "before_cursor_execute", record_limits)
    assert limits == [200]
    selects = [sql for sql in statements if sql.startswith("SELECT")]
    page = selects[0]
    assert "EXISTS" not in page.upper() and page.upper().count("SELECT") == 1
    assert "LIMIT" in page.upper() and result.scanned == (3 if live else 4)
    seeks = [sql for sql in selects if "ORDER BY beta_factory_docs.kind" in sql]
    assert len(seeks) == 1  # Both counters share one scope check.
    assert "LIMIT" in seeks[0]
    if store._engine.dialect.name == "mysql":
        assert "FORCE INDEX (ix_beta_factory_docs_expiry)" in page
        assert "FORCE INDEX (PRIMARY)" in seeks[0]
    assert store.get_doc(later, "seen", "later") is None
    with get_or_create_engine(db_uri).connect() as connection:
        rows = (
            connection.execute(
                sa.select(SqlBetaFactoryDoc.kind).where(SqlBetaFactoryDoc.project_id == scope)
            )
            .scalars()
            .all()
        )
    assert len(rows) == (3 if live else 0)
    assert result.deleted == (1 if live else 4)


def test_kept_counters_do_not_stop_the_purge_cursor(
    store: SqlAlchemyBetaFactoryStore,
    clock: FakeClock,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scope = store.ensure_user_scope("alice@example.test")
    assert scope is not None
    store.put_doc(scope, "user_note", "live", {"v": 1})
    store.put_doc("f" * 32, "seen", "expired", {"v": 1})
    clock.now += 31 * 86400
    with get_or_create_engine(db_uri).begin() as connection:
        connection.execute(
            sa.update(SqlBetaFactoryDoc)
            .where(SqlBetaFactoryDoc.project_id == scope, SqlBetaFactoryDoc.kind > 0)
            .values(expires_day=day_of(clock.now) + 30)
        )
    monkeypatch.setattr(beta_store, "DELETE_BATCH", 1)
    step = store.purge_steps()[0]
    for _ in range(2):
        page = step()
        assert page.scanned == 1 and page.deleted == 0 and page.cursor is not None
    assert step().deleted == 1
    assert step().scanned == 0
    assert store.get_doc(scope, "user_note", "live") is not None


@pytest.mark.parametrize("batch_writer", [False, True])
def test_insert_waits_for_purge_then_recreates_the_counters(
    store: SqlAlchemyBetaFactoryStore,
    project: str,
    clock: FakeClock,
    db_uri: str,
    batch_writer: bool,
) -> None:
    if store._engine.dialect.name not in {"postgresql", "mysql"}:
        pytest.skip("requires independent row locks")
    store.put_doc(project, "seen", "old", {"v": 1})
    store.delete_doc(project, "seen", "old")
    clock.now += 31 * 86400
    with get_or_create_engine(db_uri).begin() as connection:
        connection.execute(
            sa.update(SqlBetaFactoryDoc)
            .where(SqlBetaFactoryDoc.project_id == project)
            .values(expires_day=day_of(clock.now) - 1)
        )
    attempting, finished = threading.Event(), threading.Event()
    writer_thread = None
    future = None

    def insert() -> None:
        nonlocal writer_thread
        writer_thread = threading.get_ident()
        try:
            with workspace_scope(0):
                if batch_writer:
                    assert store.add_to_totals(project, "seen", {"new": 1}, field="n")
                else:
                    assert store.put_doc(project, "seen", "new", {"v": 1})
        finally:
            finished.set()

    def before(_conn: Any, _cursor: Any, sql: str, *_args: Any) -> None:
        if threading.get_ident() == writer_thread and "FOR UPDATE" in sql:
            # The first document lookup may finish; the counter lookup must wait.
            if "beta_factory_docs.payload" in sql and "doc_key IN" not in sql:
                attempting.set()

    def after(_conn: Any, _cursor: Any, sql: str, *_args: Any) -> None:
        nonlocal future
        if "ORDER BY beta_factory_docs.expires_day" in sql:
            assert "EXISTS" not in sql.upper()
            future = pool.submit(insert)
            assert attempting.wait(10)
            assert not finished.wait(0.2)

    with ThreadPoolExecutor(1) as pool:
        sa.event.listen(store._engine, "before_cursor_execute", before)
        sa.event.listen(store._engine, "after_cursor_execute", after)
        try:
            assert store.purge_steps()[0]().deleted == 2
        finally:
            sa.event.remove(store._engine, "before_cursor_execute", before)
            sa.event.remove(store._engine, "after_cursor_execute", after)
        assert future is not None
        future.result(timeout=20)
    with get_or_create_engine(db_uri).connect() as connection:
        counters = (
            connection.execute(
                sa.select(SqlBetaFactoryDoc.payload).where(
                    SqlBetaFactoryDoc.project_id == project, SqlBetaFactoryDoc.kind == 0
                )
            )
            .scalars()
            .all()
        )
    assert counters == [{"v": 1, "n": 1}, {"v": 1, "n": 1}]
    assert store.get_doc(project, "seen", "new") is not None


@pytest.mark.parametrize("resume_writer_before_purge", [False, True])
def test_purge_skips_a_scope_when_a_writer_holds_its_kind_counter(
    store: SqlAlchemyBetaFactoryStore,
    clock: FakeClock,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    resume_writer_before_purge: bool,
) -> None:
    if store._engine.dialect.name not in {"postgresql", "mysql"}:
        pytest.skip("requires independent row locks")
    scope = store.ensure_user_scope("alice@example.test")
    healthy = store.ensure_user_scope("bob@example.test")
    assert scope is not None and healthy is not None
    for owner in (scope, healthy):
        store.put_doc(owner, "user_note", "old", {"v": 1})
    clock.now += 31 * 86400
    kind_locked, page_locked = threading.Event(), threading.Event()
    release_writer, release_purge = threading.Event(), threading.Event()
    total_attempted = threading.Event()
    writer_thread = None
    original_move = store._move_counter

    def move(
        session: Any,
        workspace: int,
        project: str,
        key: bytes,
        delta: int,
        cap: int | None,
        now: int,
    ) -> None:
        if threading.get_ident() == writer_thread and key == beta_store._TOTAL_KEY:
            kind_locked.set()
            assert release_writer.wait(15)
            total_attempted.set()
        original_move(session, workspace, project, key, delta, cap, now)

    def insert() -> None:
        nonlocal writer_thread
        writer_thread = threading.get_ident()
        with workspace_scope(0):
            assert store.put_doc(scope, "user_note", "new", {"v": 1})

    def purge() -> Any:
        with workspace_scope(0):
            return store.purge_steps()[0]()

    def after_page(_conn: Any, _cursor: Any, sql: str, *_args: Any) -> None:
        if "ORDER BY beta_factory_docs.expires_day" in sql:
            page_locked.set()
            assert release_purge.wait(15)

    def record_locks(
        _conn: Any, _cursor: Any, sql: str, parameters: Any, context: Any, _many: bool
    ) -> None:
        if sql.startswith("SELECT beta_factory_docs.doc_key") and "SKIP LOCKED" in sql:
            assert context.compiled.params["param_1"] <= beta_store.DELETE_BATCH
            assert "beta_factory_docs.doc_key IN" in sql
            print("Counter lock SQL:", sql, "Parameters:", parameters)

    monkeypatch.setattr(store, "_move_counter", move)
    sa.event.listen(store._engine, "after_cursor_execute", after_page)
    sa.event.listen(store._engine, "before_cursor_execute", record_locks)
    with ThreadPoolExecutor(2) as pool:
        writer = pool.submit(insert)
        try:
            assert kind_locked.wait(10)
            with recorded_statements(engines=[store._engine]) as statements:
                purger = pool.submit(purge)
                assert page_locked.wait(10)
                if resume_writer_before_purge:
                    release_writer.set()
                    assert total_attempted.wait(10)
                release_purge.set()
                result = purger.result(timeout=5)
        finally:
            release_purge.set()
            release_writer.set()
            sa.event.remove(store._engine, "after_cursor_execute", after_page)
            sa.event.remove(store._engine, "before_cursor_execute", record_locks)
        writer.result(timeout=15)
    assert result.deleted == 3  # Only the healthy scope is removed.
    assert result.scanned == 5
    assert any("SKIP LOCKED" in sql and "doc_key IN" in sql for sql in statements)
    rollbacks = [sql for sql in statements if sql.startswith("ROLLBACK TO SAVEPOINT")]
    assert len(rollbacks) == 1
    print("Scope rollback SQL:", rollbacks[0])
    assert store.get_doc(scope, "user_note", "old") is not None
    assert store.get_doc(scope, "user_note", "new") is not None
    with get_or_create_engine(db_uri).connect() as connection:
        counters = (
            connection.execute(
                sa.select(SqlBetaFactoryDoc.payload).where(
                    SqlBetaFactoryDoc.project_id == scope, SqlBetaFactoryDoc.kind == 0
                )
            )
            .scalars()
            .all()
        )
        assert (
            connection.execute(
                sa.select(sa.func.count())
                .select_from(SqlBetaFactoryDoc)
                .where(SqlBetaFactoryDoc.project_id == healthy)
            ).scalar_one()
            == 0
        )
    assert counters == [{"v": 1, "n": 2}, {"v": 1, "n": 2}]
    # Lock contention does not exclude the scope from the next walk.
    assert store.purge_steps()[0]().deleted == 1
    with get_or_create_engine(db_uri).connect() as connection:
        assert connection.execute(
            sa.select(SqlBetaFactoryDoc.payload).where(
                SqlBetaFactoryDoc.project_id == scope, SqlBetaFactoryDoc.kind == 0
            )
        ).scalars().all() == [{"v": 1, "n": 1}, {"v": 1, "n": 1}]


@pytest.mark.parametrize("kind", ["seen", "ws_note"])
def test_purge_leaves_missing_counters_alone_without_waiting_for_an_insert(
    store: SqlAlchemyBetaFactoryStore,
    project: str,
    kind: str,
    clock: FakeClock,
    db_uri: str,
) -> None:
    scope = project if kind == "seen" else WORKSPACE_SCOPE
    store.put_doc(scope, kind, "old", {"v": 1})
    table = SqlBetaFactoryDoc
    with get_or_create_engine(db_uri).begin() as connection:
        connection.execute(sa.delete(table).where(table.project_id == scope, table.kind == 0))
    clock.now += 31 * 86400

    def purge() -> Any:
        with workspace_scope(0):
            return store.purge_steps()[0]()

    def record(
        _conn: Any, _cursor: Any, sql: str, parameters: Any, context: Any, _many: bool
    ) -> None:
        if sql.startswith("SELECT beta_factory_docs.doc_key"):
            assert context.compiled.params["param_1"] == 1
            print("Counter read SQL:", sql, "Parameters:", parameters)

    with ThreadPoolExecutor(1) as pool:
        with get_or_create_engine(db_uri).connect() as connection:
            transaction = connection.begin()
            try:
                if store._engine.dialect.name in {"postgresql", "mysql"}:
                    # The counter is absent to plain reads while this insert is uncommitted.
                    connection.execute(
                        sa.insert(table).values(
                            workspace_id=0,
                            project_id=scope,
                            kind=0,
                            doc_key=kinds.DOC_KINDS[kind].code.to_bytes(2, "big"),
                            payload={"v": 1, "n": 0},
                            updated_at=int(clock.now),
                        )
                    )
                sa.event.listen(store._engine, "before_cursor_execute", record)
                try:
                    with recorded_statements(engines=[store._engine]) as statements:
                        result = pool.submit(purge).result(timeout=5)
                finally:
                    sa.event.remove(store._engine, "before_cursor_execute", record)
            finally:
                transaction.rollback()
    assert result.deleted == 1
    assert not any(sql.startswith("INSERT") for sql in statements)
    with get_or_create_engine(db_uri).connect() as connection:
        assert (
            connection.execute(
                sa.select(sa.func.count()).select_from(table).where(table.project_id == scope)
            ).scalar_one()
            == 0
        )


def test_scope_reads_and_creation_are_gated_without_queries(
    store: SqlAlchemyBetaFactoryStore, closed: set[str]
) -> None:
    closed.add(USER_SCOPE_PREFIX + "0" * 16)
    with recorded_statements(engines=[store._engine]) as statements:
        assert store.get_user_scope("alice@example.com") is None
        assert store.ensure_user_scope("alice@example.com") is None
        assert store.get_user_scope(None) is None
        assert store.ensure_user_scope(None) is None
    assert statements == []


def test_kinds_live_only_in_their_scope(store: SqlAlchemyBetaFactoryStore, project: str) -> None:
    alice = store.ensure_user_scope("alice@example.com")
    unassigned = "0" * 16 + "2" * 16
    for scope, kind in (
        (alice, "note"),
        (WORKSPACE_SCOPE, "note"),
        (unassigned, "note"),
        (project, "user_note"),
        (WORKSPACE_SCOPE, "user_note"),
        (project, "ws_note"),
        (alice, "ws_note"),
    ):
        with pytest.raises(BetaStoreError, match="scope"):
            store.put_doc(scope, kind, "k", {"v": 1})
        with pytest.raises(BetaStoreError, match="scope"):
            store.get_doc(scope, kind, "k")
    for reserved in (alice, WORKSPACE_SCOPE):
        with pytest.raises(BetaStoreError, match="reserved"):
            store.delete_project(reserved)


def test_every_kind_refuses_free_text_keys_on_writes_and_reads(
    store: SqlAlchemyBetaFactoryStore, project: str
) -> None:
    scopes = {
        Scope.PROJECT: project,
        Scope.USER: store.ensure_user_scope("alice@example.com"),
        Scope.WORKSPACE: WORKSPACE_SCOPE,
    }
    text = "Q4 revenue goal"
    for name, kind in kinds.DOC_KINDS.items():
        scope = scopes[kind.scope]
        if name in paired_kinds():
            # Only the paired writes change these; reads take the same keys.
            with pytest.raises(BetaStoreError, match="has the form"):
                store.get_doc(scope, name, text)
            assert store.get_doc(scope, name, kind.key.example()) is None
            continue
        for call in (
            partial(store.put_doc, scope, name, text, {"v": 1}),
            partial(store.get_doc, scope, name, text),
            partial(store.delete_doc, scope, name, text),
        ):
            with pytest.raises(BetaStoreError, match="has the form") as refused:
                call()
            assert text not in str(refused.value)
        assert store.put_doc(scope, name, kind.key.example(), {"v": 1}) is True
        assert store.get_doc(scope, name, kind.key.example()) is not None
    for bound in ("prefix", "first_prefix", "last_prefix"):
        with pytest.raises(BetaStoreError, match="prefix"):
            store.list_docs(project, "note", **{bound: "Q4 revenue"})


def test_refusals_name_their_limit_and_when_to_retry(
    store: SqlAlchemyBetaFactoryStore, project: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    for index in range(5):
        store.put_doc(project, "note", f"k{index}", {"v": 1})
    with pytest.raises(BetaCapError) as capped:
        store.put_doc(project, "note", "k5", {"v": 1})
    assert (capped.value.limit, capped.value.cap) == ("note", 5)
    assert "at most 5 note documents" in str(capped.value)
    monkeypatch.setattr(beta_store, "PROJECT_DOC_CAP", 5)
    with pytest.raises(BetaCapError) as total:
        store.put_doc(project, "seen", "s0", {"v": 1})
    assert total.value.limit == "total" and "documents of all kinds" in str(total.value)
    slow = DocKind(code=901, cap=50, key=TEST_KEY, writes_per_second=0.25, burst=1)
    monkeypatch.setitem(kinds.DOC_KINDS, "note", slow)
    other = uuid.uuid4().hex
    store.put_doc(other, "note", "a", {"v": 1})
    with pytest.raises(BetaRateLimitError) as limited:
        store.put_doc(other, "note", "a", {"v": 2})
    assert limited.value.retry_after_seconds == 4


def test_oversized_values_are_refused_without_counting(
    store: SqlAlchemyBetaFactoryStore, project: str, clock: FakeClock
) -> None:
    with pytest.raises(BetaValueTooLargeError):
        store.put_doc(project, "note", "k" * 129, {"v": 1})
    with pytest.raises(BetaValueTooLargeError):
        store.put_doc(project, "note", "big", {"v": 1, "text": os.urandom(20_000).hex()})
    oversized = {"v": 1, "blob": os.urandom(5_000).hex()}
    with pytest.raises(BetaValueTooLargeError):
        store.append_events(project, "usage", [oversized])
    with pytest.raises(BetaValueTooLargeError):
        store.append_events(project, "usage", [{"v": 1}, oversized])
    with pytest.raises(BetaValueTooLargeError):
        store.enqueue("jobs", project, {"v": 1, "blob": os.urandom(12_000).hex()})
    with store._engine.connect() as connection:
        assert (
            connection.execute(
                sa.select(SqlBetaFactoryQueue.id).where(SqlBetaFactoryQueue.project_id == project)
            ).first()
            is None
        )
    day = day_of(clock.now)
    assert store.read_events(project, "usage", first_day=day, last_day=day).items == []
    assert store.get_doc(project, "note", "big") is None
    for index in range(5):
        assert store.put_doc(project, "note", f"k{index}", {"v": 1}) is True


def test_document_writes_are_rate_limited_per_project_and_kind(
    store: SqlAlchemyBetaFactoryStore,
    project: str,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    limited = DocKind(code=901, cap=50, key=TEST_KEY, writes_per_second=1.0, burst=2)
    monkeypatch.setitem(kinds.DOC_KINDS, "note", limited)
    store.put_doc(project, "note", "a", {"v": 1})
    store.put_doc(project, "note", "a", {"v": 2})
    with pytest.raises(BetaRateLimitError):
        store.put_doc(project, "note", "a", {"v": 3})
    assert store.put_doc(uuid.uuid4().hex, "note", "a", {"v": 1}) is True
    clock.now += 1
    assert store.put_doc(project, "note", "a", {"v": 3}) is True


def test_queue_writes_are_rate_limited_per_project_and_queue(
    store: SqlAlchemyBetaFactoryStore,
    project: str,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    limited = replace(kinds.QUEUES["jobs"], writes_per_second=1.0, burst=2)
    monkeypatch.setitem(kinds.QUEUES, "jobs", limited)
    monkeypatch.setitem(kinds.QUEUES, "other", replace(limited, code=902))
    assert store.enqueue("jobs", project, {"v": 1}) is not None
    assert store.enqueue("jobs", project, {"v": 1}) is not None
    with pytest.raises(BetaRateLimitError):
        store.enqueue("jobs", project, {"v": 1})
    assert store.enqueue("jobs", uuid.uuid4().hex, {"v": 1}) is not None
    assert store.enqueue("other", project, {"v": 1}) is not None
    clock.now += 1
    assert store.enqueue("jobs", project, {"v": 1}) is not None
    with pytest.raises(BetaRateLimitError):
        store.enqueue("jobs", project, {"v": 1})


def test_events_append_to_their_day_and_read_in_bounded_pages(
    store: SqlAlchemyBetaFactoryStore, project: str, clock: FakeClock, record_property: Any
) -> None:
    day = day_of(clock.now)
    assert store.append_events(project, "usage", [{"v": 1, "n": n} for n in range(3)]) == 3
    clock.now += 86_400
    assert store.append_events(project, "usage", [{"v": 1, "n": 3}]) == 1
    pages = _pages(
        lambda after: store.read_events(
            project, "usage", first_day=day, last_day=day + 1, after=after, limit=2
        )
    )
    assert [[event.day for event in page] for page in pages] == [
        [day, day],
        [day, day + 1],
    ]
    assert sorted(event.payload["n"] for page in pages for event in page) == [
        0,
        1,
        2,
        3,
    ]
    later = store.read_events(project, "usage", first_day=day + 1, last_day=day + 1).items
    assert [event.payload["n"] for event in later] == [3]
    with pytest.raises(BetaStoreError):
        store.read_events(project, "usage", first_day=day, last_day=day + 31)
    with pytest.raises(BetaStoreError):
        store.append_events(project, "usage", [{"v": 1}] * 51)

    # A cursor outside the requested days must not change the selected window.
    before = store.read_events(
        project, "usage", first_day=day, last_day=day + 1, after=f"{day - 1}:" + "f" * 32
    )
    assert [(event.day, event.id) for event in before.items] == [
        (event.day, event.id) for page in pages for event in page
    ]
    assert (
        store.read_events(
            project, "usage", first_day=day, last_day=day + 1, after=f"{day + 2}:" + "0" * 32
        ).items
        == []
    )
    if store._engine.dialect.name == "sqlite":
        with store._engine.connect() as connection:
            template = dict(
                connection.execute(sa.select(SqlBetaFactoryEvent.__table__).limit(1))
                .mappings()
                .one()
            )
        deep_project = uuid.uuid4().hex
        steps: dict[int, int] = {}
        plans: dict[int, list[str]] = {}
        instructions: list[int] = []
        connections: set[Any] = set()
        reads: list[tuple[str, Any]] = []

        def capture(connection: Any, _cursor: Any, sql: str, parameters: Any, *_args: Any) -> None:
            if sql.startswith("SELECT") and "FROM beta_factory_events" in sql:
                reads.append((sql, parameters))
                raw = connection.connection.driver_connection
                connections.add(raw)
                raw.set_progress_handler(lambda: instructions.append(1) or 0, 1)

        for earlier_rows in (1000, 10000):
            start = 0 if earlier_rows == 1000 else 1000
            rows = [
                dict(template, project_id=deep_project, day=day, id=f"{index:032x}")
                for index in range(start, earlier_rows)
            ]
            if start == 0:
                rows.extend(
                    dict(template, project_id=deep_project, day=day + 1, id=f"{index:032x}")
                    for index in range(3)
                )
            with store._engine.begin() as connection:
                connection.execute(sa.insert(SqlBetaFactoryEvent.__table__), rows)
                connection.exec_driver_sql("ANALYZE beta_factory_events")
            instructions.clear()
            connections.clear()
            reads.clear()

            sa.event.listen(store._engine, "before_cursor_execute", capture)
            try:
                page = store.read_events(
                    deep_project,
                    "usage",
                    first_day=day,
                    last_day=day + 1,
                    after=f"{day + 1}:" + "0" * 32,
                    limit=1,
                )
                assert [event.id for event in page.items] == [f"{1:032x}"]
                assert page.next_cursor == f"{day + 1}:{1:032x}"
                assert instructions, "Measure the connection the store actually uses"
                steps[earlier_rows] = len(instructions)
            finally:
                sa.event.remove(store._engine, "before_cursor_execute", capture)
                for raw in connections:
                    raw.set_progress_handler(None, 0)
            with store._engine.connect() as connection:
                plans[earlier_rows] = [
                    str(connection.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, args).all())
                    for sql, args in reads
                ]
        record_property("continuation_vm_steps", str(steps))
        record_property("continuation_plans", str(plans))
        assert max(steps.values()) < 1000, (steps, plans)
        assert steps[10000] <= steps[1000] * 2 + 100, (steps, plans)


@pytest.mark.parametrize(
    "day",
    [
        "2147483648",
        "9223372036854775808",
        "-2147483649",
        "-9223372036854775809",
        "day",
        "+1",
        "1_0",
        " 1",
        "١",
        "00000000000",
    ],
)
def test_event_cursors_refuse_invalid_days_before_reading(
    store: SqlAlchemyBetaFactoryStore, project: str, clock: FakeClock, day: str
) -> None:
    today = day_of(clock.now)
    with recorded_statements(engines=(store._engine,)) as statements:
        with pytest.raises(BetaStoreError, match=r"^malformed cursor$"):
            store.read_events(
                project, "usage", first_day=today, last_day=today, after=f"{day}:" + "b" * 32
            )
    assert statements == []


@pytest.mark.parametrize("day", [0, 2**31 - 1])
def test_event_cursors_accept_the_day_columns_bounds(
    store: SqlAlchemyBetaFactoryStore, project: str, clock: FakeClock, day: int
) -> None:
    today = day_of(clock.now)
    assert (
        store.read_events(
            project, "usage", first_day=today, last_day=today, after=f"{day}:" + "b" * 32
        ).items
        == []
    )


@pytest.mark.parametrize("stream", ["usage", "slack_audit"])
def test_event_ids_keep_milliseconds_within_the_same_second(
    store: SqlAlchemyBetaFactoryStore, project: str, clock: FakeClock, stream: str
) -> None:
    clock.now += 0.125
    first_milliseconds = int(clock.now * 1000)
    assert store.append_events(project, stream, [{"v": 1, "sequence": 1}]) == 1
    clock.now += 0.25
    second_milliseconds = int(clock.now * 1000)
    assert store.append_events(project, stream, [{"v": 1, "sequence": 2}]) == 1
    day = day_of(clock.now)
    events = store.read_events(project, stream, first_day=day, last_day=day).items
    assert [event.payload["sequence"] for event in events] == [1, 2]
    assert [int(event.id[:12], 16) for event in events] == [
        first_milliseconds,
        second_milliseconds,
    ]
    assert events[0].created_at == events[1].created_at == int(clock.now)


def test_events_past_the_pod_rate_or_day_count_are_dropped(
    store: SqlAlchemyBetaFactoryStore, project: str, clock: FakeClock
) -> None:
    day = day_of(clock.now)
    assert store.append_events(project, "usage", [{"v": 1}] * 10) == 6
    clock.now += 1
    assert store.append_events(project, "usage", [{"v": 1}] * 3) == 1
    clock.now += 10
    assert store.append_events(project, "usage", [{"v": 1}] * 3) == 1
    assert store.append_events(project, "usage", [{"v": 1}]) == 0
    assert len(store.read_events(project, "usage", first_day=day, last_day=day).items) == 8
    clock.now += 86_400
    assert store.append_events(project, "usage", [{"v": 1}] * 2) == 2


def _unreadable_payloads() -> list[Any]:
    """Stored payloads no reader can open, each broken in a different way."""
    plaintext = bytes((ENVELOPE_FORMAT, 0x00))
    nested = zstandard.ZstdCompressor().compress(b"[" * 100_000 + b"]" * 100_000)
    broken = (
        b"\x00secret: not an envelope",
        plaintext + b"\x00\x01not a zstd frame",
        plaintext + b"\x00\x01" + nested,
    )
    # The column type seals the dict, so only its missing "v" is wrong.
    return [
        {"text": "no version"},
        *(sa.type_coerce(raw, sa.LargeBinary) for raw in broken),
    ]


def test_reads_skip_payloads_they_cannot_open(
    store: SqlAlchemyBetaFactoryStore,
    project: str,
    clock: FakeClock,
    db_uri: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    day, payloads = day_of(clock.now), _unreadable_payloads()
    # The unreadable rows sort before the readable ones, so the first page has no items.
    docs = [(f"bad{index}".encode(), payload) for index, payload in enumerate(payloads)]
    bad_key = b"bad\xff"
    docs.append((bad_key, {"v": 1}))
    with get_or_create_engine(db_uri).begin() as connection:
        for key, payload in docs:
            connection.execute(
                sa.insert(SqlBetaFactoryDoc).values(
                    workspace_id=0,
                    project_id=project,
                    kind=901,
                    doc_key=key,
                    payload=payload,
                    updated_at=0,
                )
            )
        for index, payload in enumerate(payloads):
            connection.execute(
                sa.insert(SqlBetaFactoryEvent).values(
                    workspace_id=0,
                    project_id=project,
                    stream=901,
                    day=day,
                    id=f"{index:032x}",
                    payload=payload,
                    created_at=0,
                )
            )
    store.put_doc(project, "note", "good", {"v": 1})
    store.append_events(project, "usage", [{"v": 1, "n": 1}])

    with caplog.at_level("WARNING", logger=beta_store.__name__):
        doc_pages = _pages(
            lambda after: store.list_docs(project, "note", after=after, limit=len(docs))
        )
        event_pages = _pages(
            lambda after: store.read_events(
                project,
                "usage",
                first_day=day,
                last_day=day,
                after=after,
                limit=len(payloads),
            )
        )
        for index in range(len(payloads)):
            assert store.get_doc(project, "note", f"bad{index}") is None
    assert [[doc.key for doc in page] for page in doc_pages] == [[], ["good"]]
    assert [[event.payload for event in page] for page in event_pages] == [
        [],
        [{"v": 1, "n": 1}],
    ]
    # Each page counts the rows it left out, so a caller can say that it did.
    damaged = store.list_docs(project, "note", limit=len(docs))
    assert damaged.unreadable == len(docs)
    assert damaged.raw_keys == tuple(key for key, _ in docs)
    first_events = store.read_events(
        project, "usage", first_day=day, last_day=day, limit=len(payloads)
    )
    assert first_events.unreadable == len(payloads)
    logged = "\n".join(record.getMessage() for record in caplog.records)
    for error in (
        "BetaStoreError",
        "EnvelopeDecodeError",
        "UnicodeDecodeError",
    ):
        assert f"({error})" in logged
    assert f"hex key {bad_key.hex()}" in logged and f"usage event {day}:" in logged
    assert "no version" not in logged and "secret" not in logged


def test_rows_are_scoped_to_their_workspace(
    store: SqlAlchemyBetaFactoryStore, project: str, clock: FakeClock
) -> None:
    day = day_of(clock.now)
    with workspace_scope(1):
        store.put_doc(project, "note", "k", {"v": 1})
        store.append_events(project, "usage", [{"v": 1}])
    with workspace_scope(2):
        assert store.get_doc(project, "note", "k") is None
        assert store.list_docs(project, "note").items == []
        assert store.delete_doc_by_raw_key(project, "note", b"k") is False
        assert store.read_events(project, "usage", first_day=day, last_day=day).items == []
        for index in range(5):
            assert store.put_doc(project, "note", f"k{index}", {"v": 1}) is True


def test_queue_mutations_leave_other_workspaces_unchanged(
    store: SqlAlchemyBetaFactoryStore,
    project: str,
    clock: FakeClock,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with workspace_scope(1):
        queued = {store.enqueue("jobs", project, {"v": 1}) for _ in range(3)}
    with workspace_scope(2):
        assert store.claim("jobs") == []
        local_id = store.enqueue("jobs", project, {"v": 1})
        [local] = store.claim("jobs")
        assert local.id == local_id
        store.retry(local)
        clock.now += 10
        [local] = store.claim("jobs")
        assert store.ack(local)
    with workspace_scope(1):
        items = store.claim("jobs")
        assert {item.id for item in items} == queued
    rows = (
        sa.select(SqlBetaFactoryQueue)
        .where(SqlBetaFactoryQueue.workspace_id == 1)
        .order_by(SqlBetaFactoryQueue.id)
    )
    with get_or_create_engine(db_uri).connect() as connection:
        before = connection.execute(rows).all()
    with workspace_scope(2):
        assert store.ack(items[0]) is False
        store.retry(items[1])
        with monkeypatch.context() as patch:
            patch.setitem(kinds.QUEUES, "jobs", replace(kinds.QUEUES["jobs"], max_attempts=1))
            store.retry(items[2])
        assert store.claim("jobs") == []
        assert _docs(db_uri, project, kinds.DEAD_LETTER_KIND_CODE, workspace=2) == {}
    with get_or_create_engine(db_uri).connect() as connection:
        assert connection.execute(rows).all() == before
    with workspace_scope(1):
        assert store.claim("jobs") == []
        assert all(store.ack(item) for item in items)
        dead = store.enqueue("jobs", project, {"v": 1})
        [item] = store.claim("jobs")
        with monkeypatch.context() as patch:
            patch.setitem(kinds.QUEUES, "jobs", replace(kinds.QUEUES["jobs"], max_attempts=1))
            store.retry(item)
        assert f"901:{dead}".encode() in _docs(db_uri, project, kinds.DEAD_LETTER_KIND_CODE, 1)
    with workspace_scope(2):
        assert _docs(db_uri, project, kinds.DEAD_LETTER_KIND_CODE, workspace=2) == {}


def test_a_closed_gate_drops_every_call_without_a_query(
    store: SqlAlchemyBetaFactoryStore,
    project: str,
    closed: set[str],
    clock: FakeClock,
    db_uri: str,
) -> None:
    day = day_of(clock.now)
    store.put_doc(project, "note", "k", {"v": 1})
    store.append_events(project, "usage", [{"v": 1}])
    user = store.ensure_user_scope("alice@example.com")
    closed.update({project, user})
    with recorded_statements(engines=[store._engine, get_or_create_engine(db_uri)]) as statements:
        assert store.put_doc(project, "note", "k2", {"v": 1}) is False
        assert store.put_doc(project, "note", "k2", {"v": 1}, insert_only=True) is False
        with pytest.raises(BetaStoreError, match="Factory is off"):
            store.put_doc(
                project,
                "note",
                "k2",
                {"v": 1},
                insert_only=True,
                lease=WorkerLease("test-writer", "test-holder"),
            )
        assert store.put_doc(user, "user_note", "k", {"v": 1}) is False
        assert store.get_doc(project, "note", "k") is None
        assert store.list_docs(project, "note").items == []
        assert store.delete_doc(project, "note", "k") is False
        assert store.delete_doc_by_raw_key(project, "note", b"k") is False
        assert store.append_events(project, "usage", [{"v": 1}]) == 0
        assert store.read_events(project, "usage", first_day=day, last_day=day).items == []
    assert statements == []
    closed.clear()
    assert [doc.key for doc in store.list_docs(project, "note").items] == ["k"]
    assert len(store.read_events(project, "usage", first_day=day, last_day=day).items) == 1


def test_project_delete_runs_in_bounded_batches_and_ignores_the_gate(
    store: SqlAlchemyBetaFactoryStore,
    project: str,
    closed: set[str],
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(beta_store, "DELETE_BATCH", 2)
    for key in ("a", "b", "c"):
        store.put_doc(project, "note", key, {"v": 1})
    store.append_events(project, "usage", [{"v": 1}] * 3)
    other = uuid.uuid4().hex
    store.put_doc(other, "note", "a", {"v": 1})
    queue_only = uuid.uuid4().hex
    for owner in (project, queue_only):
        for _ in range(3):
            store.enqueue("jobs", owner, {"v": 1})
    closed.add(project)
    batches = []
    while deleted := store.delete_project(project):
        batches.append(deleted)
    # Three events, then three documents and their two counters.
    assert batches == [2, 1, 2, 2, 1]
    closed.clear()
    day = day_of(clock.now)
    assert store.list_docs(project, "note").items == []
    assert store.read_events(project, "usage", first_day=day, last_day=day).items == []
    assert store.get_doc(other, "note", "a") is not None
    # Queue cleanup is independent of project-prefixed rows and the project gate.
    closed.update((project, queue_only))
    state: dict[str, Any] = {}
    queue_batches = []
    while not state.get("queue_complete"):
        queue_batches.append(store.sweep_queue(state).deleted)
    assert queue_batches == [2, 2, 2, 0]
    with store._engine.connect() as connection:
        assert connection.execute(sa.select(SqlBetaFactoryQueue.id)).first() is None


def test_beta_pool_saturation_leaves_the_core_pool_free(
    store: SqlAlchemyBetaFactoryStore, project: str, db_uri: str
) -> None:
    core = get_or_create_engine(db_uri)
    pool: Any = store._engine.pool
    assert store._engine is not core and pool.size() == POOL_SIZE
    held = [store._engine.connect() for _ in range(POOL_SIZE)]
    try:
        with pytest.raises(sa.exc.TimeoutError):
            store.get_doc(project, "note", "k")
        with core.connect() as connection:
            assert connection.execute(sa.text("SELECT 1")).scalar() == 1
    finally:
        for connection in held:
            connection.close()


def test_every_scan_is_limited(
    store: SqlAlchemyBetaFactoryStore, project: str, clock: FakeClock
) -> None:
    day = day_of(clock.now)
    store.get_doc(project, "note", "warm-up")
    with recorded_statements(engines=[store._engine]) as statements:
        store.list_docs(project, "note", prefix="a")
        store.list_docs(project, "note", first_prefix="a", last_prefix="b")
        store.read_events(project, "usage", first_day=day, last_day=day)
    selects = [statement for statement in statements if statement.lstrip().startswith("SELECT")]
    mysql = store._engine.dialect.name == "mysql"
    hinted = not mysql or all("MAX_EXECUTION_TIME" in statement for statement in selects)
    assert len(selects) == 3 and hinted
    # MySQL reads documents in key order along the primary key, never through the index
    # by age.
    assert not mysql or all("FORCE INDEX (PRIMARY)" in statement for statement in selects[:2])
    assert all("LIMIT" in statement.upper() for statement in selects)


def test_registry_codes_are_unique_and_clear_of_the_reserved_codes() -> None:
    doc_codes = [kind.code for kind in kinds.DOC_KINDS.values()]
    stream_codes = [stream.code for stream in kinds.EVENT_STREAMS.values()]
    queue_codes = [queue.code for queue in kinds.QUEUES.values()]
    for codes in (doc_codes, stream_codes, queue_codes):
        assert len(set(codes)) == len(codes)
    assert {kinds.COUNTER_KIND_CODE, kinds.DEAD_LETTER_KIND_CODE}.isdisjoint(doc_codes)
    assert kinds.LEASE_QUEUE_CODE not in queue_codes


def test_registered_streams_fit_within_the_unknown_stream_retention() -> None:
    # A fresh interpreter reads feature registrations without the synthetic test streams.
    subprocess.run(
        [
            sys.executable,
            "-c",
            "from omnigent.factory.beta import kinds, store; "
            "assert all(stream.ttl_days <= store.UNKNOWN_STREAM_TTL_DAYS "
            "for stream in kinds.EVENT_STREAMS.values())",
        ],
        check=True,
        capture_output=True,
        text=True,
        cwd=Path(omnigent.__file__).parent.parent,
    )


def test_only_factory_code_imports_the_beta_package() -> None:
    package_root = Path(omnigent.__file__).parent
    factory = package_root / "factory"
    importers = {
        path.relative_to(package_root)
        for path in package_root.rglob("*.py")
        if factory not in path.parents
        and any(
            module == "omnigent.factory.beta" or module.startswith("omnigent.factory.beta.")
            for module in _imported_modules(path, package_root)
        )
    }
    assert importers == set()


def test_importing_the_server_app_does_not_load_the_beta_package() -> None:
    probe = (
        "import sys, omnigent.server.app; "
        "print(sorted(name for name in sys.modules if name.startswith('omnigent.factory.beta')))"
    )
    result = subprocess.run(
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
        check=True,
        cwd=Path(omnigent.__file__).parent.parent,
    )
    assert result.stdout.strip().splitlines()[-1] == "[]"


def test_two_racing_first_writes_share_one_user_scope(
    store: SqlAlchemyBetaFactoryStore, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading
    from concurrent.futures import ThreadPoolExecutor

    barrier = threading.Barrier(2)
    draws = iter([b"abcdefgh", b"ijklmnop"])

    def draw(size: int) -> bytes:
        assert size == 8
        value = next(draws)
        barrier.wait(timeout=10)
        return value

    monkeypatch.setattr(beta_store.secrets, "token_bytes", draw)
    other = SqlAlchemyBetaFactoryStore(db_uri, gate=lambda _: True)

    def write(beta: SqlAlchemyBetaFactoryStore, key: str) -> str:
        scope = beta.ensure_user_scope("alice@example.com")
        assert scope is not None
        assert beta.put_doc(scope, "user_note", key, {"v": 1})
        return scope

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(write, store, "first")
            second = pool.submit(write, other, "second")
            scopes = [first.result(timeout=15), second.result(timeout=15)]
        assert scopes[0] == scopes[1] == store.get_user_scope("alice@example.com")
        assert {doc.key for doc in store.list_docs(scopes[0], "user_note").items} == {
            "first",
            "second",
        }
        with get_or_create_engine(db_uri).connect() as connection:
            assert (
                connection.scalar(
                    sa.select(sa.func.count())
                    .select_from(SqlPreference)
                    .where(
                        SqlPreference.workspace_id == current_workspace_id(),
                        SqlPreference.user_id == "alice@example.com",
                        SqlPreference.key == "factory_user_scope",
                    )
                )
                == 1
            )
    finally:
        other.close()


def test_queue_delays_cannot_exceed_seven_days(
    store: SqlAlchemyBetaFactoryStore, project: str, clock: FakeClock
) -> None:
    with pytest.raises(BetaStoreError, match="at most seven days"):
        store.enqueue("jobs", project, {"v": 1}, delay_seconds=beta_store.MAX_DELAY_SECONDS + 1)
    item = store.enqueue("jobs", project, {"v": 1}, delay_seconds=beta_store.MAX_DELAY_SECONDS)
    clock.now += beta_store.MAX_DELAY_SECONDS - 1
    assert store.claim("jobs") == []
    clock.now += 1
    assert [claimed.id for claimed in store.claim("jobs")] == [item]


@pytest.mark.parametrize("workspace", [0, 27])
def test_encrypted_pages_batch_and_distinguish_damage_from_outage(
    store: SqlAlchemyBetaFactoryStore,
    project: str,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
    workspace: int,
) -> None:
    cipher = _BatchCipher()
    monkeypatch.setitem(envelope._ciphers, "factory", cipher)
    with workspace_scope(workspace):
        for key in ("a", "b", "c"):
            store.put_doc(project, "note", key, {"v": 1, "key": key})
        cipher.calls.clear()
        with recorded_statements(engines=[store._engine]) as statements:
            assert store.append_events(project, "usage", [{"v": 1, "n": n} for n in range(3)]) == 3
        assert len([query for query in statements if query.startswith("INSERT")]) == 1
        assert cipher.calls == [("encrypt", workspace, 3)]
        day = day_of(clock.now)
        reads = [
            lambda: store.list_docs(project, "note"),
            lambda: store.read_events(project, "usage", first_day=day, last_day=day),
        ]
        for index, read in enumerate(reads):
            cipher.calls.clear()
            expected = read().items
            assert len(expected) == 3 and cipher.calls == [("decrypt", workspace, 3)]
            if index == 0:
                assert {doc.key: doc.payload for doc in expected} == {
                    key: {"v": 1, "key": key} for key in ("a", "b", "c")
                }
            else:
                assert sorted(event.payload["n"] for event in expected) == [0, 1, 2]
            cipher.damage = 1
            assert read().items == [expected[0], expected[2]]
            cipher.damage = None
            cipher.failure = "decrypt"
            with pytest.raises(EnvelopeCipherUnavailableError):
                read()
            cipher.failure = None
            assert read().items == expected
        cipher.failure = "encrypt"
        with pytest.raises(EnvelopeCipherUnavailableError):
            store.append_events(project, "usage", [{"v": 1, "n": 99}])
        cipher.failure = None
        assert len(reads[1]().items) == 3
        with monkeypatch.context() as patch:
            patch.delitem(envelope._ciphers, "factory")
            with pytest.raises(EnvelopeCipherUnavailableError):
                store.get_doc(project, "note", "a")
            with pytest.raises(EnvelopeCipherUnavailableError):
                reads[0]()


@pytest.mark.parametrize("encrypted_default", [False, True])
def test_worker_leases_do_not_use_factory_cipher(
    store: SqlAlchemyBetaFactoryStore,
    project: str,
    monkeypatch: pytest.MonkeyPatch,
    encrypted_default: bool,
) -> None:
    default_cipher = _BatchCipher()
    if encrypted_default:
        monkeypatch.setitem(envelope._ciphers, "default", default_cipher)
    cipher = _BatchCipher()
    monkeypatch.setitem(envelope._ciphers, "factory", cipher)

    def refuse(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("worker lease called the Factory cipher")

    with monkeypatch.context() as patch:
        for method in ("encrypt", "decrypt", "encrypt_many", "decrypt_many"):
            patch.setattr(cipher, method, refuse)
        assert store.acquire_lease("batch-test", "holder", 60) == {}
        assert store.acquire_lease("batch-test", "holder", 60, state={"cursor": 1}) == {
            "cursor": 1
        }
        store.release_lease("batch-test", "holder")
        assert store.acquire_lease("batch-test", "next", 60) == {"cursor": 1}
        store.release_lease("batch-test", "next", completed=True)
    assert default_cipher.calls == ([("encrypt", 0, 1)] * 3 if encrypted_default else [])
