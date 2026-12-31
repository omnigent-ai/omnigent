"""The persistent-dispatch executor: claimed runs through the shared fire path, and recovery.

Leases, claims, and run rows use the real store. Hosts, sessions, and sandboxes
are fakes, as in ``test_fire.py``.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import json
import logging
import threading
import time
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

from omnigent.db.account_authority import account_checks_scope
from omnigent.entities import ErrorData, ScheduledTask, ScheduledTaskRun
from omnigent.errors import WrongReplicaError
from omnigent.server.auth import (
    LEVEL_EDIT,
    LEVEL_OWNER,
    LEVEL_READ,
    RESERVED_USER_LOCAL,
    RESERVED_USER_PUBLIC,
)
from omnigent.server.feature_flags import resolve_feature_flags
from omnigent.server.managed_hosts import ManagedLaunchTracker
from omnigent.server.scheduled import fire as fire_mod
from omnigent.server.scheduled import telemetry
from omnigent.server.scheduled.dispatch_scheduler import (
    FireIdentityRevoked,
    PersistentTaskScheduler,
    StartupLease,
    StartupLeaseLost,
)
from omnigent.server.scheduled.fire import (
    ClaimedRunExecutor,
    FireDeps,
    RunnerConnectRateLimited,
    timer_route_host_id,
)
from omnigent.server.scheduled.schedule import (
    DEFERRED_START_DEADLINE_S,
    continued_sandbox_host_id,
    host_ownership_key,
    manual_trigger_key,
    next_scheduled_time,
    occurrence_host_id,
    scheduled_trigger_key,
    timer_rule,
)
from omnigent.server.session_journal import open_store as open_journal_store
from omnigent.server.startup_inputs import STARTUP_LABEL
from omnigent.server.workflows import open_store as open_workflow_store
from omnigent.stores.conversation_store import (
    LOOP_TIMER_LABEL_KEY,
    LOOP_TIMER_SUPERSEDED_LABEL_KEY,
    TIMER_WAKE_FAILURE_LABEL_PREFIX,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.scheduled_task_store import LatestRunSummary
from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore
from omnigent.util.session_lifecycle import CLOSED_LABEL_KEY, CLOSED_LABEL_VALUE
from tests.budgets import budget
from tests.server.scheduled.test_dispatch_scheduler import _drain
from tests.server.scheduled.test_fire import (
    _WORKFLOW_STEPS,
    FakeAgentStore,
    FakeHostRegistry,
    FakeHostStore,
    FakePermissionStore,
    FakeProjectStore,
    FakeStartupInputs,
    _drain_managed_launches,
    _ExistingConversationStore,
    _FakeAgent,
    _FakeConversation,
    _FakeHost,
    _managed_sandbox_config,
    _workflow_prompt,
    _workflows_on,
)
from tests.server.scheduled.test_scheduler import FakeClock

_LEASE_SECONDS = 120
# The real store keeps these as 16-byte UUIDs.
_AGENT_ID = uuid.uuid5(uuid.NAMESPACE_DNS, "agent").hex
_HOST_ID = uuid.uuid5(uuid.NAMESPACE_DNS, "host").hex
_CONV_ID = uuid.uuid5(uuid.NAMESPACE_DNS, "conversation").hex


class _ConversationStore(_ExistingConversationStore):
    """Mints UUID session ids and remembers host bindings a managed launch writes."""

    def __init__(self) -> None:
        super().__init__()
        self.ids: list[str] = []
        self.hosts: dict[str, str] = {}

    def create_conversation(self, **kwargs: Any) -> _FakeConversation:
        conv = super().create_conversation(**kwargs)
        conv.id = kwargs.get("conversation_id") or uuid.uuid4().hex
        conv.root_conversation_id = conv.id
        self.ids.append(conv.id)
        self.existing[conv.id] = conv
        return conv

    def get_conversation(self, conversation_id: str) -> _FakeConversation | None:
        if conversation_id in self.existing:
            conv = self.existing[conversation_id]
            return replace(conv, host_id=self.hosts.get(conversation_id, conv.host_id))
        return _FakeConversation(
            id=conversation_id, agent_id=_AGENT_ID, host_id=self.hosts.get(conversation_id)
        )


@pytest.fixture
def store(db_uri: str) -> SqlAlchemyScheduledTaskStore:
    store = SqlAlchemyScheduledTaskStore(db_uri)
    store.configure_dispatch(True)
    return store


@dataclass
class _Claimed:
    task: ScheduledTask
    lease: StartupLease
    clock: FakeClock


def _claim(
    store: SqlAlchemyScheduledTaskStore,
    *,
    agent_id: str = _AGENT_ID,
    user_id: str | None = None,
    one_time: bool = False,
    prompt: str = "do the thing",
    **kwargs: Any,
) -> _Claimed:
    """Create a due task and claim its first occurrence, as the scheduler's poll would.

    *one_time* makes it a ``COUNT=1`` task, such as a reminder, whose claim is its
    last occurrence and completes it.
    """
    kwargs.setdefault("workspace", "/repo")
    kwargs.setdefault("host_id", _HOST_ID)
    created = store.create(
        uuid.uuid4().hex,
        "nightly",
        prompt,
        "FREQ=HOURLY;COUNT=1" if one_time else "FREQ=HOURLY",
        user_id,
        agent_id,
        "UTC",
        **kwargs,
    )
    task = store.get(created.id)
    assert task is not None and task.next_run_at is not None
    clock = FakeClock(task.next_run_at)
    run = store.claim_scheduled_run(
        task,
        now=task.next_run_at,
        next_run_at=None if one_time else task.next_run_at + 3600,
        host_id=occurrence_host_id(task, scheduled_trigger_key(task.next_run_at)),
        lease_seconds=_LEASE_SECONDS,
    )
    assert run is not None
    lease = StartupLease(store, run, now=clock.now, lease_seconds=_LEASE_SECONDS)
    return _Claimed(task=task, lease=lease, clock=clock)


def _deps(store: SqlAlchemyScheduledTaskStore, **overrides: Any) -> FireDeps:
    return FireDeps(
        scheduled_task_store=store,
        agent_store=FakeAgentStore({_AGENT_ID: _FakeAgent(_AGENT_ID)}),
        conversation_store=overrides.get("conversation_store", _ConversationStore()),
        permission_store=overrides.get("permission_store", FakePermissionStore()),
        host_store=overrides.get("host_store", FakeHostStore()),
        host_registry=overrides.get("host_registry"),
        sandbox_config=overrides.get("sandbox_config"),
        managed_launches=overrides.get("managed_launches"),
        startup_inputs=overrides.get("startup_inputs"),
        project_store=overrides.get("project_store"),
        app_state=overrides.get("app_state"),
    )


def _runs(store: SqlAlchemyScheduledTaskStore, task: ScheduledTask) -> list[ScheduledTaskRun]:
    return store.list_runs(task.id)[0]


# ── Starting a claimed run ───────────────────────────────────────────────────


@pytest.mark.parametrize("external_auth", [False, True])
async def test_connected_fire_runs_on_the_claimed_run(
    store, debug_log_rows, monkeypatch, external_auth
) -> None:
    with account_checks_scope(not external_auth):
        claimed = _claim(store, user_id="alice" if external_auth else None)
    permissions = FakePermissionStore()
    if external_auth:
        owner = replace(permissions.get_user("alice"), account_generation="current")
        monkeypatch.setattr(permissions, "get_user", lambda _user_id: owner)
    conversations = _ConversationStore()
    seen: list[ScheduledTaskRun] = []

    async def dispatch(conv: Any, task: ScheduledTask) -> None:
        seen.append(store.list_runs(task.id)[0][0])
        await asyncio.to_thread(fire_mod._logger.info, "dispatch correlation probe")

    executor = ClaimedRunExecutor(
        _deps(store, conversation_store=conversations, permission_store=permissions),
        launch_dispatch=dispatch,
    )
    with account_checks_scope(not external_auth):
        await executor.fire(claimed.task, claimed.lease)

    [session_id] = conversations.ids
    # The session is on the run before its prompt is sent, so recovery can find it.
    assert [(run.status, run.conversation_id) for run in seen] == [("starting", session_id)]
    [run] = _runs(store, claimed.task)
    assert run.id == claimed.lease.run.id
    assert (run.status, run.conversation_id, run.lease_expires_at) == ("running", session_id, None)
    task = store.get(claimed.task.id)
    assert task.last_run_conversation_id == session_id
    assert task.last_run_at is not None
    [row] = [row for row in debug_log_rows if row["message"] == "dispatch correlation probe"]
    assert row["session_id"] == session_id
    assert row["attributes"]["run_id"] == run.id
    assert row["attributes"]["task_id"] == claimed.task.id
    assert row["attributes"]["trigger_key"] == run.trigger_key


async def test_a_claimed_run_of_a_workflow_automation_starts_as_a_run_of_the_workflow(
    store, db_uri
) -> None:
    conversations = SqlAlchemyConversationStore(db_uri)
    workflow = open_workflow_store(conversations).create(
        user_id=None, name="Triage", description="Triage the queue", steps=_WORKFLOW_STEPS
    )
    journal = open_journal_store(conversations)
    assert journal is not None
    claimed = _claim(store, prompt=_workflow_prompt(workflow.id))
    plans_at_launch: list[Any] = []

    async def dispatch(conv: Any, task: ScheduledTask) -> None:
        plans_at_launch.append(journal.current_workflow_run(conv.id))

    executor = ClaimedRunExecutor(
        _deps(store, conversation_store=conversations, app_state=_workflows_on()),
        launch_dispatch=dispatch,
    )
    await executor.fire(claimed.task, claimed.lease)

    [run] = _runs(store, claimed.task)
    [plan] = plans_at_launch
    assert (run.status, run.conversation_id) == ("running", plan.conversation_id)
    assert (plan.workflow_id, plan.scheduled_task_run_id) == (workflow.id, run.id)
    assert plan.content["steps"] == workflow.steps


@pytest.mark.parametrize(
    ("failed_stage", "retried"), [("runner_start", True), ("prompt_send", False)]
)
async def test_a_failed_startup_is_retried_only_if_its_prompt_was_never_sent(
    store, monkeypatch, failed_stage, retried
) -> None:
    from omnigent.server.routes import sessions

    claimed = _claim(store, max_retries=1)
    deps = _deps(store, conversation_store=_ConversationStore())
    failure = RuntimeError("delivery failed")
    monkeypatch.setattr(
        sessions,
        "_ensure_runner_session_initialized",
        AsyncMock(side_effect=failure if failed_stage == "runner_start" else None),
    )
    monkeypatch.setattr(
        sessions,
        "_dispatch_session_event_to_runner",
        AsyncMock(side_effect=failure if failed_stage == "prompt_send" else None),
    )
    monkeypatch.setattr(fire_mod, "_agent_revision", AsyncMock(return_value=None))

    async def dispatch(conv, task):
        await fire_mod._send_prompt(deps, conv, object(), task)

    await ClaimedRunExecutor(deps, launch_dispatch=dispatch).fire(claimed.task, claimed.lease)

    runs = {run.trigger_key: run for run in _runs(store, claimed.task)}
    first = runs.pop(scheduled_trigger_key(claimed.task.next_run_at))
    assert (first.status, first.error_code) == ("failed", "launch_failed")
    # A runner that may have taken the prompt could run it twice.
    assert list(runs) == ([f"retry:1:schedule:{claimed.task.next_run_at}"] if retried else [])


@pytest.mark.parametrize(
    ("error_code", "retried"),
    [("host_offline", True), ("session_cleanup_failed", True), ("host_not_found", False)],
)
async def test_only_a_failure_a_later_attempt_can_get_past_is_retried(
    store, error_code, retried
) -> None:
    claimed = _claim(store, max_retries=1)
    recorder = fire_mod._ClaimedRunRecorder(_deps(store), claimed.task, claimed.lease)

    await recorder.finish("failed", error="the host can't run it", error_code=error_code)

    # A host that no longer exists fails the retry the same way.
    assert len(_runs(store, claimed.task)) == (2 if retried else 1)


@pytest.mark.parametrize(
    "session_mode,failed_stage",
    [
        ("new", stage)
        for stage in [
            None,
            "runner_start",
            "prompt_prepare",
            "prompt_send",
            "runner_start_cancelled",
            "prompt_send_cancelled",
            "native_refusal",
            "dispatch_bookkeeping",
        ]
    ]
    + [("continue", None), ("continue", "native_refusal")],
)
async def test_prompt_logs_measure_delivery_and_locate_failures(
    store, monkeypatch, caplog, session_mode, failed_stage, db_uri
) -> None:
    from omnigent.server.routes import sessions

    caplog.set_level(logging.INFO)
    claimed = _claim(
        store,
        session_mode=session_mode,
        session_id=_CONV_ID if session_mode == "continue" else None,
    )
    conversations = (
        _ExistingConversationStore(
            _FakeConversation(id=_CONV_ID, agent_id=_AGENT_ID, host_id=_HOST_ID, workspace="/repo")
        )
        if session_mode == "continue"
        else _ConversationStore()
    )
    post_acceptance = failed_stage == "dispatch_bookkeeping"
    cancelled = failed_stage in {"runner_start_cancelled", "prompt_send_cancelled"}
    reported_stage = (
        "prompt_send" if post_acceptance else (failed_stage or "").removesuffix("_cancelled")
    )
    failure = (
        asyncio.CancelledError("delivery cancelled")
        if cancelled
        else RuntimeError("delivery failed")
    )
    if post_acceptance:
        conversations = SqlAlchemyConversationStore(db_uri)
    deps = _deps(store, conversation_store=conversations)
    monkeypatch.setattr(telemetry, "time", SimpleNamespace(time=lambda: claimed.clock.now() + 15))
    initialize = AsyncMock(side_effect=failure if reported_stage == "runner_start" else None)
    send = AsyncMock(
        return_value=sessions._SessionEventDispatchResult(item_id="item", pending_id=None),
        side_effect=failure if reported_stage == "prompt_send" else None,
    )
    monkeypatch.setattr(sessions, "_ensure_runner_session_initialized", initialize)
    native_refusal = failed_stage == "native_refusal"
    if native_refusal:
        from omnigent.server.routes._sessions import orchestration

        monkeypatch.setattr(
            orchestration,
            "_ensure_native_terminal_ready",
            AsyncMock(
                return_value=sessions._NativeTerminalEnsureOutcome(
                    error=ErrorData(
                        source="execution",
                        code="native_terminal_start_failed",
                        message="terminal failed",
                    )
                )
            ),
        )
        persisted_failure = AsyncMock(return_value="failure-item")
        monkeypatch.setattr(orchestration, "_persist_native_terminal_failure", persisted_failure)
    elif post_acceptance:
        from omnigent.server.routes._sessions import orchestration

        def fail_acknowledgement(*args, **kwargs):
            raise RuntimeError("bookkeeping failed after acceptance")

        monkeypatch.setattr(orchestration, "_publish_input_consumed", fail_acknowledgement)
    else:
        monkeypatch.setattr(sessions, "_dispatch_session_event_to_runner", send)
    monkeypatch.setattr(
        fire_mod,
        "_agent_revision",
        AsyncMock(
            return_value=None,
            side_effect=RuntimeError("agent read failed")
            if failed_stage == "prompt_prepare"
            else None,
        ),
    )

    async def dispatch(conv, task):
        if native_refusal:
            conv = SimpleNamespace(
                **{**vars(conv), "kind": "default", "harness_override": "claude-native"}
            )
            conv.labels = {**conv.labels, "omnigent.wrapper": "claude-native"}
        if post_acceptance:
            async with httpx.AsyncClient(
                base_url="http://runner", transport=httpx.MockTransport(accept)
            ) as runner:
                await fire_mod._send_prompt(deps, conv, runner, task)
        else:
            await fire_mod._send_prompt(deps, conv, object(), task)

    accepted = []

    def accept(request):
        accepted.append(request)
        return httpx.Response(202, json={"queued": True})

    executor = ClaimedRunExecutor(deps, launch_dispatch=dispatch)
    if cancelled:
        with pytest.raises(asyncio.CancelledError, match="delivery cancelled"):
            await executor.fire(claimed.task, claimed.lease)
    else:
        await executor.fire(claimed.task, claimed.lease)
    if post_acceptance:
        assert len(accepted) == 1
    sent = [
        r for r in caplog.records if getattr(r, "event_name", None) == "scheduled_run_prompt_sent"
    ]
    failed = [
        r for r in caplog.records if getattr(r, "event_name", None) == "scheduled_run_stage_failed"
    ]
    created = [
        r
        for r in caplog.records
        if getattr(r, "event_name", None) == "scheduled_run_session_created"
    ]
    assert len(created) == int(session_mode == "new")
    if created:
        assert created[0].session_id == _runs(store, claimed.task)[0].conversation_id
        assert created[0].attributes["session_delay_seconds"] == 15
    if native_refusal:
        persisted_failure.assert_awaited_once()
        assert not sent
        assert not failed
        [refusal] = [
            r
            for r in caplog.records
            if getattr(r, "event_name", None) == "scheduled_run_prompt_not_accepted"
        ]
        assert refusal.attributes["run_id"] == claimed.lease.run.id
        assert refusal.attributes["failure_stage"] == "prompt_send"
        assert refusal.attributes["outcome"] == "not_sent"
        # A native refusal persists its own failure item; dispatch still returns normally.
        assert _runs(store, claimed.task)[0].status == (
            "running" if session_mode == "new" else "succeeded"
        )
    started = [
        r
        for r in caplog.records
        if getattr(r, "event_name", None) == "scheduled_run_prompt_dispatch_started"
    ]
    interrupted = [
        r
        for r in caplog.records
        if getattr(r, "event_name", None) == "scheduled_run_stage_interrupted"
    ]
    assert len(interrupted) == int(cancelled)
    if reported_stage in {"runner_start", "prompt_prepare"}:
        assert not started
    else:
        assert len(started) == 1
        assert started[0].attributes["dispatch_id"]
    if cancelled:
        assert not sent
        assert not failed
        assert interrupted[0].attributes["failure_stage"] == reported_stage
        assert interrupted[0].attributes["run_id"] == claimed.lease.run.id
        assert interrupted[0].attributes["outcome"] == "uncertain"
        assert not any(
            getattr(r, "event_name", None) == "scheduled_run_startup_ended" for r in caplog.records
        )
        [run] = _runs(store, claimed.task)
        assert (run.status, run.error_code, run.finished_at) == ("starting", None, None)
        assert run.lease_expires_at == claimed.clock.now() + _LEASE_SECONDS
        assert run.conversation_id is not None
        claimed.clock.advance(_LEASE_SECONDS)
        recovery = ClaimedRunExecutor(
            _deps(
                store,
                conversation_store=_RecoveryConversationStore(
                    conversations.get_conversation(run.conversation_id)
                ),
            )
        )
        # A send that had begun may have reached the runner before it was cancelled.
        began = reported_stage == "prompt_send"
        assert run.prompt_dispatch == ("started" if began else "not_started")
        assert await recovery.recover(run) == ("failed" if began else "unsent")
        initialize.assert_awaited_once()
        assert send.await_count == int(began)
    elif failed_stage and not native_refusal:
        assert not sent
        assert len(failed) == 1
        assert failed[0].attributes["failure_stage"] == reported_stage
        outcome = next(
            r
            for r in caplog.records
            if getattr(r, "event_name", None) == "scheduled_run_startup_ended"
        )
        assert outcome.attributes["failure_stage"] == reported_stage
        assert any(
            getattr(r, "event_name", None) == "scheduled_run_stage_started"
            and r.attributes["fire_stage"] == reported_stage
            for r in caplog.records
        )
        assert failed[0].attributes["run_id"] == claimed.lease.run.id
        assert _runs(store, claimed.task)[0].status == "failed"
    elif not native_refusal:
        assert not failed
        assert len(sent) == 1
        assert sent[0].attributes["dispatch_id"] == started[0].attributes["dispatch_id"]
        assert sent[0].attributes["prompt_delay_seconds"] == 15
        assert sent[0].attributes["run_id"] == claimed.lease.run.id
        assert sent[0].attributes["trigger_key"] == claimed.lease.run.trigger_key
        assert sent[0].attributes["target"] == "connected_host"
        assert sent[0].attributes["session_mode"] == session_mode
        assert sent[0].session_id == _runs(store, claimed.task)[0].conversation_id
    assert telemetry.current_scheduled_run() is None


async def test_delivery_log_failure_does_not_fail_the_run(store, monkeypatch) -> None:
    from omnigent.server.routes import sessions

    claimed = _claim(store)
    deps = _deps(store)
    send = AsyncMock(
        return_value=sessions._SessionEventDispatchResult(item_id="item", pending_id=None)
    )
    monkeypatch.setattr(sessions, "_ensure_runner_session_initialized", AsyncMock())
    monkeypatch.setattr(sessions, "_dispatch_session_event_to_runner", send)
    monkeypatch.setattr(fire_mod, "_agent_revision", AsyncMock(return_value=None))

    def fail_log(*args, **kwargs):
        raise RuntimeError("log sink failed")

    monkeypatch.setattr(telemetry._logger, "info", fail_log)

    async def dispatch(conv, task):
        await fire_mod._send_prompt(deps, conv, object(), task)

    await ClaimedRunExecutor(deps, launch_dispatch=dispatch).fire(claimed.task, claimed.lease)
    send.assert_awaited_once()
    assert _runs(store, claimed.task)[0].status == "running"


def _continuation_deps(store, db_uri: str, tmp_path: Path) -> FireDeps:
    """Real stores holding an agent and its session, for runs that continue the session."""
    from omnigent.runtime import init as init_runtime
    from omnigent.runtime.agent_cache import AgentCache
    from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
    from omnigent.stores.artifact_store.local import LocalArtifactStore
    from tests.server.helpers import build_agent_bundle

    agents = SqlAlchemyAgentStore(db_uri)
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    artifacts.put(f"{_AGENT_ID}/bundle", build_agent_bundle("continuation-agent"))
    agents.create(_AGENT_ID, "continuation-agent", f"{_AGENT_ID}/bundle")
    cache = AgentCache(artifact_store=artifacts, cache_dir=tmp_path / "cache")
    conversations = SqlAlchemyConversationStore(db_uri)
    init_runtime(conversation_store=conversations, agent_store=agents, agent_cache=cache)
    conversations.create_conversation(
        conversation_id=_CONV_ID,
        agent_id=_AGENT_ID,
        host_id=_HOST_ID,
        workspace="/repo",
        terminal_launch_args=["--append-system-prompt=--dangerously-skip-permissions"],
    )
    return FireDeps(
        scheduled_task_store=store,
        agent_store=agents,
        conversation_store=conversations,
        permission_store=None,
        host_store=None,
        host_registry=None,
        agent_cache=cache,
    )


# A one-time task (a reminder) is already completed with no next run when its claimed
# run continues the session; delivery and settlement must work the same.
@pytest.mark.parametrize("one_time", [False, True])
@pytest.mark.parametrize("missing_pinned", [False, True])
@pytest.mark.parametrize("agent_present", [False, True])
async def test_continued_session_fire_runs_on_the_claimed_run(
    store, db_uri, tmp_path, one_time, missing_pinned, agent_present
) -> None:
    from tests._helpers.statements import recorded_statements

    deps = _continuation_deps(store, db_uri, tmp_path)
    agents, conversations = deps.agent_store, deps.conversation_store
    claimed = _claim(store, one_time=one_time, session_mode="continue", session_id=_CONV_ID)
    if one_time:
        settled = store.get(claimed.task.id)
        assert (settled.state, settled.next_run_at) == ("completed", None)
    if not agent_present:
        agents.delete(_AGENT_ID)
    seen: list[tuple[str, ScheduledTaskRun]] = []

    async def dispatch(conv: Any, task: ScheduledTask) -> None:
        seen.append((conv.id, store.list_runs(task.id)[0][0]))

    if missing_pinned:
        await conversations.delete_conversation(_CONV_ID)
        claimed.lease.run.trigger_key = f"manual:{uuid.uuid4().hex}:session:{_CONV_ID}"
    executor = ClaimedRunExecutor(deps, launch_dispatch=dispatch)
    with recorded_statements(db_uri) as statements:
        await executor.fire(claimed.task, claimed.lease)

    if missing_pinned:
        assert seen == []
        [run] = _runs(store, claimed.task)
        assert (run.status, run.error_code) == ("failed", "continued_session_missing")
        return
    agent_reads = [sql for sql in statements if "FROM agents" in sql]
    created_sessions = [sql for sql in statements if sql.startswith("INSERT INTO conversations")]
    assert (len(agent_reads), created_sessions) == (1, []), agent_reads
    # The session goes on the run only once the prompt is delivered, so recovery
    # of an interrupted send fails the run instead of judging an earlier turn.
    assert [(conv_id, run.status, run.conversation_id) for conv_id, run in seen] == [
        (_CONV_ID, "starting", None)
    ]
    [run] = _runs(store, claimed.task)
    assert (run.status, run.conversation_id, run.lease_expires_at) == (
        "succeeded",
        _CONV_ID,
        None,
    )
    assert store.get(claimed.task.id).session_id == _CONV_ID
    assert store.get(claimed.task.id).state == ("completed" if one_time else "active")


@pytest.mark.parametrize("backing_off", [False, True])
async def test_a_continued_run_is_not_retried_while_its_sandbox_relaunch_backs_off(
    store, backing_off
) -> None:
    claimed = _claim(store, max_retries=1, session_mode="continue", session_id=_CONV_ID)
    conversations = _ExistingConversationStore(
        _FakeConversation(id=_CONV_ID, agent_id=_AGENT_ID, host_id=_HOST_ID, workspace="/repo")
    )
    tracker = ManagedLaunchTracker()
    if backing_off:
        # The session's sandbox has just failed to start.
        tracker.begin(_CONV_ID)
        tracker.fail(_CONV_ID, "the sandbox never connected")

    async def dispatch(conv: Any, task: ScheduledTask) -> None:
        raise RuntimeError("no runner can be reached or woken")

    executor = ClaimedRunExecutor(
        _deps(store, conversation_store=conversations, managed_launches=tracker),
        launch_dispatch=dispatch,
    )
    await executor.fire(claimed.task, claimed.lease)

    runs = {run.trigger_key: run for run in _runs(store, claimed.task)}
    first = runs.pop(scheduled_trigger_key(claimed.task.next_run_at))
    assert (first.status, first.error_code) == ("failed", "launch_failed")
    # A retry would wake the same session, and be refused at once while the backoff runs.
    retry = f"retry:1:schedule:{claimed.task.next_run_at}"
    assert list(runs) == ([] if backing_off else [retry])


async def test_a_continued_run_whose_runner_is_rate_limited_is_deferred_without_retries(
    store,
) -> None:
    claimed = _claim(store, session_mode="continue", session_id=_CONV_ID)
    assert claimed.task.max_retries == 0
    conversations = _ExistingConversationStore(
        _FakeConversation(id=_CONV_ID, agent_id=_AGENT_ID, host_id=_HOST_ID, workspace="/repo")
    )

    async def dispatch(conv: Any, task: ScheduledTask) -> None:
        raise RunnerConnectRateLimited("runner runner_1 is running but couldn't connect")

    executor = ClaimedRunExecutor(
        _deps(store, conversation_store=conversations, managed_launches=ManagedLaunchTracker()),
        launch_dispatch=dispatch,
    )
    await executor.fire(claimed.task, claimed.lease)

    runs = {run.trigger_key: run for run in _runs(store, claimed.task)}
    first = runs.pop(scheduled_trigger_key(claimed.task.next_run_at))
    assert (first.status, first.error_code) == ("failed", "rate_limited")
    # One deferred try, due after its backoff rather than at once.
    [deferred] = runs.values()
    assert deferred.trigger_key == f"retry:1:schedule:{claimed.task.next_run_at}"
    assert deferred.status == "scheduled"
    assert deferred.scheduled_at > first.finished_at


async def test_a_deferred_new_session_start_leaves_no_unused_runner_running(
    store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each try of a new-session run launches its own runner, so a deferred start stops its own."""
    import omnigent.server.routes._host_launch as host_launch
    import omnigent.server.routes.sessions as sessions_routes
    from omnigent.server.feature_flags import resolve_feature_flags

    claimed = _claim(store)
    assert claimed.task.max_retries == 0
    conversations = _ConversationStore()
    host = SimpleNamespace(limited=True, live=set(), launched=[], prompted=[])

    def resolve(**kwargs: Any) -> Any:
        conv = kwargs["conversation_store"].get_conversation(kwargs["session_id"])
        return SimpleNamespace(conv=conv, conn=SimpleNamespace(host_id=kwargs["host_id"]))

    async def launch(conv: Any, *_: Any) -> Any:
        runner_id = f"runner_{len(host.launched) + 1}"
        host.launched.append(runner_id)
        host.live.add(runner_id)
        return SimpleNamespace(error=None, runner_id=runner_id)

    async def wait_for_runner(*_: Any, runner_id: str, **__: Any) -> Any:
        # While the limit lasts, the runner's tunnel never connects.
        return None if host.limited else SimpleNamespace(runner_id=runner_id)

    async def runner_status(host_conn: Any, host_registry: Any, runner_id: str) -> str:
        return "alive" if runner_id in host.live else "dead"

    async def stop(session_id: str, host_id: str, runner_id: str, *_: Any, **__: Any) -> bool:
        host.live.discard(runner_id)
        return True

    async def initialize(*_: Any, **__: Any) -> None:
        return None

    async def send(session_id: str, *_: Any, **__: Any) -> Any:
        host.prompted.append(session_id)
        return sessions_routes._SessionEventDispatchResult(item_id="item", pending_id=None)

    monkeypatch.setattr(host_launch, "resolve_host_launch", resolve)
    monkeypatch.setattr(sessions_routes, "_launch_runner_on_host", launch)
    monkeypatch.setattr(sessions_routes, "_wait_for_runner_client", wait_for_runner)
    monkeypatch.setattr(sessions_routes, "_query_host_runner_status", runner_status)
    monkeypatch.setattr(sessions_routes, "_stop_session_host_runner", stop)
    monkeypatch.setattr(sessions_routes, "_ensure_runner_session_initialized", initialize)
    monkeypatch.setattr(sessions_routes, "_dispatch_session_event_to_runner", send)
    deps = replace(
        _deps(
            store,
            conversation_store=conversations,
            app_state=SimpleNamespace(
                feature_flags=resolve_feature_flags({"OMNIGENT_FEATURES": "serving_capacity"}),
                scheduled_task_dispatch_enabled=True,
            ),
        ),
        host_registry=SimpleNamespace(get=lambda host_id: object()),
    )
    executor = ClaimedRunExecutor(
        deps, launch_dispatch=fire_mod._make_connected_host_dispatch(deps)
    )

    await executor.fire(claimed.task, claimed.lease)

    runs = {run.trigger_key: run for run in _runs(store, claimed.task)}
    first = runs.pop(scheduled_trigger_key(claimed.task.next_run_at))
    [deferred] = runs.values()
    assert (first.status, first.error_code, deferred.status) == (
        "failed",
        "rate_limited",
        "scheduled",
    )
    assert host.launched == ["runner_1"] and host.live == set()

    host.limited = False
    retry = store.claim_pending_run(deferred, now=deferred.scheduled_at, lease_seconds=60)
    assert retry is not None
    clock = FakeClock(deferred.scheduled_at)
    lease = StartupLease(store, retry[1], now=clock.now, lease_seconds=_LEASE_SECONDS)
    await executor.fire(store.get(claimed.task.id), lease)

    runs = {run.trigger_key: run for run in _runs(store, claimed.task)}
    # Its prompt went in; the session's turn finishes the run.
    assert runs[deferred.trigger_key].status == "running"
    # Only the runner serving the deferred try's session is left, and only it got the prompt.
    assert host.launched == ["runner_1", "runner_2"] and host.live == {"runner_2"}
    assert host.prompted == [runs[deferred.trigger_key].conversation_id]
    assert first.conversation_id not in host.prompted


