"""Document/event journeys and shared-engine lifetime run against real storage."""

from __future__ import annotations

import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa

import omnigent
from omnigent.db.beta_factory_models import (
    SqlBetaFactoryDoc,
)
from omnigent.db.utils import get_or_create_engine
from omnigent.factory.beta import kinds, slack_reply
from omnigent.factory.beta import store as beta_store
from omnigent.factory.beta.kinds import CONNECTION_RULE_MAX_BYTES
from omnigent.factory.beta.store import (
    BetaStoreError,
    SqlAlchemyBetaFactoryStore,
    WorkerLease,
    day_of,
)
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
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
    clock.now += 86_400
    assert store.update_doc(project, "seen", "x", lambda current: {**current, "n": 1})
    assert store.get_doc(project, "seen", "x").expires_day == seen.expires_day
    assert store.update_doc(project, "seen", "x", lambda current: {**current, "n": 2}, renew=True)
    assert store.get_doc(project, "seen", "x").expires_day == day_of(clock.now) + 30
    assert not store.update_doc(project, "seen", "y", lambda current: current)
    assert store.update_doc(project, "seen", "y", lambda _current: None, create={"v": 1, "n": 0})
    created = store.get_doc(project, "seen", "y")
    assert created is not None and created.payload == {"v": 1, "n": 0}
    assert created.expires_day == day_of(clock.now) + 30
    assert not store.update_doc(project, "seen", "y", lambda _current: None, create={"v": 1})
    assert store.get_doc(project, "seen", "y").payload == {"v": 1, "n": 0}
    # A claim holder is created only together with its claim.
    with pytest.raises(BetaStoreError, match="create can't"):
        store.update_doc(
            project,
            "slack_binding",
            "a" * 32,
            lambda current: current,
            create={"v": 1},
            claim_kind="slack_channel",
        )
    assert store.delete_doc(project, "note", "b") is True
    assert store.delete_doc(project, "note", "b") is False
    with pytest.raises(BetaStoreError):
        store.put_doc(project, "note", "d", {"text": "unversioned"})
    with pytest.raises(BetaStoreError):
        store.put_doc(project, "unknown", "d", {"v": 1})


def test_a_connection_forward_rechecks_its_limit_and_its_undo_takes_it_back(
    store: SqlAlchemyBetaFactoryStore, project: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A duplicate or a full counter writes nothing; an undo deletes the record and its counts.

    Two slots fit a record beside its counter, so a leaked slot refuses the last record.
    """
    spec = kinds.DOC_KINDS["connection_forward"]
    monkeypatch.setitem(kinds.DOC_KINDS, "connection_forward", replace(spec, cap=2))
    first, second, counter = "a" * 64, "b" * 64, "h0000001:project"

    def count() -> int:
        doc = store.get_doc(project, "connection_forward", counter)
        return doc.payload["n"] if doc is not None else 0

    assert store.record_connection_forward(project, first, {"v": 1}, [(counter, 2)]) == "recorded"
    assert store.record_connection_forward(project, first, {"v": 1}, [(counter, 2)]) == "duplicate"
    assert store.record_connection_forward(project, second, {"v": 1}, [(counter, 1)]) == "limited"
    assert store.get_doc(project, "connection_forward", second) is None and count() == 1
    assert store.undo_connection_forward(project, first, [counter])
    assert store.get_doc(project, "connection_forward", first) is None and count() == 0
    assert not store.undo_connection_forward(project, first, [counter])
    assert store.record_connection_forward(project, second, {"v": 1}, [(counter, 1)]) == "recorded"


def test_generic_locked_reads_apply_the_kind_decode_limit(
    store: SqlAlchemyBetaFactoryStore, project: str
) -> None:
    """A connection rule over its kind's decoded limit never reaches an update callback."""
    seen: list[dict[str, Any]] = []

    def change(current: dict[str, Any]) -> None:
        seen.append(current)

    small = {"v": 1, "filters": {}}
    oversized = {"v": 1, "filters": {"padding": "x" * CONNECTION_RULE_MAX_BYTES}}
    for key, payload in (("a" * 32, small), ("b" * 32, oversized)):
        assert store.put_doc(project, "connection_rule", key, payload)
    for key in ("a" * 32, "b" * 32):
        assert not store.update_doc(project, "connection_rule", key, change)
    assert seen == [small]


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


def test_beta_and_main_store_share_an_engine_that_survives_beta_close(
    store: SqlAlchemyBetaFactoryStore, project: str, db_uri: str
) -> None:
    """Sharing preserves deployment connection settings and other stores' live pool."""
    main = SqlAlchemyProjectStore(db_uri)
    assert store._engine is main._engine
    main.create(project, "Shared engine", None)
    assert store.put_doc(project, "note", "k", {"v": 1}) is True
    pool = main._engine.pool

    store.close()

    assert main._engine.pool is pool
    saved = main.get(project, user_id=None)
    assert saved is not None and saved.name == "Shared engine"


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


def test_a_stream_kept_as_long_as_the_longest_is_left_to_the_catch_all_purge(
    store: SqlAlchemyBetaFactoryStore,
    project: str,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stream kept as long as the longest retention adds no purge step of its own."""
    from functools import partial

    from omnigent.factory.beta import kinds

    longest = max(
        beta_store.UNKNOWN_STREAM_TTL_DAYS,
        *(stream.ttl_days for stream in kinds.EVENT_STREAMS.values()),
    )
    monkeypatch.setitem(kinds.EVENT_STREAMS, "long", kinds.EventStream(code=950, ttl_days=longest))
    monkeypatch.setitem(kinds.EVENT_STREAMS, "short", kinds.EventStream(code=951, ttl_days=7))
    assert store.append_events(project, "long", [{"v": 1}]) == 1
    clock.now += (longest + 1) * 86_400
    event_steps = {
        step.args: step
        for step in store.purge_steps()
        if isinstance(step, partial) and step.func == store._purge_events
    }
    assert (950, longest) not in event_steps
    assert (951, 7) in event_steps
    assert event_steps[(None, longest)]() == 1
