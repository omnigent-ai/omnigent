"""Model picks must wait for or recover Codex runtime readiness on a connected runner."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from websockets.asyncio.server import Server, ServerConnection, serve

from omnigent.entities.session_resources import SessionResourceView, terminal_resource_id
from omnigent.harnesses.codex_native import app_server, bridge
from omnigent.native import native_cost_popup
from omnigent.runner import app as runner_app
from omnigent.runner import native_controls
from omnigent.runner.native import orchestration as native_runtime
from omnigent.runner.resource_registry import SessionResourceRegistry
from omnigent.runtime import session_stream
from omnigent.server.routes.sessions import routes_core
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.host_store import HostStore
from omnigent.terminals.pane_reaper import NativePaneReaper
from omnigent.terminals.registry import TerminalRegistry
from tests._helpers.polling import poll_until_async
from tests.budgets import budget
from tests.runner.conftest import (
    _BlockingHarnessClient,
    _build_app_for_spec,
    _FakeProcessManager,
    _runner_client,
    _ScriptedHarnessClient,
    _sse,
)
from tests.runner.helpers import make_test_terminal_instance
from tests.runner.native_helpers import _harness_spec
from tests.server.helpers import create_test_agent

_PREVIOUS_MODEL = "gpt-5.4"
_REQUESTED_MODEL = "gpt-6-sol"
_LATEST_MODEL = "gpt-6-astra"


@dataclass
class _LoopbackCodex:
    """Minimal Codex RPC server whose listener is closed by the real idle reaper."""

    bridge_dir: Path
    session_id: str
    server: Server | None = None
    requests: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    launches: int = 0
    stops: int = 0
    policy_notice_pending: bool = False
    thread_id: str = "thread_idle_reap"
    transport: str = ""
    ready_gate: asyncio.Event | None = None
    ready: asyncio.Event = field(default_factory=asyncio.Event)
    startup_task: asyncio.Task[None] | None = None
    saved_threads: dict[str, dict[str, str]] = field(default_factory=dict)
    loaded_threads: dict[str, dict[str, str]] = field(default_factory=dict)
    applied_updates: list[dict[str, Any]] = field(default_factory=list)
    rpc_errors: list[dict[str, Any]] = field(default_factory=list)
    response_errors: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    refuse_handshake: bool = False
    proc: SimpleNamespace | None = None

    async def start(self) -> None:
        assert self.server is None
        bridge.clear_bridge_state(self.bridge_dir)
        self.ready.clear()
        self.proc = SimpleNamespace(returncode=None)
        self.server = await serve(
            self.handle,
            "127.0.0.1",
            0,
            process_request=lambda connection, _request: (
                connection.respond(403, "Forbidden") if self.refuse_handshake else None
            ),
        )
        port = self.server.sockets[0].getsockname()[1]
        self.transport = f"ws://127.0.0.1:{port}"
        self.launches += 1
        if self.ready_gate is None:
            self.publish_ready()
        else:
            self.startup_task = asyncio.create_task(self._finish_startup())

    async def _finish_startup(self) -> None:
        assert self.ready_gate is not None
        await self.ready_gate.wait()
        self.publish_ready()

    def load_thread(self, thread_id: str) -> dict[str, str]:
        saved = self.saved_threads.setdefault(
            thread_id,
            {
                "model": bridge.read_codex_config_model(self.bridge_dir) or _PREVIOUS_MODEL,
                "effort": bridge.read_codex_config_effort(self.bridge_dir) or "high",
            },
        )
        return self.loaded_threads.setdefault(thread_id, dict(saved))

    def publish_ready(self) -> None:
        self.load_thread(self.thread_id)
        bridge.write_bridge_state(
            self.bridge_dir,
            bridge.CodexNativeBridgeState(
                session_id=self.session_id,
                thread_id=self.thread_id,
                socket_path=self.transport,
                codex_home=str(bridge.codex_home_for_bridge_dir(self.bridge_dir)),
            ),
        )
        self.ready.set()

    async def close(self) -> None:
        if self.proc is not None:
            self.proc.returncode = 0
        if self.startup_task is not None:
            self.startup_task.cancel()
            await asyncio.gather(self.startup_task, return_exceptions=True)
            self.startup_task = None
        self.loaded_threads.clear()
        if self.server is not None:
            self.server.close()
            await self.server.wait_closed()
            self.server = None
            self.stops += 1

    async def handle(self, websocket: ServerConnection) -> None:
        async for raw in websocket:
            message = json.loads(raw)
            method = message["method"]
            params = message.get("params", {})
            self.requests.append((method, params))
            if method == "initialized":
                continue
            errors = self.response_errors.get(method)
            if errors:
                error = errors.pop(0)
                self.rpc_errors.append(error)
                await websocket.send(json.dumps({"id": message["id"], "error": error}))
                continue
            result: dict[str, Any] = {}
            if method == "model/list":
                result = {
                    "data": [
                        {
                            "id": model,
                            "defaultReasoningEffort": "high",
                            "supportedReasoningEfforts": [
                                {"reasoningEffort": effort} for effort in ("low", "high")
                            ],
                        }
                        for model in (_PREVIOUS_MODEL, _REQUESTED_MODEL, _LATEST_MODEL)
                    ],
                    "nextCursor": None,
                }
            elif method == "thread/settings/update":
                thread_id = params["threadId"]
                if thread_id not in self.loaded_threads:
                    error = {"code": -32600, "message": f"thread not found: {thread_id}"}
                    self.rpc_errors.append(error)
                    await websocket.send(json.dumps({"id": message["id"], "error": error}))
                    continue
                settings = {key: params[key] for key in ("model", "effort") if key in params}
                self.loaded_threads[thread_id].update(settings)
                self.saved_threads[thread_id].update(settings)
                self.applied_updates.append(params)
            elif method == "thread/resume":
                self.load_thread(params["threadId"])
                result = {"thread": {"id": params["threadId"]}}
            elif method == "thread/list/loaded":
                result = {"data": list(self.loaded_threads), "nextCursor": None}
            elif method == "thread/goal/get":
                result = {"goal": None}
            else:
                assert method == "initialize"
            await websocket.send(json.dumps({"id": message["id"], "result": result}))


@dataclass
class _NativeSession:
    session_id: str
    store: SqlAlchemyConversationStore
    runner: httpx.AsyncClient
    process_manager: _FakeProcessManager
    terminals: TerminalRegistry
    resources: SessionResourceRegistry
    reaper: NativePaneReaper
    ensure_lock: asyncio.Lock
    codex: _LoopbackCodex
    events: list[dict[str, Any]]
    runner_replies: list[httpx.Response]
    runner_app: Any

    async def reap(self, *, clear_bridge: bool) -> None:
        assert self.terminals.get(self.session_id, "codex", "main") is not None
        self.reaper._last_busy_at[self.session_id] = time.monotonic() - 3601
        await self.reaper._scan_once()
        assert self.terminals.get(self.session_id, "codex", "main") is None
        assert self.session_id not in native_runtime._AUTO_CODEX_APP_SERVERS
        assert self.codex.stops == 1
        assert self.codex.server is None
        assert bridge.read_bridge_state(self.codex.bridge_dir) is not None
        if clear_bridge:
            bridge.clear_bridge_state(self.codex.bridge_dir)
        health = await self.runner.get("/health")
        assert health.status_code == 200
        assert health.json() == {"status": "ok"}

    async def reopen_terminal(self) -> None:
        response = await self.runner.post(
            f"/v1/sessions/{self.session_id}/resources/terminals",
            json={
                "terminal": "codex",
                "session_key": "main",
                "ensure_native_terminal": True,
                "persist_resource_event": False,
            },
        )
        assert response.status_code == 200, response.text

    def assert_settings(self, model: str, effort: str = "high") -> None:
        saved = self.store.get_conversation(self.session_id)
        assert saved.model_override == model
        assert saved.reasoning_effort == effort
        assert bridge.read_codex_config_model(self.codex.bridge_dir) == model
        assert bridge.read_codex_config_effort(self.codex.bridge_dir) == effort
        assert self.codex.loaded_threads[self.codex.thread_id] == {
            "model": model,
            "effort": effort,
        }

    def assert_applied(
        self, response: httpx.Response, *, model: str = _REQUESTED_MODEL, effort: str = "high"
    ) -> None:
        assert response.status_code == 200, response.text
        assert response.json()["model_override"] == model
        self.assert_settings(model, effort)
        assert self.codex.applied_updates == [
            {"threadId": self.codex.thread_id, "model": model, "effort": effort}
        ]
        assert not any(event.get("type") == "response.error" for event in self.events)


@pytest.fixture
async def native_session(
    client: httpx.AsyncClient,
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> AsyncIterator[_NativeSession]:
    agent = await create_test_agent(client)
    created = await client.post(
        "/v1/sessions",
        json={
            "agent_id": agent["id"],
            "labels": {"omnigent.wrapper": "codex-native-ui"},
            "model_override": _PREVIOUS_MODEL,
            "reasoning_effort": "high",
        },
    )
    assert created.status_code == 201, created.text
    session_id = created.json()["id"]
    store = SqlAlchemyConversationStore(db_uri)
    host = HostStore(db_uri).upsert_on_connect(
        "6b9c07bfb42f687d53af44f018adebec", "laptop", "owner@example.com"
    )
    store.set_host_id(session_id, host_id=host.host_id, workspace=str(tmp_path))
    store.replace_runner_id(session_id, "runner_connected")

    monkeypatch.setattr(bridge, "_BRIDGE_ROOT", tmp_path / "bridge")
    monkeypatch.setattr(app_server, "_effort_catalog_cache", {})
    monkeypatch.setattr(native_runtime, "_AUTO_CODEX_APP_SERVERS", {})
    monkeypatch.setattr(native_runtime, "_AUTO_FORWARDER_TASKS", {})
    monkeypatch.setattr(native_cost_popup, "_tmux_last_client_input_at", lambda *_args: None)
    monkeypatch.setattr(native_cost_popup, "_tmux_window_activity_at", lambda *_args: None)
    bridge_dir = bridge.bridge_dir_for_bridge_id(session_id)
    codex_home = bridge.codex_home_for_bridge_dir(bridge_dir)
    codex_home.mkdir(parents=True)
    (codex_home / "config.toml").write_text(
        f'model = "{_PREVIOUS_MODEL}"\nmodel_reasoning_effort = "high"\n'
    )
    codex = _LoopbackCodex(bridge_dir, session_id)
    if getattr(request, "param", None) == "starting":
        codex.ready_gate = asyncio.Event()
    terminals = TerminalRegistry()

    async def launch(
        sid: str, resources: SessionResourceRegistry, *_args: Any, **_kwargs: Any
    ) -> SessionResourceView:
        assert sid == session_id
        await codex.start()
        pane = make_test_terminal_instance("codex", "main", tmp_path)
        monkeypatch.setattr(pane, "_tmux", AsyncMock())
        terminals._by_conversation[sid] = {("codex", "main"): pane}
        terminal_id = terminal_resource_id("codex", "main")
        resources._terminal_roles[(sid, terminal_id)] = "codex-native"
        native_runtime._AUTO_CODEX_APP_SERVERS[sid] = codex  # type: ignore[assignment]
        return SessionResourceView(
            id=terminal_id, type="terminal", session_id=sid, name="codex:main"
        )

    monkeypatch.setattr(native_runtime, "_auto_create_codex_terminal", launch)
    runner_app, process_manager = await _build_app_for_spec(
        _harness_spec("codex-native", model=_PREVIOUS_MODEL), terminal_registry=terminals
    )
    reaper = runner_app.state.native_pane_reaper
    assert reaper is not None
    monkeypatch.setattr(reaper, "_idle_timeout_s", 3600)
    events: list[dict[str, Any]] = []
    publish = session_stream.publish

    def capture_event(sid: str, event: dict[str, Any]) -> None:
        if sid == session_id:
            events.append(event)
        publish(sid, event)

    monkeypatch.setattr(session_stream, "publish", capture_event)
    runner_replies: list[httpx.Response] = []

    async def capture_reply(response: httpx.Response) -> None:
        if response.request.url.path.endswith("/events"):
            await response.aread()
            runner_replies.append(response)

    try:
        async with _runner_client(runner_app) as runner:
            runner.event_hooks["response"].append(capture_reply)
            initialized = await runner.post(
                "/v1/sessions", json={"session_id": session_id, "agent_id": agent["id"]}
            )
            assert initialized.status_code == 201, initialized.text
            monkeypatch.setattr(
                "omnigent.server.routes.sessions._get_runner_client",
                AsyncMock(return_value=runner),
            )
            monkeypatch.setattr(
                routes_core,
                "ensure_runner_connected",
                AsyncMock(return_value=(runner, store.get_conversation(session_id))),
            )
            monkeypatch.setattr(routes_core, "_ensure_runner_relay_ready", AsyncMock())
            session = _NativeSession(
                session_id,
                store,
                runner,
                process_manager,
                terminals,
                runner_app.state.session_resource_registry,
                reaper,
                runner_app.state.native_terminal_ensure_locks["codex"][session_id],
                codex,
                events,
                runner_replies,
                runner_app,
            )
            await session.reopen_terminal()
            assert codex.launches == 1
            yield session
    finally:
        await terminals.cleanup_conversation(session_id)
        await native_runtime.teardown_codex_native_app_server(session_id)
        await codex.close()


async def test_connected_codex_model_change_before_idle_reap(
    client: httpx.AsyncClient, native_session: _NativeSession
) -> None:
    response = await client.patch(
        f"/v1/sessions/{native_session.session_id}", json={"model_override": _REQUESTED_MODEL}
    )
    native_session.assert_applied(response)
    assert native_session.codex.launches == 1


@pytest.mark.parametrize("selection", ["model", "effort", "model-and-effort"])
async def test_codex_settings_pick_spares_the_pane_from_a_concurrent_idle_scan(
    client: httpx.AsyncClient,
    native_session: _NativeSession,
    monkeypatch: pytest.MonkeyPatch,
    selection: str,
) -> None:
    session = native_session
    pane = session.terminals.get(session.session_id, "codex", "main")
    assert pane is not None
    session.reaper._last_busy_at[session.session_id] = time.monotonic() - 3601
    lookup_started = asyncio.Event()
    release_lookup = asyncio.Event()
    labels_for_spawn = runner_app._session_labels_for_runner_spawn

    async def pause_bridge_lookup(**kwargs: Any) -> dict[str, str]:
        lookup_started.set()
        await release_lookup.wait()
        return await labels_for_spawn(**kwargs)

    monkeypatch.setattr(runner_app, "_session_labels_for_runner_spawn", pause_bridge_lookup)
    settings = {}
    if "model" in selection:
        settings["model_override"] = _REQUESTED_MODEL
    if "effort" in selection:
        settings["reasoning_effort"] = "low"
    change = asyncio.create_task(client.patch(f"/v1/sessions/{session.session_id}", json=settings))
    try:
        await asyncio.wait_for(lookup_started.wait(), timeout=budget(5))
        await session.reaper._scan_once()
        release_lookup.set()
        response = await asyncio.wait_for(change, timeout=budget(5))
    finally:
        release_lookup.set()
        change.cancel()
        await asyncio.gather(change, return_exceptions=True)

    assert response.status_code == 200, response.text
    session.assert_settings(
        _REQUESTED_MODEL if "model" in selection else _PREVIOUS_MODEL,
        "low" if "effort" in selection else "high",
    )
    assert session.terminals.get(session.session_id, "codex", "main") is pane
    assert session.codex.launches == 1
    assert session.codex.stops == 0
    assert len(session.codex.applied_updates) == 1
    assert not any(event.get("type") == "response.error" for event in session.events)

    monkeypatch.setattr(pane, "_last_client_interaction_at", time.monotonic() - 121)
    await session.reap(clear_bridge=False)


async def test_codex_settings_wait_for_reaping_uses_the_readiness_budget(
    client: httpx.AsyncClient,
    native_session: _NativeSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = native_session
    monkeypatch.setattr(native_controls, "_CODEX_SETTINGS_READY_TIMEOUT_S", 0.1)
    async with session.ensure_lock:
        response = await asyncio.wait_for(
            client.patch(
                f"/v1/sessions/{session.session_id}", json={"model_override": _REQUESTED_MODEL}
            ),
            timeout=budget(2),
        )
    _assert_codex_unconfirmed(session, response)
    assert session.codex.requests == []
    assert session.codex.launches == 1

    response = await client.patch(
        f"/v1/sessions/{session.session_id}", json={"model_override": _LATEST_MODEL}
    )
    session.assert_applied(response, model=_LATEST_MODEL)


@pytest.mark.parametrize("strict", [False, True])
async def test_goal_read_after_idle_reap_does_not_wake_codex(
    client: httpx.AsyncClient, native_session: _NativeSession, strict: bool
) -> None:
    session = native_session
    await session.reap(clear_bridge=False)

    response = await client.get(
        f"/v1/sessions/{session.session_id}/codex_goal",
        headers={"X-Omnigent-Codex-Goal-Read": "strict"} if strict else {},
    )

    if strict:
        assert response.status_code == 503, response.text
        assert response.json()["error"] == "codex_native_goal_failed"
    else:
        assert response.status_code == 200, response.text
        assert response.json() == {"goal": None, "available": False}
    assert session.codex.launches == 1
    assert session.codex.requests == []
    assert session.terminals.get(session.session_id, "codex", "main") is None


async def test_goal_read_forwards_to_a_live_codex_backend(
    client: httpx.AsyncClient, native_session: _NativeSession
) -> None:
    session = native_session

    response = await client.get(f"/v1/sessions/{session.session_id}/codex_goal")

    assert response.status_code == 200, response.text
    assert response.json() == {"goal": None, "available": True}
    assert ("thread/goal/get", {"threadId": session.codex.thread_id}) in session.codex.requests
    assert session.codex.launches == 1


@pytest.mark.parametrize("guard", ["pane", "backend", "startup-failure", "changed-bridge"])
async def test_goal_read_preserves_failure_for_a_loaded_or_failed_bridge(
    client: httpx.AsyncClient,
    native_session: _NativeSession,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    guard: str,
) -> None:
    session = native_session
    await session.reap(clear_bridge=False)
    if guard == "pane":
        session.terminals._by_conversation[session.session_id] = {
            ("codex", "main"): make_test_terminal_instance("codex", "main", tmp_path)
        }
    elif guard == "backend":
        native_runtime._AUTO_CODEX_APP_SERVERS[session.session_id] = SimpleNamespace(
            close=AsyncMock()
        )
    elif guard == "startup-failure":
        bridge.record_app_server_stopped(session.codex.bridge_dir)
    else:
        state = bridge.read_bridge_state(session.codex.bridge_dir)
        assert state is not None

        async def replace_before_refusal(_rpc: app_server.CodexAppServerClient) -> None:
            bridge.write_bridge_state(
                session.codex.bridge_dir, replace(state, thread_id="replacement-thread")
            )
            raise ConnectionRefusedError("The old listener disappeared during replacement")

        monkeypatch.setattr(app_server.CodexAppServerClient, "connect", replace_before_refusal)

    response = await client.get(f"/v1/sessions/{session.session_id}/codex_goal")

    assert response.status_code == 503, response.text
    assert response.json()["error"] == "codex_native_goal_failed"
    assert session.codex.launches == 1
    assert session.codex.requests == []


_NOT_RUNNING_DETAIL = (
    "Codex isn't running in this session, so its goal can't be read until Codex starts."
)
_BRIDGE_ERROR = {
    "error": "codex_native_goal_failed",
    "detail": "Codex-native goal read requires a loaded Codex bridge.",
}


@pytest.mark.parametrize(
    "bridge_files",
    [
        "none",
        "still-starting",
        "startup-failure",
        "malformed-state",
        "other-session-state",
    ],
)
async def test_goal_read_without_bridge_state(
    client: httpx.AsyncClient, native_session: _NativeSession, bridge_files: str
) -> None:
    """A missing state reads as unavailable unless the session's bridge says why it failed."""
    session = native_session
    await session.reap(clear_bridge=True)
    bridge_dir = session.codex.bridge_dir
    if bridge_files == "still-starting":
        bridge.write_bridge_startup_error(
            bridge_dir, "Codex is still starting.", code=bridge.CODEX_STARTUP_PENDING_CODE
        )
    elif bridge_files == "startup-failure":
        bridge.write_bridge_startup_error(
            bridge_dir, "Codex stopped before it could start.", code="codex_thread_not_started"
        )
    elif bridge_files == "malformed-state":
        (bridge_dir / "state.json").write_text("{not json", encoding="utf-8")
    elif bridge_files == "other-session-state":
        bridge.write_bridge_state(
            bridge_dir,
            bridge.CodexNativeBridgeState(
                session_id="other-session",
                socket_path="ws://127.0.0.1:1",
                thread_id="other-thread",
                codex_home=str(bridge_dir / "codex-home"),
            ),
        )
    path = f"/v1/sessions/{session.session_id}/codex_goal"

    background = await client.get(path)
    strict = await client.get(path, headers={"X-Omnigent-Codex-Goal-Read": "strict"})

    if bridge_files in ("none", "still-starting"):
        assert background.status_code == 200, background.text
        assert background.json() == {"goal": None, "available": False}
        assert strict.status_code == 503, strict.text
        assert strict.json() == {**_BRIDGE_ERROR, "detail": _NOT_RUNNING_DETAIL}
    else:
        for response in (background, strict):
            assert response.status_code == 502, response.text
            assert response.json() == _BRIDGE_ERROR
    assert session.codex.launches == 1
    assert session.codex.requests == []