async def test_a_continued_fire_names_its_run_on_the_session_before_sending(store) -> None:
    """What the agent records about this firing goes to its run, on any replica.

    The session names the claimed run before the prompt goes in. That label is
    stored with the session, so a report that arrives after a restart, or on a
    replica that never saw the fire, still lands on this run rather than on the
    earlier run, which the session's run row does not name until delivery.
    """
    from omnigent.stores.conversation_store import SCHEDULED_TASK_RUN_LABEL_KEY

    claimed = _claim(store, session_mode="continue", session_id=_CONV_ID)
    conversations = _ExistingConversationStore(
        _FakeConversation(
            id=_CONV_ID,
            agent_id=_AGENT_ID,
            host_id=_HOST_ID,
            workspace="/repo",
            labels={SCHEDULED_TASK_RUN_LABEL_KEY: "e" * 32},
        )
    )
    at_dispatch: list[tuple[str | None, str | None]] = []

    async def dispatch(conv: Any, task: ScheduledTask) -> None:
        at_dispatch.append(
            (
                conversations.label_writes.get(_CONV_ID, {}).get(SCHEDULED_TASK_RUN_LABEL_KEY),
                conv.labels.get(SCHEDULED_TASK_RUN_LABEL_KEY),
            )
        )

    executor = ClaimedRunExecutor(
        _deps(store, conversation_store=conversations), launch_dispatch=dispatch
    )
    await executor.fire(claimed.task, claimed.lease)

    assert at_dispatch == [(claimed.lease.run.id, claimed.lease.run.id)]


async def test_a_continue_tasks_first_claimed_run_keeps_its_session(store) -> None:
    claimed = _claim(store, session_mode="continue")
    conversations = _ConversationStore()
    executor = ClaimedRunExecutor(
        _deps(store, conversation_store=conversations), launch_dispatch=AsyncMock()
    )

    await executor.fire(claimed.task, claimed.lease)

    [session_id] = conversations.ids
    assert store.get(claimed.task.id).session_id == session_id


def _second_claim(store: SqlAlchemyScheduledTaskStore, claimed: _Claimed) -> StartupLease:
    """Claim a Run now for the same task, from the same task snapshot."""
    requested = store.request_manual_run(
        claimed.task,
        now=int(claimed.clock.now()),
        trigger_key=manual_trigger_key(),
        host_id=occurrence_host_id(claimed.task, manual_trigger_key()),
    )
    assert requested is not None
    pending = store.claim_pending_run(requested, now=int(claimed.clock.now()), lease_seconds=60)
    assert pending is not None
    _, run = pending
    return StartupLease(store, run, now=claimed.clock.now, lease_seconds=_LEASE_SECONDS)


def _share_task(permissions: SqlAlchemyPermissionStore, task_id: str, *grantees: str) -> None:
    for grantee in grantees:
        permissions.ensure_user(grantee)
        permissions.grant_for_scheduled_task(grantee, task_id, LEVEL_READ)


def _session_levels(permissions: SqlAlchemyPermissionStore, session_id: str) -> dict[str, int]:
    grants, _ = permissions.list_for_session(session_id)
    return {grant.user_id: grant.level for grant in grants}


def _dispatch_recording_shares(
    permissions: SqlAlchemyPermissionStore, seen: list[dict[str, int]]
) -> AsyncMock:
    """A launch seam that records the session's grants as dispatch finds them."""

    async def dispatch(conv: Any, task: ScheduledTask) -> None:
        seen.append(_session_levels(permissions, conv.id))

    return AsyncMock(side_effect=dispatch)


async def test_each_claimed_run_shares_its_new_session_with_the_current_grants(
    store, db_uri, monkeypatch
) -> None:
    from omnigent.stores import permission_store

    # Smaller pages, so the grantees span more than one.
    monkeypatch.setattr(permission_store, "MAX_GRANTS_PAGE_SIZE", 2)
    permissions = SqlAlchemyPermissionStore(db_uri)
    claimed = _claim(store)
    grantees = ["alice@example.com", "bob@example.com", "carol@example.com"]
    _share_task(permissions, claimed.task.id, *grantees)
    conversations = _ConversationStore()
    dispatched: list[dict[str, int]] = []
    executor = ClaimedRunExecutor(
        _deps(store, conversation_store=conversations, permission_store=permissions),
        launch_dispatch=_dispatch_recording_shares(permissions, dispatched),
    )

    await executor.fire(claimed.task, claimed.lease)
    # Removing a grantee changes later runs only.
    permissions.revoke_for_scheduled_task("bob@example.com", claimed.task.id)
    await executor.fire(claimed.task, _second_claim(store, claimed))

    first, second = conversations.ids
    owner = {RESERVED_USER_LOCAL: LEVEL_OWNER}
    first_shares = {**owner, **dict.fromkeys(grantees, LEVEL_READ)}
    second_shares = {**owner, "alice@example.com": LEVEL_READ, "carol@example.com": LEVEL_READ}
    # Each session was shared before its prompt was dispatched.
    assert dispatched == [first_shares, second_shares]
    assert _session_levels(permissions, first) == first_shares
    assert _session_levels(permissions, second) == second_shares
    assert [run.status for run in _runs(store, claimed.task)] == ["running", "running"]


@pytest.mark.parametrize("replaced", ["before_the_recheck", "after_the_recheck"])
async def test_a_grantee_replaced_during_a_run_is_not_given_the_session(
    store, db_uri, monkeypatch, replaced
) -> None:
    from omnigent.server.accounts_store import SqlAlchemyAccountStore
    from omnigent.server.scheduled import run_sharing

    accounts = SqlAlchemyAccountStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    claimed = _claim(store)
    accounts.create_user_with_password("alice@example.com", "first-hash")
    _share_task(permissions, claimed.task.id, "alice@example.com", "bob@example.com")
    announced: list[str | None] = []
    monkeypatch.setattr(
        run_sharing, "_announce_session_added", lambda user_id, _: announced.append(user_id)
    )
    # Alice's account is deleted and her name registered again: as the run looks up her
    # share of the session, or as it writes her account row after the recheck.
    hooked = "get" if replaced == "before_the_recheck" else "ensure_user"
    original = getattr(permissions, hooked)

    def replace_alice_first(*args: Any, **kwargs: Any) -> Any:
        if args[0] == "alice@example.com":
            monkeypatch.setattr(permissions, hooked, original)
            assert accounts.delete_user("alice@example.com")
            accounts.create_user_with_password("alice@example.com", "second-hash")
        return original(*args, **kwargs)

    monkeypatch.setattr(permissions, hooked, replace_alice_first)
    conversations = _ConversationStore()
    executor = ClaimedRunExecutor(
        _deps(store, conversation_store=conversations, permission_store=permissions),
        launch_dispatch=AsyncMock(),
    )

    await executor.fire(claimed.task, claimed.lease)

    [session_id] = conversations.ids
    assert _session_levels(permissions, session_id) == {
        RESERVED_USER_LOCAL: LEVEL_OWNER,
        "bob@example.com": LEVEL_READ,
    }
    assert announced == ["bob@example.com"]
    assert [run.status for run in _runs(store, claimed.task)] == ["running"]


async def test_a_claimed_continue_run_syncs_its_session_once_the_automation_is_shared(
    store, db_uri
) -> None:
    permissions = SqlAlchemyPermissionStore(db_uri)
    claimed = _claim(store, session_mode="continue", session_id=_CONV_ID)
    # Alice was shared by hand at Edit, Carol by hand only.
    hand_made = {
        RESERVED_USER_LOCAL: LEVEL_OWNER,
        RESERVED_USER_PUBLIC: LEVEL_READ,
        "alice@example.com": LEVEL_EDIT,
        "carol@example.com": LEVEL_READ,
    }
    for user_id, level in hand_made.items():
        permissions.ensure_user(user_id)
        permissions.grant(user_id, _CONV_ID, level)
    conversations = _ExistingConversationStore(
        _FakeConversation(id=_CONV_ID, agent_id=_AGENT_ID, host_id=_HOST_ID, workspace="/repo")
    )
    dispatched: list[dict[str, int]] = []
    executor = ClaimedRunExecutor(
        _deps(store, conversation_store=conversations, permission_store=permissions),
        launch_dispatch=_dispatch_recording_shares(permissions, dispatched),
    )

    # Nobody has shared the automation yet, so runs leave the session's sharing alone.
    await executor.fire(claimed.task, claimed.lease)
    permissions.ensure_user("dave@example.com")
    permissions.grant("dave@example.com", _CONV_ID, LEVEL_READ)
    await executor.fire(claimed.task, _second_claim(store, claimed))
    with_dave = {**hand_made, "dave@example.com": LEVEL_READ}
    assert _session_levels(permissions, _CONV_ID) == with_dave
    # Once it is shared, the next run syncs the session to its grants.
    _share_task(permissions, claimed.task.id, "alice@example.com", "bob@example.com")
    await executor.fire(claimed.task, _second_claim(store, claimed))

    synced = {
        RESERVED_USER_LOCAL: LEVEL_OWNER,
        RESERVED_USER_PUBLIC: LEVEL_READ,
        "alice@example.com": LEVEL_EDIT,
        "bob@example.com": LEVEL_READ,
    }
    # The sync ran before the third run's prompt was dispatched.
    assert dispatched == [hand_made, with_dave, synced]
    assert _session_levels(permissions, _CONV_ID) == synced
    assert [run.status for run in _runs(store, claimed.task)] == ["succeeded"] * 3


async def test_a_second_run_sends_into_a_session_another_run_is_using(store) -> None:
    claimed = _claim(store, session_mode="continue", session_id=_CONV_ID)
    second = _second_claim(store, claimed)
    conversations = _ExistingConversationStore(
        _FakeConversation(id=_CONV_ID, agent_id=_AGENT_ID, host_id=_HOST_ID, workspace="/repo")
    )
    dispatched: list[str] = []

    async def dispatch(conv: Any, task: ScheduledTask) -> None:
        dispatched.append(conv.id)
        if len(dispatched) == 1:
            # The other run fires while this prompt is in flight.
            await ClaimedRunExecutor(
                _deps(store, conversation_store=conversations), launch_dispatch=dispatch
            ).fire(claimed.task, second)

    executor = ClaimedRunExecutor(
        _deps(store, conversation_store=conversations), launch_dispatch=dispatch
    )
    await executor.fire(claimed.task, claimed.lease)

    assert dispatched == [_CONV_ID, _CONV_ID]
    outcomes = [(run.status, run.conversation_id) for run in _runs(store, claimed.task)]
    assert outcomes == [("succeeded", _CONV_ID)] * 2


@pytest.mark.parametrize("target", ["connected_host", "managed_sandbox"])
@pytest.mark.parametrize("overlap", [False, True])
async def test_two_first_runs_send_both_prompts_into_one_session(store, target, overlap) -> None:
    claimed = _claim(
        store,
        session_mode="continue",
        execution_target=target,
        host_id=_HOST_ID if target == "connected_host" else None,
        workspace="/repo" if target == "connected_host" else None,
    )
    second = _second_claim(store, claimed)
    conversations = _ConversationStore()

    async def send_second() -> None:
        store.update(claimed.task.id, prompt="edited after the runs were claimed")
        await executor.fire(replace(claimed.task, prompt="second prompt"), second)

    async def during_dispatch(conv: Any, task: ScheduledTask) -> None:
        if overlap and dispatch.await_count == 1:
            await send_second()

    dispatch = AsyncMock(side_effect=during_dispatch)
    executor = ClaimedRunExecutor(
        _deps(
            store,
            conversation_store=conversations,
            sandbox_config=_managed_sandbox_config() if target == "managed_sandbox" else None,
        ),
        launch_dispatch=dispatch,
    )

    await executor.fire(claimed.task, claimed.lease)
    if not overlap:
        await send_second()

    kept, discarded = conversations.ids
    assert conversations.deleted == [discarded]
    assert store.get(claimed.task.id).session_id == kept
    outcomes = sorted((run.status, run.error_code) for run in _runs(store, claimed.task))
    assert outcomes == [("running", None), ("succeeded", None)]
    assert {run.conversation_id for run in _runs(store, claimed.task)} == {kept}
    assert [(call.args[0].id, call.args[1].prompt) for call in dispatch.await_args_list] == [
        (kept, claimed.task.prompt),
        (kept, "second prompt"),
    ]


class _HeldConversationStore(_ConversationStore):
    """Holds the first session create until released, so another run can fire meanwhile."""

    def __init__(self) -> None:
        super().__init__()
        self.first_started = threading.Event()
        self.release_first = threading.Event()

    def create_conversation(self, **kwargs: Any) -> _FakeConversation:
        if not self.first_started.is_set():
            self.first_started.set()
            assert self.release_first.wait(10)
        return super().create_conversation(**kwargs)


class _HeldPermissionStore(FakePermissionStore):
    """Holds the first owner grant until released, so another run can fire meanwhile."""

    def __init__(self) -> None:
        super().__init__()
        self.first_started = threading.Event()
        self.release_first = threading.Event()

    def grant(self, user_id: str, conversation_id: str, level: int) -> Any:
        if not self.first_started.is_set():
            self.first_started.set()
            assert self.release_first.wait(10)
        return super().grant(user_id, conversation_id, level)


@pytest.mark.parametrize("held", ["creating the session", "granting its owner"])
async def test_a_run_never_finds_a_recorded_first_session_it_cannot_continue(store, held) -> None:
    """Overlapping first runs both send to the session recorded after its owner grant."""
    claimed = _claim(store, session_mode="continue")
    second = _second_claim(store, claimed)
    conversations = (
        _HeldConversationStore() if held == "creating the session" else _ConversationStore()
    )
    permissions = _HeldPermissionStore() if held == "granting its owner" else FakePermissionStore()
    gate = conversations if held == "creating the session" else permissions
    dispatch = AsyncMock()
    executor = ClaimedRunExecutor(
        _deps(store, conversation_store=conversations, permission_store=permissions),
        launch_dispatch=dispatch,
    )

    first = asyncio.create_task(executor.fire(claimed.task, claimed.lease))
    assert await asyncio.to_thread(gate.first_started.wait, 10)
    assert store.get(claimed.task.id).session_id is None
    await executor.fire(store.get(claimed.task.id), second)
    gate.release_first.set()
    await first

    kept = store.get(claimed.task.id).session_id
    [discarded] = conversations.deleted
    assert sorted(conversations.ids) == sorted([kept, discarded]) and kept != discarded
    outcomes = sorted((run.status, run.error_code) for run in _runs(store, claimed.task))
    assert outcomes == [("running", None), ("succeeded", None)]
    assert [call.args[0].id for call in dispatch.await_args_list] == [kept, kept]
    assert {run.conversation_id for run in _runs(store, claimed.task)} == {kept}


async def test_a_first_run_whose_owner_grant_fails_leaves_the_next_run_a_new_session(
    store,
) -> None:
    claimed = _claim(store, session_mode="continue")
    conversations = _ConversationStore()
    permissions = FakePermissionStore(fail_grant=True)
    executor = ClaimedRunExecutor(
        _deps(store, conversation_store=conversations, permission_store=permissions),
        launch_dispatch=AsyncMock(),
    )

    await executor.fire(claimed.task, claimed.lease)
    assert store.get(claimed.task.id).session_id is None

    permissions.fail_grant = False
    task = store.get(claimed.task.id)
    await executor.fire(task, _second_claim(store, replace(claimed, task=task)))

    first, second = conversations.ids
    assert store.get(claimed.task.id).session_id == second != first


async def test_an_edit_during_the_first_run_keeps_its_session_unbound(store) -> None:
    claimed = _claim(store, session_mode="continue")
    store.update(claimed.task.id, workspace="/elsewhere")
    conversations = _ConversationStore()
    executor = ClaimedRunExecutor(
        _deps(store, conversation_store=conversations), launch_dispatch=AsyncMock()
    )

    await executor.fire(claimed.task, claimed.lease)

    # The run used a session for the old workspace; the next run starts one for the new.
    assert len(conversations.ids) == 1
    assert store.get(claimed.task.id).session_id is None


async def test_launch_failure_fails_the_claimed_run(store) -> None:
    claimed = _claim(store)
    executor = ClaimedRunExecutor(
        _deps(store), launch_dispatch=AsyncMock(side_effect=RuntimeError("runner gone"))
    )

    await executor.fire(claimed.task, claimed.lease)

    [run] = _runs(store, claimed.task)
    assert (run.status, run.error_code) == ("failed", "launch_failed")
    assert run.conversation_id is not None
    assert run.finished_at is not None


async def test_unsupported_target_skips_the_claimed_run(store) -> None:
    claimed = _claim(store)
    claimed.task.execution_target = "elsewhere"
    dispatch = AsyncMock()

    await ClaimedRunExecutor(_deps(store), launch_dispatch=dispatch).fire(
        claimed.task, claimed.lease
    )

    [run] = _runs(store, claimed.task)
    assert (run.status, run.error_code) == ("skipped", "unsupported_target")
    dispatch.assert_not_awaited()


async def test_proactive_gate_is_checked_as_the_task_owner(store) -> None:
    from omnigent.server.proactive_agent import PROACTIVE_AGENT_ID

    owner: contextvars.ContextVar[str | None] = contextvars.ContextVar("owner", default=None)
    seen: list[tuple[str | None, str]] = []

    @contextlib.asynccontextmanager
    async def identity(task: ScheduledTask) -> AsyncIterator[None]:
        token = owner.set("task-owner")
        try:
            yield
        finally:
            owner.reset(token)

    def enabled_for(user_id: str) -> bool:
        seen.append((owner.get(), user_id))
        return False

    claimed = _claim(store, agent_id=PROACTIVE_AGENT_ID)
    deps = _deps(store)
    # The agent is shipped, so only the gate can skip the run.
    deps.agent_store = FakeAgentStore({PROACTIVE_AGENT_ID: _FakeAgent(PROACTIVE_AGENT_ID)})
    # Proactive tasks have their own gate, so the automations gate being off doesn't skip them.
    deps.app_state = SimpleNamespace(
        proactive_agent_enabled_for=enabled_for, automations=lambda: False
    )
    dispatch = AsyncMock()

    await ClaimedRunExecutor(deps, fire_identity=identity, launch_dispatch=dispatch).fire(
        claimed.task, claimed.lease
    )

    [run] = _runs(store, claimed.task)
    assert (run.status, run.error_code) == ("skipped", "proactive_agent_off")
    # Checked for the task's owner, inside the owner's identity scope.
    assert seen == [("task-owner", claimed.task.user_id or "local")]
    dispatch.assert_not_awaited()
    assert store.get(claimed.task.id).state == "active"


async def test_proactive_task_skips_when_its_agent_is_not_shipped(store) -> None:
    from omnigent.server.proactive_agent import PROACTIVE_AGENT_ID

    claimed = _claim(store, agent_id=PROACTIVE_AGENT_ID)
    deps = _deps(store)
    deps.app_state = SimpleNamespace(proactive_agent_enabled_for=lambda _user: True)
    dispatch = AsyncMock()

    await ClaimedRunExecutor(deps, launch_dispatch=dispatch).fire(claimed.task, claimed.lease)

    [run] = _runs(store, claimed.task)
    assert (run.status, run.error_code) == ("skipped", "proactive_agent_off")
    dispatch.assert_not_awaited()
    assert store.get(claimed.task.id).state == "active"


async def test_lost_lease_stops_before_the_prompt_is_sent(store) -> None:
    claimed = _claim(store)
    conversations = _ConversationStore()
    create = conversations.create_conversation

    def create_while_lease_expires(**kwargs: Any) -> Any:
        # Startup stalls past its lease, e.g. a slow database during a rollout.
        claimed.clock.advance(_LEASE_SECONDS + 1)
        return create(**kwargs)

    conversations.create_conversation = create_while_lease_expires
    dispatch = AsyncMock()
    executor = ClaimedRunExecutor(
        _deps(store, conversation_store=conversations), launch_dispatch=dispatch
    )

    with pytest.raises(StartupLeaseLost):
        await executor.fire(claimed.task, claimed.lease)

    dispatch.assert_not_awaited()
    # Left for recovery to decide.
    assert _runs(store, claimed.task)[0].status == "starting"


@pytest.mark.parametrize("target", ["connected_host", "managed_sandbox"])
async def test_a_lease_lost_as_dispatch_begins_keeps_the_prompt_here(
    store, monkeypatch, target
) -> None:
    from omnigent.server.routes import sessions

    managed = target == "managed_sandbox"
    claimed = _claim(
        store,
        **({"execution_target": target, "host_id": None, "workspace": None} if managed else {}),
    )
    send, launch = AsyncMock(), AsyncMock()
    monkeypatch.setattr(sessions, "_ensure_runner_session_initialized", AsyncMock())
    monkeypatch.setattr(sessions, "_dispatch_session_event_to_runner", send)
    monkeypatch.setattr(sessions, "_run_managed_launch", launch)
    monkeypatch.setattr(fire_mod, "_agent_revision", AsyncMock(return_value=None))
    renew = store.renew_starting_run

    def renew_as_the_lease_expires(*args: Any, **kwargs: Any) -> ScheduledTaskRun | None:
        if kwargs.get("dispatching"):
            claimed.clock.advance(_LEASE_SECONDS + 1)
        return renew(*args, **kwargs)

    monkeypatch.setattr(store, "renew_starting_run", renew_as_the_lease_expires)
    startup = FakeStartupInputs()
    deps = _deps(
        store,
        conversation_store=_ConversationStore(),
        sandbox_config=_managed_sandbox_config() if managed else None,
        managed_launches=ManagedLaunchTracker() if managed else None,
        startup_inputs=startup if managed else None,
    )

    async def dispatch(conv, task):
        await fire_mod._send_prompt(deps, conv, object(), task)

    executor = ClaimedRunExecutor(deps, **({} if managed else {"launch_dispatch": dispatch}))
    try:
        with pytest.raises(StartupLeaseLost):
            await executor.fire(claimed.task, claimed.lease)
    finally:
        await _drain_managed_launches()

    # No runner or sandbox was given the prompt, and the run still says so.
    send.assert_not_awaited()
    launch.assert_not_awaited()
    assert startup.enqueued == []
    [run] = _runs(store, claimed.task)
    assert (run.status, run.prompt_dispatch) == ("starting", "not_started")


async def test_fire_runs_inside_the_owner_identity(store) -> None:
    claimed = _claim(store)
    events: list[str] = []

    @contextlib.asynccontextmanager
    async def identity(task: ScheduledTask) -> AsyncIterator[None]:
        assert task.id == claimed.task.id
        events.append("enter")
        yield
        events.append("exit")

    async def dispatch(conv: Any, task: ScheduledTask) -> None:
        events.append("dispatch")

    executor = ClaimedRunExecutor(_deps(store), fire_identity=identity, launch_dispatch=dispatch)
    await executor.fire(claimed.task, claimed.lease)

    assert events == ["enter", "dispatch", "exit"]
    assert _runs(store, claimed.task)[0].status == "running"


async def test_claimed_fire_files_the_session_into_the_task_project(store) -> None:
    project_id = uuid.uuid5(uuid.NAMESPACE_DNS, "project").hex
    claimed = _claim(store, project_id=project_id)
    conversations = _ConversationStore()
    executor = ClaimedRunExecutor(
        _deps(
            store,
            conversation_store=conversations,
            project_store=FakeProjectStore({(project_id, RESERVED_USER_LOCAL)}),
        ),
        launch_dispatch=AsyncMock(),
    )

    await executor.fire(claimed.task, claimed.lease)

    [created] = conversations.created
    assert created["project_id"] == project_id
    assert _runs(store, claimed.task)[0].status == "running"


def _failing_identity(error: Exception) -> Any:
    @contextlib.asynccontextmanager
    async def identity(task: ScheduledTask) -> AsyncIterator[None]:
        raise error
        yield

    return identity


