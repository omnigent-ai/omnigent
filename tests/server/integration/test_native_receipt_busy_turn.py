"""Native receipt recovery through StartupInputs and the real runner SSE intake."""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from collections.abc import AsyncIterator
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from starlette.datastructures import Headers

from omnigent.harness_plugins import CLAUDE_NATIVE_CODING_AGENT
from omnigent.runner.transports.ws_tunnel.frames import HelloFrame
from omnigent.runtime import pending_inputs
from omnigent.server import startup_inputs
from omnigent.server.feature_flags import resolve_feature_flags
from omnigent.server.routes._sessions.orchestration import _relay_runner_stream_once
from omnigent.server.startup_inputs import (
    SENT_AT_LABEL,
    ManagedStartupInputs,
    restore_pending_inputs,
)
from tests._helpers.polling import poll_until_async
from tests.server.helpers import install_recording_runner
from tests.server.integration.test_managed_launch_failure_teardown import (
    _Env,
)
from tests.server.integration.test_managed_launch_failure_teardown import (
    teardown_env as teardown_env,
)
from tests.server.integration.test_managed_startup_inputs import (
    _create,
    _forwarder_echo,
    _message_event,
    _tunnel_runner,
)
from tests.server.integration.test_managed_startup_inputs import (
    startup_env as startup_env,
)

pytestmark = pytest.mark.asyncio
_RECEIPT_WINDOW = 2.0
_HOLD_WINDOW = 0.1


@pytest_asyncio.fixture
async def submitted(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[list[str]]:
    messages: list[str] = []

    async def accept(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/events"):
            event = json.loads(request.content)
            if event.get("type") == "message":
                messages.append(event["content"][-1]["text"])
        return httpx.Response(202, json={"queued": True})

    runner = install_recording_runner(monkeypatch, accept)
    try:
        yield messages
    finally:
        await runner.client.aclose()


async def _runner_report(env: _Env, session_id: str, event: dict) -> None:
    """Feed one runner report through the production SSE parser and lifecycle intake."""
    frames = f"data: {json.dumps(event)}\n\ndata: [DONE]\n\n".encode()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, content=frames)),
        base_url="http://runner",
    ) as runner:
        await _relay_runner_stream_once(session_id, runner, env.conv_store)


def _configure(env: _Env, monkeypatch: pytest.MonkeyPatch, *, saved_delivery: bool) -> None:
    env.client.headers["x-omnigent-background-session-titles"] = "off"
    env.app.state.feature_flags = resolve_feature_flags(
        {"OMNIGENT_FEATURES": "saved_message_delivery" if saved_delivery else ""}
    )
    monkeypatch.setattr("omnigent.server.startup_inputs._RECEIPT_TIMEOUT_S", _RECEIPT_WINDOW)
    monkeypatch.setattr("omnigent.server.startup_inputs._RECEIPT_HOLD_S", _HOLD_WINDOW)


async def _restart_server_inputs(env: _Env, session_id: str) -> ManagedStartupInputs:
    """Rebuild the server-owned receipt state over the same durable store."""
    original = env.app.state.startup_inputs
    await original.shutdown()
    pending_inputs.reset_for_tests()
    restarted = ManagedStartupInputs(env.conv_store, env.app.state.host_registry)
    restarted.dispatch = original.dispatch
    env.app.state.startup_inputs = env.app.state.session_inputs = restarted
    await restore_pending_inputs(env.conv_store, session_id)
    return restarted


