"""Tests for the saved workflow store: ownership, names, pages, edits and limits."""

from __future__ import annotations

import base64
import json
import logging
import random
import sqlite3
import string
import uuid
from collections.abc import Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, contextmanager
from threading import Barrier
from typing import Any

import httpx
import pytest
import respx
from sqlalchemy import Engine, Table, Update, create_engine, event, insert, select
from sqlalchemy.dialects import mysql
from sqlalchemy.exc import StatementError

from omnigent.db import compression
from omnigent.db import utils as db_utils
from omnigent.db.db_models import (
    MAX_STORED_VALUE_BYTES,
    SqlPreference,
    SqlWorkflow,
    current_workspace_id,
    workspace_scope,
)
from omnigent.db.query_context import current_query_name
from omnigent.db.utils import create_small_pool_engine, get_or_create_engine, shared_read_scope
from omnigent.entities.workflow import InvalidWorkflowError, Workflow
from omnigent.server.auth import RESERVED_USER_LOCAL
from omnigent.server.feature_flags import Feature
from omnigent.stores.workflow_store import (
    WorkflowNameTakenError,
    WorkflowStore,
    workflow_page_cursor,
)
from omnigent.util.uuid import InvalidUuidError
from tests._helpers.import_host_harness import serving_features
from tests._helpers.statements import recorded_statements
from tests.db.test_d1_fts_dialect import _TXN_KEYWORDS, _d1_response

ALICE = "alice@example.com"
BOB = "bob@example.com"
STEPS = [
    {"id": "build", "name": "Build"},
    {"id": "test", "name": "Test", "goal": "Run the suite", "depends_on": ["build"]},
]


@pytest.fixture()
def store(db_uri: str) -> WorkflowStore:
    return WorkflowStore(db_uri)


def _save(store: WorkflowStore, name: str, *, user_id: str | None = ALICE) -> Workflow:
    return store.create(user_id=user_id, name=name, description=f"Run {name}.", steps=STEPS)


def test_a_saved_workflow_reads_back_only_for_its_owner(store: WorkflowStore) -> None:
    saved = store.create(
        user_id=ALICE, name="  nightly \n build ", description=" Build main.\n", steps=STEPS
    )
    assert (saved.name, saved.description) == ("nightly build", "Build main.")
    assert saved.steps == [
        {"id": "build", "name": "Build", "goal": None, "depends_on": []},
        {"id": "test", "name": "Test", "goal": "Run the suite", "depends_on": ["build"]},
    ]
    assert saved.created_at == saved.updated_at
    assert store.get(saved.id, user_id=ALICE) == saved
    assert store.get(saved.id, user_id=BOB) is None
    assert store.get(saved.id, user_id=None) is None
    local = _save(store, "local", user_id=None)
    assert local.user_id == RESERVED_USER_LOCAL
    assert store.get(local.id, user_id=None) == local
    assert store.get(local.id, user_id=RESERVED_USER_LOCAL) == local
    with get_or_create_engine(store.storage_location).connect() as connection:
        assert (
            connection.execute(
                select(SqlWorkflow.user_id).where(SqlWorkflow.id == local.id)
            ).scalar_one()
            == RESERVED_USER_LOCAL
        )
        assert (
            connection.execute(
                select(SqlPreference.key)
                .where(SqlPreference.user_id == "__workflow_owners__")
                .limit(1)
            ).first()
            is None
        )


@pytest.mark.parametrize("user_id", [ALICE, None])
def test_names_are_unique_per_owner(store: WorkflowStore, user_id: str | None) -> None:
    deploy = _save(store, "deploy", user_id=user_id)
    with pytest.raises(WorkflowNameTakenError):
        _save(store, "deploy", user_id=user_id)
    _save(store, "deploy", user_id=BOB)
    release = _save(store, "release", user_id=user_id)
    with pytest.raises(WorkflowNameTakenError):
        store.update(release.id, user_id=user_id, name="deploy")
    assert store.get(release.id, user_id=user_id) == release
    assert store.update(deploy.id, user_id=user_id, name="deploy") is not None
    if get_or_create_engine(store.storage_location).dialect.name == "mysql":
        with pytest.raises(WorkflowNameTakenError):
            _save(store, "Deploy", user_id=user_id)
    else:
        assert _save(store, "Deploy", user_id=user_id).name == "Deploy"