@pytest.mark.parametrize("clear_bridge", [False, True], ids=["stale-bridge", "missing-bridge"])
@pytest.mark.parametrize(
    ("method", "suffix", "body"),
    [
        ("PUT", "", {"objective": "Keep testing"}),
        ("PATCH", "/status", {"status": "paused"}),
        ("DELETE", "", None),
    ],
)
async def test_goal_mutations_keep_refusal_after_idle_reap(
    client: httpx.AsyncClient,
    native_session: _NativeSession,
    method: str,
    suffix: str,
    body: dict[str, str] | None,
    clear_bridge: bool,
) -> None:
    session = native_session
    await session.reap(clear_bridge=clear_bridge)

    response = await client.request(
        method, f"/v1/sessions/{session.session_id}/codex_goal{suffix}", json=body
    )

    assert response.status_code == (502 if clear_bridge else 503), response.text
    assert session.codex.launches == 1
    assert session.codex.requests == []


@pytest.mark.parametrize("backend", ["running", "exited", "forwarder-ended", "unowned"])
async def test_new_turn_recovers_stopped_backend_behind_live_codex_pane(
    native_session: _NativeSession,
    backend: str,
) -> None:
    session = native_session
    pane = session.terminals.get(session.session_id, "codex", "main")
    assert pane is not None and await pane.is_alive()
    if backend != "running":
        await session.codex.close()
    if backend == "forwarder-ended":
        native_runtime._AUTO_CODEX_APP_SERVERS.pop(session.session_id)
        failure = bridge.CODEX_APP_SERVER_STOPPED
        bridge.write_bridge_startup_error(
            session.codex.bridge_dir, failure.message, code=failure.code
        )
    elif backend == "unowned":
        session.resources._terminal_roles.pop(
            (session.session_id, terminal_resource_id("codex", "main"))
        )
    harness = _ScriptedHarnessClient(
        [
            _sse({"type": "response.created", "response": {"id": "resp_recovered"}}),
            _sse({"type": "response.completed", "response": {"id": "resp_recovered"}}),
        ]
    )
    session.process_manager._client = harness

    response = await session.runner.post(
        f"/v1/sessions/{session.session_id}/events",
        json={
            "type": "message",
            "role": "user",
            "agent_id": session.store.get_conversation(session.session_id).agent_id,
            "content": [{"type": "input_text", "text": "Continue the session"}],
        },
    )
    assert response.status_code == 202, response.text
    await poll_until_async(lambda: harness.posted_bodies, timeout_s=budget(5))

    expected_launches = 2 if backend in {"exited", "forwarder-ended"} else 1
    assert session.codex.launches == expected_launches
    if backend in {"running", "unowned"}:
        assert session.terminals.get(session.session_id, "codex", "main") is pane
    else:
        await _assert_backend_replaced(session, pane)


