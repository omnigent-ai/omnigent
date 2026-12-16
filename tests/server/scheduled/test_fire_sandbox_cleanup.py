"""Scheduled sandbox cleanup through real stores and a controlled provider."""

from __future__ import annotations

import asyncio
import logging
import threading
import time
import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import update

from omnigent.db.db_models import SqlConversation
from omnigent.db.utils import get_or_create_engine
from omnigent.entities import ScheduledTaskRun
from omnigent.entities.conversation import MessageData, NewConversationItem
from omnigent.server.feature_flags import resolve_feature_flags
from omnigent.server.managed_hosts import (
    ManagedSandboxConfig,
    ManagedSandboxDeployment,
    terminate_managed_host,
)
from omnigent.server.routes._sessions import common as session_common
from omnigent.server.scheduled import fire as fire_mod
from omnigent.server.scheduled.dispatch_scheduler import StartupLease
from omnigent.server.scheduled.fire import FireDeps
from omnigent.server.scheduled.schedule import continued_sandbox_host_id
from omnigent.stores.conversation_store import PENDING_INPUT_RESPONSE_ID
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.host_store import HostStore
from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore
from tests._helpers.statements import recorded_statements
from tests.server.helpers import FakeSandboxLauncher
from tests.server.scheduled.test_scheduler import FakeClock

_AGENT_ID = uuid.uuid5(uuid.NAMESPACE_DNS, "sandbox-cleanup-agent").hex
_LEASE_SECONDS = 120
_FLAG_ON = {"OMNIGENT_FEATURES": "scheduled_run_sandbox_cleanup"}
# Newer than every seeded earlier run, so it is the task's newest run.
_CURRENT_SCHEDULED_AT = 2_000_000_000


class _ControlledLauncher(FakeSandboxLauncher):
    """A provider whose teardown can be held, and can fail for chosen sandboxes."""

    def __init__(self, *, held: bool = False) -> None:
        super().__init__()
        self.entered = threading.Event()
        self.release = threading.Event()
        if not held:
            self.release.set()
        self.fail_ids: set[str] = set()

    def terminate(self, sandbox_id: str) -> None:
        self.entered.set()
        self.release.wait(10)
        if sandbox_id in self.fail_ids:
            raise RuntimeError("provider refused the teardown")
        super().terminate(sandbox_id)


@pytest.fixture
def store(db_uri: str) -> SqlAlchemyScheduledTaskStore:
    scheduled = SqlAlchemyScheduledTaskStore(db_uri)
    scheduled.configure_dispatch(True)
    return scheduled


def _make_env(
    db_uri: str,
    store: SqlAlchemyScheduledTaskStore,
    launcher: _ControlledLauncher,
    *,
    conversation_db_uri: str | None = None,
):
    config = ManagedSandboxDeployment.single(
        ManagedSandboxConfig(
            server_url="https://test.example.com",
            launcher_factory=lambda: launcher,
            token_ttl_s=3600,
            provider="modal",
        )
    )
    return SimpleNamespace(
        db_uri=db_uri,
        conversation_db_uri=conversation_db_uri or db_uri,
        store=store,
        hosts=HostStore(db_uri),
        conversations=SqlAlchemyConversationStore(
            db_uri, conversation_storage_location=conversation_db_uri
        ),
        launcher=launcher,
        config=config,
    )


@pytest.fixture
def env(db_uri: str, store: SqlAlchemyScheduledTaskStore):
    return _make_env(db_uri, store, _ControlledLauncher())


def _deps(env: Any, *, enabled: bool = True) -> FireDeps:
    flags = resolve_feature_flags(_FLAG_ON if enabled else {})
    return FireDeps(
        scheduled_task_store=env.store,
        agent_store=None,
        conversation_store=env.conversations,
        permission_store=None,
        host_store=env.hosts,
        host_registry=None,
        sandbox_config=env.config,
        app_state=SimpleNamespace(feature_flags=flags),
    )


