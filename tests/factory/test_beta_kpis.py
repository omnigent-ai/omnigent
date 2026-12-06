"""Versioned KPI definitions and stage moves rebuilt from bounded event pages."""

from __future__ import annotations

import random
import threading
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from typing import Any

import pytest
import sqlalchemy as sa
from pydantic import ValidationError

from omnigent.db.beta_factory_models import SqlBetaFactoryDoc
from omnigent.db.db_models import workspace_scope
from omnigent.db.utils import get_or_create_engine
from omnigent.factory.beta import kinds, kpis
from omnigent.factory.beta.kpi_models import SetProjectKpis, parse_revision
from omnigent.factory.beta.store import (
    BetaCapError,
    BetaRateLimitError,
    BetaRevisionConflictError,
    BetaStoreError,
    SqlAlchemyBetaFactoryStore,
)
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.factory.runtime import FactoryRuntime
from omnigent.factory.ticket_store import EventActor
from omnigent.stores.project_store.access import DefaultProjectAccessProvider
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests._helpers.statements import recorded_statements
from tests.factory._beta_helpers import FakeClock, _docs

OWNER = "owner@example.com"
DEFINITION = {
    "name": "Weekly deliveries",
    "metric": "tickets_shipped",
    "why": "Ship useful work.",
    "target": 3,
    "direction": "at_least",
}


@pytest.fixture
def runtime(
    db_uri: str, project: str, store: SqlAlchemyBetaFactoryStore
) -> Iterator[FactoryRuntime]:
    SqlAlchemyProjectStore(db_uri).create(project, "KPI board", OWNER)
    SqlAlchemyFactorySettingsStore(db_uri).update(
        project, actor_user_id=OWNER, changes={"enabled": True}
    )
    factory = FactoryRuntime(
        db_uri, enabled_for=lambda _: True, access_provider=DefaultProjectAccessProvider()
    )
    factory._stores["beta"] = store
    yield factory
    factory.close()


def _body(base: int | None = None) -> SetProjectKpis:
    return SetProjectKpis.model_validate({"kpis": [DEFINITION], "base_revision": base})


