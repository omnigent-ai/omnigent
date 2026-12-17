"""Measure saved-message recovery and preserve delivery outcomes with the gate off and on."""

from __future__ import annotations

import asyncio
import contextlib
import faulthandler
import json
import logging
import os
import threading
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from _pytest.faulthandler import fault_handler_stderr_fd_key
from asgiref.testing import ApplicationCommunicator
from fastapi import FastAPI
from starlette.datastructures import Headers

from omnigent.entities import Conversation, ScheduledTask
from omnigent.entities.scheduled_task import ScheduledRunLogContext
from omnigent.runner import create_runner_app
from omnigent.runner._entry import _AgentSpecCache, _resolve_agent_spec_from_server
from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN
from omnigent.runtime import get_agent_cache, get_artifact_store, get_file_store, pending_inputs
from omnigent.runtime.harnesses.process_manager import HarnessProcessManager
from omnigent.server import session_live_state
from omnigent.server.app import create_app
from omnigent.server.bundles import bundle_location
from omnigent.server.feature_flags import Feature, FeatureFlags
from omnigent.server.routes import sessions
from omnigent.server.scheduled.fire import FireDeps, _send_prompt
from omnigent.server.scheduled.telemetry import scheduled_run_scope
from omnigent.server.schemas import SessionEventInput
from omnigent.server.startup_inputs import STARTUP_LABEL, deliver_turn_result
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests._helpers.polling import poll_until_async
from tests._helpers.session import bundle_files
from tests._helpers.statements import recorded_statements
from tests.budgets import budget
from tests.e2e.conftest import configure_mock_llm
from tests.e2e.conftest import mock_llm_server_url as mock_llm_server_url
from tests.server.integration.test_runner_tunnel_route import _connect_route
from tests.server.integration.test_sessions_tunnel_three_layer import (
    _forward_requests_to_runner,
    _send_hello_and_wait,
)
from tests.server.test_runner_query_budget import _counts
from tests.server.test_runner_query_budget import budget_app as budget_app

# Each cell owns its window: delivery cells wait for the saved input, and disabled
# cells only need long enough to show that nothing was submitted.
_DELIVERY_WINDOW_SECONDS = 40.0
_DISABLED_WINDOW_SECONDS = 6.0
_EARLIER_TEXT = "Earlier submission awaiting its receipt"
_CASES = (
    "server_restart",
    "tunnel_drop",
    "first_before_connect",
    "scheduled_first",
    "lost_receipt",
    "retry_waiting_only",
    "other_replica",
    "stopped",
)


class _ServerTransport(httpx.AsyncBaseTransport):
    """Keep the runner alive while replacing the real server application on restart."""

    def __init__(self, app: FastAPI):
        self.app = app

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        return await httpx.ASGITransport(app=self.app).handle_async_request(request)