def _task(store: SqlAlchemyScheduledTaskStore, *, session_mode: str = "new") -> Any:
    kwargs: dict[str, Any] = {"execution_target": "managed_sandbox", "host_id": None}
    kwargs["workspace"] = None
    if session_mode == "continue":
        kwargs["session_mode"] = "continue"
    created = store.create(
        uuid.uuid4().hex,
        "nightly",
        "do the thing",
        "FREQ=HOURLY",
        None,
        _AGENT_ID,
        "UTC",
        **kwargs,
    )
    return store.get(created.id)


def _managed_host(env: Any, host_id: str | None = None):
    host_id = host_id or uuid.uuid4().hex
    return env.hosts.register_managed_host(
        host_id=host_id,
        name=f"box-{host_id[:12]}",
        user_id="local",
        token="test-token",
        provider="modal",
        sandbox_id=f"sb-{host_id[:12]}",
        token_expires_at=int(time.time()) + 3600,
    )


def _age(env: Any, conversation_id: str, seconds: int) -> None:
    """Set a session's ``updated_at`` *seconds* in the past, as an idle session has it."""
    with get_or_create_engine(env.conversation_db_uri).begin() as connection:
        connection.execute(
            update(SqlConversation)
            .where(SqlConversation.id == conversation_id)
            .values(updated_at=int(time.time()) - seconds)
        )


def _session(env: Any, host_id: str | None, *, idle: bool = True) -> str:
    """A session bound to *host_id*; idle sessions are an hour old, recent ones are not aged."""
    conversation = env.conversations.create_conversation(host_id=host_id, workspace="/workspace")
    if idle:
        _age(env, conversation.id, 3600)
    return conversation.id


def _run(
    store: SqlAlchemyScheduledTaskStore,
    task: Any,
    conversation_id: str | None,
    *,
    scheduled_at: int,
    status: str = "succeeded",
) -> ScheduledTaskRun:
    """A legacy-shaped run row: it records a session but no host."""
    return store.create_run(
        uuid.uuid4().hex,
        task.id,
        status,
        scheduled_at,
        conversation_id=conversation_id,
        fired_at=scheduled_at,
        finished_at=scheduled_at if status == "succeeded" else None,
    )


async def _claimed_run(env: Any, task_id: str, host_id: str, conversation_id: str) -> None:
    """Claim the task's next occurrence on *host_id* and finish it as a succeeded run."""
    task = env.store.get(task_id)
    clock = FakeClock(task.next_run_at)
    run = env.store.claim_scheduled_run(
        task,
        now=task.next_run_at,
        next_run_at=task.next_run_at + 3600,
        host_id=host_id,
        lease_seconds=_LEASE_SECONDS,
    )
    assert run is not None
    lease = StartupLease(env.store, run, now=clock.now, lease_seconds=_LEASE_SECONDS)
    await lease.attach_session(conversation_id)
    await lease.finish("running", conversation_id=conversation_id)
    env.store.update_run(run.id, status="succeeded", finished_at=int(clock.now()))


def _current_run(env: Any, task: Any) -> ScheduledTaskRun:
    return _run(env.store, task, None, scheduled_at=_CURRENT_SCHEDULED_AT, status="running")


def _admit_user_turn(env: Any, conversation_id: str) -> None:
    """Admission as a message send does it: an item append that bumps ``updated_at``."""
    env.conversations.append(
        conversation_id,
        [
            NewConversationItem(
                type="message",
                response_id=f"turn_{uuid.uuid4().hex}",
                data=MessageData(role="user", content=[{"type": "input_text", "text": "hello"}]),
            )
        ],
    )


def _queue_pending_input(env: Any, conversation_id: str) -> None:
    """A message a user queued while the session was busy: a pending startup input."""
    env.conversations.append(
        conversation_id,
        [
            NewConversationItem(
                type="message",
                response_id=PENDING_INPUT_RESPONSE_ID,
                stable_id=uuid.uuid4().hex,
                data=MessageData(role="user", content=[{"type": "input_text", "text": "next"}]),
            )
        ],
    )


def _kept(env: Any, host: Any) -> bool:
    return env.hosts.get_host(host.host_id) is not None


# ── Eligibility, through the real stores ─────────────────────────────────────