@pytest.mark.parametrize("user_id", [ALICE, None])
@pytest.mark.parametrize("operation", ["create", "rename", "mixed"])
def test_competing_saves_cannot_claim_the_same_name(
    store: WorkflowStore, db_uri: str, user_id: str | None, operation: str
) -> None:
    originals = [
        _save(store, f"original {index}", user_id=user_id)
        if operation == "rename" or (operation == "mixed" and index % 2)
        else None
        for index in range(4)
    ]
    ready = Barrier(len(originals))

    def save(index: int) -> Workflow | None:
        competing = WorkflowStore(db_uri)
        ready.wait(timeout=10)
        try:
            original = originals[index]
            if original is not None:
                return competing.update(original.id, user_id=user_id, name="shared name")
            return _save(competing, "shared name", user_id=user_id)
        except WorkflowNameTakenError:
            return None

    with ThreadPoolExecutor(max_workers=len(originals)) as pool:
        results = list(pool.map(save, range(len(originals))))
    winners = [result for result in results if result is not None]
    assert len(winners) == 1
    page, has_more = store.list_page(user_id=user_id, name="shared name", limit=2)
    assert page == winners and not has_more


@pytest.mark.parametrize("user_id", [ALICE, None])
def test_pages_go_by_name_and_filter_by_name(store: WorkflowStore, user_id: str | None) -> None:
    for name in ("deploy-prod", "build", "deploy-staging", "audit", "cleanup"):
        _save(store, name, user_id=user_id)
    _save(store, "deploy-bob", user_id=BOB)
    names: list[str] = []
    after = None
    while True:
        page, has_more = store.list_page(user_id=user_id, limit=2, after=after)
        assert all(
            [step["id"] for step in workflow.steps] == ["build", "test"] for workflow in page
        )
        names += [workflow.name for workflow in page]
        if not has_more:
            break
        after = workflow_page_cursor(page[-1])
    assert names == ["audit", "build", "cleanup", "deploy-prod", "deploy-staging"]
    exact, _ = store.list_page(user_id=user_id, limit=10, name="build")
    assert [workflow.name for workflow in exact] == ["build"]
    with pytest.raises(InvalidWorkflowError, match="one of your workflows"):
        store.list_page(user_id=BOB, limit=10, after=exact[0].id)
    with pytest.raises(InvalidWorkflowError, match="a workflow ID"):
        store.list_page(user_id=user_id, limit=10, after="not-an-id")
    with pytest.raises(InvalidWorkflowError, match="a workflow cursor"):
        store.list_page(user_id=user_id, limit=10, after="name:!!")
    remaining, _ = store.list_page(user_id=user_id, limit=10, after=exact[0].id)
    assert [workflow.name for workflow in remaining] == [
        "cleanup",
        "deploy-prod",
        "deploy-staging",
    ]
    cursor = workflow_page_cursor(exact[0])
    renamed = store.update(exact[0].id, user_id=user_id, name="zz-build")
    assert renamed is not None and renamed.name == "zz-build"
    following, _ = store.list_page(user_id=user_id, limit=2, after=cursor)
    assert [workflow.name for workflow in following] == ["cleanup", "deploy-prod"]
    store.delete(exact[0].id, user_id=user_id)
    following, has_more = store.list_page(user_id=user_id, limit=10, after=cursor)
    assert following == remaining and not has_more


def test_an_update_keeps_what_it_leaves_out_and_checks_the_result(store: WorkflowStore) -> None:
    saved = _save(store, "deploy")
    renamed = store.update(saved.id, user_id=ALICE, name="ship")
    assert renamed is not None
    assert (renamed.name, renamed.description, renamed.steps) == (
        "ship",
        saved.description,
        saved.steps,
    )
    replaced = store.update(saved.id, user_id=ALICE, steps=[{"id": "only", "name": "Only"}])
    assert replaced is not None and replaced.steps == [
        {"id": "only", "name": "Only", "goal": None, "depends_on": []}
    ]
    stored = store.get(saved.id, user_id=ALICE)
    assert stored is not None and stored.steps == replaced.steps
    cycle = [
        {"id": "a", "name": "A", "depends_on": ["b"]},
        {"id": "b", "name": "B", "depends_on": ["a"]},
    ]
    with pytest.raises(InvalidWorkflowError, match="cycle"):
        store.update(saved.id, user_id=ALICE, steps=cycle)
    with pytest.raises(InvalidWorkflowError, match="description must be valid Unicode text"):
        store.update(saved.id, user_id=ALICE, description="\ud800")
    assert store.get(saved.id, user_id=ALICE) == stored
    assert store.update(saved.id, user_id=BOB, name="mine") is None


def test_a_description_written_meanwhile_outlives_a_stale_replacement(
    store: WorkflowStore,
) -> None:
    saved = _save(store, "deploy")
    assert store.update(saved.id, user_id=ALICE, description="Edited elsewhere.") is not None
    kept = store.update(
        saved.id,
        user_id=ALICE,
        description="From an older proposal.",
        expected_description=saved.description,
        steps=[{"id": "only", "name": "Only"}],
    )
    assert kept is not None and kept.description == "Edited elsewhere."
    assert kept.steps == [{"id": "only", "name": "Only", "goal": None, "depends_on": []}]
    replaced = store.update(
        saved.id,
        user_id=ALICE,
        description="From the newest proposal.",
        expected_description="Edited elsewhere.",
    )
    assert replaced is not None and replaced.description == "From the newest proposal."
    assert store.get(saved.id, user_id=ALICE) == replaced