async def _assert_backend_replaced(session: _NativeSession, pane: object) -> None:
    assert session.terminals.get(session.session_id, "codex", "main") is not pane
    assert bridge.read_bridge_startup_error(session.codex.bridge_dir) is None
    state = bridge.read_bridge_state(session.codex.bridge_dir)
    assert state is not None
    client = app_server.client_for_transport(state.socket_path, client_name="recovery-test")
    try:
        await client.connect()
        loaded = await client.request("thread/list/loaded", {})
        assert loaded["result"]["data"] == [session.codex.thread_id]
    finally:
        await client.close()


@pytest.mark.parametrize("backend", ["stopped", "draining", "stopped-unheld"])
async def test_held_input_replaces_a_codex_backend_that_stops_mid_turn(
    native_session: _NativeSession, backend: str
) -> None:
    session = native_session
    pane = session.terminals.get(session.session_id, "codex", "main")
    assert pane is not None and await pane.is_alive()
    heartbeat: dict[str, Any] = {"type": "response.heartbeat"}
    if backend != "stopped-unheld":
        heartbeat["input_held"] = True
    backend_changed = asyncio.Event()
    harness = _BlockingHarnessClient(
        [
            _sse({"type": "response.created", "response": {"id": "resp_held"}}),
            _sse(heartbeat),
            _sse({"type": "response.completed", "response": {"id": "resp_held"}}),
        ],
        backend_changed,
    )
    session.process_manager._client = harness

    response = await session.runner.post(
        f"/v1/sessions/{session.session_id}/events",
        json={
            "type": "message",
            "role": "user",
            "agent_id": session.store.get_conversation(session.session_id).agent_id,
            "content": [{"type": "input_text", "text": "Also check the lint output"}],
        },
    )
    assert response.status_code == 202, response.text
    await asyncio.wait_for(harness.post_seen.wait(), timeout=budget(5))
    if backend != "draining":
        # It exits after the turn's own ensure, as a drained app-server does mid-turn.
        await session.codex.close()
        native_runtime._AUTO_CODEX_APP_SERVERS.pop(session.session_id)
        bridge.record_app_server_stopped(session.codex.bridge_dir)
    backend_changed.set()

    if backend == "stopped":
        await poll_until_async(lambda: session.codex.launches == 2, timeout_s=budget(5))
        await _assert_backend_replaced(session, pane)
    else:
        await poll_until_async(
            lambda: not session.runner_app.state.active_turns, timeout_s=budget(5)
        )
        await poll_until_async(
            lambda: (
                not any(
                    task.get_name().startswith("codex-app-server-replacement:")
                    for task in asyncio.all_tasks()
                )
            ),
            timeout_s=budget(5),
        )
        assert session.codex.launches == 1
        assert session.terminals.get(session.session_id, "codex", "main") is pane


