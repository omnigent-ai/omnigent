"""Binding/claim lifecycle, watcher retirement, refusals and lock ordering use the real store."""

from __future__ import annotations

import uuid
from functools import partial
from typing import Any

import pytest
import sqlalchemy as sa

from omnigent.db import envelope
from omnigent.db.beta_factory_models import SqlBetaFactoryDoc
from omnigent.db.db_models import current_workspace_id
from omnigent.db.utils import get_or_create_engine
from omnigent.errors import OmnigentError
from omnigent.factory.beta import kinds
from omnigent.factory.beta import store as beta_store
from omnigent.factory.beta.kinds import COUNTER_KIND_CODE
from omnigent.factory.beta.slack_manager import (
    manager_configuration,
    stop_deleted_project_managers,
)
from omnigent.factory.beta.store import (
    WORKSPACE_SCOPE,
    Claimed,
    SqlAlchemyBetaFactoryStore,
    day_of,
)
from omnigent.factory.beta.workers import run_sweep
from omnigent.factory.managed_tasks import SLACK, WatcherTarget
from omnigent.factory.runtime import BETA_RETENTION_INTERVAL_SECONDS, FactoryRuntime
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.project_store.access import DefaultProjectAccessProvider
from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore
from tests.db.test_envelope import _XorCipher
from tests.factory._beta_helpers import FakeClock

pytestmark = pytest.mark.usefixtures("_beta_registry")

BINDING, CLAIM = "slack_binding", "slack_channel"
CLAIM_TTL_DAYS = 30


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


def test_a_binding_and_its_claim_are_written_moved_and_deleted_together(
    db_uri: str, store: SqlAlchemyBetaFactoryStore, project: str, clock: FakeClock
) -> None:
    """Moving or deleting a real binding keeps its claim and document counters consistent."""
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


def test_watcher_metadata_writes_take_the_claim_their_kind_holds(
    store: SqlAlchemyBetaFactoryStore, project: str
) -> None:
    """A kind that holds no claim takes metadata writes as a plain compare; a binding can't."""
    assert beta_store.held_claim(BINDING) == CLAIM and beta_store.held_claim("note") is None
    store.put_doc(project, "note", "n1", {"v": 1, "manager_operation": None})
    write = partial(store.update_claim_metadata, project, "note", "n1", claim_kind=None)
    assert not write({"manager_task_id": "t1"}, expected_metadata={"manager_operation": "x"})
    assert write({"manager_task_id": "t1"}, expected_metadata={"manager_operation": None})
    released = store.cleanup_claim_metadata(
        project,
        "note",
        "n1",
        {"manager_task_id": None},
        claim_kind=None,
        expected_metadata={"manager_task_id": "t1"},
    )
    assert released and store.get_doc(project, "note", "n1").payload["manager_task_id"] is None
    binding = uuid.uuid4().hex
    _link(store, project, binding, "C0PLAIN")
    with pytest.raises(beta_store.BetaStoreError):
        store.update_claim_metadata(project, BINDING, binding, {"x": 1}, claim_kind=None)