def test_a_description_keeps_its_proposal_until_written_otherwise(store: WorkflowStore) -> None:
    saved = _save(store, "deploy")
    assert saved.description_source is None
    proposal, newer = "a" * 32, "b" * 32
    proposed = store.update(
        saved.id, user_id=ALICE, description="From a proposal.", description_source=proposal
    )
    assert proposed is not None and proposed.description_source == proposal
    kept = store.update(saved.id, user_id=ALICE, steps=[{"id": "only", "name": "Only"}])
    assert kept is not None and kept.description_source == proposal
    stale = store.update(
        saved.id,
        user_id=ALICE,
        description="From a stale page.",
        expected_description="Not the description.",
        description_source=newer,
    )
    assert stale is not None
    assert (stale.description, stale.description_source) == ("From a proposal.", proposal)
    edited = store.update(saved.id, user_id=ALICE, description="From a proposal.")
    assert edited is not None and edited.description_source is None
    assert store.get(saved.id, user_id=ALICE) == edited
    # A new planning chat's journal holds none of the old chat's proposals.
    store.update(saved.id, user_id=ALICE, description="Again.", description_source=proposal)
    replanned = store.update(saved.id, user_id=ALICE, planning_session_id="c" * 32)
    assert replanned is not None and replanned.description_source is None
    # A description saved with the new chat keeps the source it names.
    moved = store.update(
        saved.id,
        user_id=ALICE,
        description="From the new chat.",
        description_source=newer,
        planning_session_id="d" * 32,
    )
    assert moved is not None and moved.description_source == newer
    # Keeping the description over a later proposal records that proposal instead.
    declined = "e" * 32
    kept_over = store.update(
        saved.id,
        user_id=ALICE,
        description="From the new chat.",
        expected_description="From the new chat.",
        description_source=declined,
    )
    assert kept_over is not None and kept_over.description == "From the new chat."
    assert kept_over.description_source == declined
    assert store.get(saved.id, user_id=ALICE) == kept_over


def test_invalid_or_oversized_workflows_are_refused(store: WorkflowStore) -> None:
    with pytest.raises(InvalidWorkflowError, match="description must not be empty"):
        store.create(user_id=ALICE, name="x", description=" ", steps=STEPS)
    with pytest.raises(InvalidWorkflowError, match="at most 2000"):
        store.create(user_id=ALICE, name="x", description="d" * 2001, steps=STEPS)
    with pytest.raises(InvalidWorkflowError, match="description must be valid Unicode text"):
        store.create(user_id=ALICE, name="x", description="\ud800", steps=STEPS)
    with pytest.raises(InvalidWorkflowError, match="unknown fields: agent"):
        store.create(
            user_id=ALICE,
            name="x",
            description="d",
            steps=[{"id": "a", "name": "A", "agent": "x"}],
        )
    # Random text barely compresses: within the raw plan limit, but not the stored one.
    noise = random.Random(7)
    steps = [
        {
            "id": f"s{index}",
            "name": f"Step {index}",
            "goal": "".join(noise.choices(string.ascii_letters + string.digits, k=300)),
        }
        for index in range(90)
    ]
    with pytest.raises(InvalidWorkflowError, match=f"limit is {MAX_STORED_VALUE_BYTES}"):
        store.create(user_id=ALICE, name="big", description="d", steps=steps)
    assert store.list_page(user_id=ALICE, limit=10) == ([], False)


def test_get_many_reads_workflows_whoever_owns_them(store: WorkflowStore) -> None:
    """For callers that checked a grant: each found once, missing and malformed IDs skipped."""
    alices, bobs = _save(store, "a"), _save(store, "b", user_id=BOB)
    missing = "0" * 31 + "1"
    assert store.get_many([bobs.id, alices.id.upper(), missing, "not-an-id", bobs.id]) == {
        alices.id: alices,
        bobs.id: bobs,
    }
    assert store.get_many([]) == {}
    assert store.get_many(["not-an-id"]) == {}


def _workflow_ids(count: int) -> list[str]:
    return [f"ab{index:030x}" for index in range(count)]