@dataclass
class _Recovery:
    app: FastAPI
    runner: FastAPI
    make_runner: Callable[[], FastAPI]
    client: httpx.AsyncClient
    transport: _ServerTransport
    store: SqlAlchemyConversationStore
    agent_id: str
    model: str
    mock: httpx.AsyncClient
    runner_id: str
    projects: SqlAlchemyProjectStore
    communicator: ApplicationCommunicator | None = None
    pump: asyncio.Task | None = None
    apps: list[FastAPI] = field(default_factory=list)
    session_ids: list[str] = field(default_factory=list)

    def session(self) -> Conversation:
        conv = self.store.create_conversation(
            title="Recovery grid", agent_id=self.agent_id, runner_id=self.runner_id
        )
        self.store.set_session_live_status(conv.id, "idle")
        self.session_ids.append(conv.id)
        return conv

    async def save(self, conv: Conversation, text: str, *, first: bool = False) -> str:
        item = await self.app.state.session_inputs.enqueue(
            conv.id,
            SessionEventInput(
                type="message",
                data={
                    "role": "user",
                    "content": [{"type": "input_text", "text": text}],
                },
            ),
            user_id=None,
            headers=Headers({"x-omnigent-background-session-titles": "off"}),
            first=first,
        )
        return item.id

    async def connect(self) -> None:
        self.communicator = await _connect_route(self.app, f"/v1/runners/{self.runner_id}/tunnel")
        await _send_hello_and_wait(
            self.communicator,
            self.app,
            self.runner_id,
            harnesses=["openai-agents"],
        )
        self.pump = asyncio.create_task(
            _forward_requests_to_runner(self.communicator, self.runner),
            name="recovery-grid-pump",
        )

    async def disconnect(self) -> None:
        if self.communicator is not None:
            await self.communicator.send_input({"type": "websocket.disconnect", "code": 1000})
            await self.communicator.wait(timeout=5)
            self.communicator = None
        if self.pump is not None:
            self.pump.cancel()
            await asyncio.gather(self.pump, return_exceptions=True)
            self.pump = None
        grace = [
            task
            for task in asyncio.all_tasks()
            if task.get_name().startswith(f"runner-disconnect-grace-{self.runner_id}")
        ]
        for task in grace:
            task.cancel()
        await asyncio.gather(*grace, return_exceptions=True)

    async def restart(self) -> None:
        await self.disconnect()
        await self.app.state.session_inputs.shutdown()
        for session_id in self.session_ids:
            for pending_id in pending_inputs.pending_ids(session_id):
                pending_inputs.resolve(session_id, pending_id)
        # Rebuild server-owned recovery state over the same durable stores.
        self.app = create_app(
            agent_store=self.app.state.agent_store,
            conversation_store=self.store,
            file_store=get_file_store(),
            artifact_store=get_artifact_store(),
            agent_cache=get_agent_cache(),
            project_store=self.projects,
            feature_flags=self.app.state.feature_flags,
        )
        self.apps.append(self.app)
        self.transport.app = self.app

    async def requests(self) -> list[dict]:
        response = await self.mock.get("/mock/requests", params={"key": self.model})
        response.raise_for_status()
        value = response.json()
        return value.get("requests", []) if isinstance(value, dict) else value


