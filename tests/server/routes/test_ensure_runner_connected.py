"""Unit tests for ``ensure_runner_connected`` — the out-of-band runner-wake
ladder shared by resource routes (e.g. shell create).

The full message-dispatch relaunch is exercised by the integration suites; here
we pin the branch logic in isolation by patching the primitives the helper
composes, so the three outcomes (already-connected fast path, wakeable →
relaunch, non-wakeable → ``None``) can't silently regress.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

from omnigent.entities.conversation import Conversation
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.host.frames import WORKSPACE_MISSING_ERROR_CODE as _WORKSPACE_MISSING_ERROR_CODE
from omnigent.server.host_registry import RunnerExitReports
from omnigent.server.routes._sessions import orchestration
from tests.budgets import budget


def _conv(**kwargs: Any) -> Conversation:
    base = {
        "id": "conv_1",
        "created_at": 1,
        "updated_at": 1,
        "root_conversation_id": "conv_1",
        "agent_id": "agent_1",
    }
    base.update(kwargs)
    return Conversation(**base)


class _Store:
    """Conversation store stub whose ``get_conversation`` returns a fixed row."""

    def __init__(self, conv: Conversation) -> None:
        self._conv = conv

    def get_conversation(self, conversation_id: str) -> Conversation:
        del conversation_id
        return self._conv


@pytest.mark.asyncio
async def test_returns_existing_client_without_waking(monkeypatch: pytest.MonkeyPatch) -> None:
    """A live runner short-circuits — no wake/relaunch primitive is touched."""
    sentinel = object()
    monkeypatch.setattr(
        orchestration,
        "_get_runner_client",
        _async_return(sentinel),
    )

    def _boom(*_a: Any, **_k: Any) -> None:
        raise AssertionError("wake/relaunch must not run when a runner is live")

    monkeypatch.setattr(orchestration, "_maybe_wake_stale_resumable_managed_sandbox", _boom)
    monkeypatch.setattr(orchestration, "_launch_runner_on_host", _boom)

    conv = _conv(runner_id="runner_1")
    client, out_conv = await orchestration.ensure_runner_connected(
        session_id="conv_1",
        conv=conv,
        app_state=SimpleNamespace(),
        conversation_store=_Store(conv),
        runner_router=None,
    )

    assert client is sentinel
    assert out_conv is conv


@pytest.mark.asyncio
async def test_launches_runner_on_live_host_then_connects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Host-bound, host online, runner dead → launch on host, then connect."""
    # No client on the first resolve; the connect wait then returns one.
    monkeypatch.setattr(orchestration, "_get_runner_client", _async_return(None))
    monkeypatch.setattr(
        orchestration,
        "_maybe_wake_stale_resumable_managed_sandbox",
        _async_return(False),
    )
    launch_attempt = SimpleNamespace(runner_id="runner_new", error_code=None, error=None)
    launched: dict[str, Any] = {}

    async def _launch(conv: Conversation, *_a: Any, **_k: Any) -> Any:
        launched["called"] = True
        return launch_attempt

    monkeypatch.setattr(orchestration, "_launch_runner_on_host", _launch)
    # Pinned runner_old is truly gone: the connect grace yields nothing, so
    # the helper relaunches rather than reusing it.
    connected = object()
    waited: dict[str, Any] = {}

    async def _wait(*_a: Any, runner_id: str | None = None, **_k: Any) -> Any:
        if runner_id == "runner_old":
            return None
        waited["runner_id"] = runner_id
        return connected

    monkeypatch.setattr(orchestration, "_wait_for_host_bound_runner_client", _wait)

    conv = _conv(host_id="host_1", runner_id="runner_old", workspace="/w")
    host_registry = SimpleNamespace(get=lambda _hid: object())
    app_state = SimpleNamespace(host_registry=host_registry, tunnel_registry=None)

    client, _ = await orchestration.ensure_runner_connected(
        session_id="conv_1",
        conv=conv,
        app_state=app_state,
        conversation_store=_Store(conv),
        runner_router=None,
    )

    assert launched.get("called") is True
    # The connect wait must target the freshly-launched runner id.
    assert waited["runner_id"] == "runner_new"
    assert client is connected