@pytest.mark.parametrize(
    ("error", "error_code", "state"),
    [
        # Retrying can't fix a revoked identity, so the task stops firing.
        (FireIdentityRevoked("delegation revoked"), "reauthorization_required", "paused"),
        (ConnectionError("token service unavailable"), "owner_identity_unavailable", "active"),
    ],
)
async def test_owner_identity_failure_fails_before_creating_a_session(
    store, error, error_code, state
) -> None:
    claimed = _claim(store)
    trigger_key = manual_trigger_key()
    requested = store.request_manual_run(
        claimed.task,
        now=int(claimed.clock.now()),
        trigger_key=trigger_key,
        host_id=occurrence_host_id(claimed.task, trigger_key),
    )
    conversations = _ConversationStore()
    executor = ClaimedRunExecutor(
        _deps(store, conversation_store=conversations),
        fire_identity=_failing_identity(error),
        launch_dispatch=AsyncMock(),
    )
    await executor.fire(claimed.task, claimed.lease)

    [run] = [run for run in _runs(store, claimed.task) if run.id == claimed.lease.run.id]
    assert (run.status, run.error_code) == ("failed", error_code)
    assert str(error) not in (run.error or "")
    assert conversations.created == []
    assert store.get(claimed.task.id).state == state
    # The pause skips a waiting Run now; a temporary failure leaves it to start.
    store.claim_pending_run(requested, now=int(claimed.clock.now()), lease_seconds=_LEASE_SECONDS)
    after = store.get_run(requested.id)
    expected = ("skipped", "task_paused") if state == "paused" else ("starting", None)
    assert (after.status, after.error_code) == expected


def _timer_identity_retries(enabled: bool) -> SimpleNamespace:
    """An app state whose ``timer_identity_retries`` release feature is *enabled* or not."""
    features = "timer_identity_retries" if enabled else ""
    return SimpleNamespace(feature_flags=resolve_feature_flags({"OMNIGENT_FEATURES": features}))


def _claim_deferred_timer(store: SqlAlchemyScheduledTaskStore, claimed: _Claimed) -> _Claimed:
    """Claim *claimed*'s timer again once its deferred firing is due, as a later poll would."""
    task = store.get(claimed.task.id)
    assert task is not None and task.next_run_at is not None
    claimed.clock.advance(task.next_run_at - claimed.clock.now())
    now = int(claimed.clock.now())
    run = store.claim_scheduled_run(
        task,
        now=now,
        next_run_at=next_scheduled_time(task, now),
        host_id=_HOST_ID,
        lease_seconds=_LEASE_SECONDS,
    )
    assert run is not None
    lease = StartupLease(store, run, now=claimed.clock.now, lease_seconds=_LEASE_SECONDS)
    return _Claimed(task=task, lease=lease, clock=claimed.clock)


async def test_a_one_shot_timer_whose_owner_cannot_be_acted_for_is_deferred(store) -> None:
    """The firing goes unsent and is due again later on the same host, instead of being lost."""
    claimed = _claim_timer(store, repeat=False)
    woken: list[str] = []

    async def dispatch(conv: Any, task: ScheduledTask) -> None:
        woken.append(conv.id)

    deps = _timer_deps(store, app_state=_timer_identity_retries(True))
    executor = ClaimedRunExecutor(
        deps,
        fire_identity=_failing_identity(ConnectionError("token service unavailable")),
        launch_dispatch=dispatch,
        now=claimed.clock.now,
    )
    await executor.fire(claimed.task, claimed.lease)

    assert woken == []
    [run] = _runs(store, claimed.task)
    assert (run.status, run.error_code) == ("skipped", "owner_identity_unavailable")
    deferred = store.get(claimed.task.id)
    assert deferred is not None and (deferred.state, deferred.host_id) == ("active", _HOST_ID)
    # The first wait is the first deferred-start step, jittered between half and all of it.
    due = claimed.task.next_run_at
    assert due + 15 <= deferred.next_run_at <= due + 30

    # Once the owner can be acted for again, the next claim wakes the session once.
    retry = _claim_deferred_timer(store, claimed)
    await ClaimedRunExecutor(deps, launch_dispatch=dispatch, now=claimed.clock.now).fire(
        retry.task, retry.lease
    )
    assert woken == [_CONV_ID]
    assert store.get(claimed.task.id) is None


@pytest.mark.parametrize("deferred_before", [False, True], ids=["first-firing", "deferred-before"])
async def test_with_timer_identity_retries_off_a_one_shot_timer_fails_as_before(
    store, monkeypatch, caplog, deferred_before
) -> None:
    """Off, the firing fails without writing a deferral, even for a timer already deferred once."""
    caplog.set_level(logging.INFO, logger="omnigent.server.scheduled.dispatch_scheduler")
    claimed = _claim_timer(store, repeat=False)
    failing = _failing_identity(ConnectionError("token service unavailable"))
    app_state = _timer_identity_retries(deferred_before)
    deps = _timer_deps(store, app_state=app_state)
    if deferred_before:
        await ClaimedRunExecutor(
            deps, fire_identity=failing, launch_dispatch=AsyncMock(), now=claimed.clock.now
        ).fire(claimed.task, claimed.lease)
        claimed = _claim_deferred_timer(store, claimed)
        # The gate is read at each firing, so turning it off reaches a waiting retry.
        app_state.feature_flags = _timer_identity_retries(False).feature_flags
    deferrals: list[int] = []
    defer = store.defer_timer_firing

    def counting_defer(run: ScheduledTaskRun, **kwargs: Any) -> ScheduledTaskRun | None:
        deferrals.append(kwargs["retry_at"])
        return defer(run, **kwargs)

    monkeypatch.setattr(store, "defer_timer_firing", counting_defer)
    caplog.clear()

    await ClaimedRunExecutor(
        deps, fire_identity=failing, launch_dispatch=AsyncMock(), now=claimed.clock.now
    ).fire(claimed.task, claimed.lease)

    assert deferrals == []
    assert _startup_outcomes(caplog) == [("failed", "owner_identity_unavailable")]
    # The spent one-shot leaves nothing behind, as a failed firing did before retries.
    assert store.get(claimed.task.id) is None


async def test_a_one_shot_timer_whose_deferral_commits_at_its_deadline_fails(
    store, caplog
) -> None:
    """The deadline holds at the deferral's commit, which can come long after the retry was
    chosen, e.g. after a slow feature read or a wait for the lease lock."""
    caplog.set_level(logging.INFO, logger="omnigent.server.scheduled.dispatch_scheduler")
    task = _set_timer(store, repeat=False)
    assert task.next_run_at is not None
    deadline = task.next_run_at + DEFERRED_START_DEADLINE_S
    # Claimed late, with its lease still live at the deadline.
    clock = FakeClock(deadline - 100)
    claimed_at = int(clock.now())
    run = store.claim_scheduled_run(
        task,
        now=claimed_at,
        next_run_at=next_scheduled_time(task, claimed_at),
        host_id=_HOST_ID,
        lease_seconds=_LEASE_SECONDS,
    )
    assert run is not None
    lease = StartupLease(store, run, now=clock.now, lease_seconds=_LEASE_SECONDS)
    clock.advance(100)
    # The retry is chosen 300 s before the commit, so even the longest last wait lands
    # within the deadline; but the commit is at the deadline, and a second later is past it.
    executor = ClaimedRunExecutor(
        _timer_deps(store, app_state=_timer_identity_retries(True)),
        fire_identity=_failing_identity(ConnectionError("token service unavailable")),
        launch_dispatch=AsyncMock(),
        now=lambda: deadline - 300,
    )
    await executor.fire(task, lease)

    assert _startup_outcomes(caplog) == [("failed", "owner_identity_unavailable")]
    # The spent one-shot leaves nothing behind, as when the retry itself would be too late.
    assert store.get(task.id) is None
    assert _runs(store, task) == []


async def test_a_repeating_timer_whose_owner_cannot_be_acted_for_fails(store) -> None:
    claimed = _claim_timer(store, repeat=True)
    executor = ClaimedRunExecutor(
        _timer_deps(store),
        fire_identity=_failing_identity(ConnectionError("token service unavailable")),
        launch_dispatch=AsyncMock(),
        now=claimed.clock.now,
    )
    await executor.fire(claimed.task, claimed.lease)

    [run] = _runs(store, claimed.task)
    assert (run.status, run.error_code) == ("failed", "owner_identity_unavailable")
    saved = store.get(claimed.task.id)
    assert saved is not None and (saved.state, saved.host_id) == ("active", _HOST_ID)


async def test_a_revoked_identity_is_not_deferred_for_a_one_shot_timer(store) -> None:
    claimed = _claim_timer(store, repeat=False)
    executor = ClaimedRunExecutor(
        _timer_deps(store),
        fire_identity=_failing_identity(FireIdentityRevoked("delegation revoked")),
        launch_dispatch=AsyncMock(),
        now=claimed.clock.now,
    )
    await executor.fire(claimed.task, claimed.lease)

    # Trying again can't fix a revoked identity, so the spent one-shot leaves nothing behind.
    assert store.get(claimed.task.id) is None
    assert _runs(store, claimed.task) == []


async def test_revoked_identity_pauses_the_task_when_the_owner_check_fails(
    store, monkeypatch
) -> None:
    claimed = _claim(store)
    # A managed owner lookup needs the workspace request the revoked identity would bind.
    monkeypatch.setattr(
        fire_mod, "_owner_is_deleted", AsyncMock(side_effect=LookupError("no workspace request"))
    )
    executor = ClaimedRunExecutor(
        _deps(store),
        fire_identity=_failing_identity(FireIdentityRevoked("owner removed")),
        launch_dispatch=AsyncMock(),
    )
    await executor.fire(claimed.task, claimed.lease)

    [run] = _runs(store, claimed.task)
    assert (run.status, run.error_code) == ("failed", "reauthorization_required")
    assert "paused" in run.error
    task = store.get(claimed.task.id)
    assert (task.state, task.next_run_at) == ("paused", None)


@pytest.mark.parametrize("change", ["completed", "reauthorized", "pause_write_failed"])
async def test_revoked_identity_keeps_the_state_of_a_task_it_cannot_pause(
    store, monkeypatch, caplog, change
) -> None:
    claimed = _claim(store, one_time=change == "completed", delegation_ref="delegation-2")
    fired = claimed.task
    if change == "reauthorized":
        # The run was claimed with the delegation the owner has since replaced.
        fired = replace(claimed.task, delegation_ref="delegation-1")
    if change == "pause_write_failed":
        update = store.update

        def failing_pause(task_id: str, **fields: Any) -> ScheduledTask | None:
            if fields.get("state") == "paused":
                raise RuntimeError("database unavailable")
            return update(task_id, **fields)

        monkeypatch.setattr(store, "update", failing_pause)
    executor = ClaimedRunExecutor(
        _deps(store),
        fire_identity=_failing_identity(FireIdentityRevoked("delegation revoked")),
        launch_dispatch=AsyncMock(),
    )
    with caplog.at_level(logging.WARNING, logger=fire_mod._logger.name):
        await executor.fire(fired, claimed.lease)

    [run] = _runs(store, claimed.task)
    assert (run.status, run.error_code) == ("failed", "reauthorization_required")
    assert "paused" not in run.error
    assert store.get(claimed.task.id).state == ("completed" if change == "completed" else "active")
    # A failed write is logged; the next run tries to pause the task again.
    assert ("could not pause task" in caplog.text) == (change == "pause_write_failed")


@pytest.mark.parametrize(
    ("available", "status", "error_code"),
    [(False, "skipped", "automations_disabled"), (True, "running", None)],
)
async def test_a_run_starts_only_while_automations_are_on_for_its_owner(
    store, available, status, error_code
) -> None:
    claimed = _claim(store)
    acting_for: contextvars.ContextVar[str | None] = contextvars.ContextVar(
        "acting_for", default=None
    )
    checked_as: list[str | None] = []

    @contextlib.asynccontextmanager
    async def identity(task: ScheduledTask) -> AsyncIterator[None]:
        token = acting_for.set(task.id)
        try:
            yield
        finally:
            acting_for.reset(token)

    def automations_gate() -> bool:
        checked_as.append(acting_for.get())
        return available

    conversations = _ConversationStore()
    executor = ClaimedRunExecutor(
        _deps(
            store,
            conversation_store=conversations,
            app_state=SimpleNamespace(automations=automations_gate),
        ),
        fire_identity=identity,
        launch_dispatch=AsyncMock(),
    )
    await executor.fire(claimed.task, claimed.lease)

    # A per-user allowlist is read inside the owner's identity.
    assert checked_as == [claimed.task.id]
    [run] = _runs(store, claimed.task)
    assert (run.status, run.error_code) == (status, error_code)
    assert len(conversations.created) == (1 if available else 0)
    assert store.get(claimed.task.id).state == "active"


def test_a_factory_manager_is_not_checked_against_the_automations_gate(store) -> None:
    from omnigent.factory.beta.slack_manager import manager_configuration
    from omnigent.factory.managed_tasks import watcher_target

    prompt = manager_configuration(uuid.uuid4().hex, uuid.uuid4().hex, "C0EXAMPLE")["prompt"]
    task = _claim(store, prompt=prompt).task
    assert watcher_target(task.prompt) is not None
    consulted: list[bool] = []

    def automations_gate() -> bool:
        consulted.append(True)
        return False

    deps = _deps(store, app_state=SimpleNamespace(automations=automations_gate))
    # Factory managers have their own gate.
    assert fire_mod._automations_off_for_owner(deps, task) is False
    assert consulted == []


async def test_owner_identity_failure_of_a_one_time_task_promises_no_retry(store) -> None:
    claimed = _claim(store, one_time=True)
    executor = ClaimedRunExecutor(
        _deps(store, conversation_store=_ConversationStore()),
        fire_identity=_failing_identity(ConnectionError("token service unavailable")),
        launch_dispatch=AsyncMock(),
    )
    await executor.fire(claimed.task, claimed.lease)

    [run] = _runs(store, claimed.task)
    assert (run.status, run.error_code) == ("failed", "owner_identity_unavailable")
    assert "tries again" not in run.error
    assert "no later run" in run.error
    assert store.get(claimed.task.id).state == "completed"


async def test_revoked_identity_of_a_deleted_owner_disables_the_task(store, monkeypatch) -> None:
    claimed = _claim(store)
    monkeypatch.setattr(fire_mod, "_owner_is_deleted", AsyncMock(return_value=True))
    finishes: list[tuple[str, str | None]] = []
    finish = claimed.lease.finish

    async def record_finish(status: str, **kwargs: Any) -> None:
        finishes.append((status, kwargs.get("error_code")))
        await finish(status, **kwargs)

    claimed.lease.finish = record_finish
    executor = ClaimedRunExecutor(
        _deps(store),
        fire_identity=_failing_identity(FireIdentityRevoked("owner removed")),
        launch_dispatch=AsyncMock(),
    )
    await executor.fire(claimed.task, claimed.lease)

    assert finishes == [("failed", "owner_deleted")]
    # The disabled task's finished history is purged with it.
    assert store.get(claimed.task.id) is None


@pytest.mark.parametrize(
    "outcome",
    [
        "bound",
        "failed_after_binding",
        "rolled_back_after_binding",
        "lost_its_host_after_launching",
        "bound_as_the_wait_ran_out",
        "still_binding_as_the_wait_ran_out",
        "tracker_failed",
        "raised",
    ],
)
async def test_managed_fire_hands_off_once_the_sandbox_host_is_bound(
    store, monkeypatch, outcome: str
) -> None:
    from omnigent.server.routes import sessions

    claimed = _claim(
        store,
        execution_target="managed_sandbox",
        host_id=None,
        workspace=None,
        max_retries=1,
    )
    calls: list[str] = []
    startup = FakeStartupInputs(calls)
    conversations = _ConversationStore()
    runner_started = asyncio.Event()
    launched_host_ids: list[str | None] = []

    async def launch(**kwargs: Any) -> None:
        calls.append("launch")
        session_id, tracker = kwargs["session_id"], kwargs["tracker"]
        launched_host_ids.append(kwargs["host_id"])
        if outcome == "raised":
            raise RuntimeError("allocation failed")
        if outcome == "tracker_failed":
            tracker.fail(session_id, "provider refused")
            # The launch gets to record its own failure only after the executor is done.
            await runner_started.wait()
            return
        if outcome == "still_binding_as_the_wait_ran_out":
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                # A cancelled launch can still be committing its binding.
                await runner_started.wait()
        conversations.hosts[session_id] = kwargs["host_id"]
        tracker.get(session_id).bound.set()
        if outcome == "rolled_back_after_binding":
            # The failed launch drops its new host before the executor reads the session.
            del conversations.hosts[session_id]
        if outcome == "lost_its_host_after_launching":
            # A launch that succeeds forgets its record; the session lost its host since.
            tracker.finish(session_id)
            del conversations.hosts[session_id]
            return
        if outcome not in ("bound", "bound_as_the_wait_ran_out"):
            # The runner launch fails before the executor records the handoff.
            tracker.fail(session_id, "harness not configured on the sandbox host")
            return
        # Startup is handed off before the runner connects.
        await runner_started.wait()
        tracker.finish(session_id)

    read_held, release_read = threading.Event(), threading.Event()
    read = conversations.get_conversation

    def read_held_once_bound(conversation_id: str) -> Any:
        if conversations.hosts and not read_held.is_set():
            # The executor's read of the bound session outlasts its registration wait,
            # while the bound host is free to take the saved prompt.
            read_held.set()
            assert release_read.wait(10)
        return read(conversation_id)

    wait_ran_out = outcome.endswith("as_the_wait_ran_out")
    if wait_ran_out:
        monkeypatch.setattr(conversations, "get_conversation", read_held_once_bound)
        monkeypatch.setattr(fire_mod, "_ABANDONED_LAUNCH_SETTLE_S", 0.05)

    renew = store.renew_starting_run

    def renew_noting_dispatch(*args: Any, **kwargs: Any) -> ScheduledTaskRun | None:
        if kwargs.get("dispatching"):
            calls.append("dispatch")
        return renew(*args, **kwargs)

    monkeypatch.setattr(sessions, "_run_managed_launch", AsyncMock(side_effect=launch))
    monkeypatch.setattr(store, "renew_starting_run", renew_noting_dispatch)
    executor = ClaimedRunExecutor(
        _deps(
            store,
            conversation_store=conversations,
            sandbox_config=_managed_sandbox_config(),
            managed_launches=ManagedLaunchTracker(),
            startup_inputs=startup,
        ),
        **({"registration_timeout_s": 0.2} if wait_ran_out else {}),
    )
    try:
        await asyncio.wait_for(executor.fire(claimed.task, claimed.lease), 10)
        runs = {run.trigger_key: run for run in _runs(store, claimed.task)}
        run = runs.pop(scheduled_trigger_key(claimed.task.next_run_at))
        failed_by_the_executor = [session for session, _ in startup.launch_failures]
    finally:
        runner_started.set()
        release_read.set()
        await _drain_managed_launches()

    # Recorded before the prompt is saved: from then on the sandbox's host can deliver it.
    assert calls == ["dispatch", "enqueue", "launch"]
    assert run.prompt_dispatch == "started"
    # The sandbox registers under the run's host ID, so its connection routes back here.
    assert launched_host_ids == [run.host_id]
    assert run.host_id == occurrence_host_id(claimed.task, scheduled_trigger_key(run.scheduled_at))
    if outcome == "bound":
        assert (run.status, run.conversation_id) == ("running", conversations.ids[0])
        assert startup.launch_failures == []
        # The session routes by the host id it launched under, from its first request.
        from omnigent.server.managed_hosts import REQUESTED_HOST_ID_LABEL_KEY

        labels = conversations.existing[conversations.ids[0]].labels
        assert labels[REQUESTED_HOST_ID_LABEL_KEY] == run.host_id
    else:
        # The failure stage: creating the sandbox, or starting its runner once bound.
        error_code, reason = {
            "failed_after_binding": ("runner_start_failed", "harness not configured"),
            "rolled_back_after_binding": ("runner_start_failed", "harness not configured"),
            "lost_its_host_after_launching": ("runner_start_failed", "before its host connected"),
            "bound_as_the_wait_ran_out": ("sandbox_registration_timeout", "did not register"),
            "still_binding_as_the_wait_ran_out": (
                "sandbox_registration_timeout",
                "did not register",
            ),
            "tracker_failed": ("sandbox_create_failed", "provider refused"),
            "raised": ("sandbox_create_failed", "allocation failed"),
        }[outcome]
        assert (run.status, run.error_code) == ("failed", error_code)
        assert reason in (run.error or "")
        # Once its host bound, the sandbox may have been given the saved prompt.
        assert bool(runs) == (error_code == "sandbox_create_failed")
        if runs:
            # The executor fails the saved prompt before it records the retry, which must
            # never find it waiting: the launch's own record can lag behind, or be lost.
            assert conversations.ids[0] in failed_by_the_executor


async def test_a_prompt_that_may_have_been_saved_for_a_sandbox_is_not_retried(store) -> None:
    claimed = _claim(
        store,
        execution_target="managed_sandbox",
        host_id=None,
        workspace=None,
        max_retries=1,
    )
    startup = FakeStartupInputs()
    startup.enqueue = AsyncMock(side_effect=RuntimeError("commit outcome unknown"))
    executor = ClaimedRunExecutor(
        _deps(
            store,
            conversation_store=_ConversationStore(),
            sandbox_config=_managed_sandbox_config(),
            managed_launches=ManagedLaunchTracker(),
            startup_inputs=startup,
        )
    )
    await executor.fire(claimed.task, claimed.lease)

    # A save that landed anyway would be delivered once a host binds to the session.
    [run] = _runs(store, claimed.task)
    assert (run.status, run.error_code) == ("failed", "launch_failed")


@pytest.mark.parametrize("hint_outcome", ["absent", "hint", "none", "empty", "raises", "blocked"])
async def test_sandbox_that_never_registers_is_abandoned_and_torn_down(
    store, monkeypatch, hint_outcome
) -> None:
    from omnigent.server import managed_hosts
    from omnigent.server.routes import sessions

    claimed = _claim(
        store,
        execution_target="managed_sandbox",
        host_id=None,
        workspace=None,
        max_retries=1,
    )
    host_id = claimed.lease.run.host_id
    terminate = AsyncMock()
    monkeypatch.setattr(managed_hosts, "terminate_managed_host", terminate)
    startup = FakeStartupInputs()
    cancelled = asyncio.Event()
    release_hint = threading.Event()
    event_loop_thread = threading.get_ident()
    hint_threads: list[int] = []
    # Only the deliberately blocked provider needs a shortened hint deadline.
    if hint_outcome == "blocked":
        monkeypatch.setattr(managed_hosts, "PROVIDER_RECOVERY_HINT_TIMEOUT_S", 0.01)

    def hint() -> str | None:
        hint_threads.append(threading.get_ident())
        if hint_outcome == "raises":
            raise RuntimeError("provider unavailable")
        if hint_outcome == "blocked":
            release_hint.wait()
        if hint_outcome == "empty":
            return ""
        return "Check provider sign-in and retry." if hint_outcome == "hint" else None

    async def launch(**kwargs: Any) -> None:
        state = kwargs["tracker"].get(kwargs["session_id"])
        if hint_outcome != "absent":
            state.host_online_failure_hint = hint
        try:
            await asyncio.Event().wait()  # Provisioning never finishes.
        except asyncio.CancelledError:
            cancelled.set()
            raise

    monkeypatch.setattr(sessions, "_run_managed_launch", AsyncMock(side_effect=launch))
    hosts = FakeHostStore({host_id: _FakeHost(host_id, "local", sandbox_provider="agent_sandbox")})
    executor = ClaimedRunExecutor(
        _deps(
            store,
            host_store=hosts,
            sandbox_config=_managed_sandbox_config(),
            managed_launches=ManagedLaunchTracker(),
            startup_inputs=startup,
        ),
        registration_timeout_s=0.2,
    )
    try:
        await asyncio.wait_for(executor.fire(claimed.task, claimed.lease), 10)
    finally:
        release_hint.set()
        await _drain_managed_launches()

    runs = {run.id: run for run in _runs(store, claimed.task)}
    run = runs.pop(claimed.lease.run.id)
    assert (run.status, run.error_code) == ("failed", "sandbox_registration_timeout")
    # Its launch ended with no host bound, so nothing took the saved prompt.
    assert [retry.status for retry in runs.values()] == ["scheduled"]
    assert cancelled.is_set()
    assert terminate.await_args.args[0] is hosts.hosts[host_id]
    # The saved prompt fails with the timeout first. The cancelled launch's later
    # attempt finds nothing pending, so a generic shutdown reason never shows.
    reason = "the sandbox did not register within 0.2 seconds"
    if hint_outcome == "hint":
        reason += " — Check provider sign-in and retry."
    assert startup.launch_failures[0][1] == reason
    assert run.error == reason
    assert len(hint_threads) == (0 if hint_outcome == "absent" else 1)
    assert event_loop_thread not in hint_threads


async def test_replacement_registration_timeout_preserves_provider_guidance(
    store, db_uri, monkeypatch
) -> None:
    from omnigent.server.routes import sessions
    from omnigent.server.routes._sessions.helpers import _provision_managed_sandbox
    from omnigent.stores.host_store import HostStore
    from tests.server.helpers import FakeSandboxLauncher
    from tests.server.test_managed_hosts import _injected_config

    claimed = _claim(
        store,
        execution_target="managed_sandbox",
        session_mode="continue",
        host_id=None,
        workspace=None,
    )
    host_id = claimed.lease.run.host_id
    hosts = HostStore(db_uri)
    loop = asyncio.get_running_loop()
    registration_timeout = asyncio.timeout(None)

    # Expire the registration timeout only after the fake has recorded the host start,
    # so the test always checks the timeout's outcome.
    def expire_registration(_invocation: Any) -> None:
        loop.call_soon_threadsafe(registration_timeout.reschedule, loop.time())

    fake = FakeSandboxLauncher(on_host_start=expire_registration)
    # Only this module's asyncio binding is replaced; the event loop and other
    # modules keep the real timeout.
    # This relies on fire.py's only asyncio.timeout call being the registration wait.
    monkeypatch.setattr(
        fire_mod,
        "asyncio",
        SimpleNamespace(**(vars(asyncio) | {"timeout": lambda _delay: registration_timeout})),
    )
    hosts.register_managed_host(
        host_id=host_id,
        name="durable-host",
        user_id=RESERVED_USER_LOCAL,
        token="old-token",
        token_expires_at=int(time.time()) + 3600,
        provider=fake.provider,
        sandbox_id="old-sandbox",
    )
    monkeypatch.setattr(
        fake, "host_online_failure_hint", lambda sandbox_id: f"Inspect logs for {sandbox_id}"
    )
    states = []

    async def launch(**kwargs: Any) -> None:
        states.append(kwargs["tracker"].get(kwargs["session_id"]))
        # Exercise provider selection and registration; no runner can start before binding.
        await _provision_managed_sandbox(
            session_id=kwargs["session_id"],
            owner=kwargs["owner"],
            sandbox_config=kwargs["sandbox_config"],
            repos=kwargs["repos"],
            tracker=kwargs["tracker"],
            host_store=kwargs["host_store"],
            relaunch_host=kwargs["relaunch_host"],
        )

    monkeypatch.setattr(sessions, "_run_managed_launch", launch)
    startup = FakeStartupInputs()
    executor = ClaimedRunExecutor(
        _deps(
            store,
            host_store=hosts,
            sandbox_config=_injected_config(fake),
            managed_launches=ManagedLaunchTracker(),
            startup_inputs=startup,
        ),
        registration_timeout_s=0.5,
    )
    try:
        await asyncio.wait_for(executor.fire(claimed.task, claimed.lease), budget(10))
    finally:
        await _drain_managed_launches()
    [run] = _runs(store, claimed.task)
    assert (run.status, run.error_code) == ("failed", "sandbox_registration_timeout")
    assert run.error == (
        "the sandbox did not register within 0.5 seconds — Inspect logs for sb-fake-1"
    )
    assert startup.launch_failures[0][1] == run.error
    assert states[0].host_online_failure_hint is None
    assert fake.host_starts[0].host_id == host_id
    assert fake.host_starts[0].host_name == "durable-host"
    assert fake.terminated == ["old-sandbox", "sb-fake-1"]
    assert hosts.get_host(host_id) is None