def test_revisions_are_numeric_and_heads_and_roles_are_independent(
    runtime: FactoryRuntime, project: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("kpi_head", "kpi_rev"):
        monkeypatch.setitem(kinds.DOC_KINDS, name, replace(kinds.DOC_KINDS[name], burst=100))
    assert kpis.current(runtime, project) == {"revision": 0, "kpis": []}
    for revision in range(1, 13):
        body = SetProjectKpis.model_validate(
            {
                "base_revision": revision - 1,
                "kpis": [
                    {
                        **DEFINITION,
                        "name": f"  Weekly   deliveries {revision}  ",
                        "target": revision,
                    },
                    {
                        "name": "  Team   confidence ",
                        "metric": "none",
                        "why": " Build   trust. ",
                        "not_measured_reason": " Survey   pending. ",
                    },
                ],
            }
        )
        saved = kpis.save(runtime, project, body, user_id=OWNER)
        assert saved["revision"] == revision
        assert saved["created_by_user_id"] == OWNER
    expected = [
        {
            **DEFINITION,
            "name": "Weekly deliveries 12",
            "target": 12.0,
            "not_measured_reason": None,
        },
        {
            "name": "Team confidence",
            "metric": "none",
            "why": "Build trust.",
            "target": None,
            "direction": None,
            "not_measured_reason": "Survey pending.",
        },
    ]
    assert kpis.current(runtime, project)["revision"] == 12
    assert kpis.current(runtime, project)["kpis"] == expected
    with recorded_statements(engines=[runtime.beta._engine]) as statements:
        page = kpis.revisions(runtime, project, limit=5)
    reads = [statement for statement in statements if statement.startswith("SELECT")]
    assert len(reads) == 2
    assert " IN (" in reads[1] and "LIMIT" in reads[1]
    assert [row["revision"] for row in page["items"]] == [12, 11, 10, 9, 8]
    for row in page["items"]:
        assert row["kpis"] == [
            {
                **expected[0],
                "name": f"Weekly deliveries {row['revision']}",
                "target": row["revision"],
            },
            expected[1],
        ]
    page = kpis.revisions(runtime, project, before=page["next_before"], limit=100)
    assert [row["revision"] for row in page["items"]] == list(range(7, 0, -1))
    assert page["next_before"] is None
    assert kpis.revisions(runtime, project, before=1)["items"] == []
    for name in ("Builder", "Reviewer"):
        role = runtime.identities.create_identity(project, actor_user_id=OWNER, name=name)
        assert kpis.current(runtime, project, identity_id=role.id)["revision"] == 0
        for revision in (1, 2):
            assert (
                kpis.save(runtime, project, _body(revision - 1), identity_id=role.id)["revision"]
                == revision
            )
        assert [
            row["revision"]
            for row in kpis.revisions(runtime, project, identity_id=role.id)["items"]
        ] == [2, 1]
        assert kpis.current(runtime, project, identity_id=role.id)["kpis"] == [
            {**DEFINITION, "not_measured_reason": None}
        ]
    assert runtime.beta.get_doc(project, "kpi_head", "project").payload["revision"] == 12
    with pytest.raises(BetaRevisionConflictError):
        kpis.save(runtime, project, _body(1))
    assert kpis.current(runtime, project)["revision"] == 12


@pytest.mark.parametrize("seed", [0, 1], ids=["first-save-default-isolation", "existing-head"])
def test_concurrent_saves_preserve_every_revision_and_reject_stale_bases(
    runtime: FactoryRuntime, project: str, seed: int
) -> None:
    if runtime.beta._engine.dialect.name == "mysql":
        with runtime.beta._engine.connect() as connection:
            assert connection.get_isolation_level() == "REPEATABLE READ"
    if seed:
        assert kpis.save(runtime, project, _body(0))["revision"] == seed
    barrier = threading.Barrier(2, timeout=30)

    def save(base: int | None) -> int | str:
        with workspace_scope(0):
            barrier.wait()
            try:
                return kpis.save(runtime, project, _body(base))["revision"]
            except BetaRevisionConflictError:
                return "conflict"

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(save, (None, None))) == [seed + 1, seed + 2]
        results = list(pool.map(save, (seed + 2, seed + 2)))
    assert set(results) == {seed + 3, "conflict"}
    assert kpis.current(runtime, project)["revision"] == seed + 3
    assert [row["revision"] for row in kpis.revisions(runtime, project)["items"]] == list(
        range(seed + 3, 0, -1)
    )


