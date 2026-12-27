"""Unit tests for ``NativeInterruptRunner`` (PR 1.6 interrupt/stop seam).

These drive the runner class directly with lightweight fakes, complementing the
HTTP-path tests in ``test_app_sessions_native_events_lifecycle.py`` /
``test_app_sessions_native_supervision.py`` (which POST to ``/events`` and patch
the bridge-module control functions). The focus here is the registry dispatch
and the descriptor-collapsed uniform handlers: which harnesses route where, the
opencode interrupt (native ``/interrupt``) dispatch, the antigravity cancel-key
stop and its fall-through to the in-process turn cancel, and the 503 mapping.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.responses import Response

from omnigent.harnesses.antigravity_native import bridge as antigravity_bridge
from omnigent.harnesses.opencode_native import app_server as opencode_app_server
from omnigent.harnesses.opencode_native import bridge as opencode_bridge
from omnigent.harnesses.opencode_native.client import OpenCodeClientError
from omnigent.runner.native import interrupt as interrupt_mod
from omnigent.runner.native import orchestration
from omnigent.runner.native.interrupt import NativeInterruptRunner
from tests._helpers.native_bridge import isolate_native_bridge_roots


@dataclass
class _FakeAck:
    """Stand-in for ``_SubagentDeliveryAck``."""

    delivered: bool = True
    entry: object | None = None
    reason: str = "delivered"


class _FakeTerminalRegistry:
    def __init__(self) -> None:
        self.closed: list[str] = []

    def list_for_conversation(self, conv_id: str) -> list[Any]:
        return []


class _FakeResourceRegistry:
    def __init__(self) -> None:
        self.terminal_registry = _FakeTerminalRegistry()

    async def close_terminal(self, conv_id: str, terminal_id: str) -> bool:
        return True


def _make_runner(**overrides: Any) -> tuple[NativeInterruptRunner, dict[str, Any]]:
    """Build a runner with recording fakes; return it plus a capture dict."""
    captured: dict[str, Any] = {
        "published": [],
        "wakes": [],
        "wake_calls": [],
        "superseded": [],
        # The work_id the runner's ``subagent_work_id_for_session`` callback
        # reports; flip it to simulate a newer send replacing the dispatch.
        "current_work_id": None,
    }

    def _publish(conv_id: str, event: dict[str, Any]) -> None:
        captured["published"].append((conv_id, event))

    def _mark_and_wake(
        child_session_id: str,
        *,
        status: str,
        output: str | None,
        only_if_work_id: str | None = None,
        confirmed_cancellation: bool = False,
    ) -> _FakeAck:
        if only_if_work_id is not None and only_if_work_id != captured["current_work_id"]:
            # A newer dispatch replaced the entry: drop the delayed op untouched.
            captured["superseded"].append((child_session_id, status, only_if_work_id))
            return _FakeAck(delivered=False, reason="superseded_dispatch")
        captured["wakes"].append((child_session_id, status, output))
        captured["wake_calls"].append(
            {
                "child_session_id": child_session_id,
                "status": status,
                "output": output,
                "only_if_work_id": only_if_work_id,
                "confirmed_cancellation": confirmed_cancellation,
            }
        )
        return _FakeAck()

    async def _codex_bridge_state(
        conv_id: str, *, action: str, **_kw: Any
    ) -> tuple[Any | None, Path]:
        return None, Path("unused-bridge-dir")

    def _client_safe(exc: BaseException, *, context: str) -> str:
        return f"safe:{context}"

    def _work_id_for_session(conv_id: str) -> str | None:
        return captured["current_work_id"]

    kwargs: dict[str, Any] = {
        "server_client": SimpleNamespace(),
        "resource_registry": _FakeResourceRegistry(),
        "publish_event": _publish,
        "mark_subagent_terminal_and_wake": _mark_and_wake,
        "session_sub_agent_names": {},
        "codex_bridge_state_for_session": _codex_bridge_state,
        "client_safe_error_detail": _client_safe,
        "logger": logging.getLogger("test.interrupt"),
        "subagent_work_id_for_session": _work_id_for_session,
    }
    kwargs.update(overrides)
    return NativeInterruptRunner(**kwargs), captured


@pytest.fixture
async def register_parked_forwarder() -> AsyncIterator[Callable[[str], asyncio.Task[None]]]:
    """Register a never-finishing forwarder task for a session; cancel any survivor on teardown."""
    registered: list[tuple[str, asyncio.Task[None]]] = []

    def _register(session_id: str) -> asyncio.Task[None]:
        async def _parked() -> None:
            await asyncio.Event().wait()

        task = asyncio.create_task(_parked(), name=f"forwarder-{session_id}")
        orchestration._register_auto_forwarder_task(session_id, task)
        registered.append((session_id, task))
        return task

    yield _register
    for session_id, task in registered:
        if orchestration._AUTO_FORWARDER_TASKS.get(session_id) is task:
            del orchestration._AUTO_FORWARDER_TASKS[session_id]
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


def test_native_cancel_capability_follows_stop_registry() -> None:
    """Parent cancel capability must track ``_UNIFORM_STOP`` plus Claude."""
    from omnigent.native.native_coding_agents import NATIVE_CODING_AGENTS
    from omnigent.runner.native.interrupt import (
        _UNIFORM_STOP,
        native_cancel_capability,
    )

    for agent in NATIVE_CODING_AGENTS:
        capability = native_cancel_capability(agent.wrapper_label)
        if agent.key == "claude" or agent.key in _UNIFORM_STOP:
            assert capability == "stop", agent.key
        else:
            assert capability == "best_effort", agent.key
        if agent.subagent_wrapper_label:
            assert native_cancel_capability(agent.subagent_wrapper_label) == capability

    assert native_cancel_capability(None) == "inprocess"
    assert native_cancel_capability("not-a-native-wrapper") == "inprocess"


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", ["claude-sdk", None])
async def test_no_handler_harnesses_return_none(harness: str | None) -> None:
    """Harnesses without an interrupt/stop handler return None (caller falls through)."""
    runner, _ = _make_runner()
    assert await runner.interrupt(harness, "conv_x") is None
    assert await runner.stop(harness, "conv_x") is None


def _install_agy_rpc(
    monkeypatch: pytest.MonkeyPatch,
    *,
    outcome: str = "stopped",
    on_read: Callable[[], None] | None = None,
) -> list[str]:
    """Script the actual RPC transport, not the interrupt implementation."""
    from omnigent.harnesses.antigravity_native import interrupt, rpc

    methods: list[str] = []
    cancelled = False

    def handle(request: httpx.Request) -> httpx.Response:
        nonlocal cancelled
        method = request.url.path.rsplit("/", 1)[-1]
        methods.append(method)
        if method == "CancelCascadeInvocation":
            assert json.loads(request.content) == {"cascadeId": "cascade-1"}
            cancelled = True
            return httpx.Response(503 if outcome == "rpc-error" else 200, json={})
        assert method == "GetAllCascadeTrajectories"
        if on_read is not None:
            on_read()
        idle = outcome == "idle" or (cancelled and outcome == "stopped")
        status = "IDLE" if idle else "RUNNING"
        return httpx.Response(
            200,
            json={
                "trajectorySummaries": {
                    "cascade-1": {
                        "status": f"CASCADE_RUN_STATUS_{status}",
                        "trajectoryType": "CORTEX_TRAJECTORY_TYPE_CASCADE",
                        "lastUserInputTime": "2026-06-01T12:00:00Z",
                    }
                }
            },
        )

    monkeypatch.setattr(rpc, "_HTTP_TRANSPORT", httpx.MockTransport(handle))
    monkeypatch.setattr(rpc, "_csrf_token_for_port", lambda _port: "test-token")
    monkeypatch.setattr(
        interrupt,
        "resolve_language_server_port",
        lambda *_args, **_kw: None if outcome == "missing-port" else 52548,
    )
    if outcome == "still-running":
        # Only the timeout case needs a shortened budget.
        monkeypatch.setattr(interrupt_mod, "_ANTIGRAVITY_INTERRUPT_DEADLINE_S", 0.25)
    elif outcome == "stopped":
        # The fake is idle immediately after cancel; no real polling delay is needed.
        monkeypatch.setattr(interrupt, "_STOP_POLL_INTERVAL_S", 0.0)
    return methods


def _seed_agy_bridge(bridge_dir: Path, *, session_id: str = "conv_agy") -> None:
    antigravity_bridge.write_bridge_state(
        bridge_dir,
        antigravity_bridge.AntigravityNativeBridgeState(
            session_id=session_id, conversation_id="cascade-1"
        ),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("control", ["interrupt", "stop"])
@pytest.mark.parametrize(
    "outcome", ["idle", "stopped", "missing-port", "still-running", "rpc-error"]
)
async def test_antigravity_interrupt_presses_cancel_then_hands_back_the_turn(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    control: str,
    outcome: str,
) -> None:
    """Both controls distinguish an already idle session from a confirmed cancel."""
    isolate_native_bridge_roots(tmp_path, monkeypatch)
    bridge_dir = antigravity_bridge.bridge_dir_for_bridge_id("shared-bridge")
    _seed_agy_bridge(bridge_dir)
    methods = _install_agy_rpc(monkeypatch, outcome=outcome)
    labels = {antigravity_bridge.ANTIGRAVITY_NATIVE_BRIDGE_ID_LABEL_KEY: "shared-bridge"}
    client = SimpleNamespace(
        get=AsyncMock(return_value=httpx.Response(200, json={"labels": labels}))
    )
    runner, _ = _make_runner(server_client=client, has_live_turn=lambda _conv_id: False)
    with caplog.at_level(logging.INFO, logger="test.interrupt"):
        response = await getattr(runner, control)("antigravity-native", "conv_agy")
    assert response is not None
    assert response.status_code == {"idle": 200, "stopped": 204}.get(outcome, 503)
    assert methods.count("CancelCascadeInvocation") == (
        0 if outcome in {"idle", "missing-port"} else 1
    )
    assert ("antigravity native stop: RPC confirmed IDLE" in caplog.text) is (outcome == "stopped")
    if outcome == "stopped":
        assert methods == [
            "GetAllCascadeTrajectories",
            "CancelCascadeInvocation",
            "GetAllCascadeTrajectories",
        ]
    assert "HandleCascadeUserInteraction" not in methods


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("live", "status"), [(True, None), (False, 503)], ids=["live", "arriving"]
)
async def test_antigravity_interrupt_leaves_an_in_process_turn_to_its_harness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, live: bool, status: int | None
) -> None:
    """The runner does not send RPCs while an in-process turn owns the bridge."""
    isolate_native_bridge_roots(tmp_path, monkeypatch)
    _seed_agy_bridge(antigravity_bridge.bridge_dir_for_bridge_id("conv_agy"))
    methods = _install_agy_rpc(monkeypatch)
    runner, _ = _make_runner(
        has_live_turn=lambda conv_id: conv_id == "conv_agy", turn_is_live=lambda _conv_id: live
    )
    for control in (runner.interrupt, runner.stop):
        response = await control("antigravity-native", "conv_agy")
        assert (None if response is None else response.status_code) == status
    assert methods == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("harness", "outcome", "status"),
    [
        ("antigravity-native", "still-running", 503),
        ("antigravity-native", "stopped", 204),
        ("claude-sdk", "still-running", None),
    ],
    ids=["agy-still-running", "agy-stopped", "other-harness"],
)
async def test_confirm_native_stop_reports_agy_still_running_after_the_cancel(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    harness: str,
    outcome: str,
    status: int | None,
) -> None:
    """An accepted RPC without an IDLE confirmation remains a failure."""
    isolate_native_bridge_roots(tmp_path, monkeypatch)
    bridge_dir = antigravity_bridge.bridge_dir_for_bridge_id("conv_agy")
    _seed_agy_bridge(bridge_dir)
    methods = _install_agy_rpc(monkeypatch, outcome=outcome)
    client = SimpleNamespace(get=AsyncMock(return_value=httpx.Response(200, json={"labels": {}})))
    runner, captured = _make_runner(server_client=client, has_live_turn=lambda _id: False)
    response = await runner.confirm_native_stop(harness, "conv_agy", began=time.monotonic())
    assert (None if response is None else response.status_code) == status
    assert methods.count("CancelCascadeInvocation") == int(harness == "antigravity-native")
    assert captured["published"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("elapsed_s", [0.0, 3.5, 5.0], ids=["early", "late", "expired"])
async def test_confirm_native_stop_fits_in_the_servers_interrupt_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, elapsed_s: float
) -> None:
    """No RPC action starts after the runner's bounded deadline."""
    isolate_native_bridge_roots(tmp_path, monkeypatch)
    bridge_dir = antigravity_bridge.bridge_dir_for_bridge_id("shared-bridge")
    _seed_agy_bridge(bridge_dir)
    methods = _install_agy_rpc(monkeypatch)
    runner, _ = _make_runner(
        server_client=SimpleNamespace(
            get=AsyncMock(side_effect=AssertionError("looked up labels"))
        ),
        has_live_turn=lambda _id: False,
        cached_bridge_dir=lambda _id: bridge_dir,
    )
    began = time.monotonic() - elapsed_s
    response = await runner.confirm_native_stop("antigravity-native", "conv_agy", began=began)
    assert response is not None
    if elapsed_s >= interrupt_mod._ANTIGRAVITY_INTERRUPT_DEADLINE_S:
        assert response.status_code == 503
        assert methods == []
    else:
        assert response.status_code == 204
        assert methods.count("CancelCascadeInvocation") == 1
        assert time.monotonic() - began < interrupt_mod._ANTIGRAVITY_INTERRUPT_DEADLINE_S