@pytest.mark.parametrize("selection", ["model", "model-and-effort", "model-options"])
async def test_model_change_recovers_dead_backend_while_codex_pane_is_alive(
    client: httpx.AsyncClient, native_session: _NativeSession, selection: str
) -> None:
    session = native_session
    pane = session.terminals.get(session.session_id, "codex", "main")
    assert pane is not None and await pane.is_alive()
    await session.codex.close()
    assert native_runtime._AUTO_CODEX_APP_SERVERS[session.session_id] is session.codex
    assert bridge.read_bridge_state(session.codex.bridge_dir) is not None
    if selection == "model-options":
        response = await asyncio.wait_for(
            session.runner.get(f"/v1/sessions/{session.session_id}/codex-model-options"),
            timeout=budget(5),
        )
        assert response.status_code == 200, response.text
        assert [row["id"] for row in response.json()["models"]] == [
            _PREVIOUS_MODEL,
            _REQUESTED_MODEL,
            _LATEST_MODEL,
        ]
        assert session.codex.applied_updates == []
        session.assert_settings(_PREVIOUS_MODEL)
    else:
        settings = {"model_override": _REQUESTED_MODEL}
        if selection == "model-and-effort":
            settings["reasoning_effort"] = "low"
        response = await asyncio.wait_for(
            client.patch(f"/v1/sessions/{session.session_id}", json=settings), timeout=budget(5)
        )
        session.assert_applied(
            response, effort="low" if selection == "model-and-effort" else "high"
        )
    assert session.codex.launches == 2
    assert session.terminals.get(session.session_id, "codex", "main") is not pane


@pytest.mark.parametrize("model_options", [False, True], ids=["settings", "model-options"])
async def test_codex_listener_refusal_preserves_a_live_backend_connection(
    client: httpx.AsyncClient, native_session: _NativeSession, model_options: bool
) -> None:
    session = native_session
    accepted = app_server.CodexAppServerClient(ws_url=session.codex.transport)
    await accepted.connect()
    server = session.codex.server
    assert server is not None
    server.close(close_connections=False)
    while server.is_serving():
        await asyncio.sleep(0)

    try:
        response = await _request_codex_control(session, client, model_options=model_options)
        _assert_codex_refusal(session, response, model_options=model_options)
        assert session.codex.stops == 0
        assert session.codex.launches == 1
        result = await accepted.request("thread/list/loaded", {})
        assert result["result"] == {
            "data": [session.codex.thread_id],
            "nextCursor": None,
        }
    finally:
        await accepted.close()


@pytest.mark.parametrize("model_options", [False, True], ids=["settings", "model-options"])
async def test_codex_refused_connection_does_not_close_a_replacement_backend(
    client: httpx.AsyncClient,
    native_session: _NativeSession,
    monkeypatch: pytest.MonkeyPatch,
    model_options: bool,
) -> None:
    session = native_session
    await session.codex.close()
    replacement = SimpleNamespace(
        bridge_dir=session.codex.bridge_dir,
        proc=SimpleNamespace(returncode=0),
        close=AsyncMock(),
    )
    connect = app_server.CodexAppServerClient.connect
    replaced = False

    async def replace_before_refusal(rpc: app_server.CodexAppServerClient) -> None:
        nonlocal replaced
        if not replaced:
            replaced = True
            native_runtime._AUTO_CODEX_APP_SERVERS[session.session_id] = replacement
            raise ConnectionRefusedError("The old listener disappeared during replacement")
        await connect(rpc)

    monkeypatch.setattr(app_server.CodexAppServerClient, "connect", replace_before_refusal)
    response = await _request_codex_control(session, client, model_options=model_options)
    _assert_codex_refusal(session, response, model_options=model_options)
    replacement.close.assert_not_awaited()
    assert native_runtime._AUTO_CODEX_APP_SERVERS[session.session_id] is replacement
    assert session.codex.launches == (1 if model_options else 2)


