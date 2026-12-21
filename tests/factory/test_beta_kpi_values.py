"""Spend snapshot refresh gates and interrupted cleanup preserve stored state."""

from __future__ import annotations

import sys
import uuid
from collections.abc import Callable, Iterator
from typing import Any

import pytest
import sqlalchemy as sa

from omnigent.db.beta_factory_models import SqlBetaFactoryDoc
from omnigent.db.db_models import current_workspace_id, workspace_scope
from omnigent.factory.beta.cost import total_key
from omnigent.factory.beta.store import BetaStoreError, SqlAlchemyBetaFactoryStore, day_of
from omnigent.factory.identity_store import LEAD_IDENTITY_UUID
from omnigent.factory.runtime import FactoryRuntime
from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY
from tests._helpers.statements import recorded_statements
from tests.factory._beta_helpers import FakeClock, opt_in_runtime, recorded_build_budget

NOW = 1_800_000_000


TODAY = day_of(NOW)


@pytest.fixture
def runtime(
    db_uri: str, project: str, store: SqlAlchemyBetaFactoryStore
) -> Iterator[FactoryRuntime]:
    with opt_in_runtime(db_uri, project, store) as factory:
        yield factory


def build_attribution(
    runtime: FactoryRuntime,
    project: str,
    *,
    days: int,
    now: float | None,
    before_step: Callable[[], None] | None = None,
    max_steps: int = 200,
) -> dict[str, Any]:
    """Drive the explicit refresh steps before a scenario reads its snapshot."""
    from omnigent.factory.beta.attribution_snapshot import refresh_snapshot

    for _ in range(max_steps):
        if before_step is not None:
            before_step()
        result = refresh_snapshot(runtime, project, days=days, now=now)
        if result["complete"]:
            return result
    pytest.fail("Attribution refresh did not finish")