@asynccontextmanager
async def _recovery_stack(
    budget_app: FastAPI,
    db_uri: str,
    tmp_path: Path,
    mock_llm_server_url: str,
    monkeypatch: pytest.MonkeyPatch,
    *,
    receipt_timeout_s: float | None = None,
) -> AsyncIterator[_Recovery]:
    monkeypatch.setenv("OMNIGENT_RUNNER_HOST_OWNS_GLOBAL_CLEANUP", "1")
    if receipt_timeout_s is not None:
        # Exercise real expiry without waiting its production ten-minute timeout.
        monkeypatch.setattr("omnigent.server.startup_inputs._RECEIPT_TIMEOUT_S", receipt_timeout_s)
    model = f"saved-recovery-{uuid4().hex}"
    await asyncio.to_thread(
        configure_mock_llm,
        mock_llm_server_url,
        [{"text": "SAVED_RECOVERY_ACK", "stream": True} for _ in range(8)],
        key=model,
    )
    artifact_store = get_artifact_store()
    agent_id = uuid4().hex
    bundle = bundle_files(
        {
            "agent.yaml": json.dumps(
                {
                    "name": "saved-recovery",
                    "prompt": "Return the configured response.",
                    "executor": {
                        "harness": "openai-agents",
                        "model": model,
                        "auth": {
                            "type": "api_key",
                            "api_key": "mock-key",
                            "base_url": f"{mock_llm_server_url}/v1",
                        },
                    },
                }
            ).encode()
        }
    )
    location = bundle_location(agent_id, bundle)
    artifact_store.put(location, bundle)
    budget_app.state.agent_store.create(agent_id, "Saved recovery", location)
    transport = _ServerTransport(budget_app)
    async with (
        httpx.AsyncClient(
            transport=transport,
            base_url="http://server",
            headers={
                "Origin": OMNIGENT_INTERNAL_WS_ORIGIN,
            },
        ) as server_client,
        # Control polling must not race the mock server closing an idle socket.
        httpx.AsyncClient(
            base_url=mock_llm_server_url,
            timeout=budget(5),
            limits=httpx.Limits(max_keepalive_connections=0),
        ) as mock,
    ):
        manager = HarnessProcessManager()
        await manager.start()
        cache = _AgentSpecCache(tmp_path / "specs")
        cache.root.mkdir()
        (tmp_path / "workspace").mkdir()
        make_runner = partial(
            create_runner_app,
            server_client=server_client,
            process_manager=manager,
            spec_resolver=partial(_resolve_agent_spec_from_server, server_client, cache),
            runner_workspace=tmp_path / "workspace",
        )
        runner = make_runner()
        env = _Recovery(
            budget_app,
            runner,
            make_runner,
            server_client,
            transport,
            SqlAlchemyConversationStore(db_uri),
            agent_id,
            model,
            mock,
            f"recovery-{uuid4().hex}",
            SqlAlchemyProjectStore(db_uri),
            apps=[budget_app],
        )
        try:
            yield env
        finally:
            for app in env.apps:
                if app.state.session_inputs is not None:
                    await app.state.session_inputs.shutdown()
            relays = [handle.task for handle in sessions._runner_relay_tasks.values()]
            for task in relays:
                task.cancel()
            await asyncio.gather(*relays, return_exceptions=True)
            sessions._runner_relay_tasks.clear()
            await env.disconnect()
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=runner),
                base_url="http://runner",
            ) as runner_client:
                for session_id in env.session_ids:
                    await runner_client.delete(f"/v1/sessions/{session_id}")
            await manager.shutdown()
            cache.close()
            for app in env.apps:
                await app.state.runner_router.aclose()
            for session_id in env.session_ids:
                sessions._session_status_cache.pop(session_id, None)
                for pending_id in pending_inputs.pending_ids(session_id):
                    pending_inputs.resolve(session_id, pending_id)