def test_a_moved_binding_locks_both_claims_before_any_counter(
    store: SqlAlchemyBetaFactoryStore, project: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A binding move locks both claim keys before changing shared counters."""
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


@pytest.mark.parametrize("legacy", [{}, {"cursor": [1]}], ids=["fresh", "legacy-cursor"])
def test_hooked_pods_walk_claims_once_per_cycle(
    store: SqlAlchemyBetaFactoryStore, clock: FakeClock, legacy: dict[str, Any]
) -> None:
    from unittest.mock import patch

    if legacy:
        store.acquire_lease("sweep", "legacy", 120, state=legacy)
        store.release_lease("sweep", "legacy")

    def tick(holder: str) -> None:
        run_sweep(store, holder=holder, filter_projects=lambda _: set())

    with patch.object(store, "next_claim_workspace", wraps=store.next_claim_workspace) as walk:
        tick("first")
        clock.now += BETA_RETENTION_INTERVAL_SECONDS - 1
        tick("second")
        tick("first")
        assert walk.call_count == 1
        clock.now += 1
        tick("second")
        assert walk.call_count == 2


@pytest.mark.parametrize("failure", ["refusal", "cipher", "storage"])
def test_cleanup_refusal_skips_one_project_and_still_walks_claims(
    db_uri: str,
    store: SqlAlchemyBetaFactoryStore,
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failure: str,
) -> None:
    # Real boundary failures must spare healthy projects and leave refused cleanup retryable.
    runtime = FactoryRuntime(
        db_uri, enabled_for=lambda _owner: True, access_provider=DefaultProjectAccessProvider()
    )
    request.addfinalizer(runtime.close)
    tasks = SqlAlchemyScheduledTaskStore(db_uri)
    runtime.slack_manager_tasks = lambda: tasks
    runtime.slack_manager_permissions = SqlAlchemyPermissionStore(db_uri)
    prepare = partial(stop_deleted_project_managers, runtime)
    cipher = _XorCipher()
    # Both projects are deleted. Their bindings and claims outlive them.
    refused, healthy = "1" * 32, "2" * 32
    managers: dict[str, str] = {}
    for project_id, channel in ((refused, "C0REFUSED"), (healthy, "C0HEALTHY")):
        binding, manager = uuid.uuid4().hex, uuid.uuid4().hex
        managers[project_id] = manager
        tasks.create(
            manager,
            "Slack manager",
            **manager_configuration(project_id, binding, channel),
            user_id="owner@example.com",
            agent_id=uuid.uuid4().hex,
            timezone="UTC",
        )
        payload = {
            "v": 1,
            "channel_id": channel,
            "linked_by": "owner@example.com",
            "manager_task_id": manager,
            "created_manager_task_id": manager,
        }
        store.put_with_claim(
            project_id, "slack_binding", binding, payload, claim_kind="slack_channel"
        )
        if failure == "cipher" and project_id == refused:
            with monkeypatch.context() as encryption:
                encryption.setitem(envelope._ciphers, envelope.FACTORY_ENVELOPE_DOMAIN, cipher)
                with store._engine.begin() as connection:
                    connection.execute(
                        sa.update(SqlBetaFactoryDoc)
                        .where(
                            SqlBetaFactoryDoc.project_id == project_id,
                            SqlBetaFactoryDoc.kind == _code("slack_binding"),
                        )
                        .values(payload=payload)
                    )
    for index in range(3):
        store.put_doc(healthy, "note", f"k{index}", {"v": 1})
    # Several delete batches must finish despite the other project's refusal.
    monkeypatch.setattr(beta_store, "DELETE_BATCH", 1)
    lease = f"slack-manager-cleanup:{current_workspace_id()}:{refused}"
    if failure == "refusal":
        assert runtime.beta.acquire_lease(lease, "private cleanup details", 3600) == {}

    def unavailable_storage(cursor: Any, statement: str, parameters: Any, context: Any) -> None:
        if (
            statement.lstrip().startswith("SELECT")
            and "beta_factory_docs.payload" in statement
            and any(
                value == refused for row in context.compiled_parameters for value in row.values()
            )
        ):
            cursor.execute('SELECT * FROM "private cleanup details"')

    if failure == "storage":
        sa.event.listen(runtime.beta._engine, "do_execute", unavailable_storage)
    try:
        run_sweep(store, holder="cleanup-test", before_delete=prepare, sleep=lambda _seconds: None)
    finally:
        if failure == "storage":
            sa.event.remove(runtime.beta._engine, "do_execute", unavailable_storage)
    if failure == "cipher":
        monkeypatch.setitem(envelope._ciphers, envelope.FACTORY_ENVELOPE_DOMAIN, cipher)
    assert store.list_docs(refused, "slack_binding").items
    assert store.list_docs(healthy, "slack_binding").items == []
    assert store.list_docs(healthy, "note").items == []
    assert tasks.get(managers[refused]).state == "active"
    assert tasks.get(managers[healthy]) is None
    # Claim cleanup must run even though a refused binding remains.
    for channel in ("C0REFUSED", "C0HEALTHY"):
        assert store.get_doc(WORKSPACE_SCOPE, "slack_channel", channel) is None
    assert refused in caplog.text and "Skipping beta cleanup" in caplog.text
    assert "private cleanup details" not in caplog.text
    # A completed pass resets its cursor, so the refused project is retried next time.
    assert store.acquire_lease("sweep", "cleanup-test", 1) == {}
    if failure == "refusal":
        runtime.beta.release_lease(lease, "private cleanup details")
    run_sweep(store, holder="cleanup-test", before_delete=prepare, sleep=lambda _seconds: None)
    assert store.list_docs(refused, "slack_binding").items == []
    assert tasks.get(managers[refused]) is None


@pytest.mark.parametrize("transition", ["desired-state", "lease", "reservation", "retirement"])
def test_watcher_binding_transitions_compare_the_previous_value(
    store: SqlAlchemyBetaFactoryStore, project: str, clock: FakeClock, transition: str
) -> None:
    """Stale writes must not undo Pause, reuse a reservation or lose cleanup authority."""
    binding, original, replacement = (uuid.uuid4().hex for _ in range(3))
    marker = {"token": "first", "started_at": int(clock.now)}
    pending = {"v": 1, "task_id": original}
    before, after = {
        "desired-state": ({"desired_state": "active"}, {"desired_state": "paused"}),
        "lease": (
            {"manager_operation": marker},
            {"manager_operation": {"token": "second", "started_at": int(clock.now) + 601}},
        ),
        "reservation": (
            {"manager_task_id": original, "manager_creation_pending": True},
            {"manager_task_id": replacement, "manager_creation_pending": False},
        ),
        "retirement": (
            {"manager_pending_retirement": pending},
            {"manager_pending_retirement": None},
        ),
    }[transition]
    payload = {"v": 1, "channel_id": "C0STATE", **before}
    store.put_with_claim(project, BINDING, binding, payload, claim_kind=CLAIM)
    assert store.cleanup_claim_metadata(
        project, BINDING, binding, after, claim_kind=CLAIM, expected_metadata=before
    )
    winner = store.get_doc(project, BINDING, binding).payload
    assert not store.cleanup_claim_metadata(
        project, BINDING, binding, before, claim_kind=CLAIM, expected_metadata=before
    )
    assert store.get_doc(project, BINDING, binding).payload == winner
    from omnigent.factory.beta.store import BetaRevisionConflictError

    with pytest.raises(BetaRevisionConflictError):
        store.delete_with_claim(
            project, BINDING, binding, claim_kind=CLAIM, expected_metadata=before
        )
    assert store.get_doc(project, BINDING, binding).payload == winner
    assert _claims(store)["C0STATE"]["holder_key"] == binding


@pytest.mark.parametrize("kind", ["generated", "retargeted"])
def test_displaced_watcher_cleanup_deletes_only_its_generated_watcher(
    store: SqlAlchemyBetaFactoryStore, project: str, clock: FakeClock, db_uri: str, kind: str
) -> None:
    """Retirement deletes the link's displaced watcher, never one that targets other work."""
    from omnigent.factory.beta.slack_manager import (
        cleanup_pending_manager,
        pending_manager_retirement,
    )

    binding, original, replacement = (uuid.uuid4().hex for _ in range(3))
    tasks = SqlAlchemyScheduledTaskStore(db_uri)
    task = tasks.create(
        original,
        "Watcher",
        **manager_configuration(project, binding, "C0STATE"),
        user_id=None,
        agent_id=uuid.uuid4().hex,
        timezone="UTC",
    )
    pending = pending_manager_retirement(original)
    payload = {
        "v": 1,
        "channel_id": "C0STATE",
        "manager_task_id": replacement,
        "created_manager_task_id": replacement,
        "manager_pending_retirement": pending,
        "manager_operation": {"token": "repair", "started_at": int(clock.now)},
    }
    store.put_with_claim(project, BINDING, binding, payload, claim_kind=CLAIM)
    runtime = FactoryRuntime(
        db_uri, enabled_for=lambda _: True, access_provider=DefaultProjectAccessProvider()
    )
    runtime._stores["beta"] = store
    runtime.slack_manager_tasks = lambda: tasks
    if kind == "retargeted":
        task = tasks.update(original, prompt="Owner's unrelated work")
    cleanup_pending_manager(
        runtime, WatcherTarget(project, binding, BINDING), payload, owner=None, actor=None
    )
    assert tasks.get(original) == (task if kind == "retargeted" else None)
    assert store.get_doc(project, BINDING, binding).payload["manager_pending_retirement"] is None
    runtime._stores.pop("beta")
    runtime.close()


# Guards the sweep's switches on the shared retire step, which a reviewer can misread among
# its flags: bounded passes, the sandbox stops and the audit actor.
@pytest.mark.parametrize("displaced, pages", [(False, 0), (False, 3), (True, 3)])
def test_a_deleted_projects_sweep_retires_its_watcher_over_resumable_passes(
    store: SqlAlchemyBetaFactoryStore, project: str, db_uri: str, displaced: bool, pages: int
) -> None:
    """A pass purges one history page; only a live current watcher's sandbox stops, once."""
    from omnigent.factory.beta.slack_manager import pending_manager_retirement

    owner, binding, watcher = "owner@example.com", uuid.uuid4().hex, uuid.uuid4().hex
    tasks = SqlAlchemyScheduledTaskStore(db_uri)
    tasks.create(
        watcher,
        "Watcher",
        **manager_configuration(project, binding, "C0SWEEP"),
        user_id=owner,
        agent_id=uuid.uuid4().hex,
        timezone="UTC",
        execution_target="managed_sandbox",
    )
    for index in range(pages * tasks._deleted_task_purge_batch_size):
        tasks.create_run(uuid.uuid4().hex, watcher, "succeeded", index)
    current = None if displaced else watcher
    payload: dict[str, Any] = {
        "v": 1,
        "channel_id": "C0SWEEP",
        "linked_by": owner,
        "manager_task_id": current,
        "created_manager_task_id": current,
    }
    if displaced:
        payload["manager_pending_retirement"] = pending_manager_retirement(watcher)
    store.put_with_claim(project, BINDING, binding, payload, claim_kind=CLAIM)
    runtime = FactoryRuntime(
        db_uri, enabled_for=lambda _: True, access_provider=DefaultProjectAccessProvider()
    )
    runtime._stores["beta"] = store
    runtime.slack_manager_tasks = lambda: tasks
    stopped: list[str] = []
    runtime.slack_manager_teardown = lambda task: stopped.append(task.id)
    pending = 0
    try:
        # A pass that leaves history behind raises, and the next one resumes it.
        while pending < 6:
            try:
                stop_deleted_project_managers(runtime, project)
                break
            except OmnigentError as error:
                assert "cleanup is pending" in error.message
                pending += 1
    finally:
        runtime._stores.pop("beta")
        runtime.close()
    assert 2 <= pending < 6 if pages else pending == 0
    assert tasks.get(watcher) is None
    # Later passes find the watcher deleted and leave its sandbox alone.
    assert stopped == ([] if displaced else [watcher])
    today = day_of(store.now())
    events = store.read_events(project, "slack_audit", first_day=today, last_day=today).items
    # The sweep's own stop names no actor; the displaced cleanup names the owner.
    assert [(event.payload["action"], event.payload.get("actor")) for event in events] == [
        ("manager_removed", owner if displaced else None)
    ]


@pytest.mark.parametrize(
    "created_by_link,cleanup_fails", [(False, False), (True, False), (True, True)]
)
@pytest.mark.usefixtures("frozen_recurrence_clock")
def test_slack_unlink_stops_only_the_owners_manager(
    db_uri: str,
    created_by_link: bool,
    cleanup_fails: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from sqlalchemy import event

    from omnigent.factory.beta.slack_manager import stop_manager
    from omnigent.server.auth import LEVEL_READ
    from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

    # Factory must never delete a task it did not create, even when grant cleanup fails.
    store = SqlAlchemyScheduledTaskStore(db_uri)
    project_id = uuid.uuid4().hex
    permissions = SqlAlchemyPermissionStore(db_uri)
    for user in ("owner@example.com", "viewer@example.com"):
        permissions.ensure_user(user)
    task_id = uuid.uuid4().hex
    store.create(
        task_id,
        "Slack manager",
        "Watch Slack",
        "FREQ=HOURLY",
        "owner@example.com",
        uuid.uuid4().hex,
        "UTC",
        session_mode="continue",
    )
    permissions.grant_for_scheduled_task("viewer@example.com", task_id, LEVEL_READ)
    binding = {
        "manager_task_id": task_id,
        "created_manager_task_id": task_id if created_by_link else None,
    }
    with pytest.raises(OmnigentError):
        stop_manager(store, project_id, binding, actor="other@example.com", provider=SLACK)
    assert store.get(task_id).state == "active"

    # A database outage during grant deletion must not undo an owner's manager retirement.
    def refuse_cleanup(cursor: Any, statement: str, parameters: Any, context: Any) -> None:
        if statement.lstrip().startswith("DELETE") and "scheduled_task_shares" in statement:
            cursor.execute('SELECT * FROM "private grant failure"')

    if cleanup_fails:
        event.listen(permissions._engine, "do_execute", refuse_cleanup)
    try:
        action = stop_manager(
            store,
            project_id,
            binding,
            actor="owner@example.com",
            permissions=permissions,
            provider=SLACK,
        )
    finally:
        if cleanup_fails:
            event.remove(permissions._engine, "do_execute", refuse_cleanup)
    if not created_by_link:
        # Only a link-created watcher may be deleted; another reference leaves the task as is.
        assert action == "manager_reference_cleared"
        assert store.get(task_id).state == "active"
        assert permissions.list_for_scheduled_task(task_id)[0]
        return
    assert task_id not in {task.id for task in store.list_active_all_workspaces()}
    if cleanup_fails:
        assert "grant cleanup" in caplog.text
        assert "private grant failure" not in caplog.text
        assert permissions.list_for_scheduled_task(task_id)[0]
        assert store.get(task_id) is None
        stop_manager(
            store,
            project_id,
            binding,
            actor="owner@example.com",
            permissions=permissions,
            provider=SLACK,
        )
    assert not permissions.list_for_scheduled_task(task_id)[0]
    saved = store.get(task_id)
    assert saved is None or saved.state == "deleted"