@pytest.mark.parametrize("server_restart", [False, True], ids=["runner_only", "server_too"])
async def test_runner_restart_releases_followers_without_replaying_uncertain_input(
    startup_env: _Env,
    monkeypatch: pytest.MonkeyPatch,
    server_restart: bool,
    submitted: list[str],
) -> None:
    env = startup_env
    _configure(env, monkeypatch, saved_delivery=True)
    session_id = await _create(env, name=CLAUDE_NATIVE_CODING_AGENT.agent_name)
    _tunnel_runner(env, session_id)
    startup = env.app.state.startup_inputs
    [head] = env.conv_store.list_pending_inputs(session_id)
    follower = await startup.enqueue(
        session_id, _message_event("Saved follower"), user_id=None, headers=Headers(), first=False
    )
    sent_at = time.monotonic()
    await startup._deliver(env.app, session_id, head)
    pending_id = pending_inputs.pending_id_for_stable_id(session_id, head.id)
    assert pending_id is not None
    identity = pending_inputs.delivery_attributes_for(session_id, pending_id)
    await _runner_report(
        env, session_id, {"type": "response.heartbeat", "input_held": True, **identity}
    )
    assert pending_inputs.seconds_since_delivery_held(session_id, pending_id) is not None

    runner_id = env.conv_store.get_conversation(session_id).runner_id
    registry = env.app.state.tunnel_registry
    previous_connection = registry.get(runner_id)
    registry.deregister(runner_id, previous_connection)
    startup.runner_changed(env.app, runner_id)
    if server_restart:
        startup = await _restart_server_inputs(env, session_id)
    # A new process has no copy of the held input and emits no more hold reports for it.
    new_connection = registry.register(
        runner_id, AsyncMock(), HelloFrame(runner_version="0.0.0", frame_protocol_version=1)
    )
    assert new_connection is not previous_connection
    startup.runner_changed(env.app, runner_id)
    await startup.deliver_pending(env.app, session_id)
    try:
        await poll_until_async(lambda: len(submitted) == 2, timeout_s=3 * _RECEIPT_WINDOW)
        assert time.monotonic() - sent_at < _RECEIPT_WINDOW, (
            "A runner restart must not hold the follower for the full receipt timeout"
        )
        assert submitted == [head.data.content[-1]["text"], "Saved follower"]
        assert env.conv_store.get_item(session_id, head.id).status == "incomplete"
        await _forwarder_echo(env.client, session_id, "Saved follower", f"echo-{follower.id}")
        assert [item.id for item in env.conv_store.list_pending_inputs(session_id)] == [head.id]
        await poll_until_async(
            lambda: (
                env.conv_store.get_item(session_id, head.id).status == "failed"
                and pending_inputs.pending_id_for_stable_id(session_id, head.id) is None
            ),
            timeout_s=2 * _RECEIPT_WINDOW,
        )
        # The input survives durably as a visible failure; the new process never replays it.
        assert submitted == [head.data.content[-1]["text"], "Saved follower"]
        assert env.conv_store.get_item(session_id, head.id).data.content == head.data.content
        assert pending_inputs.pending_id_for_stable_id(session_id, head.id) is None
    finally:
        await startup.shutdown()


@pytest.mark.parametrize("server_restart", [False, True], ids=["same_server", "server_restart"])
@pytest.mark.parametrize("saved_delivery", [False, True], ids=["default_off", "delivery_on"])
async def test_busy_held_input_and_buffered_follower_do_not_expire(
    startup_env: _Env,
    monkeypatch: pytest.MonkeyPatch,
    server_restart: bool,
    saved_delivery: bool,
    submitted: list[str],
) -> None:
    env = startup_env
    _configure(env, monkeypatch, saved_delivery=saved_delivery)
    session_id = await _create(env, name=CLAUDE_NATIVE_CODING_AGENT.agent_name)
    _tunnel_runner(env, session_id)
    startup = env.app.state.startup_inputs
    [head] = env.conv_store.list_pending_inputs(session_id)
    await startup._deliver(env.app, session_id, head)
    pending_id = pending_inputs.pending_id_for_stable_id(session_id, head.id)
    assert pending_id is not None
    # The runner retains the original delivery identity for the entire held turn.
    identity = pending_inputs.delivery_attributes_for(session_id, pending_id)
    reports: list[float] = []

    async def report_busy_turn() -> None:
        while True:
            await _runner_report(
                env, session_id, {"type": "response.heartbeat", "input_held": True, **identity}
            )
            reports.append(time.monotonic())
            await asyncio.sleep(_RECEIPT_WINDOW / 20)

    runner_reports = asyncio.create_task(report_busy_turn())
    try:
        await poll_until_async(lambda: bool(reports))
        follower = await startup.enqueue(
            session_id,
            _message_event("Buffered during busy turn"),
            user_id=None,
            headers=Headers(),
            first=False,
        )
        await startup.deliver_pending(env.app, session_id)
        if saved_delivery:
            await poll_until_async(lambda: len(submitted) == 2, timeout_s=_RECEIPT_WINDOW)
            await poll_until_async(
                lambda: (
                    env.conv_store.get_conversation(session_id)
                    .labels[SENT_AT_LABEL]
                    .startswith(f"{follower.id}:")
                ),
                timeout_s=_RECEIPT_WINDOW,
            )
        if server_restart:
            startup = await _restart_server_inputs(env, session_id)
            await startup.deliver_pending(env.app, session_id)
        busy_since = time.monotonic()
        await poll_until_async(
            lambda: reports[-1] - busy_since > 1.25 * _RECEIPT_WINDOW,
            timeout_s=2 * _RECEIPT_WINDOW,
        )
        statuses = {
            "held": env.conv_store.get_item(session_id, head.id).status,
            "buffered": env.conv_store.get_item(session_id, follower.id).status,
        }
        assert statuses == {
            "held": "incomplete",
            "buffered": "incomplete" if saved_delivery else "in_progress",
        }
        assert len(submitted) == (2 if saved_delivery else 1)
        # Once the legitimate busy turn ends, both native echoes settle exactly once.
        await _forwarder_echo(
            env.client, session_id, head.data.content[-1]["text"], f"echo-{head.id}"
        )
        await startup.deliver_pending(env.app, session_id)
        await poll_until_async(lambda: len(submitted) == 2, timeout_s=_RECEIPT_WINDOW)
        await _forwarder_echo(
            env.client, session_id, follower.data.content[-1]["text"], f"echo-{follower.id}"
        )
        assert env.conv_store.list_pending_inputs(session_id) == []
    finally:
        runner_reports.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await runner_reports
        await startup.shutdown()