@pytest_asyncio.fixture
async def recovery(
    pytestconfig: pytest.Config,
    case: str,
    features: str,
    budget_app: FastAPI,
    db_uri: str,
    tmp_path: Path,
    mock_llm_server_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[_Recovery]:
    async with _recovery_stack(
        budget_app,
        db_uri,
        tmp_path,
        mock_llm_server_url,
        monkeypatch,
        receipt_timeout_s=0.5,
    ) as env:
        # Temporary hang diagnostic. Remove with the recovery fix.
        delay = 120
        stderr = pytestconfig.stash.get(fault_handler_stderr_fd_key, 2)
        label = f"Recovery grid hang dump: case={case} flag={'on' if features else 'off'}"

        def dump_tasks() -> None:
            with open(stderr, "w", closefd=False) as stream:
                print(f"\n{label} asyncio tasks", file=stream)
                for task in asyncio.all_tasks():
                    task.print_stack(file=stream)

        # Label the native dump independently of the potentially blocked event loop.
        header = threading.Timer(delay - 1, os.write, args=(stderr, f"\n{label}\n".encode()))
        header.start()
        tasks = asyncio.get_running_loop().call_later(delay + 1, dump_tasks)
        try:
            faulthandler.dump_traceback_later(delay, file=stderr, exit=False)
            yield env
        finally:
            faulthandler.cancel_dump_traceback_later()
            header.cancel()
            tasks.cancel()


@pytest.mark.asyncio
@pytest.mark.parametrize("features", ["saved_message_delivery", ""], ids=["on", "off"])
async def test_patch_bind_wakes_saved_input(
    budget_app: FastAPI,
    db_uri: str,
    tmp_path: Path,
    mock_llm_server_url: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    features: str,
) -> None:
    # Real PATCH, tunnel and harness delivery guard the gap after connect recovery ends.
    caplog.set_level(logging.INFO, logger="omnigent.server.routes.runner_tunnel")
    async with _recovery_stack(
        budget_app, db_uri, tmp_path, mock_llm_server_url, monkeypatch
    ) as env:
        conv = env.store.create_conversation(title="Late bind", agent_id=env.agent_id)
        env.session_ids.append(conv.id)
        env.store.set_session_live_status(conv.id, "idle")
        text = f"late-bind-target-{uuid4().hex}"
        saved_id = await env.save(conv, text)
        await env.connect()
        await poll_until_async(
            lambda: any(
                getattr(row, "event_name", None) == "runner_recovery"
                and row.attributes.get("outcome") == "completed"
                and row.attributes.get("runner_id") == env.runner_id
                for row in caplog.records
            ),
            timeout_s=10,
        )
        await poll_until_async(
            lambda: not env.app.state.session_inputs._runner_workers, timeout_s=10
        )
        await asyncio.wrap_future(session_live_state.submit("late bind barrier", lambda: None))
        assert await env.requests() == []
        from tests.server.test_runner_query_budget import (
            _RECOVERY_PASS_QUERY_NAMES,
            _recovery_queries,
        )

        with (
            recorded_statements(engines=[env.store._engine, env.store._conv_engine]) as sql,
            _recovery_queries(env.store, _RECOVERY_PASS_QUERY_NAMES) as recovery_queries,
        ):
            response = await env.client.patch(
                f"/v1/sessions/{conv.id}", json={"runner_id": env.runner_id}
            )
            assert response.status_code == 200, response.text
        if not features:
            # With the gate off, the bind must not start the connect recovery pass's reads.
            assert recovery_queries == []
            result = {"case": "patch_bind_off", "statements": _counts(sql), "sql": sql}
            if output := os.environ.get("SAVED_RECOVERY_MEASUREMENTS"):
                with Path(output).open("a") as stream:
                    stream.write(json.dumps(result) + "\n")
            deadline = time.monotonic() + 1
            while time.monotonic() < deadline:
                assert await env.requests() == []
                await asyncio.sleep(0.05)
            # Outcome, not SQL: the bind route itself reads conversation_items.
            assert not env.app.state.session_inputs._drains
            assert [item.id for item in env.store.list_pending_inputs(conv.id)] == [saved_id]
            return
        async with asyncio.timeout(10):
            while not any(text in json.dumps(row) for row in await env.requests()):
                await asyncio.sleep(0.05)
            await poll_until_async(
                lambda: (
                    not env.store.list_pending_inputs(conv.id)
                    and not env.app.state.session_inputs._drains
                ),
                timeout_s=10,
            )
        assert sum(text in json.dumps(row) for row in await env.requests()) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case,features",
    [
        pytest.param(case, flags, id=f"{case}-{name}")
        for case in _CASES
        for flags, name in [("saved_message_delivery", "on"), ("", "off")]
    ],
)
async def test_saved_message_recovery(
    recovery: _Recovery,
    case: str,
    features: str,
    db_uri: str,
    record_property,
) -> None:
    # Real delivery, receipts and reconnects expose stranded work that empty-queue budgets miss.
    env = recovery
    enabled = bool(features)
    conv = env.session()
    text = f"saved-target-{uuid4().hex}"
    if case in {"tunnel_drop", "retry_waiting_only", "scheduled_first", "other_replica"}:
        await env.connect()
        await asyncio.sleep(0)
    if case == "retry_waiting_only":
        # Save only after the connection pass ends, so Retry is the wake under test.
        await poll_until_async(
            lambda: not env.app.state.session_inputs._runner_workers, timeout_s=10
        )
    if case == "tunnel_drop":
        await env.disconnect()
    if case == "lost_receipt":
        receipt_id = await env.save(conv, _EARLIER_TEXT)
        assert env.store.transition_pending_input(
            conv.id,
            receipt_id,
            expected="in_progress",
            status="incomplete",
        )
        env.app.state.session_inputs._watch_receipt(conv.id, receipt_id)
    if case == "stopped":
        receipt_id = await env.save(conv, text)
        assert env.store.transition_pending_input(
            conv.id,
            receipt_id,
            expected="in_progress",
            status="incomplete",
        )
        env.store.set_labels(conv.id, {STARTUP_LABEL: "cancelled"})
    elif case not in {"scheduled_first", "other_replica"}:
        await env.save(conv, text, first=case == "first_before_connect")
    if case in {"server_restart", "lost_receipt"}:
        await env.restart()
    if case == "other_replica":
        await poll_until_async(
            lambda: session_live_state.last_liveness_stamp(env.runner_id) is not None,
            timeout_s=5,
        )
        await asyncio.wrap_future(session_live_state.submit("recovery grid barrier", lambda: None))
        await poll_until_async(
            lambda: not env.app.state.session_inputs._runner_workers, timeout_s=10
        )
    assert env.app.state.feature_flags.enabled(Feature.SAVED_MESSAGE_DELIVERY) == enabled
    with recorded_statements(engines=[env.store._engine, env.store._conv_engine]) as statements:
        started = time.monotonic()
        if case == "scheduled_first":
            task = ScheduledTask(
                id=uuid4().hex,
                name="Saved run",
                prompt=text,
                rrule="FREQ=DAILY",
                user_id=None,
                agent_id=env.agent_id,
                timezone="UTC",
                created_at=int(time.time()),
            )
            deps = FireDeps(
                scheduled_task_store=None,
                agent_store=env.app.state.agent_store,
                conversation_store=env.store,
                permission_store=None,
                host_store=None,
                host_registry=env.app.state.host_registry,
                agent_cache=get_agent_cache(),
                runner_router=env.app.state.runner_router,
                file_store=get_file_store(),
                artifact_store=get_artifact_store(),
            )
            routed = env.app.state.runner_router.client_for_session_resources(conv.id)
            context = ScheduledRunLogContext(
                task_id=task.id,
                run_id=uuid4().hex,
                task_workspace_id=0,
                scheduled_at=int(time.time()),
                target="connected_host",
                session_mode="new",
            )
            with scheduled_run_scope(context, session_id=conv.id):
                await _send_prompt(deps, conv, routed.client, task)
        elif case == "other_replica":
            # A second real app shares stores but has no tunnel; the first app owns it.
            other = create_app(
                agent_store=env.app.state.agent_store,
                conversation_store=env.store,
                file_store=get_file_store(),
                artifact_store=get_artifact_store(),
                agent_cache=get_agent_cache(),
                project_store=env.projects,
            )
            env.apps.append(other)
            other.state.host_sharded = True
            other.state.feature_flags = FeatureFlags(frozenset({Feature.FACTORY}))
            assert (
                await deliver_turn_result(
                    other,
                    other.state.session_inputs,
                    conv,
                    text,
                    user_id=None,
                    stable_id=uuid4().hex,
                )
                == "saved"
            )
        elif case == "retry_waiting_only":
            # Only Retry can start the queued input here; nothing was submitted before it.
            assert await env.requests() == []
            assert env.store.list_pending_inputs(conv.id)
            response = await env.client.post(
                f"/v1/sessions/{conv.id}/events",
                json={"type": "retry_session"},
            )
            assert response.status_code == 202, response.text
        else:
            await env.connect()
        limit = _DELIVERY_WINDOW_SECONDS
        if not enabled or case in {"stopped", "other_replica"}:
            limit = _DISABLED_WINDOW_SECONDS
        delivered = False
        elapsed = None
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(max(0, limit - (time.monotonic() - started))):
                # Bound the window even if an observer request consumes cancellation.
                while time.monotonic() < started + limit:
                    if any(text in json.dumps(row) for row in await env.requests()):
                        delivered = True
                        elapsed = time.monotonic() - started
                        break
                    await asyncio.sleep(0.05)
        observed = time.monotonic() - started
        counts = _counts(statements)
    result = {
        "case": case,
        "flag": "on" if enabled else "off",
        "delivered": delivered,
        "seconds": round(elapsed, 3) if elapsed is not None else None,
        "observed_seconds": round(observed, 3),
        "statements": counts,
    }
    print("SAVED_RECOVERY " + json.dumps(result), flush=True)
    record_property("saved_recovery", json.dumps(result))
    if output := os.environ.get("SAVED_RECOVERY_MEASUREMENTS"):
        with Path(output).open("a") as stream:
            stream.write(json.dumps(result) + "\n")
    expected = case == "scheduled_first" or (enabled and case not in {"stopped", "other_replica"})
    assert delivered == expected, result
    submitted = [json.dumps(row) for row in await env.requests()]
    assert sum(text in row for row in submitted) == (1 if expected else 0), result
    assert not any(_EARLIER_TEXT in row for row in submitted), result
    if case in {"lost_receipt", "tunnel_drop"}:
        if delivered:
            # An unconfirmed submission stays failed for an explicit retry; nothing else is queued.
            settled = ["failed"] if case == "lost_receipt" else []
            await poll_until_async(
                lambda: (
                    [item.status for item in env.store.list_pending_inputs(conv.id)] == settled
                ),
                timeout_s=10,
            )
        else:
            # Disabled delivery keeps the saved input queued for a later explicit wake.
            assert env.store.list_pending_inputs(conv.id), result
    if case == "other_replica" and enabled:
        # A remote save after the single pass waits for a reconnect or another delivery event.
        await env.disconnect()
        with recorded_statements(engines=[env.store._engine, env.store._conv_engine]) as sql:
            started = time.monotonic()
            await env.connect()

            async def reached_llm() -> bool:
                return any(text in json.dumps(row) for row in await env.requests())

            async with asyncio.timeout(40):
                while not await reached_llm():
                    await asyncio.sleep(0.05)
            reconnect = {
                "case": "other_replica_reconnect",
                "flag": "on",
                "delivered": True,
                "seconds": round(time.monotonic() - started, 3),
                "statements": _counts(sql),
            }
        print("SAVED_RECOVERY " + json.dumps(reconnect), flush=True)
        record_property("saved_recovery_reconnect", json.dumps(reconnect))
        if output := os.environ.get("SAVED_RECOVERY_MEASUREMENTS"):
            with Path(output).open("a") as stream:
                stream.write(json.dumps(reconnect) + "\n")


