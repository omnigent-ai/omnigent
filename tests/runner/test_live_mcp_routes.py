"""Route tests for the runner's live MCP endpoints (``omnigent/runner/live_mcp_routes.py``)."""

from __future__ import annotations

import asyncio
import json
import threading
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from omnigent.runner import create_runner_app
from omnigent.runner.live_mcp_routes import register_live_mcp_routes
from omnigent.runner.mcp_manager import RunnerMcpManager
from omnigent.runner.resource_registry import SessionResourceRegistry
from omnigent.runtime.harnesses.process_manager import NoLiveHarnessError
from omnigent.spec.types import AgentSpec, MCPServerConfig
from tests.runner.conftest import _FakeProcessManager, _runner_client, _ScriptedHarnessClient
from tests.runner.helpers import NullServerClient

pytestmark = pytest.mark.asyncio

SESSION = "conv_live"
STATUS = f"/v1/sessions/{SESSION}/live-mcp-servers"
RECONNECT = f"{STATUS}/reconnect"
AGENT_SERVERS = [{"name": "docs", "status": "failed", "error": "ConnectError: refused"}]


class _HarnessClient:
    def __init__(self, response: httpx.Response | None = None, error: Exception | None = None):
        self.response = response or httpx.Response(200, json={"running": True, "servers": []})
        self.error = error
        self.calls: list[tuple[str, str, Any]] = []

    async def _answer(self) -> httpx.Response:
        if self.error is not None:
            raise self.error
        return self.response

    async def get(self, url: str, *, timeout: float) -> httpx.Response:
        self.calls.append(("GET", url, None))
        return await self._answer()

    async def post(self, url: str, *, json: Any, timeout: float) -> httpx.Response:
        self.calls.append(("POST", url, json))
        return await self._answer()


class _ProcessManager:
    def __init__(self, client: _HarnessClient | None = None, error: Exception | None = None):
        self.client = client
        self.error = error
        self.requests: list[tuple[str, str]] = []

    async def get_client(self, session_id: str, harness: str) -> _HarnessClient:
        self.requests.append((session_id, harness))
        if self.error is not None:
            raise self.error
        if self.client is None:
            raise NoLiveHarnessError("no live harness")
        return self.client