def _seed_names(engine: Engine, ids: Sequence[str], owner: str = ALICE) -> dict[str, str]:
    workspace = current_workspace_id()
    names = {wid: f"workflow-{workspace}-{wid}" for wid in ids}
    with engine.begin() as connection:
        connection.execute(
            insert(SqlWorkflow),
            [
                {
                    "workspace_id": workspace,
                    "id": wid,
                    "user_id": owner,
                    "name": name,
                    "description": b"Run the workflow.",
                    "plan": b'{"steps":[]}',
                    "created_at": 1,
                    "updated_at": 1,
                }
                for wid, name in names.items()
            ],
        )
    return names


def _assert_names_parity(
    store: WorkflowStore,
    ids: list[str],
    expected: dict[str, str],
    chunks: list[int],
    *,
    user_id: str | None = ALICE,
) -> list[tuple[str, Any]]:
    engine = get_or_create_engine(store.storage_location)
    with serving_features(set()) as active:
        with recorded_statements(store.storage_location) as statements:
            legacy = store.names(ids, user_id=user_id)
        assert legacy == expected
        # Account for the entire call, including SQLite session setup.
        setup = (
            ["PRAGMA foreign_keys = ON", "PRAGMA busy_timeout = 20000"]
            if engine.dialect.name == "sqlite"
            else []
        )
        assert len(statements) == len(setup) + 1
        assert statements[:-1] == setup
        assert statements[-1].startswith("SELECT workflows.id, workflows.name ")
        if engine.dialect.name == "mysql":
            assert "FORCE INDEX (PRIMARY)" in statements[-1]

        reads: list[tuple[str, Any]] = []

        def capture(_conn, _cursor, sql, params, context, _many):
            if sql.startswith("SELECT"):
                assert current_query_name() == "omnigent.workflows.get_workflow_names"
                assert "workflows.id IN (" in sql
                mysql_sql = (
                    sql
                    if engine.dialect.name == "mysql"
                    else str(context.compiled.statement.compile(dialect=mysql.dialect()))
                )
                assert "FORCE INDEX (PRIMARY)" in mysql_sql
                reads.append((sql, params))

        active.add(Feature.BOUNDED_STORE_READS_P1)
        event.listen(engine, "before_cursor_execute", capture)
        try:
            assert store.names(ids, user_id=user_id) == legacy
        finally:
            event.remove(engine, "before_cursor_execute", capture)

    assert [len(params) - 2 for _, params in reads] == chunks
    return reads


def test_names_empty_never_queries(store: WorkflowStore) -> None:
    with serving_features(set()) as active:
        with recorded_statements(store.storage_location) as statements:
            assert store.names([], user_id=ALICE) == {}
            active.add(Feature.BOUNDED_STORE_READS_P1)
            assert store.names([], user_id=ALICE) == {}
        assert statements == []


@pytest.mark.parametrize("user_id", [ALICE, None])
def test_names_preserve_owner_and_missing_ids_at_chunk_boundaries(
    store: WorkflowStore, user_id: str | None
) -> None:
    engine = get_or_create_engine(store.storage_location)
    ids = _workflow_ids(1_050)
    owner = RESERVED_USER_LOCAL if user_id is None else user_id
    # Leave a missing ID and another owner's ID in each full chunk.
    owned = _seed_names(engine, [wid for i, wid in enumerate(ids) if i % 200 not in (1, 2)], owner)
    _seed_names(engine, ids[1::200], BOB)
    for size, chunks in [
        (1, [1]),
        (199, [199]),
        (200, [200]),
        (201, [200, 1]),
        (400, [200, 200]),
        (401, [200, 200, 1]),
        (1_050, [200, 200, 200, 200, 200, 50]),
    ]:
        wanted = ids[:size]
        expected = {wid: owned[wid] for wid in wanted if wid in owned}
        reads = _assert_names_parity(store, wanted, expected, chunks, user_id=user_id)
        if engine.dialect.name == "sqlite":
            with engine.connect() as connection:
                for sql, params in reads:
                    plan = str(
                        connection.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, params).all()
                    )
                    assert "SEARCH workflows USING INDEX sqlite_autoindex_workflows_1" in plan
                    assert "SCAN" not in plan and "TEMP B-TREE" not in plan


def test_names_deduplicate_equivalent_uuids_and_bind_short_decodings(store: WorkflowStore) -> None:
    ids = _workflow_ids(200)
    expected = _seed_names(get_or_create_engine(store.storage_location), ids)
    aliases = [ids[0].upper(), str(uuid.UUID(ids[1])), ids[2], ids[2]]
    _assert_names_parity(store, [*aliases, *reversed(ids[2:])], expected, [200])
    _assert_names_parity(store, [*ids, *aliases], expected, [200])
    malformed = [" " * 32, " " * 30 + "ab"]
    _assert_names_parity(store, malformed, {}, [2])
    _assert_names_parity(store, [*malformed, *ids, *aliases], expected, [200, 2])