@pytest.mark.parametrize("same_server", [True, False])
@pytest.mark.parametrize("failed_launches", [1, 3])
async def test_the_run_after_an_unregistered_sandbox_starts_a_new_session(
    store, db_uri, monkeypatch, same_server, failed_launches
) -> None:
    """Retrying failed startups keeps one session and preserves each run's error."""
    from omnigent.server.routes import sessions

    claimed = _claim(
        store,
        execution_target="managed_sandbox",
        session_mode="continue",
        host_id=None,
        workspace=None,
    )
    conversations = SqlAlchemyConversationStore(db_uri)
    launched: list[str] = []

    async def launch(**kwargs: Any) -> None:
        session_id, tracker = kwargs["session_id"], kwargs["tracker"]
        launched.append(session_id)
        if len(launched) <= failed_launches:
            await asyncio.Event().wait()  # The sandbox never registers.
        conversations.set_host_id(session_id, kwargs["host_id"], workspace="/workspace")
        tracker.get(session_id).bound.set()
        tracker.finish(session_id)

    monkeypatch.setattr(sessions, "_run_managed_launch", AsyncMock(side_effect=launch))
    _bound_unstarted_session_waits(monkeypatch)
    tracker = ManagedLaunchTracker()
    leases = []
    try:
        for attempt in range(failed_launches + 1):
            lease = claimed.lease if attempt == 0 else _second_claim(store, claimed)
            leases.append(lease)
            if not same_server:
                tracker = ManagedLaunchTracker()
            executor = _unregistered_executor(
                store,
                conversations,
                tracker,
                registration_timeout_s=0.2 if attempt < failed_launches else 5,
            )
            await asyncio.wait_for(executor.fire(store.get(claimed.task.id), lease), 10)
            assert len(conversations.list_conversations().data) == 1
    finally:
        await _drain_managed_launches()

    replacement = store.get(claimed.task.id).session_id
    runs = {run.id: run for run in _runs(store, claimed.task)}
    assert [(runs[lease.run.id].status, runs[lease.run.id].error_code) for lease in leases] == [
        *[("failed", "sandbox_registration_timeout")] * failed_launches,
        ("running", None),
    ]
    assert replacement == launched[-1]
    assert len(set(launched)) == failed_launches + 1
    assert runs[leases[-1].run.id].conversation_id == replacement
    assert conversations.get_conversation(replacement).host_id == continued_sandbox_host_id(
        claimed.task.id, claimed.task.workspace_id
    )
    for session_id, lease in zip(launched[:-1], leases[:-1], strict=True):
        assert conversations.get_conversation(session_id) is None
        assert runs[lease.run.id].error == "the sandbox did not register within 0.2 seconds"


async def test_a_failed_cleanup_keeps_the_session_until_a_later_run_removes_it(
    store, db_uri, monkeypatch
) -> None:
    """A failed delete cannot lose the reference and create another abandoned session."""
    claimed = _claim(
        store,
        execution_target="managed_sandbox",
        session_mode="continue",
        host_id=None,
        workspace=None,
    )
    conversations = SqlAlchemyConversationStore(db_uri)
    abandoned = conversations.create_conversation(
        agent_id=claimed.task.agent_id,
        labels={
            fire_mod.SCHEDULED_TASK_ORIGIN_LABEL_KEY: claimed.task.id,
            STARTUP_LABEL: "failed",
        },
    )
    store.adopt_session(claimed.task.id, abandoned.id, snapshot=claimed.task)
    delete = conversations.delete_conversation

    async def unavailable(conversation_id: str) -> bool:
        raise OSError("session storage unavailable")

    # The external session backend can be unavailable independently of task persistence.
    monkeypatch.setattr(conversations, "delete_conversation", unavailable)
    executor = ClaimedRunExecutor(_deps(store, conversation_store=conversations))
    await executor.fire(store.get(claimed.task.id), claimed.lease)

    assert store.get(claimed.task.id).session_id == abandoned.id
    assert [conv.id for conv in conversations.list_conversations().data] == [abandoned.id]
    [failed] = _runs(store, claimed.task)
    assert (failed.status, failed.error_code) == ("failed", "session_cleanup_failed")

    monkeypatch.setattr(conversations, "delete_conversation", delete)
    launched = []

    async def dispatch(conv: Any, task: ScheduledTask) -> None:
        launched.append(conv.id)

    retry = ClaimedRunExecutor(
        _deps(
            store,
            conversation_store=conversations,
            sandbox_config=_managed_sandbox_config(),
            startup_inputs=FakeStartupInputs(),
        ),
        launch_dispatch=dispatch,
    )
    await retry.fire(store.get(claimed.task.id), _second_claim(store, claimed))
    assert conversations.get_conversation(abandoned.id) is None
    assert launched == [store.get(claimed.task.id).session_id]
    assert len(conversations.list_conversations().data) == 1


async def test_a_run_during_an_unregistered_sandboxs_teardown_keeps_the_session(
    store, db_uri, monkeypatch
) -> None:
    """A replica without the abandoned launch must not start a sandbox under its host
    until the run tearing that sandbox down finishes."""
    from omnigent.server.routes import sessions

    claimed = _claim(
        store,
        execution_target="managed_sandbox",
        session_mode="continue",
        host_id=None,
        workspace=None,
    )
    second = _second_claim(store, claimed)
    conversations = SqlAlchemyConversationStore(db_uri)
    launched: list[str] = []

    async def launch(**kwargs: Any) -> None:
        launched.append(kwargs["session_id"])
        await asyncio.Event().wait()

    monkeypatch.setattr(sessions, "_run_managed_launch", AsyncMock(side_effect=launch))
    _bound_unstarted_session_waits(monkeypatch)
    tearing_down, torn_down = asyncio.Event(), asyncio.Event()
    terminate = fire_mod._terminate_run_sandbox

    async def slow_teardown(*args: Any) -> None:
        if not tearing_down.is_set():
            tearing_down.set()
            await torn_down.wait()
        await terminate(*args)

    monkeypatch.setattr(fire_mod, "_terminate_run_sandbox", slow_teardown)
    tracker = ManagedLaunchTracker()

    first = asyncio.create_task(
        _unregistered_executor(store, conversations, tracker).fire(claimed.task, claimed.lease)
    )
    try:
        await asyncio.wait_for(tearing_down.wait(), 10)
        unstarted = store.get(claimed.task.id)
        assert conversations.get_conversation(unstarted.session_id).labels[STARTUP_LABEL] == (
            "failed"
        )
        # Requests waiting on the abandoned launch settle only once its sandbox is gone.
        abandoned = tracker.get(unstarted.session_id)
        assert abandoned is not None
        assert not abandoned.settled.is_set()
        await asyncio.wait_for(
            _unregistered_executor(store, conversations, ManagedLaunchTracker()).fire(
                unstarted, second
            ),
            10,
        )
        torn_down.set()
        await asyncio.wait_for(first, 10)
    finally:
        torn_down.set()
        await _drain_managed_launches()

    # The overlapping run fails on the session instead; the run after it replaces it.
    runs = {run.id: run for run in _runs(store, claimed.task)}
    assert [
        (run.status, run.error_code, run.conversation_id)
        for run in (runs[claimed.lease.run.id], runs[second.run.id])
    ] == [
        ("failed", "sandbox_registration_timeout", unstarted.session_id),
        ("failed", "launch_failed", unstarted.session_id),
    ]
    assert store.get(claimed.task.id).session_id == unstarted.session_id
    assert launched == [unstarted.session_id]
    assert abandoned.settled.is_set()
    assert abandoned.error == runs[claimed.lease.run.id].error


async def test_an_unregistered_sandbox_whose_teardown_fails_still_settles_its_launch(
    store, db_uri, monkeypatch
) -> None:
    """Requests waiting on the abandoned launch get its failure even when teardown
    raises, and the run stays for recovery to fail once its lease expires."""
    from omnigent.server.routes import sessions

    claimed = _claim(
        store,
        execution_target="managed_sandbox",
        session_mode="continue",
        host_id=None,
        workspace=None,
    )
    conversations = SqlAlchemyConversationStore(db_uri)

    async def launch(**kwargs: Any) -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(sessions, "_run_managed_launch", AsyncMock(side_effect=launch))
    monkeypatch.setattr(
        fire_mod, "_terminate_run_sandbox", AsyncMock(side_effect=RuntimeError("provider down"))
    )
    tracker = ManagedLaunchTracker()
    executor = _unregistered_executor(store, conversations, tracker)
    try:
        with pytest.raises(RuntimeError, match="provider down"):
            await asyncio.wait_for(executor.fire(claimed.task, claimed.lease), 10)
    finally:
        await _drain_managed_launches()

    unstarted = store.get(claimed.task.id).session_id
    abandoned = tracker.get(unstarted)
    assert abandoned is not None
    assert abandoned.settled.is_set()
    assert abandoned.error == "the sandbox did not register within 0.2 seconds"
    run = next(run for run in _runs(store, claimed.task) if run.id == claimed.lease.run.id)
    assert (run.status, run.conversation_id) == ("starting", unstarted)
    assert await executor.recover(run) == "unsent"


def _bound_unstarted_session_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    """Bound the waits a run continuing an unstarted session makes."""
    from omnigent.server import managed_hosts

    monkeypatch.setattr(managed_hosts, "MANAGED_LAUNCH_RENDEZVOUS_TIMEOUT_S", 0.5)
    monkeypatch.setattr(fire_mod, "_LAUNCH_START_WAIT_S", 0.5)


def _unregistered_executor(
    store: SqlAlchemyScheduledTaskStore,
    conversations: SqlAlchemyConversationStore,
    tracker: ManagedLaunchTracker,
    registration_timeout_s: float = 0.2,
) -> ClaimedRunExecutor:
    """An executor that abandons a sandbox not registered within *registration_timeout_s*."""
    from omnigent.server.startup_inputs import ManagedStartupInputs

    return ClaimedRunExecutor(
        _deps(
            store,
            conversation_store=conversations,
            sandbox_config=_managed_sandbox_config(),
            managed_launches=tracker,
            startup_inputs=ManagedStartupInputs(conversations, None),
        ),
        registration_timeout_s=registration_timeout_s,
    )


async def test_lost_lease_during_the_binding_wait_leaves_the_launch_running(
    store, monkeypatch
) -> None:
    from omnigent.server.routes import sessions

    claimed = _claim(store, execution_target="managed_sandbox", host_id=None, workspace=None)
    conversations = _ConversationStore()
    provisioning = asyncio.Event()
    provisioned = asyncio.Event()
    bound: list[str] = []

    async def launch(**kwargs: Any) -> None:
        provisioning.set()
        await provisioned.wait()
        conversations.hosts[kwargs["session_id"]] = kwargs["host_id"]
        bound.append(kwargs["session_id"])
        kwargs["tracker"].finish(kwargs["session_id"])

    monkeypatch.setattr(sessions, "_run_managed_launch", AsyncMock(side_effect=launch))
    executor = ClaimedRunExecutor(
        _deps(
            store,
            conversation_store=conversations,
            sandbox_config=_managed_sandbox_config(),
            managed_launches=ManagedLaunchTracker(),
            startup_inputs=FakeStartupInputs(),
        )
    )
    startup = asyncio.create_task(executor.fire(claimed.task, claimed.lease))
    try:
        await asyncio.wait_for(provisioning.wait(), 10)
        # The scheduler cancels local startup when its lease is lost.
        startup.cancel()
        with pytest.raises(asyncio.CancelledError):
            await startup
        provisioned.set()
    finally:
        provisioned.set()
        await _drain_managed_launches()

    # The launch finished binding on its own; recovery decides the run.
    assert bound == conversations.ids
    assert _runs(store, claimed.task)[0].status == "starting"


# ── Recovering an interrupted startup ────────────────────────────────────────


@dataclass
class _Item:
    status: str


def _item(type: str, role: str | None = None) -> Any:
    return SimpleNamespace(type=type, data=SimpleNamespace(role=role))


# Transcript items, newest first, as recovery reads them.
_RUNNER_STARTED = _item("resource_event")
_PROMPT = _item("message", "user")
_REPLY = _item("message", "assistant")
_TOOL_CALL = _item("function_call")


@dataclass
class _RecoveryConversationStore:
    """Serves one saved session's state for recovery to inspect."""

    conversation: _FakeConversation | None
    live_status: str | None = None
    items: list[object] = field(default_factory=list)
    pending: list[_Item] = field(default_factory=list)

    def get_conversation(self, conversation_id: str) -> Any:
        if self.conversation is None:
            return None
        return SimpleNamespace(
            id=self.conversation.id,
            host_id=self.conversation.host_id,
            labels=self.conversation.labels,
            live_status=self.live_status,
        )

    def clear_host_binding(
        self, conversation_id: str, *, return_conversation: bool = True, **kwargs: Any
    ) -> _FakeConversation | None:
        if self.conversation and self.conversation.host_id == kwargs["expected_host_id"]:
            self.conversation.host_id = None
        return self.conversation if return_conversation else None

    def list_items(
        self, conversation_id: str, limit: int = 100, order: str = "asc", **_: Any
    ) -> Any:
        assert order == "desc"
        return SimpleNamespace(data=self.items[:limit])

    def list_pending_inputs(self, conversation_id: str) -> list[_Item]:
        return self.pending


def _expired_run(
    task: ScheduledTask,
    *,
    conversation_id: str | None = _CONV_ID,
    prompt_dispatch: str | None = "not_started",
) -> ScheduledTaskRun:
    """An interrupted startup; by default one whose dispatch never began."""
    expired_at = int(time.time()) - 1
    trigger_key = scheduled_trigger_key(expired_at - 120)
    return ScheduledTaskRun(
        id=uuid.uuid4().hex,
        scheduled_task_id=task.id,
        status="starting",
        scheduled_at=expired_at - 120,
        conversation_id=conversation_id,
        trigger_key=trigger_key,
        host_id=occurrence_host_id(task, trigger_key),
        lease_expires_at=expired_at,
        prompt_dispatch=prompt_dispatch,
    )


def _saved_task(store: SqlAlchemyScheduledTaskStore, **kwargs: Any) -> ScheduledTask:
    if kwargs.get("execution_target") != "managed_sandbox":
        kwargs.setdefault("workspace", "/repo")
        kwargs.setdefault("host_id", _HOST_ID)
    user_id = kwargs.pop("user_id", None)
    task = store.create(
        uuid.uuid4().hex,
        "nightly",
        "do the thing",
        "FREQ=HOURLY",
        user_id,
        _AGENT_ID,
        "UTC",
        **kwargs,
    )
    return store.get(task.id)


@pytest.mark.parametrize("conversation_id", [None, _CONV_ID], ids=["no-session", "session"])
@pytest.mark.parametrize(
    ("prompt_dispatch", "expected"),
    [
        ("not_started", "unsent"),
        # A harness that writes its own transcript shows nothing of a prompt it has.
        ("started", "failed"),
        # Claimed by a release that records no dispatch, so nothing is proven.
        (None, "failed"),
    ],
)
async def test_recovery_takes_a_startup_as_unsent_only_if_its_dispatch_never_began(
    store, conversation_id, prompt_dispatch, expected
) -> None:
    task = _saved_task(store)
    conversations = _RecoveryConversationStore(
        _FakeConversation(id=_CONV_ID, agent_id=_AGENT_ID, host_id=_HOST_ID),
        live_status="idle",
        items=[_RUNNER_STARTED],
    )
    executor = ClaimedRunExecutor(_deps(store, conversation_store=conversations))
    run = _expired_run(task, conversation_id=conversation_id, prompt_dispatch=prompt_dispatch)

    assert await executor.recover(run) == expected


@pytest.mark.parametrize(
    ("items", "live_status", "expected"),
    [
        ([], None, "unsent"),
        # The runner connected but never got the prompt.
        ([_RUNNER_STARTED], "idle", "unsent"),
        ([_PROMPT, _RUNNER_STARTED], None, "running"),
        ([_PROMPT, _RUNNER_STARTED], "running", "running"),
        ([], "waiting", "running"),
        # Saved but never run: the replica died as it sent the prompt.
        ([_PROMPT, _RUNNER_STARTED], "idle", "running"),
        ([_REPLY, _PROMPT, _RUNNER_STARTED], "idle", "succeeded"),
        ([_RUNNER_STARTED, _REPLY, _PROMPT], "idle", "succeeded"),
        ([_TOOL_CALL, _REPLY, _PROMPT], "idle", "running"),
        # The agent got the prompt before the session failed, so a retry would run it twice.
        ([_PROMPT], "failed", "failed"),
    ],
)
async def test_recovery_decides_a_connected_host_run_from_its_session(
    store, items, live_status, expected
) -> None:
    task = _saved_task(store)
    conversations = _RecoveryConversationStore(
        _FakeConversation(id=_CONV_ID, agent_id=_AGENT_ID, host_id=_HOST_ID),
        live_status=live_status,
        items=items,
    )
    executor = ClaimedRunExecutor(_deps(store, conversation_store=conversations))

    assert await executor.recover(_expired_run(task)) == expected


@pytest.mark.parametrize("start", ["due", "run_now", "event"])
@pytest.mark.parametrize("session_mode", ["new", "continue"])
async def test_a_team_task_is_claimed_and_its_run_refused_before_any_launch(
    store, monkeypatch, session_mode, start
) -> None:
    """Claim team runs normally, then refuse before owner/session/host work; recovery must
    not retry them."""
    from omnigent.server.scheduled import session_triggers
    from omnigent.server.scheduled.schedule import event_trigger_key

    creator = "creator@example.test"
    if start == "event":
        task = store.create(
            uuid.uuid4().hex,
            "watcher",
            "Review the finished session.",
            session_triggers.EVENT_TRIGGER_RULE,
            creator,
            _AGENT_ID,
            "UTC",
            workspace="/repo",
            host_id=_HOST_ID,
            trigger_config={"provider": "omnigent", "events": ["turn.completed"]},
            owner_team="team-a",
            session_mode=session_mode,
        )
        key = event_trigger_key("omnigent", "s1:turn.completed:resp_1")
        recorded = store.record_event_run(
            task, now=1_000, trigger_key=key, host_id=_HOST_ID, max_runs_per_minute=10
        )
        assert recorded == "recorded"
        clock = FakeClock(1_001)
    else:
        task = _saved_task(store, user_id=creator, owner_team="team-a", session_mode=session_mode)
        # Run now starts before the task's next occurrence is due.
        clock = FakeClock(task.next_run_at - (60 if start == "run_now" else 0))
    conversations = _ConversationStore()
    hosts = FakeHostStore()
    dispatch = AsyncMock()
    entered: list[str] = []

    @contextlib.asynccontextmanager
    async def owner_identity(fired: ScheduledTask) -> AsyncIterator[None]:
        entered.append(fired.id)
        yield

    rendered: list[Any] = []
    monkeypatch.setattr(
        session_triggers, "render_events_prompt", lambda *args, **kwargs: rendered.append(args)
    )

    executor = ClaimedRunExecutor(
        _deps(
            store,
            conversation_store=conversations,
            host_store=hosts,
            # The creator is gone, so even an owner check would disable the task.
            permission_store=FakePermissionStore(users=set()),
        ),
        fire_identity=owner_identity,
        launch_dispatch=dispatch,
    )
    scheduler = PersistentTaskScheduler(store, executor.fire, executor.recover, now=clock.now)
    session_triggers.configure(store, conversations, None, is_enabled=lambda: True)
    try:
        if start == "run_now":
            assert await scheduler.run_now(task) is not None
        await scheduler.poll_once()
        await _drain(scheduler)
    finally:
        session_triggers.configure(None)

    assert getattr(store.get(task.id), "state", None) == "active"
    [run] = _runs(store, task)
    assert (run.status, run.error_code, run.error, run.conversation_id) == (
        "failed",
        "team_execution_unavailable",
        "Team execution is not available yet.",
        None,
    )
    assert (entered, rendered) == ([], [])
    assert (conversations.ids, hosts.reads) == ([], 0)
    dispatch.assert_not_awaited()
    # A personal task's interrupted startup that never sent its prompt is retried.
    recovering = _RecoveryConversationStore(
        _FakeConversation(id=_CONV_ID, agent_id=_AGENT_ID, host_id=_HOST_ID),
        live_status="idle",
        items=[_RUNNER_STARTED],
    )
    recovery = ClaimedRunExecutor(_deps(store, conversation_store=recovering))
    assert await recovery.recover(_expired_run(_saved_task(store))) == "unsent"
    assert await recovery.recover(_expired_run(task)) == "failed"


def test_a_continue_tasks_runs_share_one_sandbox_identity() -> None:
    """Every sandbox run of the task routes by the task's own host id, not its workspace."""
    connected = ScheduledTask(
        id=uuid.uuid4().hex,
        name="n",
        prompt="p",
        rrule="FREQ=HOURLY",
        user_id=None,
        agent_id=_AGENT_ID,
        timezone="UTC",
        created_at=0,
        host_id=_HOST_ID,
        session_mode="continue",
        session_id=_CONV_ID,
    )
    managed = replace(connected, host_id=None, execution_target="managed_sandbox")
    scheduled, manual = scheduled_trigger_key(1_800_000_000), manual_trigger_key()
    own = continued_sandbox_host_id(managed.id, managed.workspace_id)

    assert occurrence_host_id(connected, scheduled) == _HOST_ID
    # The first run, before a session exists, and every later one.
    assert {
        occurrence_host_id(managed, scheduled),
        occurrence_host_id(managed, manual),
        occurrence_host_id(replace(managed, session_id=None), scheduled),
    } == {own}
    assert host_ownership_key(managed.workspace_id, own) != str(managed.workspace_id)
    # A task that starts a new session per run gets a fresh sandbox per occurrence.
    fresh = occurrence_host_id(replace(managed, session_mode="new", session_id=None), scheduled)
    assert fresh is not None and fresh != own


@pytest.mark.parametrize("owned", [True, False])
async def test_a_reminder_wakes_the_sandbox_its_session_runs_in(store, monkeypatch, owned) -> None:
    """The run goes to the session's own sandbox and wakes it as a message would."""
    from omnigent.server.routes import sessions

    sandbox = uuid.uuid5(uuid.NAMESPACE_DNS, "session sandbox").hex
    claimed = _claim(
        store,
        one_time=True,
        kind="reminder",
        execution_target="managed_sandbox",
        host_id=sandbox,
        workspace=None,
        session_mode="continue",
        session_id=_CONV_ID,
    )
    assert claimed.lease.run.host_id == sandbox
    conversations = _ConversationStore()
    # The session cloned a repository the reminder doesn't name; it still runs there.
    conversations.existing[_CONV_ID] = _FakeConversation(
        id=_CONV_ID,
        agent_id=_AGENT_ID,
        host_id=sandbox,
        workspace="/sandbox/ws",
        labels=fire_mod.managed_repo_labels(["https://github.com/example/repo"]),
    )
    permissions = FakePermissionStore()
    if not owned:
        permissions.unowned.add(_CONV_ID)
    woken: list[tuple[str | None, bool]] = []

    async def connect(*, conv: Any, unattended: bool = False, **_: Any) -> tuple[object, Any]:
        # Stands in for the runner wake ladder; this test checks only what reaches it.
        woken.append((conv.host_id, unattended))
        return object(), conv

    monkeypatch.setattr(sessions, "ensure_runner_connected", connect)
    send = AsyncMock()
    monkeypatch.setattr(fire_mod, "_send_prompt", send)
    launch = AsyncMock()
    monkeypatch.setattr(sessions, "_run_managed_launch", launch)
    executor = ClaimedRunExecutor(
        _deps(
            store,
            conversation_store=conversations,
            permission_store=permissions,
            host_store=FakeHostStore(
                {sandbox: _FakeHost(sandbox, "local", sandbox_provider="agent_sandbox")}
            ),
            sandbox_config=_managed_sandbox_config(),
            managed_launches=ManagedLaunchTracker(),
            startup_inputs=FakeStartupInputs(),
        )
    )
    await executor.fire(claimed.task, claimed.lease)

    [run] = _runs(store, claimed.task)
    launch.assert_not_awaited()
    assert conversations.created == []
    if not owned:
        assert (run.status, run.error_code) == ("failed", "continued_session_forbidden")
        assert woken == []
        send.assert_not_awaited()
        return
    assert (run.status, run.conversation_id) == ("succeeded", _CONV_ID)
    assert woken == [(sandbox, True)]
    send.assert_awaited_once()


async def test_recovery_fails_a_continued_run_that_never_recorded_its_session(store) -> None:
    """A continued run attaches its session only once its prompt is delivered; never resent."""
    task = _saved_task(store, session_mode="continue", session_id=_CONV_ID)
    run = _expired_run(task, conversation_id=None, prompt_dispatch="started")
    assert run.host_id == _HOST_ID
    executor = ClaimedRunExecutor(_deps(store))

    # So no session on the run doesn't show the prompt was never sent.
    assert await executor.recover(run) == "failed"


async def test_recovery_fails_a_joined_sandbox_run_whose_prompt_was_never_sent(store) -> None:
    """A session that joined the task's sandbox gets no saved prompt, so with nothing
    pending and nothing in its transcript, the prompt was never sent."""
    task = _saved_task(store, execution_target="managed_sandbox", session_mode="continue")
    run = _expired_run(task)
    conversations = _RecoveryConversationStore(
        _FakeConversation(id=_CONV_ID, agent_id=_AGENT_ID, host_id=run.host_id),
        live_status="idle",
    )
    executor = ClaimedRunExecutor(
        _deps(
            store,
            conversation_store=conversations,
            host_store=FakeHostStore(
                {run.host_id: _FakeHost(run.host_id, "local", sandbox_provider="agent_sandbox")}
            ),
        )
    )

    assert await executor.recover(run) == "unsent"


def _sandbox_hosts(task: ScheduledTask, run: ScheduledTaskRun, provider: str | None) -> Any:
    return FakeHostStore({run.host_id: _FakeHost(run.host_id, "local", sandbox_provider=provider)})


@pytest.mark.parametrize(
    ("pending", "items", "live_status", "expected"),
    [
        ([_Item("in_progress")], [], None, "running"),
        ([_Item("incomplete")], [], "running", "running"),
        ([], [_PROMPT], "running", "running"),
        ([], [_PROMPT], "idle", "running"),
        ([], [_REPLY, _PROMPT], "idle", "succeeded"),
        ([], [_PROMPT], "failed", "failed"),
    ],
)
@pytest.mark.parametrize("session_mode", ["new", "continue"])
async def test_recovery_keeps_a_bound_managed_run_and_reads_its_turn(
    store, monkeypatch, pending, items, live_status, expected, session_mode
) -> None:
    from omnigent.server import managed_hosts

    terminate = AsyncMock()
    monkeypatch.setattr(managed_hosts, "terminate_managed_host", terminate)
    # A continue task's first run uses the task's sandbox host, not the occurrence's.
    task = _saved_task(store, execution_target="managed_sandbox", session_mode=session_mode)
    run = _expired_run(task)
    conversations = _RecoveryConversationStore(
        _FakeConversation(id=_CONV_ID, agent_id=_AGENT_ID, host_id=run.host_id),
        live_status=live_status,
        items=items,
        pending=pending,
    )
    executor = ClaimedRunExecutor(
        _deps(
            store,
            conversation_store=conversations,
            host_store=_sandbox_hosts(task, run, "agent_sandbox"),
        )
    )

    assert await executor.recover(run) == expected
    terminate.assert_not_awaited()


async def test_recovery_waits_while_this_server_still_provisions_the_sandbox(store) -> None:
    task = _saved_task(store, execution_target="managed_sandbox")
    tracker = ManagedLaunchTracker()
    tracker.begin(_CONV_ID)
    conversations = _RecoveryConversationStore(_FakeConversation(id=_CONV_ID, agent_id=_AGENT_ID))
    executor = ClaimedRunExecutor(
        _deps(store, conversation_store=conversations, managed_launches=tracker)
    )

    assert await executor.recover(_expired_run(task)) is None


