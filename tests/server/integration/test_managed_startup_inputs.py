"""Accepted managed input uses normal dispatch after the creating request is gone."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import threading
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from starlette.datastructures import Headers

from omnigent.db.db_models import current_workspace_id
from omnigent.entities.conversation import ErrorData
from omnigent.entities.scheduled_task import ScheduledRunLogContext
from omnigent.harness_plugins import CLAUDE_NATIVE_CODING_AGENT, CODEX_NATIVE_CODING_AGENT
from omnigent.host.frames import HostHelloFrame
from omnigent.runtime import pending_inputs
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.feature_flags import resolve_feature_flags
from omnigent.server.managed_hosts import parse_sandbox_config
from omnigent.server.routes._sessions.common import _session_status_cache
from omnigent.server.routes._sessions.helpers import _HostLaunchAttempt
from omnigent.server.routes.sessions import routes_core
from omnigent.server.scheduled.telemetry import scheduled_run_scope
from omnigent.server.schemas import SessionEventInput
from omnigent.server.session_delivery import deliver_to_session
from omnigent.server.session_queue_limits import check_room
from omnigent.server.setup_notices import SETUP_UPDATE, combine_setup_updates, setup_update_text
from omnigent.server.startup_inputs import (
    _RECEIPT_HOLD_S,
    _RECEIPT_TIMEOUT_S,
    _STOPPED_INPUT_NOTE,
    _UNCONFIRMED_INPUT_NOTE,
    AUTOMATIC_TTL_ENV,
    EXPIRED_AUTOMATIC_LABEL,
    EXPIRED_KINDS_LABEL,
    SENT_AT_LABEL,
    STARTUP_LABEL,
    ManagedStartupInputs,
    StartupInputContext,
    catch_up_message,
    wake_startup_worker,
)
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.host_store import HostStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests._helpers.polling import poll_until_async
from tests.budgets import budget
from tests.server.helpers import build_agent_bundle, create_test_agent
from tests.server.integration.test_managed_launch_failure_teardown import (
    _Env,
)
from tests.server.integration.test_managed_launch_failure_teardown import (
    teardown_env as teardown_env,
)
from tests.server.integration.test_sessions_native_kickoff_duplicate import (
    _simulate_transcript_forwarder_echo,
)
from tests.server.integration.test_sessions_web_send_stable_id import _stub_runner

pytestmark = pytest.mark.asyncio
_TEXT = "Run the saved first message after the browser has gone."
_INPUT = {
    "type": "message",
    "data": {"role": "user", "content": [{"type": "input_text", "text": _TEXT}]},
}


@pytest.fixture
def scheduled_run_context() -> ScheduledRunLogContext:
    return ScheduledRunLogContext(
        task_id=uuid4().hex,
        run_id=uuid4().hex,
        task_workspace_id=0,
        scheduled_at=1000,
        trigger_key="schedule:1000",
        target="managed_sandbox",
        session_mode="new",
    )


@pytest.fixture
def startup_permissions(db_uri: str) -> SqlAlchemyPermissionStore:
    return SqlAlchemyPermissionStore(db_uri)


@pytest.fixture
def auth_app(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    request: pytest.FixtureRequest,
    startup_permissions: SqlAlchemyPermissionStore,
) -> FastAPI:
    """The shared auth-enabled app, with managed sandboxes configured."""
    from omnigent.server.auth import UnifiedAuthProvider

    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    return create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifact_store,
        agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
        permission_store=startup_permissions,
        auth_provider=UnifiedAuthProvider(
            source="header", local_single_user=getattr(request, "param", False)
        ),
        host_store=HostStore(db_uri),
        sandbox_config=parse_sandbox_config(
            {
                "provider": "modal",
                "server_url": "https://managed-test.example.com",
                "modal": {"image": "docker.io/test/omnigent-host:latest"},
            }
        ),
    )


@pytest_asyncio.fixture
async def startup_env(teardown_env: _Env, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_Env]:
    tasks: set[asyncio.Task[Any]] = set()

    async def wait_for_provisioning(**_: Any) -> None:
        task = asyncio.current_task()
        assert task is not None
        tasks.add(task)
        await asyncio.Future()

    async def relay_ready(*_: Any, **__: Any) -> None:
        pass

    monkeypatch.setattr(routes_core, "_run_managed_launch", wait_for_provisioning)
    monkeypatch.setattr("omnigent.server.routes.sessions._ensure_runner_relay_ready", relay_ready)
    yield teardown_env
    await teardown_env.app.state.startup_inputs.shutdown()
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


async def _create(env: _Env, *, name: str = "startup-probe", **options: Any) -> str:
    agent = await create_test_agent(env.client, name=name)
    response = await env.client.post(
        "/v1/sessions",
        json={"agent_id": agent["id"], "host_type": "managed", "initial_input": _INPUT, **options},
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


async def test_workflow_plan_is_available_while_managed_first_input_waits_for_host(
    startup_env: _Env,
) -> None:
    startup_env.app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": "workflows"})
    saved = await startup_env.client.post(
        "/v1/workflows",
        json={
            "name": "Review changes",
            "description": "Review the local changes.",
            "steps": [
                {"id": "review", "name": "Review the diff", "goal": "Identify regressions."}
            ],
        },
    )
    assert saved.status_code == 200, saved.text
    workflow = saved.json()
    session_id = await _create(startup_env, workflow_id=workflow["id"])
    assert len(startup_env.conv_store.list_pending_inputs(session_id)) == 1
    journal = await startup_env.client.get(f"/v1/sessions/{session_id}/journal")
    assert journal.status_code == 200, journal.text
    plan = journal.json()["data"][1]
    assert plan["workflow_id"] == workflow["id"]
    assert plan["content"]["steps"] == workflow["steps"]
    assert plan["content"]["source"] == "workflow"
    runs = await startup_env.client.get(f"/v1/workflows/{workflow['id']}/runs")
    assert runs.status_code == 200, runs.text
    assert [run["session_id"] for run in runs.json()["data"]] == [session_id]


def _bind(env: _Env, session_id: str):
    env.conv_store.set_host_id(session_id, uuid4().hex, "/tmp/managed-workspace")
    return env.conv_store.list_pending_inputs(session_id)[0]


@pytest.mark.parametrize(
    "name,native",
    [
        ("startup-probe", False),
        (CLAUDE_NATIVE_CODING_AGENT.agent_name, True),
        (CODEX_NATIVE_CODING_AGENT.agent_name, True),
    ],
)
@pytest.mark.parametrize("scheduled", [False, True])
async def test_saved_input_survives_service_recreation_and_dispatches_once(
    startup_env: _Env,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    native: bool,
    scheduled,
    scheduled_run_context,
    caplog,
) -> None:
    caplog.set_level(logging.INFO)
    env = startup_env
    forwarded: list[dict[str, Any]] = []
    runner = _stub_runner(monkeypatch, forwarded)
    try:
        with scheduled_run_scope(scheduled_run_context if scheduled else None):
            session_id = await _create(env, name=name)
        original = env.app.state.startup_inputs
        entry = env.conv_store.list_pending_inputs(session_id)[0]
        assert entry.status == "in_progress"
        assert entry.data.startup_options.scheduled_run == (
            scheduled_run_context if scheduled else None
        )
        assert not [
            r
            for r in caplog.records
            if getattr(r, "event_name", None) == "scheduled_run_prompt_sent"
        ]
        snapshot = (await env.client.get(f"/v1/sessions/{session_id}")).json()
        assert snapshot["items"] == [], "accepted input must not be seeded as history"
        assert snapshot["pending_inputs"][0]["content"] == _INPUT["data"]["content"]
        pending_id = snapshot["pending_inputs"][0]["pending_id"]
        assert not [event for event in forwarded if event.get("type") == "message"]

        entry = _bind(env, session_id)
        restarted = ManagedStartupInputs(env.conv_store, original.hosts)
        restarted.dispatch = original.dispatch
        await asyncio.gather(
            original._deliver(env.app, session_id, entry),
            restarted._deliver(env.app, session_id, entry),
        )
        turns = [event for event in forwarded if event.get("type") == "message"]
        assert len(turns) == 1 and _TEXT in json.dumps(turns[0])
        await restarted._deliver(env.app, session_id, entry)
        assert len([event for event in forwarded if event.get("type") == "message"]) == 1
        sent = [
            r
            for r in caplog.records
            if getattr(r, "event_name", None) == "scheduled_run_prompt_sent"
        ]
        assert len(sent) == int(scheduled)
        if scheduled:
            assert sent[0].attributes.items() >= scheduled_run_context.model_dump().items()
            assert sent[0].attributes["input_id"] == entry.id
            assert sent[0].session_id == session_id
            assert scheduled_run_context.run_id not in json.dumps(turns)

        snapshot = (await env.client.get(f"/v1/sessions/{session_id}")).json()
        if native:
            assert not [item for item in snapshot["items"] if item["type"] == "message"]
            assert snapshot["pending_inputs"][0]["pending_id"] == pending_id
            pending_inputs.reset_for_tests()
            await _simulate_transcript_forwarder_echo(env.client, session_id, _TEXT)
        snapshot = (await env.client.get(f"/v1/sessions/{session_id}")).json()
        assert len([item for item in snapshot["items"] if item["type"] == "message"]) == 1
        assert snapshot["pending_inputs"] == []
    finally:
        await runner.aclose()


async def test_refused_delivery_retains_input_until_explicit_retry(
    startup_env: _Env,
    monkeypatch: pytest.MonkeyPatch,
    scheduled_run_context,
    caplog,
    debug_log_rows,
) -> None:
    caplog.set_level(logging.INFO)
    env = startup_env
    with scheduled_run_scope(scheduled_run_context):
        session_id = await _create(env)
    entry = _bind(env, session_id)
    startup = env.app.state.startup_inputs
    denied = True

    async def evaluate(*_: Any, **__: Any):
        return {"verdict": "deny", "reason": "Blocked test input"} if denied else None

    monkeypatch.setattr(
        "omnigent.server.routes.sessions.routes_events._evaluate_input_policy", evaluate
    )
    forwarded: list[dict[str, Any]] = []
    runner = _stub_runner(monkeypatch, forwarded)
    try:
        await startup._deliver(env.app, session_id, entry)
        assert env.conv_store.list_pending_inputs(session_id)[0].status == "failed"
        assert not [event for event in forwarded if event.get("type") == "message"]
        assert not [
            r
            for r in caplog.records
            if getattr(r, "event_name", None) == "scheduled_run_prompt_sent"
        ]
        [failure] = [
            r
            for r in caplog.records
            if getattr(r, "event_name", None) == "scheduled_run_stage_failed"
        ]
        assert failure.attributes["run_id"] == scheduled_run_context.run_id
        assert failure.attributes["outcome"] == "not_sent"
        assert failure.attributes["failure_stage"] == "input_policy"
        assert failure.attributes["input_id"] == entry.id
        [refused_attempt] = [
            r
            for r in caplog.records
            if getattr(r, "event_name", None) == "scheduled_run_prompt_dispatch_started"
        ]
        refused_dispatch_id = failure.attributes["dispatch_id"]
        assert refused_dispatch_id
        assert refused_attempt.attributes["dispatch_id"] == refused_dispatch_id
        assert refused_attempt.attributes["input_id"] == entry.id
        [row] = [
            row
            for row in debug_log_rows
            if row["message"].startswith("Unable to deliver saved message")
        ]
        assert row["session_id"] == session_id
        assert row["attributes"]["run_id"] == scheduled_run_context.run_id
        snapshot = (await env.client.get(f"/v1/sessions/{session_id}")).json()
        assert any(
            item["type"] == "error" and item["data"]["code"] == "startup_input_failed"
            for item in snapshot["items"]
        )
        [refused_input] = snapshot["failed_inputs"]
        assert refused_input["content"] == _INPUT["data"]["content"]
        assert snapshot["pending_inputs"] == []
        denied = False
        env.conv_store.set_runner_id(session_id, uuid4().hex)
        retried = await env.client.post(
            f"/v1/sessions/{session_id}/events", json={"type": "retry_session"}
        )
        assert retried.status_code == 202, retried.text
        # A retry queues the input again, so it is no longer undelivered.
        snapshot = (await env.client.get(f"/v1/sessions/{session_id}")).json()
        assert snapshot["failed_inputs"] == []
        assert [entry["pending_id"] for entry in snapshot["pending_inputs"]] == [
            refused_input["pending_id"]
        ]
        await startup._deliver(
            env.app, session_id, env.conv_store.list_pending_inputs(session_id)[0]
        )
        assert env.conv_store.list_pending_inputs(session_id) == []
        assert len([event for event in forwarded if event.get("type") == "message"]) == 1
        [sent] = [
            r
            for r in caplog.records
            if getattr(r, "event_name", None) == "scheduled_run_prompt_sent"
        ]
        [first_attempt, retry_attempt] = [
            r
            for r in caplog.records
            if getattr(r, "event_name", None) == "scheduled_run_prompt_dispatch_started"
        ]
        assert first_attempt is refused_attempt
        assert retry_attempt.attributes["input_id"] == sent.attributes["input_id"] == entry.id
        retry_dispatch_id = retry_attempt.attributes["dispatch_id"]
        assert retry_dispatch_id and retry_dispatch_id != refused_dispatch_id
        assert sent.attributes["dispatch_id"] == retry_dispatch_id
        assert sent.attributes["run_id"] == scheduled_run_context.run_id
    finally:
        await runner.aclose()


@pytest.mark.parametrize("bundled", [False, True])
async def test_multipart_input_keeps_attachment_in_session_namespace(
    startup_env: _Env, db_uri: str, monkeypatch: pytest.MonkeyPatch, bundled: bool
) -> None:
    env = startup_env
    agent = await create_test_agent(env.client)
    repositories = ["https://github.com/acme/api", "https://github.com/acme/web"]
    monkeypatch.setattr(
        type(env.app.state.sandbox_config),
        "provider_ui_capabilities",
        lambda _: {"modal": {"multi_repo": True}},
    )
    metadata = {"host_type": "managed", "initial_input": _INPUT, "workspaces": repositories}
    launches = []
    launch = routes_core._run_managed_launch

    async def capture_launch(**kwargs: Any) -> None:
        launches.append(kwargs)
        await launch(**kwargs)

    monkeypatch.setattr(routes_core, "_run_managed_launch", capture_launch)
    files = [("initial_files", ("context.txt", b"context that outlives the tab", "text/plain"))]
    if bundled:
        files.append(
            ("bundle", ("agent.tar.gz", build_agent_bundle("bundled"), "application/gzip"))
        )
    else:
        metadata["agent_id"] = agent["id"]
    response = await env.client.post(
        "/v1/sessions",
        data={"metadata": json.dumps(metadata)},
        files=files,
    )
    assert response.status_code == 201, response.text
    await poll_until_async(lambda: bool(launches), timeout_s=5)
    assert [repo.url for repo in launches[0]["repos"]] == repositories
    session_id = response.json()["session_id" if bundled else "id"]
    snapshot = (await env.client.get(f"/v1/sessions/{session_id}")).json()
    blocks = snapshot["pending_inputs"][0]["content"]
    assert blocks[0]["type"] == "input_file" and blocks[0]["filename"] == "context.txt"
    stored = SqlAlchemyFileStore(db_uri).get(blocks[0]["file_id"], session_id=session_id)
    assert stored is not None and stored.session_id == session_id
    downloaded = await env.client.get(
        f"/v1/sessions/{session_id}/resources/files/{stored.id}/content"
    )
    assert downloaded.status_code == 200, downloaded.text
    assert downloaded.content == b"context that outlives the tab"
    forwarded: list[dict[str, Any]] = []
    runner = _stub_runner(monkeypatch, forwarded)
    try:
        await env.app.state.startup_inputs._deliver(env.app, session_id, _bind(env, session_id))
    finally:
        await runner.aclose()
    turns = [event for event in forwarded if event.get("type") == "message"]
    assert len(turns) == 1
    file_data = turns[0]["content"][0]["file_data"]
    assert base64.b64decode(file_data.split(",", 1)[1]) == b"context that outlives the tab"


@pytest.mark.parametrize(
    "options",
    [
        {"host_type": "external"},
        {"initial_items": [_INPUT]},
        {"initial_input": {"type": "interrupt", "data": {}}},
        {"initial_input": {**_INPUT, "created_by": "someone-else"}},
        {"initial_input": {"type": "message", "data": {"role": "assistant", "content": []}}},
        {"initial_input": {"type": "slash_command", "data": {"kind": "shell", "name": "x"}}},
    ],
)
async def test_invalid_startup_input_is_refused(
    startup_env: _Env, options: dict[str, Any]
) -> None:
    agent = await create_test_agent(startup_env.client)
    response = await startup_env.client.post(
        "/v1/sessions",
        json={"agent_id": agent["id"], "host_type": "managed", "initial_input": _INPUT, **options},
    )
    assert response.status_code == 422, response.text


async def test_deleting_provisioning_session_discards_saved_input(startup_env: _Env) -> None:
    env = startup_env
    session_id = await _create(env)
    assert env.conv_store.list_pending_inputs(session_id)
    response = await env.client.delete(f"/v1/sessions/{session_id}")
    assert response.status_code == 200, response.text
    assert env.conv_store.list_pending_inputs(session_id) == []


async def test_cancelled_worker_leaves_unsent_input_for_restart(startup_env: _Env) -> None:
    env = startup_env
    session_id = await _create(env)
    entry = _bind(env, session_id)
    startup = env.app.state.startup_inputs
    entered = asyncio.Event()

    async def slow_dispatch(*_: Any) -> dict[str, bool | str]:
        entered.set()
        await asyncio.Future()
        return {"queued": True}

    startup.dispatch = slow_dispatch
    delivery = asyncio.create_task(startup._deliver(env.app, session_id, entry))
    await asyncio.wait_for(entered.wait(), timeout=5)
    delivery.cancel()
    with pytest.raises(asyncio.CancelledError):
        await delivery
    assert env.conv_store.list_pending_inputs(session_id)[0].status == "in_progress"


@pytest.mark.parametrize(
    ("per_person", "all_people", "limit"),
    [(10, 20, "per_person"), (50, 4, "all_people")],
    ids=["per-person", "all-people"],
)
async def test_a_person_message_over_the_cap_is_refused_and_nothing_is_queued(
    startup_env: _Env,
    monkeypatch: pytest.MonkeyPatch,
    per_person: int,
    all_people: int,
    limit: str,
) -> None:
    """The first message past a cap is refused with its details; the queue keeps what it had."""
    env = startup_env
    monkeypatch.setattr("omnigent.server.session_queue_limits.PERSON_CAP_PER_PERSON", per_person)
    monkeypatch.setattr("omnigent.server.session_queue_limits.PERSON_CAP_ALL", all_people)
    session_id = await _create(env)
    cap = min(per_person, all_people)
    # The session's first message is already waiting.
    for _ in range(cap - 1):
        followup = await env.client.post(f"/v1/sessions/{session_id}/events", json=_INPUT)
        assert followup.status_code == 202, followup.text
    refused = await env.client.post(f"/v1/sessions/{session_id}/events", json=_INPUT)
    assert refused.status_code == 409, refused.text
    error = refused.json()["error"]
    assert error["code"] == "queue_full"
    assert error["details"] == {"class": "person", "limit": limit, "queued": cap, "cap": cap}
    assert "wait" in error["message"].lower()
    assert len(env.conv_store.list_pending_inputs(session_id)) == cap
    session = await env.client.get(f"/v1/sessions/{session_id}")
    assert session.status_code == 200, session.text
    person = session.json()["queue_stats"]["person"]
    assert (person["queued"], person["refused_15m"]) == (cap, 1)
    assert (person["cap"], person["cap_per_person"]) == (all_people, per_person)
    assert person["oldest_queued_at"] is not None
    if limit == "per_person":
        # Only a session mid-turn is told it can be stopped.
        assert "stop its current turn" not in error["message"]
        _session_status_cache[session_id] = "running"
        try:
            busy = await env.client.post(f"/v1/sessions/{session_id}/events", json=_INPUT)
        finally:
            _session_status_cache.pop(session_id, None)
        assert busy.status_code == 409, busy.text
        assert "stop its current turn" in busy.json()["error"]["message"]


@pytest.mark.parametrize("control", ["interrupt", "stop_session"])
async def test_stop_before_host_ready_cancels_all_saved_inputs(
    startup_env: _Env, control: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = startup_env
    session_id = await _create(env)
    startup = env.app.state.startup_inputs
    for _ in range(2):
        followup = await env.client.post(f"/v1/sessions/{session_id}/events", json=_INPUT)
        assert followup.status_code == 202, followup.text
    assert len(env.conv_store.list_pending_inputs(session_id)) == 3
    entry = env.conv_store.list_pending_inputs(session_id)[0]
    response = await env.client.post(f"/v1/sessions/{session_id}/events", json={"type": control})
    assert response.status_code == 202, response.text
    assert env.conv_store.list_pending_inputs(session_id) == []
    # SDK startup/reconnect loads this endpoint and resumes a trailing user item.
    history = await env.client.get(f"/v1/sessions/{session_id}/items")
    assert history.status_code == 200, history.text
    assert history.json()["data"] == [], "Stop must not turn queued input into recovery history"
    forwarded: list[dict[str, Any]] = []
    runner = _stub_runner(monkeypatch, forwarded)
    try:
        await startup._deliver(env.app, session_id, entry)
    finally:
        await runner.aclose()
    assert forwarded == []


@pytest.mark.parametrize("settled_by", ["next_message", "host_scan"])
async def test_a_stopped_startups_leftovers_fill_no_cap_and_settle(
    startup_env: _Env, monkeypatch: pytest.MonkeyPatch, settled_by: str
) -> None:
    env = startup_env
    monkeypatch.setattr("omnigent.server.session_queue_limits.PERSON_CAP_PER_PERSON", 2)
    session_id = await _create(env)
    startup = env.app.state.startup_inputs
    for text, automatic in (("Routed comment", None), ("Digest A", "ticket_update")):
        await deliver_to_session(
            env.app,
            startup,
            session_id,
            text,
            user_id=None,
            stable_id=uuid4().hex,
            automatic=automatic,
        )
    # What a stop used to leave: the input it had handed over still awaiting its
    # echo, and later ones nothing would deliver.
    first = env.conv_store.list_pending_inputs(session_id)[0]
    assert env.conv_store.transition_pending_input(
        session_id, first.id, expected="in_progress", status="incomplete"
    )
    env.conv_store.set_labels(session_id, {STARTUP_LABEL: "cancelled"})
    conv = env.conv_store.get_conversation(session_id)

    # The session view shows none of them waiting, and the send check agrees.
    await check_room(env.app, conv, input_class="person", user_id=None)

    if settled_by == "next_message":
        await deliver_to_session(
            env.app,
            startup,
            session_id,
            "Digest B",
            user_id=None,
            stable_id=uuid4().hex,
            automatic="ticket_update",
        )
    else:
        host_id = uuid4().hex
        env.conv_store.set_host_id(session_id, host_id, "/tmp/managed-workspace")
        await startup._recover_session(env.app, session_id, _connect_host(env, host_id))
    conv = env.conv_store.get_conversation(session_id)
    assert conv.labels.get(STARTUP_LABEL) != "cancelled"
    assert conv.labels[EXPIRED_AUTOMATIC_LABEL].endswith(":1")
    _, failed, saved = await startup.snapshot(conv)
    # Words someone sent show as undelivered; the automatic one expired; a new one waits.
    assert [entry["content"][-1]["text"] for entry in failed] == [_TEXT, "Routed comment"]
    assert [
        (item.data.content[-1]["text"], item.status) for item in saved if item.status != "failed"
    ] == ([("Digest B", "in_progress")] if settled_by == "next_message" else [])
    errors = {
        item.data.message
        for item in env.conv_store.list_items(session_id).data
        if item.type == "error"
    }
    assert {_STOPPED_INPUT_NOTE, _UNCONFIRMED_INPUT_NOTE} <= errors


async def test_stop_shows_a_handed_over_input_as_undelivered_and_closes_the_queue(
    startup_env: _Env,
) -> None:
    env = startup_env
    session_id = await _create(env)
    first = env.conv_store.list_pending_inputs(session_id)[0]
    assert env.conv_store.transition_pending_input(
        session_id, first.id, expected="in_progress", status="incomplete"
    )
    followup = await env.client.post(f"/v1/sessions/{session_id}/events", json=_INPUT)
    assert followup.status_code == 202, followup.text
    response = await env.client.post(
        f"/v1/sessions/{session_id}/events", json={"type": "interrupt"}
    )
    assert response.status_code == 202, response.text
    # The unsent follow-up is discarded as before; the one the agent may have got stays visible.
    [kept] = env.conv_store.list_pending_inputs(session_id)
    assert (kept.id, kept.status) == (first.id, "failed")
    assert env.conv_store.get_conversation(session_id).labels.get(STARTUP_LABEL) != "cancelled"


async def test_stop_cancels_local_dispatch_and_clears_saved_input(
    startup_env: _Env, scheduled_run_context, caplog
) -> None:
    caplog.set_level(logging.INFO)
    env = startup_env
    with scheduled_run_scope(scheduled_run_context):
        session_id = await _create(env)
    startup = env.app.state.startup_inputs
    entry = _bind(env, session_id)
    entered = asyncio.Event()
    stopped = asyncio.Event()

    async def dispatch(*_: Any) -> dict[str, bool | str]:
        entered.set()
        try:
            await asyncio.Future()
        finally:
            stopped.set()
        return {"queued": True}

    startup.dispatch = dispatch
    delivery = asyncio.create_task(startup._deliver(env.app, session_id, entry))
    await asyncio.wait_for(entered.wait(), timeout=5)
    response = await env.client.post(
        f"/v1/sessions/{session_id}/events", json={"type": "interrupt"}
    )
    assert response.status_code == 202, response.text
    assert stopped.is_set() and delivery.cancelled()
    assert env.conv_store.list_pending_inputs(session_id) == []

    [interrupted] = [
        r
        for r in caplog.records
        if getattr(r, "event_name", None) == "scheduled_run_prompt_dispatch_interrupted"
    ]
    assert interrupted.attributes["run_id"] == scheduled_run_context.run_id
    assert interrupted.attributes["input_id"] == entry.id
    assert interrupted.attributes["outcome"] == "not_sent"
    assert not any(
        getattr(r, "event_name", None) == "scheduled_run_prompt_sent" for r in caplog.records
    )


async def test_uncertain_native_submission_is_not_retried_on_restart(
    startup_env: _Env, scheduled_run_context, caplog
) -> None:
    caplog.set_level(logging.INFO)
    env = startup_env
    with scheduled_run_scope(scheduled_run_context):
        session_id = await _create(env, name=CODEX_NATIVE_CODING_AGENT.agent_name)
    entry = _bind(env, session_id)
    startup = env.app.state.startup_inputs
    entered = asyncio.Event()

    async def dispatch(context: StartupInputContext, session_id: str, _: SessionEventInput):
        assert await context.claim(env.conv_store, session_id)
        entered.set()
        await asyncio.Future()
        return {"queued": True}

    startup.dispatch = dispatch
    delivery = asyncio.create_task(startup._deliver(env.app, session_id, entry))
    await asyncio.wait_for(entered.wait(), timeout=5)
    delivery.cancel()
    with pytest.raises(asyncio.CancelledError):
        await delivery
    assert env.conv_store.list_pending_inputs(session_id)[0].status == "incomplete"
    assert not [
        r for r in caplog.records if getattr(r, "event_name", None) == "scheduled_run_prompt_sent"
    ]
    [interrupted] = [
        r
        for r in caplog.records
        if getattr(r, "event_name", None) == "scheduled_run_prompt_dispatch_interrupted"
    ]
    assert interrupted.attributes["run_id"] == scheduled_run_context.run_id
    assert interrupted.attributes["outcome"] == "uncertain"
    entered.clear()
    await startup._deliver(env.app, session_id, entry)
    assert not entered.is_set()
    assert not await startup.retry(session_id)
    pending_inputs.reset_for_tests()
    await _simulate_transcript_forwarder_echo(env.client, session_id, _TEXT)
    assert env.conv_store.list_pending_inputs(session_id) == []


@pytest.mark.parametrize(
    "auth_app,user_id,revoke_access",
    [(False, "alice", False), (False, "alice", True), (True, "local", False)],
    indirect=["auth_app"],
    ids=["named-user", "revoked-user", "local-user"],
)
async def test_queued_input_preserves_identity_and_rechecks_access(
    auth_app: FastAPI,
    auth_client: httpx.AsyncClient,
    startup_permissions: SqlAlchemyPermissionStore,
    monkeypatch: pytest.MonkeyPatch,
    user_id: str,
    revoke_access: bool,
) -> None:
    if user_id != "local":
        auth_client.headers["X-Forwarded-Email"] = user_id
    agent = await create_test_agent(auth_client)
    response = await auth_client.post("/v1/sessions", json={"agent_id": agent["id"]})
    assert response.status_code == 201, response.text
    session_id = response.json()["id"]
    startup = auth_app.state.startup_inputs
    startup.conversations.set_labels(session_id, {STARTUP_LABEL: "pending"})
    response = await auth_client.post(f"/v1/sessions/{session_id}/events", json=_INPUT)
    assert response.status_code == 202, response.text
    [entry] = startup.conversations.list_pending_inputs(session_id)
    if revoke_access:
        startup_permissions.revoke(user_id, session_id)
    forwarded: list[dict[str, Any]] = []
    runner = _stub_runner(monkeypatch, forwarded)
    try:
        await startup._deliver(auth_app, session_id, entry)
    finally:
        await runner.aclose()
    if revoke_access:
        assert not forwarded
        assert startup.conversations.list_pending_inputs(session_id)[0].status == "failed"
    else:
        turns = [event for event in forwarded if event.get("type") == "message"]
        assert len(turns) == 1 and _TEXT in json.dumps(turns[0])
        assert startup.conversations.list_pending_inputs(session_id) == []
        history = (await auth_client.get(f"/v1/sessions/{session_id}/items")).json()["data"]
        [message] = [item for item in history if item["type"] == "message"]
        assert message.get("created_by") == (None if user_id == "local" else user_id)
    assert entry.created_by == user_id


@pytest.mark.parametrize("with_first", [True, False])
async def test_accepts_followups_before_provisioning_and_delivers_in_order(
    startup_env: _Env, monkeypatch: pytest.MonkeyPatch, with_first: bool
) -> None:
    env = startup_env
    session_id = await _create(env, initial_input=_INPUT if with_first else None)
    texts = [_TEXT] if with_first else []
    for text in ("Second startup instruction", "Third startup instruction"):
        event = {
            "type": "message",
            "data": {
                "role": "user",
                "content": [{"type": "input_text", "text": text}],
                "stable_id": uuid4().hex,
            },
        }
        response = await env.client.post(f"/v1/sessions/{session_id}/events", json=event)
        assert response.status_code == 202, response.text
        assert response.json()["pending_id"]
        retry = await env.client.post(f"/v1/sessions/{session_id}/events", json=event)
        assert retry.json() == response.json()
        texts.append(text)
    snapshot = (await env.client.get(f"/v1/sessions/{session_id}")).json()
    assert snapshot["host_id"] is None and snapshot["runner_id"] is None
    assert [item["content"][-1]["text"] for item in snapshot["pending_inputs"]] == texts
    _bind(env, session_id)
    forwarded: list[dict[str, Any]] = []
    runner = _stub_runner(monkeypatch, forwarded)
    try:
        for item in env.conv_store.list_pending_inputs(session_id):
            await env.app.state.startup_inputs._deliver(env.app, session_id, item)
    finally:
        await runner.aclose()
    turns = [event for event in forwarded if event.get("type") == "message"]
    assert [turn["content"][-1]["text"] for turn in turns] == texts
    assert env.conv_store.list_pending_inputs(session_id) == []


async def test_native_mirror_retry_does_not_consume_next_identical_input(
    startup_env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = startup_env
    session_id = await _create(env, name=CODEX_NATIVE_CODING_AGENT.agent_name)
    response = await env.client.post(f"/v1/sessions/{session_id}/events", json=_INPUT)
    assert response.status_code == 202, response.text
    first = _bind(env, session_id)
    startup = env.app.state.startup_inputs
    forwarded: list[dict[str, Any]] = []
    runner = _stub_runner(monkeypatch, forwarded)

    async def echo(source: str):
        result = await env.client.post(
            f"/v1/sessions/{session_id}/events",
            json={
                "type": "external_conversation_item",
                "data": {
                    "item_type": "message",
                    "item_data": _INPUT["data"],
                    "response_id": source,
                    "source_id": source,
                },
            },
        )
        assert result.status_code == 202, result.text

    try:
        await startup._deliver(env.app, session_id, first)
        pending_inputs.reset_for_tests()
        await echo("native-first")
        [second] = env.conv_store.list_pending_inputs(session_id)
        await startup._deliver(env.app, session_id, second)
        await echo("native-first")
        assert env.conv_store.list_pending_inputs(session_id)[0].id == second.id
        pending_inputs.reset_for_tests()
        await echo("native-second")
    finally:
        await runner.aclose()
    assert env.conv_store.list_pending_inputs(session_id) == []
    assert len([event for event in forwarded if event.get("type") == "message"]) == 2
    snapshot = (await env.client.get(f"/v1/sessions/{session_id}")).json()
    assert len([item for item in snapshot["items"] if item["type"] == "message"]) == 2


async def test_saved_input_waits_while_clear_moves_the_session(
    startup_env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A saved input the host worker meets while ``/clear`` moves the session waits.

    It is neither run in the session being moved nor marked failed; once the
    move ends the worker delivers it on its own, exactly once.
    """
    from omnigent.server.routes._sessions import orchestration

    env = startup_env
    forwarded: list[dict[str, Any]] = []
    runner = _stub_runner(monkeypatch, forwarded)
    session_id = await _create(env)
    host_id = uuid4().hex
    saved = env.conv_store.list_pending_inputs(session_id)[0]
    env.conv_store.set_host_id(session_id, host_id, "/tmp/managed-workspace")
    env.conv_store.set_runner_id(session_id, uuid4().hex)
    _connect_host(env, host_id)
    startup = env.app.state.startup_inputs

    def turns() -> list[dict[str, Any]]:
        return [event for event in forwarded if event.get("type") == "message"]

    refused, passes = [0], [0]
    waits_out_move, recover = startup._waits_out_session_move, startup._recover_session

    async def count_refusals(*args: Any) -> bool:
        waited = await waits_out_move(*args)
        refused[0] += waited
        return waited

    async def count_passes(*args: Any) -> bool:
        passes[0] += 1
        return await recover(*args)

    monkeypatch.setattr(startup, "_waits_out_session_move", count_refusals)
    monkeypatch.setattr(startup, "_recover_session", count_passes)
    moving = orchestration._mark_session_moving(session_id)
    moving.__enter__()
    startup.host_changed(env.app, host_id)
    [(_, worker, _)] = startup._workers.values()
    try:
        # The worker keeps retrying while the move holds the session.
        await poll_until_async(lambda: refused[0] >= 3, timeout_s=10)
        [pending] = env.conv_store.list_pending_inputs(session_id)
        assert (pending.id, pending.status) == (saved.id, "in_progress")
        assert env.conv_store.list_items(session_id).data == []
        assert turns() == []

        moving.__exit__(None, None, None)
        wake_startup_worker(host_id)
        await poll_until_async(
            lambda: len(turns()) == 1 and not env.conv_store.list_pending_inputs(session_id),
            timeout_s=10,
        )
        # A full pass after the delivery finished does not deliver it again.
        delivered_at = passes[0]
        wake_startup_worker(host_id)
        await poll_until_async(lambda: passes[0] > delivered_at, timeout_s=10)
        assert len(turns()) == 1
    finally:
        if orchestration._session_is_moving(session_id):
            moving.__exit__(None, None, None)
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
        await runner.aclose()