@pytest.mark.parametrize("valid_count", [0, 200])
def test_names_invalid_uuid_raises_the_same_bind_error(
    store: WorkflowStore, valid_count: int
) -> None:
    ids = [*_workflow_ids(valid_count), "not-a-uuid"]
    with serving_features(set()) as active:
        with pytest.raises(StatementError) as legacy:
            store.names(ids, user_id=ALICE)
        active.add(Feature.BOUNDED_STORE_READS_P1)
        with pytest.raises(StatementError) as bounded:
            store.names(ids, user_id=ALICE)
    assert isinstance(legacy.value.orig, InvalidUuidError)
    assert isinstance(bounded.value.orig, InvalidUuidError)
    assert bounded.value.orig.args == legacy.value.orig.args


def test_names_isolate_matching_ids_between_workspaces(store: WorkflowStore) -> None:
    engine = get_or_create_engine(store.storage_location)
    ids = _workflow_ids(203)
    workspace = current_workspace_id()
    here = _seed_names(engine, ids[:201])
    _seed_names(engine, [ids[201]], BOB)
    with workspace_scope(workspace + 1):
        there = _seed_names(engine, [ids[0], *ids[200:]])
        _assert_names_parity(store, ids, there, [200, 3])
    _assert_names_parity(store, ids, here, [200, 3])


@contextmanager
def _store_with_engine(uri: str, engine: Engine) -> Iterator[WorkflowStore]:
    previous = db_utils._engine_cache.get(uri)
    db_utils._engine_cache[uri] = engine
    try:
        yield WorkflowStore(uri)
    finally:
        if previous is None:
            db_utils._engine_cache.pop(uri, None)
        else:
            db_utils._engine_cache[uri] = previous
        engine.dispose()


def test_names_release_warm_checkout_and_use_sequential_transactions(db_uri: str) -> None:
    engine = create_small_pool_engine(db_uri, pool_size=1, pool_timeout=1)
    with (
        _store_with_engine(db_uri, engine) as store,
        serving_features({Feature.BOUNDED_STORE_READS_P1}),
    ):
        ids = _workflow_ids(401)
        expected = _seed_names(engine, ids)
        timeline: list[str] = []

        def capture(_conn, _cursor, sql, params, _context, _many):
            if sql.startswith("SELECT"):
                timeline.append(f"read {len(params) - 2}")

        with ExitStack() as listeners:
            for name in ("checkout", "begin", "commit", "rollback", "checkin"):

                def record(*_args, name=name):
                    timeline.append(name)

                event.listen(engine, name, record)
                listeners.callback(event.remove, engine, name, record)
            event.listen(engine, "before_cursor_execute", capture)
            listeners.callback(event.remove, engine, "before_cursor_execute", capture)
            with shared_read_scope():
                first = {ids[0]: expected[ids[0]]}
                assert store.names(ids[:1], user_id=ALICE) == first
                assert timeline == ["checkout", "begin", "read 1"]
                timeline.clear()
                assert store.names(ids, user_id=ALICE) == expected
                full = ["checkout", "begin", "read 200", "rollback", "checkin"]
                tail = ["checkout", "begin", "read 1", "rollback", "checkin"]
                assert timeline == ["rollback", "checkin", *full, *full, *tail]
                timeline.clear()
                assert store.names(ids[:1], user_id=ALICE) == first
                assert timeline == ["checkout", "begin", "read 1"]
            assert timeline[-2:] == ["rollback", "checkin"]


def test_names_observe_a_delete_between_chunks_without_leaking_other_rows(
    store: WorkflowStore, db_uri: str
) -> None:
    engine = get_or_create_engine(db_uri)
    ids = _workflow_ids(203)
    expected = _seed_names(engine, ids[:202])
    _seed_names(engine, ids[202:], BOB)
    workspace = current_workspace_id()
    with workspace_scope(workspace + 1):
        _seed_names(engine, ids[200:])

    def delete_during_read() -> None:
        with workspace_scope(workspace):
            # The first result must survive, but the next chunk must see the deletion.
            assert store.delete(ids[0], user_id=ALICE)
            assert store.delete(ids[200], user_id=ALICE)

    with (
        ThreadPoolExecutor(max_workers=1) as writer,
        serving_features({Feature.BOUNDED_STORE_READS_P1}),
    ):

        def after_first_chunk(*_args):
            writer.submit(delete_during_read).result(timeout=10)

        event.listen(engine, "checkin", after_first_chunk, once=True)
        try:
            actual = store.names(ids, user_id=ALICE)
        finally:
            event.remove(engine, "checkin", after_first_chunk)
    del expected[ids[200]]
    assert actual == expected


