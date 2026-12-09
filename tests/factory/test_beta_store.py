"""Document/event journeys and connection-pool isolation run against real storage."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa

import omnigent
from omnigent.db.beta_factory_models import (
    SqlBetaFactoryDoc,
)
from omnigent.db.utils import create_small_pool_engine, get_or_create_engine
from omnigent.factory.beta import slack_reply
from omnigent.factory.beta import store as beta_store
from omnigent.factory.beta.store import (
    POOL_SIZE,
    POOL_TIMEOUT_SECONDS,
    BetaStoreError,
    SqlAlchemyBetaFactoryStore,
    WorkerLease,
    day_of,
)
from omnigent.factory.runtime import FactoryRuntime
from omnigent.stores.project_store.access import DefaultProjectAccessProvider
from tests._helpers.statements import recorded_statements
from tests.db.test_migration_beta_factory_tables import _imported_modules
from tests.factory._beta_helpers import FakeClock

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
    """Real document writes, replacements and bounded ranges preserve key order and retention."""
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


def test_events_append_to_their_day_and_read_in_bounded_pages(
    store: SqlAlchemyBetaFactoryStore, project: str, clock: FakeClock
) -> None:
    """Real events preserve their day buckets and traverse bounded continuation pages."""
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


def test_beta_pool_saturation_leaves_the_core_pool_free(
    store: SqlAlchemyBetaFactoryStore, project: str, db_uri: str
) -> None:
    """Saturating beta connections leaves the independent core database pool available."""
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


def test_supplied_engine_serves_beta_storage_and_is_disposed(
    db_uri: str, project: str, clock: FakeClock
) -> None:
    """A real engine verifies factory ownership through storage and pool disposal."""
    created: list[tuple[str, sa.Engine]] = []

    def engine_factory(uri: str) -> sa.Engine:
        engine = create_small_pool_engine(
            uri, pool_size=POOL_SIZE, pool_timeout=POOL_TIMEOUT_SECONDS
        )
        created.append((uri, engine))
        return engine

    supplied = SqlAlchemyBetaFactoryStore(
        db_uri, gate=lambda _: True, clock=clock, engine_factory=engine_factory
    )
    engine = created[0][1]
    pool = engine.pool
    try:
        assert supplied._engine is engine
        assert supplied.put_doc(project, "note", "k", {"v": 1}) is True
        doc = supplied.get_doc(project, "note", "k")
        assert doc is not None and doc.payload == {"v": 1}
        assert created == [(db_uri, engine)]
    finally:
        supplied.close()
    assert engine.pool is not pool


def test_runtime_opens_the_supplied_beta_engine_only_on_first_use(
    db_uri: str, project: str
) -> None:
    """Guards the flags-off promise through runtime forwarding and first-use timing."""
    created: list[tuple[str, sa.Engine]] = []

    def engine_factory(uri: str) -> sa.Engine:
        engine = create_small_pool_engine(
            uri, pool_size=POOL_SIZE, pool_timeout=POOL_TIMEOUT_SECONDS
        )
        created.append((uri, engine))
        return engine

    runtime = FactoryRuntime(
        db_uri,
        enabled_for=lambda _: False,
        access_provider=DefaultProjectAccessProvider(),
        beta_engine_factory=engine_factory,
    )
    try:
        assert created == []
        assert runtime.project(project) is None
        assert created == []
        beta = runtime.beta
        assert len(created) == 1
        uri, engine = created[0]
        assert uri == db_uri and beta._engine is engine
        pool = engine.pool
        assert runtime.beta is beta
        assert created == [(db_uri, engine)]
    finally:
        runtime.close()
    assert engine.pool is not pool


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
        assert slack_reply.reserve_reply(store, project, "top-level", "a" * 64, "C0123ABC") is None
        assert (
            slack_reply.reserve_reply(
                store, project, "thread", "a" * 64, "C0123ABC", "1700000000.000100"
            )
            is None
        )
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
        with pytest.raises(BetaStoreError, match="Factory is off"):
            store.list_docs(project, "note", require_enabled=True)
        assert store.delete_doc(project, "note", "k") is False
        assert store.delete_doc_by_raw_key(project, "note", b"k") is False
        with pytest.raises(BetaStoreError, match="Factory is off"):
            store.delete_doc_by_raw_key(
                project, "note", b"k", lease=WorkerLease("test-writer", "test-holder")
            )
        assert store.append_events(project, "usage", [{"v": 1}]) == 0
        assert store.read_events(project, "usage", first_day=day, last_day=day).items == []
    assert statements == []
    closed.clear()
    assert [doc.key for doc in store.list_docs(project, "note").items] == ["k"]
    assert len(store.read_events(project, "usage", first_day=day, last_day=day).items) == 1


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