@pytest.mark.parametrize(
    ("case", "torn"),
    [
        ("idle_legacy_run", True),
        ("idle_claimed_run", True),
        ("recent_activity", False),
        ("stored_running", False),
        ("stored_waiting", False),
        ("stale_idle_cache_stored_running", False),
        ("pending_input", False),
        ("unfinished_run", False),
        ("user_host", False),
        ("continue_mode_host", False),
        ("bound_to_another_session", False),
    ],
)
async def test_eligibility_grid(env, store, monkeypatch, case: str, torn: bool) -> None:
    task = _task(store)
    if case == "continue_mode_host":
        host = _managed_host(env, continued_sandbox_host_id(task.id, task.workspace_id))
    elif case == "user_host":
        host = env.hosts.upsert_on_connect(uuid.uuid4().hex, "laptop", "local")
    else:
        host = _managed_host(env)
    conversation = _session(env, host.host_id, idle=case != "recent_activity")
    if case == "idle_claimed_run":
        await _claimed_run(env, task.id, host.host_id, conversation)
    elif case == "unfinished_run":
        _run(store, task, conversation, scheduled_at=1000, status="running")
    else:
        _run(store, task, conversation, scheduled_at=1000)
    if case == "stored_running":
        env.conversations.set_session_live_status(conversation, "running")
    elif case == "stored_waiting":
        env.conversations.set_session_live_status(conversation, "waiting")
    elif case == "stale_idle_cache_stored_running":
        env.conversations.set_session_live_status(conversation, "running")
        monkeypatch.setitem(session_common._session_status_cache, conversation, "idle")
    elif case == "pending_input":
        _queue_pending_input(env, conversation)
        _age(env, conversation, 3600)  # queuing advances updated_at; age it after
    elif case == "bound_to_another_session":
        _session(env, host.host_id)  # a peer session still uses the sandbox

    await fire_mod._free_earlier_run_sandboxes(_deps(env), task, _current_run(env, task).id)

    if torn:
        assert env.hosts.get_host(host.host_id) is None
        assert env.launcher.terminated == [host.sandbox_id]
        assert env.conversations.get_conversation(conversation, label_keys=()).host_id is None
    else:
        assert _kept(env, host)
        assert env.launcher.terminated == []
        assert (
            env.conversations.get_conversation(conversation, label_keys=()).host_id == host.host_id
        )


# ── Ordering, cap, window, and budget ────────────────────────────────────────


async def test_earlier_runs_are_torn_down_newest_first_and_capped_at_ten(env, store) -> None:
    task = _task(store)
    hosts = []
    for index in range(12):
        host = _managed_host(env)
        hosts.append(host)
        _run(store, task, _session(env, host.host_id), scheduled_at=1000 + index)

    await fire_mod._free_earlier_run_sandboxes(_deps(env), task, _current_run(env, task).id)

    newest_ten = list(reversed(hosts))[:10]
    assert env.launcher.terminated == [host.sandbox_id for host in newest_ten]
    assert all(env.hosts.get_host(host.host_id) is None for host in newest_ten)
    assert all(_kept(env, host) for host in hosts[:2])


async def test_the_current_run_does_not_count_toward_the_scan_window(env, store) -> None:
    task = _task(store)
    target = _managed_host(env)
    _run(store, task, _session(env, target.host_id), scheduled_at=500)
    for index in range(99):  # 99 earlier runs with no sandbox, newer than the target
        _run(store, task, None, scheduled_at=1000 + index)

    await fire_mod._free_earlier_run_sandboxes(_deps(env), task, _current_run(env, task).id)

    # The target is the 100th earlier run, so it is still inside the window.
    assert env.launcher.terminated == [target.sandbox_id]


async def test_the_current_run_is_never_torn_down_even_when_it_is_finished(env, store) -> None:
    task = _task(store)
    current_host = _managed_host(env)
    current = _run(
        store, task, _session(env, current_host.host_id), scheduled_at=_CURRENT_SCHEDULED_AT
    )
    older_host = _managed_host(env)
    _run(store, task, _session(env, older_host.host_id), scheduled_at=1000)

    await fire_mod._free_earlier_run_sandboxes(_deps(env), task, current.id)

    assert _kept(env, current_host)
    assert env.launcher.terminated == [older_host.sandbox_id]