def test_names_d1_limits_every_raw_request_to_100_binds(monkeypatch: pytest.MonkeyPatch) -> None:
    from sqlalchemy_cloudflare_d1.dialect import CloudflareD1Dialect

    base = "http://d1.test/db"
    monkeypatch.setenv("CF_D1_BASE_URL", base)
    uri = "cloudflare_d1://acct:token@db"
    with (
        closing(sqlite3.connect(":memory:", isolation_level=None)) as backing,
        respx.mock() as router,
    ):

        def raw(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            sql = body["sql"]
            params = body.get("params") or []
            assert len(params) <= 100
            if sql.lstrip().split()[0].upper() in _TXN_KEYWORDS:
                return httpx.Response(200, json=_d1_response([], []))
            cursor = backing.execute(sql, params)
            columns = [column[0] for column in cursor.description or ()]
            return httpx.Response(200, json=_d1_response(columns, cursor.fetchall()))

        route = router.post(f"{base}/raw").mock(side_effect=raw)
        engine = create_engine(uri)
        with _store_with_engine(uri, engine) as store:
            assert isinstance(engine.dialect, CloudflareD1Dialect)
            SqlWorkflow.metadata.tables["workflows"].create(engine)
            ids = _workflow_ids(105)
            expected = _seed_names(engine, ids)
            with serving_features(set()) as active:
                # Split the legacy reference calls so neither one exceeds D1's bind limit.
                legacy = store.names(ids[:98], user_id=ALICE)
                legacy.update(store.names(ids[98:], user_id=ALICE))
                assert legacy == expected
                active.add(Feature.BOUNDED_STORE_READS_P1)
                route.calls.clear()
                assert store.names(ids, user_id=ALICE) == legacy
            bodies = [json.loads(call.request.content) for call in route.calls]
            reads = [body for body in bodies if body["sql"].startswith("SELECT")]
            assert [len(body["params"]) for body in reads] == [100, 9]
            chunks = []
            for body in reads:
                assert "workflows.id IN (" in body["sql"]
                owner, workspace, *bound_ids = body["params"]
                assert (workspace, owner) == (current_workspace_id(), ALICE)
                plan = str(
                    backing.execute("EXPLAIN QUERY PLAN " + body["sql"], body["params"]).fetchall()
                )
                assert "SEARCH workflows USING INDEX sqlite_autoindex_workflows_1" in plan
                assert "uq_workflows_user_id_name" not in plan
                chunks.append([base64.b64decode(value).hex() for value in bound_ids])
            assert [len(chunk) for chunk in chunks] == [98, 7]
            assert chunks == [ids[:98], ids[98:]]


def test_names_sqlite_avoids_owner_scan_on_10k_workflows_without_analyze(
    store: WorkflowStore,
) -> None:
    """Fresh SQLite without ANALYZE probes PK per chunk instead of scanning all 10k owned rows."""
    import sqlalchemy as sa

    engine = get_or_create_engine(store.storage_location)
    if engine.dialect.name != "sqlite":
        pytest.skip("SQLite fresh-planner regression")
    all_ids = _workflow_ids(10_000)
    ws = current_workspace_id()
    with engine.begin() as conn:
        for start in range(0, len(all_ids), 1_000):
            conn.execute(
                sa.insert(SqlWorkflow),
                [
                    {
                        "workspace_id": ws,
                        "id": wid,
                        "user_id": ALICE,
                        "name": f"wf-{start + idx}",
                        "description": b"",
                        "plan": b'{"steps":[]}',
                        "created_at": 1_000,
                        "updated_at": 1_000,
                    }
                    for idx, wid in enumerate(all_ids[start : start + 1_000])
                ],
            )
    wanted = all_ids[:401]
    reads: list[tuple[str, Any]] = []

    def capture(_c: Any, _cur: Any, sql: str, params: Any, _ctx: Any, _many: bool) -> None:
        if "FROM workflows" in sql:
            reads.append((sql, params))

    sa.event.listen(engine, "before_cursor_execute", capture)
    try:
        with serving_features({Feature.BOUNDED_STORE_READS_P1}):
            result = store.names(wanted, user_id=ALICE)
    finally:
        sa.event.remove(engine, "before_cursor_execute", capture)
    assert result == {wid: f"wf-{idx}" for idx, wid in enumerate(wanted)}
    assert len(reads) == 3  # 200 + 200 + 1
    with engine.connect() as conn:
        for sql, params in reads:
            plan = str(conn.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, params).all())
            assert "SEARCH workflows USING INDEX sqlite_autoindex_workflows_1" in plan, plan
            assert "uq_workflows_user_id_name" not in plan, plan
            assert "SCAN" not in plan and "TEMP B-TREE" not in plan, plan