async def test_pending_input_retains_request_options_on_service_restart(startup_env: _Env) -> None:
    env = startup_env
    event = {**_INPUT, "model_override": "chosen-model", "tools": []}
    session_id = await _create(env, initial_input=event)
    item = _bind(env, session_id)
    startup = ManagedStartupInputs(env.conv_store, env.app.state.host_registry)
    dispatched = []

    async def dispatch(context: StartupInputContext, session_id: str, event: SessionEventInput):
        assert await context.claim(env.conv_store, session_id)
        dispatched.append(event)
        return {"queued": True}

    startup.dispatch = dispatch
    await startup._deliver(env.app, session_id, item)
    assert dispatched[0].model_override == "chosen-model"
    assert dispatched[0].tools == []
    assert "startup_options" not in dispatched[0].data


@pytest.mark.parametrize("detail", [None, "harness is not configured on this host"])
async def test_host_refusal_keeps_startup_input_without_repeated_launches(
    startup_env: _Env, monkeypatch: pytest.MonkeyPatch, detail: str | None
) -> None:
    env = startup_env
    session_id = await _create(env)
    saved = _bind(env, session_id)
    conv = env.conv_store.get_conversation(session_id)
    env.app.state.host_registry.register(
        conv.host_id,
        AsyncMock(),
        HostHelloFrame(version="test", frame_protocol_version=1, name="startup-test", runners=[]),
        owner=None,
        registered_with_managed_token=True,
    )
    launch = AsyncMock(
        return_value=_HostLaunchAttempt(
            runner_id=uuid4().hex, error_code="harness_not_configured", error=detail
        )
    )
    monkeypatch.setattr(
        "omnigent.server.routes.sessions._get_runner_client", AsyncMock(return_value=None)
    )
    monkeypatch.setattr("omnigent.server.routes.sessions._launch_runner_on_host", launch)
    startup = env.app.state.startup_inputs
    await startup._deliver(env.app, session_id, saved)
    await startup._deliver(env.app, session_id, saved)
    assert launch.await_count == 1
    [pending] = env.conv_store.list_pending_inputs(session_id)
    assert pending.id == saved.id and pending.status == "failed"
    [error] = env.conv_store.list_items(session_id).data
    assert error.data.code == "startup_input_failed"
    assert (detail or "The host refused to launch the session") in error.data.message


