"""The beta Factory store: gated, capped, rate-limited documents and events on their own pool."""

from __future__ import annotations

import hashlib
import os
import subprocess
import sys
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa

import omnigent
from omnigent.db.beta_factory_models import SqlBetaFactoryDoc
from omnigent.db.db_models import workspace_scope
from omnigent.db.utils import get_or_create_engine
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
    day_of,
    is_reserved_scope,
    paired_kinds,
    user_scope,
)
from tests.db.test_migration_beta_factory_tables import _imported_modules
from tests.factory.conftest import TEST_KEY, FakeClock


def _pages(fetch: Any) -> list[list[Any]]:
    pages, cursor = [], None
    while True:
        page = fetch(cursor)
        pages.append(page.items)
        if page.next_cursor is None:
            return pages
        cursor = page.next_cursor


@contextmanager
def _statements(engines: list[sa.Engine]) -> Iterator[list[str]]:
    """Record the SQL each engine runs inside the ``with`` block."""
    statements: list[str] = []

    def record(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        statements.append(statement)

    for engine in engines:
        sa.event.listen(engine, "before_cursor_execute", record)
    try:
        yield statements
    finally:
        for engine in engines:
            sa.event.remove(engine, "before_cursor_execute", record)


def test_documents_replace_by_key_and_list_in_key_order(
    store: SqlAlchemyBetaFactoryStore, project: str, clock: FakeClock
) -> None:
    for key in ("b", "a:2", "a:1", "c"):
        assert store.put_doc(project, "note", key, {"v": 1, "text": key}) is True
    assert store.put_doc(project, "note", "c", {"v": 2, "text": "new"}) is True
    doc = store.get_doc(project, "note", "c")
    assert doc is not None and doc.payload == {"v": 2, "text": "new"} and doc.expires_day is None
    pages = _pages(lambda after: store.list_docs(project, "note", after=after, limit=3))
    assert [[doc.key for doc in page] for page in pages] == [["a:1", "a:2", "b"], ["c"]]
    assert [doc.key for doc in store.list_docs(project, "note", prefix="a:").items] == [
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


def test_document_caps_count_new_keys_exactly(
    store: SqlAlchemyBetaFactoryStore, project: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    for index in range(5):
        store.put_doc(project, "note", f"k{index}", {"v": 1})
    store.put_doc(project, "note", "k0", {"v": 2})
    with pytest.raises(BetaCapError):
        store.put_doc(project, "note", "k5", {"v": 1})
    assert store.delete_doc(project, "note", "k0") is True
    assert store.put_doc(project, "note", "k5", {"v": 1}) is True
    assert store.put_doc(uuid.uuid4().hex, "note", "k6", {"v": 1}) is True

    monkeypatch.setattr(beta_store, "PROJECT_DOC_CAP", 6)
    assert store.put_doc(project, "seen", "s0", {"v": 1}) is True
    with pytest.raises(BetaCapError):
        store.put_doc(project, "seen", "s1", {"v": 1})
    assert [doc.key for doc in store.list_docs(project, "seen").items] == ["s0"]


def test_each_user_has_a_scope_with_caps_of_their_own(
    store: SqlAlchemyBetaFactoryStore,
) -> None:
    alice, bob = user_scope("alice@example.com"), user_scope("bob@example.com")
    assert alice == user_scope("alice@example.com") and alice != bob
    digest = hashlib.sha256(b"alice@example.com").hexdigest()
    assert alice == USER_SCOPE_PREFIX + digest[:16] and len(alice) == 32
    assert all(is_reserved_scope(scope) for scope in (alice, user_scope(None), WORKSPACE_SCOPE))
    assert not is_reserved_scope(uuid.uuid4().hex)
    for index in range(5):
        assert store.put_doc(alice, "user_note", f"k{index}", {"v": 1}) is True
    with pytest.raises(BetaCapError):
        store.put_doc(alice, "user_note", "k5", {"v": 1})
    # Keys carry no user hash: the scope already belongs to one user.
    assert store.put_doc(bob, "user_note", "k5", {"v": 1}) is True
    assert [doc.key for doc in store.list_docs(bob, "user_note").items] == ["k5"]


def test_kinds_live_only_in_their_scope(store: SqlAlchemyBetaFactoryStore, project: str) -> None:
    alice = user_scope("alice@example.com")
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
        Scope.USER: user_scope("alice@example.com"),
        Scope.WORKSPACE: WORKSPACE_SCOPE,
    }
    text = "Q4 revenue goal"
    for name, kind in kinds.DOC_KINDS.items():
        scope = scopes[kind.scope]
        for call in (
            partial(store.put_doc, scope, name, text, {"v": 1}),
            partial(store.get_doc, scope, name, text),
            partial(store.delete_doc, scope, name, text),
        ):
            with pytest.raises(BetaStoreError, match="has the form") as refused:
                call()
            assert text not in str(refused.value)
        if name in paired_kinds():
            # Only the paired writes change these; reads take the same keys.
            assert store.get_doc(scope, name, kind.key.example()) is None
            continue
        assert store.put_doc(scope, name, kind.key.example(), {"v": 1}) is True
        assert store.get_doc(scope, name, kind.key.example()) is not None
    with pytest.raises(BetaStoreError, match="prefix"):
        store.list_docs(project, "note", prefix="Q4 revenue")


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
    store: SqlAlchemyBetaFactoryStore, project: str
) -> None:
    with pytest.raises(BetaValueTooLargeError):
        store.put_doc(project, "note", "k" * 129, {"v": 1})
    with pytest.raises(BetaValueTooLargeError):
        store.put_doc(project, "note", "big", {"v": 1, "text": os.urandom(20_000).hex()})
    with pytest.raises(BetaValueTooLargeError):
        store.append_events(project, "usage", [{"v": 1, "blob": os.urandom(5_000).hex()}])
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


def test_events_append_to_their_day_and_read_in_bounded_pages(
    store: SqlAlchemyBetaFactoryStore, project: str, clock: FakeClock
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
    assert [[event.day for event in page] for page in pages] == [[day, day], [day, day + 1]]
    assert sorted(event.payload["n"] for page in pages for event in page) == [0, 1, 2, 3]
    later = store.read_events(project, "usage", first_day=day + 1, last_day=day + 1).items
    assert [event.payload["n"] for event in later] == [3]
    with pytest.raises(BetaStoreError):
        store.read_events(project, "usage", first_day=day, last_day=day + 31)
    with pytest.raises(BetaStoreError):
        store.append_events(project, "usage", [{"v": 1}] * 51)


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


def test_reads_skip_payloads_they_cannot_open(
    store: SqlAlchemyBetaFactoryStore, project: str, db_uri: str
) -> None:
    store.put_doc(project, "note", "good", {"v": 1})
    with get_or_create_engine(db_uri).begin() as connection:
        for key, payload in (
            (b"unversioned", {"text": "no version"}),
            (b"garbled", sa.type_coerce(b"\x00not an envelope", sa.LargeBinary)),
        ):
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
    assert [doc.key for doc in store.list_docs(project, "note").items] == ["good"]
    assert store.get_doc(project, "note", "garbled") is None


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
        assert store.read_events(project, "usage", first_day=day, last_day=day).items == []
        for index in range(5):
            assert store.put_doc(project, "note", f"k{index}", {"v": 1}) is True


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
    user = user_scope("alice@example.com")
    closed.update({project, user})
    with _statements([store._engine, get_or_create_engine(db_uri)]) as statements:
        assert store.put_doc(project, "note", "k2", {"v": 1}) is False
        assert store.put_doc(user, "user_note", "k", {"v": 1}) is False
        assert store.get_doc(project, "note", "k") is None
        assert store.list_docs(project, "note").items == []
        assert store.delete_doc(project, "note", "k") is False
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
    with _statements([store._engine]) as statements:
        store.list_docs(project, "note", prefix="a")
        store.read_events(project, "usage", first_day=day, last_day=day)
    selects = [statement for statement in statements if statement.lstrip().startswith("SELECT")]
    hinted = store._engine.dialect.name != "mysql" or all(
        "MAX_EXECUTION_TIME" in statement for statement in selects
    )
    assert len(selects) == 2 and hinted
    assert all("LIMIT" in statement.upper() for statement in selects)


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