class _AllocatingWorkflows(WorkflowStore):
    """A deployment's store that allocates workflow IDs and is told which go unused."""

    def __init__(self, storage_location: str, *, release_error: Exception | None = None) -> None:
        super().__init__(storage_location)
        self.allocated: list[tuple[str | None, str]] = []
        self.released: list[str] = []
        self._release_error = release_error

    def allocate_workflow_id(self, *, user_id: str | None, name: str) -> str:
        self.allocated.append((user_id, name))
        return f"{len(self.allocated):032x}"

    def release_workflow_id(self, workflow_id: str) -> None:
        self.released.append(workflow_id)
        if self._release_error is not None:
            raise self._release_error


@pytest.mark.parametrize("user_id", [ALICE, None])
def test_a_workflow_is_saved_under_the_id_its_store_allocates(
    db_uri: str, user_id: str | None
) -> None:
    store = _AllocatingWorkflows(db_uri)
    saved = store.create(user_id=user_id, name=" nightly \n build ", description="d", steps=STEPS)
    assert saved.id == f"{1:032x}"
    # The allocator sees the name as it is saved.
    assert store.allocated == [(user_id, "nightly build")]
    assert store.get(saved.id, user_id=user_id) == saved
    assert store.released == []


@pytest.mark.parametrize("release_error", [None, RuntimeError("the folder service is down")])
def test_a_failed_save_releases_its_id_and_an_invalid_one_allocates_none(
    db_uri: str, release_error: Exception | None, caplog: pytest.LogCaptureFixture
) -> None:
    store = _AllocatingWorkflows(db_uri, release_error=release_error)
    deploy = _save(store, "deploy")
    with caplog.at_level(logging.ERROR, logger="omnigent.stores.workflow_store"):
        # The name conflict, not the release, reaches the caller.
        with pytest.raises(WorkflowNameTakenError):
            _save(store, "deploy")
    assert store.released == [f"{2:032x}"]
    assert ("could not release the unused workflow ID" in caplog.text) is (
        release_error is not None
    )
    with pytest.raises(InvalidWorkflowError):
        store.create(user_id=ALICE, name="x", description=" ", steps=STEPS)
    assert len(store.allocated) == 2
    assert store.list_page(user_id=ALICE, limit=10) == ([deploy], False)


@pytest.mark.parametrize("user_id", [ALICE, None])
def test_a_workflow_deletes_once_and_only_for_its_owner(
    store: WorkflowStore, user_id: str | None
) -> None:
    saved = _save(store, "deploy", user_id=user_id)
    with workspace_scope(202):
        assert store.delete(saved.id, user_id=user_id) is False
    assert store.get(saved.id, user_id=user_id) == saved
    with recorded_statements(store.storage_location) as statements:
        assert store.delete(saved.id, user_id=BOB) is False
        assert store.delete(saved.id, user_id=user_id) is True
        assert store.delete(saved.id, user_id=user_id) is False
    workflow_statements = [statement for statement in statements if "workflows" in statement]
    assert len(workflow_statements) == 3, workflow_statements
    assert all("DELETE FROM workflows" in statement for statement in workflow_statements)
    assert store.get(saved.id, user_id=user_id) is None


def test_description_storage_is_capped_at_2000_bytes(store: WorkflowStore) -> None:
    saved = store.create(user_id=ALICE, name="review", description="d" * 2000, steps=STEPS)
    noise = random.Random(0)
    description = "".join(chr(noise.randrange(0x4E00, 0x9FFF)) for _ in range(2000))
    with pytest.raises(InvalidWorkflowError, match=r"description.*limit is 2000"):
        store.create(user_id=ALICE, name="oversized", description=description, steps=STEPS)
    with pytest.raises(InvalidWorkflowError, match=r"description.*limit is 2000"):
        store.update(saved.id, user_id=ALICE, description=description)
    assert store.get(saved.id, user_id=ALICE) == saved
    assert store.list_page(user_id=ALICE, limit=10) == ([saved], False)


def test_a_draft_becomes_runnable_when_its_plan_is_saved(store: WorkflowStore) -> None:
    draft = store.create(user_id=ALICE, name="draft", description="Plan a release.", steps=[])
    assert draft.steps == []
    assert store.get(draft.id, user_id=ALICE) == draft
    page, _ = store.list_page(user_id=ALICE, limit=10)
    assert page == [draft]

    renamed = store.update(draft.id, user_id=ALICE, name="release")
    assert renamed is not None and renamed.steps == []
    saved = store.update(draft.id, user_id=ALICE, steps=STEPS)
    assert saved is not None and saved.steps
    assert store.get(draft.id, user_id=ALICE) == saved
    assert store.list_page(user_id=ALICE, limit=10)[0] == [saved]