async def test_heartbeats_after_one_hold_renew_receipt_until_they_stop(
    startup_env: _Env, monkeypatch: pytest.MonkeyPatch, submitted: list[str]
) -> None:
    """Later heartbeats renew an earlier hold; silence still expires the receipt."""
    env = startup_env
    _configure(env, monkeypatch, saved_delivery=True)
    session_id = await _create(env, name=CLAUDE_NATIVE_CODING_AGENT.agent_name)
    _tunnel_runner(env, session_id)
    startup = env.app.state.startup_inputs
    # Whole seconds: a rounded sum can sit just short of the deadline and never move again.
    receipt_time = [float(round(pending_inputs._now()))]
    alarms: asyncio.Queue[asyncio.Event] = asyncio.Queue()

    async def sleep(delay: float) -> None:
        deadline = receipt_time[0] + delay
        resume = asyncio.Event()
        alarms.put_nowait(resume)
        await resume.wait()
        receipt_time[0] = max(receipt_time[0], deadline)

    monkeypatch.setattr(pending_inputs, "_now", lambda: receipt_time[0])
    monkeypatch.setattr(
        startup_inputs, "asyncio", SimpleNamespace(**{**vars(asyncio), "sleep": sleep})
    )
    [head] = env.conv_store.list_pending_inputs(session_id)
    await startup._deliver(env.app, session_id, head)
    pending_id = pending_inputs.pending_id_for_stable_id(session_id, head.id)
    assert pending_id is not None
    identity = pending_inputs.delivery_attributes_for(session_id, pending_id)
    [watch] = startup._receipt_watches.values()
    try:
        await _runner_report(
            env, session_id, {"type": "response.heartbeat", "input_held": True, **identity}
        )
        first_alarm = await asyncio.wait_for(alarms.get(), timeout=_RECEIPT_WINDOW)
        for step in range(3):
            receipt_time[0] += _RECEIPT_WINDOW / 2
            await _runner_report(env, session_id, {"type": "response.heartbeat"})
            if step == 1:
                first_alarm.set()
                await poll_until_async(lambda: watch.done() or not alarms.empty())

        assert env.conv_store.get_item(session_id, head.id).status == "incomplete"
        stopped_at = receipt_time[0]
        while not watch.done():
            await poll_until_async(lambda: watch.done() or not alarms.empty())
            if not watch.done():
                alarms.get_nowait().set()
        assert env.conv_store.get_item(session_id, head.id).status == "failed"
        assert pending_inputs.pending_id_for_stable_id(session_id, head.id) is None
        elapsed = receipt_time[0] - stopped_at
        assert 0.9 * _RECEIPT_WINDOW <= elapsed <= 2.5 * _RECEIPT_WINDOW
        assert submitted == [head.data.content[-1]["text"]]
    finally:
        await startup.shutdown()