@pytest.mark.asyncio
async def test_antigravity_interrupt_looks_up_the_bridge_when_the_cached_one_is_not_its(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stale cached path falls back to the labeled session-owned bridge."""
    isolate_native_bridge_roots(tmp_path, monkeypatch)
    labeled = antigravity_bridge.bridge_dir_for_bridge_id("cli-bridge")
    _seed_agy_bridge(labeled)
    methods = _install_agy_rpc(monkeypatch)
    labels = {antigravity_bridge.ANTIGRAVITY_NATIVE_BRIDGE_ID_LABEL_KEY: "cli-bridge"}
    client = SimpleNamespace(
        get=AsyncMock(return_value=httpx.Response(200, json={"labels": labels}))
    )
    runner, _ = _make_runner(
        server_client=client,
        has_live_turn=lambda _id: False,
        cached_bridge_dir=lambda _id: antigravity_bridge.bridge_dir_for_bridge_id("conv_agy"),
    )
    response = await runner.interrupt("antigravity-native", "conv_agy")
    assert response is not None and response.status_code == 204
    assert methods.count("CancelCascadeInvocation") == 1
    assert antigravity_bridge.read_confirmed_agy_interrupt(labeled) is not None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "lookup",
    [httpx.ConnectError("server unreachable"), httpx.Response(502, text="bad gateway")],
    ids=["unreachable", "server-error"],
)
async def test_antigravity_interrupt_reports_a_failed_bridge_lookup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lookup: Exception | httpx.Response
) -> None:
    """A failed lookup never falls back to a possibly wrong session bridge."""
    isolate_native_bridge_roots(tmp_path, monkeypatch)
    _seed_agy_bridge(antigravity_bridge.bridge_dir_for_bridge_id("conv_agy"))
    methods = _install_agy_rpc(monkeypatch)
    get = (
        AsyncMock(side_effect=lookup)
        if isinstance(lookup, Exception)
        else AsyncMock(return_value=lookup)
    )
    runner, _ = _make_runner(
        server_client=SimpleNamespace(get=get), has_live_turn=lambda _id: False
    )
    response = await runner.interrupt("antigravity-native", "conv_agy")
    assert response is not None and response.status_code == 503
    assert json.loads(bytes(response.body))["error"] == "antigravity_native_interrupt_failed"
    assert methods == []


@pytest.mark.asyncio
@pytest.mark.parametrize("arrives_during", ["label-lookup", "rpc-read", "idle-rpc-read"])
async def test_antigravity_interrupt_rechecks_for_a_turn_just_before_pressing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, arrives_during: str
) -> None:
    """A turn arriving before the RPC cancellation, or during an idle read, owns the bridge."""
    isolate_native_bridge_roots(tmp_path, monkeypatch)
    _seed_agy_bridge(antigravity_bridge.bridge_dir_for_bridge_id("conv_agy"))
    live_checks: list[str] = []
    newer_turn = {"started": False}
    methods = _install_agy_rpc(
        monkeypatch,
        outcome="idle" if arrives_during == "idle-rpc-read" else "stopped",
        on_read=lambda: newer_turn.update(started=True),
    )

    def has_live_turn(conv_id: str) -> bool:
        live_checks.append(conv_id)
        return len(live_checks) > 1 if arrives_during == "label-lookup" else newer_turn["started"]

    client = SimpleNamespace(get=AsyncMock(return_value=httpx.Response(200, json={"labels": {}})))
    runner, _ = _make_runner(server_client=client, has_live_turn=has_live_turn)
    assert await runner.interrupt("antigravity-native", "conv_agy") is None
    assert "CancelCascadeInvocation" not in methods
    assert len(live_checks) >= 2


@pytest.mark.asyncio
async def test_antigravity_interrupt_never_types_into_another_sessions_bridge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A bridge owned by another session cannot be used as an RPC target."""
    isolate_native_bridge_roots(tmp_path, monkeypatch)
    _seed_agy_bridge(
        antigravity_bridge.bridge_dir_for_bridge_id("conv_agy"), session_id="conv_other"
    )
    methods = _install_agy_rpc(monkeypatch)
    client = SimpleNamespace(get=AsyncMock(return_value=httpx.Response(200, json={"labels": {}})))
    runner, _ = _make_runner(server_client=client)
    response = await runner.interrupt("antigravity-native", "conv_agy")
    assert response is not None and response.status_code == 503
    assert methods == []


@pytest.mark.asyncio
async def test_antigravity_interrupt_rechecks_bridge_owner_after_rpc_discovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A transfer during discovery cannot cancel the new owner's cascade."""
    isolate_native_bridge_roots(tmp_path, monkeypatch)
    bridge_dir = antigravity_bridge.bridge_dir_for_bridge_id("conv_agy")
    _seed_agy_bridge(bridge_dir)
    methods = _install_agy_rpc(
        monkeypatch, on_read=lambda: _seed_agy_bridge(bridge_dir, session_id="conv_other")
    )
    client = SimpleNamespace(get=AsyncMock(return_value=httpx.Response(200, json={"labels": {}})))
    runner, _ = _make_runner(server_client=client, has_live_turn=lambda _id: False)
    response = await runner.interrupt("antigravity-native", "conv_agy")
    assert response is not None and response.status_code == 503
    assert "CancelCascadeInvocation" not in methods


class _FakeOpenCodeClient:
    """Records native interrupts, raising *error* for every session or those in *errors*."""

    def __init__(
        self, error: Exception | None = None, *, errors: dict[str, BaseException] | None = None
    ) -> None:
        self.error = error
        self.errors = errors or {}
        self.interrupt_calls: list[str] = []
        self.closed = False

    async def interrupt(self, session_id: str) -> bool:
        self.interrupt_calls.append(session_id)
        error = self.errors.get(session_id, self.error)
        if error is not None:
            raise error
        return True

    async def aclose(self) -> None:
        self.closed = True


def _patch_opencode_client(
    monkeypatch: pytest.MonkeyPatch, client: _FakeOpenCodeClient
) -> dict[str, Any]:
    """Serve *client* for the bridge state; return the routing kwargs."""
    routed: dict[str, Any] = {}

    def _client_for_state(**kwargs: Any) -> _FakeOpenCodeClient:
        routed.update(kwargs)
        return client

    monkeypatch.setattr(opencode_app_server, "client_for_state", _client_for_state)
    return routed


def _write_opencode_bridge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, root_session_ids: tuple[str, ...] = ()
) -> None:
    """Write conversation ``conv_oc``'s bridge state, targeting OpenCode session ``ses_oc``."""
    isolate_native_bridge_roots(tmp_path, monkeypatch)
    opencode_bridge.write_bridge_state(
        opencode_bridge.bridge_dir_for_bridge_id("conv_oc"),
        opencode_bridge.OpenCodeNativeBridgeState(
            session_id="conv_oc",
            server_base_url="http://127.0.0.1:9999/",
            opencode_session_id="ses_oc",
            auth_secret="secret",
            workspace="/ws",
            root_session_ids=root_session_ids,
        ),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "root_session_ids", "errors", "interrupted", "status_code"),
    [
        pytest.param("interrupt", (), {}, ["ses_oc"], 204, id="launch-root-interrupt"),
        pytest.param("stop", (), {}, ["ses_oc"], 204, id="launch-root-stop"),
        pytest.param(
            "interrupt",
            ("ses_new", "ses_oc"),
            {},
            ["ses_oc", "ses_new"],
            204,
            id="tui-created-root",
        ),
        pytest.param(
            "interrupt",
            ("ses_gone", "ses_new", "ses_oc"),
            {"ses_gone": OpenCodeClientError("gone", status_code=404)},
            ["ses_oc", "ses_gone", "ses_new"],
            204,
            id="deleted-tui-root",
        ),
        pytest.param(
            "interrupt",
            ("ses_down", "ses_new", "ses_oc"),
            {"ses_down": httpx.ConnectError("refused")},
            ["ses_oc", "ses_down", "ses_new"],
            503,
            id="unreachable-tui-root",
        ),
        pytest.param(
            "interrupt",
            ("ses_new", "ses_oc"),
            {"ses_oc": OpenCodeClientError("gone", status_code=404)},
            ["ses_oc", "ses_new"],
            204,
            id="deleted-selected-root",
        ),
        pytest.param(
            "interrupt",
            ("ses_new", "ses_oc"),
            {"ses_oc": httpx.ConnectError("refused")},
            ["ses_oc", "ses_new"],
            503,
            id="unreachable-selected-root",
        ),
    ],
)
async def test_opencode_interrupt_stops_native_turn(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    method: str,
    root_session_ids: tuple[str, ...],
    errors: dict[str, Exception],
    interrupted: list[str],
    status_code: int,
) -> None:
    """Interrupt and stop try every mirrored root's turn and record it for the dispatch.

    A deleted root has nothing to stop; any other failed root makes the stop a 503
    and leaves nothing pending, since that root's turn still runs. Otherwise the pending
    record lets a bare idle or the grace timer settle the dispatch as cancelled.
    """
    _write_opencode_bridge(tmp_path, monkeypatch, root_session_ids=root_session_ids)
    client = _FakeOpenCodeClient(errors=errors)
    routed = _patch_opencode_client(monkeypatch, client)
    runner, captured = _make_runner()
    captured["current_work_id"] = "work_oc"

    resp = await getattr(runner, method)("opencode-native", "conv_oc")

    assert isinstance(resp, Response) and resp.status_code == status_code
    assert client.interrupt_calls == interrupted and client.closed
    assert routed == {
        "base_url": "http://127.0.0.1:9999/",
        "auth_secret": "secret",
        "directory": "/ws",
    }
    assert captured["wakes"] == []
    pending = (True, "work_oc") if status_code == 204 else (False, None)
    assert runner.take_pending_interrupt("conv_oc") == pending


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        pytest.param(RuntimeError("boom"), id="unexpected"),
        pytest.param(asyncio.CancelledError(), id="cancelled"),
    ],
)
async def test_opencode_interrupt_raising_after_one_root_leaves_nothing_pending(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, error: BaseException
) -> None:
    """A Stop that raises after stopping one root withdraws its record, as a failed root does."""
    _write_opencode_bridge(tmp_path, monkeypatch, root_session_ids=("ses_new",))
    client = _FakeOpenCodeClient(errors={"ses_new": error})
    _patch_opencode_client(monkeypatch, client)
    runner, captured = _make_runner()
    captured["current_work_id"] = "work_oc"

    with pytest.raises(type(error)):
        await runner.interrupt("opencode-native", "conv_oc")

    assert client.interrupt_calls == ["ses_oc", "ses_new"] and client.closed
    assert runner.take_pending_interrupt("conv_oc") == (False, None)