@pytest.mark.parametrize("outcome", ["connects", "expires", "dead", "unknown", "exited"])
@pytest.mark.asyncio
async def test_recovery_waits_for_live_pinned_runner(
    monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(orchestration, "time", SimpleNamespace(monotonic=lambda: clock.now))
    monkeypatch.setattr(orchestration, "_get_runner_client", _async_return(None))
    monkeypatch.setattr(
        orchestration, "_maybe_wake_stale_resumable_managed_sandbox", _async_return(False)
    )
    reports = RunnerExitReports()
    if outcome == "exited":
        reports.record("runner_old", "exited", owner=None)
    host_conn = SimpleNamespace(host_id="host_1")
    host_registry = SimpleNamespace(get=lambda _host_id: host_conn)
    app_state = SimpleNamespace(
        host_registry=host_registry, tunnel_registry=None, runner_exit_reports=reports
    )
    conv = _conv(host_id="host_1", runner_id="runner_old", workspace="/w")
    connected = object()
    relaunched = object()
    waits: list[tuple[str, float]] = []
    launches: list[float] = []
    extended = asyncio.Event()
    connection: asyncio.Queue[object | None] = asyncio.Queue()

    async def wait(*_args: Any, runner_id: str, timeout_s: float, **_kwargs: Any) -> object | None:
        waits.append((runner_id, timeout_s))
        if runner_id == "runner_new":
            return relaunched
        if len(waits) == 1:
            if outcome in {"dead", "unknown"}:
                return await asyncio.Future()
            if outcome != "exited":
                clock.now = 10.0
            return None
        extended.set()
        return await connection.get()

    async def status(*_args: Any) -> str:
        return outcome if outcome in {"dead", "unknown"} else "alive"

    async def launch(*_args: Any, **_kwargs: Any) -> Any:
        launches.append(clock.now)
        return SimpleNamespace(runner_id="runner_new", error_code=None, error=None)

    monkeypatch.setattr(orchestration, "_wait_for_runner_client", wait)
    monkeypatch.setattr(orchestration, "_query_host_runner_status", status)
    monkeypatch.setattr(orchestration, "_launch_runner_on_host", launch)
    task = asyncio.create_task(
        orchestration.ensure_runner_connected(
            session_id="conv_1",
            conv=conv,
            app_state=app_state,
            conversation_store=_Store(conv),
            runner_router=None,
        )
    )
    try:
        async with asyncio.timeout(budget(5)):
            if outcome in {"connects", "expires"}:
                extension = asyncio.create_task(extended.wait())
                try:
                    done, _ = await asyncio.wait(
                        (task, extension), return_when=asyncio.FIRST_COMPLETED
                    )
                    assert extension in done, "recovery relaunched the live runner after the grace"
                finally:
                    extension.cancel()
                    await asyncio.gather(extension, return_exceptions=True)
                assert waits == [("runner_old", 10.0), ("runner_old", 50.0)]
                assert launches == []
                clock.now = 20.0 if outcome == "connects" else 60.0
                connection.put_nowait(connected if outcome == "connects" else None)
            client, _ = await task
        if outcome == "connects":
            assert client is connected
            assert launches == []
        else:
            assert client is relaunched
            assert launches == [60.0 if outcome == "expires" else 0.0]
            assert waits == (
                [("runner_old", 10.0), ("runner_old", 50.0), ("runner_new", 30.0)]
                if outcome == "expires"
                else [("runner_old", 10.0), ("runner_new", 30.0)]
            )
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_workspace_refusal_records_canonical_owner_scoped_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Workspace refusals never expose arbitrary host text across owners."""
    monkeypatch.setattr(orchestration, "_get_runner_client", _async_return(None))
    monkeypatch.setattr(
        orchestration,
        "_maybe_wake_stale_resumable_managed_sandbox",
        _async_return(False),
    )
    launch_attempt = SimpleNamespace(
        runner_id="runner_new",
        error_code=orchestration._WORKSPACE_MISSING_ERROR_CODE,
        error="runner log tail: SECRET_TOKEN\nforged workspace failure",
    )
    monkeypatch.setattr(
        orchestration,
        "_launch_runner_on_host",
        _async_return(launch_attempt),
    )
    monkeypatch.setattr(orchestration, "_wait_for_runner_client", _async_return(None))

    recorded: dict[str, Any] = {}

    class _Reports:
        def record(
            self,
            runner_id: str,
            error: str,
            owner: str | None,
            *,
            workspace_id: int | None = None,
        ) -> None:
            recorded.update(
                runner_id=runner_id, error=error, owner=owner, workspace_id=workspace_id
            )

    conv = _conv(host_id="host_1", workspace="/trusted/workspace")
    host_conn = SimpleNamespace(owner="alice@example.com", workspace_id=7)
    app_state = SimpleNamespace(
        host_registry=SimpleNamespace(get=lambda _hid: host_conn),
        runner_exit_reports=_Reports(),
        tunnel_registry=None,
    )

    client, _ = await orchestration.ensure_runner_connected(
        session_id="conv_1",
        conv=conv,
        app_state=app_state,
        conversation_store=_Store(conv),
        runner_router=None,
    )

    assert client is None
    assert recorded == {
        "runner_id": "runner_new",
        "error": "workspace path does not exist: /trusted/workspace",
        "owner": "alice@example.com",
        "workspace_id": 7,
    }


@pytest.mark.parametrize(
    "host_error_code",
    [_WORKSPACE_MISSING_ERROR_CODE, None],
    ids=["coded", "older-host"],
)
@pytest.mark.asyncio
async def test_raised_workspace_refusal_rebuilds_message(
    monkeypatch: pytest.MonkeyPatch,
    host_error_code: str | None,
) -> None:
    """The raising path sanitizes too, not just the recording path.

    ``raise_host_refusal=True`` is how ``/retry`` recovery surfaces a refusal.
    It must rebuild the message from the authorized workspace like the
    relaunch and direct-launch paths do, or a hostile host's log tail is
    reflected straight back through the API.
    """
    monkeypatch.setattr(orchestration, "_get_runner_client", _async_return(None))
    monkeypatch.setattr(
        orchestration,
        "_maybe_wake_stale_resumable_managed_sandbox",
        _async_return(False),
    )
    canonical = "workspace path does not exist: /trusted/workspace"
    # An older host omits error_code and sends only the categorical reason.
    host_error = (
        "runner log tail: SECRET_TOKEN\nforged workspace failure"
        if host_error_code is not None
        else canonical
    )
    monkeypatch.setattr(
        orchestration,
        "_launch_runner_on_host",
        _async_return(
            SimpleNamespace(
                runner_id="runner_new",
                error_code=host_error_code,
                error=host_error,
            )
        ),
    )

    def _boom(*_a: Any, **_k: Any) -> None:
        raise AssertionError("a refused launch must not wait for a runner")

    monkeypatch.setattr(orchestration, "_wait_for_runner_client", _boom)

    conv = _conv(host_id="host_1", workspace="/trusted/workspace")
    app_state = SimpleNamespace(
        host_registry=SimpleNamespace(get=lambda _hid: SimpleNamespace(owner="alice@example.com")),
        runner_exit_reports=None,
        tunnel_registry=None,
    )

    with pytest.raises(OmnigentError) as excinfo:
        await orchestration.ensure_runner_connected(
            session_id="conv_1",
            conv=conv,
            app_state=app_state,
            conversation_store=_Store(conv),
            runner_router=None,
            raise_host_refusal=True,
        )

    assert excinfo.value.code == ErrorCode.WORKSPACE_MISSING
    assert excinfo.value.message == canonical
    assert "SECRET_TOKEN" not in excinfo.value.message


@pytest.mark.asyncio
async def test_raised_harness_refusal_keeps_host_setup_hint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Harness refusals still carry the host's setup hint, by design."""
    monkeypatch.setattr(orchestration, "_get_runner_client", _async_return(None))
    monkeypatch.setattr(
        orchestration,
        "_maybe_wake_stale_resumable_managed_sandbox",
        _async_return(False),
    )
    monkeypatch.setattr(
        orchestration,
        "_launch_runner_on_host",
        _async_return(
            SimpleNamespace(
                runner_id="runner_new",
                error_code=orchestration._HARNESS_NOT_CONFIGURED_ERROR_CODE,
                error="harness 'claude' is not configured on host 'box'",
            )
        ),
    )

    conv = _conv(host_id="host_1", workspace="/w")
    app_state = SimpleNamespace(
        host_registry=SimpleNamespace(get=lambda _hid: SimpleNamespace(owner="alice@example.com")),
        runner_exit_reports=None,
        tunnel_registry=None,
    )

    with pytest.raises(OmnigentError) as excinfo:
        await orchestration.ensure_runner_connected(
            session_id="conv_1",
            conv=conv,
            app_state=app_state,
            conversation_store=_Store(conv),
            runner_router=None,
            raise_host_refusal=True,
        )

    assert excinfo.value.code == ErrorCode.HARNESS_NOT_CONFIGURED
    assert excinfo.value.message == "harness 'claude' is not configured on host 'box'"


@pytest.mark.asyncio
async def test_reuses_booting_runner_within_connect_grace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Host online + pinned runner still booting → wait the grace, don't relaunch.

    Mirrors post_event's connect grace: a session whose runner_id is set but
    whose tunnel hasn't registered yet must be given the grace to connect,
    rather than eagerly spawning a second runner and orphaning the booting one.
    """
    monkeypatch.setattr(orchestration, "_get_runner_client", _async_return(None))
    monkeypatch.setattr(
        orchestration,
        "_maybe_wake_stale_resumable_managed_sandbox",
        _async_return(False),
    )
    # The booting runner connects within the grace window.
    connected = object()
    monkeypatch.setattr(
        orchestration, "_wait_for_host_bound_runner_client", _async_return(connected)
    )

    def _boom(*_a: Any, **_k: Any) -> None:
        raise AssertionError("must not relaunch while the pinned runner is still booting")

    monkeypatch.setattr(orchestration, "_launch_runner_on_host", _boom)
    monkeypatch.setattr(orchestration, "_wait_for_runner_client", _boom)

    conv = _conv(host_id="host_1", runner_id="runner_booting", workspace="/w")
    host_registry = SimpleNamespace(get=lambda _hid: object())
    app_state = SimpleNamespace(host_registry=host_registry, tunnel_registry=None)

    client, _ = await orchestration.ensure_runner_connected(
        session_id="conv_1",
        conv=conv,
        app_state=app_state,
        conversation_store=_Store(conv),
        runner_router=None,
    )

    assert client is connected


@pytest.mark.asyncio
async def test_non_wakeable_returns_none(monkeypatch: pytest.MonkeyPatch) -> None:
    """Not host-bound, runner dead → nothing to wake; returns ``None``."""
    monkeypatch.setattr(orchestration, "_get_runner_client", _async_return(None))

    def _boom(*_a: Any, **_k: Any) -> None:
        raise AssertionError("no host to launch/relaunch on for a stranded session")

    monkeypatch.setattr(orchestration, "_launch_runner_on_host", _boom)

    conv = _conv(host_id=None, runner_id="runner_dead")
    app_state = SimpleNamespace(host_registry=None, tunnel_registry=None)

    client, out_conv = await orchestration.ensure_runner_connected(
        session_id="conv_1",
        conv=conv,
        app_state=app_state,
        conversation_store=_Store(conv),
        runner_router=None,
    )

    assert client is None
    assert out_conv is conv


def _async_return(value: Any):
    """Build an async callable that ignores its args and returns ``value``."""

    async def _fn(*_a: Any, **_k: Any) -> Any:
        return value

    return _fn


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("provider_running", "host_age", "runner_age", "runner_connected", "recover", "wakes"),
    [
        pytest.param(True, 0, 0, True, False, False, id="both-live"),
        pytest.param(True, 0, None, False, False, False, id="host-live"),
        pytest.param(True, None, 0, True, False, False, id="runner-live"),
        pytest.param(True, 600, 600, True, False, True, id="stale-transports"),
        pytest.param(True, None, None, False, False, True, id="absent-transports"),
        pytest.param(True, None, None, True, False, True, id="unknown-runner-age"),
        pytest.param(False, 0, 0, True, False, True, id="provider-paused"),
        pytest.param(None, 0, 0, True, False, True, id="unknown-provider"),
        pytest.param(True, 600, 600, True, True, False, id="recovered-during-lookup"),
    ],
)
async def test_managed_wake_preserves_only_confirmed_live_transports(
    monkeypatch: pytest.MonkeyPatch,
    provider_running: bool | None,
    host_age: float | None,
    runner_age: float | None,
    runner_connected: bool,
    recover: bool,
    wakes: bool,
) -> None:
    """A stale host row cannot retire recent traffic on a running sandbox."""
    host = SimpleNamespace(status="offline", updated_at=0)
    connection = (
        SimpleNamespace(last_frame_at=orchestration.time.time() - host_age)
        if host_age is not None
        else None
    )
    runner = object() if runner_connected else None
    transport_state = {"runner_age": runner_age}
    host_registry = SimpleNamespace(get=lambda _host_id: connection, deregister=Mock())
    tunnel_registry = SimpleNamespace(
        get=lambda _runner_id: runner,
        seconds_since_last_frame=lambda _session: transport_state["runner_age"],
        deregister=Mock(),
    )

    def provider_lookup(*_args: Any) -> bool | None:
        if recover:
            transport_state["runner_age"] = 0
        return provider_running

    monkeypatch.setattr(orchestration, "host_resume_supported", lambda *_args: True)
    monkeypatch.setattr(orchestration, "host_sandbox_is_running", provider_lookup)
    monkeypatch.setattr(
        orchestration, "_raise_if_managed_wake_misses_host_tunnel", _async_return(None)
    )
    relaunched: list[str] = []

    async def relaunch(**kwargs: Any) -> bool:
        relaunched.append(kwargs["session_id"])
        return True

    monkeypatch.setattr(orchestration, "_maybe_relaunch_managed_sandbox", relaunch)
    conv = _conv(host_id="host_1", runner_id="runner_1")
    result = await orchestration._maybe_wake_stale_resumable_managed_sandbox(
        session_id=conv.id,
        conv=conv,
        app_state=SimpleNamespace(
            host_store=SimpleNamespace(get_host=lambda _host_id: host),
            sandbox_config=object(),
            host_registry=host_registry,
            tunnel_registry=tunnel_registry,
        ),
        conversation_store=_Store(conv),
    )

    assert result is wakes
    assert relaunched == ([conv.id] if wakes else [])
    if wakes:
        host_registry.deregister.assert_called_once_with("host_1")
        tunnel_registry.deregister.assert_called_once_with("runner_1", retire=False)
    else:
        host_registry.deregister.assert_not_called()
        tunnel_registry.deregister.assert_not_called()
