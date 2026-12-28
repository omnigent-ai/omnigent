"""Recovery survives deferred delivery, and the existing purge stops orphaned sandboxes."""

from __future__ import annotations

import json
import time
import uuid
from functools import partial
from typing import Any

import httpx
import pytest

from omnigent.server.scheduled.dispatch_scheduler import PersistentTaskScheduler
from omnigent.server.scheduled.fire import ClaimedRunExecutor
from omnigent.server.startup_inputs import STARTUP_LABEL, StartupInputContext, session_inputs
from tests.server.helpers import register_test_runner
from tests.server.test_factory_beta_slack_link import _features
from tests.server.test_factory_beta_slack_link import make as make
from tests.server.test_manager_first_start import (
    _binding_payload,
    _deps_for_app,
    _fire_on_sandbox,
    _first_start,
)


@pytest.mark.asyncio
async def test_recovery_survives_factory_off_after_binding_until_first_acceptance(
    make: Any,
) -> None:
    from omnigent.factory.beta import slack_link
    from omnigent.factory.beta.watcher_health import INITIALIZING_FIELD
    from omnigent.factory.slack_manager_fire import initializing_first_start_retry

    app, _client, project, binding, watcher, fake = await _first_start(make)
    tasks = app.state.scheduled_task_store
    conversations = app.state.factory.conversation_store
    startup = session_inputs(app)
    assert startup is not None
    record = {
        "v": 1,
        "complete": True,
        "channel_id": "C0FACTORY",
        "checked_through": "2026-01-01T00:00:00Z",
        "threads": [{"thread_ts": "1700000000.000100", "through": "1700000000.000200"}],
        "sent": ["1700000000.000300"],
        "unknown": ["1700000000.000400"],
    }
    app.state.factory.beta.update_claim_metadata(
        project,
        slack_link.BINDING_KIND,
        binding["id"],
        {"slack_recovery": record},
        claim_kind=slack_link.CLAIM_KIND,
    )

    def register_host(invocation: Any) -> None:
        app.state.host_store.upsert_on_connect(
            host_id=invocation.host_id, name=invocation.host_name, user_id=watcher.user_id
        )

    fake._on_host_start = register_host
    await _fire_on_sandbox(app, watcher, fake=fake, startup=startup)
    bound = tasks.get(watcher.id)
    assert conversations.get_conversation(bound.session_id).host_id is not None
    assert _binding_payload(app, project, binding["id"])[INITIALIZING_FIELD] == watcher.id
    [saved] = conversations.list_pending_inputs(bound.session_id)
    original = json.dumps(saved.data.model_dump())
    assert "<omnigent-slack-recovery>" in original
    for timestamp in (
        record["checked_through"],
        record["sent"][0],
        record["unknown"][0],
        record["threads"][0]["thread_ts"],
        record["threads"][0]["through"],
    ):
        assert timestamp in original

    flags = app.state.feature_flags
    _features(app, "-factory")
    await startup._deliver(app, bound.session_id, saved)
    assert conversations.get_item(bound.session_id, saved.id).status == "failed"
    app.state.feature_flags = flags
    await _fire_on_sandbox(app, tasks.get(watcher.id), fake=fake, startup=startup)
    replacement = tasks.get(watcher.id)
    assert replacement.session_id != bound.session_id
    [retry] = conversations.list_pending_inputs(replacement.session_id)
    assert "<omnigent-slack-recovery>" in json.dumps(retry.data.model_dump())
    for timestamp in (
        record["checked_through"],
        record["sent"][0],
        record["unknown"][0],
        record["threads"][0]["thread_ts"],
        record["threads"][0]["through"],
    ):
        assert timestamp in json.dumps(retry.data.model_dump())

    sent: list[dict[str, Any]] = []

    def runner_api(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path.endswith("/stream"):
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=b'data: {"type": "session.heartbeat"}\n\n',
            )
        if request.method == "POST" and request.url.path.endswith("/events"):
            sent.append(json.loads(request.content))
        return httpx.Response(202, json={"queued": True})

    runner_id = "runner_recovery"
    register_test_runner(app, runner_id, owner=watcher.user_id)
    conversations.set_runner_id(replacement.session_id, runner_id)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(runner_api), base_url="http://runner.test"
    ) as runner:
        app.state.runner_router._clients[runner_id] = runner
        await startup._deliver(app, replacement.session_id, retry)
        await startup._deliver(app, replacement.session_id, retry)
    assert len(sent) == 1
    assert "<omnigent-slack-recovery>" in json.dumps(sent[0])
    assert not _binding_payload(app, project, binding["id"]).get(INITIALIZING_FIELD)
    # An older replica may have left the marker after an accepted turn.
    assert app.state.factory.beta.update_claim_metadata(
        project,
        slack_link.BINDING_KIND,
        binding["id"],
        {INITIALIZING_FIELD: watcher.id},
        claim_kind=slack_link.CLAIM_KIND,
    )
    assert _binding_payload(app, project, binding["id"])[INITIALIZING_FIELD] == watcher.id
    assert not await initializing_first_start_retry(app.state, tasks.get(watcher.id))
    assert not _binding_payload(app, project, binding["id"]).get(INITIALIZING_FIELD)