async def test_another_tasks_runs_are_never_listed(env, store) -> None:
    task = _task(store)
    other = _task(store)
    other_host = _managed_host(env)
    _run(store, other, _session(env, other_host.host_id), scheduled_at=1000)

    await fire_mod._free_earlier_run_sandboxes(_deps(env), task, _current_run(env, task).id)

    assert _kept(env, other_host)
    assert env.launcher.terminated == []


async def test_continue_mode_tasks_are_not_cleaned_up(env, store) -> None:
    task = _task(store, session_mode="continue")
    host = _managed_host(env)
    _run(store, task, _session(env, host.host_id), scheduled_at=1000)

    await fire_mod._free_earlier_run_sandboxes(_deps(env), task, _current_run(env, task).id)

    assert _kept(env, host)
    assert env.launcher.terminated == []


async def test_a_failed_teardown_does_not_stop_the_rest_or_fail_the_fire(db_uri, store) -> None:
    launcher = _ControlledLauncher()
    env = _make_env(db_uri, store, launcher)
    task = _task(store)
    failing = _managed_host(env)
    healthy = _managed_host(env)
    _run(store, task, _session(env, healthy.host_id), scheduled_at=1000)
    _run(store, task, _session(env, failing.host_id), scheduled_at=1001)
    launcher.fail_ids.add(failing.sandbox_id)

    await fire_mod._free_earlier_run_sandboxes(_deps(env), task, _current_run(env, task).id)

    # Provider errors are best-effort in teardown: the healthy run is still torn down, and the
    # failing one stays a tombstone with its sandbox id for a later retry.
    assert launcher.terminated == [healthy.sandbox_id]
    assert env.hosts.get_host(failing.host_id) is None
    tombstone = env.hosts.get_host(failing.host_id, include_deleted=True)
    assert tombstone is not None and tombstone.sandbox_id == failing.sandbox_id


async def test_budget_exhausted_before_any_teardown_starts_none(
    env, store, monkeypatch, caplog
) -> None:
    caplog.set_level(logging.WARNING)
    monkeypatch.setattr(fire_mod, "SANDBOX_CLEANUP_BUDGET_S", 0.0)
    task = _task(store)
    host = _managed_host(env)
    _run(store, task, _session(env, host.host_id), scheduled_at=1000)

    await fire_mod._free_earlier_run_sandboxes(_deps(env), task, _current_run(env, task).id)

    assert _kept(env, host)
    assert env.launcher.terminated == []
    assert "cleanup budget" in caplog.text


# ── Admission races, deterministic, real stores ──────────────────────────────


async def test_a_resume_admitted_before_retirement_keeps_the_sandbox(env, store) -> None:
    host = _managed_host(env)
    conversation = _session(env, host.host_id)
    observed = env.conversations.get_conversation(conversation, label_keys=()).updated_at

    _admit_user_turn(env, conversation)  # the user resumes after the candidate was read
    tombstone = env.conversations.retire_idle_run_sandbox(
        host.host_id,
        expected_host=host,
        conversation_id=conversation,
        observed_updated_at=observed,
        idle_before=int(time.time()) - fire_mod.SANDBOX_CLEANUP_IDLE_S,
    )

    assert tombstone is None
    assert _kept(env, host)
    assert env.conversations.get_conversation(conversation, label_keys=()).host_id == host.host_id
    assert env.launcher.terminated == []


async def test_a_retirement_committed_before_a_resume_leaves_the_resume_unbound(
    env, store
) -> None:
    host = _managed_host(env)
    conversation = _session(env, host.host_id)
    observed = env.conversations.get_conversation(conversation, label_keys=()).updated_at

    tombstone = env.conversations.retire_idle_run_sandbox(
        host.host_id,
        expected_host=host,
        conversation_id=conversation,
        observed_updated_at=observed,
        idle_before=int(time.time()) - fire_mod.SANDBOX_CLEANUP_IDLE_S,
    )
    assert tombstone is not None
    _admit_user_turn(env, conversation)  # admission after the unbind finds no host
    await terminate_managed_host(tombstone, env.hosts, env.config, keep_if_bound=True)

    assert env.conversations.get_conversation(conversation, label_keys=()).host_id is None
    assert env.hosts.get_host(host.host_id) is None
    assert env.launcher.terminated == [host.sandbox_id]