class _SealedWorkflows(WorkflowStore):
    """A fake key service, using reversible bytes to exercise the batch codec contract."""

    def __init__(self, storage_location: str, *, overheads: tuple[int, int] = (4, 4)) -> None:
        super().__init__(storage_location)
        self.overheads = overheads
        self.calls: list[tuple[str, int]] = []

    def _encode_texts(self, texts: Sequence[str]) -> list[bytes]:
        self.calls.append(("encrypt", len(texts)))
        return [
            compression.encode_encrypted(
                compression.EncryptedTextPayload(
                    text.encode()[::-1], {"key": "k" * self.overheads[index % 2]}
                )
            )
            for index, text in enumerate(texts)
        ]

    def _decode_texts(self, stored: Sequence[bytes]) -> list[bytes | str]:
        self.calls.append(("decrypt", len(stored)))
        return [
            (
                compression.decode(
                    value, decrypt=lambda payload: payload.ciphertext[::-1].decode()
                )
                or ""
            ).encode()
            for value in stored
        ]


def test_a_deployment_encodes_workflow_texts_a_page_at_a_time(db_uri: str) -> None:
    plain = WorkflowStore(db_uri)
    sealed = _SealedWorkflows(db_uri)
    first = _save(plain, "a")
    second = sealed.create(user_id=ALICE, name="b", description="Résumé du travail.", steps=STEPS)
    third = _save(sealed, "c")
    assert sealed.calls == [("encrypt", 2), ("encrypt", 2)]

    sealed.calls.clear()
    assert sealed.list_page(user_id=ALICE, limit=2) == ([first, second], True)
    assert sealed.calls == [("decrypt", 4)]
    sealed.calls.clear()
    assert sealed.list_page(user_id=ALICE, limit=2, after=second.id) == ([third], False)
    assert sealed.calls == [("decrypt", 2)]
    sealed.calls.clear()
    assert sealed.get(second.id, user_id=ALICE) == second
    assert sealed.calls == [("decrypt", 2)]

    engine = get_or_create_engine(db_uri)
    updates: list[set[str]] = []

    def capture_update(_connection, _cursor, _statement, _parameters, context, _executemany):
        compiled = context.compiled
        query = getattr(compiled, "statement", None)
        if (
            isinstance(query, Update)
            and isinstance(query.table, Table)
            and query.table.name == "workflows"
        ):
            updates.append(set(compiled.params))

    sealed.calls.clear()
    event.listen(engine, "before_cursor_execute", capture_update)
    try:
        updated = sealed.update(second.id, user_id=ALICE, description="Updated résumé.")
    finally:
        event.remove(engine, "before_cursor_execute", capture_update)
    assert updated is not None and updated.description == "Updated résumé."
    assert updated.steps == second.steps
    assert sealed.calls == [("decrypt", 2), ("encrypt", 1)]
    assert len(updates) == 1 and "plan" not in updates[0]
    assert sealed.get(second.id, user_id=ALICE) == updated

    sealed.calls.clear()
    replanned = sealed.update(second.id, user_id=ALICE, steps=[{"id": "only", "name": "Only"}])
    assert sealed.calls == [("decrypt", 2), ("encrypt", 2)]
    assert replanned is not None and [step["id"] for step in replanned.steps] == ["only"]
    assert sealed.get(second.id, user_id=ALICE) == replanned
    with engine.connect() as connection:
        stored = connection.execute(
            select(SqlWorkflow.description, SqlWorkflow.plan).where(SqlWorkflow.id == second.id)
        ).one()
        assert [value[:2] for value in stored] == [b"\x00\x02", b"\x00\x02"]
    with pytest.raises(ValueError, match="decryptor"):
        plain.get(second.id, user_id=ALICE)
    with pytest.raises(ValueError, match="decryptor"):
        plain.list_page(user_id=ALICE, name="b", limit=1)


@pytest.mark.parametrize(
    ("field", "limit", "index"), [("description", 2000, 0), ("steps", 16_383, 1)]
)
def test_workflow_limits_count_the_encrypted_envelope(
    db_uri: str, field: str, limit: int, index: int
) -> None:
    sealed = _SealedWorkflows(db_uri)
    saved = _save(sealed, "saved")
    overheads = [4, 4]
    overheads[index] = limit
    bloated = _SealedWorkflows(db_uri, overheads=(overheads[0], overheads[1]))
    with pytest.raises(InvalidWorkflowError, match=rf"{field}:.*limit is {limit}"):
        _save(bloated, "too large")
    with pytest.raises(InvalidWorkflowError, match=rf"{field}:.*limit is {limit}"):
        bloated.update(saved.id, user_id=ALICE, description="A new description.", steps=STEPS)
    assert sealed.get(saved.id, user_id=ALICE) == saved