@pytest.mark.parametrize("role", [False, True])
@pytest.mark.parametrize("base", [None, 0])
@pytest.mark.parametrize("pause_at", ["head", "revision"])
def test_concurrent_first_saves_cannot_replace_the_winning_revision(
    runtime: FactoryRuntime,
    project: str,
    db_uri: str,
    role: bool,
    base: int | None,
    pause_at: str,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> None:
    if runtime.beta._engine.dialect.name == "sqlite" and pause_at == "revision":
        pytest.skip(
            "SQLite serializes writers; both pause values run the same concurrent-start case"
        )
    identity_id = (
        runtime.identities.create_identity(project, actor_user_id=OWNER, name="Builder").id
        if role
        else None
    )
    kind = "role_kpi_rev" if role else "kpi_rev"
    paused, committed = threading.Event(), threading.Event()
    barrier = threading.Barrier(2, timeout=30)
    engine = runtime.beta._engine
    controlled = engine.dialect.name in {"postgresql", "mysql"}
    if engine.dialect.name == "mysql":
        with engine.connect() as connection:
            original_isolation = connection.get_isolation_level()
        request.addfinalizer(
            lambda: engine.update_execution_options(isolation_level=original_isolation)
        )
        # Use READ COMMITTED so the deliberate pause doesn't keep a missing-head gap lock.
        engine.update_execution_options(isolation_level="READ COMMITTED")
    first_thread: int | None = None
    original = runtime.beta._upsert

    def wait_for_commit() -> None:
        paused.set()
        assert committed.wait(30), "the competing save did not commit"

    def after_head(_conn: Any, _cursor: Any, sql: str, *_args: Any) -> None:
        if (
            controlled
            and pause_at == "head"
            and threading.get_ident() == first_thread
            and not paused.is_set()
            and "FOR UPDATE" in sql
            and "beta_factory_docs" in sql
        ):
            # The head lookup completed, but its result and the candidate are not read yet.
            wait_for_commit()

    def pause_first_revision(
        session: Any,
        workspace: int,
        project_id: str,
        spec: kinds.DocKind,
        key: bytes,
        now: int,
        payload: dict[str, Any],
        **options: Any,
    ) -> None:
        # This call follows the next-revision existence check, before any write.
        if (
            controlled
            and pause_at == "revision"
            and spec.code == kinds.DOC_KINDS[kind].code
            and payload.get("created_by_user_id") == "first@example.com"
            and not paused.is_set()
        ):
            wait_for_commit()
        original(session, workspace, project_id, spec, key, now, payload, **options)

    monkeypatch.setattr(runtime.beta, "_upsert", pause_first_revision)

    def save(label: str) -> dict[str, Any] | None:
        nonlocal first_thread
        with workspace_scope(0):
            if label == "first":
                first_thread = threading.get_ident()
            if not controlled:
                barrier.wait()
            body = SetProjectKpis.model_validate(
                {"kpis": [{**DEFINITION, "name": f"{label} deliveries"}], "base_revision": base}
            )
            try:
                return kpis.save(
                    runtime,
                    project,
                    body,
                    identity_id=identity_id,
                    user_id=f"{label}@example.com",
                )
            except BetaRevisionConflictError:
                return None

    sa.event.listen(engine, "after_cursor_execute", after_head)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            if controlled:
                first = pool.submit(save, "first")
                try:
                    assert paused.wait(30), "the first save did not reach its pause"
                    winner = save("second")
                finally:
                    committed.set()
                results = [first.result(timeout=30), winner]
                assert winner is not None and winner["created_by_user_id"] == "second@example.com"
            else:
                results = list(pool.map(save, ("first", "second")))
    finally:
        sa.event.remove(engine, "after_cursor_execute", after_head)
    assert results.count(None) == (1 if base == 0 else 0)
    saved = sorted(
        (result for result in results if result is not None), key=lambda row: row["revision"]
    )
    assert [row["revision"] for row in saved] == ([1] if base == 0 else [1, 2])
    assert kpis.current(runtime, project, identity_id=identity_id) == saved[-1]
    for row in saved:
        key = f"{identity_id}:{row['revision']}" if role else str(row["revision"])
        assert runtime.beta.get_doc(project, kind, key).payload == row
    assert kpis.revisions(runtime, project, identity_id=identity_id)["items"] == saved[::-1]
    assert {
        key: value[0]["n"]
        for key, value in _docs(db_uri, project, kinds.COUNTER_KIND_CODE).items()
    } == {
        kinds.DOC_KINDS[kind].code.to_bytes(2, "big"): len(saved),
        kinds.DOC_KINDS["kpi_head"].code.to_bytes(2, "big"): 1,
        b"total": len(saved) + 1,
    }


@pytest.mark.parametrize("role", [False, True])
def test_envelope_size_refusal_rolls_back_the_revision_head_and_counters(
    runtime: FactoryRuntime, project: str, db_uri: str, role: bool
) -> None:
    identity_id = (
        runtime.identities.create_identity(project, actor_user_id=OWNER, name="Builder").id
        if role
        else None
    )
    saved = kpis.save(runtime, project, _body(0), identity_id=identity_id, user_id=OWNER)
    codes = [kinds.DOC_KINDS[name].code for name in ("kpi_head", "kpi_rev", "role_kpi_rev")]
    codes.append(kinds.COUNTER_KIND_CODE)
    before = {code: _docs(db_uri, project, code) for code in codes}
    # Oversized attribution reaches the real envelope limit with model-valid definitions.
    attribution = random.Random(0).randbytes(20_000).hex()
    with pytest.raises(kpis.KpiSizeError, match="KPI stored payload"):
        kpis.save(runtime, project, _body(1), identity_id=identity_id, session_id=attribution)
    assert {code: _docs(db_uri, project, code) for code in codes} == before
    assert kpis.current(runtime, project, identity_id=identity_id) == saved


@pytest.mark.parametrize("kind", ["kpi_rev", "role_kpi_rev", "kpi_head"])
def test_caps_roll_back_both_revision_and_head(
    runtime: FactoryRuntime, project: str, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    monkeypatch.setitem(kinds.DOC_KINDS, kind, replace(kinds.DOC_KINDS[kind], cap=1))
    role = runtime.identities.create_identity(project, actor_user_id=OWNER, name="Builder")
    identity_id = role.id if kind == "role_kpi_rev" else None
    kpis.save(runtime, project, _body(), identity_id=identity_id)
    with pytest.raises(BetaCapError, match=kind):
        kpis.save(
            runtime, project, _body(), identity_id=role.id if kind == "kpi_head" else identity_id
        )
    assert kpis.current(runtime, project, identity_id=identity_id)["revision"] == 1
    if kind == "kpi_head":
        assert runtime.beta.list_docs(project, "role_kpi_rev").items == []
    else:
        assert len(runtime.beta.list_docs(project, kind).items) == 1


def test_total_cap_and_rate_refusals_leave_no_partial_revision(
    runtime: FactoryRuntime, project: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.factory.beta import store as beta_store

    monkeypatch.setitem(kinds.DOC_KINDS, "kpi_head", replace(kinds.DOC_KINDS["kpi_head"], burst=1))
    monkeypatch.setattr(beta_store, "PROJECT_DOC_CAP", 1)
    with pytest.raises(BetaCapError, match="all kinds"):
        kpis.save(runtime, project, _body())
    assert runtime.beta.list_docs(project, "kpi_rev").items == []
    assert kpis.current(runtime, project)["revision"] == 0
    monkeypatch.setattr(beta_store, "PROJECT_DOC_CAP", 50_000)
    # The failed transaction still consumed its rate token, so it cannot flood retries.
    with pytest.raises(BetaRateLimitError):
        kpis.save(runtime, project, _body())
    assert runtime.beta.list_docs(project, "kpi_rev").items == []


def test_bad_head_and_existing_next_revision_are_never_overwritten(
    runtime: FactoryRuntime, project: str
) -> None:
    runtime.beta.put_doc(project, "kpi_rev", "1", {"v": 1, "kpis": []})
    with pytest.raises(BetaStoreError, match="already exists"):
        kpis.save(runtime, project, _body())
    assert kpis.current(runtime, project)["revision"] == 0


@pytest.mark.parametrize(
    "changes",
    [
        {"v": 2},
        {"v": True},
        {"kpis": "not a list"},
        {"kpis": [{**DEFINITION, "metric": "unknown"}]},
        {"kpis": [DEFINITION, DEFINITION]},
        {"kpis": [{**DEFINITION, "name": str(index)} for index in range(7)]},
        {"revision": 1},
        {"revision": "2"},
        {"created_at": None},
        {"created_by_user_id": []},
    ],
)
def test_stored_revision_validation(changes: dict[str, Any]) -> None:
    payload = {
        "v": 1,
        "revision": 2,
        "kpis": [DEFINITION],
        "created_at": 123,
        "created_by_user_id": OWNER,
        "created_by_session_id": None,
    }
    assert parse_revision(payload, 2) is not None
    assert parse_revision({**payload, **changes}, 2) is None
    del payload["created_at"]
    assert parse_revision(payload, 2) is None


@pytest.mark.parametrize("role", [False, True])
@pytest.mark.parametrize(
    "damage",
    [
        "head_version",
        "unreadable_head",
        "revision_version",
        "unreadable_revision",
        "missing_revision",
        "invalid_definition",
    ],
)
def test_readers_skip_unsupported_or_unreadable_current_payloads(
    runtime: FactoryRuntime, project: str, db_uri: str, role: bool, damage: str
) -> None:
    identity_id = (
        runtime.identities.create_identity(project, actor_user_id=OWNER, name="Builder").id
        if role
        else None
    )
    older = kpis.save(runtime, project, _body(0), identity_id=identity_id)
    latest = kpis.save(runtime, project, _body(1), identity_id=identity_id)
    head = identity_id or "project"
    kind = "role_kpi_rev" if role else "kpi_rev"
    key = f"{head}:2" if role else "2"
    if damage == "head_version":
        runtime.beta.put_doc(project, "kpi_head", head, {"v": 2, "revision": 2})
    elif damage == "unreadable_head":
        with get_or_create_engine(db_uri).begin() as connection:
            connection.execute(
                sa.update(SqlBetaFactoryDoc)
                .where(
                    SqlBetaFactoryDoc.workspace_id == 0,
                    SqlBetaFactoryDoc.project_id == project,
                    SqlBetaFactoryDoc.kind == kinds.DOC_KINDS["kpi_head"].code,
                    SqlBetaFactoryDoc.doc_key == head.encode(),
                )
                .values(payload={"broken": True})
            )
    elif damage == "revision_version":
        runtime.beta.put_doc(project, kind, key, {"v": 2, "revision": 2, "kpis": []})
    elif damage == "missing_revision":
        runtime.beta.delete_doc(project, kind, key)
    elif damage == "unreadable_revision":
        with get_or_create_engine(db_uri).begin() as connection:
            connection.execute(
                sa.update(SqlBetaFactoryDoc)
                .where(
                    SqlBetaFactoryDoc.workspace_id == 0,
                    SqlBetaFactoryDoc.project_id == project,
                    SqlBetaFactoryDoc.kind == kinds.DOC_KINDS[kind].code,
                    SqlBetaFactoryDoc.doc_key == key.encode(),
                )
                .values(payload={"kpis": []})
            )
        assert runtime.beta.get_doc(project, kind, key) is None
    else:
        latest["kpis"] = [{**DEFINITION, "metric": "unknown"}]
        runtime.beta.put_doc(project, kind, key, latest)
    page = kpis.revisions(runtime, project, identity_id=identity_id, limit=1)
    assert page["items"] == []
    if damage in {"head_version", "unreadable_head"}:
        assert kpis.current(runtime, project, identity_id=identity_id) == {
            "revision": None,
            "kpis": [],
            "readable": False,
            "unreadable_reason": "unsupported_head",
        }
        assert page["next_before"] is None
        with pytest.raises(BetaStoreError, match="The KPI head cannot be read safely"):
            kpis.save(runtime, project, _body(), identity_id=identity_id)
    else:
        assert page["next_before"] == 2
        assert kpis.revisions(
            runtime, project, identity_id=identity_id, before=page["next_before"], limit=1
        ) == {"items": [older], "next_before": None}
        assert kpis.current(runtime, project, identity_id=identity_id) == {
            "revision": 2,
            "kpis": [],
            "readable": False,
        }
        for base in (None, 2):
            with pytest.raises(BetaStoreError, match=r"cannot be read.*replace_unreadable"):
                kpis.save(runtime, project, _body(base), identity_id=identity_id)
        for base in (None, 0):
            with pytest.raises(BetaStoreError):
                runtime.beta.append_kpi_revision(
                    project,
                    head,
                    {"v": 1, "kpis": []},
                    base_revision=base,
                    replace_unreadable=True,
                )
        assert runtime.beta.get_doc(project, "kpi_head", head).payload["revision"] == 2
        assert runtime.beta.get_doc(project, kind, f"{head}:3" if role else "3") is None
        replacement = kpis.save(
            runtime,
            project,
            SetProjectKpis.model_validate(
                {"kpis": [DEFINITION], "base_revision": 2, "replace_unreadable": True}
            ),
            identity_id=identity_id,
        )
        assert replacement["revision"] == 3
        assert kpis.current(runtime, project, identity_id=identity_id) == replacement
        assert kpis.revisions(runtime, project, identity_id=identity_id)["items"] == [
            replacement,
            older,
        ]


def test_rebuild_pages_stage_events_and_replays_without_writes(
    runtime: FactoryRuntime,
    project: str,
    db_uri: str,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(
        kinds.DOC_KINDS, "stage_moves", replace(kinds.DOC_KINDS["stage_moves"], burst=200)
    )
    stage = {"id": "open", "name": "Open", "is_complete": False}
    events = [
        ("comment", {"text": "Working"})
        if i % 2
        else ("updated", {"stage": {**stage, "id": f"stage-{i}"}, "previous_stage": stage})
        for i in range(65)
    ]
    ticket = runtime.tickets.create_ticket(
        project,
        title="Ship a feature",
        description="",
        stage_id="open",
        actor=EventActor(user_id=OWNER),
        payload={"stage": stage},
        events=events,
    )
    cursor, pages = None, 0
    with monkeypatch.context() as patch:
        patch.setitem(
            kinds.DOC_KINDS, "stage_moves", replace(kinds.DOC_KINDS["stage_moves"], burst=3)
        )
        with pytest.raises(BetaRateLimitError):
            kpis.rebuild_stage_moves(runtime, project, ticket.id, after=cursor)
    partial = runtime.beta.list_docs(project, "stage_moves").items
    assert len(partial) == 3
    written = len(partial)
    clock.now += 100
    while True:
        page = kpis.rebuild_stage_moves(runtime, project, ticket.id, after=cursor)
        written += page["written"]
        pages += 1
        assert kpis.rebuild_stage_moves(runtime, project, ticket.id, after=cursor)["written"] == 0
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert pages == 4 and written == 34
    cached = runtime.beta.list_docs(project, "stage_moves", limit=100).items
    assert len(cached) == written
    by_key = {row.key: row for row in cached}
    assert all(by_key[row.key] == row for row in partial)
    assert {
        key: value[0]["n"]
        for key, value in _docs(db_uri, project, kinds.COUNTER_KIND_CODE).items()
    } == {kinds.DOC_KINDS["stage_moves"].code.to_bytes(2, "big"): written, b"total": written}
    assert {row.key for row in cached} == {
        f"{ticket.id}:0",
        *(f"{ticket.id}:{i + 1}" for i in range(0, 65, 2)),
    }
    assert (
        runtime.beta.get_doc(project, "stage_moves", f"{ticket.id}:1").payload["previous_stage"]
        == stage
    )
    key = f"{ticket.id}:0"
    future = {"v": 2, "future_stage": "preserve this entry"}
    runtime.beta.put_doc(project, "stage_moves", key, future)
    with recorded_statements(engines=[runtime.beta._engine]) as statements:
        assert kpis.rebuild_stage_moves(runtime, project, ticket.id)["written"] == 0
    assert not any(
        sql.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")) for sql in statements
    )
    assert runtime.beta.get_doc(project, "stage_moves", key).payload == future

    # Supported but outdated entries can still be rebuilt, without adding a key.
    runtime.beta.put_doc(project, "stage_moves", key, {"v": 1, "stage": {}})
    assert kpis.rebuild_stage_moves(runtime, project, ticket.id)["written"] == 1
    assert runtime.beta.get_doc(project, "stage_moves", key).payload == cached[0].payload


@pytest.mark.parametrize("existing", [False, True])
def test_rebuild_preserves_an_unsupported_entry_written_after_its_read(
    runtime: FactoryRuntime,
    project: str,
    db_uri: str,
    existing: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stage = {"id": "open", "name": "Open", "is_complete": False}
    ticket = runtime.tickets.create_ticket(
        project,
        title="Ship a feature",
        description="",
        stage_id="open",
        actor=EventActor(user_id=OWNER),
        payload={"stage": stage},
    )
    key = f"{ticket.id}:0"
    if existing:
        runtime.beta.put_doc(project, "stage_moves", key, {"v": 1, "stage": {}})
    future = {"v": 2, "future_stage": "preserve this entry"}
    original = runtime.beta.get_doc
    intervened = False
    other = SqlAlchemyBetaFactoryStore(db_uri, gate=lambda _: True)
    try:

        def read_then_replace(project_id: str, kind: str, doc_key: str) -> Any:
            nonlocal intervened
            doc = original(project_id, kind, doc_key)
            if kind == "stage_moves" and doc_key == key and not intervened:
                intervened = True
                assert other.put_doc(project, kind, key, future)
            return doc

        monkeypatch.setattr(runtime.beta, "get_doc", read_then_replace)
        assert kpis.rebuild_stage_moves(runtime, project, ticket.id)["written"] == 0
        assert intervened
        assert original(project, "stage_moves", key).payload == future
        assert {
            counter: value[0]["n"]
            for counter, value in _docs(db_uri, project, kinds.COUNTER_KIND_CODE).items()
        } == {kinds.DOC_KINDS["stage_moves"].code.to_bytes(2, "big"): 1, b"total": 1}
    finally:
        other.close()


def test_closed_gate_runs_no_beta_statements_or_rebuild_event_reads(
    runtime: FactoryRuntime, project: str, closed: set[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    closed.add(project)
    with recorded_statements(engines=[runtime.beta._engine]) as statements:
        assert runtime.beta.append_kpi_revision(project, "project", {"v": 1}) is None
        assert runtime.beta.get_doc(project, "kpi_head", "project") is None
    assert statements == []
    runtime._enabled_for = lambda _: False
    monkeypatch.setattr(
        runtime.tickets, "list_events", lambda *args, **kwargs: pytest.fail("read gated events")
    )
    assert kpis.rebuild_stage_moves(runtime, project, uuid.uuid4().hex)["written"] == 0


@pytest.mark.parametrize(
    "change",
    [
        {"kpis": [DEFINITION] * 7},
        {"kpis": [DEFINITION, DEFINITION]},
        pytest.param(
            {"kpis": [DEFINITION, {**DEFINITION, "name": "  WEEKLY \t deliveries "}]},
            id="normalized-name-collision",
        ),
        pytest.param(
            {"kpis": [{**DEFINITION, "not_measured_reason": "Waiting for data"}]},
            id="measured-with-unmeasured-reason",
        ),
        pytest.param(
            {
                "kpis": [
                    {
                        **DEFINITION,
                        "metric": "none",
                        "not_measured_reason": "Waiting for data",
                        "direction": None,
                    }
                ]
            },
            id="unmeasured-target-without-direction",
        ),
        {"kpis": [{**DEFINITION, "name": " "}]},
        {"kpis": [{**DEFINITION, "target": -1}]},
        {"kpis": [{**DEFINITION, "target": float("inf")}]},
        {"kpis": [{**DEFINITION, "direction": None}]},
        {"kpis": [{**DEFINITION, "metric": "unknown"}]},
        {"kpis": [{**DEFINITION, "metric": "none"}]},
        {"kpis": [], "base_revision": -1},
        {"kpis": [], "replace_unreadable": True},
    ],
)
def test_invalid_definitions_are_refused(change: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        SetProjectKpis.model_validate(change)