async def test_a_session_with_a_live_status_written_after_the_read_is_kept(env, store) -> None:
    host = _managed_host(env)
    conversation = _session(env, host.host_id)
    observed = env.conversations.get_conversation(conversation, label_keys=()).updated_at
    env.conversations.set_session_live_status(conversation, "running")

    tombstone = env.conversations.retire_idle_run_sandbox(
        host.host_id,
        expected_host=host,
        conversation_id=conversation,
        observed_updated_at=observed,
        idle_before=int(time.time()) - fire_mod.SANDBOX_CLEANUP_IDLE_S,
    )

    assert tombstone is None
    assert _kept(env, host)


# ── Cancellation and durable state ───────────────────────────────────────────


async def test_cancelling_during_a_teardown_leaves_a_durable_tombstone(db_uri, store) -> None:
    launcher = _ControlledLauncher(held=True)
    env = _make_env(db_uri, store, launcher)
    task = _task(store)
    host = _managed_host(env)
    conversation = _session(env, host.host_id)
    _run(store, task, conversation, scheduled_at=1000)

    cleanup = asyncio.create_task(
        fire_mod._free_earlier_run_sandboxes(_deps(env), task, _current_run(env, task).id)
    )
    assert await asyncio.to_thread(launcher.entered.wait, 10)
    cleanup.cancel()
    launcher.release.set()
    with pytest.raises(asyncio.CancelledError):
        await cleanup

    # The binding and the sandbox ids were committed before the provider call started.
    tombstone = env.hosts.get_host(host.host_id, include_deleted=True)
    assert tombstone is not None
    assert tombstone.sandbox_id == host.sandbox_id
    assert env.hosts.get_host(host.host_id) is None
    assert env.conversations.get_conversation(conversation, label_keys=()).host_id is None


# ── Feature flag ─────────────────────────────────────────────────────────────


async def test_disabled_flag_runs_no_cleanup_statements_or_provider_calls(env, store) -> None:
    task = _task(store)
    host = _managed_host(env)
    _run(store, task, _session(env, host.host_id), scheduled_at=1000)
    current = _current_run(env, task)

    with recorded_statements(env.db_uri) as statements:
        await fire_mod._free_earlier_run_sandboxes(_deps(env, enabled=False), task, current.id)

    assert statements == []
    assert env.launcher.terminated == []
    assert _kept(env, host)


async def test_enabled_flag_reads_and_tears_down_the_same_fixture(env, store) -> None:
    task = _task(store)
    host = _managed_host(env)
    _run(store, task, _session(env, host.host_id), scheduled_at=1000)

    with recorded_statements(env.db_uri) as statements:
        await fire_mod._free_earlier_run_sandboxes(_deps(env), task, _current_run(env, task).id)

    # Contrast for the disabled-flag test: the same fixture does read and tear down.
    assert statements
    assert env.launcher.terminated == [host.sandbox_id]


# ── Indirect sandbox users and split databases ───────────────────────────────


def _satellite(env: Any, conversation: str, kind: str, state: str) -> str:
    """A side chat or sub-agent child of *conversation*, in the given activity *state*.

    Children and side chats have no host binding; they run on the parent's runner.
    """
    if kind == "side_chat":
        satellite = env.conversations.create_conversation(side_chat_parent_id=conversation).id
    else:
        satellite = env.conversations.create_conversation(
            parent_conversation_id=conversation, title="child"
        ).id
    if state == "live":
        env.conversations.set_session_live_status(satellite, "running")
    if state == "pending":
        _queue_pending_input(env, satellite)
    if state != "recent":
        _age(env, satellite, 3600)  # queuing input advances updated_at, so age it after
    return satellite


