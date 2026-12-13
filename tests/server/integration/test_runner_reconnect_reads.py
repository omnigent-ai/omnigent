"""Reconnect refreshes stay batched without recovering rebound roots or losing healthy peers."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from uuid import uuid4

import httpx
import pytest
import sqlalchemy as sa
from fastapi import FastAPI

from omnigent.db.query_context import current_query_name
from omnigent.db.utils import generate_agent_id, get_or_create_engine
from omnigent.entities import Conversation, MessageData, NewConversationItem
from omnigent.host.frames import CAP_MCP_REGISTRY, CAP_TCP_EGRESS
from omnigent.runner import create_runner_app
from omnigent.runner.transports.ws_tunnel.frames import HelloFrame, encode_frame
from omnigent.runtime import get_artifact_store
from omnigent.server import session_live_state
from omnigent.server.bundles import bundle_location
from omnigent.server.feature_flags import Feature
from omnigent.server.routes import sessions
from omnigent.stores.conversation_store import PENDING_INPUT_RESPONSE_ID
from tests._helpers.polling import poll_until_async
from tests._helpers.statements import is_write_statement, recorded_statements
from tests.server.helpers import build_agent_bundle, wait_for_tunnel_registration
from tests.server.integration.test_runner_tunnel_route import _connect_route
from tests.server.test_runner_query_budget import budget_app as budget_app

pytestmark = [pytest.mark.asyncio, pytest.mark.parametrize("features", [""])]
_RUNNER = "runner-reconnect-reads"
_OTHER_RUNNER = "runner-reconnect-other"
_BULK_QUERY = "omnigent.conversation_store.get_conversations"
_ROOT_QUERY = "omnigent.conversation_store.select_conversation_by_id"


def _roots(app: FastAPI, *, eager: bool = False) -> list[Conversation]:
    store = app.state.runner_router._conversation_store
    agent_id = None
    if eager:
        agent_id = generate_agent_id()
        bundle = build_agent_bundle("reconnect-reads")
        location = bundle_location(agent_id, bundle)
        get_artifact_store().put(location, bundle)
        app.state.agent_store.create(agent_id, "Reconnect reads", location)
    roots = []
    for index in range(200):
        root = store.create_conversation(
            runner_id=_RUNNER, agent_id=agent_id if index == 0 else None
        )
        store.set_session_live_status(root.id, "running" if eager and index == 0 else "idle")
        roots.append(root)
    return roots


class _AnswerSessionInit(httpx.AsyncBaseTransport):
    """The runner process's session-init reply, naming whether it runs the session's turn."""

    def __init__(
        self,
        inner: httpx.AsyncBaseTransport,
        turn_running: bool | None,
        new_turn_first: bool = False,
    ) -> None:
        self._inner = inner
        self._turn_running = turn_running
        self._new_turn_first = new_turn_first

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.method != "POST" or request.url.path != "/v1/sessions":
            return await self._inner.handle_async_request(request)
        body = json.loads(request.content)
        if self._new_turn_first:
            # A message's turn starts before this reply is read: its running edge arrives
            # on the stale cached running, so the status itself doesn't change.
            sessions._publish_status(body["session_id"], "running")
        # An older runner sends only ``status``, which reads idle here either way.
        reply = {"id": body["session_id"], "agent_id": body["agent_id"], "status": "idle"}
        if self._turn_running is not None:
            reply["turn_running"] = self._turn_running
        return httpx.Response(201, json={**reply, "recovery_turn": False, "created_at": 0})


@asynccontextmanager
async def _reconnect(
    app: FastAPI,
    caplog: pytest.LogCaptureFixture,
    *,
    fake_init: bool = False,
    turn_running: bool | None = None,
    new_turn_first: bool = False,
) -> AsyncIterator[httpx.AsyncClient]:
    caplog.set_level(logging.INFO, logger="omnigent.server.app")
    caplog.set_level(logging.INFO, logger="omnigent.server.runner_session_init")
    caplog.set_level(logging.INFO, logger="omnigent.server.routes.runner_tunnel")
    server_client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://server"
    )
    runner_app = create_runner_app(server_client=server_client)
    transport: httpx.AsyncBaseTransport = httpx.ASGITransport(app=runner_app)
    if fake_init:
        transport = _AnswerSessionInit(transport, turn_running, new_turn_first)
    runner_client = httpx.AsyncClient(transport=transport, base_url="http://runner")
    app.state.runner_router._clients[_RUNNER] = runner_client
    communicator = None
    try:
        communicator = await _connect_route(app, f"/v1/runners/{_RUNNER}/tunnel")
        hello = HelloFrame(
            runner_version="0.1.0-test",
            frame_protocol_version=1,
            harnesses=["claude-sdk"],
            envs=["os_sandbox"],
            capabilities=[CAP_MCP_REGISTRY, CAP_TCP_EGRESS],
        )
        await communicator.send_input({"type": "websocket.receive", "text": encode_frame(hello)})
        await wait_for_tunnel_registration(communicator, app.state.tunnel_registry, _RUNNER)
        await poll_until_async(
            lambda: any(
                getattr(record, "event_name", None) == "runner_recovery"
                and record.attributes.get("outcome") == "completed"
                for record in caplog.records
            ),
            timeout_s=60,
        )
        await asyncio.wrap_future(session_live_state.submit("reconnect barrier", lambda: None))
        yield runner_client
    finally:
        await app.state.session_inputs.shutdown()
        relays = [handle.task for handle in sessions._runner_relay_tasks.values()]
        for task in relays:
            task.cancel()
        await asyncio.gather(*relays, return_exceptions=True)
        sessions._runner_relay_tasks.clear()
        if communicator is not None:
            await communicator.send_input({"type": "websocket.disconnect", "code": 1000})
            await communicator.wait(timeout=10)
        grace = [
            task
            for task in asyncio.all_tasks()
            if task.get_name().startswith(f"runner-disconnect-grace-{_RUNNER}")
        ]
        for task in grace:
            task.cancel()
        await asyncio.gather(*grace, return_exceptions=True)
        await runner_client.aclose()
        await server_client.aclose()


def _decisions(caplog: pytest.LogCaptureFixture) -> set[str]:
    return {
        record.session_id
        for record in caplog.records
        if getattr(record, "event_name", None) == "runner_session_init_decision"
        and record.attributes.get("init_trigger") == "runner_connect"
    }


def _bulk_start(statement: str) -> bool:
    return current_query_name() == _BULK_QUERY and "\nFROM conversations \n" in statement


def _contains_id(context: Any, session_id: str) -> bool:
    return any(
        session_id in value if isinstance(value, (list, tuple)) else value == session_id
        for parameters in context.compiled_parameters
        for value in parameters.values()
    )


async def test_idle_reconnect_final_refresh_statement_budget(
    budget_app: FastAPI, db_uri: str, caplog: pytest.LogCaptureFixture
) -> None:
    # A real 200-root reconnect catches accidental per-root reads that small journeys hide.
    roots = _roots(budget_app)
    assert not budget_app.state.feature_flags.enabled(Feature.FACTORY)
    assert not budget_app.state.feature_flags.enabled(Feature.SAVED_MESSAGE_DELIVERY)
    engine = get_or_create_engine(db_uri)
    with engine.connect() as connection:
        version = (
            connection.execute(sa.text("SELECT version()")).scalar_one()
            if engine.dialect.name == "postgresql"
            else ""
        )
    print(f"TEST ENGINE: {engine.dialect.name}/{engine.dialect.driver} {version}")
    with recorded_statements(db_uri) as statements:
        async with _reconnect(budget_app, caplog):
            assert {root.id for root in roots} <= set(sessions._runner_relay_tasks)
            assert _decisions(caplog) == {root.id for root in roots}
    reads = sum(statement.lstrip().upper().startswith("SELECT ") for statement in statements)
    writes = sum(is_write_statement(statement) for statement in statements)
    # Discovery uses three reads, then the two existing attachment pages use six.
    final_reads = reads - 9
    print(f"RECONNECT COUNTS: reads={reads} final_reads={final_reads} writes={writes}")
    # This row guards reads only; disconnect cleanup writes finish asynchronously.
    assert final_reads <= 6
    assert reads <= 15


@pytest.mark.parametrize("timing", ["before_attach", "before_recovery", "before_initialize"])
async def test_reconnect_refuses_rebound_root(
    budget_app: FastAPI, db_uri: str, caplog: pytest.LogCaptureFixture, timing: str
) -> None:
    # Race timings guard both snapshot freshness and the eager root's last-moment read.
    roots = _roots(budget_app, eager=timing == "before_initialize")
    target = roots[0]
    store = budget_app.state.runner_router._conversation_store
    engine = get_or_create_engine(db_uri)
    batches = 0
    rebound = False

    def rebind() -> None:
        nonlocal rebound
        rebound = True
        store.replace_runner_id(target.id, _OTHER_RUNNER)

    def before_read(connection: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        nonlocal batches
        if _bulk_start(statement):
            batches += 1
            if not rebound and (
                (timing == "before_attach" and batches == 1)
                or (timing == "before_recovery" and batches == 3)
            ):
                rebind()
        if (
            timing == "before_initialize"
            and batches >= 3
            and current_query_name() == _BULK_QUERY
            and "\nFROM omnigent_conversation_metadata \n" in statement
            and _contains_id(_args[1], target.id)
        ):
            connection.info["rebind_after_refresh"] = True

    def checked_in(_connection: Any, record: Any) -> None:
        if record.info.pop("rebind_after_refresh", False) and not rebound:
            rebind()

    sa.event.listen(engine, "before_cursor_execute", before_read)
    sa.event.listen(engine, "checkin", checked_in)
    try:
        async with _reconnect(budget_app, caplog) as runner_client:
            assert rebound
            assert store.get_conversation(target.id).runner_id == _OTHER_RUNNER
            assert _decisions(caplog) == {root.id for root in roots[1:]}
            assert not budget_app.state.runner_session_initializer.is_initialized(
                target, runner_client
            )
            attached = set(sessions._runner_relay_tasks)
            assert {root.id for root in roots[1:]} <= attached
            if timing == "before_attach":
                assert target.id not in attached
    finally:
        sa.event.remove(engine, "before_cursor_execute", before_read)
        sa.event.remove(engine, "checkin", checked_in)


@pytest.mark.parametrize("failure", ["batch", "root"])
async def test_reconnect_read_failures_are_isolated(
    budget_app: FastAPI, db_uri: str, caplog: pytest.LogCaptureFixture, failure: str
) -> None:
    # Driver faults prove a failed refresh cannot strand a batch or unrelated roots.
    roots = _roots(budget_app, eager=failure == "root")
    engine = get_or_create_engine(db_uri)
    batches = 0
    failed = False

    def fail_once(_connection: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        nonlocal batches, failed
        if _bulk_start(statement):
            batches += 1
        should_fail = (
            _bulk_start(statement) and batches == 3
            if failure == "batch"
            else current_query_name() == _ROOT_QUERY
            and _contains_id(_args[1], roots[0].id)
            and statement.lstrip().upper().startswith("SELECT ")
        )
        if should_fail and not failed:
            failed = True
            raise sa.exc.OperationalError(statement, None, RuntimeError("injected read failure"))

    sa.event.listen(engine, "before_cursor_execute", fail_once)
    try:
        async with _reconnect(budget_app, caplog):
            assert failed
            expected = {root.id for root in (roots if failure == "batch" else roots[1:])}
            assert _decisions(caplog) == expected
            assert {root.id for root in roots} <= set(sessions._runner_relay_tasks)
            assert batches == 4
            if failure == "batch":
                assert "reading roots separately" in caplog.text
            else:
                assert "Failed to re-assign session" in caplog.text
    finally:
        sa.event.remove(engine, "before_cursor_execute", fail_once)


def _running_root(app: FastAPI) -> Conversation:
    """One root with an agent, saved mid-turn on the runner, with a submitted input."""
    store = app.state.runner_router._conversation_store
    agent_id = generate_agent_id()
    bundle = build_agent_bundle("reconnect-reads")
    location = bundle_location(agent_id, bundle)
    get_artifact_store().put(location, bundle)
    app.state.agent_store.create(agent_id, "Reconnect reads", location)
    root = store.create_conversation(runner_id=_RUNNER, agent_id=agent_id)
    store.set_session_live_status(root.id, "running")
    store.append(
        root.id,
        [
            NewConversationItem(
                type="message",
                response_id=PENDING_INPUT_RESPONSE_ID,
                status="incomplete",
                stable_id=uuid4().hex,
                data=MessageData(
                    role="user", content=[{"type": "input_text", "text": "lost with the runner"}]
                ),
            )
        ],
    )
    return root


@pytest.mark.parametrize(
    "turn_running", [False, True, None], ids=["no_turn", "runs_turn", "older_runner"]
)
async def test_fresh_runner_under_the_same_id_settles_only_a_turn_it_does_not_run(
    budget_app: FastAPI, caplog: pytest.LogCaptureFixture, turn_running: bool | None
) -> None:
    # The runner died mid-turn and one registers under its id: it runs the turn, or it doesn't.
    root = _running_root(budget_app)
    store = budget_app.state.runner_router._conversation_store
    [submitted] = store.list_pending_inputs(root.id)
    async with _reconnect(
        budget_app, caplog, fake_init=True, turn_running=turn_running
    ) as runner_client:
        assert budget_app.state.runner_session_initializer.is_initialized(root, runner_client)
        if turn_running is False:
            await poll_until_async(
                lambda: store.get_conversation(root.id).live_status == "idle", timeout_s=10
            )
        else:
            # A runner running the turn, or one too old to say, leaves it as it was.
            assert store.get_conversation(root.id).live_status == "running"
    # The submitted input is neither lost nor sent again.
    assert [(item.id, item.status) for item in store.list_pending_inputs(root.id)] == [
        (submitted.id, "incomplete")
    ]


async def test_a_turn_started_after_the_reconnect_is_not_failed(
    budget_app: FastAPI, caplog: pytest.LogCaptureFixture
) -> None:
    # The cache still says running from the dead turn; a new turn starts before init replies.
    root = _running_root(budget_app)
    store = budget_app.state.runner_router._conversation_store
    sessions._session_status_cache[root.id] = "running"
    async with _reconnect(
        budget_app, caplog, fake_init=True, turn_running=False, new_turn_first=True
    ) as runner_client:
        assert budget_app.state.runner_session_initializer.is_initialized(root, runner_client)
        assert sessions._session_status_cache.get(root.id) == "running"
    assert store.get_conversation(root.id).live_status == "running"