async def test_saved_sdk_skill_resolves_after_launch_and_replaces_pending_bubble(
    startup_env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = startup_env
    calls: list[tuple[str, dict[str, Any]]] = []
    meta_text = "<skill>Inspect the saved instruction and its workspace.</skill>"

    def handle(request: httpx.Request) -> httpx.Response:
        calls.append((request.url.path, json.loads(request.content)))
        if request.url.path.endswith("/skills/resolve"):
            return httpx.Response(200, json={"meta_text": meta_text})
        return httpx.Response(202, json={"queued": True})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle), base_url="http://runner"
    ) as runner:

        async def get_runner(*_: Any, **__: Any) -> httpx.AsyncClient:
            return runner

        monkeypatch.setattr("omnigent.server.routes.sessions._get_runner_client", get_runner)
        agent = await create_test_agent(
            env.client,
            skills=[{"name": "review", "description": "Review a change", "content": meta_text}],
        )
        response = await env.client.post(
            "/v1/sessions",
            json={
                "agent_id": agent["id"],
                "host_type": "managed",
                "initial_input": {
                    "type": "slash_command",
                    "data": {
                        "kind": "skill",
                        "name": "review",
                        "arguments": "the startup flow",
                    },
                },
            },
        )
        assert response.status_code == 201, response.text
        session_id = response.json()["id"]
        saved = _bind(env, session_id)
        assert not [path for path, _ in calls if path.endswith(("/skills/resolve", "/events"))], (
            "skill resolution and delivery must wait for the host"
        )
        startup = env.app.state.startup_inputs
        await startup._deliver(env.app, session_id, saved)
        await startup._deliver(env.app, session_id, saved)

    assert len([path for path, _ in calls if path.endswith("/skills/resolve")]) == 1
    [turn] = [body for path, body in calls if path.endswith("/events")]
    assert turn["content"] == [{"type": "input_text", "text": meta_text}]
    assert env.conv_store.list_pending_inputs(session_id) == []
    items = env.conv_store.list_items(session_id).data
    [visible] = [item for item in items if item.type == "slash_command"]
    [hidden] = [item for item in items if item.type == "message"]
    assert visible.id == saved.id
    assert visible.data.name == "review" and visible.data.arguments == "the startup flow"
    assert hidden.data.is_meta and hidden.id == turn["persisted_item_id"]