@pytest.mark.parametrize("provider", ["agent_sandbox", None])
@pytest.mark.parametrize(
    ("prompt_dispatch", "expected"),
    [
        # The executor stopped before it saved the prompt.
        ("not_started", "unsent"),
        # Another server ran the launch: its host may have bound and been dropped again.
        ("started", "failed"),
    ],
)
async def test_recovery_cleans_up_an_unbound_managed_run(
    store, monkeypatch, provider, prompt_dispatch, expected
) -> None:
    from omnigent.server import managed_hosts

    terminate = AsyncMock()
    monkeypatch.setattr(managed_hosts, "terminate_managed_host", terminate)
    task = _saved_task(store, execution_target="managed_sandbox")
    run = _expired_run(task, prompt_dispatch=prompt_dispatch)
    startup = FakeStartupInputs()
    hosts = _sandbox_hosts(task, run, provider)
    conversations = _RecoveryConversationStore(
        _FakeConversation(id=_CONV_ID, agent_id=_AGENT_ID, labels={STARTUP_LABEL: "pending"})
    )
    executor = ClaimedRunExecutor(
        _deps(
            store,
            conversation_store=conversations,
            host_store=hosts,
            managed_launches=ManagedLaunchTracker(),
            startup_inputs=startup,
        )
    )

    assert await executor.recover(run) == expected
    assert [session for session, _ in startup.launch_failures] == [_CONV_ID]
    # Only a server-managed sandbox is torn down, never a user's own host.
    if provider is None:
        terminate.assert_not_awaited()
    else:
        assert terminate.await_args.args[0] is hosts.hosts[run.host_id]


@pytest.mark.parametrize("prompt_dispatch", ["started", None])
@pytest.mark.parametrize(
    "seen", ["bound on this server", "prompt in the transcript", "prompt awaiting its echo"]
)
async def test_recovery_cannot_rule_out_a_send_once_the_launch_bound_its_host(
    store, seen, prompt_dispatch
) -> None:
    """A launch that fails after binding drops its new host, so the session shows none."""
    task = _saved_task(store, execution_target="managed_sandbox")
    run = _expired_run(task, prompt_dispatch=prompt_dispatch)
    tracker = ManagedLaunchTracker()
    items, pending = [], []
    if seen == "bound on this server":
        tracker.begin(_CONV_ID)
        tracker.get(_CONV_ID).scheduled_run_id = run.id
        tracker.get(_CONV_ID).bound.set()
        tracker.fail(_CONV_ID, "harness not configured on the sandbox host")
    elif seen == "prompt in the transcript":
        # Another server ran the launch, so only the session can show what happened.
        items = [_PROMPT]
    else:
        # A native harness took the prompt, which is not in the transcript until echoed.
        pending = [_Item("incomplete")]
    executor = ClaimedRunExecutor(
        _deps(
            store,
            conversation_store=_RecoveryConversationStore(
                _FakeConversation(
                    id=_CONV_ID, agent_id=_AGENT_ID, labels={STARTUP_LABEL: "pending"}
                ),
                items=items,
                pending=pending,
            ),
            host_store=_sandbox_hosts(task, run, None),
            managed_launches=tracker,
            startup_inputs=FakeStartupInputs(),
        )
    )

    assert await executor.recover(run) == "failed"


async def test_recovery_cleans_up_the_sandbox_of_a_deleted_session(store, monkeypatch) -> None:
    from omnigent.server import managed_hosts

    terminate = AsyncMock()
    monkeypatch.setattr(managed_hosts, "terminate_managed_host", terminate)
    task = _saved_task(store, execution_target="managed_sandbox")
    run = _expired_run(task)
    executor = ClaimedRunExecutor(
        _deps(
            store,
            conversation_store=_RecoveryConversationStore(None),
            host_store=_sandbox_hosts(task, run, "agent_sandbox"),
        )
    )

    assert await executor.recover(run) == "failed"
    terminate.assert_awaited_once()


@pytest.mark.parametrize(
    ("sandbox", "state"),
    [
        ("task", "session deleted"),
        ("task", "launch failed"),
        ("task", "launch abandoned"),
        # A reminder in a sandbox session runs in the session's sandbox.
        ("session", "session deleted"),
        ("session", "launch failed"),
    ],
)
async def test_recovery_never_tears_down_a_continue_tasks_shared_sandbox(
    store, monkeypatch, sandbox, state
) -> None:
    """Another session of the task, such as one started after a reset, may be using it,
    and the sandbox a reminder joined is its session's."""
    from omnigent.server import managed_hosts

    terminate = AsyncMock()
    monkeypatch.setattr(managed_hosts, "terminate_managed_host", terminate)
    if sandbox == "task":
        task = _saved_task(store, execution_target="managed_sandbox", session_mode="continue")
        host_id = continued_sandbox_host_id(task.id, task.workspace_id)
        bound = None
    else:
        host_id = bound = uuid.uuid5(uuid.NAMESPACE_DNS, "session sandbox").hex
        created = store.create(
            uuid.uuid4().hex,
            "Reminder: check CI",
            "check CI",
            "FREQ=HOURLY;COUNT=1",
            None,
            _AGENT_ID,
            "UTC",
            execution_target="managed_sandbox",
            host_id=host_id,
            session_mode="continue",
            session_id=_CONV_ID,
            kind="reminder",
        )
        task = store.get(created.id)
    run = _expired_run(task, prompt_dispatch="started")
    assert run.host_id == host_id
    label = {"launch failed": "failed", "launch abandoned": "pending"}.get(state)
    conversations = _RecoveryConversationStore(
        None
        if state == "session deleted"
        else _FakeConversation(
            id=_CONV_ID, agent_id=_AGENT_ID, host_id=bound, labels={STARTUP_LABEL: label}
        )
    )
    executor = ClaimedRunExecutor(
        _deps(
            store,
            conversation_store=conversations,
            host_store=_sandbox_hosts(task, run, "agent_sandbox"),
            sandbox_config=_draining_sandbox_config(0),
            managed_launches=ManagedLaunchTracker(),
            startup_inputs=FakeStartupInputs(),
        )
    )

    # Only a launch this server saw end unbound proves the prompt was not delivered: a
    # deleted session shows nothing, and a launch another server ran or recorded as
    # failed could have bound its host first.
    assert await executor.recover(run) == "failed"
    terminate.assert_not_awaited()
    assert conversations.conversation is None or conversations.conversation.host_id == bound


def _draining_sandbox_config(shutdown_drain_s: float) -> Any:
    from omnigent.server.managed_hosts import ManagedSandboxConfig, ManagedSandboxDeployment

    return ManagedSandboxDeployment.single(
        ManagedSandboxConfig(
            server_url="https://server.example.com",
            launcher_factory=lambda: pytest.fail("recovery never launches a sandbox"),
            token_ttl_s=90000,
        ),
        shutdown_drain_s=shutdown_drain_s,
    )


@pytest.mark.parametrize(
    ("launch", "expected"),
    [
        ("never bound", "unsent"),
        # A runner that failed to start after its host bound may have taken the prompt.
        ("bound", "failed"),
        # Another server recorded the failure, so nothing here shows when it failed.
        ("unknown", "failed"),
        # The run's launch bound and delivered. A later launch of the session then failed
        # with no host, and its record is the one the tracker has now.
        ("replaced", "failed"),
    ],
)
async def test_recovery_fails_a_failed_managed_launch_and_tears_down_its_sandbox(
    store, monkeypatch, launch, expected
) -> None:
    from omnigent.server import managed_hosts

    terminate = AsyncMock()
    monkeypatch.setattr(managed_hosts, "terminate_managed_host", terminate)
    task = _saved_task(store, execution_target="managed_sandbox")
    run = _expired_run(task)
    tracker = ManagedLaunchTracker()
    if launch != "unknown":
        tracker.begin(_CONV_ID)
        tracker.get(_CONV_ID).scheduled_run_id = run.id
        if launch != "never bound":
            tracker.get(_CONV_ID).bound.set()
        if launch == "replaced":
            tracker.finish(_CONV_ID)
            tracker.begin(_CONV_ID)
        tracker.fail(_CONV_ID, "harness not configured on the sandbox host")
    # Still inside another replica's shutdown drain: a known failure doesn't wait it out.
    clock = FakeClock(run.lease_expires_at + 1)
    # The sandbox bound after its prompt had already failed, so it can never deliver it.
    conversations = _RecoveryConversationStore(
        _FakeConversation(
            id=_CONV_ID, agent_id=_AGENT_ID, host_id=run.host_id, labels={STARTUP_LABEL: "failed"}
        )
    )
    startup = FakeStartupInputs()
    hosts = _sandbox_hosts(task, run, "agent_sandbox")
    executor = ClaimedRunExecutor(
        _deps(
            store,
            conversation_store=conversations,
            host_store=hosts,
            sandbox_config=_draining_sandbox_config(30),
            managed_launches=tracker,
            startup_inputs=startup,
        ),
        now=clock.now,
    )

    assert await executor.recover(run) == expected
    assert startup.launch_failures == []
    assert conversations.conversation.host_id is None
    assert terminate.await_args.args[0] is hosts.hosts[run.host_id]


@pytest.mark.parametrize(
    ("launch", "never_bound"),
    [
        ("unbound", True),
        ("bound", False),
        # A binding is recorded on the session's current launch, which is no longer this one.
        ("replaced", False),
        # A launch that succeeds is forgotten.
        ("finished", False),
        ("unknown", False),
    ],
)
async def test_only_a_runs_own_current_launch_shows_that_its_host_never_bound(
    launch, never_bound
) -> None:
    tracker = ManagedLaunchTracker()
    tracker.begin(_CONV_ID)
    own = tracker.get(_CONV_ID)
    if launch == "bound":
        own.bound.set()
    elif launch == "replaced":
        tracker.begin(_CONV_ID)
    elif launch == "finished":
        tracker.finish(_CONV_ID)
    elif launch == "unknown":
        own = None

    assert fire_mod._never_bound(tracker, _CONV_ID, own) is never_bound
    code = fire_mod._launch_error_code(tracker, _CONV_ID, own, fire_mod._STAGED_LAUNCH_ERRORS)
    assert (code == fire_mod._STAGED_LAUNCH_ERRORS.before_binding) is never_bound


@pytest.mark.parametrize(("failed_by", "expected"), [("move", "failed"), ("create", "unsent")])
async def test_recovery_cannot_rule_out_a_send_before_a_failed_move(
    store, failed_by, expected
) -> None:
    """A session a failed move left behind ran before the move, unlike a failed create."""
    from omnigent.server.startup_inputs import STARTUP_SETTLED_BY_LABEL

    task = _saved_task(store, execution_target="managed_sandbox", session_mode="continue")
    run = _expired_run(task, prompt_dispatch="started")
    labels = {STARTUP_LABEL: "failed"}
    if failed_by == "move":
        labels[STARTUP_SETTLED_BY_LABEL] = "move-claim"
    # This server saw the run's launch fail with no host bound, in both cases.
    tracker = ManagedLaunchTracker()
    tracker.begin(_CONV_ID)
    tracker.get(_CONV_ID).scheduled_run_id = run.id
    tracker.fail(_CONV_ID, "provider refused")
    executor = ClaimedRunExecutor(
        _deps(
            store,
            conversation_store=_RecoveryConversationStore(
                _FakeConversation(id=_CONV_ID, agent_id=_AGENT_ID, labels=labels)
            ),
            host_store=_sandbox_hosts(task, run, "agent_sandbox"),
            managed_launches=tracker,
        )
    )

    assert await executor.recover(run) == expected


async def test_recovery_waits_out_another_replicas_shutdown_drain(store, monkeypatch) -> None:
    from omnigent.server import managed_hosts

    terminate = AsyncMock()
    monkeypatch.setattr(managed_hosts, "terminate_managed_host", terminate)
    task = _saved_task(store, execution_target="managed_sandbox")
    run = _expired_run(task, prompt_dispatch="started")
    config = _draining_sandbox_config(30)
    clock = FakeClock(run.lease_expires_at + 10)
    startup = FakeStartupInputs()
    conversations = _RecoveryConversationStore(
        _FakeConversation(id=_CONV_ID, agent_id=_AGENT_ID, labels={STARTUP_LABEL: "pending"})
    )
    executor = ClaimedRunExecutor(
        _deps(
            store,
            conversation_store=conversations,
            host_store=_sandbox_hosts(task, run, "agent_sandbox"),
            sandbox_config=config,
            managed_launches=ManagedLaunchTracker(),
            startup_inputs=startup,
        ),
        now=clock.now,
    )

    # The replica that lost the lease may still bind the sandbox while it shuts down.
    assert await executor.recover(run) is None
    terminate.assert_not_awaited()
    assert startup.launch_failures == []
    clock.advance(30)
    # That replica ran the launch, so nothing here shows whether its host ever bound.
    assert await executor.recover(run) == "failed"
    terminate.assert_awaited_once()
    assert [session for session, _ in startup.launch_failures] == [_CONV_ID]


async def test_recovery_with_a_revoked_identity_fails_without_inspecting(store) -> None:
    task = _saved_task(store)
    conversations = AsyncMock()
    executor = ClaimedRunExecutor(
        _deps(store, conversation_store=conversations),
        fire_identity=_failing_identity(FireIdentityRevoked("delegation revoked")),
    )

    assert await executor.recover(_expired_run(task)) == "failed"
    conversations.get_conversation.assert_not_called()


async def test_recovery_retries_after_a_temporary_identity_error(store) -> None:
    task = _saved_task(store)
    conversations = AsyncMock()
    executor = ClaimedRunExecutor(
        _deps(store, conversation_store=conversations),
        fire_identity=_failing_identity(ConnectionError("token service unavailable")),
    )

    # The scheduler treats an error as uncertain and checks the run on a later sweep.
    with pytest.raises(ConnectionError):
        await executor.recover(_expired_run(task))
    conversations.get_conversation.assert_not_called()


@pytest.mark.parametrize("claimed_target", ["connected_host", "managed_sandbox"])
async def test_recovery_follows_the_claimed_target_not_a_later_edit(
    store, monkeypatch, claimed_target
) -> None:
    from omnigent.server import managed_hosts

    terminate = AsyncMock()
    monkeypatch.setattr(managed_hosts, "terminate_managed_host", terminate)
    task = _saved_task(store, execution_target=claimed_target)
    managed = claimed_target == "managed_sandbox"
    # A sandbox run saves its prompt, and so records its dispatch, before it launches.
    run = _expired_run(task, prompt_dispatch="started" if managed else "not_started")
    if claimed_target == "connected_host":
        store.update(task.id, execution_target="managed_sandbox", host_id=None, workspace=None)
    else:
        store.update(task.id, execution_target="connected_host", host_id=_HOST_ID, workspace="/r")
    startup = FakeStartupInputs()
    # The replica died before sending the prompt, and before any sandbox was bound.
    conversations = _RecoveryConversationStore(
        _FakeConversation(
            id=_CONV_ID,
            agent_id=_AGENT_ID,
            host_id=run.host_id if claimed_target == "connected_host" else None,
            labels={} if claimed_target == "connected_host" else {STARTUP_LABEL: "pending"},
        ),
        items=[_RUNNER_STARTED],
        live_status="idle",
    )
    executor = ClaimedRunExecutor(
        _deps(
            store,
            conversation_store=conversations,
            host_store=_sandbox_hosts(task, run, "agent_sandbox"),
            managed_launches=ManagedLaunchTracker(),
            startup_inputs=startup,
        )
    )

    # With no record of the dead replica's launch, nothing shows its sandbox never bound.
    assert await executor.recover(run) == ("failed" if managed else "unsent")
    if managed:
        # Its sandbox is torn down and its saved prompt failed, as for any sandbox run.
        terminate.assert_awaited_once()
        assert [session for session, _ in startup.launch_failures] == [_CONV_ID]
    else:
        terminate.assert_not_awaited()
        assert startup.launch_failures == []


# ── Through the persistent scheduler ─────────────────────────────────────────


async def test_scheduler_records_a_session_that_finished_during_startup(store) -> None:
    """A run still starting when its session already finished is recorded as succeeded."""
    task = _saved_task(store)
    clock = FakeClock(task.next_run_at)
    conversations = _RecoveryConversationStore(
        _FakeConversation(id=_CONV_ID, agent_id=_AGENT_ID, host_id=_HOST_ID),
        live_status="idle",
        items=[_REPLY, _PROMPT, _RUNNER_STARTED],
    )
    executor = ClaimedRunExecutor(_deps(store, conversation_store=conversations))

    async def fire_then_die(snapshot: ScheduledTask, lease: StartupLease) -> None:
        # The replica sent the prompt but died before recording it.
        await lease.attach_session(_CONV_ID)

    scheduler = PersistentTaskScheduler(store, fire_then_die, executor.recover, now=clock.now)
    await scheduler.poll_once()
    await asyncio.gather(*list(scheduler._startups.values()))
    # Let the first poll's sweep finish, so the next poll starts a fresh one.
    assert scheduler._recovery is not None
    await scheduler._recovery
    clock.advance(_LEASE_SECONDS)
    await scheduler.poll_once()
    assert scheduler._recovery is not None
    await scheduler._recovery

    [run] = _runs(store, task)
    assert (run.status, run.conversation_id, run.lease_expires_at) == ("succeeded", _CONV_ID, None)
    assert run.finished_at is not None


@pytest.mark.parametrize("status", ["running", "succeeded", "failed", "missing", "raced"])
async def test_late_startup_failure_logs_only_a_transition(store, caplog, monkeypatch, status):
    caplog.set_level(logging.INFO)
    claimed = _claim(store)
    run = claimed.lease.run
    if status != "missing":
        await claimed.lease.attach_session(_CONV_ID)
        await claimed.lease.finish("running", conversation_id=_CONV_ID)
        if status not in {"running", "raced"}:
            store.update_run(run.id, status=status, finished_at=int(time.time()))
    if status == "raced":
        update = store.update_run

        def finish_before_failure(run_id, **kwargs):
            update(run_id, status="succeeded", finished_at=int(time.time()))
            return update(run_id, **kwargs)

        monkeypatch.setattr(store, "update_run", finish_before_failure)
    with telemetry.scheduled_run_scope(telemetry.run_log_context(claimed.task, run)):
        await fire_mod._fail_running_run(_deps(store), _CONV_ID, "late failure", "launch_failed")
    failures = [
        r for r in caplog.records if getattr(r, "event_name", None) == "scheduled_run_stage_failed"
    ]
    assert len(failures) == int(status == "running")
    assert _runs(store, claimed.task)[0].status == (
        {"running": "failed", "missing": "starting", "raced": "succeeded"}.get(status, status)
    )


@pytest.mark.parametrize("stage", ["input_validation", "runner_start"])
def test_stage_started_deduplicates_nested_scopes_per_run(caplog, stage):
    from omnigent.entities.scheduled_task import ScheduledRunLogContext

    caplog.set_level(logging.INFO)
    for run_id in ("A", "B"):
        run = ScheduledRunLogContext(
            task_id="task",
            run_id=run_id,
            task_workspace_id=0,
            scheduled_at=1000,
            target="connected_host",
            session_mode="continue",
        )
        with telemetry.scheduled_run_scope(run):
            telemetry.start_fire_stage(stage)
            with telemetry.fire_stage(stage, session_id="session"):
                with telemetry.fire_stage(stage, session_id="session"):
                    telemetry.start_fire_stage(stage, session_id="session")
                    assert telemetry.current_fire_stage() == stage
    events = [
        r.attributes
        for r in caplog.records
        if getattr(r, "event_name", None) == "scheduled_run_stage_started"
    ]
    assert [(e["run_id"], e["fire_stage"]) for e in events] == [(run, stage) for run in ("A", "B")]
    assert telemetry.current_fire_stage() == "input_validation"


@pytest.mark.parametrize("shared", [False, True])
async def test_failed_run_releases_its_binding_without_deleting_a_peers_sandbox(
    store, db_uri, shared
) -> None:
    from omnigent.server.managed_hosts import ManagedSandboxConfig, ManagedSandboxDeployment
    from omnigent.stores.host_store import HostStore
    from tests.server.helpers import FakeSandboxLauncher

    hosts = HostStore(db_uri)
    host = hosts.register_managed_host(
        host_id=uuid.uuid4().hex,
        name="failed-run",
        user_id="local",
        token="test-token",
        provider="modal",
        sandbox_id="sb-failed",
        token_expires_at=int(time.time()) + 3600,
    )
    conversations = SqlAlchemyConversationStore(db_uri)
    failed = conversations.create_conversation(host_id=host.host_id, workspace="/workspace")
    if shared:
        peer = conversations.create_conversation(host_id=host.host_id, workspace="/workspace")
        conversations.update_conversation(peer.id, archived=True)
    launcher = FakeSandboxLauncher()
    config = ManagedSandboxDeployment.single(
        ManagedSandboxConfig(
            server_url="https://test.example.com",
            launcher_factory=lambda: launcher,
            token_ttl_s=3600,
            provider="modal",
        )
    )
    await fire_mod._terminate_run_sandbox(
        _deps(store, conversation_store=conversations, host_store=hosts, sandbox_config=config),
        host.host_id,
        failed.id,
    )
    assert conversations.get_conversation(failed.id).host_id is None
    assert (hosts.get_host(host.host_id) is not None) is shared
    assert launcher.terminated == ([] if shared else ["sb-failed"])
    if shared:
        assert conversations.get_conversation(peer.id).host_id == host.host_id


# ── Timers ───────────────────────────────────────────────────────────────────


def _timer_session(**overrides: Any) -> _FakeConversation:
    return _FakeConversation(
        **{"id": _CONV_ID, "agent_id": _AGENT_ID, "host_id": _HOST_ID, **overrides}
    )


def _timer_deps(store: SqlAlchemyScheduledTaskStore, **overrides: Any) -> FireDeps:
    overrides.setdefault("conversation_store", _ExistingConversationStore(_timer_session()))
    overrides.setdefault("permission_store", FakePermissionStore())
    return _deps(store, **overrides)


def _set_timer(
    store: SqlAlchemyScheduledTaskStore,
    *,
    repeat: bool,
    host_id: str | None = _HOST_ID,
    loop_prompt: str | None = None,
    seconds: int = 30,
) -> ScheduledTask:
    """Save a timer due now for the test session, as its route does.

    :param host_id: The session's host when the timer was set, or ``None`` if it had none.
    :param loop_prompt: Save a ``/loop`` timer repeating this prompt instead of an agent's.
    :param seconds: The timer's interval, e.g. ``30``.
    """
    now = int(time.time())
    task_id = uuid.uuid4().hex
    store.create(
        task_id,
        "Timer" if loop_prompt is None else f"Loop: {loop_prompt}",
        f"[System: timer {task_id} fired]" if loop_prompt is None else loop_prompt,
        timer_rule(seconds, repeat=repeat),
        None,
        _AGENT_ID,
        "UTC",
        session_mode="continue",
        session_id=_CONV_ID,
        host_id=host_id,
        first_run_at=now,
        kind="timer",
        schedule_anchor=now - seconds,
    )
    task = store.get(task_id)
    assert task is not None
    return task


def _claim_timer(
    store: SqlAlchemyScheduledTaskStore,
    *,
    repeat: bool,
    loop_prompt: str | None = None,
    seconds: int = 30,
    host_id: str | None = _HOST_ID,
    task: ScheduledTask | None = None,
) -> _Claimed:
    """Claim *task*, or a timer saved due now for the test session, as a poll would."""
    if task is None:
        task = _set_timer(
            store, repeat=repeat, loop_prompt=loop_prompt, seconds=seconds, host_id=host_id
        )
    now = task.next_run_at
    assert now is not None
    clock = FakeClock(now)
    run = store.claim_scheduled_run(
        task,
        now=now,
        next_run_at=next_scheduled_time(task, now),
        host_id=task.host_id,
        lease_seconds=_LEASE_SECONDS,
    )
    assert run is not None
    lease = StartupLease(store, run, now=clock.now, lease_seconds=_LEASE_SECONDS)
    return _Claimed(task=task, lease=lease, clock=clock)


def _startup_outcomes(caplog: pytest.LogCaptureFixture) -> list[tuple[str, str | None]]:
    return [
        (record.attributes["outcome"], record.attributes.get("error_code"))
        for record in caplog.records
        if getattr(record, "event_name", None) == "scheduled_run_startup_ended"
    ]


def _startup_failure_stages(caplog: pytest.LogCaptureFixture) -> list[str | None]:
    return [
        record.attributes.get("failure_stage")
        for record in caplog.records
        if getattr(record, "event_name", None) == "scheduled_run_startup_ended"
    ]


@pytest.mark.parametrize("repeat", [False, True], ids=["one_shot", "repeating"])
@pytest.mark.parametrize(
    "session",
    [
        {},
        {"labels": {"omnigent.claude_native.permission_mode": "bypassPermissions"}},
        # A session without a host keeps the timer on its saved one.
        {"host_id": None},
    ],
    ids=["asks-for-approval", "skips-approval", "without-a-host"],
)
async def test_a_timer_firing_wakes_its_session(store, repeat, session) -> None:
    """The session is woken in whatever permission mode it is in, as a message would."""
    claimed = _claim_timer(store, repeat=repeat)
    seen: list[tuple[str, str]] = []

    async def dispatch(conv: Any, task: ScheduledTask) -> None:
        seen.append((conv.id, task.prompt))

    sessions = _ExistingConversationStore(_timer_session(**session))
    # A timer is a session primitive: the automations gate being off doesn't stop it.
    deps = _timer_deps(
        store, conversation_store=sessions, app_state=SimpleNamespace(automations=lambda: False)
    )
    await ClaimedRunExecutor(deps, launch_dispatch=dispatch).fire(claimed.task, claimed.lease)
    assert seen == [(_CONV_ID, f"[System: timer {claimed.task.id} fired]")]
    if not repeat:
        # A fired one-shot timer leaves nothing behind.
        assert store.get(claimed.task.id) is None
        assert _runs(store, claimed.task) == []
        return
    [run] = _runs(store, claimed.task)
    assert (run.status, run.conversation_id, run.error_code) == ("succeeded", _CONV_ID, None)
    saved = store.get(claimed.task.id)
    # A tick never writes its task, which would race the next claim's snapshot.
    assert (saved.state, saved.last_run_at, saved.host_id) == ("active", None, _HOST_ID)


@pytest.mark.parametrize(
    ("late_s", "wait_s"),
    [(0, (15, 30)), (45, (30, 60)), (100, (60, 120)), (130, (120, 240)), (900, (150, 300))],
)
def test_the_identity_retry_wait_grows_with_how_late_the_timer_is(store, late_s, wait_s) -> None:
    timer = _set_timer(store, repeat=False)
    due = timer.next_run_at
    retry_at = fire_mod._timer_identity_retry_at(timer, due + late_s)
    assert retry_at is not None
    assert due + late_s + wait_s[0] <= retry_at <= due + late_s + wait_s[1]


def test_a_timer_too_late_to_try_again_gives_up_at_the_deadline(store) -> None:
    timer = _set_timer(store, repeat=False)
    due = timer.next_run_at
    # The shortest last wait would land after the deadline.
    assert fire_mod._timer_identity_retry_at(timer, due + DEFERRED_START_DEADLINE_S - 100) is None
    # The longest last wait still lands within it.
    late = fire_mod._timer_identity_retry_at(timer, due + DEFERRED_START_DEADLINE_S - 1000)
    assert late is not None and late <= due + DEFERRED_START_DEADLINE_S


def test_only_a_one_shot_timer_retries_its_identity(store) -> None:
    repeating = _set_timer(store, repeat=True)
    assert fire_mod._timer_identity_retry_at(repeating, repeating.next_run_at) is None
    reminder = _claim(store, one_time=True).task
    assert fire_mod._timer_identity_retry_at(reminder, reminder.next_run_at) is None


def _timer_host_retries(enabled: bool = True) -> SimpleNamespace:
    """An app state whose ``timer_host_retries`` release feature is on by default or turned off."""
    features = "" if enabled else "-timer_host_retries"
    return SimpleNamespace(feature_flags=resolve_feature_flags({"OMNIGENT_FEATURES": features}))