async def _call(manager: _ProcessManager | None, method: str, path: str, **kwargs: Any):
    app = FastAPI()
    register_live_mcp_routes(
        app,
        process_manager=manager,  # type: ignore[arg-type]
        agent_mcp_servers=lambda session_id: AGENT_SERVERS if session_id == SESSION else [],
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://runner") as client:
        return await client.request(method, path, **kwargs)


async def test_live_mcp_routes_forward_only_to_a_running_harness() -> None:
    statuses = {"running": True, "servers": [{"name": "search", "status": "failed"}]}
    harness = _HarnessClient(httpx.Response(200, json=statuses))
    manager = _ProcessManager(harness)

    response = await _call(manager, "GET", STATUS)
    assert response.status_code == 200
    assert response.json() == {**statuses, "agent_servers": AGENT_SERVERS}
    response = await _call(manager, "POST", RECONNECT, json={"name": "search"})
    assert (response.status_code, response.json()) == (
        200,
        {**statuses, "agent_servers": AGENT_SERVERS},
    )
    assert harness.calls == [
        ("GET", f"/v1/sessions/{SESSION}/mcp-status", None),
        ("POST", f"/v1/sessions/{SESSION}/mcp-reconnect", {"name": "search"}),
    ]
    # "any" reuses whatever harness is live and never spawns one.
    assert manager.requests == [(SESSION, "any"), (SESSION, "any")]

    # Harness error statuses pass through for the server to map.
    harness.response = httpx.Response(404, json={"error": "mcp_server_unknown"})
    response = await _call(manager, "POST", RECONNECT, json={"name": "gone"})
    assert (response.status_code, response.json()) == (
        404,
        {"error": "mcp_server_unknown", "agent_servers": AGENT_SERVERS},
    )
    # A harness without live MCP control still reports the agent servers the runner holds.
    harness.response = httpx.Response(404, json={"error": "unsupported"})
    response = await _call(manager, "GET", STATUS)
    assert (response.status_code, response.json()) == (
        404,
        {"error": "unsupported", "agent_servers": AGENT_SERVERS},
    )
    harness.response = httpx.Response(204)
    response = await _call(manager, "GET", STATUS)
    assert (response.status_code, response.content) == (204, b"")


@pytest.mark.parametrize(
    "manager",
    [None, _ProcessManager(), _ProcessManager(error=RuntimeError("shutting down"))],
    ids=["no-manager", "no-live-harness", "manager-unavailable"],
)
async def test_live_mcp_routes_without_a_running_harness(manager: _ProcessManager | None) -> None:
    response = await _call(manager, "GET", STATUS)
    assert (response.status_code, response.json()) == (
        200,
        {"running": False, "servers": [], "agent_servers": AGENT_SERVERS},
    )
    response = await _call(manager, "POST", RECONNECT, json={"name": "search"})
    assert (response.status_code, response.json()) == (409, {"error": "harness_not_running"})


@pytest.mark.parametrize("body", [None, {}, {"name": "  "}, {"name": 3}, ["search"]])
async def test_live_mcp_reconnect_requires_a_server_name(body: Any) -> None:
    harness = _HarnessClient()
    kwargs: dict[str, Any] = {"content": b"not json"} if body is None else {"json": body}
    response = await _call(_ProcessManager(harness), "POST", RECONNECT, **kwargs)
    assert response.status_code == 400
    assert response.json()["error"] == "invalid_request"
    assert harness.calls == []


@pytest.mark.parametrize(
    ("error", "status_code", "code"),
    [
        (httpx.ReadTimeout("slow"), 504, "harness_timeout"),
        (httpx.ConnectError("refused"), 502, "harness_unreachable"),
    ],
)
async def test_live_mcp_routes_report_harness_transport_failures(
    error: Exception, status_code: int, code: str
) -> None:
    manager = _ProcessManager(_HarnessClient(error=error))
    for method, path, kwargs in (
        ("GET", STATUS, {}),
        ("POST", RECONNECT, {"json": {"name": "search"}}),
    ):
        response = await _call(manager, method, path, **kwargs)
        assert response.status_code == status_code
        assert response.json()["error"] == code
        assert response.json()["agent_servers"] == AGENT_SERVERS


class _UnsupportedStatusHarness(_ScriptedHarnessClient):
    """A running SDK harness whose scaffold has no live MCP control."""

    async def get(self, url: str, *, timeout: float) -> httpx.Response:
        return httpx.Response(404, json={"error": "unsupported"})


async def test_runner_reports_the_agent_server_it_could_not_connect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _UnreachableConnection:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        async def connect(self) -> list[Any]:
            raise ExceptionGroup(
                "unhandled errors in a TaskGroup",
                [httpx.ConnectError("All connection attempts failed")],
            )

        async def close(self) -> None:
            pass

    monkeypatch.setattr("omnigent.runner.mcp_manager.McpServerConnection", _UnreachableConnection)
    spec = AgentSpec(
        spec_version=1,
        name="kb-agent",
        mcp_servers=[
            MCPServerConfig(name="kb", transport="http", url="https://kb.example.com/mcp")
        ],
    )

    async def resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        return spec

    mcp_manager = RunnerMcpManager()
    app = create_runner_app(
        process_manager=_FakeProcessManager(_UnsupportedStatusHarness([])),  # type: ignore[arg-type]
        spec_resolver=resolver,
        server_client=NullServerClient(),  # type: ignore[arg-type]
        resource_registry=SessionResourceRegistry(terminal_registry=None),
        mcp_manager=mcp_manager,
    )
    try:
        async with _runner_client(app) as client:
            initialized = await client.post(
                "/v1/sessions", json={"session_id": SESSION, "agent_id": "agent_kb"}
            )
            assert initialized.status_code == 201, initialized.text
            untried = await client.get(STATUS)
            listed = await client.post(
                f"/v1/sessions/{SESSION}/mcp/execute", json={"method": "tools/list"}
            )
            assert listed.status_code == 200, listed.text
            assert listed.json()["result"]["tool_names"] == []
            reported = await client.get(STATUS)
    finally:
        await mcp_manager.shutdown()

    assert (reported.status_code, reported.json()) == (
        404,
        {
            "error": "unsupported",
            "agent_servers": [
                {
                    "name": "kb",
                    "status": "failed",
                    "error": "ConnectError: All connection attempts failed",
                }
            ],
        },
    )
    assert (untried.status_code, untried.json()) == (
        404,
        {"error": "unsupported", "agent_servers": []},
    )


class _Pane:
    def __init__(self, alive: bool) -> None:
        self.alive = alive

    async def is_alive(self) -> bool:
        return self.alive


class _TerminalRegistry:
    def __init__(self, pane: _Pane | None) -> None:
        self.pane = pane
        self.lookups: list[tuple[str, str, str]] = []

    def get(self, session_id: str, name: str, role: str) -> _Pane | None:
        self.lookups.append((session_id, name, role))
        return self.pane


class _ClaudeCode:
    """Stands in for the pane's Claude Code: records typed commands and saved choices."""

    def __init__(self, replies: dict[str, str | BaseException | None]) -> None:
        self.replies = replies
        self.disabled: set[str] | None = set()
        # Commands whose choice is saved without a recorded reply, as mid-turn.
        self.applied_silently: set[str] = set()
        self.typed: list[str] = []

    def run(self, bridge_dir: Any, action: str, name: str, **_kwargs: Any) -> Any:
        from omnigent.harnesses.claude_native.mcp_controls import (
            McpCommandReply,
            McpCommandUnconfirmed,
        )

        self.typed.append(f"/mcp {action} {name}")
        reply = self.replies.get(f"{action} {name}")
        if isinstance(reply, BaseException):
            raise reply
        if action != "reconnect" and self.disabled is not None and reply is not None:
            if "disabled" in reply:
                self.disabled.add(name)
            elif "enabled" in reply:
                self.disabled.discard(name)
        if reply is None:
            if f"{action} {name}" in self.applied_silently and self.disabled is not None:
                (self.disabled.add if action == "disable" else self.disabled.discard)(name)
            raise McpCommandUnconfirmed("no reply")
        return McpCommandReply(reply)

    def read_disabled(self, _bridge_dir: Any) -> frozenset[str] | None:
        return None if self.disabled is None else frozenset(self.disabled)


def _claude_native_controls(
    monkeypatch: pytest.MonkeyPatch,
    claude: _ClaudeCode,
    *,
    pane: _Pane | None,
    pane_status: dict[str, str] | None = None,
    harness: str = "claude-native",
) -> tuple[Any, _TerminalRegistry]:
    from collections.abc import AsyncIterator
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    from omnigent.runner import claude_native_mcp_controls as controls_module

    async def bridge_id(**_kwargs: Any) -> str:
        return "bridge-a"

    monkeypatch.setattr(controls_module, "_claude_native_bridge_id_for_session", bridge_id)
    monkeypatch.setattr(
        controls_module, "_readvertise_live_claude_tmux_target", lambda *_a, **_k: None
    )
    monkeypatch.setattr(controls_module, "run_mcp_command", claude.run)
    monkeypatch.setattr(controls_module, "read_disabled_mcp_servers", claude.read_disabled)
    registry = _TerminalRegistry(pane)

    @asynccontextmanager
    async def admit_input(_session_id: str) -> AsyncIterator[bool]:
        # Route-only tests do not create the runner's message queue.
        yield True

    controls = controls_module.ClaudeNativeMcpControls(
        session_harness_name=lambda _session: harness,
        native_pane_status=pane_status if pane_status is not None else {},
        resource_registry=SimpleNamespace(
            terminal_registry=registry,
            session_activity_epoch=lambda _session: 0,
            session_turn_is_active=lambda _session: False,
        ),  # type: ignore[arg-type]
        server_client=None,  # type: ignore[arg-type]
        admit_input=admit_input,
    )
    return controls, registry


async def _call_native(controls: Any, method: str, path: str, **kwargs: Any) -> httpx.Response:
    app = FastAPI()
    # A claude-native session never reaches the harness process manager.
    register_live_mcp_routes(app, process_manager=_ProcessManager(), claude_native=controls)  # type: ignore[arg-type]
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://runner") as client:
        return await client.request(method, path, **kwargs)


ENABLED = f"{STATUS}/enabled"


@pytest.mark.parametrize(
    "names",
    [
        [f"server-{index}" for index in range(101)],
        ["x" * 17000],
        ["é" * 9000],
        ["\x01" * 4000],
    ],
    ids=["too-many-servers", "oversized-name", "utf8-bytes", "json-escaped-bytes"],
)
async def test_claude_native_rejects_oversized_saved_inventory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, names: list[str]
) -> None:
    from omnigent.harnesses.claude_native import mcp_controls
    from omnigent.runner import claude_native_mcp_controls as controls_module

    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir(mode=0o700)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", tmp_path)
    mcp_controls.record_mcp_launch_context(
        bridge_dir,
        cwd=workspace,
        env={"HOME": str(tmp_path), "CLAUDE_CONFIG_DIR": str(config_dir)},
    )
    (config_dir / ".claude.json").write_text(
        json.dumps({"projects": {str(workspace.resolve()): {"disabledMcpServers": names}}})
    )
    claude = _ClaudeCode({"enable docs": 'MCP server "docs" enabled'})
    controls, _ = _claude_native_controls(monkeypatch, claude, pane=_Pane(True))
    monkeypatch.setattr(
        controls_module, "read_disabled_mcp_servers", mcp_controls.read_disabled_mcp_servers
    )

    async def live_bridge(_session_id: str) -> Path:
        return bridge_dir

    monkeypatch.setattr(controls, "_live_bridge_dir", live_bridge)
    status = await _call_native(controls, "GET", STATUS)
    assert status.status_code == 413, status.text
    assert status.json()["error"] == "mcp_inventory_too_large"
    assert "limit" in status.json()["detail"].lower()
    enabled = await _call_native(controls, "POST", ENABLED, json={"name": "docs", "enabled": True})
    assert enabled.status_code == 413, enabled.text
    assert enabled.json()["error"] == "mcp_inventory_too_large"
    assert claude.typed == []