@pytest.mark.parametrize("model_options", [False, True], ids=["settings", "model-options"])
async def test_codex_unregistered_backend_is_not_restarted_after_connection_refusal(
    client: httpx.AsyncClient, native_session: _NativeSession, model_options: bool
) -> None:
    session = native_session
    await session.codex.close()
    native_runtime._AUTO_CODEX_APP_SERVERS.pop(session.session_id)
    response = await _request_codex_control(session, client, model_options=model_options)
    _assert_codex_refusal(session, response, model_options=model_options)
    assert session.codex.launches == 1
    assert session.session_id not in native_runtime._AUTO_CODEX_APP_SERVERS


@pytest.mark.parametrize("model_options", [False, True], ids=["settings", "model-options"])
async def test_codex_live_handshake_refusal_does_not_restart_backend(
    client: httpx.AsyncClient, native_session: _NativeSession, model_options: bool
) -> None:
    session = native_session
    session.codex.refuse_handshake = True
    response = await _request_codex_control(session, client, model_options=model_options)
    _assert_codex_refusal(session, response, model_options=model_options)
    assert session.codex.launches == 1
    assert session.codex.stops == 0
    assert session.codex.requests == []

    session.codex.refuse_handshake = False
    response = await client.patch(
        f"/v1/sessions/{session.session_id}", json={"model_override": _REQUESTED_MODEL}
    )
    assert response.status_code == 200, response.text
    session.assert_settings(_REQUESTED_MODEL)
    assert len(session.codex.applied_updates) == 1
    assert session.codex.launches == 1