def _refuse_for_another_replica(*, after_send_began: bool = False, replay_safe: bool = False):
    """A dispatch whose wake the session's host refuses from another replica."""

    async def dispatch(conv: Any, task: ScheduledTask) -> None:
        refused = WrongReplicaError(
            "host is on another replica", host_id=_HOST_ID, replay_safe=replay_safe
        )
        if not after_send_began:
            with telemetry.fire_stage("runner_start", session_id=conv.id):
                raise refused
        progress = fire_mod._PROMPT_SEND_PROGRESS.get()
        assert progress is not None
        with telemetry.fire_stage("prompt_send", session_id=conv.id):
            await progress.begin()
            raise refused

    return dispatch


@pytest.mark.parametrize("repeat", [False, True], ids=["one_shot", "repeating"])
@pytest.mark.parametrize(
    "refusal",
    [{}, {"after_send_began": True, "replay_safe": True}],
    ids=["before_the_send", "certified_before_any_write"],
)
async def test_a_timer_wake_refused_by_another_replicas_host_is_handed_back(
    store, caplog, repeat, refusal
) -> None:
    """The firing goes back unsent, due again after a backoff, with a run that says why."""
    caplog.set_level(logging.INFO, logger="omnigent.server.scheduled.dispatch_scheduler")
    claimed = _claim_timer(store, repeat=repeat, seconds=600)
    due = claimed.task.next_run_at
    executor = ClaimedRunExecutor(
        _timer_deps(store, app_state=_timer_host_retries()),
        launch_dispatch=_refuse_for_another_replica(**refusal),
        now=claimed.clock.now,
    )
    await executor.fire(claimed.task, claimed.lease)
    [run] = _runs(store, claimed.task)
    assert (run.status, run.error_code) == ("skipped", "host_on_another_replica")
    assert "tries again" in (run.error or "")
    saved = store.get(claimed.task.id)
    assert saved is not None and saved.state == "active"
    assert due + 15 <= saved.next_run_at <= due + 30
    assert _startup_outcomes(caplog) == [("skipped", "host_on_another_replica")]


@pytest.mark.parametrize("repeat", [False, True], ids=["one_shot", "repeating"])
async def test_a_handed_back_timer_wake_reaches_the_replica_holding_the_host_once(
    store, repeat
) -> None:
    timer = _set_timer(store, repeat=repeat, seconds=600)
    assert timer.next_run_at is not None
    clock = FakeClock(timer.next_run_at)
    woken: list[str] = []

    async def deliver(conv: Any, task: ScheduledTask) -> None:
        woken.append(conv.id)

    def replica(dispatch: Any) -> PersistentTaskScheduler:
        executor = ClaimedRunExecutor(
            _timer_deps(store, app_state=_timer_host_retries()),
            launch_dispatch=dispatch,
            now=clock.now,
        )
        return PersistentTaskScheduler(store, executor.fire, executor.recover, now=clock.now)

    refusing = replica(_refuse_for_another_replica())
    holding = replica(deliver)
    try:
        await refusing.poll_once()
        await _drain(refusing)
        assert woken == []
        retry_at = store.get(timer.id).next_run_at
        clock.advance(retry_at - clock.now())
        for scheduler in (holding, refusing, holding):
            await scheduler.poll_once()
            await _drain(scheduler)
    finally:
        await refusing.stop()
        await holding.stop()
    assert woken == [_CONV_ID]
    if not repeat:
        assert store.get(timer.id) is None
        return
    # The retry keeps the timer's phase: its next tick is the one after the refused one.
    assert store.get(timer.id).next_run_at == timer.next_run_at + 600


async def test_a_timer_wake_that_may_have_reached_the_runner_is_not_sent_again(
    store, caplog
) -> None:
    caplog.set_level(logging.INFO, logger="omnigent.server.scheduled.dispatch_scheduler")
    claimed = _claim_timer(store, repeat=True, seconds=600)
    executor = ClaimedRunExecutor(
        _timer_deps(store, app_state=_timer_host_retries()),
        launch_dispatch=_refuse_for_another_replica(after_send_began=True),
        now=claimed.clock.now,
    )
    await executor.fire(claimed.task, claimed.lease)
    [run] = _runs(store, claimed.task)
    assert (run.status, run.error_code) == ("failed", "host_on_another_replica")
    assert "not sent again" in (run.error or "")
    # Only the timer's next tick is due; this one is never resent.
    assert store.get(claimed.task.id).next_run_at == claimed.task.next_run_at + 600
    assert _startup_outcomes(caplog) == [("failed", "host_on_another_replica")]
    # Telemetry places the failure where it happened: in the send.
    assert _startup_failure_stages(caplog) == ["prompt_send"]


async def test_a_timer_wake_refused_too_late_to_try_again_fails(store, caplog) -> None:
    caplog.set_level(logging.INFO, logger="omnigent.server.scheduled.dispatch_scheduler")
    claimed = _claim_timer(store, repeat=False, seconds=600)
    due = claimed.task.next_run_at
    executor = ClaimedRunExecutor(
        _timer_deps(store, app_state=_timer_host_retries()),
        launch_dispatch=_refuse_for_another_replica(),
        now=lambda: due + DEFERRED_START_DEADLINE_S - 10,
    )
    await executor.fire(claimed.task, claimed.lease)
    assert _startup_outcomes(caplog) == [("failed", "host_on_another_replica")]
    assert _startup_failure_stages(caplog) == ["runner_start"]


def test_a_repeating_timers_refused_wake_retries_only_before_its_next_tick(store) -> None:
    timer = _set_timer(store, repeat=True, seconds=120)
    due = timer.next_run_at
    retry = fire_mod._refused_timer_retry(timer, due, due + 1)
    assert retry is not None and retry[1] == due + 119
    # A retry is claimed within the firing it retries, and keeps that firing's deadline.
    retried = fire_mod._refused_timer_retry(timer, due + 40, due + 41)
    assert retried is not None and retried[1] == due + 119
    # A later tick's claim counts from that tick.
    later = fire_mod._refused_timer_retry(timer, due + 2 * 120, due + 2 * 120 + 1)
    assert later is not None and later[1] == due + 2 * 120 + 119
    # A claim whose refusal ends after its next tick has nothing left to try.
    assert fire_mod._refused_timer_retry(timer, due, due + 121) is None
    # Too close to the next tick to fit another try; that tick wakes the session.
    assert fire_mod._refused_timer_retry(timer, due, due + 110) is None


async def test_a_repeating_timers_wake_refused_after_its_next_tick_keeps_that_tick(store) -> None:
    """A refusal that ends after the next tick fails its firing and leaves that tick due."""
    claimed = _claim_timer(store, repeat=True, seconds=120)
    due = claimed.task.next_run_at
    assert due is not None
    executor = ClaimedRunExecutor(
        _timer_deps(store, app_state=_timer_host_retries()),
        launch_dispatch=_refuse_for_another_replica(),
        now=lambda: due + 121,
    )
    await executor.fire(claimed.task, claimed.lease)
    [run] = _runs(store, claimed.task)
    assert (run.status, run.error_code) == ("failed", "host_on_another_replica")
    assert store.get(claimed.task.id).next_run_at == due + 120


@pytest.mark.parametrize("repeat", [False, True], ids=["one_shot", "repeating"])
async def test_with_timer_host_retries_off_a_refused_wake_fails_without_another_try(
    store, caplog, repeat
) -> None:
    """Off, a refused wake fails and nothing rearms it, even one an earlier try left waiting."""
    caplog.set_level(logging.INFO, logger="omnigent.server.scheduled.dispatch_scheduler")
    claimed = _claim_timer(store, repeat=repeat, seconds=600)
    app_state = _timer_host_retries(True)
    executor = ClaimedRunExecutor(
        _timer_deps(store, app_state=app_state),
        launch_dispatch=_refuse_for_another_replica(),
        now=claimed.clock.now,
    )
    await executor.fire(claimed.task, claimed.lease)
    app_state.feature_flags = _timer_host_retries(False).feature_flags
    retried = _claim_deferred_timer(store, claimed)
    await executor.fire(retried.task, retried.lease)

    # Off, the refusal fails as any other wake failure does.
    assert _startup_outcomes(caplog) == [
        ("skipped", "host_on_another_replica"),
        ("failed", "launch_failed"),
    ]
    saved = store.get(claimed.task.id)
    if not repeat:
        assert saved is None
        return
    # Only the timer's next tick is due.
    assert saved.next_run_at == claimed.task.next_run_at + 600


async def test_a_cancel_during_a_firing_stops_later_ticks_but_not_this_one(store, caplog) -> None:
    caplog.set_level(logging.INFO, logger="omnigent.server.scheduled.dispatch_scheduler")
    claimed = _claim_timer(store, repeat=True)
    sending = asyncio.Event()
    release = asyncio.Event()

    async def dispatch(conv: Any, task: ScheduledTask) -> None:
        sending.set()
        await release.wait()

    executor = ClaimedRunExecutor(_timer_deps(store), launch_dispatch=dispatch)
    firing = asyncio.create_task(executor.fire(claimed.task, claimed.lease))
    await asyncio.wait_for(sending.wait(), 10)
    # The cancel lands while the committed wake is being sent.
    assert await asyncio.to_thread(store.delete, claimed.task.id)
    assert store.list_due_tasks(claimed.task.next_run_at + 3600) == []
    release.set()
    await firing
    assert _startup_outcomes(caplog) == [("succeeded", None)]
    assert store.get(claimed.task.id) is None


_MOVED_HOST_ID = uuid.uuid5(uuid.NAMESPACE_DNS, "moved-host").hex
_SANDBOX_HOST_ID = uuid.uuid5(uuid.NAMESPACE_DNS, "sandbox-host").hex


@pytest.mark.parametrize("repeat", [False, True], ids=["one_shot", "repeating"])
@pytest.mark.parametrize("saved_host", [_HOST_ID, None], ids=["moved", "set_before_a_host"])
async def test_a_timer_follows_its_session_to_another_replicas_host(
    store, repeat, saved_host
) -> None:
    """The replica that claimed the firing hands it back unsent; the session's host's sends it."""
    timer = _set_timer(store, repeat=repeat, host_id=saved_host)
    assert timer.next_run_at is not None
    clock = FakeClock(timer.next_run_at)
    sessions = _ExistingConversationStore(_timer_session(host_id=_MOVED_HOST_ID))
    deps = _timer_deps(store, conversation_store=sessions)
    woken: dict[str, list[str]] = {"saved host": [], "session's host": []}

    def replica(name: str, owned_key: str) -> PersistentTaskScheduler:
        """A server replica that owns one host, or its workspace's tasks without one."""

        async def dispatch(conv: Any, task: ScheduledTask) -> None:
            woken[name].append(conv.id)

        async def owned_hosts(keys: Any) -> list[str]:
            return [key for key in keys if key == owned_key]

        executor = ClaimedRunExecutor(deps, launch_dispatch=dispatch)
        return PersistentTaskScheduler(
            store, executor.fire, executor.recover, owned_hosts=owned_hosts, now=clock.now
        )

    saved = replica("saved host", host_ownership_key(timer.workspace_id, saved_host))
    session_host = replica("session's host", _MOVED_HOST_ID)
    try:
        for scheduler in (session_host, saved):
            await scheduler.poll_once()
            await _drain(scheduler)
        # The saved host's replica handed the firing back unsent, a one-shot's included.
        handed_back = store.get(timer.id)
        assert (handed_back.state, handed_back.host_id, handed_back.next_run_at) == (
            "active",
            _MOVED_HOST_ID,
            timer.next_run_at + 1,
        )
        clock.advance(1)
        for scheduler in (saved, session_host, saved):
            await scheduler.poll_once()
            await _drain(scheduler)
    finally:
        await saved.stop()
        await session_host.stop()
    assert woken == {"saved host": [], "session's host": [_CONV_ID]}
    if not repeat:
        assert store.get(timer.id) is None
        return
    [run] = _runs(store, timer)
    assert (run.status, run.host_id, run.conversation_id) == (
        "succeeded",
        _MOVED_HOST_ID,
        _CONV_ID,
    )
    assert store.get(timer.id).next_run_at == timer.next_run_at + 30


@pytest.mark.parametrize(
    ("saved_host", "sharded"),
    [(_SANDBOX_HOST_ID, True), (None, True), (_SANDBOX_HOST_ID, False)],
    ids=["saved_to_sandbox", "saved_to_workspace", "unsharded"],
)
async def test_a_timer_on_an_unkeyed_sandbox_is_claimed_by_the_workspace_route(
    store, monkeypatch, saved_host, sharded
) -> None:
    """On a sharded deployment an unkeyed sandbox's timer belongs to the workspace route."""
    import omnigent.server.routes._host_launch as host_launch

    monkeypatch.setattr(host_launch, "_host_sharded", sharded)
    claimed = _claim_timer(store, repeat=False, host_id=saved_host)
    session = _timer_session(host_id=_SANDBOX_HOST_ID, labels={})
    sessions = _ExistingConversationStore(session)
    hosts = FakeHostStore(
        {_SANDBOX_HOST_ID: _FakeHost(_SANDBOX_HOST_ID, "local", sandbox_provider="agent_sandbox")}
    )
    # Creating the timer reads the host row only on a sharded deployment.
    created_route = timer_route_host_id(hosts, session)
    assert (created_route, hosts.reads) == ((None, 1) if sharded else (_SANDBOX_HOST_ID, 0))
    dispatch = AsyncMock()
    executor = ClaimedRunExecutor(
        _timer_deps(store, conversation_store=sessions, host_store=hosts), launch_dispatch=dispatch
    )
    await executor.fire(claimed.task, claimed.lease)
    # So does choosing the firing's route.
    assert hosts.reads == (2 if sharded else 0)
    if saved_host == created_route:
        # The route that created the timer claims it, so the wake goes out with no hand-back.
        dispatch.assert_awaited_once()
        assert store.get(claimed.task.id) is None
        return
    # The sandbox's replica hands the firing back, due after the workspace route's delay.
    dispatch.assert_not_awaited()
    handed_back = store.get(claimed.task.id)
    assert (handed_back.state, handed_back.host_id) == ("active", None)
    assert (
        claimed.task.next_run_at + 30 <= handed_back.next_run_at <= claimed.task.next_run_at + 32
    )


@pytest.mark.parametrize(
    ("saved_host", "tunnel", "expected_route"),
    [
        (None, "elsewhere", _SANDBOX_HOST_ID),
        (_SANDBOX_HOST_ID, "here", "fired"),
        (None, "here", "fired"),
        (_SANDBOX_HOST_ID, "elsewhere", None),
    ],
    ids=[
        "keyed_wake_moves_it_to_the_sandbox",
        "sandbox_route_holds_the_tunnel",
        "workspace_route_holds_the_tunnel",
        "back_from_the_sandbox_route",
    ],
)
async def test_a_live_unkeyed_sandboxs_timer_fires_where_its_tunnel_is(
    store, monkeypatch, saved_host, tunnel, expected_route
) -> None:
    """A wake routed by the sandbox's id moves its tunnel, so a live sandbox's timer follows it."""
    import omnigent.server.routes._host_launch as host_launch

    monkeypatch.setattr(host_launch, "_host_sharded", True)
    claimed = _claim_timer(store, repeat=False, host_id=saved_host)
    sessions = _ExistingConversationStore(_timer_session(host_id=_SANDBOX_HOST_ID, labels={}))
    hosts = FakeHostStore(
        {
            _SANDBOX_HOST_ID: _FakeHost(
                _SANDBOX_HOST_ID,
                "local",
                sandbox_provider="agent_sandbox",
                status="online",
                updated_at=int(time.time()),
            )
        }
    )
    registry = FakeHostRegistry(sandbox_hosts={_SANDBOX_HOST_ID} if tunnel == "here" else set())
    dispatch = AsyncMock()
    executor = ClaimedRunExecutor(
        _timer_deps(store, conversation_store=sessions, host_store=hosts, host_registry=registry),
        launch_dispatch=dispatch,
    )
    await executor.fire(claimed.task, claimed.lease)
    # The route and the liveness check share one host-row read.
    assert hosts.reads == 1
    if expected_route == "fired":
        dispatch.assert_awaited_once()
        assert store.get(claimed.task.id) is None
        return
    dispatch.assert_not_awaited()
    handed_back = store.get(claimed.task.id)
    assert (handed_back.state, handed_back.host_id) == ("active", expected_route)
    delay = 1 if expected_route is not None else 30
    assert handed_back.next_run_at - claimed.task.next_run_at in range(delay, delay + 3)


@pytest.mark.parametrize("shape", ["repeating", "one_shot", "one_shot_deferred"])
@pytest.mark.parametrize(
    "saved_host", [_SANDBOX_HOST_ID, None], ids=["from_the_sandbox", "from_the_workspace"]
)
async def test_a_firing_whose_tunnel_is_on_neither_route_is_handed_back_once_then_skipped(
    store, monkeypatch, saved_host, shape
) -> None:
    """A live sandbox's firing moves once; asked to move again, it waits for its next run.

    Claims go through the scheduler, whose lease renewals replace the claimed run. A
    one-shot's identity deferral between the two legs keeps the cap.
    """
    import omnigent.server.routes._host_launch as host_launch

    monkeypatch.setattr(host_launch, "_host_sharded", True)
    timer = _set_timer(store, repeat=shape == "repeating", host_id=saved_host)
    assert timer.next_run_at is not None
    clock = FakeClock(timer.next_run_at)
    sessions = _ExistingConversationStore(_timer_session(host_id=_SANDBOX_HOST_ID, labels={}))
    hosts = FakeHostStore(
        {
            _SANDBOX_HOST_ID: _FakeHost(
                _SANDBOX_HOST_ID,
                "local",
                sandbox_provider="agent_sandbox",
                status="online",
                updated_at=int(clock.now()),
            )
        }
    )
    # The tunnel is on a third replica, so neither route's replica holds it.
    registry = FakeHostRegistry(sandbox_hosts=set())
    dispatch = AsyncMock()
    identity_fails = False

    @contextlib.asynccontextmanager
    async def identity(task: ScheduledTask) -> AsyncIterator[None]:
        if identity_fails:
            raise ConnectionError("token service unavailable")
        yield

    deps = _timer_deps(
        store,
        conversation_store=sessions,
        host_store=hosts,
        host_registry=registry,
        app_state=_timer_identity_retries(True),
    )
    executor = ClaimedRunExecutor(
        deps, launch_dispatch=dispatch, fire_identity=identity, now=clock.now
    )
    # One replica owns both routes, so each due firing is claimed at the next poll.
    scheduler = PersistentTaskScheduler(store, executor.fire, executor.recover, now=clock.now)

    async def poll_when_due() -> ScheduledTask | None:
        """Advance to the timer's next due time, poll once and return the timer after."""
        task = store.get(timer.id)
        assert task is not None and task.next_run_at is not None
        clock.advance(task.next_run_at - clock.now())
        await scheduler.poll_once()
        await _drain(scheduler)
        return store.get(timer.id)

    other_route = None if saved_host is not None else _SANDBOX_HOST_ID
    try:
        await scheduler.poll_once()
        await _drain(scheduler)
        handed_back = store.get(timer.id)
        assert handed_back.host_id == other_route
        if shape == "one_shot_deferred":
            identity_fails = True
            deferred = await poll_when_due()
            identity_fails = False
            [run] = _runs(store, deferred)
            assert (run.error_code, deferred.host_id) == (
                "owner_identity_unavailable_after_move",
                other_route,
            )
        skipped = await poll_when_due()
        dispatch.assert_not_awaited()
        if shape != "repeating":
            # A skipped one-shot ends, never moving back.
            assert skipped is None
            return
        assert (skipped.host_id, skipped.next_run_at) == (
            other_route,
            next_scheduled_time(timer, int(clock.now())),
        )
        [run] = _runs(store, skipped)
        assert (run.status, run.error_code) == ("skipped", "timer_route_bounced")
        # The next occurrence may move once again: the tunnel may have moved by then.
        moved_again = await poll_when_due()
        assert moved_again.host_id == saved_host
        assert [run.error_code for run in _runs(store, skipped)] == ["timer_host_moved"]
    finally:
        await scheduler.stop()


class _RecoveryClaimingHostStore(FakeHostStore):
    """A host store that records each claim to recover a sandbox, then refuses it."""

    def __init__(self, hosts: dict[str, Any]) -> None:
        super().__init__(hosts)
        self.recovery_claims: list[str] = []

    def claim_managed_recovery(self, host: Any, token: str) -> bool:
        self.recovery_claims.append(host.host_id)
        raise ValueError("another replica is recovering this sandbox")


class _DeregisteringHostRegistry(FakeHostRegistry):
    """A host registry whose deregister drops the host's connection, as the real one does."""

    def deregister(self, host_id: str) -> None:
        self.sandbox_hosts.discard(host_id)


@pytest.mark.parametrize("change", ["reconnected", "went_offline"])
async def test_a_timer_wake_reads_the_sandboxs_host_row_after_its_policy_check(
    store, monkeypatch, change
) -> None:
    """A sandbox that reconnects or drops during the policy check is recovered by its new row."""
    import omnigent.server.routes._host_launch as host_launch
    from omnigent.server.managed_hosts import ManagedSandboxConfig, ManagedSandboxDeployment
    from omnigent.server.routes import sessions as session_routes
    from tests.server.helpers import FakeSandboxLauncher

    monkeypatch.setattr(host_launch, "_host_sharded", True)
    claimed = _claim_timer(store, repeat=False, host_id=None)
    session = _timer_session(host_id=_SANDBOX_HOST_ID, labels={})
    session.inference_snapshot = None
    sessions = _ExistingConversationStore(session)
    # A reconnecting sandbox resumes in place; one that drops can only be replaced.
    launcher = FakeSandboxLauncher(can_resume=change == "reconnected")
    sandbox_config = ManagedSandboxDeployment.single(
        ManagedSandboxConfig(
            server_url="https://test.example.com",
            launcher_factory=lambda: launcher,
            token_ttl_s=3600,
            provider="modal",
        )
    )
    online = {"status": "online", "updated_at": int(time.time())}
    hosts = _RecoveryClaimingHostStore(
        {
            _SANDBOX_HOST_ID: _FakeHost(
                _SANDBOX_HOST_ID,
                "local",
                sandbox_provider="modal",
                sandbox_id="sandbox-1",
                **({} if change == "reconnected" else online),
            )
        }
    )
    registry = _DeregisteringHostRegistry(
        sandbox_hosts=set() if change == "reconnected" else {_SANDBOX_HOST_ID}
    )

    async def change_the_host_during_the_check(*_: Any, **__: Any) -> None:
        # The route read the row before this await; the sandbox changes while it waits.
        host = hosts.hosts[_SANDBOX_HOST_ID]
        if change == "reconnected":
            hosts.hosts[_SANDBOX_HOST_ID] = replace(host, **online)
            registry.sandbox_hosts.add(_SANDBOX_HOST_ID)
            registry.frame_times[_SANDBOX_HOST_ID] = time.time()
        else:
            hosts.hosts[_SANDBOX_HOST_ID] = replace(host, status="offline")
            registry.sandbox_hosts.discard(_SANDBOX_HOST_ID)

    monkeypatch.setattr(session_routes, "_evaluate_input_policy", change_the_host_during_the_check)
    app_state = SimpleNamespace(
        host_store=hosts,
        host_registry=registry,
        tunnel_registry=None,
        sandbox_config=sandbox_config,
        managed_launches=ManagedLaunchTracker(),
        agent_store=FakeAgentStore({_AGENT_ID: _FakeAgent(_AGENT_ID)}),
        sandbox_profiles=None,
    )
    deps = _timer_deps(
        store,
        conversation_store=sessions,
        host_store=hosts,
        host_registry=registry,
        sandbox_config=sandbox_config,
        managed_launches=app_state.managed_launches,
        app_state=app_state,
    )
    # No launch_dispatch: the real reuse dispatch runs the wake ladder.
    await ClaimedRunExecutor(deps).fire(claimed.task, claimed.lease)
    if change == "reconnected":
        # The live connection is kept, and the running sandbox isn't resumed again.
        assert (launcher.resumed, registry.get(_SANDBOX_HOST_ID) is not None) == ([], True)
    else:
        # The dropped sandbox's replacement starts with its recovery claim.
        assert hosts.recovery_claims == [_SANDBOX_HOST_ID]


@pytest.mark.parametrize("repeat", [False, True], ids=["one_shot", "repeating"])
@pytest.mark.parametrize(
    ("claimed_route", "prompt_begun"),
    [("workspace", False), ("workspace", True), ("host", False), ("handed_back", False)],
    ids=["prompt_unsent", "prompt_begun", "already_on_the_host_route", "after_a_hand_back"],
)
async def test_a_wake_whose_host_tunnel_moved_hands_the_firing_back_while_unsent(
    store, monkeypatch, caplog, repeat, claimed_route, prompt_begun
) -> None:
    """The host's tunnel came up on another replica mid-wake, so that replica claims the firing.

    Once the prompt may be on its way, or the firing already is on the host's route, it
    fails as any other would rather than handing back to itself. A firing handed back
    once already waits for its next occurrence.
    """
    import omnigent.server.routes._host_launch as host_launch
    from omnigent.server.managed_hosts import REQUESTED_HOST_ID_LABEL_KEY

    caplog.set_level(logging.INFO, logger="omnigent.server.scheduled.dispatch_scheduler")
    monkeypatch.setattr(host_launch, "_host_sharded", True)
    if claimed_route in ("workspace", "handed_back"):
        # The host is offline here, so the workspace route runs the firing itself.
        claimed = _claim_timer(store, repeat=repeat, host_id=None)
        labels: dict[str, str] = {}
        if claimed_route == "handed_back":
            # As the claim marks a firing that follows a hand-back.
            claimed.lease.run = replace(claimed.lease.run, follows_hand_back=True)
    else:
        claimed = _claim_timer(store, repeat=repeat, host_id=_SANDBOX_HOST_ID)
        labels = {REQUESTED_HOST_ID_LABEL_KEY: _SANDBOX_HOST_ID}
    sessions = _ExistingConversationStore(_timer_session(host_id=_SANDBOX_HOST_ID, labels=labels))
    hosts = FakeHostStore(
        {_SANDBOX_HOST_ID: _FakeHost(_SANDBOX_HOST_ID, "local", sandbox_provider="agent_sandbox")}
    )
    woken: list[str] = []

    async def dispatch(conv: Any, task: ScheduledTask) -> None:
        woken.append(conv.id)
        if prompt_begun:
            await fire_mod._PROMPT_SEND_PROGRESS.get().begin()
        raise WrongReplicaError(
            f"host {_SANDBOX_HOST_ID} is live on another replica", host_id=_SANDBOX_HOST_ID
        )

    await ClaimedRunExecutor(
        _timer_deps(store, conversation_store=sessions, host_store=hosts), launch_dispatch=dispatch
    ).fire(claimed.task, claimed.lease)
    assert woken == [_CONV_ID]
    saved = store.get(claimed.task.id)
    if prompt_begun or claimed_route == "host":
        assert _startup_outcomes(caplog) == [("failed", "launch_failed")]
        # A one-shot timer is spent; a repeating one moves to its next slot on its route.
        if not repeat:
            assert saved is None
            return
        assert (saved.state, saved.host_id) == ("active", claimed.task.host_id)
        assert saved.next_run_at == claimed.task.next_run_at + 30
        return
    if claimed_route == "handed_back":
        assert _startup_outcomes(caplog) == [("skipped", "timer_route_bounced")]
        if not repeat:
            assert saved is None
            return
        assert (saved.state, saved.host_id) == ("active", None)
        assert saved.next_run_at == claimed.task.next_run_at + 30
        return
    assert _startup_outcomes(caplog) == [("skipped", "timer_host_moved")]
    assert (saved.state, saved.host_id) == ("active", _SANDBOX_HOST_ID)
    assert saved.next_run_at == claimed.task.next_run_at + 1