@pytest.mark.asyncio
async def test_first_acceptance_survives_watcher_lookup_failure(
    make: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from omnigent.factory.beta.watcher_health import INITIALIZING_FIELD
    from omnigent.factory.slack_manager_fire import initializing_first_start_retry
    from omnigent.server.routes import sessions
    from tests.server.test_manager_first_start import _Launches

    app, _client, project, binding, watcher, fake = await _first_start(make)
    tasks = app.state.scheduled_task_store
    conversations = app.state.factory.conversation_store
    startup = session_inputs(app)
    assert startup is not None
    monkeypatch.setattr(sessions, "_run_managed_launch", _Launches(app, fake))
    await _fire_on_sandbox(app, watcher, fake=fake, startup=startup)
    bound = tasks.get(watcher.id)
    [saved] = conversations.list_pending_inputs(bound.session_id)
    assert _binding_payload(app, project, binding["id"])[INITIALIZING_FIELD] == watcher.id
    original_get = tasks.get
    lookup_calls: list[str] = []

    def fail_once(task_id: str) -> Any:
        lookup_calls.append(task_id)
        if len(lookup_calls) == 1:
            raise RuntimeError("watcher database unavailable")
        return original_get(task_id)

    async def accept(
        context: StartupInputContext, session_id: str, _event: Any
    ) -> dict[str, bool]:
        assert await context.claim(conversations, session_id)
        monkeypatch.setattr(tasks, "get", fail_once)
        return {"queued": True}

    monkeypatch.setattr(startup, "dispatch", accept)
    await startup._deliver(app, bound.session_id, saved)
    assert lookup_calls == [watcher.id]
    assert conversations.get_conversation(bound.session_id).labels[STARTUP_LABEL] == "ready"
    assert conversations.list_pending_inputs(bound.session_id) == []
    [delivered] = conversations.list_items(bound.session_id).data
    assert delivered.type == "message" and delivered.id == saved.id
    assert await startup.snapshot(bound.session_id) == ([], [])
    assert any(
        record.name == "omnigent.server.startup_inputs"
        and bound.session_id in record.getMessage()
        and record.exc_info is not None
        and "watcher database unavailable" in str(record.exc_info[1])
        for record in caplog.records
    )
    assert _binding_payload(app, project, binding["id"])[INITIALIZING_FIELD] == watcher.id
    assert not await initializing_first_start_retry(app.state, tasks.get(watcher.id))
    assert not _binding_payload(app, project, binding["id"]).get(INITIALIZING_FIELD)


@pytest.mark.asyncio
async def test_deleted_watcher_purge_stops_only_its_sandbox_once_behind_live_gate(
    make: Any,
) -> None:
    from omnigent.server.scheduled import fire
    from omnigent.server.scheduled.schedule import continued_sandbox_host_id
    from tests._helpers.statements import recorded_statements

    app, _client, _project, _binding, watcher, fake = await _first_start(make)
    tasks = app.state.scheduled_task_store
    host_id = continued_sandbox_host_id(watcher.id, watcher.workspace_id)
    app.state.host_store.register_managed_host(
        host_id=host_id,
        name="orphaned-watcher",
        user_id=watcher.user_id,
        token="test-token",
        token_expires_at=int(time.time()) + 3600,
        provider=fake.provider,
        sandbox_id="sb-orphaned",
    )
    tasks.update(watcher.id, state="deleted")
    deps = _deps_for_app(app, fake=fake, startup=session_inputs(app))
    executor = ClaimedRunExecutor(deps)
    scheduler = PersistentTaskScheduler(
        tasks,
        executor.fire,
        executor.recover,
        on_purge=partial(fire.cleanup_deleted_watcher, deps),
    )
    flags = app.state.feature_flags
    _features(app, "-factory")
    try:
        with recorded_statements(engines=[app.state.factory.beta._engine]) as statements:
            await scheduler._recover()
        assert fake.terminated == []
        assert [sql for sql in statements if "beta_factory" in sql or "FROM hosts" in sql] == []
        assert tasks.get(watcher.id) is None

        app.state.feature_flags = flags
        deleted = []
        for target, prompt, sandbox_id in (
            ("managed_sandbox", watcher.prompt, "sb-watcher"),
            ("connected_host", watcher.prompt, "sb-connected"),
            ("managed_sandbox", "Ordinary work", "sb-ordinary"),
        ):
            task = tasks.create(
                uuid.uuid4().hex,
                "Deleted automation",
                prompt,
                watcher.rrule,
                watcher.user_id,
                watcher.agent_id,
                watcher.timezone,
                execution_target=target,
                session_mode="continue",
            )
            app.state.host_store.register_managed_host(
                host_id=continued_sandbox_host_id(task.id, task.workspace_id),
                name=f"orphaned-{task.id}",
                user_id=task.user_id,
                token="test-token",
                token_expires_at=int(time.time()) + 3600,
                provider=fake.provider,
                sandbox_id=sandbox_id,
            )
            tasks.update(task.id, state="deleted")
            deleted.append(task)
        with recorded_statements(
            engines=[app.state.host_store._engine], own_work_only=True
        ) as statements:
            await scheduler._recover()
            await scheduler._recover()
        assert fake.terminated == ["sb-watcher"]
        # Count live-host lookups separately from the row lock for conditional deletion.
        host_reads = sum(
            "FROM hosts" in sql and "hosts.deleted_at IS NULL" in sql for sql in statements
        )
        assert host_reads == 1
        assert all(tasks.get(task.id) is None for task in deleted)
        for task in deleted[1:]:
            assert (
                app.state.host_store.get_host(
                    continued_sandbox_host_id(task.id, task.workspace_id)
                )
                is not None
            )
    finally:
        await scheduler.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("teardown_fails", [False, True], ids=["success", "failure"])
async def test_deleted_watcher_cleanup_runs_once_after_all_history_pages(
    make: Any, teardown_fails: bool, caplog: pytest.LogCaptureFixture
) -> None:
    from sqlalchemy import event

    from omnigent.server.scheduled import fire
    from omnigent.server.scheduled.schedule import continued_sandbox_host_id

    app, _client, _project, _binding, watcher, fake = await _first_start(make)
    tasks = app.state.scheduled_task_store
    run_count = 3 * tasks._deleted_task_purge_batch_size + 1
    for position in range(run_count):
        tasks.create_run(uuid.uuid4().hex, watcher.id, "succeeded", position)
    app.state.host_store.register_managed_host(
        host_id=continued_sandbox_host_id(watcher.id, watcher.workspace_id),
        name="history-watcher",
        user_id=watcher.user_id,
        token="test-token",
        token_expires_at=int(time.time()) + 3600,
        provider=fake.provider,
        sandbox_id="sb-history",
    )
    tasks.update(watcher.id, state="deleted")
    deps = _deps_for_app(app, fake=fake, startup=session_inputs(app))
    executor = ClaimedRunExecutor(deps)
    cleanup_calls: list[str] = []
    cleanup_active = False

    def cleanup(task: Any) -> None:
        nonlocal cleanup_active
        cleanup_calls.append(task.id)
        cleanup_active = True
        try:
            fire.cleanup_deleted_watcher(deps, task)
        finally:
            cleanup_active = False

    def database_fault(
        _connection: Any,
        _cursor: Any,
        statement: str,
        _parameters: Any,
        _context: Any,
        _executemany: bool,
    ) -> None:
        if teardown_fails and cleanup_active and "FROM hosts" in statement:
            raise RuntimeError("teardown database unavailable")

    scheduler = PersistentTaskScheduler(
        tasks,
        executor.fire,
        executor.recover,
        on_purge=cleanup,
    )
    engine = app.state.host_store._engine
    event.listen(engine, "before_cursor_execute", database_fault)
    try:
        for _ in range(8):
            await scheduler._recover()
            if tasks.get(watcher.id) is None:
                break
            assert cleanup_calls == []
        assert tasks.get(watcher.id) is None
        assert tasks.list_runs(watcher.id)[0] == []
        await scheduler._recover()
        await scheduler._recover()
        assert cleanup_calls == [watcher.id]
        assert fake.terminated == ([] if teardown_fails else ["sb-history"])
        if teardown_fails:
            assert "teardown database unavailable" in caplog.text
    finally:
        event.remove(engine, "before_cursor_execute", database_fault)
        await scheduler.stop()