def _connect_host(env: _Env, host_id: str) -> Any:
    return env.app.state.host_registry.register(
        host_id,
        AsyncMock(),
        HostHelloFrame(version="test", frame_protocol_version=1, name="startup-test", runners=[]),
        owner=None,
        registered_with_managed_token=True,
    )


def _stub_launch(
    env: _Env,
    monkeypatch: pytest.MonkeyPatch,
    *,
    error_code: str | None = None,
    error: str | None = None,
) -> AsyncMock:
    """Stand in for the host's spawn verdict; the real launch binds the runner first."""

    async def launch(conv: Any, *_: Any) -> _HostLaunchAttempt:
        runner_id = uuid4().hex
        env.conv_store.set_runner_id(conv.id, runner_id)
        return _HostLaunchAttempt(runner_id=runner_id, error_code=error_code, error=error)

    stub = AsyncMock(side_effect=launch)
    monkeypatch.setattr("omnigent.server.routes.sessions._launch_runner_on_host", stub)
    return stub


async def test_host_replica_starts_the_runner_its_launch_skipped(
    startup_env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A launch that bound the host on another replica left no runner; the host's replica
    starts one, then clears the session's startup state."""
    env = startup_env
    session_id = await _create(env, initial_input=None)
    host_id = uuid4().hex
    env.conv_store.set_host_id(session_id, host_id, "/tmp/managed-workspace")
    connection = _connect_host(env, host_id)
    launch = _stub_launch(env, monkeypatch)
    startup = env.app.state.startup_inputs

    assert await startup._recover_session(env.app, session_id, connection) is True
    assert launch.await_count == 1
    assert await startup._recover_session(env.app, session_id, connection) is False
    assert launch.await_count == 1
    conv = env.conv_store.get_conversation(session_id)
    assert conv is not None and STARTUP_LABEL not in conv.labels
    assert env.conv_store.list_items(session_id).data == []


async def test_refused_recovery_launch_is_reported_once(
    startup_env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = startup_env
    session_id = await _create(env, initial_input=None)
    host_id = uuid4().hex
    env.conv_store.set_host_id(session_id, host_id, "/tmp/managed-workspace")
    connection = _connect_host(env, host_id)
    launch = _stub_launch(
        env,
        monkeypatch,
        error_code="harness_not_configured",
        error="harness is not configured on this host",
    )
    startup = env.app.state.startup_inputs

    await startup._recover_session(env.app, session_id, connection)
    await startup._recover_session(env.app, session_id, connection)
    assert launch.await_count == 1
    [error] = env.conv_store.list_items(session_id).data
    assert isinstance(error.data, ErrorData) and error.data.code == "startup_input_failed"
    assert "harness is not configured on this host" in error.data.message


async def test_finished_startup_skips_pending_input_reads(
    startup_env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = startup_env
    session_id = await _create(env, initial_input=None)
    host_id = uuid4().hex
    env.conv_store.set_host_id(session_id, host_id, "/tmp/managed-workspace")
    env.conv_store.set_runner_id(session_id, uuid4().hex)
    startup = env.app.state.startup_inputs
    assert (
        await startup._recover_session(env.app, session_id, _connect_host(env, host_id)) is False
    )
    reads = AsyncMock()
    monkeypatch.setattr(env.conv_store, "list_pending_inputs", reads)
    conv = env.conv_store.get_conversation(session_id)
    assert conv is not None
    assert not await startup.accepts(conv, env.app)
    reads.assert_not_called()


async def test_host_worker_starts_the_runner_once_the_launch_binds_its_host(
    startup_env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The host connects before its launch binds a session; the worker keeps checking."""
    env = startup_env
    session_id = await _create(env, initial_input=None)
    host_id = uuid4().hex
    _connect_host(env, host_id)
    launch = _stub_launch(env, monkeypatch)
    startup = env.app.state.startup_inputs

    startup.host_changed(env.app, host_id)
    [(_, worker, _)] = startup._workers.values()
    try:
        await asyncio.sleep(0.5)
        assert launch.await_count == 0
        env.conv_store.set_host_id(session_id, host_id, "/tmp/managed-workspace")
        for _ in range(100):
            conv = env.conv_store.get_conversation(session_id)
            if conv is not None and STARTUP_LABEL not in conv.labels:
                break
            await asyncio.sleep(0.1)
        assert launch.await_count == 1
        assert conv is not None and STARTUP_LABEL not in conv.labels
        assert not worker.done()
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)


async def test_input_saved_while_startup_finishes_is_still_delivered(
    startup_env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A follow-up accepted just before the label was cleared must not be stranded."""
    env = startup_env
    session_id = await _create(env, initial_input=None)
    host_id = uuid4().hex
    env.conv_store.set_host_id(session_id, host_id, "/tmp/managed-workspace")
    env.conv_store.set_runner_id(session_id, uuid4().hex)
    connection = _connect_host(env, host_id)
    startup = env.app.state.startup_inputs
    assert await startup._recover_session(env.app, session_id, connection) is False
    conv = env.conv_store.get_conversation(session_id)
    assert conv is not None and STARTUP_LABEL not in conv.labels

    saved = await startup.enqueue(
        session_id,
        SessionEventInput.model_validate(_INPUT),
        user_id=None,
        headers=Headers(),
        first=False,
    )
    conv = env.conv_store.get_conversation(session_id)
    assert conv is not None and conv.labels[STARTUP_LABEL] == "ready"
    delivered: list[str] = []

    async def deliver(_app: Any, _session_id: str, item: Any) -> None:
        delivered.append(item.id)

    monkeypatch.setattr(startup, "_deliver", deliver)
    env.conv_store.delete_label(session_id, STARTUP_LABEL)
    assert await startup._recover_session(env.app, session_id, connection) is True
    await asyncio.sleep(0)
    assert delivered == [saved.id]


async def test_failed_create_launch_is_visible_to_every_replica(
    startup_env: _Env,
) -> None:
    env = startup_env
    session_id = await _create(env)
    host_id = uuid4().hex
    env.conv_store.set_host_id(session_id, host_id, "/tmp/managed-workspace")
    startup = env.app.state.startup_inputs
    await startup.record_launch_failure(session_id, "spend limit reached")
    conv = env.conv_store.get_conversation(session_id)
    assert conv is not None and conv.labels[STARTUP_LABEL] == "failed"
    # No sandbox is left to deliver the saved first input; say so in the transcript.
    [pending] = env.conv_store.list_pending_inputs(session_id)
    assert pending.status == "failed"
    [error] = env.conv_store.list_items(session_id).data
    assert isinstance(error.data, ErrorData) and "spend limit reached" in error.data.message
    # The snapshot keeps the undelivered message so the client can show it.
    snapshot = (await env.client.get(f"/v1/sessions/{session_id}")).json()
    assert snapshot["pending_inputs"] == []
    assert [entry["content"] for entry in snapshot["failed_inputs"]] == [_INPUT["data"]["content"]]
    # Another replica has no tracker entry for the launch.
    env.app.state.managed_launches = type(env.app.state.managed_launches)()
    assert not await startup.accepts(conv, env.app)
    assert (
        await startup._recover_session(env.app, session_id, _connect_host(env, host_id)) is False
    )


async def test_registration_timeout_fences_prompt_before_provider_hint(
    startup_env: _Env, db_uri: str
) -> None:
    from omnigent.server.managed_hosts import ManagedLaunchTracker
    from omnigent.server.scheduled.fire import _ClaimedRunRecorder
    from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore
    from tests.server.helpers import FakeSandboxLauncher
    from tests.server.scheduled.test_claimed_fire import _claim, _deps, _runs
    from tests.server.test_managed_hosts import _injected_config

    env = startup_env
    session_id = await _create(env)
    [saved] = env.conv_store.list_pending_inputs(session_id)
    store = SqlAlchemyScheduledTaskStore(db_uri)
    store.configure_dispatch(True)
    claimed = _claim(store, execution_target="managed_sandbox", host_id=None, workspace=None)
    host_id = claimed.lease.run.host_id
    fake = FakeSandboxLauncher()
    env.host_store.register_managed_host(
        host_id=host_id,
        name="late-host",
        user_id="local",
        token="launch-token",
        token_expires_at=2**31,
        provider=fake.provider,
        sandbox_id="late-sandbox",
    )
    startup = env.app.state.startup_inputs
    startup.dispatch = AsyncMock(return_value={})
    tracker = ManagedLaunchTracker()
    tracker.begin(session_id)
    state = tracker.get(session_id)
    assert state is not None
    hint_started = asyncio.Event()
    release_hint = threading.Event()
    loop = asyncio.get_running_loop()

    def hint() -> str:
        loop.call_soon_threadsafe(hint_started.set)
        release_hint.wait()
        return "Inspect provider logs."

    state.host_online_failure_hint = hint

    async def launching() -> None:
        try:
            await asyncio.Future()
        finally:
            state.host_online_failure_hint = None

    launch = asyncio.create_task(launching())
    recorder = _ClaimedRunRecorder(
        _deps(
            store,
            conversation_store=env.conv_store,
            host_store=env.host_store,
            startup_inputs=startup,
            managed_launches=tracker,
            sandbox_config=_injected_config(fake),
        ),
        claimed.task,
        claimed.lease,
        registration_timeout_s=0.01,
    )
    await recorder.session_created(session_id)
    conv = env.conv_store.get_conversation(session_id)
    assert conv is not None
    failure = asyncio.create_task(recorder.hand_off_managed(conv, claimed.task, lambda *_: launch))
    try:
        await asyncio.wait_for(hint_started.wait(), 5)
        env.conv_store.set_host_id(session_id, host_id, "/tmp/workspace")
        env.conv_store.set_runner_id(session_id, uuid4().hex)
        connection = _connect_host(env, host_id)
        # A new worker and a delivery that already read the pending item both lose the claim.
        assert not await startup._recover_session(env.app, session_id, connection)
        context = StartupInputContext(env.app, Headers(), saved.created_by, saved.id)
        assert not await context.claim(env.conv_store, session_id)
        await startup._deliver(env.app, session_id, saved)
        startup.dispatch.assert_not_awaited()
        release_hint.set()
        await asyncio.wait_for(failure, 5)
    finally:
        release_hint.set()
        for task in (failure, launch):
            task.cancel()
        await asyncio.gather(failure, launch, return_exceptions=True)
    [run] = _runs(store, claimed.task)
    assert (run.status, run.error_code) == ("failed", "sandbox_registration_timeout")
    assert run.error == (
        "the sandbox did not register within 0.01 seconds — Inspect provider logs."
    )
    [error] = env.conv_store.list_items(session_id).data
    assert isinstance(error.data, ErrorData)
    assert error.data.message == f"The message could not be delivered: {run.error}"
    assert env.conv_store.list_pending_inputs(session_id)[0].status == "failed"
    assert fake.terminated == ["late-sandbox"]
    assert state.host_online_failure_hint is None


async def _session_count(env: _Env) -> int:
    response = await env.client.get("/v1/sessions")
    assert response.status_code == 200, response.text
    return len(response.json()["data"])


async def test_initial_files_without_initial_input_create_nothing(startup_env: _Env) -> None:
    env = startup_env
    agent = await create_test_agent(env.client)
    before = await _session_count(env)
    response = await env.client.post(
        "/v1/sessions",
        data={"metadata": json.dumps({"agent_id": agent["id"], "host_type": "managed"})},
        files=[("initial_files", ("context.txt", b"orphan attachment", "text/plain"))],
    )
    assert response.status_code == 400, response.text
    assert await _session_count(env) == before


async def test_failed_initial_upload_deletes_the_new_session(
    startup_env: _Env, db_uri: str
) -> None:
    env = startup_env
    agent = await create_test_agent(env.client)
    before = await _session_count(env)
    created: list[str] = []
    upload = env.app.state.initial_file_upload

    async def failing_upload(request: Any, session_id: str, file: Any) -> dict[str, Any]:
        created.append(session_id)
        await upload(request, session_id, file)
        raise RuntimeError("attachment storage is unavailable")

    env.app.state.initial_file_upload = failing_upload
    with pytest.raises(RuntimeError, match="attachment storage is unavailable"):
        await env.client.post(
            "/v1/sessions",
            data={
                "metadata": json.dumps(
                    {"agent_id": agent["id"], "host_type": "managed", "initial_input": _INPUT}
                )
            },
            files=[("initial_files", ("context.txt", b"never delivered", "text/plain"))],
        )
    assert await _session_count(env) == before
    [session_id] = created
    assert env.conv_store.get_conversation(session_id) is None
    assert SqlAlchemyFileStore(db_uri).list(session_id=session_id).data == []


async def test_crashed_create_launch_is_recorded_on_the_session(
    startup_env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = startup_env

    async def crash(**_: Any) -> None:
        raise RuntimeError("store unavailable")

    monkeypatch.setattr(routes_core, "_run_managed_launch", crash)
    session_id = await _create(env)
    # The failed label lands before its error item.
    for _ in range(50):
        conv = env.conv_store.get_conversation(session_id)
        items = env.conv_store.list_items(session_id).data
        if conv is not None and conv.labels.get(STARTUP_LABEL) == "failed" and items:
            break
        await asyncio.sleep(0.1)
    assert conv is not None and conv.labels.get(STARTUP_LABEL) == "failed"
    [error] = items
    assert isinstance(error.data, ErrorData) and "store unavailable" in error.data.message


async def test_launch_cancelled_at_shutdown_before_binding_fails_its_saved_input(
    startup_env: _Env,
) -> None:
    """A launch shutdown gives up on before it binds a host leaves no replica to deliver
    the saved first message, so the session reports that instead of waiting forever."""
    from omnigent.server.routes.sessions import cancel_managed_launch_tasks

    env = startup_env
    session_id = await _create(env)

    # The drain precedes the launch's five-second failure-recording window.
    await asyncio.wait_for(cancel_managed_launch_tasks(drain_s=0.2), timeout=budget(10.0))

    conv = env.conv_store.get_conversation(session_id)
    assert conv is not None and conv.labels[STARTUP_LABEL] == "failed"
    [pending] = env.conv_store.list_pending_inputs(session_id)
    assert pending.status == "failed"
    [error] = env.conv_store.list_items(session_id).data
    assert isinstance(error.data, ErrorData) and "shut down" in error.data.message


async def test_refused_input_does_not_hold_back_the_next_one(
    startup_env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Policy denies A; B behind it is still delivered, and retrying A doesn't replay B."""
    env = startup_env
    session_id = await _create(env)
    host_id = uuid4().hex
    env.conv_store.set_host_id(session_id, host_id, "/tmp/managed-workspace")
    env.conv_store.set_runner_id(session_id, uuid4().hex)
    connection = _connect_host(env, host_id)
    startup = env.app.state.startup_inputs
    first = env.conv_store.list_pending_inputs(session_id)[0]
    follow_up = {
        "type": "message",
        "data": {"role": "user", "content": [{"type": "input_text", "text": "Second input"}]},
    }
    second = await startup.enqueue(
        session_id,
        SessionEventInput.model_validate(follow_up),
        user_id=None,
        headers=Headers(),
        first=False,
    )
    denied_texts = {_TEXT}

    async def evaluate(_request: Any, _session_id: str, _conv: Any, body: Any, *_: Any, **__: Any):
        text = body.data["content"][-1]["text"]
        return (
            {"verdict": "deny", "reason": "Blocked test input"} if text in denied_texts else None
        )

    monkeypatch.setattr(
        "omnigent.server.routes.sessions.routes_events._evaluate_input_policy", evaluate
    )
    forwarded: list[dict[str, Any]] = []
    runner = _stub_runner(monkeypatch, forwarded)

    def sent() -> list[str]:
        return [
            event["content"][-1]["text"] for event in forwarded if event.get("type") == "message"
        ]

    async def recover_until_idle() -> None:
        for _ in range(10):
            await startup._recover_session(env.app, session_id, connection)
            await asyncio.gather(*startup._deliveries.values(), return_exceptions=True)

    try:
        await recover_until_idle()
        assert sent() == ["Second input"]
        [refused] = env.conv_store.list_pending_inputs(session_id)
        assert refused.id == first.id and refused.status == "failed"
        assert second.id not in {
            item.id for item in env.conv_store.list_pending_inputs(session_id)
        }

        denied_texts.clear()
        assert await startup.retry(session_id)
        await recover_until_idle()
        assert sent() == ["Second input", _TEXT]
        assert env.conv_store.list_pending_inputs(session_id) == []
    finally:
        await runner.aclose()


async def test_an_automatic_input_waits_until_sent_or_its_unread_window_ends(
    startup_env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only an automatic input of the asked kind counts: unsent, or sent and unread within the
    window."""
    env = startup_env
    session_id = await _create(env)
    startup = env.app.state.startup_inputs
    monkeypatch.setattr("omnigent.server.startup_inputs.wake_startup_worker", lambda *_: None)

    async def enqueue(text: str, automatic: str | None = None) -> None:
        await startup.enqueue(
            session_id,
            SessionEventInput.model_validate(
                {
                    "type": "message",
                    "data": {"role": "user", "content": [{"type": "input_text", "text": text}]},
                }
            ),
            user_id=None,
            headers=Headers(),
            first=False,
            automatic=automatic,
        )

    await enqueue("Typed by owner")
    assert not await startup.has_waiting_automatic(session_id, "ticket_update")
    await enqueue("Digest", automatic="ticket_update")
    assert await startup.has_waiting_automatic(session_id, "ticket_update")
    assert not await startup.has_waiting_automatic(session_id, "scheduled_prompt")
    [digest] = [
        item
        for item in env.conv_store.list_pending_inputs(session_id)
        if item.data.content[-1]["text"] == "Digest"
    ]
    assert not await startup.has_waiting_automatic(
        session_id, "ticket_update", other_than=digest.id
    )
    assert env.conv_store.transition_pending_input(
        session_id, digest.id, expected="in_progress", status="incomplete"
    )
    # Sent and unread: it still waits within the window, and no longer past it.
    key = (current_workspace_id(), session_id, digest.id)
    startup._sent_at[key] = time.time() - 10
    assert await startup.has_waiting_automatic(session_id, "ticket_update", sent_within_s=60)
    assert not await startup.has_waiting_automatic(session_id, "ticket_update")
    startup._sent_at[key] = time.time() - 90
    assert not await startup.has_waiting_automatic(session_id, "ticket_update", sent_within_s=60)


async def test_undeliverable_automatic_input_expires_into_one_catch_up_note(
    startup_env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An automatic turn that can't be delivered expires; a person's keeps its failed state."""
    env = startup_env
    session_id = await _create(env)
    host_id = uuid4().hex
    env.conv_store.set_host_id(session_id, host_id, "/tmp/managed-workspace")
    env.conv_store.set_runner_id(session_id, uuid4().hex)
    connection = _connect_host(env, host_id)
    startup = env.app.state.startup_inputs

    async def enqueue(text: str, automatic: str | None = None) -> None:
        await startup.enqueue(
            session_id,
            SessionEventInput.model_validate(
                {
                    "type": "message",
                    "data": {"role": "user", "content": [{"type": "input_text", "text": text}]},
                }
            ),
            user_id=None,
            headers=Headers(),
            first=False,
            automatic=automatic,
        )

    denied_texts = {_TEXT, "Digest A", "Typed by owner", "Routed comment"}

    async def evaluate(_request: Any, _session_id: str, _conv: Any, body: Any, *_: Any, **__: Any):
        text = body.data["content"][-1]["text"]
        return {"verdict": "deny", "reason": "Session down"} if text in denied_texts else None

    monkeypatch.setattr(
        "omnigent.server.routes.sessions.routes_events._evaluate_input_policy", evaluate
    )
    forwarded: list[dict[str, Any]] = []
    runner = _stub_runner(monkeypatch, forwarded)

    def sent() -> list[str]:
        return [
            event["content"][-1]["text"] for event in forwarded if event.get("type") == "message"
        ]

    async def recover_until_idle() -> None:
        for _ in range(10):
            await startup._recover_session(env.app, session_id, connection)
            await asyncio.gather(*startup._deliveries.values(), return_exceptions=True)

    try:
        await enqueue("Digest A", automatic="ticket_update")
        await enqueue("Typed by owner")
        # The shared delivery helper leaves a turn carrying someone's words unmarked.
        await deliver_to_session(
            env.app, startup, session_id, "Routed comment", user_id=None, stable_id=uuid4().hex
        )
        await recover_until_idle()
        assert sent() == []
        _, failed, _ = await startup.snapshot(env.conv_store.get_conversation(session_id))
        assert [entry["content"][-1]["text"] for entry in failed] == [
            _TEXT,
            "Typed by owner",
            "Routed comment",
        ]
        errors = [
            item.data.message
            for item in env.conv_store.list_items(session_id).data
            if item.type == "error"
        ]
        assert all("Digest A" not in message for message in errors)
        labels = env.conv_store.get_conversation(session_id).labels
        assert labels[EXPIRED_AUTOMATIC_LABEL].endswith(":1")

        denied_texts.clear()
        await enqueue("Digest C", automatic="ticket_update")
        await recover_until_idle()
        assert sent()[0] == "Digest C"
        [note] = sent()[1:]
        assert note.startswith("[System: Catch-up]\nCatch-up:") and "1 automatic update " in note
        assert "Re-read the board" not in note
        assert EXPIRED_AUTOMATIC_LABEL not in env.conv_store.get_conversation(session_id).labels
        assert len((await startup.snapshot(env.conv_store.get_conversation(session_id)))[1]) == 3

        monkeypatch.setenv(AUTOMATIC_TTL_ENV, "0")
        await enqueue("Old digest", automatic="ticket_update")
        expired_at = time.time() + 2
        monkeypatch.setattr("omnigent.server.startup_inputs.time.time", lambda: expired_at)
        await recover_until_idle()
        assert "Old digest" not in sent()
        assert (
            sent()[-1].startswith("[System: Catch-up]\n") and "1 automatic update " in sent()[-1]
        )
    finally:
        await runner.aclose()


async def test_native_receipt_wakes_the_host_worker(
    startup_env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The transcript echo that replaces a submitted input frees the next one at once."""
    env = startup_env
    session_id = await _create(env, name=CODEX_NATIVE_CODING_AGENT.agent_name)
    entry = _bind(env, session_id)
    startup = env.app.state.startup_inputs

    async def dispatch(context: StartupInputContext, session_id: str, _: SessionEventInput):
        assert await context.claim(env.conv_store, session_id)
        return {"queued": True, "pending_id": "pending"}

    startup.dispatch = dispatch
    await startup._deliver(env.app, session_id, entry)
    assert env.conv_store.list_pending_inputs(session_id)[0].status == "incomplete"
    woken: list[tuple[str, ...]] = []
    monkeypatch.setattr(
        "omnigent.server.routes._sessions.orchestration.wake_startup_worker",
        lambda *wake: woken.append(wake),
    )
    pending_inputs.reset_for_tests()
    await _simulate_transcript_forwarder_echo(env.client, session_id, _TEXT)
    assert env.conv_store.list_pending_inputs(session_id) == []
    conv = env.conv_store.get_conversation(session_id)
    assert conv is not None and woken == [(conv.host_id, session_id)]


async def test_a_drained_saved_queue_reads_empty_to_the_queue_stats(
    startup_env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Once the last saved input's echo replaces it, the next pass reports nothing waiting."""
    from omnigent.server import session_queue_stats

    env = startup_env
    monkeypatch.setattr("omnigent.server.startup_inputs.wake_startup_worker", lambda *_: None)
    monkeypatch.setattr(
        "omnigent.server.routes._sessions.orchestration.wake_startup_worker", lambda *_: None
    )
    session_id = await _create(env, name=CLAUDE_NATIVE_CODING_AGENT.agent_name)
    host_id = uuid4().hex
    env.conv_store.set_host_id(session_id, host_id, "/tmp/managed-workspace")
    env.conv_store.set_runner_id(session_id, uuid4().hex)
    connection = _connect_host(env, host_id)
    startup = env.app.state.startup_inputs

    async def dispatch(context: StartupInputContext, session_id: str, _: SessionEventInput):
        assert await context.claim(env.conv_store, session_id)
        return {"queued": True, "pending_id": "pending"}

    startup.dispatch = dispatch
    try:
        await startup._recover_session(env.app, session_id, connection)
        await asyncio.gather(*startup._deliveries.values())
        assert session_queue_stats.queue_depth(session_id) == 1
        pending_inputs.reset_for_tests()
        await _simulate_transcript_forwarder_echo(env.client, session_id, _TEXT)
        assert env.conv_store.list_pending_inputs(session_id) == []

        await startup._recover_session(env.app, session_id, connection)
        assert session_queue_stats.queue_depth(session_id) == 0
        assert (session_queue_stats.utilization(session_id) or {})["queued_for_s"] == 0.0
    finally:
        session_queue_stats.forget(session_id)


async def test_unconfirmed_native_submission_stops_holding_later_inputs(
    startup_env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A submitted input the CLI never echoes is failed, so later messages are not held."""
    env = startup_env
    monkeypatch.setattr("omnigent.server.startup_inputs._RECEIPT_TIMEOUT_S", 0)
    session_id = await _create(env, name=CLAUDE_NATIVE_CODING_AGENT.agent_name)
    entry = _bind(env, session_id)
    startup = env.app.state.startup_inputs
    pending_id = pending_inputs.record(
        session_id, [{"type": "input_text", "text": _TEXT}], stable_id=entry.id
    )

    async def dispatch(context: StartupInputContext, session_id: str, _: SessionEventInput):
        assert await context.claim(env.conv_store, session_id)
        return {"queued": True, "pending_id": pending_id}

    startup.dispatch = dispatch
    woken: list[tuple[str, ...]] = []
    monkeypatch.setattr(
        "omnigent.server.startup_inputs.wake_startup_worker", lambda *wake: woken.append(wake)
    )
    inputs_failed: list[str] = []
    monkeypatch.setattr(
        "omnigent.server.routes.sessions._publish_inputs_failed", inputs_failed.append
    )
    await startup._deliver(env.app, session_id, entry)
    await asyncio.gather(*startup._receipt_watches.values())
    assert inputs_failed == [session_id]

    [failed] = env.conv_store.list_pending_inputs(session_id)
    assert failed.id == entry.id and failed.status == "failed"
    assert not await startup.has_undelivered(session_id)
    assert pending_inputs.pending_id_for_stable_id(session_id, entry.id) is None
    [notice] = env.conv_store.list_items(session_id).data
    assert isinstance(notice.data, ErrorData) and notice.data.code == "startup_input_failed"
    conv = env.conv_store.get_conversation(session_id)
    assert conv is not None and woken == [(conv.host_id, session_id)]


@pytest.mark.parametrize(
    "elapsed", [10.0, 300.0, 3600.0], ids=["within-hold", "past-hold", "past-timeout"]
)
async def test_unconfirmed_native_submission_times_out_after_a_server_restart(
    startup_env: _Env, monkeypatch: pytest.MonkeyPatch, elapsed: float
) -> None:
    """A restart drops the receipt watch; recovery re-arms it from the recorded send time.

    Within the hold the next input waits; past it the next goes out while the first one's
    watch runs on to its timeout.
    """
    env = startup_env
    session_id = await _create(env, name=CLAUDE_NATIVE_CODING_AGENT.agent_name)
    host_id = uuid4().hex
    env.conv_store.set_host_id(session_id, host_id, "/tmp/managed-workspace")
    env.conv_store.set_runner_id(session_id, uuid4().hex)
    connection = _connect_host(env, host_id)
    original = env.app.state.startup_inputs
    first = env.conv_store.list_pending_inputs(session_id)[0]
    await original.enqueue(
        session_id,
        SessionEventInput.model_validate(
            {
                "type": "message",
                "data": {"role": "user", "content": [{"type": "input_text", "text": "Next"}]},
            }
        ),
        user_id=None,
        headers=Headers(),
        first=False,
    )
    sent: list[str] = []

    async def dispatch(context: StartupInputContext, session_id: str, event: SessionEventInput):
        assert await context.claim(env.conv_store, session_id)
        sent.append(event.data["content"][-1]["text"])
        return {"queued": True, "pending_id": f"pending_{len(sent)}"}

    original.dispatch = dispatch
    await original._deliver(env.app, session_id, first)
    assert sent == [_TEXT]
    # The restart: the watch and in-memory pending inputs are gone.
    await original.shutdown()
    pending_inputs.reset_for_tests()
    sent_label = env.conv_store.get_conversation(session_id).labels[SENT_AT_LABEL]
    assert sent_label.startswith(f"{first.id}:")
    env.conv_store.set_labels(session_id, {SENT_AT_LABEL: f"{first.id}:{time.time() - elapsed}"})
    restarted = ManagedStartupInputs(env.conv_store, original.hosts)
    restarted.dispatch = dispatch
    monkeypatch.setattr("omnigent.server.startup_inputs.wake_startup_worker", lambda *_: None)

    try:
        await restarted._recover_session(env.app, session_id, connection)
        await asyncio.gather(*restarted._deliveries.values())
        watches = [w for key, w in restarted._receipt_watches.items() if key[2] == first.id]
        if elapsed < _RECEIPT_TIMEOUT_S:
            [watch] = watches
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(asyncio.shield(watch), timeout=0.05)
            assert not watch.done()
            held = elapsed < _RECEIPT_HOLD_S
            assert [item.status for item in env.conv_store.list_pending_inputs(session_id)] == [
                "incomplete",
                "in_progress" if held else "incomplete",
            ]
            assert sent == ([_TEXT] if held else [_TEXT, "Next"])
            return
        # Past the timeout the watch may already have failed the input and gone.
        await asyncio.wait_for(asyncio.gather(*watches), timeout=5)
        await poll_until_async(
            lambda: env.conv_store.list_pending_inputs(session_id)[0].status == "failed",
            timeout_s=5,
        )
        await restarted._recover_session(env.app, session_id, connection)
        await asyncio.gather(*restarted._deliveries.values())
        assert sent == [_TEXT, "Next"]
        [failed, delivered] = env.conv_store.list_pending_inputs(session_id)
        assert failed.id == first.id and failed.status == "failed"
        assert delivered.status == "incomplete"
        notices = [
            item.data.code
            for item in env.conv_store.list_items(session_id).data
            if isinstance(item.data, ErrorData)
        ]
        assert notices == ["startup_input_failed"]
    finally:
        await restarted.shutdown()


async def _native_queue_with_follow_up(env: _Env) -> tuple[str, Any, Any, Any, list[str]]:
    """A native session on a connected host with one saved input and one queued behind it."""
    session_id = await _create(env, name=CLAUDE_NATIVE_CODING_AGENT.agent_name)
    host_id = uuid4().hex
    env.conv_store.set_host_id(session_id, host_id, "/tmp/managed-workspace")
    env.conv_store.set_runner_id(session_id, uuid4().hex)
    connection = _connect_host(env, host_id)
    startup = env.app.state.startup_inputs
    first = env.conv_store.list_pending_inputs(session_id)[0]
    await startup.enqueue(
        session_id,
        SessionEventInput.model_validate(
            {
                "type": "message",
                "data": {"role": "user", "content": [{"type": "input_text", "text": "Next"}]},
            }
        ),
        user_id=None,
        headers=Headers(),
        first=False,
    )
    sent: list[str] = []

    async def dispatch(context: StartupInputContext, session_id: str, event: SessionEventInput):
        assert await context.claim(env.conv_store, session_id)
        sent.append(event.data["content"][-1]["text"])
        return {"queued": True, "pending_id": f"pending_{len(sent)}"}

    startup.dispatch = dispatch
    return session_id, connection, startup, first, sent


async def test_receipt_timeout_waits_out_a_busy_turn(
    startup_env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Claude holds a prompt typed mid-turn until the turn ends; it isn't failed meanwhile."""
    env = startup_env
    monkeypatch.setattr("omnigent.server.startup_inputs._RECEIPT_TIMEOUT_S", 0)
    monkeypatch.setattr("omnigent.server.startup_inputs._RECEIPT_BUSY_RECHECK_S", 0.01)
    monkeypatch.setattr("omnigent.server.startup_inputs._RECEIPT_IDLE_GRACE_S", 0.01)
    monkeypatch.setattr("omnigent.server.startup_inputs.wake_startup_worker", lambda *_: None)
    session_id, _connection, startup, first, sent = await _native_queue_with_follow_up(env)
    status = {"value": "running"}
    monkeypatch.setattr(
        "omnigent.server.startup_inputs.session_is_busy",
        lambda _conv: status["value"] == "running",
    )
    await startup._deliver(env.app, session_id, first)
    [watch] = startup._receipt_watches.values()
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(asyncio.shield(watch), timeout=0.1)
    assert not watch.done()
    assert env.conv_store.list_pending_inputs(session_id)[0].status == "incomplete"

    status["value"] = "idle"
    await asyncio.wait_for(watch, timeout=5)
    assert env.conv_store.list_pending_inputs(session_id)[0].status == "failed"
    assert sent == [_TEXT]


async def test_late_echo_settles_an_input_failed_for_want_of_it(
    startup_env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An echo after the timeout marks the input delivered and leaves the next one queued."""
    env = startup_env
    monkeypatch.setattr("omnigent.server.startup_inputs._RECEIPT_TIMEOUT_S", 0)
    monkeypatch.setattr("omnigent.server.startup_inputs.wake_startup_worker", lambda *_: None)
    session_id, _connection, startup, first, _sent = await _native_queue_with_follow_up(env)
    await startup._deliver(env.app, session_id, first)
    await asyncio.gather(*startup._receipt_watches.values())
    assert [item.status for item in env.conv_store.list_pending_inputs(session_id)] == [
        "failed",
        "in_progress",
    ]
    pending_inputs.record(session_id, [{"type": "input_text", "text": "Next"}])

    await _simulate_transcript_forwarder_echo(env.client, session_id, _TEXT)

    [still_queued] = env.conv_store.list_pending_inputs(session_id)
    assert still_queued.status == "in_progress"
    assert still_queued.data.content[0]["text"] == "Next"
    assert pending_inputs.has_pending(session_id)
    [delivered] = [
        item
        for item in env.conv_store.list_items(session_id).data
        if item.type == "message" and item.response_id != "pending"
    ]
    assert delivered.data.content[-1]["text"] == _TEXT


async def test_undelivered_input_can_be_sent_again_or_dismissed(
    startup_env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = startup_env
    monkeypatch.setattr("omnigent.server.startup_inputs._RECEIPT_TIMEOUT_S", 0)
    monkeypatch.setattr("omnigent.server.startup_inputs.wake_startup_worker", lambda *_: None)
    inputs_failed: list[str] = []
    monkeypatch.setattr(
        "omnigent.server.routes.sessions._publish_inputs_failed", inputs_failed.append
    )
    session_id, _connection, startup, first, _sent = await _native_queue_with_follow_up(env)
    await startup._deliver(env.app, session_id, first)
    await asyncio.gather(*startup._receipt_watches.values())
    pending_id = pending_inputs.make_pending_id(session_id, first.id)
    base = f"/v1/sessions/{session_id}/failed-inputs/{pending_id}"

    retried = await env.client.post(f"{base}/retry")
    assert retried.status_code == 200, retried.text
    assert retried.json() == {"changed": True}
    assert env.conv_store.get_item(session_id, first.id).status == "in_progress"
    again = await env.client.post(f"{base}/retry")
    assert again.json() == {"changed": False}

    env.conv_store.transition_pending_input(
        session_id, first.id, expected="in_progress", status="failed"
    )
    inputs_failed.clear()
    dismissed = await env.client.delete(base)
    assert dismissed.json() == {"changed": True}
    assert env.conv_store.get_item(session_id, first.id) is None
    assert inputs_failed == [session_id]
    assert (await env.client.delete(base)).json() == {"changed": False}


async def _forwarder_echo(env: _Env, session_id: str, text: str, record_uuid: str) -> None:
    """Post a native transcript's user mirror as the forwarder does, keyed by its record."""
    response = await env.client.post(
        f"/v1/sessions/{session_id}/events",
        json={
            "type": "external_conversation_item",
            "data": {
                "item_type": "message",
                "item_data": {"role": "user", "content": [{"type": "input_text", "text": text}]},
                "response_id": f"resp_claude_{record_uuid}",
                "source_id": f"{record_uuid}:0:message",
            },
        },
    )
    assert response.status_code == 202, response.text


async def test_a_missing_echo_holds_the_next_input_only_briefly_and_order_is_kept(
    startup_env: _Env, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Inputs behind one whose echo is late go out after the hold, in order; the late echo
    then settles its own input once."""
    env = startup_env
    session_id = await _create(env, name=CLAUDE_NATIVE_CODING_AGENT.agent_name)
    host_id = uuid4().hex
    env.conv_store.set_host_id(session_id, host_id, "/tmp/managed-workspace")
    connection = _connect_host(env, host_id)
    startup = env.app.state.startup_inputs
    [first] = env.conv_store.list_pending_inputs(session_id)
    for text in ("Second", "Third"):
        await startup.enqueue(
            session_id,
            SessionEventInput.model_validate(
                {
                    "type": "message",
                    "data": {"role": "user", "content": [{"type": "input_text", "text": text}]},
                }
            ),
            user_id=None,
            headers=Headers(),
            first=False,
        )
    received: list[str] = []

    async def dispatch(context: StartupInputContext, session_id: str, event: SessionEventInput):
        assert await context.claim(env.conv_store, session_id)
        received.append(event.data["content"][-1]["text"])
        pending_id = pending_inputs.record(
            session_id, event.data["content"], stable_id=context.input_id
        )
        return {"queued": True, "pending_id": pending_id}

    async def recover() -> None:
        await startup._recover_session(env.app, session_id, connection)
        await asyncio.gather(*startup._deliveries.values(), return_exceptions=True)

    startup.dispatch = dispatch
    try:
        await recover()
        await recover()
        # Within the hold, the next input still waits for the first one's echo.
        assert received == [_TEXT]
        monkeypatch.setattr("omnigent.server.startup_inputs._RECEIPT_HOLD_S", 0)
        for _ in range(3):
            await recover()
        assert received == [_TEXT, "Second", "Third"]
        statuses = {
            item.id: item.status for item in env.conv_store.list_pending_inputs(session_id)
        }
        assert statuses[first.id] == "incomplete"

        # The first one's echo, after the hold, replaces its own row and nothing else.
        with caplog.at_level(
            logging.INFO, logger="omnigent.server.routes._sessions.orchestration"
        ):
            await _forwarder_echo(env, session_id, _TEXT, uuid4().hex)
        assert first.id not in {item.id for item in env.conv_store.list_pending_inputs(session_id)}
        users = [
            item
            for item in env.conv_store.list_items(session_id).data
            if item.type == "message" and getattr(item.data, "role", None) == "user"
        ]
        assert [item.data.content[-1]["text"] for item in users] == [_TEXT]
        assert not [r for r in caplog.records if "not stored again" in r.getMessage()]
    finally:
        for watch in startup._receipt_watches.values():
            watch.cancel()


@pytest.mark.parametrize(
    ("echo", "settled"),
    [
        ("First (as the transcript wrote it)", None),
        ("Second (as the transcript wrote it)", None),
        ("Second", "Second"),
    ],
    ids=["late-first-reformatted", "second-reformatted", "second-exact"],
)
async def test_an_echo_settles_only_its_own_input_while_several_await_theirs(
    startup_env: _Env,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    echo: str,
    settled: str | None,
) -> None:
    """Once the first input's hold ends and Second goes out, an echo that matches neither
    by text is stored as typed and settles neither, whichever input it came from; an exact
    echo settles its own input."""
    env = startup_env
    session_id = await _create(env, name=CLAUDE_NATIVE_CODING_AGENT.agent_name)
    host_id = uuid4().hex
    env.conv_store.set_host_id(session_id, host_id, "/tmp/managed-workspace")
    connection = _connect_host(env, host_id)
    startup = env.app.state.startup_inputs
    monkeypatch.setattr("omnigent.server.startup_inputs.wake_startup_worker", lambda *_: None)
    for text in ("Second", "Third"):
        await startup.enqueue(
            session_id,
            SessionEventInput.model_validate(
                {
                    "type": "message",
                    "data": {"role": "user", "content": [{"type": "input_text", "text": text}]},
                }
            ),
            user_id=None,
            headers=Headers(),
            first=False,
        )
    received: list[str] = []

    async def dispatch(context: StartupInputContext, session_id: str, event: SessionEventInput):
        assert await context.claim(env.conv_store, session_id)
        received.append(event.data["content"][-1]["text"])
        pending_id = pending_inputs.record(
            session_id, event.data["content"], stable_id=context.input_id
        )
        return {"queued": True, "pending_id": pending_id}

    async def recover() -> None:
        await startup._recover_session(env.app, session_id, connection)
        await asyncio.gather(*startup._deliveries.values(), return_exceptions=True)

    def pending_texts() -> dict[str, str]:
        return {
            item.data.content[-1]["text"]: item.status
            for item in env.conv_store.list_pending_inputs(session_id)
        }

    startup.dispatch = dispatch
    try:
        # The first input's hold ends with no echo; Second then goes out with a full hold.
        monkeypatch.setattr("omnigent.server.startup_inputs._RECEIPT_HOLD_S", 0.05)
        with caplog.at_level(logging.WARNING, logger="omnigent.server.startup_inputs"):
            await recover()
            await poll_until_async(
                lambda: any(
                    "has had no transcript echo" in record.getMessage()
                    for record in caplog.records
                ),
                timeout_s=5,
            )
        monkeypatch.setattr("omnigent.server.startup_inputs._RECEIPT_HOLD_S", 30.0)
        await recover()
        await recover()
        assert received == [_TEXT, "Second"]

        await _forwarder_echo(env, session_id, echo, uuid4().hex)
        items = env.conv_store.list_items(session_id).data
        users = [
            item.data.content[-1]["text"]
            for item in items
            if item.type == "message" and getattr(item.data, "role", None) == "user"
        ]
        if settled is None:
            # Stored as typed; no saved input is settled by a guess.
            assert pending_texts() == {
                _TEXT: "incomplete",
                "Second": "incomplete",
                "Third": "in_progress",
            }
            assert users == [echo]
        else:
            # An exact echo settles its own input; the earlier one it jumped over is shown
            # as possibly undelivered, not settled with another message's text.
            assert pending_texts() == {"Third": "in_progress"}
            assert users == [_TEXT, settled]
            assert [item.data.code for item in items if isinstance(item.data, ErrorData)]
    finally:
        for watch in startup._receipt_watches.values():
            watch.cancel()


async def test_a_lone_input_is_still_settled_by_its_reformatted_echo(
    startup_env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With one saved input awaiting its echo, a reformatted echo settles it by position."""
    env = startup_env
    session_id = await _create(env, name=CLAUDE_NATIVE_CODING_AGENT.agent_name)
    entry = _bind(env, session_id)
    startup = env.app.state.startup_inputs

    async def dispatch(context: StartupInputContext, session_id: str, event: SessionEventInput):
        assert await context.claim(env.conv_store, session_id)
        pending_id = pending_inputs.record(
            session_id, event.data["content"], stable_id=context.input_id
        )
        return {"queued": True, "pending_id": pending_id}

    startup.dispatch = dispatch
    monkeypatch.setattr("omnigent.server.startup_inputs.wake_startup_worker", lambda *_: None)
    try:
        await startup._deliver(env.app, session_id, entry)
        await _forwarder_echo(env, session_id, "Run it (as the transcript wrote it)", uuid4().hex)
        assert env.conv_store.list_pending_inputs(session_id) == []
    finally:
        for watch in startup._receipt_watches.values():
            watch.cancel()


async def test_a_held_input_says_why_once_its_hold_ends(
    startup_env: _Env, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The receipt watch names a submitted input whose echo outlasted the hold, and wakes the
    host worker so the next input goes out without waiting for its poll."""
    env = startup_env
    session_id = await _create(env, name=CLAUDE_NATIVE_CODING_AGENT.agent_name)
    entry = _bind(env, session_id)
    startup = env.app.state.startup_inputs
    monkeypatch.setattr("omnigent.server.startup_inputs._RECEIPT_HOLD_S", 0.05)

    async def dispatch(context: StartupInputContext, session_id: str, _: SessionEventInput):
        assert await context.claim(env.conv_store, session_id)
        return {"queued": True, "pending_id": "pending"}

    startup.dispatch = dispatch
    woken: list[tuple[str, ...]] = []
    monkeypatch.setattr(
        "omnigent.server.startup_inputs.wake_startup_worker", lambda *wake: woken.append(wake)
    )
    with caplog.at_level(logging.WARNING, logger="omnigent.server.startup_inputs"):
        await startup._deliver(env.app, session_id, entry)
        await poll_until_async(lambda: bool(woken), timeout_s=5)
    conv = env.conv_store.get_conversation(session_id)
    assert conv is not None and woken == [(conv.host_id, session_id)]
    assert any(
        "has had no transcript echo" in record.getMessage() and entry.id in record.getMessage()
        for record in caplog.records
    )
    for watch in startup._receipt_watches.values():
        watch.cancel()


async def test_confirmed_native_submission_is_not_failed_by_its_receipt_watch(
    startup_env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = startup_env
    session_id = await _create(env, name=CLAUDE_NATIVE_CODING_AGENT.agent_name)
    entry = _bind(env, session_id)
    startup = env.app.state.startup_inputs

    async def dispatch(context: StartupInputContext, session_id: str, _: SessionEventInput):
        assert await context.claim(env.conv_store, session_id)
        return {"queued": True, "pending_id": "pending"}

    startup.dispatch = dispatch
    await startup._deliver(env.app, session_id, entry)
    pending_inputs.reset_for_tests()
    await _simulate_transcript_forwarder_echo(env.client, session_id, _TEXT)
    assert env.conv_store.list_pending_inputs(session_id) == []

    monkeypatch.setattr("omnigent.server.startup_inputs._RECEIPT_TIMEOUT_S", 0)
    await startup._expire_unconfirmed(session_id, entry.id, "pending", delay=0)
    assert not [
        item
        for item in env.conv_store.list_items(session_id).data
        if isinstance(item.data, ErrorData)
    ]


async def test_the_snapshot_redraws_saved_messages_in_delivery_order_without_automatic_ones(
    startup_env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reload shows queued messages in delivery order with their queue times, minus automatic."""
    env = startup_env
    session_id = await _create(env)
    startup = env.app.state.startup_inputs
    monkeypatch.setattr("omnigent.server.startup_inputs.wake_startup_worker", lambda *_: None)
    saved = {}
    for text, automatic, from_session in (
        ("Digest", "ticket_update", None),
        ("From a worker", None, uuid4().hex),
        ("Typed first", None, None),
        ("Typed second", None, None),
    ):
        saved[text] = await startup.enqueue(
            session_id,
            SessionEventInput.model_validate(
                {
                    "type": "message",
                    "data": {"role": "user", "content": [{"type": "input_text", "text": text}]},
                }
            ),
            user_id=None,
            headers=Headers(),
            first=False,
            automatic=automatic,
            from_session=from_session,
        )
    # The digest and the first typed message were handed to the agent and await their echo.
    for text in ("Digest", "Typed first"):
        pending_inputs.record(
            session_id, [{"type": "input_text", "text": text}], stable_id=saved[text].id
        )

    snapshot = (await env.client.get(f"/v1/sessions/{session_id}")).json()

    entries = [
        entry for entry in snapshot["pending_inputs"] if entry["content"][-1]["text"] != _TEXT
    ]
    assert [
        (entry["content"][-1]["text"], entry.get("queued"), entry.get("created_at"))
        for entry in entries
    ] == [
        ("Typed first", True, int(saved["Typed first"].created_at)),
        ("Typed second", True, int(saved["Typed second"].created_at)),
        ("From a worker", None, int(saved["From a worker"].created_at)),
    ]


async def test_a_woken_session_is_recovered_before_the_rest_of_the_walk(
    startup_env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A session whose next input was freed goes ahead of the host worker's walk."""
    env = startup_env
    host_id = uuid4().hex
    _connect_host(env, host_id)
    startup = env.app.state.startup_inputs
    walk = ["walked-first", "walked-second", "woken"]
    monkeypatch.setattr(
        startup.conversations,
        "list_host_conversation_ids",
        lambda _host_id, *, after=None: walk if after is None else [],
    )
    recovered: list[str] = []
    release = asyncio.Event()

    async def recover(_app: Any, session_id: str, _connection: Any) -> bool:
        recovered.append(session_id)
        if session_id == "walked-first":
            await release.wait()
        return False

    monkeypatch.setattr(startup, "_recover_session", recover)
    startup.host_changed(env.app, host_id)
    [(_, worker, _)] = startup._workers.values()
    try:
        await poll_until_async(lambda: recovered == ["walked-first"], timeout_s=5)
        wake_startup_worker(host_id, "woken")
        release.set()
        await poll_until_async(lambda: len(recovered) >= 4, timeout_s=5)
        assert recovered[:4] == ["walked-first", "woken", "walked-second", "woken"]
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)


async def test_waking_a_host_worker_sets_its_event(startup_env: _Env) -> None:
    env = startup_env
    host_id = uuid4().hex
    _connect_host(env, host_id)
    startup = env.app.state.startup_inputs
    startup.host_changed(env.app, host_id)
    [(_, worker, wake)] = startup._workers.values()
    try:
        wake.clear()
        wake_startup_worker(host_id)
        assert wake.is_set()
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)


@pytest.mark.parametrize(
    "failed_stage",
    [
        "runner_start",
        "input_claim",
        "prompt_send",
        "dispatch_bookkeeping",
        "post_delivery",
        "post_delivery_cancelled",
    ],
)
async def test_saved_delivery_identifies_failed_boundary(
    startup_env, monkeypatch, scheduled_run_context, caplog, failed_stage
):
    caplog.set_level(logging.INFO)
    cancelled = failed_stage == "post_delivery_cancelled"
    reported_stage = failed_stage.removesuffix("_cancelled")
    env = startup_env
    with scheduled_run_scope(scheduled_run_context):
        session_id = await _create(env)
    entry = _bind(env, session_id)
    forwarded = []
    runner = _stub_runner(
        monkeypatch, forwarded, status=503 if failed_stage == "prompt_send" else 202
    )
    if failed_stage == "runner_start":
        monkeypatch.setattr(
            "omnigent.server.routes.sessions._get_runner_client",
            AsyncMock(side_effect=ConnectionError("runner unavailable")),
        )
    elif failed_stage == "input_claim":
        original = env.conv_store.transition_pending_input

        def fail_claim(*args, **kwargs):
            if kwargs.get("status") == "incomplete":
                raise RuntimeError("claim unavailable")
            return original(*args, **kwargs)

        monkeypatch.setattr(env.conv_store, "transition_pending_input", fail_claim)
    elif failed_stage == "dispatch_bookkeeping":
        from omnigent.server.routes._sessions import orchestration

        monkeypatch.setattr(
            orchestration,
            "_publish_input_consumed",
            Mock(side_effect=RuntimeError("bookkeeping failed after acceptance")),
        )
    elif reported_stage == "post_delivery":
        monkeypatch.setattr(
            env.conv_store,
            "set_labels",
            Mock(
                side_effect=(
                    asyncio.CancelledError("bookkeeping cancelled")
                    if cancelled
                    else RuntimeError("bookkeeping failed")
                )
            ),
        )
    try:
        startup = env.app.state.startup_inputs
        if cancelled:
            with pytest.raises(asyncio.CancelledError, match="bookkeeping cancelled"):
                await startup._deliver(env.app, session_id, entry)
            assert env.conv_store.list_pending_inputs(session_id) == []
            assert not await startup.retry(session_id)
            await startup._deliver(env.app, session_id, entry)
            assert len([event for event in forwarded if event.get("type") == "message"]) == 1
        else:
            await startup._deliver(env.app, session_id, entry)
    finally:
        await runner.aclose()
    failure_event = (
        "scheduled_run_prompt_dispatch_interrupted" if cancelled else "scheduled_run_stage_failed"
    )
    failures = [r for r in caplog.records if getattr(r, "event_name", None) == failure_event]
    if cancelled:
        assert not any(
            getattr(r, "event_name", None) == "scheduled_run_stage_failed" for r in caplog.records
        )
    assert len(failures) == 1
    assert failures[0].attributes["failure_stage"] == (
        "prompt_send" if failed_stage == "dispatch_bookkeeping" else reported_stage
    )
    if failed_stage == "dispatch_bookkeeping":
        assert len([event for event in forwarded if event.get("type") == "message"]) == 1
    assert failures[0].attributes["outcome"] == (
        "sent"
        if reported_stage == "post_delivery"
        else "uncertain"
        if failed_stage in {"prompt_send", "dispatch_bookkeeping"}
        else "not_sent"
    )
    assert len(
        [
            r
            for r in caplog.records
            if getattr(r, "event_name", None) == "scheduled_run_prompt_sent"
        ]
    ) == int(reported_stage == "post_delivery")


async def test_peer_messages_in_the_saved_queue_count_as_peer_not_as_the_owners(
    startup_env: _Env,
) -> None:
    """Peer messages saved for a busy session hit the peer cap; the owner can still send."""
    from omnigent.errors import QueueFullError
    from omnigent.server import session_queue_limits

    env = startup_env
    session_id = await _create(env)
    startup = env.app.state.startup_inputs
    sender = uuid4().hex
    for number in range(session_queue_limits.PEER_CAP):
        await startup.enqueue(
            session_id,
            SessionEventInput.model_validate(
                {
                    "type": "message",
                    "data": {
                        "role": "user",
                        "content": [{"type": "input_text", "text": f"From a worker {number}"}],
                    },
                }
            ),
            user_id=None,
            headers=Headers(),
            first=False,
            from_session=sender,
        )
    conv = env.conv_store.get_conversation(session_id)
    assert conv is not None
    with pytest.raises(QueueFullError) as refused:
        await session_queue_limits.check_room(env.app, conv, input_class="peer", user_id=None)
    assert refused.value.details == {
        "class": "peer",
        "limit": "per_target",
        "queued": session_queue_limits.PEER_CAP,
        "cap": session_queue_limits.PEER_CAP,
    }
    await session_queue_limits.check_room(env.app, conv, input_class="person", user_id=None)
    followup = await env.client.post(f"/v1/sessions/{session_id}/events", json=_INPUT)
    assert followup.status_code == 202, followup.text


async def test_a_typed_message_goes_out_before_peer_and_automatic_ones_queued_earlier(
    startup_env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A person's message goes first, then other sessions', then automatic ones in order."""
    env = startup_env
    session_id = await _create(env)
    startup = env.app.state.startup_inputs
    monkeypatch.setattr("omnigent.server.startup_inputs.wake_startup_worker", lambda *_: None)
    for text, automatic, from_session in (
        ("Digest", "ticket_update", None),
        ("From a worker", None, uuid4().hex),
        ("Typed", None, None),
        ("Later digest", "ticket_update", None),
    ):
        await startup.enqueue(
            session_id,
            SessionEventInput.model_validate(
                {
                    "type": "message",
                    "data": {"role": "user", "content": [{"type": "input_text", "text": text}]},
                }
            ),
            user_id=None,
            headers=Headers(),
            first=False,
            automatic=automatic,
            from_session=from_session,
        )
    conv = env.conv_store.get_conversation(session_id)
    assert conv is not None
    queued = [
        item
        for item in env.conv_store.list_pending_inputs(session_id)
        if item.data.content[-1]["text"] != _TEXT
    ]
    assert [item.data.content[-1]["text"] for item in queued] == [
        "Digest",
        "From a worker",
        "Typed",
        "Later digest",
    ]
    delivered: list[str] = []
    while queued:
        deliver, waiting = startup._next_input(conv, queued)
        assert deliver is not None and waiting is None
        delivered.append(deliver.data.content[-1]["text"])  # type: ignore[union-attr]
        queued = [item for item in queued if item is not deliver]
    assert delivered == ["Typed", "From a worker", "Digest", "Later digest"]


async def test_setup_updates_wait_out_a_prompt_then_go_out_as_one_system_update(
    startup_env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The owner's setup decisions never go stale, wait out an open prompt and combine."""
    env = startup_env
    monkeypatch.setattr("omnigent.server.startup_inputs.wake_startup_worker", lambda *_: None)
    monkeypatch.setattr(
        "omnigent.server.routes._sessions.orchestration.wake_startup_worker", lambda *_: None
    )
    session_id = await _create(env, name=CLAUDE_NATIVE_CODING_AGENT.agent_name)
    host_id = uuid4().hex
    env.conv_store.set_host_id(session_id, host_id, "/tmp/managed-workspace")
    env.conv_store.set_runner_id(session_id, uuid4().hex)
    connection = _connect_host(env, host_id)
    startup = env.app.state.startup_inputs
    sent: list[str] = []

    async def dispatch(context: StartupInputContext, session_id: str, event: SessionEventInput):
        assert await context.claim(env.conv_store, session_id)
        sent.append(event.data["content"][-1]["text"])
        # As the native route does: the echo is matched against what was sent.
        pending_id = pending_inputs.record(
            session_id, event.data["content"], stable_id=event.data["stable_id"]
        )
        return {"queued": True, "pending_id": pending_id}

    startup.dispatch = dispatch
    prompts = {"open": 0}
    monkeypatch.setattr(
        "omnigent.server.startup_inputs.pending_elicitations.count_for",
        lambda _session_id: prompts["open"],
    )

    async def enqueue(text: str, automatic: str | None = None) -> None:
        await startup.enqueue(
            session_id,
            SessionEventInput.model_validate(
                {
                    "type": "message",
                    "data": {"role": "user", "content": [{"type": "input_text", "text": text}]},
                }
            ),
            user_id=None,
            headers=Headers(),
            first=False,
            automatic=automatic,
        )

    async def recover() -> None:
        await startup._recover_session(env.app, session_id, connection)
        await asyncio.gather(*startup._deliveries.values())

    async def echo(text: str, **extra: Any) -> dict[str, Any]:
        response = await env.client.post(
            f"/v1/sessions/{session_id}/events",
            json={
                "type": "external_conversation_item",
                "data": {
                    "item_type": "message",
                    "item_data": {
                        "role": "user",
                        "content": [{"type": "input_text", "text": text}],
                        **extra,
                    },
                    "response_id": "resp_claude_echo",
                },
            },
        )
        assert response.status_code in (200, 201, 202), response.text
        items = (await env.client.get(f"/v1/sessions/{session_id}/items")).json()["data"]
        return next(
            item
            for item in reversed(items)
            if item.get("role") == "user" and item["content"][-1]["text"] == text
        )

    accepted = setup_update_text("Accepted QA.", "- QA: applied")
    rejected = setup_update_text("Rejected the mandate.", "Leave it out.")
    try:
        await recover()
        assert sent == [_TEXT]
        await echo(_TEXT)
        # A question card is open: the decisions wait on the server, a typed message doesn't.
        prompts["open"] = 1
        await enqueue(accepted, automatic=SETUP_UPDATE)
        await enqueue(rejected, automatic=SETUP_UPDATE)
        await enqueue("Typed by owner")
        await recover()
        assert sent[1:] == ["Typed by owner"]
        await echo("Typed by owner")
        await recover()
        assert sent[1:] == ["Typed by owner"]

        # Once it's answered, both go out as one update, however long they waited.
        prompts["open"] = 0
        monkeypatch.setenv(AUTOMATIC_TTL_ENV, "0")
        await recover()
        combined = combine_setup_updates([accepted, rejected])
        assert sent[2:] == [combined]
        assert combined.startswith("[System: Setup update]\nAccepted QA. Rejected the mandate.\n")
        [waiting] = env.conv_store.list_pending_inputs(session_id)
        assert waiting.status == "incomplete"
        # The delivered turn is marked as the server's, from the saved input it replaced.
        assert (await echo(combined))["automatic"] == "setup_update"
        assert env.conv_store.list_pending_inputs(session_id) == []

        # A decision keeps its place before the owner's later message.
        await enqueue(accepted, automatic=SETUP_UPDATE)
        await enqueue("Typed again")
        await recover()
        assert sent[3:] == [accepted]
        await echo(accepted)
        await recover()
        assert sent[4:] == ["Typed again"]
        # Nobody else can mark their own message as a system update.
        assert "automatic" not in await echo("Typed again", automatic="setup_update")
        assert "automatic" not in await echo("Typed in the terminal", automatic="setup_update")
    finally:
        pending_inputs.reset_for_tests()


async def test_a_lost_setup_update_tells_the_lead_to_re_read_the_setup(
    startup_env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A setup update sent but never echoed still counts, so the catch-up says how to re-read."""
    env = startup_env
    monkeypatch.setattr("omnigent.server.startup_inputs._RECEIPT_TIMEOUT_S", 0)
    monkeypatch.setattr("omnigent.server.startup_inputs.wake_startup_worker", lambda *_: None)
    session_id = await _create(env, name=CLAUDE_NATIVE_CODING_AGENT.agent_name)
    _bind(env, session_id)
    startup = env.app.state.startup_inputs
    await deliver_to_session(
        env.app,
        startup,
        session_id,
        setup_update_text("Accepted QA.", "- QA: applied"),
        user_id=None,
        stable_id=uuid4().hex,
        automatic=SETUP_UPDATE,
    )
    [update] = [
        item
        for item in env.conv_store.list_pending_inputs(session_id)
        if item.data.startup_options.automatic == SETUP_UPDATE
    ]

    async def dispatch(context: StartupInputContext, session_id: str, _: SessionEventInput):
        assert await context.claim(env.conv_store, session_id)
        return {"queued": True, "pending_id": "pending"}

    startup.dispatch = dispatch
    await startup._deliver(env.app, session_id, update)
    await asyncio.gather(*startup._receipt_watches.values())
    conv = env.conv_store.get_conversation(session_id)
    assert conv.labels[EXPIRED_AUTOMATIC_LABEL].endswith(":1")
    assert conv.labels[EXPIRED_KINDS_LABEL] == SETUP_UPDATE
    assert update.id not in {item.id for item in env.conv_store.list_pending_inputs(session_id)}
    note = catch_up_message(
        since=0, count=1, now=60, on_board=True, kinds=frozenset({SETUP_UPDATE})
    )
    assert "Some were setup updates" in note and "sys_project_setup_propose" in note
    assert "setup" not in catch_up_message(since=0, count=1, now=60, on_board=True)