async def test_a_reuse_wake_refused_before_its_prompt_is_handed_back_by_the_real_dispatch(
    store, monkeypatch, caplog
) -> None:
    """The real reuse dispatch refuses the wake before the prompt begins, so the firing goes back.

    Patches only the policy check and the runner wake; the begin of the prompt send must
    come after the wake, or the refusal would count as sent and fail the run instead.
    """
    import omnigent.server.routes._host_launch as host_launch
    import omnigent.server.routes.sessions as sessions_routes

    caplog.set_level(logging.INFO, logger="omnigent.server.scheduled.dispatch_scheduler")
    monkeypatch.setattr(host_launch, "_host_sharded", True)
    monkeypatch.setattr(sessions_routes, "_evaluate_input_policy", AsyncMock(return_value=None))
    wake = AsyncMock(
        side_effect=WrongReplicaError(
            f"host {_SANDBOX_HOST_ID} is live on another replica", host_id=_SANDBOX_HOST_ID
        )
    )
    monkeypatch.setattr(sessions_routes, "ensure_runner_connected", wake)
    send = AsyncMock()
    monkeypatch.setattr(fire_mod, "_send_prompt", send)
    # The workspace route claims the firing; the session's host is a sandbox on another replica.
    claimed = _claim_timer(store, repeat=False, host_id=None)
    sessions = _ExistingConversationStore(_timer_session(host_id=_SANDBOX_HOST_ID))
    hosts = FakeHostStore(
        {_SANDBOX_HOST_ID: _FakeHost(_SANDBOX_HOST_ID, "local", sandbox_provider="agent_sandbox")}
    )

    await ClaimedRunExecutor(
        _timer_deps(store, conversation_store=sessions, host_store=hosts)
    ).fire(claimed.task, claimed.lease)

    wake.assert_awaited_once()
    send.assert_not_awaited()
    assert _startup_outcomes(caplog) == [("skipped", "timer_host_moved")]
    saved = store.get(claimed.task.id)
    assert (saved.state, saved.host_id) == ("active", _SANDBOX_HOST_ID)
    assert saved.next_run_at == claimed.task.next_run_at + 1


@pytest.mark.parametrize("cancelled", ["before_the_hand_back", "after_it"])
async def test_a_cancel_stops_a_timer_firing_handed_to_another_host(
    store, caplog, cancelled
) -> None:
    caplog.set_level(logging.INFO, logger="omnigent.server.scheduled.dispatch_scheduler")
    claimed = _claim_timer(store, repeat=False)
    sessions = _ExistingConversationStore(_timer_session(host_id=_MOVED_HOST_ID))
    dispatch = AsyncMock()
    executor = ClaimedRunExecutor(
        _timer_deps(store, conversation_store=sessions), launch_dispatch=dispatch
    )
    if cancelled == "before_the_hand_back":
        assert await asyncio.to_thread(store.delete, claimed.task.id)
    await executor.fire(claimed.task, claimed.lease)
    if cancelled == "after_it":
        assert await asyncio.to_thread(store.delete, claimed.task.id)
    dispatch.assert_not_awaited()
    expected = "timer_cancelled" if cancelled == "before_the_hand_back" else "timer_host_moved"
    assert _startup_outcomes(caplog) == [("skipped", expected)]
    # Nothing is left for the new host's replica to claim.
    assert store.get(claimed.task.id) is None
    assert store.list_due_tasks(claimed.task.next_run_at + 3600) == []


@pytest.mark.parametrize(
    ("problem", "reason"),
    [
        ("deleted", "no longer exists"),
        ("archived", "archived"),
        ("no_access", "can no longer send"),
        # Closed but not archived: by its label, or by an older row's title marker.
        ("closed_label", "closed to new messages"),
        ("closed_title", "closed to new messages"),
    ],
)
async def test_a_timer_stops_without_waking_a_session_it_may_no_longer_wake(
    store, caplog, problem, reason
) -> None:
    caplog.set_level(logging.INFO)
    claimed = _claim_timer(store, repeat=True)
    labels = {CLOSED_LABEL_KEY: CLOSED_LABEL_VALUE} if problem == "closed_label" else {}
    sessions = (
        _ExistingConversationStore()
        if problem == "deleted"
        else _ExistingConversationStore(
            _timer_session(
                archived=problem == "archived",
                labels=labels,
                title=f"researcher:auth:closed:{_CONV_ID}" if problem == "closed_title" else None,
            )
        )
    )
    permissions = FakePermissionStore()
    if problem == "no_access":
        permissions.unowned.add(_CONV_ID)
    dispatch = AsyncMock()
    await ClaimedRunExecutor(
        _timer_deps(store, conversation_store=sessions, permission_store=permissions),
        launch_dispatch=dispatch,
    ).fire(claimed.task, claimed.lease)
    dispatch.assert_not_awaited()
    assert _startup_outcomes(caplog) == [("skipped", "timer_session_unavailable")]
    assert any(
        f"timer {claimed.task.id} stopped: " in record.getMessage()
        and reason in record.getMessage()
        for record in caplog.records
    )
    # The timer is gone, so no later tick tries the session again.
    assert store.get(claimed.task.id) is None
    assert store.list_due_tasks(claimed.task.next_run_at + 3600) == []


async def test_a_saved_timer_follows_live_project_access(
    runtime_init: None, store: SqlAlchemyScheduledTaskStore, db_uri: str, tmp_path, caplog
) -> None:
    """A fire applies the Factory policy read live, as a request does, and only then."""
    from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
    from tests.server.test_factory_access import (
        AS_BOB,
        BOB,
        _app,
        _client,
        _seed,
        _set_opt_in,
        _shares,
        _statements,
    )

    features = "automations,automations_v2,session_timers"
    app, _ = _app(db_uri, tmp_path, features, scheduled_task_store=store)
    sessions = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    delivered: list[str] = []

    async def dispatch(conv: Any, _task: ScheduledTask) -> None:
        delivered.append(conv.id)

    deps = FireDeps(
        scheduled_task_store=store,
        agent_store=app.state.agent_store,
        conversation_store=sessions,
        permission_store=permissions,
        host_store=None,
        host_registry=None,
        project_store=SqlAlchemyProjectStore(db_uri),
        app_state=app.state,
    )
    executor = ClaimedRunExecutor(deps, launch_dispatch=dispatch)

    def factory(on: bool) -> None:
        app.state.feature_flags = resolve_feature_flags(
            {"OMNIGENT_FEATURES": features + (",factory" if on else "")}
        )

    async def fire(task_id: str, *, before_run: Any = None) -> list[tuple[str | None, str]]:
        saved = store.get(task_id)
        assert saved is not None
        claimed = _claim_timer(store, repeat=True, task=saved)
        if before_run is not None:
            before_run()
        with _statements(db_uri) as statements:
            await executor.fire(claimed.task, claimed.lease)
        return statements

    caplog.set_level(logging.INFO)
    try:
        async with _client(app) as client:
            session_id, project_id = await _seed(db_uri, client, opted_in=False, level=None)
            permissions.grant(BOB, session_id, LEVEL_EDIT)
            url = f"/v1/sessions/{session_id}/timers"
            created = await client.post(url, headers=AS_BOB, json={"seconds": 300, "repeat": True})
            assert created.status_code == 201, created.text
            timer_id = created.json()["timer_id"]

            saved = store.get(timer_id)
            assert saved is not None and saved.user_id == BOB
            baseline = _claim_timer(store, repeat=True, task=saved)
            with _statements(db_uri) as baseline_statements:
                await ClaimedRunExecutor(
                    replace(deps, app_state=None), launch_dispatch=dispatch
                ).fire(baseline.task, baseline.lease)
            assert await fire(timer_id) == baseline_statements
            # Claimed while the project hides Bob's grant, run once Factory is off: as on main.
            _set_opt_in(db_uri, project_id, enabled=True)
            factory(True)
            assert await fire(timer_id, before_run=lambda: factory(False)) == baseline_statements
            assert delivered == [session_id] * 3

            factory(True)
            await fire(timer_id)
            assert delivered == [session_id] * 3
            assert store.get(timer_id) is None
            assert _startup_outcomes(caplog)[-1] == ("skipped", "timer_session_unavailable")
            assert any("can no longer send" in record.getMessage() for record in caplog.records)
            direct_grant = permissions.get_direct(BOB, session_id)
            assert direct_grant is not None and direct_grant.level == LEVEL_EDIT

            _shares(db_uri, project_id, LEVEL_EDIT)
            granted = await client.post(url, headers=AS_BOB, json={"seconds": 300, "repeat": True})
            assert granted.status_code == 201, granted.text
            allowed_statements = await fire(granted.json()["timer_id"])
            assert delivered == [session_id] * 4
            # One read each of the project, its Lead and Bob's project share.
            policy_reads = [
                "omnigent.project_store.select_projects_for_access",
                "omnigent.factory.identity_store.check_project_identity_exists",
                "omnigent.factory.share_provider.select_project_session_levels",
            ]
            extra = [(name, sql) for name, sql in allowed_statements if name in policy_reads]
            assert [name for name, _ in extra] == policy_reads
            assert all(sql.lstrip().upper().startswith("SELECT") for _, sql in extra)
            # An allowed tick adds only these reads. With Bob's flag on, his grant read
            # reuses the access check's connection.
            assert [
                (name, sql) for name, sql in allowed_statements if name not in policy_reads
            ] == [
                (name, sql)
                for name, sql in baseline_statements
                if not (
                    name == "omnigent.permission_store.select_permission"
                    and sql.startswith("PRAGMA")
                )
            ]
    finally:
        app.state.factory.close()


@pytest.mark.parametrize("names", ["another loop", "no loop", "this loop, but superseded"])
async def test_a_loop_the_session_no_longer_names_retires_instead_of_ticking(
    store, caplog, names
) -> None:
    """The session's labels, not the timer rows, say which loop runs for its user.

    A replace or stop that failed after moving the label, or a server that died between
    the two, leaves a timer the label no longer names; nothing else can reach it. Nor
    does any loop run in a session another has superseded, even one armed as it was.
    """
    caplog.set_level(logging.INFO)
    claimed = _claim_timer(store, repeat=True, loop_prompt="check CI")
    labels = {
        "another loop": {LOOP_TIMER_LABEL_KEY: "st_other"},
        "no loop": {},
        "this loop, but superseded": {
            LOOP_TIMER_LABEL_KEY: claimed.task.id,
            LOOP_TIMER_SUPERSEDED_LABEL_KEY: "1",
        },
    }[names]
    dispatch = AsyncMock()
    await ClaimedRunExecutor(
        _timer_deps(
            store, conversation_store=_ExistingConversationStore(_timer_session(labels=labels))
        ),
        launch_dispatch=dispatch,
    ).fire(claimed.task, claimed.lease)
    dispatch.assert_not_awaited()
    assert _startup_outcomes(caplog) == [("skipped", "loop_superseded")]
    assert store.get(claimed.task.id) is None
    assert store.list_due_tasks(claimed.task.next_run_at + 3600) == []


async def test_the_loop_the_session_names_ticks_and_an_agents_timer_needs_no_label(
    store, caplog
) -> None:
    caplog.set_level(logging.INFO)
    loop = _claim_timer(store, repeat=True, loop_prompt="check CI")
    timer = _claim_timer(store, repeat=True)
    sessions = _ExistingConversationStore(
        _timer_session(labels={LOOP_TIMER_LABEL_KEY: loop.task.id})
    )
    dispatch = AsyncMock()
    executor = ClaimedRunExecutor(
        _timer_deps(store, conversation_store=sessions), launch_dispatch=dispatch
    )
    await executor.fire(loop.task, loop.lease)
    await executor.fire(timer.task, timer.lease)
    assert [call.args[1].id for call in dispatch.await_args_list] == [loop.task.id, timer.task.id]
    assert _startup_outcomes(caplog) == [("succeeded", None), ("succeeded", None)]
    assert store.get(loop.task.id).state == "active"


@pytest.mark.parametrize("delivery", ["raises", "declined"])
async def test_a_wake_that_reaches_no_runner_fails_only_that_tick(
    store, monkeypatch, delivery
) -> None:
    claimed = _claim_timer(store, repeat=True)
    if delivery == "raises":
        dispatch = AsyncMock(side_effect=RuntimeError("no runner can be reached or woken"))
        executor = ClaimedRunExecutor(_timer_deps(store), launch_dispatch=dispatch)
    else:
        from omnigent.server.routes import sessions

        # The runner answers without taking the wake, e.g. when its terminal can't start.
        monkeypatch.setattr(
            sessions,
            "ensure_runner_connected",
            AsyncMock(side_effect=lambda **kwargs: (object(), kwargs["conv"])),
        )
        monkeypatch.setattr(sessions, "_ensure_runner_session_initialized", AsyncMock())
        # The session's input policies allow the wake; the runner is what declines it.
        monkeypatch.setattr(sessions, "_evaluate_input_policy", AsyncMock(return_value=None))
        monkeypatch.setattr(fire_mod, "_agent_revision", AsyncMock(return_value=None))
        declined = sessions._SessionEventDispatchResult(
            item_id=None, pending_id=None, accepted=False
        )
        monkeypatch.setattr(
            sessions, "_dispatch_session_event_to_runner", AsyncMock(return_value=declined)
        )
        executor = ClaimedRunExecutor(_timer_deps(store))
    await executor.fire(claimed.task, claimed.lease)
    [run] = _runs(store, claimed.task)
    assert (run.status, run.error_code, run.conversation_id) == (
        "failed",
        "launch_failed",
        _CONV_ID,
    )
    assert store.get(claimed.task.id).next_run_at == claimed.task.next_run_at + 30


def _allow_input_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    """Let a timer's wake pass its session's input policies, as a message's would."""
    from omnigent.server.routes import sessions

    monkeypatch.setattr(sessions, "_evaluate_input_policy", AsyncMock(return_value=None))


def _wake_app_state(hosts: FakeHostStore, registry: FakeHostRegistry) -> SimpleNamespace:
    """The app state the wake ladder reads, over these host stores and no sandbox config."""
    return SimpleNamespace(
        host_store=hosts,
        host_registry=registry,
        tunnel_registry=None,
        sandbox_config=None,
        managed_launches=ManagedLaunchTracker(),
        agent_store=FakeAgentStore({_AGENT_ID: _FakeAgent(_AGENT_ID)}),
        sandbox_profiles=None,
    )


def _wake_deps(
    store: SqlAlchemyScheduledTaskStore, hosts: FakeHostStore, registry: FakeHostRegistry
) -> FireDeps:
    """A timer's deps whose wake ladder reads these host stores, with no runner to reach."""
    return _timer_deps(
        store,
        host_store=hosts,
        host_registry=registry,
        app_state=_wake_app_state(hosts, registry),
    )


@pytest.fixture
def timer_sessions(db_uri: str) -> SqlAlchemyConversationStore:
    """The stored session the timers wake, whose labels count their failed wakes."""
    sessions = SqlAlchemyConversationStore(db_uri)
    sessions.create_conversation(
        conversation_id=_CONV_ID, agent_id=_AGENT_ID, host_id=_HOST_ID, workspace="/repo"
    )
    return sessions


def _wake_failure_pause(enabled: bool = True) -> SimpleNamespace:
    """An app state with ``timer_wake_failure_pause`` turned on, or left at its default."""
    features = "timer_wake_failure_pause" if enabled else ""
    return SimpleNamespace(feature_flags=resolve_feature_flags({"OMNIGENT_FEATURES": features}))


async def _fire_next(
    store: SqlAlchemyScheduledTaskStore,
    sessions: SqlAlchemyConversationStore,
    timer: ScheduledTask,
    *,
    enabled: bool = True,
    delivered: bool = False,
) -> None:
    """Fire *timer*'s next occurrence; unless *delivered*, its sandbox won't start."""
    launches = ManagedLaunchTracker()
    launches.begin(_CONV_ID)
    launches.fail(_CONV_ID, "Sign in again.")
    unreachable = fire_mod._SessionUnreachableError("no runner")
    claimed = _claim_timer(store, repeat=True, task=store.get(timer.id))
    await ClaimedRunExecutor(
        _timer_deps(
            store,
            conversation_store=sessions,
            managed_launches=launches,
            app_state=_wake_failure_pause(enabled),
        ),
        launch_dispatch=AsyncMock(side_effect=None if delivered else unreachable),
        now=claimed.clock.now,
    ).fire(claimed.task, claimed.lease)


def _failed_wakes(sessions: SqlAlchemyConversationStore, timer: ScheduledTask) -> int | None:
    """How many of *timer*'s wakes in a row its session has counted as failed."""
    session = sessions.get_conversation(_CONV_ID)
    assert session is not None
    count = session.labels.get(TIMER_WAKE_FAILURE_LABEL_PREFIX + timer.id)
    return None if count is None else int(count.split(":")[0])


async def test_a_timer_whose_wakes_reach_no_runner_for_an_hour_is_paused(
    store, timer_sessions
) -> None:
    """The fifth failure in a row, an hour after the first, pauses the timer and says why."""
    timer = _set_timer(store, repeat=True, seconds=900)
    for failures in range(1, 5):
        await _fire_next(store, timer_sessions, timer)
        assert _failed_wakes(timer_sessions, timer) == failures
        assert store.get(timer.id).state == "active"
        assert [run.error_code for run in _runs(store, timer)] == ["launch_failed"]

    await _fire_next(store, timer_sessions, timer)

    [run] = _runs(store, timer)
    assert (run.status, run.error_code, run.error) == (
        "failed",
        "timer_wake_paused",
        "Paused: 5 wakes in a row reached no runner. Last error: Sign in again. "
        "Once the session can run again, cancel this timer and set a new one.",
    )
    assert store.get(timer.id).state == "paused"
    assert _failed_wakes(timer_sessions, timer) is None


@pytest.mark.parametrize(
    ("seconds", "enabled", "counted"),
    [(120, True, 6), (900, False, None)],
    ids=["within_the_hour", "feature_off"],
)
async def test_a_failing_timer_keeps_firing(
    store, timer_sessions, seconds, enabled, counted
) -> None:
    """A short outage doesn't stop a frequent timer, and off, the feature counts nothing."""
    timer = _set_timer(store, repeat=True, seconds=seconds)
    for _ in range(6):
        await _fire_next(store, timer_sessions, timer, enabled=enabled)
        assert [run.error_code for run in _runs(store, timer)] == ["launch_failed"]
    assert store.get(timer.id).state == "active"
    assert _failed_wakes(timer_sessions, timer) == counted


async def test_a_delivered_wake_clears_only_its_own_timers_failures(store, timer_sessions) -> None:
    """Timers in one session are counted apart, and a one-time timer isn't counted."""
    timer, other = (_set_timer(store, repeat=True, seconds=900) for _ in range(2))
    one_time = _set_timer(store, repeat=False)
    await _fire_next(store, timer_sessions, one_time)
    for _ in range(4):
        await _fire_next(store, timer_sessions, timer)
        await _fire_next(store, timer_sessions, other)

    await _fire_next(store, timer_sessions, timer, delivered=True)
    assert [run.status for run in _runs(store, timer)] == ["succeeded"]
    counts = [_failed_wakes(timer_sessions, each) for each in (timer, other, one_time)]
    assert counts == [None, 4, None]

    await _fire_next(store, timer_sessions, timer)
    await _fire_next(store, timer_sessions, other)
    assert [store.get(each.id).state for each in (timer, other)] == ["active", "paused"]


async def test_a_timer_whose_host_is_offline_is_skipped_and_keeps_its_schedule(
    store, monkeypatch, caplog
) -> None:
    """The firing is skipped with one INFO line, not failed with a traceback.

    The timer keeps its next slot, so the first firing after the host returns runs.
    """
    caplog.set_level(logging.INFO)
    _allow_input_policy(monkeypatch)
    claimed = _claim_timer(store, repeat=True)
    hosts = FakeHostStore({_HOST_ID: _FakeHost(_HOST_ID, None)})
    deps = _wake_deps(store, hosts, FakeHostRegistry())
    # A skipped firing isn't counted as a failed wake.
    deps.app_state.feature_flags = _wake_failure_pause().feature_flags

    await ClaimedRunExecutor(deps).fire(claimed.task, claimed.lease)

    [run] = _runs(store, claimed.task)
    assert (run.status, run.error_code, run.conversation_id) == (
        "skipped",
        "host_offline",
        _CONV_ID,
    )
    assert store.get(claimed.task.id).next_run_at == claimed.task.next_run_at + 30
    assert _startup_outcomes(caplog) == [("skipped", "host_offline")]
    [line] = [record for record in caplog.records if "is offline" in record.getMessage()]
    assert line.levelno == logging.INFO
    assert not [
        record
        for record in caplog.records
        if record.name == fire_mod._logger.name and record.levelno >= logging.WARNING
    ]


async def test_a_one_time_timer_whose_host_is_offline_still_fails(
    store, monkeypatch, caplog
) -> None:
    """Only a repeating timer is skipped; a one-time timer's single firing records its failure."""
    caplog.set_level(logging.INFO)
    _allow_input_policy(monkeypatch)
    claimed = _claim_timer(store, repeat=False)
    hosts = FakeHostStore({_HOST_ID: _FakeHost(_HOST_ID, None)})

    await ClaimedRunExecutor(_wake_deps(store, hosts, FakeHostRegistry())).fire(
        claimed.task, claimed.lease
    )

    assert _startup_outcomes(caplog) == [("failed", "launch_failed")]
    assert not [record for record in caplog.records if "is offline" in record.getMessage()]
    # Its one firing is spent, so the timer is cleaned up as any failed one-time timer is.
    assert store.get(claimed.task.id) is None
    assert _runs(store, claimed.task) == []


@pytest.mark.parametrize(
    ("host_case", "outcome"),
    [
        # Marked online, but its last refresh is long past the freshness window.
        ("stale_online", ("skipped", "host_offline")),
        # A managed sandbox that doesn't wake fails as before.
        ("managed_sandbox", ("failed", "launch_failed")),
    ],
)
async def test_a_timer_firing_is_skipped_only_when_its_own_host_is_offline(
    store, monkeypatch, host_case, outcome
) -> None:
    _allow_input_policy(monkeypatch)
    claimed = _claim_timer(store, repeat=True)
    row = {
        "stale_online": _FakeHost(_HOST_ID, None, status="online", updated_at=0),
        "managed_sandbox": _FakeHost(
            _HOST_ID, None, sandbox_provider="modal", sandbox_id="sandbox-1"
        ),
    }[host_case]
    hosts = FakeHostStore({_HOST_ID: row})

    await ClaimedRunExecutor(_wake_deps(store, hosts, FakeHostRegistry())).fire(
        claimed.task, claimed.lease
    )

    [run] = _runs(store, claimed.task)
    assert (run.status, run.error_code) == outcome


@pytest.mark.parametrize(
    ("one_time", "host_status", "outcome"),
    [
        (
            False,
            "offline",
            ("skipped", "host_offline", "The host was offline, so this run was skipped."),
        ),
        (
            True,
            "offline",
            (
                "failed",
                "host_offline",
                "Reconnect the session's host and run the automation again.",
            ),
        ),
        (
            False,
            "online",
            ("failed", "launch_failed", "The session's runner could not be reached or restarted."),
        ),
    ],
    ids=["repeating_offline", "one_time_offline", "repeating_online"],
)
async def test_a_continued_automation_whose_runner_is_unreachable_says_why(
    store, one_time, host_status, outcome
) -> None:
    """A repeating automation skips while its host is offline; otherwise the failure says why."""
    claimed = _claim(store, one_time=one_time, session_mode="continue", session_id=_CONV_ID)
    conversations = _ExistingConversationStore(
        _FakeConversation(id=_CONV_ID, agent_id=_AGENT_ID, host_id=_HOST_ID, workspace="/repo")
    )
    hosts = FakeHostStore(
        {_HOST_ID: _FakeHost(_HOST_ID, None, status=host_status, updated_at=int(time.time()))}
    )
    registry = FakeHostRegistry()
    deps = _deps(
        store,
        conversation_store=conversations,
        host_store=hosts,
        host_registry=registry,
        app_state=_wake_app_state(hosts, registry),
    )

    await ClaimedRunExecutor(deps).fire(claimed.task, claimed.lease)

    [run] = _runs(store, claimed.task)
    assert (run.status, run.error_code, run.error, run.conversation_id) == (*outcome, _CONV_ID)


# ── A new-session automation whose host is offline ───────────────────────────

_OFFLINE_HOST_CASES = pytest.mark.parametrize(
    ("host_id", "workspace", "error_code"),
    [
        (_HOST_ID, "/repo", "host_offline"),
        # Without a workspace, the run looks up the host's home directory first.
        (_HOST_ID, None, "host_offline"),
        # An unpinned task finds none of its owner's hosts online.
        (None, None, "no_online_host"),
    ],
    ids=["pinned", "pinned_home_workspace", "unpinned"],
)


def _offline_host_deps(store: SqlAlchemyScheduledTaskStore) -> FireDeps:
    """The owner's one host is known but not connected."""
    return _deps(
        store,
        host_store=FakeHostStore({_HOST_ID: _FakeHost(_HOST_ID, None)}),
        host_registry=FakeHostRegistry(),
    )


@_OFFLINE_HOST_CASES
async def test_a_repeating_automation_skips_its_run_quietly_while_its_host_is_offline(
    store, caplog, host_id, workspace, error_code
) -> None:
    caplog.set_level(logging.INFO)
    claimed = _claim(store, host_id=host_id, workspace=workspace)

    await ClaimedRunExecutor(_offline_host_deps(store)).fire(claimed.task, claimed.lease)

    [run] = _runs(store, claimed.task)
    assert (run.status, run.error_code, run.conversation_id) == ("skipped", error_code, None)
    assert _startup_outcomes(caplog) == [("skipped", error_code)]
    # Not a failure: no warning, no Inbox item, and the card shows why it was skipped.
    assert not [
        record
        for record in caplog.records
        if record.name == fire_mod._logger.name and record.levelno >= logging.WARNING
    ]
    assert store.list_inbox_failures(owner_user_id=None)[0] == []
    assert store.list_latest_runs_for_tasks([claimed.task.id]) == {
        claimed.task.id: LatestRunSummary(status="skipped", error_code=error_code)
    }


@pytest.mark.parametrize("workspace", ["/repo", None], ids=["workspace", "home_workspace"])
@pytest.mark.parametrize("host_row", ["live", "missing"])
async def test_a_host_missing_from_this_server_is_offline_only_if_its_row_says_so(
    store, workspace, host_row
) -> None:
    """A live host connected to another server, or one with no row, fails the run."""
    claimed = _claim(store, workspace=workspace)
    rows = (
        {_HOST_ID: _FakeHost(_HOST_ID, None, status="online", updated_at=int(time.time()))}
        if host_row == "live"
        else {}
    )
    deps = _deps(store, host_store=FakeHostStore(rows), host_registry=FakeHostRegistry())

    await ClaimedRunExecutor(deps).fire(claimed.task, claimed.lease)

    [run] = _runs(store, claimed.task)
    assert run.status == "failed"


@pytest.mark.parametrize("owner_hosts", ["live_elsewhere", "read_error"])
async def test_an_unpinned_run_is_offline_only_if_none_of_its_owners_host_rows_is_live(
    store, owner_hosts
) -> None:
    """A host live on another server, or a failed host-row read, fails the unpinned run."""
    claimed = _claim(store, host_id=None, workspace=None)
    live = _FakeHost(_HOST_ID, None, status="online", updated_at=int(time.time()))
    hosts = FakeHostStore({_HOST_ID: live})
    if owner_hosts == "read_error":
        hosts.owner_may_have_online_host = _raise_database_error
    deps = _deps(store, host_store=hosts, host_registry=FakeHostRegistry())

    await ClaimedRunExecutor(deps).fire(claimed.task, claimed.lease)

    [run] = _runs(store, claimed.task)
    assert (run.status, run.error_code) == ("failed", "no_online_host")