async def test_claude_native_inventory_limit_does_not_drop_or_remember_overflow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    claude = _ClaudeCode({})
    claude.disabled = {f"server-{index}" for index in range(100)}
    controls, _ = _claude_native_controls(monkeypatch, claude, pane=_Pane(True))
    full = await _call_native(controls, "GET", STATUS)
    assert full.status_code == 200, full.text
    assert {server["name"] for server in full.json()["servers"]} == claude.disabled

    claude.disabled = {"another"}
    overflow = await _call_native(controls, "GET", STATUS)
    assert overflow.status_code == 413
    assert overflow.json()["error"] == "mcp_inventory_too_large"
    claude.disabled = {"server-0"}
    recovered = await _call_native(controls, "GET", STATUS)
    assert recovered.status_code == 200, recovered.text
    assert len(recovered.json()["servers"]) == 100
    assert "another" not in {server["name"] for server in recovered.json()["servers"]}


async def test_claude_native_rejects_oversized_reconnect_reply(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    claude = _ClaudeCode({"reconnect docs": "x" * 17000})
    controls, _ = _claude_native_controls(monkeypatch, claude, pane=_Pane(True))
    response = await _call_native(controls, "POST", RECONNECT, json={"name": "docs"})
    assert response.status_code == 413
    assert response.json()["error"] == "mcp_inventory_too_large"
    status = await _call_native(controls, "GET", STATUS)
    assert status.json()["servers"] == []


async def test_claude_native_disable_and_enable_run_claude_codes_own_mcp_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    claude = _ClaudeCode(
        {
            "disable docs": 'MCP server "docs" disabled',
            "enable docs": 'MCP server "docs" enabled',
        }
    )
    controls, _registry = _claude_native_controls(monkeypatch, claude, pane=_Pane(alive=True))

    status = await _call_native(controls, "GET", STATUS)
    assert status.json() == {"running": True, "partial": True, "can_toggle": True, "servers": []}

    disabled = await _call_native(
        controls, "POST", ENABLED, json={"name": "docs", "enabled": False}
    )
    assert disabled.status_code == 200, disabled.text
    assert disabled.json()["servers"] == [{"name": "docs", "status": "disabled"}]
    assert (await _call_native(controls, "GET", STATUS)).json()["servers"] == [
        {"name": "docs", "status": "disabled"}
    ]

    # The host inventory omits project servers, so a re-enabled one stays listed.
    enabled = await _call_native(controls, "POST", ENABLED, json={"name": "docs", "enabled": True})
    assert enabled.status_code == 200, enabled.text
    assert enabled.json()["servers"] == [{"name": "docs", "status": "enabled"}]
    assert (await _call_native(controls, "GET", STATUS)).json()["servers"] == [
        {"name": "docs", "status": "enabled"}
    ]
    assert claude.typed == ["/mcp disable docs", "/mcp enable docs"]


async def test_claude_native_controls_never_start_or_interrupt_claude(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    claude = _ClaudeCode({"disable docs": 'MCP server "docs" disabled'})
    for pane in (None, _Pane(alive=False)):
        controls, _registry = _claude_native_controls(monkeypatch, claude, pane=pane)
        status = await _call_native(controls, "GET", STATUS)
        assert status.json() == {"running": False, "servers": []}
        for path, body in (
            (ENABLED, {"name": "docs", "enabled": False}),
            (RECONNECT, {"name": "docs"}),
        ):
            response = await _call_native(controls, "POST", path, json=body)
            assert (response.status_code, response.json()) == (
                409,
                {"error": "harness_not_running"},
            )

    for busy in ("running", "waiting"):
        controls, _registry = _claude_native_controls(
            monkeypatch, claude, pane=_Pane(alive=True), pane_status={SESSION: busy}
        )
        response = await _call_native(
            controls, "POST", ENABLED, json={"name": "docs", "enabled": False}
        )
        assert response.status_code == 409
        assert response.json()["error"] == "harness_busy"
        assert "idle" in response.json()["detail"]
    assert claude.typed == []


async def test_claude_native_reconnect_reports_claude_codes_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    claude = _ClaudeCode(
        {
            "reconnect docs": "Successfully reconnected to docs",
            "reconnect search": "search requires authentication. Use /mcp to authenticate.",
            "reconnect gone": 'MCP server "gone" not found',
            "reconnect slow": None,
        }
    )
    claude.disabled = {"other"}
    controls, _registry = _claude_native_controls(monkeypatch, claude, pane=_Pane(alive=True))

    reconnected = await _call_native(controls, "POST", RECONNECT, json={"name": "docs"})
    assert reconnected.status_code == 200
    assert "reconnect_error" not in reconnected.json()
    assert reconnected.json()["servers"] == [
        {"name": "docs", "status": "enabled"},
        {"name": "other", "status": "disabled"},
    ]

    refused = await _call_native(controls, "POST", RECONNECT, json={"name": "search"})
    assert refused.status_code == 200
    assert refused.json()["reconnect_error"] == (
        "search requires authentication. Use /mcp to authenticate."
    )
    unknown = await _call_native(controls, "POST", RECONNECT, json={"name": "gone"})
    assert (unknown.status_code, unknown.json()) == (404, {"error": "mcp_server_unknown"})
    unconfirmed = await _call_native(controls, "POST", RECONNECT, json={"name": "slow"})
    assert (unconfirmed.status_code, unconfirmed.json()["error"]) == (504, "mcp_reconnect_timeout")


async def test_cancelled_reconnect_finishes_before_the_next_reconnect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.harnesses.claude_native import mcp_controls
    from omnigent.runner import claude_native_mcp_controls as controls_module

    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    transcript = tmp_path / "session.jsonl"
    transcript.touch()
    (bridge_dir / "state.json").write_text(json.dumps({"transcript_path": str(transcript)}))
    first_entered = threading.Event()
    release_first = threading.Event()
    first_recorded = threading.Event()
    second_entered = threading.Event()
    calls_lock = threading.Lock()
    calls = 0

    def inject(_bridge_dir: Path, **kwargs: Any) -> None:
        nonlocal calls
        assert kwargs["command"] == "/mcp reconnect docs"
        with calls_lock:
            calls += 1
            attempt = calls
        if attempt == 1:
            first_entered.set()
            assert release_first.wait(5)
        else:
            second_entered.set()
            assert first_recorded.wait(5)
        records = [
            {
                "type": "system",
                "content": "<command-name>/mcp</command-name>"
                "<command-args>reconnect docs</command-args>",
            },
            {
                "type": "system",
                "content": f"<local-command-stdout>reply {attempt}</local-command-stdout>",
            },
        ]
        with transcript.open("a", encoding="utf-8") as handle:
            handle.writelines(json.dumps(record) + "\n" for record in records)
        if attempt == 1:
            first_recorded.set()

    async def live_bridge(_session_id: str) -> Path:
        return bridge_dir

    controls, _registry = _claude_native_controls(monkeypatch, _ClaudeCode({}), pane=_Pane(True))
    monkeypatch.setattr(controls, "_live_bridge_dir", live_bridge)
    monkeypatch.setattr(controls_module, "run_mcp_command", mcp_controls.run_mcp_command)
    # Control transcript ordering without launching a terminal.
    monkeypatch.setattr(mcp_controls, "inject_slash_command", inject)
    first = asyncio.create_task(_call_native(controls, "POST", RECONNECT, json={"name": "docs"}))
    second = None
    try:
        assert await asyncio.to_thread(first_entered.wait, 5)
        first.cancel()
        second = asyncio.create_task(
            _call_native(controls, "POST", RECONNECT, json={"name": "docs"})
        )
        # The second injector runs early only if cancellation releases the session lock.
        await asyncio.to_thread(second_entered.wait, 1)
        release_first.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(first, 5)
        response = await asyncio.wait_for(second, 5)
        assert response.status_code == 200
        assert response.json()["reconnect_error"] == "reply 2"
        assert calls == 2
    finally:
        release_first.set()
        first_recorded.set()
        await asyncio.gather(first, *(task for task in (second,) if task), return_exceptions=True)


async def test_claude_native_toggle_refuses_when_a_turn_starts_during_config_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import uuid
    from unittest.mock import AsyncMock

    from omnigent.harnesses.claude_native.mcp_controls import McpCommandReply
    from omnigent.runner import app as runner_app
    from omnigent.runner import claude_native_mcp_controls as controls_module
    from tests.runner.conftest import _build_app_for_spec, _runner_client
    from tests.runner.native_helpers import _harness_spec

    reading = threading.Event()
    resume_read = threading.Event()
    injected: list[str] = []
    turn_started = asyncio.Event()

    def read_choices(_bridge_dir: Path) -> frozenset[str]:
        reading.set()
        assert resume_read.wait(10)
        return frozenset({"docs"})

    def run_command(_bridge_dir: Path, _action: str, name: str, **_kwargs: Any) -> McpCommandReply:
        injected.append(name)
        return McpCommandReply('MCP server "docs" enabled')

    async def bridge_dir(_self: Any, _session_id: str) -> Path:
        return tmp_path

    monkeypatch.setattr(runner_app, "_launch_native_terminal", AsyncMock(return_value=True))
    monkeypatch.setattr(controls_module.ClaudeNativeMcpControls, "_live_bridge_dir", bridge_dir)
    monkeypatch.setattr(controls_module, "read_disabled_mcp_servers", read_choices)
    monkeypatch.setattr(controls_module, "run_mcp_command", run_command)
    app, _ = await _build_app_for_spec(_harness_spec("claude-native"))
    session_id = uuid.uuid4().hex
    async with _runner_client(app) as client:
        created = await client.post(
            "/v1/sessions", json={"session_id": session_id, "agent_id": uuid.uuid4().hex}
        )
        assert created.status_code == 201, created.text
        registry = app.state.session_resource_registry
        registry.note_external_session_status(session_id, "idle")
        app.state.native_pane_status[session_id] = "idle"
        original_start = registry.note_session_turn_started

        def record_start(sid: str) -> None:
            original_start(sid)
            turn_started.set()

        monkeypatch.setattr(registry, "note_session_turn_started", record_start)
        control = asyncio.create_task(
            client.post(
                f"/v1/sessions/{session_id}/live-mcp-servers/enabled",
                json={"name": "docs", "enabled": True},
            )
        )
        message = None
        try:
            assert await asyncio.to_thread(reading.wait, 5)
            message = asyncio.create_task(
                client.post(
                    f"/v1/sessions/{session_id}/events",
                    json={"type": "message", "content": [{"type": "input_text", "text": "hi"}]},
                )
            )
            await asyncio.wait_for(turn_started.wait(), 5)
            resume_read.set()
            response = await asyncio.wait_for(control, 5)
            assert response.status_code == 409, response.text
            assert response.json()["error"] == "harness_busy"
            assert injected == []
            assert (await asyncio.wait_for(message, 5)).status_code == 202
        finally:
            resume_read.set()
            await asyncio.gather(
                control, *(task for task in (message,) if task), return_exceptions=True
            )


async def test_claude_native_message_can_start_while_reconnect_waits_for_reply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import uuid
    from unittest.mock import AsyncMock

    from omnigent.harnesses.claude_native.mcp_controls import McpCommandReply
    from omnigent.runner import app as runner_app
    from omnigent.runner import claude_native_mcp_controls as controls_module
    from tests.runner.conftest import _build_app_for_spec, _runner_client
    from tests.runner.native_helpers import _harness_spec

    submitted = threading.Event()
    release_reply = threading.Event()

    def run_command(_path: Path, _action: str, _name: str, **kwargs: Any) -> McpCommandReply:
        kwargs["before_input"]()
        kwargs["on_input_finished"]()
        submitted.set()
        assert release_reply.wait(10)
        return McpCommandReply("Successfully reconnected to docs")

    async def bridge_dir(_self: Any, _session_id: str) -> Path:
        return tmp_path

    monkeypatch.setattr(runner_app, "_launch_native_terminal", AsyncMock(return_value=True))
    monkeypatch.setattr(controls_module.ClaudeNativeMcpControls, "_live_bridge_dir", bridge_dir)
    monkeypatch.setattr(controls_module, "read_disabled_mcp_servers", lambda _path: frozenset())
    monkeypatch.setattr(controls_module, "run_mcp_command", run_command)
    app, _ = await _build_app_for_spec(_harness_spec("claude-native"))
    session_id = uuid.uuid4().hex
    async with _runner_client(app) as client:
        created = await client.post(
            "/v1/sessions", json={"session_id": session_id, "agent_id": uuid.uuid4().hex}
        )
        assert created.status_code == 201, created.text
        app.state.session_resource_registry.note_external_session_status(session_id, "idle")
        app.state.native_pane_status[session_id] = "idle"
        control = asyncio.create_task(
            client.post(
                f"/v1/sessions/{session_id}/live-mcp-servers/reconnect", json={"name": "docs"}
            )
        )
        try:
            assert await asyncio.to_thread(submitted.wait, 5)
            message = await asyncio.wait_for(
                client.post(
                    f"/v1/sessions/{session_id}/events",
                    json={"type": "message", "content": [{"type": "input_text", "text": "hi"}]},
                ),
                5,
            )
            assert message.status_code == 202, message.text
            assert not control.done()
        finally:
            release_reply.set()
            await asyncio.gather(control, return_exceptions=True)
        assert control.result().status_code == 200


async def test_claude_native_rechecks_activity_after_prompt_readiness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.harnesses.claude_native import bridge, mcp_controls
    from omnigent.runner import claude_native_mcp_controls as controls_module

    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    transcript = tmp_path / "session.jsonl"
    transcript.touch()
    (bridge_dir / "state.json").write_text(json.dumps({"transcript_path": str(transcript)}))
    waiting = threading.Event()
    resume = threading.Event()
    typed: list[str] = []

    def wait_for_prompt(*_args: Any, **_kwargs: Any) -> None:
        waiting.set()
        assert resume.wait(5)

    async def live_bridge(_session_id: str) -> Path:
        return bridge_dir

    pane_status = {SESSION: "idle"}
    controls, _ = _claude_native_controls(
        monkeypatch, _ClaudeCode({}), pane=_Pane(True), pane_status=pane_status
    )
    monkeypatch.setattr(controls, "_live_bridge_dir", live_bridge)
    monkeypatch.setattr(controls_module, "run_mcp_command", mcp_controls.run_mcp_command)
    # Simulate readiness without a terminal so the guard runs in the real injector.
    monkeypatch.setattr(
        bridge,
        "_wait_for_tmux_info",
        lambda *_a, **_k: {"socket_path": "test", "tmux_target": "test"},
    )
    monkeypatch.setattr(bridge, "_reclaim_and_wait_for_prompt", wait_for_prompt)
    monkeypatch.setattr(bridge, "has_pending_user_prompt", lambda _bridge: False)
    monkeypatch.setattr(bridge, "_clear_composer", lambda *_a, **_k: typed.append("clear"))
    command = asyncio.create_task(_call_native(controls, "POST", RECONNECT, json={"name": "docs"}))
    try:
        assert await asyncio.to_thread(waiting.wait, 5)
        pane_status[SESSION] = "running"
        resume.set()
        response = await asyncio.wait_for(command, 5)
        assert response.status_code == 409, response.text
        assert response.json()["error"] == "harness_busy"
        assert typed == []
    finally:
        resume.set()
        await asyncio.gather(command, return_exceptions=True)


async def test_claude_native_toggle_outcome_is_the_saved_choice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A mid-turn toggle leaves no transcript reply, so the saved config decides."""
    claude = _ClaudeCode(
        {"disable gone": 'MCP server "gone" not found', "disable stuck": "mcp toggle rejected"}
    )
    controls, _registry = _claude_native_controls(monkeypatch, claude, pane=_Pane(alive=True))

    claude.disabled = {"quiet"}
    applied_without_reply = await _call_native(
        controls, "POST", ENABLED, json={"name": "quiet", "enabled": False}
    )
    assert applied_without_reply.status_code == 200
    assert applied_without_reply.json()["servers"] == [{"name": "quiet", "status": "disabled"}]

    unknown = await _call_native(
        controls, "POST", ENABLED, json={"name": "gone", "enabled": False}
    )
    assert (unknown.status_code, unknown.json()) == (404, {"error": "mcp_server_unknown"})
    rejected = await _call_native(
        controls, "POST", ENABLED, json={"name": "stuck", "enabled": False}
    )
    assert rejected.status_code == 502
    assert rejected.json() == {"error": "mcp_disable_refused", "detail": "mcp toggle rejected"}
    unconfirmed = await _call_native(
        controls, "POST", ENABLED, json={"name": "silent", "enabled": False}
    )
    assert (unconfirmed.status_code, unconfirmed.json()["error"]) == (504, "mcp_disable_timeout")

    # A silent enable is confirmed only for a server seen disabled, never an unknown name.
    claude.applied_silently = {"enable quiet", "enable ghost"}
    reenabled = await _call_native(
        controls, "POST", ENABLED, json={"name": "quiet", "enabled": True}
    )
    assert reenabled.status_code == 200, reenabled.text
    assert reenabled.json()["servers"] == [{"name": "quiet", "status": "enabled"}]
    ghost = await _call_native(controls, "POST", ENABLED, json={"name": "ghost", "enabled": True})
    assert (ghost.status_code, ghost.json()["error"]) == (504, "mcp_enable_timeout")
    assert (await _call_native(controls, "GET", STATUS)).json()["servers"] == [
        {"name": "quiet", "status": "enabled"}
    ]

    # An unreadable config still answers, as status the panel cannot show.
    claude.disabled = None
    status = await _call_native(controls, "GET", STATUS)
    assert status.json() == {"running": True, "servers": [], "status_unavailable": True}
    claude.replies["disable quiet"] = 'MCP server "quiet" disabled'
    unconfirmed = await _call_native(
        controls, "POST", ENABLED, json={"name": "quiet", "enabled": False}
    )
    assert unconfirmed.status_code == 503
    assert unconfirmed.json()["error"] == "mcp_disable_unconfirmed"
    assert "Reopen /mcp" in unconfirmed.json()["detail"]


async def test_claude_native_controls_name_what_blocks_the_pane(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.harnesses.claude_native.bridge import ClaudeUserPromptPending

    claude = _ClaudeCode(
        {
            "disable docs": ClaudeUserPromptPending("Answer the pending Claude question."),
            "reconnect docs": RuntimeError("tmux send-keys failed"),
        }
    )
    controls, _registry = _claude_native_controls(monkeypatch, claude, pane=_Pane(alive=True))

    blocked = await _call_native(
        controls, "POST", ENABLED, json={"name": "docs", "enabled": False}
    )
    assert blocked.status_code == 503
    assert blocked.json() == {
        "error": "mcp_disable_failed",
        "detail": "Claude is waiting for an answer to a question or prompt. "
        "Answer it, then try again.",
        "waiting_on_person": True,
    }
    failed = await _call_native(controls, "POST", RECONNECT, json={"name": "docs"})
    assert failed.status_code == 503
    assert failed.json()["error"] == "mcp_reconnect_failed"
    assert "waiting_on_person" not in failed.json()


async def test_enabled_route_is_claude_native_only_and_validates_its_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    claude = _ClaudeCode({})
    controls, _registry = _claude_native_controls(
        monkeypatch, claude, pane=_Pane(alive=True), harness="claude-sdk"
    )
    harness = _HarnessClient()
    app = FastAPI()
    register_live_mcp_routes(app, process_manager=_ProcessManager(harness), claude_native=controls)  # type: ignore[arg-type]
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://runner") as client:
        other = await client.post(ENABLED, json={"name": "docs", "enabled": False})
        assert (other.status_code, other.json()["error"]) == (404, "unsupported")
        # Other harnesses still reach their own process.
        assert (await client.get(STATUS)).json() == {
            "running": True,
            "servers": [],
            "agent_servers": [],
        }
    assert harness.calls == [("GET", f"/v1/sessions/{SESSION}/mcp-status", None)]

    controls, _registry = _claude_native_controls(monkeypatch, claude, pane=_Pane(alive=True))
    for body in (
        {"name": "docs"},
        {"name": " ", "enabled": True},
        {"name": "docs", "enabled": "no"},
    ):
        response = await _call_native(controls, "POST", ENABLED, json=body)
        assert (response.status_code, response.json()["error"]) == (400, "invalid_request")
    assert claude.typed == []