@pytest.mark.parametrize(
    ("kind", "state", "blocks"),
    [
        ("side_chat", "idle", False),
        ("child", "idle", False),
        ("side_chat", "live", True),
        ("child", "live", True),
        ("child", "recent", True),
        ("child", "pending", True),
    ],
)
async def test_a_side_chat_or_child_blocks_only_while_it_is_active(
    env, store, kind: str, state: str, blocks: bool
) -> None:
    task = _task(store)
    host = _managed_host(env)
    conversation = _session(env, host.host_id)
    _run(store, task, conversation, scheduled_at=1000)
    _satellite(env, conversation, kind, state)

    await fire_mod._free_earlier_run_sandboxes(_deps(env), task, _current_run(env, task).id)

    if blocks:
        assert _kept(env, host)
        assert env.launcher.terminated == []
    else:
        # An idle side chat or child runs on the parent's runner, so a later message to it gets
        # the same no-fresh-sandbox outcome as the parent. The run is torn down like an idle one.
        assert env.launcher.terminated == [host.sandbox_id]


async def test_split_databases_retire_an_idle_run_and_keep_a_recent_one(
    db_uri, store, tmp_path
) -> None:
    """Conversation rows live in a separate database; retirement must read them there."""
    conversation_db_uri = f"sqlite:///{tmp_path / 'conversations.db'}"
    env = _make_env(db_uri, store, _ControlledLauncher(), conversation_db_uri=conversation_db_uri)
    task = _task(store)
    idle_host = _managed_host(env)
    _run(store, task, _session(env, idle_host.host_id), scheduled_at=1000)
    recent_host = _managed_host(env)
    _run(store, task, _session(env, recent_host.host_id, idle=False), scheduled_at=1001)

    await fire_mod._free_earlier_run_sandboxes(_deps(env), task, _current_run(env, task).id)

    assert env.launcher.terminated == [idle_host.sandbox_id]
    assert _kept(env, recent_host)


@pytest.mark.parametrize(
    ("nested_kind", "grandchild_kind"),
    [
        ("child", "child"),
        ("child", "side_chat"),
        ("side_chat", "child"),
    ],
)
async def test_an_idle_satellite_with_its_own_satellite_keeps_the_sandbox(
    env, store, nested_kind: str, grandchild_kind: str
) -> None:
    """Fail closed on nesting: a grandchild shares the runner, so the walk is not bounded."""
    task = _task(store)
    host = _managed_host(env)
    conversation = _session(env, host.host_id)
    _run(store, task, conversation, scheduled_at=1000)
    satellite = _satellite(env, conversation, nested_kind, "idle")
    _satellite(env, satellite, grandchild_kind, "idle")

    await fire_mod._free_earlier_run_sandboxes(_deps(env), task, _current_run(env, task).id)

    assert _kept(env, host)
    assert env.launcher.terminated == []


async def test_split_databases_keep_the_sandbox_for_an_idle_child_with_a_grandchild(
    db_uri, store, tmp_path
) -> None:
    """A grandchild is found through the conversation database, where its parent column is."""
    conversation_db_uri = f"sqlite:///{tmp_path / 'conversations.db'}"
    env = _make_env(db_uri, store, _ControlledLauncher(), conversation_db_uri=conversation_db_uri)
    task = _task(store)
    host = _managed_host(env)
    conversation = _session(env, host.host_id)
    _run(store, task, conversation, scheduled_at=1000)
    child = _satellite(env, conversation, "child", "idle")
    _satellite(env, child, "child", "idle")

    await fire_mod._free_earlier_run_sandboxes(_deps(env), task, _current_run(env, task).id)

    assert _kept(env, host)
    assert env.launcher.terminated == []


async def test_split_databases_keep_the_sandbox_for_a_recently_updated_child(
    db_uri, store, tmp_path
) -> None:
    """A child's ``updated_at`` lives in the conversation database; the check reads it there."""
    conversation_db_uri = f"sqlite:///{tmp_path / 'conversations.db'}"
    env = _make_env(db_uri, store, _ControlledLauncher(), conversation_db_uri=conversation_db_uri)
    task = _task(store)
    host = _managed_host(env)
    conversation = _session(env, host.host_id)
    _run(store, task, conversation, scheduled_at=1000)
    _satellite(env, conversation, "child", "recent")

    await fire_mod._free_earlier_run_sandboxes(_deps(env), task, _current_run(env, task).id)

    assert _kept(env, host)
    assert env.launcher.terminated == []