async def test_codex_connection_refused_after_settings_send_is_not_replayed(
    client: httpx.AsyncClient, native_session: _NativeSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = native_session
    request = app_server.CodexAppServerClient.request

    async def lose_reply(
        rpc: app_server.CodexAppServerClient, method: str, params: dict[str, Any]
    ) -> dict[str, Any]:
        result = await request(rpc, method, params)
        if method == "thread/settings/update":
            raise ConnectionRefusedError("Settings reply was lost")
        return result

    monkeypatch.setattr(app_server.CodexAppServerClient, "request", lose_reply)
    response = await client.patch(
        f"/v1/sessions/{session.session_id}", json={"model_override": _REQUESTED_MODEL}
    )
    assert response.status_code == 503, response.text
    assert len(session.codex.applied_updates) == 1
    assert session.codex.launches == 1
    assert session.codex.stops == 0


@pytest.mark.parametrize("model_options", [False, True], ids=["settings", "model-options"])
async def test_unowned_codex_pane_is_not_restarted_after_connection_refusal(
    client: httpx.AsyncClient, native_session: _NativeSession, model_options: bool
) -> None:
    session = native_session
    pane = session.terminals.get(session.session_id, "codex", "main")
    assert pane is not None
    await session.codex.close()
    session.resources._terminal_roles.pop(
        (session.session_id, terminal_resource_id("codex", "main"))
    )
    response = await _request_codex_control(session, client, model_options=model_options)
    _assert_codex_refusal(session, response, model_options=model_options)
    assert session.codex.launches == 1
    assert not pane.client_interaction_within(120)


@pytest.mark.parametrize("model_options", [False, True], ids=["settings", "model-options"])
async def test_codex_replacement_connection_refusal_is_not_retried_again(
    client: httpx.AsyncClient,
    native_session: _NativeSession,
    monkeypatch: pytest.MonkeyPatch,
    model_options: bool,
) -> None:
    session = native_session
    await session.codex.close()
    launch = native_runtime._auto_create_codex_terminal

    async def launch_without_listener(*args: Any, **kwargs: Any) -> SessionResourceView:
        resource = await launch(*args, **kwargs)
        await session.codex.close()
        return resource

    monkeypatch.setattr(native_runtime, "_auto_create_codex_terminal", launch_without_listener)
    response = await asyncio.wait_for(
        _request_codex_control(session, client, model_options=model_options),
        timeout=budget(5),
    )
    _assert_codex_refusal(session, response, model_options=model_options)
    assert session.codex.launches == 2
    assert session.codex.requests == []


@pytest.mark.parametrize("model_options", [False, True], ids=["settings", "model-options"])
async def test_codex_dead_backend_recovery_startup_timeout_keeps_settings(
    client: httpx.AsyncClient,
    native_session: _NativeSession,
    monkeypatch: pytest.MonkeyPatch,
    model_options: bool,
) -> None:
    session = native_session
    await session.codex.close()
    session.codex.ready_gate = asyncio.Event()
    monkeypatch.setattr(native_controls, "_CODEX_SETTINGS_READY_TIMEOUT_S", 0.1)
    monkeypatch.setattr(native_controls, "_CODEX_SETTINGS_READY_POLL_S", 0.005)
    response = await asyncio.wait_for(
        _request_codex_control(session, client, model_options=model_options),
        timeout=budget(2),
    )
    if model_options:
        _assert_codex_refusal(session, response, model_options=True)
    else:
        _assert_codex_unconfirmed(session, response)
    assert session.codex.launches == 2
    assert session.codex.requests == []


@pytest.mark.parametrize("clear_bridge", [False, True], ids=["stale-bridge", "missing-bridge"])
async def test_model_change_recovers_idle_reaped_codex_on_connected_runner(
    client: httpx.AsyncClient,
    native_session: _NativeSession,
    clear_bridge: bool,
) -> None:
    session = native_session
    await session.reap(clear_bridge=clear_bridge)
    response = await client.patch(
        f"/v1/sessions/{session.session_id}", json={"model_override": _REQUESTED_MODEL}
    )

    session.assert_applied(response)
    assert session.codex.launches == 2


@pytest.mark.parametrize("clear_bridge", [False, True], ids=["stale-bridge", "missing-bridge"])
async def test_reopening_terminal_allows_model_change_after_idle_reap(
    client: httpx.AsyncClient, native_session: _NativeSession, clear_bridge: bool
) -> None:
    session = native_session
    await session.reap(clear_bridge=clear_bridge)
    await session.reopen_terminal()
    response = await client.patch(
        f"/v1/sessions/{session.session_id}", json={"model_override": _REQUESTED_MODEL}
    )
    session.assert_applied(response)
    assert session.codex.launches == 2


def _observe_missing_bridge(
    monkeypatch: pytest.MonkeyPatch, session: _NativeSession
) -> asyncio.Event:
    observed = asyncio.Event()
    loop = asyncio.get_running_loop()
    read_state = bridge.read_bridge_state

    def read(bridge_dir: Path) -> bridge.CodexNativeBridgeState | None:
        state = read_state(bridge_dir)
        if bridge_dir == session.codex.bridge_dir and state is None:
            loop.call_soon_threadsafe(observed.set)
        return state

    monkeypatch.setattr(bridge, "read_bridge_state", read)
    return observed


async def _request_codex_control(
    session: _NativeSession, client: httpx.AsyncClient, *, model_options: bool
) -> httpx.Response:
    if model_options:
        return await session.runner.get(f"/v1/sessions/{session.session_id}/codex-model-options")
    return await client.patch(
        f"/v1/sessions/{session.session_id}", json={"model_override": _REQUESTED_MODEL}
    )


def _assert_codex_refusal(
    session: _NativeSession,
    response: httpx.Response,
    *,
    combined: bool = False,
    model_options: bool = False,
) -> None:
    assert response.status_code == 503, response.text
    if model_options:
        assert response.json()["error"] == "codex_native_model_options_failed"
        assert not any(event.get("type") == "response.error" for event in session.events)
    else:
        assert session.runner_replies[0].status_code == 503
        assert session.runner_replies[0].json()["error"] == "codex_native_settings_update_failed"
        if combined:
            assert "model and reasoning effort changes" in response.text
            assert "previous selections have been restored" in response.text
        else:
            errors = [
                event["error"] for event in session.events if event["type"] == "response.error"
            ]
            assert len(errors) == 1
            assert errors[0]["code"] == "model_change_not_applied"
            assert _REQUESTED_MODEL in errors[0]["message"]
    saved = session.store.get_conversation(session.session_id)
    assert saved.model_override == _PREVIOUS_MODEL
    assert saved.reasoning_effort == "high"
    assert bridge.read_codex_config_model(session.codex.bridge_dir) == _PREVIOUS_MODEL
    assert bridge.read_codex_config_effort(session.codex.bridge_dir) == "high"
    assert session.codex.applied_updates == []


def _assert_codex_unconfirmed(
    session: _NativeSession, response: httpx.Response, *, effort: str = "high"
) -> None:
    """The selection stays persisted for the next turn; nothing reached Codex yet."""
    assert response.status_code == 200, response.text
    assert session.runner_replies[0].status_code == 504
    assert session.runner_replies[0].json()["error"] == "codex_native_settings_update_timeout"
    assert not any(event.get("type") == "response.error" for event in session.events)
    saved = session.store.get_conversation(session.session_id)
    assert saved.model_override == _REQUESTED_MODEL
    assert saved.reasoning_effort == effort
    assert session.codex.applied_updates == []


@pytest.mark.parametrize("native_session", ["starting"], indirect=True)
async def test_model_change_waits_for_codex_startup(
    client: httpx.AsyncClient, native_session: _NativeSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = native_session
    assert session.codex.ready_gate is not None
    assert session.codex.server is not None
    assert session.terminals.get(session.session_id, "codex", "main") is not None
    assert not session.codex.ready.is_set()
    missing = _observe_missing_bridge(monkeypatch, session)
    change = asyncio.create_task(
        client.patch(
            f"/v1/sessions/{session.session_id}", json={"model_override": _REQUESTED_MODEL}
        )
    )
    try:
        await asyncio.wait_for(missing.wait(), timeout=budget(5))
        assert session.codex.applied_updates == []
        session.codex.ready_gate.set()
        await asyncio.wait_for(session.codex.ready.wait(), timeout=budget(5))
        response = await asyncio.wait_for(change, timeout=budget(5))
    finally:
        session.codex.ready_gate.set()
        change.cancel()
        await asyncio.gather(change, return_exceptions=True)

    assert session.codex.launches == 1
    session.assert_applied(response)


async def test_model_change_allows_cold_launch_before_waiting_for_bridge(
    client: httpx.AsyncClient,
    native_session: _NativeSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = native_session
    await session.reap(clear_bridge=True)
    monkeypatch.setattr(native_controls, "_CODEX_SETTINGS_READY_TIMEOUT_S", 0.05)
    monkeypatch.setattr(native_controls, "_CODEX_SETTINGS_LAUNCH_TIMEOUT_S", budget(10))
    launch = native_runtime._auto_create_codex_terminal
    launch_started = asyncio.Event()
    release_launch = asyncio.Event()
    launch_cancelled = asyncio.Event()

    async def delayed_launch(*args: Any, **kwargs: Any) -> SessionResourceView:
        launch_started.set()
        try:
            await release_launch.wait()
            return await launch(*args, **kwargs)
        except asyncio.CancelledError:
            launch_cancelled.set()
            raise

    monkeypatch.setattr(native_runtime, "_auto_create_codex_terminal", delayed_launch)
    change = asyncio.create_task(
        client.patch(
            f"/v1/sessions/{session.session_id}", json={"model_override": _REQUESTED_MODEL}
        )
    )
    try:
        await asyncio.wait_for(launch_started.wait(), timeout=budget(2))
        await asyncio.sleep(0.1)
        assert not change.done(), "Bridge readiness must not cancel an in-progress cold launch"
        assert not launch_cancelled.is_set()
        release_launch.set()
        response = await asyncio.wait_for(change, timeout=budget(2))
    finally:
        release_launch.set()
        change.cancel()
        await asyncio.gather(change, return_exceptions=True)

    session.assert_applied(response)
    assert session.codex.launches == 2


@pytest.mark.parametrize(
    "stop", ["launch-timeout", "legacy-timeout", "rollback-aware-timeout", "caller-cancel"]
)
async def test_stopping_cold_settings_launch_cancels_it_and_allows_retry(
    client: httpx.AsyncClient,
    native_session: _NativeSession,
    monkeypatch: pytest.MonkeyPatch,
    stop: str,
) -> None:
    session = native_session
    await session.reap(clear_bridge=True)
    monkeypatch.setattr(native_controls, "_CODEX_SETTINGS_READY_TIMEOUT_S", 0.05)
    monkeypatch.setattr(
        native_controls,
        "_CODEX_SETTINGS_LAUNCH_TIMEOUT_S",
        0.05 if stop == "launch-timeout" else budget(10),
    )
    launch = native_runtime._auto_create_codex_terminal
    launch_started = asyncio.Event()
    launch_cancelled = asyncio.Event()

    async def stalled_launch(*_args: Any, **_kwargs: Any) -> SessionResourceView:
        launch_started.set()
        try:
            await asyncio.Event().wait()
        finally:
            launch_cancelled.set()
        raise AssertionError("A cancelled launch cannot register a terminal")

    monkeypatch.setattr(native_runtime, "_auto_create_codex_terminal", stalled_launch)
    change = asyncio.create_task(
        client.patch(
            f"/v1/sessions/{session.session_id}", json={"model_override": _REQUESTED_MODEL}
        )
        if stop == "launch-timeout"
        else session.runner.post(
            f"/v1/sessions/{session.session_id}/events",
            json={
                "type": "model_change",
                "model": _REQUESTED_MODEL,
                **({"rollback_on_refusal": True} if stop == "rollback-aware-timeout" else {}),
            },
        )
    )
    try:
        await asyncio.wait_for(launch_started.wait(), timeout=budget(2))
        if stop != "caller-cancel":
            response = await asyncio.wait_for(change, timeout=budget(2))
            if stop == "launch-timeout":
                _assert_codex_unconfirmed(session, response)
            else:
                assert response.status_code == 504, response.text
                assert response.json()["error"] == "codex_native_settings_update_timeout"
            assert session.codex.requests == []
        else:
            change.cancel()
            await asyncio.gather(change, return_exceptions=True)
            assert change.cancelled()
        await asyncio.wait_for(launch_cancelled.wait(), timeout=budget(2))
        assert session.terminals.get(session.session_id, "codex", "main") is None
        assert session.session_id not in native_runtime._AUTO_CODEX_APP_SERVERS
        assert session.codex.launches == 1
        assert session.codex.requests == []
    finally:
        change.cancel()
        await asyncio.gather(change, return_exceptions=True)

    monkeypatch.setattr(native_runtime, "_auto_create_codex_terminal", launch)
    response = await client.patch(
        f"/v1/sessions/{session.session_id}", json={"model_override": _REQUESTED_MODEL}
    )
    assert response.status_code == 200, response.text
    session.assert_settings(_REQUESTED_MODEL)
    assert len(session.codex.applied_updates) == 1
    assert session.codex.launches == 2


@pytest.mark.parametrize("native_session", ["starting"], indirect=True)
async def test_model_change_succeeds_after_delayed_codex_startup(
    client: httpx.AsyncClient, native_session: _NativeSession
) -> None:
    session = native_session
    assert session.codex.ready_gate is not None
    assert bridge.read_bridge_state(session.codex.bridge_dir) is None
    session.codex.ready_gate.set()
    await asyncio.wait_for(session.codex.ready.wait(), timeout=budget(5))
    response = await client.patch(
        f"/v1/sessions/{session.session_id}", json={"model_override": _REQUESTED_MODEL}
    )
    session.assert_applied(response)
    assert session.codex.launches == 1


@pytest.mark.parametrize("native_session", ["starting"], indirect=True)
@pytest.mark.parametrize("selection", ["model", "effort", "model-and-effort"])
async def test_codex_settings_forward_uses_startup_budget(
    client: httpx.AsyncClient,
    native_session: _NativeSession,
    monkeypatch: pytest.MonkeyPatch,
    selection: str,
) -> None:
    session = native_session
    assert session.codex.ready_gate is not None
    monkeypatch.setattr(routes_core, "_TUI_INJECT_FORWARD_TIMEOUT_S", 0.05)
    settings_timeout_s = routes_core._CODEX_SETTINGS_FORWARD_TIMEOUT_S
    missing = _observe_missing_bridge(monkeypatch, session)
    post = session.runner.post
    forward_timeouts: list[float] = []

    async def timed_post(url: str, **kwargs: Any) -> httpx.Response:
        forward_timeouts.append(kwargs["timeout"])
        # ASGITransport doesn't enforce HTTP timeouts; use the actual forward
        # budget here so a premature public rollback is observable.
        try:
            return await asyncio.wait_for(post(url, **kwargs), timeout=kwargs["timeout"])
        except TimeoutError as exc:
            raise httpx.ReadTimeout("Runner response exceeded its forward budget") from exc

    monkeypatch.setattr(session.runner, "post", timed_post)
    settings = {}
    if "model" in selection:
        settings["model_override"] = _REQUESTED_MODEL
    if "effort" in selection:
        settings["reasoning_effort"] = "low"
    change = asyncio.create_task(client.patch(f"/v1/sessions/{session.session_id}", json=settings))
    try:
        await asyncio.wait_for(missing.wait(), timeout=budget(5))
        assert forward_timeouts == [settings_timeout_s]
        assert not change.done()
        assert session.codex.applied_updates == []
        session.codex.ready_gate.set()
        response = await asyncio.wait_for(change, timeout=budget(5))
    finally:
        session.codex.ready_gate.set()
        change.cancel()
        await asyncio.gather(change, return_exceptions=True)
    assert response.status_code == 200, response.text
    session.assert_settings(
        _REQUESTED_MODEL if "model" in selection else _PREVIOUS_MODEL,
        "low" if "effort" in selection else "high",
    )
    assert len(session.codex.applied_updates) == 1
    assert session.codex.launches == 1
    assert not any(event["type"] == "response.error" for event in session.events)


@pytest.mark.parametrize("native_session", ["starting"], indirect=True)
@pytest.mark.parametrize("combined", [False, True], ids=["model", "model-and-effort"])
async def test_codex_startup_timeout_keeps_settings_for_the_next_turn(
    client: httpx.AsyncClient,
    native_session: _NativeSession,
    monkeypatch: pytest.MonkeyPatch,
    combined: bool,
) -> None:
    session = native_session
    assert session.codex.ready_gate is not None
    monkeypatch.setattr(native_controls, "_CODEX_SETTINGS_READY_TIMEOUT_S", 0.1)
    monkeypatch.setattr(native_controls, "_CODEX_SETTINGS_READY_POLL_S", 0.005)
    selection = {"model_override": _REQUESTED_MODEL}
    if combined:
        selection["reasoning_effort"] = "low"
    response = await asyncio.wait_for(
        client.patch(f"/v1/sessions/{session.session_id}", json=selection), timeout=budget(2)
    )
    _assert_codex_unconfirmed(session, response, effort="low" if combined else "high")
    assert session.codex.requests == []
    assert session.codex.launches == 1

    session.codex.ready_gate.set()
    await asyncio.wait_for(session.codex.ready.wait(), timeout=budget(2))
    response = await client.patch(
        f"/v1/sessions/{session.session_id}", json={**selection, "model_override": _LATEST_MODEL}
    )
    session.assert_applied(response, model=_LATEST_MODEL, effort="low" if combined else "high")
    assert session.codex.launches == 1


@pytest.mark.parametrize("native_session", ["starting"], indirect=True)
async def test_cancelling_codex_readiness_wait_releases_settings_lock(
    client: httpx.AsyncClient, native_session: _NativeSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = native_session
    assert session.codex.ready_gate is not None
    missing = _observe_missing_bridge(monkeypatch, session)
    change = asyncio.create_task(
        session.runner.post(
            f"/v1/sessions/{session.session_id}/events",
            json={"type": "model_change", "model": _REQUESTED_MODEL, "rollback_on_refusal": True},
        )
    )
    try:
        await asyncio.wait_for(missing.wait(), timeout=budget(2))
    finally:
        change.cancel()
        await asyncio.gather(change, return_exceptions=True)
    assert change.cancelled()
    assert session.codex.applied_updates == []
    assert bridge.read_codex_config_model(session.codex.bridge_dir) == _PREVIOUS_MODEL

    session.codex.ready_gate.set()
    await asyncio.wait_for(session.codex.ready.wait(), timeout=budget(2))
    response = await asyncio.wait_for(
        client.patch(f"/v1/sessions/{session.session_id}", json={"model_override": _LATEST_MODEL}),
        timeout=budget(2),
    )
    session.assert_applied(response, model=_LATEST_MODEL)
    assert session.codex.launches == 1


async def test_codex_relaunch_failure_refuses_settings_and_allows_retry(
    client: httpx.AsyncClient, native_session: _NativeSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = native_session
    await session.reap(clear_bridge=False)
    launch = native_runtime._auto_create_codex_terminal
    monkeypatch.setattr(
        native_runtime,
        "_auto_create_codex_terminal",
        AsyncMock(side_effect=RuntimeError("Codex failed to start")),
    )
    response = await asyncio.wait_for(
        client.patch(
            f"/v1/sessions/{session.session_id}", json={"model_override": _REQUESTED_MODEL}
        ),
        timeout=budget(2),
    )
    _assert_codex_refusal(session, response)
    assert session.codex.requests == []
    assert session.codex.launches == 1

    monkeypatch.setattr(native_runtime, "_auto_create_codex_terminal", launch)
    response = await client.patch(
        f"/v1/sessions/{session.session_id}", json={"model_override": _REQUESTED_MODEL}
    )
    assert response.status_code == 200, response.text
    session.assert_settings(_REQUESTED_MODEL)
    assert len(session.codex.applied_updates) == 1
    assert session.codex.launches == 2


@pytest.mark.parametrize(
    "error",
    [
        {"code": -32600, "message": "model not found: gpt-6-sol"},
        {"code": -32603, "message": "thread not found: thread_idle_reap"},
        {"code": -32600, "message": "thread not found: thread_other"},
    ],
    ids=["other-refusal", "other-code", "other-thread"],
)
async def test_codex_other_settings_rejections_are_not_retried(
    client: httpx.AsyncClient, native_session: _NativeSession, error: dict[str, Any]
) -> None:
    session = native_session
    session.codex.response_errors["thread/settings/update"] = [error]
    response = await client.patch(
        f"/v1/sessions/{session.session_id}", json={"model_override": _REQUESTED_MODEL}
    )
    _assert_codex_refusal(session, response)
    assert session.codex.rpc_errors == [error]
    assert [method for method, _ in session.codex.requests if method.startswith("thread/")] == [
        "thread/settings/update"
    ]
    assert session.codex.launches == 1


@pytest.mark.parametrize("refused", ["resume", "retry"])
async def test_codex_unloaded_thread_recovery_refusal_does_not_loop(
    client: httpx.AsyncClient, native_session: _NativeSession, refused: str
) -> None:
    session = native_session
    session.codex.loaded_threads.clear()
    missing_thread = {"code": -32600, "message": f"thread not found: {session.codex.thread_id}"}
    error = {"code": -32600, "message": "saved thread is unavailable"}
    if refused == "resume":
        session.codex.response_errors["thread/resume"] = [error]
    else:
        session.codex.response_errors["thread/settings/update"] = [missing_thread, error]
    response = await client.patch(
        f"/v1/sessions/{session.session_id}",
        json={"model_override": _REQUESTED_MODEL, "reasoning_effort": "low"},
    )
    _assert_codex_refusal(session, response, combined=True)
    assert session.codex.rpc_errors == [missing_thread, error]
    expected = ["thread/settings/update", "thread/resume"]
    if refused == "retry":
        expected.append("thread/settings/update")
    assert [
        method for method, _ in session.codex.requests if method.startswith("thread/")
    ] == expected
    assert session.codex.launches == 1
    assert session.codex.saved_threads[session.codex.thread_id] == {
        "model": _PREVIOUS_MODEL,
        "effort": "high",
    }


@pytest.mark.parametrize("native_session", ["starting"], indirect=True)
async def test_codex_readiness_wait_rejects_another_sessions_bridge(
    client: httpx.AsyncClient, native_session: _NativeSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = native_session
    missing = _observe_missing_bridge(monkeypatch, session)
    change = asyncio.create_task(
        client.patch(
            f"/v1/sessions/{session.session_id}", json={"model_override": _REQUESTED_MODEL}
        )
    )
    try:
        await asyncio.wait_for(missing.wait(), timeout=budget(2))
        bridge.write_bridge_state(
            session.codex.bridge_dir,
            bridge.CodexNativeBridgeState(
                session_id="another-session",
                thread_id="another-thread",
                socket_path=session.codex.transport,
                codex_home=str(bridge.codex_home_for_bridge_dir(session.codex.bridge_dir)),
            ),
        )
        response = await asyncio.wait_for(change, timeout=budget(2))
    finally:
        change.cancel()
        await asyncio.gather(change, return_exceptions=True)
    _assert_codex_refusal(session, response)
    assert session.codex.requests == []
    assert session.codex.launches == 1


@pytest.mark.parametrize("combined", [False, True], ids=["model", "model-and-effort"])
async def test_model_change_recovers_unloaded_codex_thread(
    client: httpx.AsyncClient,
    native_session: _NativeSession,
    combined: bool,
) -> None:
    session = native_session
    session.codex.loaded_threads.clear()
    assert session.codex.server is not None
    assert bridge.read_bridge_state(session.codex.bridge_dir) is not None
    selection = {"model_override": _REQUESTED_MODEL}
    if combined:
        selection["reasoning_effort"] = "low"
    response = await client.patch(f"/v1/sessions/{session.session_id}", json=selection)

    session.assert_applied(response, effort="low" if combined else "high")
    assert session.codex.launches == 1
    assert session.codex.rpc_errors == [
        {"code": -32600, "message": f"thread not found: {session.codex.thread_id}"}
    ]
    assert [request for request in session.codex.requests if request[0] == "thread/resume"] == [
        ("thread/resume", {"threadId": session.codex.thread_id, "excludeTurns": True})
    ]


async def test_resuming_codex_thread_allows_combined_model_and_effort_change(
    client: httpx.AsyncClient, native_session: _NativeSession
) -> None:
    session = native_session
    session.codex.loaded_threads.clear()
    rpc = app_server.client_for_transport(session.codex.transport)
    try:
        await rpc.connect()
        await rpc.request("thread/resume", {"threadId": session.codex.thread_id})
    finally:
        await rpc.close()
    response = await client.patch(
        f"/v1/sessions/{session.session_id}",
        json={"model_override": _REQUESTED_MODEL, "reasoning_effort": "low"},
    )
    session.assert_applied(response, effort="low")
    assert session.codex.launches == 1
    assert session.codex.rpc_errors == []


async def test_rapid_model_picks_after_idle_reap_recover_once(
    client: httpx.AsyncClient, native_session: _NativeSession
) -> None:
    session = native_session
    await session.reap(clear_bridge=False)
    models = [_REQUESTED_MODEL, _LATEST_MODEL] * 3
    responses = []
    for model in models:
        response = await client.patch(
            f"/v1/sessions/{session.session_id}", json={"model_override": model}
        )
        responses.append(response)

    assert [response.status_code for response in responses] == [200] * len(models)
    assert session.codex.launches == 2
    assert [update["model"] for update in session.codex.applied_updates] == models
    session.assert_settings(_LATEST_MODEL)
    assert not any(event["type"] == "response.error" for event in session.events)


async def test_overlapping_model_picks_during_recovery_keep_the_latest_selection(
    client: httpx.AsyncClient, native_session: _NativeSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = native_session
    await session.reap(clear_bridge=True)
    session.codex.ready_gate = asyncio.Event()
    missing = _observe_missing_bridge(monkeypatch, session)
    release_reply = asyncio.Event()
    latest_waiting = asyncio.Event()
    held_first_reply = False
    live_change = routes_core._live_settings_change(session.session_id)
    acquire = live_change.lock.acquire

    async def observe_acquire() -> bool:
        if live_change.lock.locked():
            latest_waiting.set()
        return await acquire()

    monkeypatch.setattr(live_change.lock, "acquire", observe_acquire)

    async def hold_first_reply(response: httpx.Response) -> None:
        nonlocal held_first_reply
        if response.request.url.path.endswith("/events") and not held_first_reply:
            held_first_reply = True
            await release_reply.wait()

    session.runner.event_hooks["response"].append(hold_first_reply)
    first = asyncio.create_task(
        client.patch(
            f"/v1/sessions/{session.session_id}", json={"model_override": _REQUESTED_MODEL}
        )
    )
    tasks = [first]
    try:
        await asyncio.wait_for(missing.wait(), timeout=budget(5))
        tasks.append(
            asyncio.create_task(
                client.patch(
                    f"/v1/sessions/{session.session_id}", json={"model_override": _LATEST_MODEL}
                )
            )
        )
        await asyncio.wait_for(latest_waiting.wait(), timeout=budget(5))
        assert not any(task.done() for task in tasks)
        session.codex.ready_gate.set()
        await asyncio.wait_for(session.codex.ready.wait(), timeout=budget(5))
        release_reply.set()
        earlier, latest = await asyncio.wait_for(asyncio.gather(*tasks), timeout=budget(10))
    finally:
        session.codex.ready_gate.set()
        release_reply.set()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        session.runner.event_hooks["response"].remove(hold_first_reply)

    assert latest.status_code == 200, latest.text
    assert latest.json()["model_override"] == _LATEST_MODEL
    session.assert_settings(_LATEST_MODEL)
    assert session.codex.launches == 2
    updates = [update["model"] for update in session.codex.applied_updates]
    errors = [event["error"] for event in session.events if event["type"] == "response.error"]
    assert earlier.status_code == 200, earlier.text
    assert updates == [_REQUESTED_MODEL, _LATEST_MODEL]
    assert errors == []