@pytest.mark.parametrize("workspace", [0, 7])
@pytest.mark.parametrize(
    "closing",
    [
        "before-refresh",
        "first-checkpoint",
        "reset-checkpoint",
        "step-checkpoint",
        "release",
        "original-and-final-error",
        "final-error",
    ],
)
def test_snapshot_refresh_stops_lease_queries_when_factory_closes(
    runtime: FactoryRuntime,
    project: str,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    clock: FakeClock,
    workspace: int,
    closing: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from omnigent.factory.beta import attribution_snapshot as snapshots
    from omnigent.stores.project_store.access import DefaultProjectAccessProvider
    from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore

    # Keep the real settings cache and beta gate; pause only at its check boundary.
    factory = FactoryRuntime(
        db_uri, enabled_for=lambda _: True, access_provider=DefaultProjectAccessProvider()
    )
    try:
        with workspace_scope(workspace):
            if workspace:
                SqlAlchemyProjectStore(db_uri).create(project, "Snapshot board", None)
                factory.settings.update(project, actor_user_id=None, changes={"enabled": True})
            monkeypatch.setattr(factory.beta, "_clock", clock)
            real_gate = factory.beta_open
            assert real_gate(project)
            closed_at: list[int] = []
            error_started = False

            def close_factory() -> None:
                factory.settings.update(project, actor_user_id=None, changes={"enabled": False})
                assert factory.project(project) is not None
                assert not real_gate(project)
                closed_at.append(len(statements))

            def pause_at_gate(scope: str) -> bool:
                nonlocal error_started
                caller = sys._getframe(1)
                checkpoint = caller.f_code.co_name == "save_checkpoint"
                phase = caller.f_locals["state"].phase if checkpoint else None
                release = caller.f_code.co_name == "refresh_snapshot" and (
                    caller.f_locals.get("completed") is True or error_started
                )
                if closing == "original-and-final-error":
                    if checkpoint and not error_started:
                        error_started = True
                        raise RuntimeError("Original refresh failure")
                    if release:
                        raise ValueError("Final gate failure")
                elif closing == "final-error" and release:
                    raise ValueError("Final gate failure")
                elif not closed_at and (
                    (closing == "first-checkpoint" and phase == "reset")
                    or (closing == "reset-checkpoint" and phase == "events")
                    or (closing == "step-checkpoint" and phase == "links")
                    or (closing == "release" and release)
                ):
                    close_factory()
                return real_gate(scope)

            monkeypatch.setattr(factory, "beta_open", pause_at_gate)
            with recorded_statements(engines=[factory.beta._engine]) as statements:
                if closing == "before-refresh":
                    close_factory()
                if closing == "release":
                    assert build_attribution(factory, project, days=1, now=NOW)["complete"]
                else:
                    error, message = (
                        (RuntimeError, "Original refresh failure")
                        if closing == "original-and-final-error"
                        else (ValueError, "Final gate failure")
                        if closing == "final-error"
                        else (BetaStoreError, "Factory is off")
                    )
                    with pytest.raises(error, match=message):
                        # A caller's handled error must not hide a gate-only failure.
                        try:
                            raise LookupError("Already handled by the caller")
                        except LookupError:
                            build_attribution(factory, project, days=1, now=NOW)
            if closing == "original-and-final-error":
                assert "Final gate failure" in caplog.text
            if "error" not in closing:
                assert len(closed_at) == 1
                assert not any("beta_factory_" in sql for sql in statements[closed_at[0] :])
                factory.settings.update(project, actor_user_id=None, changes={"enabled": True})
                assert factory.project(project) is not None and real_gate(project)
            monkeypatch.setattr(factory, "beta_open", real_gate)
            clock.now += snapshots.LEASE_SECONDS + 1
            assert build_attribution(factory, project, days=1, now=NOW)["total_micros"] == 0
    finally:
        factory.close()


@pytest.mark.parametrize(
    "head_loss",
    [
        "missing",
        "damaged",
        "empty-manifest",
        "cleanup-manifest",
        "other-cleanup-manifest",
        "self-cleanup-manifest",
    ],
)
def test_snapshot_reset_preserves_other_windows_and_replays(
    runtime: FactoryRuntime,
    project: str,
    monkeypatch: pytest.MonkeyPatch,
    clock: FakeClock,
    head_loss: str,
) -> None:
    """Interrupted orphan cleanup preserves every readable window."""
    from omnigent.factory.beta import attribution_snapshot as snapshots

    root = runtime.conversation_store.create_conversation(
        project_id=project, labels={PROJECT_IDENTITY_LABEL_KEY: LEAD_IDENTITY_UUID}
    )
    runtime.beta.add_to_totals(project, "cost_day", {total_key(TODAY, root.id): 9}, field="micros")
    build_attribution(runtime, project, days=7, now=NOW)
    if head_loss not in {"other-cleanup-manifest", "self-cleanup-manifest"}:
        build_attribution(runtime, project, days=1, now=NOW)
    other = runtime.beta.get_doc(project, snapshots.HEAD_KIND, "7")
    assert other is not None
    building = uuid.uuid4().hex
    runtime.beta.put_doc(
        project, snapshots.ROWS_KIND, building + ":r:orchestrator", {"v": 1, "micros": 4}
    )
    runtime.beta.put_doc(
        project,
        snapshots.HEAD_KIND,
        "7",
        {
            **other.payload,
            "building": True,
            "building_generation": building,
            **({"pending_cleanup": ["damaged"]} if head_loss == "other-cleanup-manifest" else {}),
            **(
                {"pending_cleanup": [other.payload["generation"]]}
                if head_loss == "self-cleanup-manifest"
                else {}
            ),
        },
    )
    preserved = {
        dimension: snapshots.read_snapshot(runtime, project, dimension=dimension, days=7)
        for dimension in ("role", "ticket")
    }
    lost = runtime.beta.get_doc(project, snapshots.HEAD_KIND, "1")
    served_target = {
        dimension: snapshots.read_snapshot(runtime, project, dimension=dimension, days=1)
        for dimension in (("role", "ticket") if lost is not None else ())
    }
    if head_loss in {"cleanup-manifest", "other-cleanup-manifest", "self-cleanup-manifest"}:
        source = lost if lost is not None else other
        orphan = uuid.uuid4().hex
        for row in runtime.beta.list_docs(
            project, snapshots.ROWS_KIND, prefix=source.payload["generation"] + ":"
        ).items:
            runtime.beta.put_doc(
                project,
                snapshots.ROWS_KIND,
                orphan + row.key[len(source.payload["generation"]) :],
                row.payload,
            )
    else:
        assert lost is not None
        orphan = lost.payload["generation"]
    for _ in range(127):
        runtime.beta.put_doc(
            project,
            snapshots.ROWS_KIND,
            f"{orphan}:t:{uuid.uuid4().hex}",
            {"v": 1, "micros": 1, "applied": {"apply": "source"}},
        )
    # Recovery must also delete a row whose physical key cannot be decoded.
    with runtime.beta._engine.begin() as connection:
        connection.execute(
            sa.update(SqlBetaFactoryDoc)
            .where(
                SqlBetaFactoryDoc.project_id == project,
                SqlBetaFactoryDoc.kind == 117,
                SqlBetaFactoryDoc.doc_key == f"{orphan}:r:orchestrator".encode(),
            )
            .values(doc_key=f"{orphan}:".encode() + b"\xff")
        )
    if head_loss == "missing":
        runtime.beta.delete_doc(project, snapshots.HEAD_KIND, "1")
    elif head_loss == "cleanup-manifest":
        assert lost is not None
        runtime.beta.put_doc(
            project, snapshots.HEAD_KIND, "1", {**lost.payload, "pending_cleanup": ["damaged"]}
        )
    elif head_loss == "empty-manifest":
        # A lease checkpoint can survive damage to its building manifest.
        state = snapshots.BuildState(
            generation=orphan,
            days=1,
            first_day=TODAY,
            last_day=TODAY,
            phase="cost",
            started_at=NOW,
        )
        lease_name = f"spend:{current_workspace_id()}:{project}"
        assert (
            runtime.beta.acquire_lease(lease_name, "stopped-holder", 60, state=state.model_dump())
            is not None
        )
        runtime.beta.release_lease(lease_name, "stopped-holder")
        runtime.beta.put_doc(project, snapshots.HEAD_KIND, "1", {"v": 1, "building": False})
    elif head_loss == "damaged":
        with runtime.beta._engine.begin() as connection:
            connection.execute(
                sa.update(SqlBetaFactoryDoc)
                .where(
                    SqlBetaFactoryDoc.project_id == project,
                    SqlBetaFactoryDoc.kind == 118,
                    SqlBetaFactoryDoc.doc_key == b"1",
                )
                .values(payload=sa.type_coerce(b"damaged head", sa.LargeBinary))
            )
    list_docs = runtime.beta.list_docs
    delete = runtime.beta.delete_doc_by_raw_key
    run = snapshots.BuildStep.run
    deleted = []
    stopped = False
    source_steps = []

    def interrupted_delete(*args: Any, **kwargs: Any) -> bool:
        nonlocal stopped
        assert kwargs.get("lease") is not None
        result = delete(*args, **kwargs)
        if args[1] == snapshots.ROWS_KIND and args[2].startswith(orphan.encode() + b":"):
            deleted.append(args[2])
            if len(deleted) == 3 and not stopped:
                stopped = True
                raise RuntimeError("Stopped during orphan reset")
        return result

    def source_step(step: Any) -> Any:
        assert list_docs(project, snapshots.ROWS_KIND, prefix=orphan + ":", limit=1).raw_keys == ()
        source_steps.append(step.state.phase)
        return run(step)

    monkeypatch.setattr(runtime.beta, "delete_doc_by_raw_key", interrupted_delete)
    monkeypatch.setattr(snapshots.BuildStep, "run", source_step)
    for _ in range(100):
        delete_start = len(deleted)
        with recorded_build_budget(
            engines=[
                runtime.beta._engine,
                runtime.tickets._engine,
                runtime.conversation_store._engine,
            ]
        ) as budget:
            try:
                result = snapshots.refresh_snapshot(runtime, project, days=1, now=NOW)
            except RuntimeError as exc:
                assert str(exc) == "Stopped during orphan reset"
                result = {"complete": False}
        assert budget["reads"] <= snapshots.STEP_READ_MAX, budget
        assert len(deleted) - delete_start <= snapshots.CLEANUP_MAX
        for dimension, previous in preserved.items():
            current = snapshots.read_snapshot(runtime, project, dimension=dimension, days=7)
            assert current == previous
        if head_loss == "cleanup-manifest" and not result["complete"]:
            for dimension, previous in served_target.items():
                current = snapshots.read_snapshot(runtime, project, dimension=dimension, days=1)
                assert current["generation"] == previous["generation"]
                assert current["items"] == previous["items"]
                assert current["total_micros"] == previous["total_micros"]
        clock.now += 5
        if result["complete"]:
            break
    else:
        pytest.fail("Recovery did not finish")
    assert stopped and len(deleted) == 129
    assert source_steps
    assert snapshots.read_snapshot(runtime, project, dimension="role", days=1)["total_micros"] == 9
    assert list_docs(project, snapshots.ROWS_KIND, prefix=orphan + ":").raw_keys == ()
    assert len(list_docs(project, snapshots.ROWS_KIND, prefix=building + ":").raw_keys) == (
        0 if head_loss == "other-cleanup-manifest" else 1
    )
    if head_loss == "self-cleanup-manifest":
        repaired = runtime.beta.get_doc(project, snapshots.HEAD_KIND, "7")
        assert repaired is not None and repaired.payload["pending_cleanup"] == []
    if head_loss != "other-cleanup-manifest":
        with monkeypatch.context() as patch:
            patch.setattr(
                snapshots,
                "reset_step",
                lambda *_args, **_kwargs: pytest.fail(
                    "A valid finished head must keep normal cleanup"
                ),
            )
            snapshots.refresh_snapshot(runtime, project, days=7, now=NOW)


@pytest.mark.parametrize("state", ["present", "zero", "absent", "partial", "damaged", "replaced"])
def test_ticket_snapshot_uses_exact_group_and_rechecks_head(
    runtime: FactoryRuntime, project: str, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    from omnigent.factory.beta import attribution_snapshot as snapshots

    build_attribution(runtime, project, days=1, now=NOW)
    head = runtime.beta.get_doc(project, snapshots.HEAD_KIND, "1")
    assert head is not None
    ticket = uuid.uuid4().hex
    key = head.payload["generation"] + ":t:" + ticket
    if state in {"present", "zero", "damaged"}:
        runtime.beta.put_doc(
            project,
            snapshots.ROWS_KIND,
            key,
            {
                "v": 1,
                "micros": "unreadable"
                if state == "damaged"
                else 1234567
                if state == "present"
                else 0,
            },
        )
    if state == "partial":
        runtime.beta.put_doc(project, snapshots.HEAD_KIND, "1", {**head.payload, "partial": True})
    get = runtime.beta.get_doc
    reads = []

    def exact(scope: str, kind: str, group: str, **kwargs: Any) -> Any:
        reads.append((scope, kind, group))
        if state == "replaced" and kind == snapshots.ROWS_KIND:
            runtime.beta.put_doc(
                project, snapshots.HEAD_KIND, "1", {**head.payload, "generation": uuid.uuid4().hex}
            )
        return get(scope, kind, group, **kwargs)

    def no_scan(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("Ticket read must not list groups or rebuild sources")

    monkeypatch.setattr(runtime.beta, "get_doc", exact)
    monkeypatch.setattr(runtime.beta, "list_docs", no_scan)
    monkeypatch.setattr(snapshots, "refresh_snapshot", no_scan)
    if state == "replaced":
        with pytest.raises(snapshots.SnapshotUnavailable, match="changed"):
            snapshots.read_ticket_snapshot(runtime, project, ticket, days=1)
    else:
        result = snapshots.read_ticket_snapshot(runtime, project, ticket, days=1)
        assert result["ticket_id"] == ticket
        assert result["micros"] == (
            1234567 if state == "present" else None if state in {"partial", "damaged"} else 0
        )
        assert result["first_day"] == head.payload["first_day"]
        assert result["as_of"] == head.payload["as_of"]
        assert result["partial"] == (state in {"partial", "damaged"})
    assert reads == [
        (project, snapshots.HEAD_KIND, "1"),
        (project, snapshots.ROWS_KIND, key),
        (project, snapshots.HEAD_KIND, "1"),
    ]