@pytest.mark.asyncio
async def test_opencode_stop_reaching_no_root_keeps_an_earlier_full_stops_record(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A repeated Stop that reaches no root leaves the cancellation an earlier Stop armed."""
    _write_opencode_bridge(tmp_path, monkeypatch, root_session_ids=("ses_new",))
    client = _FakeOpenCodeClient()
    _patch_opencode_client(monkeypatch, client)
    runner, captured = _make_runner()
    captured["current_work_id"] = "work_oc"

    first = await runner.interrupt("opencode-native", "conv_oc")
    client.error = httpx.ConnectError("refused")
    second = await runner.interrupt("opencode-native", "conv_oc")

    assert isinstance(first, Response) and first.status_code == 204
    assert isinstance(second, Response) and second.status_code == 503
    assert runner.take_pending_interrupt("conv_oc") == (True, "work_oc")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("bridged", "error", "expected_status"),
    [
        pytest.param(False, None, None, id="no-bridge-state"),
        pytest.param(True, OpenCodeClientError("boom"), 503, id="client-error"),
        pytest.param(
            True, OpenCodeClientError("gone", status_code=404), 503, id="only-root-deleted"
        ),
        pytest.param(True, httpx.ReadTimeout("slow"), 503, id="transport-error"),
    ],
)
async def test_opencode_interrupt_fallbacks(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    bridged: bool,
    error: Exception | None,
    expected_status: int | None,
) -> None:
    """Missing bridge state falls through; a failed interrupt is a 503."""
    if bridged:
        _write_opencode_bridge(tmp_path, monkeypatch)
    else:
        isolate_native_bridge_roots(tmp_path, monkeypatch)
    client = _FakeOpenCodeClient(error)
    _patch_opencode_client(monkeypatch, client)
    runner, captured = _make_runner()

    resp = await runner.interrupt("opencode-native", "conv_oc")

    if expected_status is None:
        assert resp is None
    else:
        assert resp is not None and resp.status_code == expected_status
        assert json.loads(bytes(resp.body))["error"] == "opencode_native_interrupt_failed"
    assert client.closed is bridged
    assert captured["wakes"] == []
    assert runner.take_pending_interrupt("conv_oc")[0] is False


@pytest.mark.asyncio
async def test_uniform_interrupt_defers_parent_wake_until_outcome_known(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An interrupt injects the Escape but must not report a terminal status yet.

    Injecting an Escape does not confirm the agent stopped, so no ``cancelled``
    may be delivered until the harness's terminal edge or the grace timer
    resolves the outcome.
    """
    import omnigent.harnesses.goose_native.bridge as goose_bridge

    calls: list[Any] = []

    def _inject(bridge_dir: Any, *, timeout_s: float) -> None:
        calls.append((bridge_dir, timeout_s))

    monkeypatch.setattr(goose_bridge, "bridge_dir_for_session_id", lambda conv: f"dir/{conv}")
    monkeypatch.setattr(goose_bridge, "inject_interrupt", _inject)

    runner, captured = _make_runner()
    resp = await runner.interrupt("goose-native", "conv_g")

    assert isinstance(resp, Response) and resp.status_code == 204
    assert calls == [("dir/conv_g", 1.0)]
    assert captured["wakes"] == []
    assert runner.take_pending_interrupt("conv_g")[0] is True
    # Consumed: a second take finds nothing and the grace timer is disarmed.
    assert runner.take_pending_interrupt("conv_g")[0] is False


@pytest.mark.asyncio
async def test_interrupt_grace_timer_delivers_unconfirmed_cancel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no terminal edge after the interrupt, the grace timer reports cancelled."""
    import asyncio

    import omnigent.harnesses.goose_native.bridge as goose_bridge
    from omnigent.runner.native import interrupt as interrupt_mod

    monkeypatch.setattr(goose_bridge, "bridge_dir_for_session_id", lambda conv: f"dir/{conv}")
    monkeypatch.setattr(goose_bridge, "inject_interrupt", lambda bridge_dir, *, timeout_s: None)
    monkeypatch.setattr(interrupt_mod, "_NATIVE_INTERRUPT_CANCEL_GRACE_S", 0.02)

    runner, captured = _make_runner()
    captured["current_work_id"] = "work_g"  # a live dispatch to bind the cancel to
    resp = await runner.interrupt("goose-native", "conv_g")
    assert isinstance(resp, Response) and resp.status_code == 204
    assert captured["wakes"] == []

    await asyncio.sleep(0.1)
    assert captured["wakes"] == [("conv_g", "cancelled", None)]
    assert runner.take_pending_interrupt("conv_g")[0] is False


@pytest.mark.asyncio
async def test_grace_timer_does_not_cancel_superseded_dispatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An old interrupt's grace timer must not cancel a newer dispatch.

    Interrupt turn A, then a new send registers turn B on the same child before
    A's timer fires. The timer is bound to A's ``work_id``, so when it fires the
    newer dispatch B is left untouched and can still complete — instead of B
    being cancelled and its result lost.
    """
    import asyncio

    import omnigent.harnesses.goose_native.bridge as goose_bridge
    from omnigent.runner.native import interrupt as interrupt_mod

    monkeypatch.setattr(goose_bridge, "bridge_dir_for_session_id", lambda conv: f"dir/{conv}")
    monkeypatch.setattr(goose_bridge, "inject_interrupt", lambda bridge_dir, *, timeout_s: None)
    monkeypatch.setattr(interrupt_mod, "_NATIVE_INTERRUPT_CANCEL_GRACE_S", 0.02)

    runner, captured = _make_runner()
    captured["current_work_id"] = "work_A"
    await runner.interrupt("goose-native", "conv_g")  # defers, bound to work_A
    # A new send reuses the child session before the timer fires.
    captured["current_work_id"] = "work_B"

    await asyncio.sleep(0.1)
    assert captured["wakes"] == [], "the newer dispatch must not be cancelled"
    assert captured["superseded"] == [("conv_g", "cancelled", "work_A")]


@pytest.mark.asyncio
async def test_resolve_pending_interrupt_only_consumes_matching_dispatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pending interrupt resolves only for its own dispatch, else is dropped.

    An idle for a NEWER dispatch (the interrupted one exited or was superseded)
    must not consume the stale pending — for a legacy harness that idle is the
    new dispatch's completion. ``resolve_pending_interrupt`` reports pending
    only on a work_id match; otherwise it drops the stale record and reports
    not-pending so the caller handles the idle normally.
    """
    import omnigent.harnesses.goose_native.bridge as goose_bridge

    monkeypatch.setattr(goose_bridge, "bridge_dir_for_session_id", lambda conv: f"dir/{conv}")
    monkeypatch.setattr(goose_bridge, "inject_interrupt", lambda bridge_dir, *, timeout_s: None)

    runner, captured = _make_runner()
    captured["current_work_id"] = "work_A"
    await runner.interrupt("goose-native", "conv_g")  # pending bound to work_A

    # An idle arrives for a NEWER dispatch: the pending is stale and must be
    # dropped, letting the idle be handled as work_B's own outcome.
    resolved, work_id = runner.resolve_pending_interrupt("conv_g", "work_B")
    assert (resolved, work_id) == (False, None)
    assert runner.take_pending_interrupt("conv_g")[0] is False  # stale record dropped

    # A matching dispatch's idle DOES resolve its interrupt.
    captured["current_work_id"] = "work_C"
    await runner.interrupt("goose-native", "conv_h")
    resolved, work_id = runner.resolve_pending_interrupt("conv_h", "work_C")
    assert (resolved, work_id) == (True, "work_C")


@pytest.mark.asyncio
async def test_repeated_interrupt_on_reused_child_gives_new_dispatch_its_cancel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stale pending interrupt must not deny a new dispatch its cancellation.

    Interrupt A and leave its pending record (its launch was reaped before the
    timer fired). Reuse the child for B and interrupt it: B must get its OWN
    pending record and grace timer — the earlier record for A is replaced, not
    dedup-suppressed — so B still has a cancellation fallback and its parent is
    not left waiting indefinitely.
    """
    import asyncio

    import omnigent.harnesses.goose_native.bridge as goose_bridge
    from omnigent.runner.native import interrupt as interrupt_mod

    monkeypatch.setattr(goose_bridge, "bridge_dir_for_session_id", lambda conv: f"dir/{conv}")
    monkeypatch.setattr(goose_bridge, "inject_interrupt", lambda bridge_dir, *, timeout_s: None)
    monkeypatch.setattr(interrupt_mod, "_NATIVE_INTERRUPT_CANCEL_GRACE_S", 0.05)

    runner, captured = _make_runner()
    captured["current_work_id"] = "work_A"
    await runner.interrupt("goose-native", "conv_g")  # A's pending (work_A) lingers
    # The child is reused for dispatch B and interrupted before A's timer fires.
    captured["current_work_id"] = "work_B"
    await runner.interrupt("goose-native", "conv_g")  # must replace A with work_B

    await asyncio.sleep(0.2)
    # B receives its OWN grace-period cancellation (bound to work_B, delivered),
    # rather than being suppressed by A's stale record.
    assert captured["wakes"] == [("conv_g", "cancelled", None)]
    assert captured["superseded"] == []


@pytest.mark.asyncio
async def test_grace_timer_skips_cancel_when_dispatch_unbound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An interrupt with no bound dispatch must not cancel anything on timeout.

    If no work entry existed when the interrupt fired (e.g. a runner restart had
    not recovered it), the timer captures ``None`` and cannot bind. Delivering a
    cancel then could settle a newer send that reused the child, so the timer
    must skip entirely — the restart recovery scan owns unbound children.
    """
    import asyncio

    import omnigent.harnesses.goose_native.bridge as goose_bridge
    from omnigent.runner.native import interrupt as interrupt_mod

    monkeypatch.setattr(goose_bridge, "bridge_dir_for_session_id", lambda conv: f"dir/{conv}")
    monkeypatch.setattr(goose_bridge, "inject_interrupt", lambda bridge_dir, *, timeout_s: None)
    monkeypatch.setattr(interrupt_mod, "_NATIVE_INTERRUPT_CANCEL_GRACE_S", 0.02)

    runner, captured = _make_runner()
    captured["current_work_id"] = None  # no dispatch to bind to
    await runner.interrupt("goose-native", "conv_g")

    await asyncio.sleep(0.1)
    assert captured["wakes"] == [], "an unbound interrupt must deliver no cancel"
    assert captured["superseded"] == []


@pytest.mark.asyncio
async def test_resolved_interrupt_disarms_grace_timer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A terminal edge that consumed the pending interrupt silences the timer."""
    import asyncio

    import omnigent.harnesses.goose_native.bridge as goose_bridge
    from omnigent.runner.native import interrupt as interrupt_mod

    monkeypatch.setattr(goose_bridge, "bridge_dir_for_session_id", lambda conv: f"dir/{conv}")
    monkeypatch.setattr(goose_bridge, "inject_interrupt", lambda bridge_dir, *, timeout_s: None)
    monkeypatch.setattr(interrupt_mod, "_NATIVE_INTERRUPT_CANCEL_GRACE_S", 0.02)

    runner, captured = _make_runner()
    await runner.interrupt("goose-native", "conv_g")
    assert runner.take_pending_interrupt("conv_g")[0] is True

    await asyncio.sleep(0.1)
    assert captured["wakes"] == []


@pytest.mark.asyncio
async def test_pi_interrupt_uses_enqueue_without_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """pi's uniform interrupt uses enqueue_interrupt with no timeout kwarg."""
    import omnigent.harnesses.pi_native.bridge as pi_bridge

    calls: list[Any] = []
    monkeypatch.setattr(pi_bridge, "bridge_dir_for_session_id", lambda conv: f"dir/{conv}")
    monkeypatch.setattr(
        pi_bridge, "enqueue_interrupt", lambda bridge_dir: calls.append(bridge_dir)
    )

    runner, _ = _make_runner()
    resp = await runner.interrupt("pi-native", "conv_p")

    assert isinstance(resp, Response) and resp.status_code == 204
    assert calls == ["dir/conv_p"]


@pytest.mark.asyncio
async def test_uniform_interrupt_bridge_error_returns_503(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A RuntimeError from the bridge inject maps to a 503 with the error code."""
    import json

    import omnigent.harnesses.qwen_native.bridge as qwen_bridge

    def _boom(bridge_dir: Any, *, timeout_s: float) -> None:
        raise RuntimeError("tmux target is not advertised")

    monkeypatch.setattr(qwen_bridge, "bridge_dir_for_session_id", lambda conv: "d")
    monkeypatch.setattr(qwen_bridge, "inject_interrupt", _boom)

    runner, captured = _make_runner()
    resp = await runner.interrupt("qwen-native", "conv_q")

    assert resp is not None and resp.status_code == 503
    body = json.loads(bytes(resp.body))
    assert body["error"] == "qwen_native_interrupt_failed"
    assert body["detail"] == "safe:qwen-native interrupt"
    # No parent wake on failure.
    assert captured["wakes"] == []


@pytest.mark.asyncio
async def test_uniform_stop_kills_tears_down_and_goes_idle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A uniform stop kills the bridge, publishes idle, and wakes the parent."""
    import omnigent.harnesses.cursor_native.bridge as cursor_bridge

    killed: list[Any] = []
    monkeypatch.setattr(cursor_bridge, "bridge_dir_for_session_id", lambda conv: f"dir/{conv}")
    monkeypatch.setattr(
        cursor_bridge,
        "kill_session",
        lambda bridge_dir, *, timeout_s: killed.append((bridge_dir, timeout_s)),
    )

    runner, captured = _make_runner()
    # A stop that follows an unresolved interrupt settles it: the kill is
    # confirmed, so no grace-timer cancel may fire later.
    runner._pending_interrupts["conv_c"] = 0.0
    resp = await runner.stop("cursor-native", "conv_c")

    assert isinstance(resp, Response) and resp.status_code == 204
    assert runner.take_pending_interrupt("conv_c")[0] is False
    assert killed == [("dir/conv_c", 1.0)]
    idle = [e for _, e in captured["published"] if e.get("status") == "idle"]
    assert idle == [{"type": "session.status", "status": "idle"}]
    assert captured["wakes"] == [("conv_c", "cancelled", None)]
    assert captured["wake_calls"][-1]["confirmed_cancellation"] is True


@pytest.mark.asyncio
async def test_uniform_stop_kill_failure_returns_503_without_idle(
    monkeypatch: pytest.MonkeyPatch,
    register_parked_forwarder: Callable[[str], asyncio.Task[None]],
) -> None:
    """A failed kill returns 503 without idle (no lie to the UI) and keeps the forwarder."""
    import json

    import omnigent.harnesses.hermes_native.bridge as hermes_bridge

    def _boom(bridge_dir: Any, *, timeout_s: float) -> None:
        raise RuntimeError("tmux target is not advertised")

    monkeypatch.setattr(hermes_bridge, "bridge_dir_for_session_id", lambda conv: "d")
    monkeypatch.setattr(hermes_bridge, "kill_session", _boom)

    runner, captured = _make_runner()
    forwarder = register_parked_forwarder("conv_h")
    resp = await runner.stop("hermes-native", "conv_h")

    assert resp is not None and resp.status_code == 503
    assert json.loads(bytes(resp.body))["error"] == "hermes_native_stop_failed"
    assert [e for _, e in captured["published"] if e.get("status") == "idle"] == []
    # The pane may still be running, so its forwarder must keep mirroring.
    assert not forwarder.done()
    assert orchestration._AUTO_FORWARDER_TASKS["conv_h"] is forwarder


@pytest.mark.asyncio
async def test_codex_and_pi_stop_route_to_interrupt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """codex/pi have no distinct stop — stop() routes to their interrupt handler."""
    import omnigent.harnesses.pi_native.bridge as pi_bridge

    calls: list[str] = []
    monkeypatch.setattr(pi_bridge, "bridge_dir_for_session_id", lambda conv: conv)
    monkeypatch.setattr(
        pi_bridge, "enqueue_interrupt", lambda bridge_dir: calls.append(bridge_dir)
    )

    runner, _ = _make_runner()
    resp = await runner.stop("pi-native", "conv_p")

    assert isinstance(resp, Response) and resp.status_code == 204
    # The interrupt path ran (enqueue_interrupt), not a kill_session.
    assert calls == ["conv_p"]


@pytest.mark.asyncio
async def test_codex_interrupt_defers_to_the_runner_turn_before_codex_has_a_thread() -> None:
    """
    Before Codex has a thread, interrupt hands Stop back to the runner's turn.

    A message held while Codex starts lives in the runner's in-process turn, so
    ``None`` lets the caller cancel that turn instead of answering 204 for nothing.
    """
    runner, _ = _make_runner()  # default codex_bridge_state returns None
    assert await runner.interrupt("codex-native", "conv_cx") is None


@pytest.mark.parametrize("mcp_starting", [False, True], ids=["idle-thread", "mcp-unreachable"])
@pytest.mark.asyncio
async def test_codex_interrupt_defers_to_the_runner_turn_while_codex_runs_no_turn(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    mcp_starting: bool,
) -> None:
    """
    With a thread but no Codex turn, interrupt hands Stop back to the runner's turn.

    A message not yet submitted is the runner's to cancel. A pending MCP startup
    is still cancelled locally first, and an app-server that cannot be reached yet
    does not turn the Stop into a failure. No parent wake is deferred: no Codex turn
    was interrupted for one to wait on.
    """
    from omnigent.harnesses.codex_native import app_server as codex_native_app_server
    from omnigent.harnesses.codex_native import bridge as codex_native_bridge

    state = codex_native_bridge.CodexNativeBridgeState(
        session_id="conv_cx",
        socket_path="ws://127.0.0.1:43215",
        thread_id="thread_cx",
        codex_home=str(tmp_path / "codex-home"),
        active_turn_id=None,
    )
    codex_native_bridge.write_bridge_state(tmp_path, state)
    if mcp_starting:
        codex_native_bridge.update_mcp_server_startup(tmp_path, "storage-console", "starting")
    connects: list[str] = []

    class _UnreachableAppServer:
        async def connect(self) -> None:
            connects.append("connect")
            raise ConnectionRefusedError(111, "Connect call failed")

        async def close(self) -> None:
            return None

    monkeypatch.setattr(
        codex_native_app_server, "client_for_transport", lambda *_a, **_kw: _UnreachableAppServer()
    )

    async def _bridge_state(conv_id: str, *, action: str, **_kw: Any) -> tuple[Any, Path]:
        return state, tmp_path

    runner, _ = _make_runner(
        codex_bridge_state_for_session=_bridge_state,
        server_client=SimpleNamespace(post=AsyncMock()),
    )

    assert await runner.interrupt("codex-native", "conv_cx") is None
    assert runner._pending_interrupts == {}
    assert connects == (["connect"] if mcp_starting else [])
    if mcp_starting:
        assert codex_native_bridge.read_mcp_startup(tmp_path) == {
            "storage-console": {"status": "cancelled", "error": None}
        }


@pytest.mark.asyncio
async def test_claude_stop_is_idempotent_without_advertised_tmux(
    monkeypatch: pytest.MonkeyPatch,
    register_parked_forwarder: Callable[[str], asyncio.Task[None]],
) -> None:
    """An already-absent Claude pane still completes stop teardown, forwarder included."""
    import omnigent.harnesses.claude_native.bridge as claude_bridge
    from omnigent.runner.native import interrupt as interrupt_mod

    async def _fake_bridge_id(*, server_client: Any, session_id: str) -> str:
        del server_client, session_id
        return "bridge123"

    def _absent(bridge_dir: Any, *, timeout_s: float) -> None:
        del bridge_dir, timeout_s
        raise claude_bridge.TmuxSessionNotAdvertised("not advertised")

    monkeypatch.setattr(interrupt_mod, "_claude_native_bridge_id_for_session", _fake_bridge_id)
    monkeypatch.setattr(claude_bridge, "bridge_dir_for_bridge_id", lambda bridge_id: bridge_id)
    monkeypatch.setattr(claude_bridge, "kill_session", _absent)

    runner, captured = _make_runner()
    forwarder = register_parked_forwarder("conv_cn")
    resp = await runner.stop("claude-native", "conv_cn")

    assert isinstance(resp, Response) and resp.status_code == 204
    assert captured["wakes"] == [("conv_cn", "cancelled", None)]
    assert captured["wake_calls"][-1]["confirmed_cancellation"] is True
    assert forwarder.cancelled()
    assert "conv_cn" not in orchestration._AUTO_FORWARDER_TASKS


@pytest.mark.asyncio
async def test_claude_stop_kill_failure_returns_503_without_idle(
    monkeypatch: pytest.MonkeyPatch,
    register_parked_forwarder: Callable[[str], asyncio.Task[None]],
) -> None:
    """A Claude kill ``RuntimeError`` is 503 and keeps the forwarder; only
    ``TmuxSessionNotAdvertised`` is 204."""
    import json

    import omnigent.harnesses.claude_native.bridge as claude_bridge
    from omnigent.runner.native import interrupt as interrupt_mod

    async def _fake_bridge_id(*, server_client: Any, session_id: str) -> str:
        del server_client, session_id
        return "bridge123"

    def _boom(bridge_dir: Any, *, timeout_s: float) -> None:
        del bridge_dir, timeout_s
        raise RuntimeError("tmux kill-session failed: connection refused")

    monkeypatch.setattr(interrupt_mod, "_claude_native_bridge_id_for_session", _fake_bridge_id)
    monkeypatch.setattr(claude_bridge, "bridge_dir_for_bridge_id", lambda bridge_id: bridge_id)
    monkeypatch.setattr(claude_bridge, "kill_session", _boom)

    runner, captured = _make_runner()
    forwarder = register_parked_forwarder("conv_cn")
    resp = await runner.stop("claude-native", "conv_cn")

    assert resp is not None and resp.status_code == 503
    assert json.loads(bytes(resp.body))["error"] == "claude_native_stop_failed"
    assert captured["wakes"] == []
    assert [e for _, e in captured["published"] if e.get("status") == "idle"] == []
    # The pane may still be running, so its forwarder must keep mirroring.
    assert not forwarder.done()
    assert orchestration._AUTO_FORWARDER_TASKS["conv_cn"] is forwarder


@pytest.mark.asyncio
async def test_claude_interrupt_resolves_bridge_id_and_injects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """claude interrupt resolves the bridge id and injects, deferring the wake."""
    import omnigent.harnesses.claude_native.bridge as claude_bridge
    from omnigent.runner.native import interrupt as interrupt_mod

    async def _fake_bridge_id(*, server_client: Any, session_id: str) -> str:
        return f"bid-{session_id}"

    injected: list[Any] = []
    monkeypatch.setattr(interrupt_mod, "_claude_native_bridge_id_for_session", _fake_bridge_id)
    monkeypatch.setattr(claude_bridge, "bridge_dir_for_bridge_id", lambda bid: f"dir/{bid}")
    monkeypatch.setattr(
        claude_bridge,
        "inject_interrupt",
        lambda bridge_dir, *, timeout_s: injected.append((bridge_dir, timeout_s)),
    )

    runner, captured = _make_runner()
    resp = await runner.interrupt("claude-native", "conv_cl")

    assert isinstance(resp, Response) and resp.status_code == 204
    assert injected == [("dir/bid-conv_cl", 1.0)]
    # No optimistic 'cancelled': the outcome is unknown until an edge lands.
    assert captured["wakes"] == []
    assert runner.take_pending_interrupt("conv_cl")[0] is True


@pytest.mark.parametrize("agent_key", ["claude", *interrupt_mod._UNIFORM_STOP])
@pytest.mark.asyncio
async def test_stop_cancels_registered_transcript_forwarder(
    monkeypatch: pytest.MonkeyPatch,
    agent_key: str,
    register_parked_forwarder: Callable[[str], asyncio.Task[None]],
) -> None:
    """Every stop handler releases the session's forwarder task, not just the uniform ones."""
    import importlib

    session_id = f"conv_stop_{agent_key}"
    if agent_key == "claude":
        import omnigent.harnesses.claude_native.bridge as claude_bridge

        async def _fake_bridge_id(*, server_client: Any, session_id: str) -> str:
            del server_client
            return session_id

        monkeypatch.setattr(interrupt_mod, "_claude_native_bridge_id_for_session", _fake_bridge_id)
        monkeypatch.setattr(claude_bridge, "bridge_dir_for_bridge_id", lambda bridge_id: bridge_id)
        monkeypatch.setattr(claude_bridge, "kill_session", lambda bridge_dir, *, timeout_s: None)
    else:
        module = importlib.import_module(interrupt_mod._UNIFORM_STOP[agent_key].module)
        monkeypatch.setattr(module, "bridge_dir_for_session_id", lambda conv: conv)
        monkeypatch.setattr(module, "kill_session", lambda bridge_dir, *, timeout_s: None)

    task = register_parked_forwarder(session_id)
    runner, _ = _make_runner()
    resp = await runner.stop(f"{agent_key}-native", session_id)

    assert isinstance(resp, Response) and resp.status_code == 204
    assert task.cancelled(), (
        f"{agent_key}-native stop returned 204 but left forwarder task "
        f"{task.get_name()} running; it would keep polling until the runner exits"
    )
    assert session_id not in orchestration._AUTO_FORWARDER_TASKS


@pytest.mark.asyncio
async def test_confirm_native_stop_confirms_an_idle_agy_without_cancelling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An idle agy with no turn in flight stops at once, without waiting for a RUNNING cascade."""
    isolate_native_bridge_roots(tmp_path, monkeypatch)
    _seed_agy_bridge(antigravity_bridge.bridge_dir_for_bridge_id("conv_agy"))
    methods = _install_agy_rpc(monkeypatch, outcome="idle")
    client = SimpleNamespace(get=AsyncMock(return_value=httpx.Response(200, json={"labels": {}})))
    runner, _ = _make_runner(server_client=client, has_live_turn=lambda _id: False)
    began = time.monotonic()
    response = await runner.confirm_native_stop("antigravity-native", "conv_agy", began=began)
    assert response is not None
    assert response.status_code == 200
    assert time.monotonic() - began < 1.0
    assert "CancelCascadeInvocation" not in methods


@pytest.mark.asyncio
async def test_timed_out_runner_cancel_fences_executor_delivery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Runner cancellation and executor delivery share the same bridge fence."""
    import threading

    import omnigent.inner.antigravity_native_executor as executor_mod
    from omnigent.harnesses.antigravity_native import interrupt, rpc

    isolate_native_bridge_roots(tmp_path, monkeypatch)
    bridge_dir = antigravity_bridge.bridge_dir_for_bridge_id("conv_agy")
    _seed_agy_bridge(bridge_dir)
    monkeypatch.setattr(interrupt_mod, "_ANTIGRAVITY_INTERRUPT_DEADLINE_S", 0.2)
    monkeypatch.setattr(interrupt, "resolve_language_server_port", lambda *_a, **_k: 52548)
    entered = threading.Event()
    release = threading.Event()
    typed: list[str] = []

    def inject(
        bridge_dir: Path,
        *,
        content: str,
        stop: threading.Event,
        fence_budget: antigravity_bridge.AgyFenceWaitBudget,
    ) -> None:
        antigravity_bridge._fenced_type_into_agy(
            bridge_dir,
            "socket",
            "send-keys",
            content,
            stop=stop,
            fence_budget=fence_budget,
        )

    monkeypatch.setattr(executor_mod, "inject_user_message_via_tui", inject)
    monkeypatch.setattr(
        antigravity_bridge, "_type_into_agy", lambda _b, _s, *_args: typed.append(_args[-1])
    )

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/CancelCascadeInvocation"):
            entered.set()
            assert release.wait(5)
            return httpx.Response(200, json={})
        return httpx.Response(
            200,
            json={
                "trajectorySummaries": {
                    "cascade-1": {
                        "status": "CASCADE_RUN_STATUS_RUNNING",
                        "trajectoryType": "CORTEX_TRAJECTORY_TYPE_CASCADE",
                        "lastUserInputTime": "2026-06-01T12:00:00Z",
                    }
                }
            },
        )

    monkeypatch.setattr(rpc, "_HTTP_TRANSPORT", httpx.MockTransport(handle))
    monkeypatch.setattr(rpc, "_csrf_token_for_port", lambda _port: "test-token")
    runner, _ = _make_runner(
        server_client=SimpleNamespace(),
        has_live_turn=lambda _id: False,
        cached_bridge_dir=lambda _id: bridge_dir,
    )
    executor = executor_mod.AntigravityNativeExecutor(bridge_dir=bridge_dir)
    later: asyncio.Task[Any] | None = None
    try:
        stopping = asyncio.create_task(runner.interrupt("antigravity-native", "conv_agy"))
        assert await asyncio.to_thread(entered.wait, 5)
        response = await asyncio.wait_for(stopping, 2)
        assert response is not None and response.status_code == 503
        later = asyncio.create_task(executor._deliver("later", stop=threading.Event()))
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(asyncio.shield(later), timeout=0.1)
        assert not typed
        assert not later.done()
    finally:
        release.set()
        if later is not None:
            await asyncio.wait_for(later, 5)
    assert typed == ["later"]
