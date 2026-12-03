"""The beta Factory store: gated, capped, rate-limited documents and events on their own pool."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
import zstandard

import omnigent
from omnigent.db.beta_factory_models import (
    SqlBetaFactoryDoc,
    SqlBetaFactoryEvent,
    SqlBetaFactoryQueue,
)
from omnigent.db.db_models import workspace_scope
from omnigent.db.envelope import ENVELOPE_FORMAT
from omnigent.db.utils import get_or_create_engine
from omnigent.factory.beta import kinds
from omnigent.factory.beta import store as beta_store
from omnigent.factory.beta.kinds import DocKind
from omnigent.factory.beta.store import (
    POOL_SIZE,
    USER_SCOPE,
    BetaCapError,
    BetaRateLimitError,
    BetaStoreError,
    BetaValueTooLargeError,
    SqlAlchemyBetaFactoryStore,
    day_of,
)
from tests.db.test_migration_beta_factory_tables import _imported_modules
from tests.factory._beta_helpers import FakeClock, _docs, _statements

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
            .where(SqlBetaFactoryDoc.project_id == project, SqlBetaFactoryDoc.doc_key == b"c")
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
    store: SqlAlchemyBetaFactoryStore,
    project: str,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for index in range(5):
        store.put_doc(project, "note", f"k{index}", {"v": 1})
    store.put_doc(project, "note", "k0", {"v": 2})
    with pytest.raises(BetaCapError):
        store.put_doc(project, "note", "k5", {"v": 1})
    assert store.delete_doc(project, "note", "k0") is True
    assert store.put_doc(project, "note", "k5", {"v": 1}) is True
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
    limited = DocKind(code=901, cap=50, writes_per_second=1.0, burst=2)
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


def _unreadable_payloads() -> list[Any]:
    """Stored payloads no reader can open, each broken in a different way."""
    plaintext = bytes((ENVELOPE_FORMAT, 0x00))
    metadata = b'{"key_id":"k1"}'
    nested = zstandard.ZstdCompressor().compress(b"[" * 100_000 + b"]" * 100_000)
    broken = (
        b"\x00not an envelope",
        plaintext + b"\x00\x01not a zstd frame",
        bytes((ENVELOPE_FORMAT, 0x01)) + len(metadata).to_bytes(2, "big") + metadata + b"secret",
        plaintext + b"\x00\x01" + nested,
    )
    # The column type seals the dict, so only its missing "v" is wrong.
    return [{"text": "no version"}, *(sa.type_coerce(raw, sa.LargeBinary) for raw in broken)]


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
                project, "usage", first_day=day, last_day=day, after=after, limit=len(payloads)
            )
        )
        for index in range(len(payloads)):
            assert store.get_doc(project, "note", f"bad{index}") is None
    assert [[doc.key for doc in page] for page in doc_pages] == [[], ["good"]]
    assert [[event.payload for event in page] for page in event_pages] == [[], [{"v": 1, "n": 1}]]
    logged = "\n".join(record.getMessage() for record in caplog.records)
    for error in (
        "BetaStoreError",
        "ValueError",
        "ZstdError",
        "EnvelopeCipherUnavailableError",
        "RecursionError",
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
    closed.update({project, USER_SCOPE})
    with _statements([store._engine, get_or_create_engine(db_uri)]) as statements:
        assert store.put_doc(project, "note", "k2", {"v": 1}) is False
        assert store.put_doc(USER_SCOPE, "note", "user-hash:k", {"v": 1}) is False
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
    with _statements([store._engine]) as statements:
        store.list_docs(project, "note", prefix="a")
        store.read_events(project, "usage", first_day=day, last_day=day)
    selects = [statement for statement in statements if statement.lstrip().startswith("SELECT")]
    hinted = store._engine.dialect.name != "mysql" or all(
        "MAX_EXECUTION_TIME" in statement for statement in selects
    )
    assert len(selects) == 2 and hinted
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