@pytest.mark.asyncio
@pytest.mark.parametrize("features", ["saved_message_delivery", ""], ids=["on", "off"])
async def test_retry_empty_saved_queue_keeps_history_and_starts_no_drain(
    budget_app: FastAPI,
    db_uri: str,
    tmp_path: Path,
    mock_llm_server_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A real connected runner must not turn an empty Retry into a queued input.
    async with _recovery_stack(
        budget_app, db_uri, tmp_path, mock_llm_server_url, monkeypatch
    ) as env:
        conv = env.session()
        await env.connect()
        before = await env.client.get(f"/v1/sessions/{conv.id}")
        assert before.status_code == 200, before.text
        assert env.store.list_pending_inputs(conv.id) == []
        response = await env.client.post(
            f"/v1/sessions/{conv.id}/events", json={"type": "retry_session", "data": {}}
        )
        assert response.status_code == 202, response.text
        assert response.json() == {
            "queued": False,
            "recovered": False,
            "recovery": "already_connected",
        }
        after = await env.client.get(f"/v1/sessions/{conv.id}")
        assert after.status_code == 200, after.text
        assert after.json()["items"] == before.json()["items"]
        assert not env.app.state.session_inputs._drains
        assert env.store.list_pending_inputs(conv.id) == []
        assert await env.requests() == []