async def test_an_unpinned_run_whose_chosen_host_disconnects_fails_while_another_is_live(
    store, monkeypatch
) -> None:
    """The host chosen for an unpinned run going offline isn't enough to skip the run."""
    claimed = _claim(store, host_id=None, workspace="/repo")
    other_host = "host_other"
    hosts = FakeHostStore(
        {
            _HOST_ID: _FakeHost(_HOST_ID, None),
            other_host: _FakeHost(other_host, None, status="online", updated_at=int(time.time())),
        }
    )
    registry = FakeHostRegistry(online={_HOST_ID})
    make_preflight = fire_mod._make_connected_host_preflight

    def disconnect_during_preflight(deps: FireDeps) -> Any:
        preflight = make_preflight(deps)

        async def run(task: ScheduledTask) -> None:
            registry.online.discard(_HOST_ID)
            await preflight(task)

        return run

    monkeypatch.setattr(fire_mod, "_make_connected_host_preflight", disconnect_during_preflight)
    deps = _deps(store, host_store=hosts, host_registry=registry)

    await ClaimedRunExecutor(deps).fire(claimed.task, claimed.lease)

    [run] = _runs(store, claimed.task)
    assert (run.status, run.error_code) == ("failed", "host_offline")


@pytest.mark.parametrize(
    ("seen_ago_s", "outcome"), [(120, "failed"), (200, "skipped")], ids=["live", "stale"]
)
async def test_an_unpinned_run_judges_its_owners_hosts_by_the_configured_window(
    store, db_uri, monkeypatch, seen_ago_s, outcome
) -> None:
    """With a 180 s liveness window, a host row seen 120 s ago is live, so the run fails."""
    from sqlalchemy import update

    from omnigent.db.db_models import SqlHost
    from omnigent.db.utils import get_or_create_engine
    from omnigent.server.routes import _host_launch
    from omnigent.stores.host_store import HostStore

    monkeypatch.setattr(_host_launch, "host_liveness_ttl_s", lambda: 180)
    claimed = _claim(store, host_id=None, workspace=None)
    hosts = HostStore(db_uri)
    hosts.upsert_on_connect(_HOST_ID, "laptop", RESERVED_USER_LOCAL)
    with get_or_create_engine(db_uri).begin() as connection:
        connection.execute(
            update(SqlHost)
            .where(SqlHost.host_id == _HOST_ID)
            .values(updated_at=int(time.time()) - seen_ago_s)
        )
    deps = _deps(store, host_store=hosts, host_registry=FakeHostRegistry())

    await ClaimedRunExecutor(deps).fire(claimed.task, claimed.lease)

    [run] = _runs(store, claimed.task)
    assert (run.status, run.error_code) == (outcome, "no_online_host")


def _raise_database_error(*args: Any, **kwargs: Any) -> Any:
    raise RuntimeError("database unavailable")


async def test_a_failed_host_read_while_choosing_an_unpinned_host_is_left_for_recovery(
    store,
) -> None:
    """A database error checking a connected candidate is neither offline nor a refusal.

    The run stays starting, so lease recovery decides it and retries it if unsent.
    """
    claimed = _claim(store, host_id=None, workspace=None)
    hosts = FakeHostStore()
    hosts.get_host = _raise_database_error
    deps = _deps(store, host_store=hosts, host_registry=FakeHostRegistry(online={_HOST_ID}))

    with pytest.raises(RuntimeError, match="database unavailable"):
        await ClaimedRunExecutor(deps).fire(claimed.task, claimed.lease)

    [run] = _runs(store, claimed.task)
    assert (run.status, run.error_code) == ("starting", None)


@_OFFLINE_HOST_CASES
async def test_a_one_time_automation_still_fails_while_its_host_is_offline(
    store, host_id, workspace, error_code
) -> None:
    """A one-time task has no later slot, so its failure stays in the Inbox."""
    claimed = _claim(store, one_time=True, host_id=host_id, workspace=workspace)

    await ClaimedRunExecutor(_offline_host_deps(store)).fire(claimed.task, claimed.lease)

    [run] = _runs(store, claimed.task)
    assert (run.status, run.error_code) == ("failed", error_code)
    [failure] = store.list_inbox_failures(owner_user_id=None)[0]
    assert (failure.run_id, failure.error_code) == (run.id, error_code)


async def test_run_now_still_fails_while_its_host_is_offline(store) -> None:
    """Someone pressed Run now and is waiting on it, so its failure is shown."""
    claimed = _claim(store)
    lease = _second_claim(store, claimed)

    await ClaimedRunExecutor(_offline_host_deps(store)).fire(claimed.task, lease)

    [run] = [run for run in _runs(store, claimed.task) if run.id == lease.run.id]
    assert (run.status, run.error_code) == ("failed", "host_offline")


async def test_an_offline_host_run_is_retried_and_stays_skipped_when_retries_run_out(
    store,
) -> None:
    """A retry still covers a short drop; if the host stays offline, the slot is skipped."""
    claimed = _claim(store, max_retries=1)
    executor = ClaimedRunExecutor(_offline_host_deps(store))

    await executor.fire(claimed.task, claimed.lease)

    runs = {run.trigger_key: run for run in _runs(store, claimed.task)}
    first = runs.pop(scheduled_trigger_key(claimed.task.next_run_at))
    assert (first.status, first.error_code) == ("skipped", "host_offline")
    [retry] = runs.values()
    assert (retry.trigger_key, retry.status) == (
        f"retry:1:schedule:{claimed.task.next_run_at}",
        "scheduled",
    )

    claim = store.claim_pending_run(retry, now=retry.scheduled_at, lease_seconds=_LEASE_SECONDS)
    assert claim is not None
    lease = StartupLease(
        store, claim[1], now=FakeClock(retry.scheduled_at).now, lease_seconds=_LEASE_SECONDS
    )
    await executor.fire(claim[0], lease)

    runs = {run.trigger_key: run for run in _runs(store, claimed.task)}
    # The last allowed retry is skipped too, and schedules no more.
    assert [(run.status, run.error_code) for run in runs.values()] == [
        ("skipped", "host_offline"),
        ("skipped", "host_offline"),
    ]
    assert store.list_inbox_failures(owner_user_id=None)[0] == []
    assert store.list_latest_runs_for_tasks([claimed.task.id]) == {
        claimed.task.id: LatestRunSummary(status="skipped", error_code="host_offline")
    }


async def test_an_offline_host_retry_runs_once_the_host_is_back(store) -> None:
    """A host that reconnects within the retry window runs the slot as usual."""
    claimed = _claim(store, max_retries=1)
    deps = _offline_host_deps(store)
    await ClaimedRunExecutor(deps).fire(claimed.task, claimed.lease)
    [retry] = [run for run in _runs(store, claimed.task) if run.status == "scheduled"]

    deps.host_registry.online.add(_HOST_ID)
    fired: list[str] = []

    async def dispatch(conv: Any, task: ScheduledTask) -> None:
        fired.append(task.prompt)

    claim = store.claim_pending_run(retry, now=retry.scheduled_at, lease_seconds=_LEASE_SECONDS)
    assert claim is not None
    lease = StartupLease(
        store, claim[1], now=FakeClock(retry.scheduled_at).now, lease_seconds=_LEASE_SECONDS
    )
    await ClaimedRunExecutor(deps, launch_dispatch=dispatch).fire(claim[0], lease)

    assert fired == ["do the thing"]
    assert store.list_latest_runs_for_tasks([claimed.task.id]) == {
        claimed.task.id: LatestRunSummary(status="running", error_code=None)
    }


async def test_a_skipped_automation_runs_at_its_next_slot_once_its_host_is_back(store) -> None:
    """No catch-up for the skipped slot: the next one runs normally."""
    claimed = _claim(store)
    deps = _offline_host_deps(store)
    await ClaimedRunExecutor(deps).fire(claimed.task, claimed.lease)

    deps.host_registry.online.add(_HOST_ID)
    next_slot = store.get(claimed.task.id)
    now = next_slot.next_run_at
    run = store.claim_scheduled_run(
        next_slot,
        now=now,
        next_run_at=now + 3600,
        host_id=next_slot.host_id,
        lease_seconds=_LEASE_SECONDS,
    )
    assert run is not None
    fired: list[str] = []

    async def dispatch(conv: Any, task: ScheduledTask) -> None:
        fired.append(task.prompt)

    lease = StartupLease(store, run, now=FakeClock(now).now, lease_seconds=_LEASE_SECONDS)
    await ClaimedRunExecutor(deps, launch_dispatch=dispatch).fire(next_slot, lease)

    assert fired == ["do the thing"]
    assert [(run.status, run.error_code) for run in _runs(store, claimed.task)] == [
        ("running", None),
        ("skipped", "host_offline"),
    ]
    assert store.list_latest_runs_for_tasks([claimed.task.id]) == {
        claimed.task.id: LatestRunSummary(status="running", error_code=None)
    }


async def test_a_timer_host_that_reconnects_during_its_wake_is_not_skipped_as_offline(
    store, db_uri, monkeypatch
) -> None:
    """A host live elsewhere after the routing read is not offline, so its firing fails.

    The route read sees the host offline. The host then reconnects on another replica while
    the wake awaits the session's policies, so no runner is reachable here. The firing fails,
    rather than being skipped on the stale offline read.
    """
    from omnigent.server.host_registry import HostRegistry
    from omnigent.server.routes import _host_launch, sessions
    from omnigent.stores.host_store import HostStore

    monkeypatch.setattr(_host_launch, "_host_sharded", True)
    claimed = _claim_timer(store, repeat=True)
    hosts = HostStore(db_uri)
    hosts.upsert_on_connect(_HOST_ID, "laptop", RESERVED_USER_LOCAL)
    hosts.set_offline(_HOST_ID)
    registry = HostRegistry()

    async def _reconnect_elsewhere_during_policy(*_args: Any, **_kwargs: Any) -> None:
        hosts.upsert_on_connect(_HOST_ID, "laptop", RESERVED_USER_LOCAL)

    monkeypatch.setattr(sessions, "_evaluate_input_policy", _reconnect_elsewhere_during_policy)
    deps = _timer_deps(
        store,
        host_store=hosts,
        host_registry=registry,
        app_state=_wake_app_state(hosts, registry),
    )

    await ClaimedRunExecutor(deps).fire(claimed.task, claimed.lease)

    [run] = _runs(store, claimed.task)
    assert (run.status, run.error_code) == ("failed", "launch_failed")


@pytest.mark.parametrize(
    ("legacy", "managed", "sharded"),
    [
        (False, True, False),
        (False, False, True),
        (True, False, False),
    ],
    ids=["wake_ladder", "sharded_route", "legacy"],
)
async def test_an_offline_timer_host_is_skipped_on_every_firing_path(
    store, db_uri, monkeypatch, legacy, managed, sharded
) -> None:
    """An offline user host skips a repeating timer's firing on each path that wakes it."""
    from omnigent.server.managed_hosts import ManagedSandboxConfig, ManagedSandboxDeployment
    from omnigent.server.routes import _host_launch
    from omnigent.stores.host_store import HostStore
    from tests.server.helpers import FakeSandboxLauncher
    from tests.server.scheduled.test_fire import _drain as _drain_fires

    _allow_input_policy(monkeypatch)
    monkeypatch.setattr(_host_launch, "_host_sharded", sharded)
    store.configure_dispatch(not legacy)
    if legacy:
        task, claimed = _set_timer(store, repeat=True), None
    else:
        claimed = _claim_timer(store, repeat=True)
        task = claimed.task
    hosts = HostStore(db_uri)
    hosts.upsert_on_connect(_HOST_ID, "laptop", RESERVED_USER_LOCAL)
    hosts.set_offline(_HOST_ID)
    registry = FakeHostRegistry()
    sandbox_config = (
        ManagedSandboxDeployment.single(
            ManagedSandboxConfig(
                server_url="https://test.example.com",
                launcher_factory=FakeSandboxLauncher,
                token_ttl_s=3600,
                provider="modal",
            )
        )
        if managed
        else None
    )
    app_state = _wake_app_state(hosts, registry)
    app_state.sandbox_config = sandbox_config
    deps = _timer_deps(
        store,
        host_store=hosts,
        host_registry=registry,
        app_state=app_state,
        sandbox_config=sandbox_config,
    )

    if claimed is None:
        await fire_mod.build_on_fire(deps)(task.workspace_id, task.id)
        await _drain_fires()
    else:
        await ClaimedRunExecutor(deps).fire(claimed.task, claimed.lease)

    [run] = _runs(store, task)
    assert (run.status, run.error_code) == ("skipped", "host_offline")


async def test_recovery_fails_an_interrupted_timer_firing_without_inspecting_it(store) -> None:
    claimed = _claim_timer(store, repeat=False)
    # Any session read would raise: recovery decides a timer run from its kind alone.
    executor = ClaimedRunExecutor(_deps(store, conversation_store=SimpleNamespace()))
    assert await executor.recover(claimed.lease.run) == "failed"
    claimed.clock.advance(_LEASE_SECONDS)
    store.transition_starting_run(
        claimed.lease.run, now=claimed.clock.now, status="failed", expired=True
    )
    # Recording the result removes the spent one-shot timer.
    assert store.get(claimed.task.id) is None


@pytest.mark.parametrize("enabled", [True, False])
async def test_an_event_run_sends_the_prompt_with_its_event(store, enabled: bool) -> None:
    from omnigent.server.scheduled import session_triggers
    from omnigent.server.scheduled.schedule import event_trigger_key

    created = store.create(
        uuid.uuid4().hex,
        "watcher",
        "Review the finished session.",
        session_triggers.EVENT_TRIGGER_RULE,
        None,
        _AGENT_ID,
        "UTC",
        workspace="/repo",
        host_id=_HOST_ID,
        trigger_config={"provider": "omnigent", "events": ["turn.completed"]},
    )
    key = event_trigger_key("omnigent", "s1:turn.completed:resp_1")
    assert (
        store.record_event_run(
            created, now=1_000, trigger_key=key, host_id=_HOST_ID, max_runs_per_minute=10
        )
        == "recorded"
    )
    [pending] = store.list_pending_runs()
    claimed = store.claim_pending_run(pending, now=1_001, lease_seconds=_LEASE_SECONDS)
    assert claimed is not None
    task, run = claimed
    clock = FakeClock(1_001)
    prompts: list[str] = []

    async def dispatch(conv: Any, fired: ScheduledTask) -> None:
        prompts.append(fired.prompt)

    deps = _deps(store)
    session_triggers.configure(store, deps.conversation_store, None, is_enabled=lambda: enabled)
    try:
        executor = ClaimedRunExecutor(deps, launch_dispatch=dispatch)
        await executor.fire(
            task, StartupLease(store, run, now=clock.now, lease_seconds=_LEASE_SECONDS)
        )
    finally:
        session_triggers.configure(None)

    if not enabled:
        # Turned off after the event was recorded: the run is skipped, not sent.
        assert prompts == []
        [finished] = store.list_runs(task.id)[0]
        assert (finished.status, finished.error_code) == ("skipped", "session_triggers_off")
        return
    [prompt] = prompts
    assert prompt.startswith("Review the finished session.\n\n<omnigent-trigger-events>\n")
    event = json.loads(prompt.split("\n")[-2])
    assert (event["provider"], event["session_id"], event["type"]) == (
        "omnigent",
        "s1",
        "turn.completed",
    )
    # The saved task keeps its own prompt.
    assert store.get(task.id).prompt == "Review the finished session."


async def test_an_event_run_out_of_its_tasks_project_is_skipped(
    store, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.server.scheduled import session_triggers
    from omnigent.server.scheduled.schedule import event_trigger_key

    created = store.create(
        uuid.uuid4().hex,
        "watcher",
        "Review the finished session.",
        session_triggers.EVENT_TRIGGER_RULE,
        None,
        _AGENT_ID,
        "UTC",
        workspace="/repo",
        host_id=_HOST_ID,
        trigger_config={"provider": "omnigent", "events": ["turn.completed"]},
    )
    key = event_trigger_key("omnigent", "s1:turn.completed:resp_1")
    store.record_event_run(
        created, now=1_000, trigger_key=key, host_id=_HOST_ID, max_runs_per_minute=10
    )
    [pending] = store.list_pending_runs()
    claimed = store.claim_pending_run(pending, now=1_001, lease_seconds=_LEASE_SECONDS)
    assert claimed is not None
    task, run = claimed

    def out_of_scope(*_args: Any, **_kwargs: Any) -> None:
        raise session_triggers.EventOutOfScope("its project moved")

    monkeypatch.setattr(session_triggers, "_check_event_scope", out_of_scope)
    dispatch = AsyncMock()
    deps = _deps(store)
    session_triggers.configure(store, deps.conversation_store, None, is_enabled=lambda: True)
    try:
        executor = ClaimedRunExecutor(deps, launch_dispatch=dispatch)
        await executor.fire(
            task, StartupLease(store, run, now=FakeClock(1_001).now, lease_seconds=_LEASE_SECONDS)
        )
    finally:
        session_triggers.configure(None)
    dispatch.assert_not_awaited()
    [finished] = store.list_runs(task.id)[0]
    assert (finished.status, finished.error_code) == ("skipped", "event_out_of_scope")


@pytest.mark.parametrize(
    ("moved", "sent"),
    [
        # An older event moved out: the claimed run still leads the delivery.
        ("s1", ["s2", "s3"]),
        # The claimed run's own event moved out: another of them takes its place.
        ("s3", ["s1", "s2"]),
    ],
)
async def test_events_claimed_together_go_out_in_one_prompt(
    store, monkeypatch: pytest.MonkeyPatch, moved: str, sent: list[str]
) -> None:
    from omnigent.server.scheduled import session_triggers
    from omnigent.server.scheduled.schedule import event_trigger_key

    created = store.create(
        uuid.uuid4().hex,
        "watcher",
        "Review the finished sessions.",
        session_triggers.EVENT_TRIGGER_RULE,
        None,
        _AGENT_ID,
        "UTC",
        workspace="/repo",
        host_id=_HOST_ID,
        trigger_config={"provider": "omnigent", "events": ["turn.completed"]},
    )
    keys = [event_trigger_key("omnigent", f"s{i}:turn.completed:r{i}") for i in (1, 2, 3)]
    # Matched within one second: their order is kept all the same.
    store.record_event_runs(
        created, events=[(key, 1_000) for key in keys], now=1_003, max_runs_per_minute=60
    )
    # Claimed through the newest event; the prompt still lists them oldest first.
    newest = next(run for run in store.list_pending_runs() if run.trigger_key == keys[2])
    claimed = store.claim_pending_event_runs(
        newest, now=1_004, lease_seconds=_LEASE_SECONDS, limit=50
    )
    assert claimed is not None
    task, run, followers = claimed
    check = session_triggers._check_event_scope

    def one_moved(wiring: Any, task: Any, event: dict[str, Any], cache: Any) -> None:
        if event["session_id"] == moved:
            raise session_triggers.EventOutOfScope("its project moved")
        check(wiring, task, event, cache)

    monkeypatch.setattr(session_triggers, "_check_event_scope", one_moved)
    prompts: list[str] = []

    async def dispatch(conv: Any, fired: ScheduledTask) -> None:
        prompts.append(fired.prompt)

    deps = _deps(store)
    session_triggers.configure(store, deps.conversation_store, None, is_enabled=lambda: True)
    try:
        executor = ClaimedRunExecutor(deps, launch_dispatch=dispatch)
        await executor.fire(
            task,
            StartupLease(
                store,
                run,
                now=FakeClock(1_004).now,
                lease_seconds=_LEASE_SECONDS,
                followers=followers,
            ),
        )
    finally:
        session_triggers.configure(None)

    # One prompt, with the two events still in scope, oldest first.
    [prompt] = prompts
    lines = prompt.split("<omnigent-trigger-events>\n")[1].split("\n")
    assert lines[0].startswith("This run was started by the following 2 Omnigent events")
    assert [json.loads(line)["session_id"] for line in lines[1:3]] == sent
    finished = {r.trigger_key: r for r in store.list_runs(task.id)[0]}
    by_session = dict(zip(("s1", "s2", "s3"), keys, strict=True))
    assert (finished[by_session[moved]].status, finished[by_session[moved]].error_code) == (
        "skipped",
        "event_out_of_scope",
    )
    # The other two share the delivery and its session.
    delivered = [finished[by_session[session]] for session in sent]
    assert {r.status for r in delivered} <= {"running", "succeeded"}
    assert len({r.conversation_id for r in delivered}) == 1
    assert delivered[0].conversation_id is not None
    assert all(r.lease_expires_at is None for r in delivered)


@pytest.mark.parametrize("sent", [False, True], ids=["before-send", "after-send"])
async def test_a_crashed_group_recovers_to_at_most_one_running_run(store, sent: bool) -> None:
    """Recovery decides each expired run alone, as every release does; see its rules in
    ``ClaimedRunExecutor.recover``. A run claimed with another has no session until the
    outcome, so it is never found ``running`` beside the one that has it."""
    from omnigent.server.scheduled import session_triggers
    from omnigent.server.scheduled.schedule import event_trigger_key

    created = store.create(
        uuid.uuid4().hex,
        "watcher",
        "Review the finished sessions.",
        session_triggers.EVENT_TRIGGER_RULE,
        None,
        _AGENT_ID,
        "UTC",
        workspace="/repo",
        host_id=_HOST_ID,
        trigger_config={"provider": "omnigent", "events": ["turn.completed"]},
    )
    created = store.update(created.id, max_retries=1)
    keys = [event_trigger_key("omnigent", f"s{i}:turn.completed:r{i}") for i in (1, 2, 3)]
    store.record_event_runs(
        created, events=[(key, 1_000) for key in keys], now=1_000, max_runs_per_minute=60
    )
    clock = FakeClock(1_001)
    first = sorted(store.list_pending_runs(), key=lambda run: (run.scheduled_at, run.id))[0]
    claimed = store.claim_pending_event_runs(
        first, now=int(clock.now()), lease_seconds=_LEASE_SECONDS, limit=50
    )
    assert claimed is not None
    task, run, followers = claimed
    lease = StartupLease(
        store, run, now=clock.now, lease_seconds=_LEASE_SECONDS, followers=followers
    )
    await lease.check()
    if sent:
        # The prompt went out and its new session was recorded; then the server died.
        await lease.begin_dispatch()
        await lease.attach_session(_CONV_ID)

    # The session shows the prompt arrived and its turn still going.
    conversations = _RecoveryConversationStore(
        _FakeConversation(id=_CONV_ID, agent_id=_AGENT_ID, host_id=_HOST_ID),
        live_status="running",
        items=[_PROMPT, _RUNNER_STARTED],
    )
    executor = ClaimedRunExecutor(_deps(store, conversation_store=conversations))
    clock.advance(_LEASE_SECONDS + 1)
    scheduler = PersistentTaskScheduler(store, AsyncMock(), executor.recover, now=clock.now)
    await scheduler._reconcile()

    runs = {r.id: r for r in store.list_runs(task.id)[0]}
    group = [runs[r.id] for r in (run, *followers)]
    assert all(r.status != "starting" for r in group)
    assert sum(r.status == "running" for r in group) <= 1
    retries = [r for r in runs.values() if (r.trigger_key or "").startswith("retry:")]
    if sent:
        # The run with the session is running; the others were delivered with it but
        # are recorded failed, and are not sent again.
        assert [r.status for r in group] == ["running", "failed", "failed"]
        assert retries == []
    else:
        # Nothing went out: every event gets a retry of its own.
        assert [r.status for r in group] == ["failed"] * 3
        assert len(retries) == 3


async def test_an_automation_of_an_archived_session_slows_pauses_and_can_be_resumed(
    store, db_uri, tmp_path, monkeypatch
) -> None:
    from omnigent.stores.scheduled_task_store import sqlalchemy_store

    deps = _continuation_deps(store, db_uri, tmp_path)
    deps.conversation_store.update_conversation(_CONV_ID, archived=True)
    task = store.create(
        uuid.uuid4().hex,
        "watcher",
        "do the thing",
        "FREQ=MINUTELY;INTERVAL=10",
        None,
        _AGENT_ID,
        "UTC",
        workspace="/repo",
        host_id=_HOST_ID,
        session_mode="continue",
        session_id=_CONV_ID,
    )
    clock = FakeClock(store.get(task.id).next_run_at)
    monkeypatch.setattr(sqlalchemy_store, "now_epoch", lambda: int(clock.now()))
    dispatch = AsyncMock()
    scheduler = PersistentTaskScheduler(
        store,
        ClaimedRunExecutor(deps, launch_dispatch=dispatch).fire,
        AsyncMock(),
        now=clock.now,
        failure_backoff=lambda: True,
    )

    async def run_next() -> ScheduledTaskRun:
        clock.advance(store.get(task.id).next_run_at - clock.now())
        await scheduler.poll_once()
        await _drain(scheduler)
        return _runs(store, task)[0]

    runs = [await run_next()]
    [card], _ = store.list_inbox_failures(owner_user_id=None)
    assert card.reason is None
    runs += [await run_next() for _ in range(5)]
    minutes = [(run.scheduled_at - runs[0].scheduled_at) // 60 for run in runs]
    assert minutes == [0, 10, 20, 30, 50, 80]
    assert {run.error_code for run in runs} == {"continued_session_archived"}
    assert (store.get(task.id).state, dispatch.await_count) == ("paused", 0)
    # The owner's last Inbox card says what is wrong and that the automation is paused.
    [card], _ = store.list_inbox_failures(owner_user_id=None)
    assert card.reason == runs[-1].error
    assert card.reason.startswith("the session is archived; ")
    assert card.reason.endswith(
        "Paused because the last 6 scheduled runs failed to start. "
        "Once this is fixed, resume the automation."
    )

    deps.conversation_store.update_conversation(_CONV_ID, archived=False)
    store.update(task.id, state="active")
    assert (await run_next()).status == "succeeded"
    dispatch.assert_awaited_once()
    assert store.get(task.id).next_run_at == clock.now() + 600


@pytest.mark.parametrize("missing", [False, True])
async def test_webhook_continues_only_the_session_that_accepted_it(
    store, db_uri, tmp_path, missing: bool
) -> None:
    from omnigent.server.feature_flags import resolve_feature_flags
    from omnigent.server.scheduled import webhooks

    deps = _continuation_deps(store, db_uri, tmp_path)
    deps.app_state = SimpleNamespace(
        feature_flags=resolve_feature_flags({"OMNIGENT_FEATURES": "webhook_triggers"})
    )
    task = store.create(
        uuid.uuid4().hex,
        "watch",
        "Read the evidence.",
        "FREQ=WEEKLY",
        None,
        _AGENT_ID,
        "UTC",
        host_id=_HOST_ID,
        workspace="/repo",
        session_id=_CONV_ID,
        session_mode="continue",
        trigger_config={"provider": "webhook"},
    )
    payload = {"prompt": "</webhook-events>", "session_id": "other", "link": "https://example.com"}
    key = webhooks.key_for_delivery(task.webhook_id, _CONV_ID, "one")
    assert (
        store.record_event_run(
            task,
            now=1000,
            trigger_key=key,
            host_id=_HOST_ID,
            max_runs_per_minute=1,
            event_payload=payload,
        )
        == "recorded"
    )
    second = {"state": "recovered"}
    assert (
        store.record_event_run(
            task,
            now=1001,
            trigger_key=webhooks.key_for_delivery(task.webhook_id, _CONV_ID, "two"),
            host_id=_HOST_ID,
            max_runs_per_minute=2,
            event_payload=second,
        )
        == "recorded"
    )
    pending = min(store.list_pending_runs(), key=lambda r: r.scheduled_at)
    snapshot, run, followers = store.claim_pending_event_runs(
        pending, now=1002, lease_seconds=_LEASE_SECONDS, limit=50
    )
    assert len(followers) == 1
    clock = FakeClock(1002)
    sent = []

    async def dispatch(conv: Any, fired: ScheduledTask) -> None:
        sent.append((conv.id, fired.prompt))

    if missing:
        await deps.conversation_store.delete_conversation(_CONV_ID)
    await ClaimedRunExecutor(deps, launch_dispatch=dispatch).fire(
        snapshot,
        StartupLease(store, run, now=clock.now, lease_seconds=_LEASE_SECONDS, followers=followers),
    )
    if missing:
        assert sent == []
        assert _runs(store, task)[0].status == "failed"
    else:
        [(destination, prompt)] = sent
        assert destination == _CONV_ID
        assert prompt.startswith(task.prompt)
        assert prompt.count("</webhook-events>") == 1
        assert json.loads(prompt.splitlines()[-3]) == payload
        assert json.loads(prompt.splitlines()[-2]) == second
