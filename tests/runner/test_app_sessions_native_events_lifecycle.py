"""Tests for native session lifecycle, status, interrupt, and stop events."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import sys
import threading
import uuid
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
import uvicorn

from omnigent.entities.session_resources import SessionResourceView
from omnigent.harnesses.claude_native import bridge as claude_native_bridge
from omnigent.harnesses.claude_native.bridge import (
    bridge_dir_for_conversation_id,
)
from omnigent.harnesses.codex_native import bridge as codex_native_bridge
from omnigent.harnesses.codex_native.side_chat import (
    SideChatEffortUnavailable,
    SideChatValidationError,
)
from omnigent.harnesses.cursor_native import bridge as cursor_native_bridge
from omnigent.harnesses.cursor_native import main as cursor_native
from omnigent.harnesses.kiro_native import bridge as kiro_native_bridge
from omnigent.harnesses.kiro_native import main as kiro_native
from omnigent.runner import create_runner_app, model_option_routes, subagent_work
from omnigent.runner.resource_registry import (
    KIRO_NATIVE_TERMINAL_ROLE,
    TerminalExitEvent,
    TerminalLifecycle,
)
from omnigent.spec.types import AgentSpec, ExecutorSpec
from omnigent.terminals import TerminalRegistry
from tests._helpers.polling import poll_until_async
from tests.budgets import budget
from tests.runner.conftest import (
    _build_app_for_spec,
    _drain_session_event_queue,
    _FakeProcessManager,
    _runner_client,
    _ScriptedHarnessClient,
)
from tests.runner.helpers import NullServerClient
from tests.runner.native_helpers import _harness_spec


class _EventRecordingServerClient(NullServerClient):
    """Records Omnigent ``external_*`` event POSTs for assertion.

    Subclasses :class:`NullServerClient` so all other runner→AP calls still
    succeed silently; captures ``external_conversation_item`` bodies so a
    test can assert that NO interrupt marker was persisted, and
    ``external_mcp_startup`` bodies so Stop tests can assert the cancelled
    MCP map was published.
    """

    def __init__(self) -> None:
        self.posted_items: list[dict[str, Any]] = []
        self.posted_mcp_startup: list[dict[str, Any]] = []

    async def post(self, url: str, **kwargs: Any) -> NullServerClient._Response:
        """Record ``external_conversation_item`` / ``external_mcp_startup`` bodies."""
        del url
        body = kwargs.get("json")
        if isinstance(body, dict) and body.get("type") == "external_conversation_item":
            self.posted_items.append(body.get("data") or {})
        if isinstance(body, dict) and body.get("type") == "external_mcp_startup":
            self.posted_mcp_startup.append(body.get("data") or {})
        return self._Response()


class _RecordingCodexAppServerClient:
    """
    Test double for Codex app-server JSON-RPC controls.

    :param transport: Transport passed to
        :func:`omnigent.harnesses.codex_native.app_server.client_for_transport`, e.g.
        ``"ws://127.0.0.1:1234"``.
    :param client_name: App-server client name, e.g.
        ``"omnigent-codex-native-runner"``.
    """

    def __init__(self, transport: str, client_name: str) -> None:
        self.transport = transport
        self.client_name = client_name
        self.connected = False
        self.closed = False
        self.requests: list[tuple[str, dict[str, Any]]] = []
        self.model_list_responses: list[dict[str, Any]] = []

    async def connect(self) -> None:
        """
        Mark the fake client connected.

        :returns: None.
        """
        self.connected = True

    async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        """
        Capture a JSON-RPC request.

        :param method: JSON-RPC method, e.g. ``"turn/interrupt"``.
        :param params: JSON-RPC params, e.g.
            ``{"threadId": "thread_123", "turnId": "turn_123"}``.
        :returns: Empty successful JSON-RPC result.
        """
        self.requests.append((method, params))
        if method == "model/list" and self.model_list_responses:
            return self.model_list_responses.pop(0)
        return {"result": {}}

    async def close(self) -> None:
        """
        Mark the fake client closed.

        :returns: None.
        """
        self.closed = True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "event_payload,expected_params",
    [
        (
            {"type": "model_change", "model": "gpt-5.4"},
            {"threadId": "thread_codex", "model": "gpt-5.4"},
        ),
        (
            {"type": "effort_change", "effort": "xhigh"},
            {"threadId": "thread_codex", "effort": "xhigh"},
        ),
        (
            {"type": "plan_mode_change", "enabled": True},
            {
                "threadId": "thread_codex",
                "collaborationMode": {
                    "mode": "plan",
                    "settings": {
                        "model": "gpt-5.4",
                        "reasoning_effort": None,
                        "developer_instructions": None,
                    },
                },
            },
        ),
    ],
    ids=["model_change", "effort_change", "plan_mode_change"],
)
async def test_events_codex_native_settings_change_uses_thread_settings_update(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    event_payload: dict[str, Any],
    expected_params: dict[str, Any],
) -> None:
    """
    Codex-native model / effort updates call ``thread/settings/update``.

    The web UI persists model and effort through Omnigent's normal session
    PATCH path. The runner must translate the forwarded control event into
    Codex app-server's structured settings RPC, not type into the terminal or
    204 as a no-op. The update is a next-turn setting: it is valid even when
    no active turn id is recorded.
    """
    from omnigent.harnesses.codex_native import app_server as codex_native_app_server

    conv_id = "524fe55f9d5a7f66fec5c5401a930b84"
    monkeypatch.setattr(codex_native_bridge, "_BRIDGE_ROOT", tmp_path / "codex-bridge")
    bridge_dir = codex_native_bridge.bridge_dir_for_bridge_id(conv_id)
    codex_native_bridge.write_bridge_state(
        bridge_dir,
        codex_native_bridge.CodexNativeBridgeState(
            session_id=conv_id,
            socket_path="ws://127.0.0.1:43210",
            thread_id="thread_codex",
            codex_home=str(tmp_path / "codex-home"),
            active_turn_id=None,
        ),
    )

    fake_client = _RecordingCodexAppServerClient(
        transport="ws://127.0.0.1:43210",
        client_name="omnigent-codex-native-runner",
    )

    def _fake_client_for_transport(
        transport: str,
        *,
        client_name: str = "omnigent",
    ) -> _RecordingCodexAppServerClient:
        """
        Return the fake Codex app-server client for the recorded bridge state.

        :param transport: App-server transport from bridge state, e.g.
            ``"ws://127.0.0.1:43210"``.
        :param client_name: Client name supplied by the runner, e.g.
            ``"omnigent-codex-native-runner"``.
        :returns: Fake client that records JSON-RPC calls.
        """
        assert transport == fake_client.transport
        assert client_name == fake_client.client_name
        return fake_client

    monkeypatch.setattr(
        codex_native_app_server,
        "client_for_transport",
        _fake_client_for_transport,
    )

    codex_native_spec = _harness_spec("codex-native", model="gpt-5.4")

    app, _ = await _build_app_for_spec(codex_native_spec)

    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={"session_id": conv_id, "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb"},
        )
        assert create_resp.status_code == 201, create_resp.text

        resp = await client.post(
            f"/v1/sessions/{conv_id}/events",
            json=event_payload,
        )

    assert resp.status_code == 204, (
        f"codex-native {event_payload['type']} must return 204; "
        f"got {resp.status_code}: {resp.text}"
    )
    assert fake_client.connected
    assert fake_client.closed
    if event_payload["type"] == "effort_change":
        assert "effort change without a known model skips validation" in caplog.text
    assert fake_client.requests == [
        ("thread/settings/update", expected_params),
    ], (
        f"codex-native {event_payload['type']} must call thread/settings/update "
        f"with next-turn settings; got {fake_client.requests!r}."
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "event_payload",
    [
        {"type": "effort_change", "effort": 5},
        {"type": "model_change", "model": "gpt-5.4", "effort": ["high"]},
    ],
)
async def test_codex_native_controls_reject_non_string_effort(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    event_payload: dict[str, Any],
) -> None:
    """Both settings controls reject a malformed effort before contacting Codex."""
    conv_id = "8d1f9a3c2b7e4c5d9a0b1c2d3e4f5a6b"
    monkeypatch.setattr(codex_native_bridge, "_BRIDGE_ROOT", tmp_path / "codex-bridge")
    app, _ = await _build_app_for_spec(_harness_spec("codex-native", model="gpt-5.4"))

    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={"session_id": conv_id, "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb"},
        )
        assert create_resp.status_code == 201, create_resp.text
        resp = await client.post(f"/v1/sessions/{conv_id}/events", json=event_payload)

    assert resp.status_code == 400, resp.text
    assert resp.json() == {
        "error": "invalid_input",
        "detail": "Body 'effort' must be a string or null",
    }


@pytest.mark.asyncio
async def test_codex_native_reset_without_a_current_model_is_rejected_before_connecting(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """An unsatisfiable native reset is invalid input and must not open a connection."""
    from omnigent.harnesses.codex_native import app_server as codex_native_app_server
    from omnigent.runner import app as runner_app
    from omnigent.runner.native_controls import NativeControls, build_native_controls

    conv_id = uuid.uuid4().hex
    monkeypatch.setattr(codex_native_bridge, "_BRIDGE_ROOT", tmp_path)
    bridge_dir = codex_native_bridge.bridge_dir_for_bridge_id(conv_id)
    codex_home = codex_native_bridge.codex_home_for_bridge_dir(bridge_dir)
    codex_home.mkdir(parents=True)
    (codex_home / "config.toml").write_text('model_reasoning_effort = "xhigh"\n')
    codex_native_bridge.write_bridge_state(
        bridge_dir,
        codex_native_bridge.CodexNativeBridgeState(
            session_id=conv_id,
            socket_path=str(tmp_path / "codex.sock"),
            thread_id="thread_codex",
            codex_home=str(codex_home),
        ),
    )
    factory = Mock()
    monkeypatch.setattr(codex_native_app_server, "client_for_transport", factory)
    remembered_efforts: dict[str, str] = {}

    def capture_controls(**kwargs: Any) -> NativeControls:
        nonlocal remembered_efforts
        remembered_efforts = kwargs["_session_reasoning_effort"]
        return build_native_controls(**kwargs)

    monkeypatch.setattr(runner_app, "build_native_controls", capture_controls)
    app, _ = await _build_app_for_spec(_harness_spec("codex-native", model="gpt-5.4"))
    async with _runner_client(app) as client:
        created = await client.post(
            "/v1/sessions", json={"session_id": conv_id, "agent_id": uuid.uuid4().hex}
        )
        assert created.status_code == 201, created.text
        remembered_efforts[conv_id] = "xhigh"
        response = await client.post(
            f"/v1/sessions/{conv_id}/events", json={"type": "effort_change", "effort": None}
        )

    assert response.status_code == 400, response.text
    assert response.json()["error"] == "invalid_input"
    assert "requires a current model" in response.json()["detail"]
    factory.assert_not_called()
    assert remembered_efforts[conv_id] == "xhigh"
    assert codex_native_bridge.read_codex_config_effort(bridge_dir) == "xhigh"


@pytest.mark.asyncio
@pytest.mark.parametrize("stalled", ["connect", "update", "resume", "retry", "close"])
async def test_codex_native_settings_update_times_out_and_releases_the_lock(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    stalled: str,
) -> None:
    """Only a pending write is unconfirmed; all timeout paths release the settings lock."""
    from omnigent.harnesses.codex_native import app_server as codex_native_app_server
    from omnigent.runner import native_controls, turn_routing

    conv_id = "1f2e3d4c5b6a49788796a5b4c3d2e1f0"
    monkeypatch.setattr(codex_native_bridge, "_BRIDGE_ROOT", tmp_path / "codex-bridge")
    codex_native_bridge.write_bridge_state(
        codex_native_bridge.bridge_dir_for_bridge_id(conv_id),
        codex_native_bridge.CodexNativeBridgeState(
            session_id=conv_id,
            socket_path="ws://127.0.0.1:43210",
            thread_id="thread_codex",
            codex_home=str(tmp_path / "codex-home"),
            active_turn_id=None,
        ),
    )
    monkeypatch.setattr(turn_routing, "SETTINGS_UPDATE_TIMEOUT_S", 0.05)
    monkeypatch.setattr(native_controls, "_CODEX_SETTINGS_CLOSE_TIMEOUT_S", 0.05)
    stall = {"active": True}

    class _StallingClient(_RecordingCodexAppServerClient):
        rejected_unloaded_thread = False

        async def connect(self) -> None:
            if stalled == "connect" and stall["active"]:
                await asyncio.Event().wait()
            await super().connect()

        async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
            if stall["active"]:
                if method == "thread/settings/update":
                    if stalled in {"resume", "retry"} and not self.rejected_unloaded_thread:
                        self.rejected_unloaded_thread = True
                        raise codex_native_app_server.CodexAppServerResponseError(
                            {"code": -32600, "message": "thread not found: thread_codex"}
                        )
                    if stalled in {"update", "retry"}:
                        await asyncio.Event().wait()
                elif method == "thread/resume" and stalled == "resume":
                    await asyncio.Event().wait()
            return await super().request(method, params)

        async def close(self) -> None:
            await super().close()
            if stalled == "close" and stall["active"]:
                await asyncio.Event().wait()

    clients: list[_StallingClient] = []

    def _fake_client_for_transport(
        transport: str, *, client_name: str = "omnigent"
    ) -> _StallingClient:
        clients.append(_StallingClient(transport=transport, client_name=client_name))
        return clients[-1]

    monkeypatch.setattr(
        codex_native_app_server, "client_for_transport", _fake_client_for_transport
    )
    app, _ = await _build_app_for_spec(_harness_spec("codex-native", model="gpt-5.4"))

    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={"session_id": conv_id, "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb"},
        )
        assert create_resp.status_code == 201, create_resp.text
        stalled_resp = await client.post(
            f"/v1/sessions/{conv_id}/events",
            json={"type": "effort_change", "effort": "high", "rollback_on_refusal": True},
        )
        stall["active"] = False
        next_resp = await client.post(
            f"/v1/sessions/{conv_id}/events", json={"type": "effort_change", "effort": "low"}
        )

    expected_status = {"connect": 503, "update": 504, "resume": 503, "retry": 504, "close": 204}
    assert stalled_resp.status_code == expected_status[stalled], stalled_resp.text
    assert next_resp.status_code == 204, next_resp.text
    assert all(stalled_client.closed for stalled_client in clients)
    assert clients[-1].requests == [
        ("thread/settings/update", {"threadId": "thread_codex", "effort": "low"})
    ]


@pytest.mark.asyncio
async def test_codex_native_late_settings_ack_still_reaches_an_older_server(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A server without timeout negotiation gets a late confirmation, not an early 504."""
    from omnigent.harnesses.codex_native import app_server as codex_native_app_server
    from omnigent.runner import native_controls, turn_routing

    conv_id = uuid.uuid4().hex
    monkeypatch.setattr(codex_native_app_server, "_effort_catalog_cache", {})
    monkeypatch.setattr(codex_native_bridge, "_BRIDGE_ROOT", tmp_path)
    bridge_dir = codex_native_bridge.bridge_dir_for_bridge_id(conv_id)
    codex_home = codex_native_bridge.codex_home_for_bridge_dir(bridge_dir)
    codex_home.mkdir(parents=True)
    (codex_home / "config.toml").write_text('model = "gpt-6-sol"\n')
    codex_native_bridge.write_bridge_state(
        bridge_dir,
        codex_native_bridge.CodexNativeBridgeState(
            session_id=conv_id,
            socket_path=str(tmp_path / "codex.sock"),
            thread_id="thread_codex",
            codex_home=str(codex_home),
        ),
    )
    monkeypatch.setattr(turn_routing, "SETTINGS_UPDATE_TIMEOUT_S", 0.05)
    monkeypatch.setattr(native_controls, "_LEGACY_SERVER_UPDATE_TIMEOUT_S", 5.0)
    acknowledge = asyncio.Event()

    class LateClient(_RecordingCodexAppServerClient):
        async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
            if method == "thread/settings/update":
                await acknowledge.wait()
            return await super().request(method, params)

    monkeypatch.setattr(
        codex_native_app_server,
        "client_for_transport",
        lambda transport, **kwargs: LateClient(transport, "late-ack"),
    )
    app, _ = await _build_app_for_spec(_harness_spec("codex-native", model="gpt-6-sol"))
    async with _runner_client(app) as client:
        created = await client.post(
            "/v1/sessions", json={"session_id": conv_id, "agent_id": uuid.uuid4().hex}
        )
        assert created.status_code == 201, created.text
        switch = asyncio.create_task(
            client.post(
                f"/v1/sessions/{conv_id}/events",
                json={"type": "model_change", "model": "gpt-5.4"},
            )
        )
        try:
            done, _ = await asyncio.wait({switch}, timeout=0.3)
            assert not done, "an older server must not receive an unconfirmed timeout"
        finally:
            acknowledge.set()
        response = await asyncio.wait_for(switch, timeout=2)

    assert response.status_code == 204, response.text
    assert codex_native_bridge.read_codex_config_model(bridge_dir) == "gpt-5.4"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mirror_recovers", "expected_config_effort"),
    [
        pytest.param(False, "medium", id="write_still_failing"),
        pytest.param(True, "xhigh", id="write_retried"),
    ],
)
async def test_codex_native_model_switch_inherits_an_effort_whose_config_write_failed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    mirror_recovers: bool,
    expected_config_effort: str,
) -> None:
    """A model-only switch keeps the applied effort even when the config still has the old one."""
    from omnigent.harnesses.codex_native import app_server as codex_native_app_server

    conv_id = uuid.uuid4().hex
    transport = str(tmp_path / "codex.sock")
    monkeypatch.setattr(codex_native_app_server, "_effort_catalog_cache", {})
    monkeypatch.setattr(codex_native_bridge, "_BRIDGE_ROOT", tmp_path)
    bridge_dir = codex_native_bridge.bridge_dir_for_bridge_id(conv_id)
    codex_home = codex_native_bridge.codex_home_for_bridge_dir(bridge_dir)
    codex_home.mkdir(parents=True)
    (codex_home / "config.toml").write_text(
        'model = "gpt-6-sol"\nmodel_reasoning_effort = "medium"\n'
    )
    codex_native_bridge.write_bridge_state(
        bridge_dir,
        codex_native_bridge.CodexNativeBridgeState(
            session_id=conv_id,
            socket_path=transport,
            thread_id="thread_codex",
            codex_home=str(codex_home),
        ),
    )
    fake = _RecordingCodexAppServerClient(transport, "effort-test")
    fake.model_list_responses = [
        {
            "result": {
                "data": [
                    {
                        "id": model,
                        "supportedReasoningEfforts": [
                            {"reasoningEffort": value} for value in levels
                        ],
                    }
                    for model, levels in [
                        ("gpt-5.4", ["low", "medium", "high", "xhigh"]),
                        ("gpt-6-sol", ["low", "medium", "high", "xhigh", "max"]),
                    ]
                ],
                "nextCursor": None,
            }
        }
    ]
    monkeypatch.setattr(codex_native_app_server, "client_for_transport", lambda *a, **kw: fake)
    write_effort = codex_native_bridge.write_codex_config_effort
    mirror = {"works": False}

    def flaky_write_effort(bridge_dir: Path, effort: str) -> bool:
        return mirror["works"] and write_effort(bridge_dir, effort)

    monkeypatch.setattr(codex_native_bridge, "write_codex_config_effort", flaky_write_effort)
    app, _ = await _build_app_for_spec(_harness_spec("codex-native", model="gpt-6-sol"))
    async with _runner_client(app) as client:
        created = await client.post(
            "/v1/sessions", json={"session_id": conv_id, "agent_id": uuid.uuid4().hex}
        )
        assert created.status_code == 201, created.text
        picked = await client.post(
            f"/v1/sessions/{conv_id}/events", json={"type": "effort_change", "effort": "max"}
        )
        assert picked.status_code == 204, picked.text
        assert codex_native_bridge.read_codex_config_effort(bridge_dir) == "medium"
        mirror["works"] = mirror_recovers
        switched = await client.post(
            f"/v1/sessions/{conv_id}/events", json={"type": "model_change", "model": "gpt-5.4"}
        )
        assert switched.status_code == 204, switched.text

    updates = [params for method, params in fake.requests if method == "thread/settings/update"]
    assert updates[-1] == {"threadId": "thread_codex", "model": "gpt-5.4", "effort": "xhigh"}
    assert codex_native_bridge.read_codex_config_effort(bridge_dir) == expected_config_effort


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("initial_model", "initial_effort", "event", "expected_model", "expected_effort"),
    [
        ("gpt-6-sol", "max", {"type": "model_change", "model": "gpt-5.4"}, "gpt-5.4", "xhigh"),
        ("gpt-5.4", "medium", {"type": "effort_change", "effort": "minimal"}, "gpt-5.4", "low"),
        ("gpt-6-sol", "medium", {"type": "effort_change", "effort": "max"}, "gpt-6-sol", "max"),
        ("gpt-5.4", None, {"type": "model_change", "model": "glm-5-2"}, "glm-5-2", "medium"),
        pytest.param(
            "gpt-5.4",
            "high",
            {"type": "model_change", "model": "gpt-6-sol"},
            "gpt-6-sol",
            "high",
            id="inherited_supported_effort",
        ),
        pytest.param(
            "gpt-5.4",
            "xhigh",
            {"type": "effort_change", "effort": None},
            "gpt-5.4",
            "medium",
            id="effort_reset",
        ),
        pytest.param(
            "gpt-5.4",
            "xhigh",
            {"model": "glm-5-2", "effort": None},
            "glm-5-2",
            "high",
            id="model_change_and_effort_reset",
        ),
    ],
)
async def test_codex_native_settings_change_clamps_and_mirrors_effort(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    initial_model: str,
    initial_effort: str | None,
    event: dict[str, Any],
    expected_model: str,
    expected_effort: str,
) -> None:
    """Immediate picker updates validate inherited effort and save the applied settings."""
    from omnigent.harnesses.codex_native import app_server as codex_native_app_server
    from omnigent.runner import app as runner_app
    from omnigent.runner.native_controls import NativeControls, build_native_controls

    conv_id = uuid.uuid4().hex
    transport = str(tmp_path / "codex.sock")
    monkeypatch.setattr(codex_native_app_server, "_effort_catalog_cache", {})
    monkeypatch.setattr(codex_native_bridge, "_BRIDGE_ROOT", tmp_path)
    bridge_dir = codex_native_bridge.bridge_dir_for_bridge_id(conv_id)
    codex_home = codex_native_bridge.codex_home_for_bridge_dir(bridge_dir)
    codex_home.mkdir(parents=True)
    (codex_home / "config.toml").write_text(
        f'model = "{initial_model}"\n'
        + (f'model_reasoning_effort = "{initial_effort}"\n' if initial_effort else "")
    )
    codex_native_bridge.write_bridge_state(
        bridge_dir,
        codex_native_bridge.CodexNativeBridgeState(
            session_id=conv_id,
            socket_path=transport,
            thread_id="thread_codex",
            codex_home=str(codex_home),
        ),
    )
    fake = _RecordingCodexAppServerClient(transport, "effort-test")
    fake.model_list_responses = [
        {
            "result": {
                "data": [
                    {
                        "id": model,
                        "defaultReasoningEffort": "high" if model == "glm-5-2" else "medium",
                        "supportedReasoningEfforts": [
                            {"reasoningEffort": value} for value in levels
                        ],
                    }
                    for model, levels in [
                        ("gpt-5.4", ["low", "medium", "high", "xhigh"]),
                        ("gpt-6-sol", ["low", "medium", "high", "xhigh", "max", "ultra"]),
                        ("glm-5-2", ["low", "medium", "high"]),
                    ]
                ],
                "nextCursor": None,
            }
        }
    ]
    monkeypatch.setattr(codex_native_app_server, "client_for_transport", lambda *a, **kw: fake)
    controls: NativeControls | None = None
    remembered_efforts: dict[str, str] = {}

    def capture_controls(**kwargs: Any) -> NativeControls:
        nonlocal controls, remembered_efforts
        remembered_efforts = kwargs["_session_reasoning_effort"]
        controls = build_native_controls(**kwargs)
        return controls

    monkeypatch.setattr(runner_app, "build_native_controls", capture_controls)
    app, _ = await _build_app_for_spec(_harness_spec("codex-native", model=initial_model))
    async with _runner_client(app) as client:
        create = await client.post(
            "/v1/sessions", json={"session_id": conv_id, "agent_id": uuid.uuid4().hex}
        )
        assert create.status_code == 201, create.text
        if initial_effort is not None:
            # A terminal-side pick can leave the runner's remembered choice stale.
            remembered_efforts[conv_id] = "minimal"
        repetitions = 2 if event == {"type": "effort_change", "effort": "minimal"} else 1
        for _ in range(repetitions):
            if "type" in event:
                response = await client.post(f"/v1/sessions/{conv_id}/events", json=event)
                assert response.status_code == 204, response.text
            else:
                assert controls is not None
                result = await controls.handle_codex_native_settings_update(conv_id, event)
                assert result.status_code == 204
    updates = [params for method, params in fake.requests if method == "thread/settings/update"]
    assert len(updates) == repetitions
    assert all(params["effort"] == expected_effort for params in updates)
    assert sum(method == "model/list" for method, _ in fake.requests) == 1
    assert codex_native_bridge.read_codex_config_model(bridge_dir) == expected_model
    assert codex_native_bridge.read_codex_config_effort(bridge_dir) == expected_effort
    assert remembered_efforts.get(conv_id) == expected_effort


@pytest.mark.asyncio
@pytest.mark.parametrize(
    (
        "mirror_recovers",
        "terminal_model",
        "plan_toggle",
        "expected_effort",
        "expected_config_model",
    ),
    [
        pytest.param(False, None, False, "max", "gpt-5.4", id="mirror_still_failing"),
        pytest.param(True, None, False, "max", "gpt-6-sol", id="mirror_retried"),
        pytest.param(True, "gpt-5.5", False, "high", "gpt-5.5", id="terminal_switched_model"),
        pytest.param(True, "gpt-5.4", False, "xhigh", "gpt-5.4", id="terminal_switched_back"),
        pytest.param(
            False, "gpt-5.5", True, "high", "gpt-5.5", id="terminal_switched_then_plan_toggled"
        ),
    ],
)
async def test_codex_native_effort_uses_the_applied_model_after_a_failed_mirror(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    mirror_recovers: bool,
    terminal_model: str | None,
    plan_toggle: bool,
    expected_effort: str,
    expected_config_model: str,
) -> None:
    """A stale config model must not decide which efforts the applied model accepts."""
    from omnigent.harnesses.codex_native import app_server as codex_native_app_server

    conv_id = uuid.uuid4().hex
    transport = str(tmp_path / "codex.sock")
    monkeypatch.setattr(codex_native_app_server, "_effort_catalog_cache", {})
    monkeypatch.setattr(codex_native_bridge, "_BRIDGE_ROOT", tmp_path)
    bridge_dir = codex_native_bridge.bridge_dir_for_bridge_id(conv_id)
    codex_home = codex_native_bridge.codex_home_for_bridge_dir(bridge_dir)
    codex_home.mkdir(parents=True)
    config = codex_home / "config.toml"
    config.write_text('model = "gpt-5.4"\nmodel_reasoning_effort = "medium"\n')
    codex_native_bridge.write_bridge_state(
        bridge_dir,
        codex_native_bridge.CodexNativeBridgeState(
            session_id=conv_id,
            socket_path=transport,
            thread_id="thread_codex",
            codex_home=str(codex_home),
        ),
    )
    fake = _RecordingCodexAppServerClient(transport, "effort-test")
    fake.model_list_responses = [
        {
            "result": {
                "data": [
                    {
                        "id": model,
                        "supportedReasoningEfforts": [
                            {"reasoningEffort": value} for value in levels
                        ],
                    }
                    for model, levels in [
                        ("gpt-5.4", ["low", "medium", "high", "xhigh"]),
                        ("gpt-6-sol", ["low", "medium", "high", "xhigh", "max"]),
                        ("gpt-5.5", ["low", "medium", "high"]),
                    ]
                ],
                "nextCursor": None,
            }
        }
    ]
    monkeypatch.setattr(codex_native_app_server, "client_for_transport", lambda *a, **kw: fake)
    write_model = codex_native_bridge.write_codex_config_model
    mirror = {"works": False}

    def flaky_write_model(bridge_dir: Path, model: str) -> bool:
        return mirror["works"] and write_model(bridge_dir, model)

    monkeypatch.setattr(codex_native_bridge, "write_codex_config_model", flaky_write_model)
    app, _ = await _build_app_for_spec(_harness_spec("codex-native", model="gpt-5.4"))
    async with _runner_client(app) as client:
        create = await client.post(
            "/v1/sessions", json={"session_id": conv_id, "agent_id": uuid.uuid4().hex}
        )
        assert create.status_code == 201, create.text
        switched = await client.post(
            f"/v1/sessions/{conv_id}/events",
            json={"type": "model_change", "model": "gpt-6-sol"},
        )
        assert switched.status_code == 204, switched.text
        assert codex_native_bridge.read_codex_config_model(bridge_dir) == "gpt-5.4"
        mirror["works"] = mirror_recovers
        if terminal_model is not None:
            # A later in-terminal /model replaces the config, even with the original model.
            rewritten = config.with_name("config.toml.terminal")
            rewritten.write_text(config.read_text().replace('"gpt-5.4"', f'"{terminal_model}"'))
            os.replace(rewritten, config)
        if plan_toggle:
            # A settings update without a model or effort must not revive the stale model.
            toggled = await client.post(
                f"/v1/sessions/{conv_id}/events",
                json={"type": "plan_mode_change", "enabled": True},
            )
            assert toggled.status_code == 204, toggled.text
        picked = await client.post(
            f"/v1/sessions/{conv_id}/events", json={"type": "effort_change", "effort": "max"}
        )
        assert picked.status_code == 204, picked.text
    updates = [params for method, params in fake.requests if method == "thread/settings/update"]
    assert updates[-1] == {"threadId": "thread_codex", "effort": expected_effort}
    assert codex_native_bridge.read_codex_config_model(bridge_dir) == expected_config_model


@pytest.mark.asyncio
async def test_codex_native_concurrent_settings_use_the_applied_model(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """An effort pick waits for an overlapping model switch to finish mirroring."""
    from omnigent.harnesses.codex_native import app_server as codex_native_app_server

    conv_id = uuid.uuid4().hex
    transport = str(tmp_path / "codex.sock")
    monkeypatch.setattr(codex_native_app_server, "_effort_catalog_cache", {})
    monkeypatch.setattr(codex_native_bridge, "_BRIDGE_ROOT", tmp_path)
    bridge_dir = codex_native_bridge.bridge_dir_for_bridge_id(conv_id)
    codex_home = codex_native_bridge.codex_home_for_bridge_dir(bridge_dir)
    codex_home.mkdir(parents=True)
    (codex_home / "config.toml").write_text(
        'model = "gpt-6-sol"\nmodel_reasoning_effort = "max"\n'
    )
    codex_native_bridge.write_bridge_state(
        bridge_dir,
        codex_native_bridge.CodexNativeBridgeState(
            session_id=conv_id,
            socket_path=transport,
            thread_id="thread_codex",
            codex_home=str(codex_home),
        ),
    )
    applied_model = asyncio.Event()
    release_first_close = asyncio.Event()
    native_settings = {"model": "gpt-6-sol", "effort": "max"}
    updates: list[dict[str, Any]] = []
    clients: list[_RecordingCodexAppServerClient] = []

    class ConcurrentClient(_RecordingCodexAppServerClient):
        async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
            if method == "model/list":
                return {
                    "result": {
                        "data": [
                            {
                                "id": model,
                                "supportedReasoningEfforts": [
                                    {"reasoningEffort": level} for level in levels
                                ],
                            }
                            for model, levels in [
                                ("gpt-5.4", ["low", "medium", "high", "xhigh"]),
                                ("gpt-6-sol", ["low", "medium", "high", "xhigh", "max"]),
                            ]
                        ]
                    }
                }
            assert method == "thread/settings/update"
            updates.append(params)
            native_settings.update({k: v for k, v in params.items() if k != "threadId"})
            if "model" in params:
                applied_model.set()
            return {"result": {}}

        async def close(self) -> None:
            if self is clients[0]:
                await release_first_close.wait()
            await super().close()

    def make_client(*args: object, **kwargs: object) -> ConcurrentClient:
        result = ConcurrentClient(transport, "effort-test")
        clients.append(result)
        return result

    monkeypatch.setattr(codex_native_app_server, "client_for_transport", make_client)
    app, _ = await _build_app_for_spec(_harness_spec("codex-native", model="gpt-6-sol"))
    async with _runner_client(app) as client:
        created = await client.post(
            "/v1/sessions", json={"session_id": conv_id, "agent_id": uuid.uuid4().hex}
        )
        assert created.status_code == 201, created.text
        first = asyncio.create_task(
            client.post(
                f"/v1/sessions/{conv_id}/events",
                json={"type": "model_change", "model": "gpt-5.4"},
            )
        )
        second: asyncio.Task[Any] | None = None
        try:
            await asyncio.wait_for(applied_model.wait(), timeout=2)
            second = asyncio.create_task(
                client.post(
                    f"/v1/sessions/{conv_id}/events",
                    json={"type": "effort_change", "effort": "max"},
                )
            )
            await asyncio.wait({second}, timeout=0.1)
        finally:
            release_first_close.set()
            tasks = [first, *([second] if second is not None else [])]
            responses = await asyncio.wait_for(asyncio.gather(*tasks), timeout=2)
        assert all(response.status_code == 204 for response in responses)
    assert updates == [
        {"threadId": "thread_codex", "model": "gpt-5.4", "effort": "xhigh"},
        {"threadId": "thread_codex", "effort": "xhigh"},
    ]
    assert native_settings == {"model": "gpt-5.4", "effort": "xhigh"}
    assert codex_native_bridge.read_codex_config_model(bridge_dir) == "gpt-5.4"
    assert codex_native_bridge.read_codex_config_effort(bridge_dir) == "xhigh"


@pytest.mark.asyncio
async def test_events_codex_native_plan_mode_change_keeps_codex_plan_preset(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    A plan-mode toggle leaves ``settings.developer_instructions`` null.

    A value there replaces Codex's built-in Plan Mode prompt, so Codex keeps
    coding. The agent's instructions stay in the private ``config.toml``'s
    additive top-level key, which the toggle must not copy into the mode.
    """
    from omnigent.harnesses.codex_native import app_server as codex_native_app_server
    from omnigent.harnesses.codex_native.bridge import codex_home_for_bridge_dir

    conv_id = "6f2f8f7f6a3b4c5d9e0f1a2b3c4d5e6f"
    monkeypatch.setattr(codex_native_bridge, "_BRIDGE_ROOT", tmp_path / "codex-bridge")
    bridge_dir = codex_native_bridge.bridge_dir_for_bridge_id(conv_id)
    codex_home = codex_home_for_bridge_dir(bridge_dir)
    codex_home.mkdir(parents=True)
    (codex_home / "config.toml").write_text(
        'developer_instructions = "Be a concise coding assistant."\n'
    )
    codex_native_bridge.write_bridge_state(
        bridge_dir,
        codex_native_bridge.CodexNativeBridgeState(
            session_id=conv_id,
            socket_path="ws://127.0.0.1:43210",
            thread_id="thread_codex",
            codex_home=str(codex_home),
            active_turn_id=None,
        ),
    )

    fake_client = _RecordingCodexAppServerClient(
        transport="ws://127.0.0.1:43210",
        client_name="omnigent-codex-native-runner",
    )

    def _fake_client_for_transport(
        transport: str, *, client_name: str = "omnigent"
    ) -> _RecordingCodexAppServerClient:
        assert transport == fake_client.transport
        assert client_name == fake_client.client_name
        return fake_client

    monkeypatch.setattr(
        codex_native_app_server, "client_for_transport", _fake_client_for_transport
    )

    codex_native_spec = _harness_spec("codex-native", model="gpt-5.4")

    async def _no_op_auto_create(*args: Any, **kwargs: Any) -> None:
        # Stands in for the auto-create-terminal path, which needs a real
        # terminal registry and otherwise overwrites the bridge state written
        # above during session creation.
        del args, kwargs

    monkeypatch.setattr(
        "omnigent.runner.native.orchestration._auto_create_codex_terminal", _no_op_auto_create
    )

    app, _ = await _build_app_for_spec(codex_native_spec)

    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={"session_id": conv_id, "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb"},
        )
        assert create_resp.status_code == 201, create_resp.text

        resp = await client.post(
            f"/v1/sessions/{conv_id}/events",
            json={"type": "plan_mode_change", "enabled": True},
        )

    assert resp.status_code == 204, resp.text
    assert fake_client.requests == [
        (
            "thread/settings/update",
            {
                "threadId": "thread_codex",
                "collaborationMode": {
                    "mode": "plan",
                    "settings": {
                        "model": "gpt-5.4",
                        "reasoning_effort": None,
                        "developer_instructions": None,
                    },
                },
            },
        ),
    ], fake_client.requests


@pytest.mark.asyncio
async def test_events_codex_native_model_change_without_bridge_fails_loud(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A model ask with no loaded Codex bridge answers 503, never 204.

    Nothing applied the settings, so a silent success would let the row
    claim a switch the app-server never saw — the server surfaces the 503
    as the visible not-applied error instead.
    """

    conv_id = "624fe55f9d5a7f66fec5c5401a930b85"
    monkeypatch.setattr(codex_native_bridge, "_BRIDGE_ROOT", tmp_path / "codex-bridge")

    codex_native_spec = _harness_spec("codex-native", model="gpt-5.4")

    app, _ = await _build_app_for_spec(codex_native_spec)

    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={"session_id": conv_id, "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb"},
        )
        assert create_resp.status_code == 201, create_resp.text
        resp = await client.post(
            f"/v1/sessions/{conv_id}/events",
            json={"type": "model_change", "model": "gpt-5.6-terra"},
        )

    assert resp.status_code == 503, resp.text
    assert resp.json()["error"] == "codex_native_settings_update_failed"


@pytest.mark.asyncio
async def test_kiro_native_model_options_use_cli_catalog(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conv_id = "a7e721bf0e124d2fb5bc1bc36772864e"
    expected = [
        {
            "id": "provider-latest",
            "displayName": "Provider Latest",
            "isDefault": True,
        }
    ]
    monkeypatch.setattr(kiro_native, "list_kiro_cli_model_options", lambda: expected)
    spec = _harness_spec("kiro-native")

    app, _ = await _build_app_for_spec(spec)
    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={"session_id": conv_id, "agent_id": "ag_1"},
        )
        assert create_resp.status_code == 201, create_resp.text
        response = await client.get(f"/v1/sessions/{conv_id}/kiro-model-options")

    assert response.status_code == 200
    assert response.json() == {"models": expected}


@pytest.mark.asyncio
async def test_kiro_native_model_options_failure_is_retryable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Discovery failures return 503 so the server leaves its cache cold."""
    conv_id = "b29b45fd569245b2bc0dd79694e73886"

    def _fail_discovery() -> list[dict[str, object]]:
        raise RuntimeError("catalog unavailable")

    monkeypatch.setattr(kiro_native, "list_kiro_cli_model_options", _fail_discovery)
    spec = _harness_spec("kiro-native")

    app, _ = await _build_app_for_spec(spec)
    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={"session_id": conv_id, "agent_id": "ag_1"},
        )
        assert create_resp.status_code == 201, create_resp.text
        response = await client.get(f"/v1/sessions/{conv_id}/kiro-model-options")

    assert response.status_code == 503, response.text
    assert response.json()["error"] == "kiro_native_model_options_failed"


@pytest.mark.asyncio
async def test_cursor_native_model_options_use_cli_catalog(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conv_id = "c7e721bf0e124d2fb5bc1bc36772864e"
    expected = [
        {
            "id": "provider-latest",
            "displayName": "Provider Latest",
            "isDefault": True,
            "isCurrent": False,
        }
    ]
    monkeypatch.setattr(cursor_native, "list_cursor_cli_model_options", lambda: expected)
    injected: list[tuple[str, str | None]] = []

    def _inject_model(
        _bridge_dir: Path,
        *,
        model: str,
        expected_display_name: str | None,
        timeout_s: float,
    ) -> None:
        del timeout_s
        injected.append((model, expected_display_name))

    monkeypatch.setattr(cursor_native_bridge, "inject_model_command", _inject_model)
    spec = _harness_spec("cursor-native")

    app, _ = await _build_app_for_spec(spec)
    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={"session_id": conv_id, "agent_id": "ag_1"},
        )
        assert create_resp.status_code == 201, create_resp.text
        response = await client.get(f"/v1/sessions/{conv_id}/cursor-model-options")
        event_response = await client.post(
            f"/v1/sessions/{conv_id}/events",
            json={"type": "model_change", "model": "provider-latest"},
        )

    assert response.status_code == 200
    assert response.json() == {
        "models": [
            {
                **expected[0],
                "source": {
                    "kind": "subscription",
                    "label": "Subscription",
                    "name": "cursor-agent",
                },
            }
        ]
    }
    assert event_response.status_code == 204
    assert injected == [("provider-latest", "Provider Latest")]


@pytest.mark.asyncio
async def test_cursor_native_model_options_failure_is_retryable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Discovery failures return 503 so the server leaves its cache cold."""
    conv_id = "d29b45fd569245b2bc0dd79694e73886"

    def _fail_discovery() -> list[dict[str, object]]:
        raise RuntimeError("catalog unavailable")

    monkeypatch.setattr(cursor_native, "list_cursor_cli_model_options", _fail_discovery)
    spec = _harness_spec("cursor-native")

    app, _ = await _build_app_for_spec(spec)
    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={"session_id": conv_id, "agent_id": "ag_1"},
        )
        assert create_resp.status_code == 201, create_resp.text
        response = await client.get(f"/v1/sessions/{conv_id}/cursor-model-options")

    assert response.status_code == 503, response.text
    assert response.json()["error"] == "cursor_native_model_options_failed"


@pytest.mark.asyncio
async def test_opencode_native_model_options_reads_server_catalog(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from omnigent.harnesses.opencode_native import app_server as opencode_native_app_server
    from omnigent.harnesses.opencode_native import bridge as opencode_native_bridge
    from omnigent.harnesses.opencode_native.bridge import OpenCodeNativeBridgeState

    conv_id = "conv_opencode_native_model_options"
    monkeypatch.setattr(opencode_native_bridge, "_BRIDGE_ROOT", tmp_path)
    monkeypatch.setattr(
        opencode_native_bridge,
        "read_bridge_state",
        lambda _dir: OpenCodeNativeBridgeState(
            session_id=conv_id,
            server_base_url="http://127.0.0.1:49231",
            opencode_session_id="ses_1",
            auth_secret="pw",
            workspace="/repo",
        ),
    )

    class _Client:
        closed = False

        async def list_models(self) -> list[dict[str, object]]:
            return [
                {
                    "id": "glm-5.2",
                    "modelID": "glm-5.2",
                    "providerID": "opencode-go",
                    "name": "GLM 5.2",
                    "status": "active",
                    "enabled": True,
                }
            ]

        async def aclose(self) -> None:
            _Client.closed = True

    built: list[dict[str, object]] = []

    def _fake_client_for_state(**kwargs: object) -> _Client:
        built.append(kwargs)
        return _Client()

    monkeypatch.setattr(opencode_native_app_server, "client_for_state", _fake_client_for_state)
    spec = _harness_spec("opencode-native")

    app, _ = await _build_app_for_spec(spec)
    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={"session_id": conv_id, "agent_id": "ag_1"},
        )
        assert create_resp.status_code == 201, create_resp.text
        response = await client.get(f"/v1/sessions/{conv_id}/codex-model-options")

    assert response.status_code == 200
    assert response.json() == {
        "models": [
            {
                "id": "opencode-go/glm-5.2",
                "model": "glm-5.2",
                "providerID": "opencode-go",
                "displayName": "opencode-go/glm-5.2",
                "name": "GLM 5.2",
                "isDefault": False,
            }
        ]
    }
    assert built == [
        {"base_url": "http://127.0.0.1:49231", "auth_secret": "pw", "directory": "/repo"}
    ]
    assert _Client.closed


@pytest.mark.asyncio
async def test_bound_opencode_switch_qualifies_the_literal_gateway_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import Mock

    from omnigent.inference_config import inference_config_scope
    from omnigent.spec.types import ExecutorSpec

    update = Mock(return_value=True)
    monkeypatch.setattr("omnigent.harnesses.opencode_native.bridge.update_model_override", update)
    spec = AgentSpec(
        spec_version=1,
        name="bound-opencode",
        executor=ExecutorSpec(type="omnigent", config={"harness": "opencode-native"}),
    )

    async def resolve(_agent: str, session_id: str | None = None) -> AgentSpec:
        return spec

    app = create_runner_app(
        process_manager=_FakeProcessManager(_ScriptedHarnessClient([])),  # type: ignore[arg-type]
        spec_resolver=resolve,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    profile = {
        "providers": {"gateway": {"kind": "gateway"}},
        "inference": {
            "harnesses": {
                "opencode-native": {
                    "provider": "gateway",
                    "default_model": "omnigent/literal",
                    "model_allowlist": ["omnigent/literal"],
                }
            }
        },
    }
    async with _runner_client(app) as client:
        response = await client.post(
            "/v1/sessions", json={"session_id": "bound-opencode", "agent_id": "agent-1"}
        )
        assert response.status_code == 201, response.text
        with inference_config_scope(profile):
            response = await client.post(
                "/v1/sessions/bound-opencode/events",
                json={"type": "model_change", "model": "omnigent/literal"},
            )
    assert response.status_code == 200, response.text
    assert update.call_args.args[1] == "omnigent/omnigent/literal"


@pytest.mark.asyncio
async def test_opencode_model_switch_sets_model_on_live_session(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from omnigent.harnesses.opencode_native import bridge as opencode_native_bridge
    from omnigent.harnesses.opencode_native.bridge import OpenCodeNativeBridgeState
    from omnigent.runner.app import _AUTO_OPENCODE_SERVERS

    conv_id = "c6d1e2f3a4b54c6d8e9f0a1b2c3d4e5f"
    monkeypatch.setattr(opencode_native_bridge, "_BRIDGE_ROOT", tmp_path)
    update = Mock(return_value=True)
    monkeypatch.setattr("omnigent.harnesses.opencode_native.bridge.update_model_override", update)
    monkeypatch.setattr(
        "omnigent.harnesses.opencode_native.bridge.read_bridge_state",
        lambda _dir: OpenCodeNativeBridgeState(
            session_id=conv_id,
            server_base_url="http://127.0.0.1:1",
            opencode_session_id="ses_live",
        ),
    )

    class _Client:
        def __init__(self) -> None:
            self.calls: list[tuple[str, str, str, str | None]] = []
            self.closed = False

        async def set_model(
            self, session_id: str, *, provider_id: str, model_id: str, variant: str | None = None
        ) -> None:
            self.calls.append((session_id, provider_id, model_id, variant))

        async def aclose(self) -> None:
            self.closed = True

    fake_client = _Client()

    class _Server:
        def client(self, *, directory: str | None = None) -> _Client:
            return fake_client

    spec = AgentSpec(
        spec_version=1,
        name="t",
        executor=ExecutorSpec(type="omnigent", config={"harness": "opencode-native"}),
    )

    async def _resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        return spec

    app = create_runner_app(
        process_manager=_FakeProcessManager(_ScriptedHarnessClient([])),  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    try:
        async with _runner_client(app) as client:
            response = await client.post(
                "/v1/sessions", json={"session_id": conv_id, "agent_id": "ag_1"}
            )
            assert response.status_code == 201, response.text
            _AUTO_OPENCODE_SERVERS[conv_id] = _Server()  # type: ignore[assignment]
            response = await client.post(
                f"/v1/sessions/{conv_id}/events",
                json={"type": "model_change", "model": "openai/gpt-5#high"},
            )
    finally:
        _AUTO_OPENCODE_SERVERS.pop(conv_id, None)

    assert response.status_code == 200, response.text
    assert update.call_args.args[1] == "openai/gpt-5#high"
    assert fake_client.calls == [("ses_live", "openai", "gpt-5", "high")]
    assert fake_client.closed


@pytest.mark.asyncio
async def test_opencode_model_switch_records_last_applied_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.harnesses.opencode_native.bridge import OpenCodeNativeBridgeState
    from omnigent.runner.app import _AUTO_OPENCODE_SERVERS

    conv_id = "d7e2f3a4b5c64d7e8f9a0b1c2d3e4f5a"
    monkeypatch.setattr(
        "omnigent.harnesses.opencode_native.bridge.update_model_override",
        Mock(return_value=True),
    )
    record = Mock(return_value=True)
    monkeypatch.setattr(
        "omnigent.harnesses.opencode_native.bridge.update_last_applied_model", record
    )
    monkeypatch.setattr(
        "omnigent.harnesses.opencode_native.bridge.read_bridge_state",
        lambda _dir: OpenCodeNativeBridgeState(
            session_id=conv_id,
            server_base_url="http://127.0.0.1:1",
            opencode_session_id="ses_live",
        ),
    )

    class _OkClient:
        closed = False

        async def set_model(
            self, session_id: str, *, provider_id: str, model_id: str, variant: str | None = None
        ) -> None:
            del session_id, provider_id, model_id, variant

        async def aclose(self) -> None:
            _OkClient.closed = True

    class _FailingClient:
        closed = False

        async def set_model(
            self, session_id: str, *, provider_id: str, model_id: str, variant: str | None = None
        ) -> None:
            del session_id, provider_id, model_id, variant
            raise httpx.HTTPError("boom")

        async def aclose(self) -> None:
            _FailingClient.closed = True

    spec = AgentSpec(
        spec_version=1,
        name="t",
        executor=ExecutorSpec(type="omnigent", config={"harness": "opencode-native"}),
    )

    async def _resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        return spec

    app = create_runner_app(
        process_manager=_FakeProcessManager(_ScriptedHarnessClient([])),  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    try:
        async with _runner_client(app) as client:
            response = await client.post(
                "/v1/sessions", json={"session_id": conv_id, "agent_id": "ag_1"}
            )
            assert response.status_code == 201, response.text

            class _OkServer:
                def client(self, *, directory: str | None = None) -> _OkClient:
                    return _OkClient()

            _AUTO_OPENCODE_SERVERS[conv_id] = _OkServer()  # type: ignore[assignment]
            response = await client.post(
                f"/v1/sessions/{conv_id}/events",
                json={"type": "model_change", "model": "openai/gpt-5#high"},
            )
            assert response.status_code == 200, response.text
            assert record.call_args.args[1] == "openai/gpt-5#high"

            record.reset_mock()

            class _FailingServer:
                def client(self, *, directory: str | None = None) -> _FailingClient:
                    return _FailingClient()

            _AUTO_OPENCODE_SERVERS[conv_id] = _FailingServer()  # type: ignore[assignment]
            response = await client.post(
                f"/v1/sessions/{conv_id}/events",
                json={"type": "model_change", "model": "openai/gpt-5-mini"},
            )
            assert response.status_code == 200, response.text
            record.assert_not_called()
    finally:
        _AUTO_OPENCODE_SERVERS.pop(conv_id, None)


@pytest.mark.asyncio
async def test_codex_native_model_options_returns_503_until_bridge_state_exists(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    Runner model-options endpoint is retryable before Codex bridge startup.

    The AP server caches successful runner responses. A codex-native runner
    must therefore not return ``200 {"models": []}`` while the Codex terminal
    is still creating its app-server bridge; that would permanently hide the
    Web UI model picker for the session.
    """
    from omnigent.harnesses.codex_native import app_server as codex_native_app_server

    conv_id = "d2f0a2d856bc03c1674d3d634b4f250c"
    monkeypatch.setattr(codex_native_bridge, "_BRIDGE_ROOT", tmp_path / "codex-bridge")

    def _client_for_transport(
        transport: str,
        *,
        client_name: str = "omnigent",
    ) -> _RecordingCodexAppServerClient:
        """
        Fail the test if the endpoint reaches Codex without bridge state.

        :param transport: App-server transport from bridge state, e.g.
            ``"ws://127.0.0.1:43210"``.
        :param client_name: Client name supplied by the runner, e.g.
            ``"omnigent-codex-native-runner"``.
        :returns: Never returns; raises if called.
        """
        raise AssertionError(
            f"client_for_transport must not be called before bridge state exists: "
            f"{transport=} {client_name=}"
        )

    monkeypatch.setattr(
        codex_native_app_server,
        "client_for_transport",
        _client_for_transport,
    )

    codex_native_spec = _harness_spec("codex-native")

    app, _ = await _build_app_for_spec(codex_native_spec)

    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={"session_id": conv_id, "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb"},
        )
        assert create_resp.status_code == 201, create_resp.text

        resp = await client.get(f"/v1/sessions/{conv_id}/codex-model-options")

    # A retryable 503 keeps the AP server from caching an empty model list;
    # returning 200 here would recreate the missing-picker regression.
    assert resp.status_code == 503, resp.text
    assert resp.json() == {
        "error": "codex_native_model_options_failed",
        "detail": "Codex-native model options are not ready yet.",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("config_model", "expected_default"),
    [
        pytest.param(None, "gpt-5.5", id="unset-keeps-codex-default"),
        pytest.param("gpt-5.4-mini", "gpt-5.4-mini", id="launch-model-wins"),
    ],
)
async def test_codex_native_model_options_query_model_list(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    config_model: str | None,
    expected_default: str,
) -> None:
    """
    Runner model-options endpoint queries Codex ``model/list``.

    The Web UI must not carry its own Codex model / effort catalog. The
    runner is the process that can reach the session's Codex app-server, so
    this endpoint should ask Codex for models and return those model objects
    for the AP snapshot, changing only which one is marked default. Codex's
    own ``isDefault`` is its built-in preference and says nothing about this
    session, so the model named by the session's ``config.toml`` — the one
    the pane launched on — wins when the list offers it.
    """
    from omnigent.harnesses.codex_native import app_server as codex_native_app_server

    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setattr(
        "omnigent.runtime.workflow._resolve_provider_for_build", lambda *_args, **_kwargs: None
    )
    conv_id = "68ba0a62ebe928d26adf37c8974ce1eb"
    monkeypatch.setattr(codex_native_bridge, "_BRIDGE_ROOT", tmp_path / "codex-bridge")
    bridge_dir = codex_native_bridge.bridge_dir_for_bridge_id(conv_id)
    codex_home = tmp_path / "codex-home"
    codex_home.mkdir()
    if config_model is not None:
        (codex_home / "config.toml").write_text(f'model = "{config_model}"\n')

    async def _fake_auto_create_codex(
        session_id: str,
        resource_registry: Any,
        publish_event: Any,
        **kwargs: Any,
    ) -> SessionResourceView:
        """Stand in for the codex launch, leaving the seeded bridge dir alone."""
        del resource_registry, publish_event, kwargs
        return SessionResourceView(
            id="terminal_codex_main",
            type="terminal",
            session_id=session_id,
            name="codex:main",
            metadata={"terminal_name": "codex", "session_key": "main", "running": True},
        )

    # Session create launches Codex for real, and that launch owns the bridge
    # dir: it calls clear_bridge_state, and its forwarder task rewrites both
    # the state and CODEX_HOME/config.toml after the response is returned. On
    # a machine where Codex and a Databricks profile resolve, that wipes the
    # state seeded below no matter which side of create seeds it. The endpoint
    # under test stays real: it still reads bridge state and CODEX_HOME off
    # disk and still queries Codex through the fake app-server client.
    monkeypatch.setattr(
        "omnigent.runner.native.orchestration._auto_create_codex_terminal",
        _fake_auto_create_codex,
    )

    codex_native_bridge.write_bridge_state(
        bridge_dir,
        codex_native_bridge.CodexNativeBridgeState(
            session_id=conv_id,
            socket_path="ws://127.0.0.1:43210",
            thread_id="thread_codex",
            codex_home=str(codex_home),
            active_turn_id=None,
        ),
    )

    fake_client = _RecordingCodexAppServerClient(
        transport="ws://127.0.0.1:43210",
        client_name="omnigent-codex-native-runner",
    )
    fake_client.model_list_responses = [
        {
            "result": {
                "data": [
                    {
                        "id": "gpt-5.5",
                        "model": "databricks-gpt-5-5",
                        "displayName": "GPT-5.5",
                        "defaultReasoningEffort": "high",
                        "supportedReasoningEfforts": [
                            {"reasoningEffort": "low", "description": "Low"},
                            {"reasoningEffort": "medium", "description": "Medium"},
                        ],
                        "isDefault": True,
                    }
                ],
                "nextCursor": "next-page",
            }
        },
        {
            "result": {
                "data": [
                    {
                        "id": "gpt-5.4-mini",
                        "model": "databricks-gpt-5-4-mini",
                        "displayName": "GPT-5.4 mini",
                        "defaultReasoningEffort": "medium",
                        "supportedReasoningEfforts": [
                            {"reasoningEffort": "minimal", "description": "Minimal"}
                        ],
                        "isDefault": False,
                    }
                ],
                "nextCursor": None,
            }
        },
    ]

    def _fake_client_for_transport(
        transport: str,
        *,
        client_name: str = "omnigent",
    ) -> _RecordingCodexAppServerClient:
        """
        Return the fake Codex app-server client for the recorded bridge state.

        :param transport: App-server transport from bridge state, e.g.
            ``"ws://127.0.0.1:43210"``.
        :param client_name: Client name supplied by the runner, e.g.
            ``"omnigent-codex-native-runner"``.
        :returns: Fake client scripted with ``model/list`` pages.
        """
        assert transport == fake_client.transport
        assert client_name == fake_client.client_name
        return fake_client

    monkeypatch.setattr(
        codex_native_app_server,
        "client_for_transport",
        _fake_client_for_transport,
    )

    codex_native_spec = _harness_spec("codex-native")

    app, _ = await _build_app_for_spec(codex_native_spec)

    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={"session_id": conv_id, "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb"},
        )
        assert create_resp.status_code == 201, create_resp.text

        resp = await client.get(f"/v1/sessions/{conv_id}/codex-model-options")

    assert resp.status_code == 200, resp.text
    expected_models: list[dict[str, object]] = [
        {
            "id": "gpt-5.5",
            "model": "databricks-gpt-5-5",
            "displayName": "GPT-5.5",
            "defaultReasoningEffort": "high",
            "supportedReasoningEfforts": [
                {"reasoningEffort": "low", "description": "Low"},
                {"reasoningEffort": "medium", "description": "Medium"},
            ],
        },
        {
            "id": "gpt-5.4-mini",
            "model": "databricks-gpt-5-4-mini",
            "displayName": "GPT-5.4 mini",
            "defaultReasoningEffort": "medium",
            "supportedReasoningEfforts": [
                {"reasoningEffort": "minimal", "description": "Minimal"}
            ],
        },
    ]
    for model_row in expected_models:
        if model_row["id"] == expected_default:
            model_row["isDefault"] = True
    assert resp.json() == {"models": expected_models}
    assert fake_client.requests == [
        ("model/list", {"includeHidden": False}),
        ("model/list", {"includeHidden": False, "cursor": "next-page"}),
    ]
    assert fake_client.connected
    assert fake_client.closed


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["default", "other", "missing-spec", "invalid-config"])
async def test_codex_model_catalog_writeback_uses_session_provider(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, case: str
) -> None:
    """Session rows stay in their provider's shared cache, including across sessions."""
    from omnigent.harnesses.codex_native import app_server as codex
    from omnigent.models import model_catalog_store
    from omnigent.runner.session_init_protocol import (
        RunnerSessionInitEnvelope,
        RunnerSessionInitSnapshot,
    )
    from omnigent.spec.types import DatabricksAuth

    cfg = tmp_path / "databrickscfg"
    cfg.write_text("[default]\nhost = https://a.example\n[other]\nhost = https://b.example\n")
    monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(cfg))
    source_home = tmp_path / "source-home"
    source_home.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(source_home))
    monkeypatch.setattr(codex, "_find_codex_cli", lambda: sys.executable)
    monkeypatch.setattr(codex_native_bridge, "_BRIDGE_ROOT", tmp_path / "bridges")
    profile = "default" if case == "default" else "other"
    spec = AgentSpec(
        spec_version=1,
        name="codex",
        executor=ExecutorSpec(
            type="omnigent",
            config={"harness": "codex-native"},
            auth=DatabricksAuth(profile=profile),
        ),
    )

    async def resolve_spec(agent_id: str, session_id: str | None = None) -> AgentSpec:
        return spec

    def resolve_launch(
        *,
        model: str | None,
        spec: AgentSpec | None = None,
        terminal_launch_args: Sequence[str] = (),
    ) -> codex.NativeCodexLaunch:
        del terminal_launch_args
        if case == "invalid-config":
            raise RuntimeError("provider configuration unavailable")
        selected = spec.executor.auth.profile if spec is not None else "default"
        return codex.NativeCodexLaunch([], model, selected)

    launch_resolver = Mock(side_effect=resolve_launch)
    monkeypatch.setattr(codex, "resolve_native_codex_launch", launch_resolver)
    credentials = Mock(side_effect=AssertionError("write-back must not acquire credentials"))
    monkeypatch.setattr(
        "omnigent.runtime.credentials.databricks.resolve_databricks_workspace", credentials
    )
    catalogs = {}
    fingerprints = {}
    for provider in ("default", "other"):
        rows = [
            {"id": "shared-picker", "model": f"{provider}.schema.model", "isDefault": True},
            {"id": "second-picker", "model": f"{provider}.schema.second"},
        ]
        fingerprint = codex.codex_catalog_fingerprint(codex.NativeCodexLaunch([], None, provider))
        model_catalog_store.write_catalog("codex-native", fingerprint, rows)
        catalogs[provider], fingerprints[provider] = rows, fingerprint
    live_rows = [dict(row, displayName="Live model") for row in catalogs[profile]]
    codex_home = tmp_path / "codex-home"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text('model = "second-picker"\n')
    fake_client = _RecordingCodexAppServerClient("ws://codex.test", "test")
    monkeypatch.setattr(codex, "client_for_transport", lambda *args, **kwargs: fake_client)

    async def fake_launch(session_id: str, *args: Any, **kwargs: Any) -> SessionResourceView:
        return SessionResourceView(
            id="terminal_codex_main",
            type="terminal",
            session_id=session_id,
            name="codex:main",
            metadata={"running": True},
        )

    monkeypatch.setattr(
        "omnigent.runner.native.orchestration._auto_create_codex_terminal", fake_launch
    )
    app = create_runner_app(
        process_manager=_FakeProcessManager(_ScriptedHarnessClient([])),  # type: ignore[arg-type]
        spec_resolver=None if case == "missing-spec" else resolve_spec,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    async with _runner_client(app) as client:
        for session_id in (uuid.uuid4().hex, uuid.uuid4().hex):
            codex_native_bridge.write_bridge_state(
                codex_native_bridge.bridge_dir_for_bridge_id(session_id),
                codex_native_bridge.CodexNativeBridgeState(
                    session_id=session_id,
                    socket_path="ws://codex.test",
                    thread_id="test-thread",
                    codex_home=str(codex_home),
                ),
            )
            init = RunnerSessionInitEnvelope(
                protocol_version=2,
                server_version="0.14.0",
                session_id=session_id,
                agent_id="test-agent",
                suppress_recovery_turn=True,
                snapshot=RunnerSessionInitSnapshot(
                    created_at=0,
                    updated_at=0,
                    harness_override="codex-native",
                ),
            )
            created = await client.post(
                "/v1/sessions",
                json={
                    "session_id": session_id,
                    "agent_id": "test-agent",
                    "session_init": init.model_dump(mode="json"),
                },
            )
            assert created.status_code == 201, created.text
            fake_client.model_list_responses = [{"result": {"data": live_rows}}]
            response = await client.get(f"/v1/sessions/{session_id}/codex-model-options")
            assert response.status_code == 200, response.text
            assert response.json()["models"] == codex.mark_launch_default(
                live_rows, "second-picker"
            )
            await asyncio.gather(
                *[
                    task
                    for task in asyncio.all_tasks()
                    if getattr(task.get_coro(), "__name__", "") == "_write_back_codex_catalog"
                ]
            )
            for provider in ("default", "other"):
                expected = (
                    live_rows
                    if provider == profile and case in {"default", "other"}
                    else catalogs[provider]
                )
                assert (
                    model_catalog_store.read_catalog("codex-native", fingerprints[provider])
                    == expected
                )
            catalog_dir = model_catalog_store.catalog_path(
                "codex-native", fingerprints[profile]
            ).parent
            assert len(list(catalog_dir.glob("*.json"))) == 2
            credentials.assert_not_called()
    if case == "missing-spec":
        launch_resolver.assert_not_called()
    else:
        assert launch_resolver.call_count == 2
        launch_resolver.assert_called_with(model=None, spec=spec)


@pytest.mark.asyncio
@pytest.mark.parametrize("empty,discovery_fails", [(False, False), (True, False), (False, True)])
async def test_claude_native_model_options_use_session_launch_catalog(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    empty: bool,
    discovery_fails: bool,
) -> None:
    """The session listing is the launch catalog from one cached Claude config.

    The harness probe's rows are served with the harness's own default
    marked, both reads agree (the second is the session cache), and the
    healthy launch config is shared; failed discovery retries until it recovers.
    """
    from omnigent.harnesses.claude_native.main import ClaudeModelProbe, ClaudeNativeUcodeConfig
    from tests._helpers.providers import isolate_provider_resolution
    from tests.runner.conftest import REAL_CLAUDE_LAUNCH_CATALOG

    isolate_provider_resolution(monkeypatch, tmp_path / "config")
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.main.claude_launch_catalog", REAL_CLAUDE_LAUNCH_CATALOG
    )
    conv_id = "6a416804870ed618cc8908f5cebab937"
    claude_spec = _harness_spec("claude-native")

    config = ClaudeNativeUcodeConfig(
        env={
            "ANTHROPIC_DEFAULT_OPUS_MODEL": "system.ai.claude-opus-4-10",
            "ANTHROPIC_DEFAULT_HAIKU_MODEL": "system.ai.claude-haiku-4-5",
        },
        api_key_helper="printf token",
        model="system.ai.claude-opus-4-10",
    )
    resolved_specs: list[AgentSpec | None] = []

    def _resolve(*, spec: AgentSpec | None) -> ClaudeNativeUcodeConfig:
        resolved_specs.append(spec)
        return replace(config, catalog_stale=discovery_fails and len(resolved_specs) <= 2)

    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.main.resolve_native_claude_config", _resolve
    )
    probe_calls: list[int] = []

    async def _probe(claude_config: object) -> ClaudeModelProbe:
        del claude_config
        probe_calls.append(1)
        if empty:
            return ClaudeModelProbe(
                alias_rows=[], disabled_models=frozenset({"system.ai.claude-opus-4-10"})
            )
        return ClaudeModelProbe(
            alias_rows=[
                {
                    "id": "opus",
                    "model": "system.ai.claude-opus-4-10",
                    "displayName": "Opus 4.10",
                },
                {
                    "id": "haiku",
                    "model": "system.ai.claude-haiku-4-5",
                    "displayName": "Haiku 4.5",
                },
            ],
            default_model="system.ai.claude-opus-4-10",
            default_label="Opus 4.10",
        )

    monkeypatch.setattr("omnigent.harnesses.claude_native.main.probe_claude_model_options", _probe)

    async def _fake_auto_create(
        session_id: str,
        resource_registry: Any,
        publish_event: Any,
        **kwargs: Any,
    ) -> SessionResourceView:
        del resource_registry, publish_event
        resolver = kwargs.get("resolve_launch_config")
        recorder = kwargs.get("record_launch_config")
        assert callable(resolver)
        assert callable(recorder)
        await resolver()
        recorder(session_id, await resolver())
        return SessionResourceView(
            id="terminal_claude_main",
            type="terminal",
            session_id=session_id,
            name="claude:main",
            metadata={"terminal_name": "claude", "session_key": "main", "running": True},
        )

    monkeypatch.setattr(
        "omnigent.runner.native.orchestration._auto_create_claude_terminal", _fake_auto_create
    )
    app, _ = await _build_app_for_spec(claude_spec)

    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={"session_id": conv_id, "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb"},
        )
        assert create_resp.status_code == 201, create_resp.text
        first = await client.get(f"/v1/sessions/{conv_id}/claude-model-options")
        second = await client.get(f"/v1/sessions/{conv_id}/claude-model-options")

    expected = {
        "models": [
            {
                "id": "opus",
                "model": "system.ai.claude-opus-4-10",
                "displayName": "Opus 4.10",
                "isDefault": True,
            },
            {
                "id": "haiku",
                "model": "system.ai.claude-haiku-4-5",
                "displayName": "Haiku 4.5",
            },
        ]
    }
    if empty:
        expected = {"models": []}
    assert first.status_code == 200
    assert first.json() == expected
    assert second.json() == expected
    # Neither resolution nor launch recording may memoize failed discovery.
    assert resolved_specs == [claude_spec] * (3 if discovery_fails else 1)
    assert probe_calls == [1]


@pytest.mark.asyncio
@pytest.mark.parametrize("empty", [False, True])
async def test_claude_native_model_options_refresh_the_bridge_vocabulary(
    monkeypatch: pytest.MonkeyPatch,
    empty: bool,
) -> None:
    """Serving the session listing rewrites the bridge's picker vocabulary.

    A cold launch can record no picker values (the store held no catalog
    yet) while routed picks are accepted against this listing, so the
    executor's launch snapshot must be refreshed to the served vocabulary --
    and an authoritative empty catalog clears stale launch values instead
    of leaving them to spell switches the pane cannot make.
    """
    from omnigent.harnesses.claude_native import bridge as claude_bridge
    from omnigent.harnesses.claude_native.main import ClaudeModelProbe, ClaudeNativeUcodeConfig
    from tests.runner.conftest import REAL_CLAUDE_LAUNCH_CATALOG

    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.main.claude_launch_catalog", REAL_CLAUDE_LAUNCH_CATALOG
    )
    conv_id = "7b527915981fe729dd9a19a6dfcbc048"
    claude_spec = _harness_spec("claude-native")

    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.main.resolve_native_claude_config",
        lambda *, spec: ClaudeNativeUcodeConfig(env={}, api_key_helper="printf token", model=None),
    )

    async def _probe(claude_config: object) -> ClaudeModelProbe:
        del claude_config
        if empty:
            return ClaudeModelProbe(alias_rows=[], disabled_models=frozenset())
        return ClaudeModelProbe(
            alias_rows=[
                {"id": "opus", "model": "claude-opus-4-10", "displayName": "Opus 4.10"},
                {"id": "system.ai.glm-5-3", "model": "system.ai.glm-5-3", "displayName": "GLM"},
            ],
            disabled_models=frozenset(),
        )

    monkeypatch.setattr("omnigent.harnesses.claude_native.main.probe_claude_model_options", _probe)
    recorded: list[tuple[Any, Any, Any, list[str]]] = []

    def _record(
        bridge_dir: Any,
        *,
        launch_env: Any,
        launch_model: Any,
        picker_values: Any = None,
    ) -> None:
        recorded.append((bridge_dir, launch_env, launch_model, list(picker_values or [])))

    monkeypatch.setattr(claude_bridge, "record_model_vocabulary", _record)

    async def _fake_auto_create(
        session_id: str,
        resource_registry: Any,
        publish_event: Any,
        **kwargs: Any,
    ) -> SessionResourceView:
        del resource_registry, publish_event, kwargs
        return SessionResourceView(
            id="terminal_claude_main",
            type="terminal",
            session_id=session_id,
            name="claude:main",
            metadata={"terminal_name": "claude", "session_key": "main", "running": True},
        )

    monkeypatch.setattr(
        "omnigent.runner.native.orchestration._auto_create_claude_terminal", _fake_auto_create
    )
    app, _ = await _build_app_for_spec(claude_spec)

    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={"session_id": conv_id, "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb"},
        )
        assert create_resp.status_code == 201, create_resp.text
        listing = await client.get(f"/v1/sessions/{conv_id}/claude-model-options")

    assert listing.status_code == 200, listing.text
    assert recorded, "the listing must refresh the bridge vocabulary"
    bridge_dir, launch_env, launch_model, picker_values = recorded[-1]
    assert bridge_dir == claude_bridge.bridge_dir_for_bridge_id(conv_id)
    assert launch_env is None
    assert launch_model is None
    assert picker_values == ([] if empty else ["opus", "system.ai.glm-5-3"])


@pytest.mark.asyncio
async def test_claude_native_model_options_serves_probe_rows_after_pending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A slow probe answers 503-pending, then the probed rows, then the cache.

    The server's fetch retries 503s, so an in-flight probe holds the
    catalog back rather than serving an invented list; once the harness
    answers, its rows ARE the catalog and the session serves them for its
    lifetime. The store's single-flight probe survives the inline wait
    expiring — the second read joins it instead of restarting it.
    """
    from omnigent.harnesses.claude_native.main import ClaudeNativeUcodeConfig
    from tests.runner.conftest import REAL_CLAUDE_LAUNCH_CATALOG

    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.main.claude_launch_catalog", REAL_CLAUDE_LAUNCH_CATALOG
    )

    conv_id = "9c527915981fe729dd9a19a6dfcbca49"
    claude_spec = _harness_spec("claude-native")

    config = ClaudeNativeUcodeConfig(
        env={"ANTHROPIC_DEFAULT_OPUS_MODEL": "system.ai.claude-opus-4-10"},
        api_key_helper="printf token",
        model="system.ai.claude-opus-4-10",
    )
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.main.resolve_native_claude_config",
        lambda *, spec: config,
    )
    release = asyncio.Event()

    probe_calls = 0

    async def _slow_probe(claude_config: object) -> object:
        del claude_config
        nonlocal probe_calls
        probe_calls += 1
        await release.wait()
        from omnigent.harnesses.claude_native.main import ClaudeModelProbe

        return ClaudeModelProbe(
            alias_rows=[{"id": "sonnet[1m]", "model": "claude-sonnet-5[1m]"}],
            default_model=None,
            default_label=None,
        )

    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.main.probe_claude_model_options", _slow_probe
    )
    monkeypatch.setattr(model_option_routes, "_CLAUDE_MODEL_OPTIONS_INLINE_WAIT_S", 0.01)

    async def _fake_auto_create(
        session_id: str,
        resource_registry: Any,
        publish_event: Any,
        **kwargs: Any,
    ) -> SessionResourceView:
        del resource_registry, publish_event
        resolver = kwargs.get("resolve_launch_config")
        recorder = kwargs.get("record_launch_config")
        assert callable(resolver)
        assert callable(recorder)
        recorder(session_id, await resolver())
        return SessionResourceView(
            id="terminal_claude_main",
            type="terminal",
            session_id=session_id,
            name="claude:main",
            metadata={"terminal_name": "claude", "session_key": "main", "running": True},
        )

    monkeypatch.setattr(
        "omnigent.runner.native.orchestration._auto_create_claude_terminal", _fake_auto_create
    )
    app, _ = await _build_app_for_spec(claude_spec)

    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={"session_id": conv_id, "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb"},
        )
        assert create_resp.status_code == 201, create_resp.text
        pending = await client.get(f"/v1/sessions/{conv_id}/claude-model-options")
        assert pending.status_code == 503
        assert pending.json()["error"] == "claude_native_model_options_pending"
        release.set()
        # The 0.01s wait above exists only to make the first read time out.
        # Keep it that tight here and a loaded machine answers 503 again
        # before the woken probe is even scheduled.
        monkeypatch.setattr(model_option_routes, "_CLAUDE_MODEL_OPTIONS_INLINE_WAIT_S", 5.0)
        resolved = await client.get(f"/v1/sessions/{conv_id}/claude-model-options")
        cached = await client.get(f"/v1/sessions/{conv_id}/claude-model-options")

    assert resolved.status_code == 200
    # The harness's probed rows are the catalog — no configured or static
    # rows are merged in — plus the config's launch pin appended as the
    # marked default: a Default launch on this shape passes it as --model,
    # so it is the row a Default launch truly runs.
    assert resolved.json() == {
        "models": [
            {"id": "sonnet[1m]", "model": "claude-sonnet-5[1m]"},
            {
                "id": "system.ai.claude-opus-4-10",
                "model": "system.ai.claude-opus-4-10",
                "displayName": "system.ai.claude-opus-4-10",
                "isDefault": True,
            },
        ]
    }
    assert cached.json() == resolved.json()
    # Single-flight: the read that timed out joined the in-flight probe
    # instead of starting a second one, and the cached read probed nothing.
    assert probe_calls == 1


@pytest.mark.asyncio
async def test_claude_native_model_options_config_error_is_not_retryable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An authoritative-empty catalog answers 424, not the retryable 503.

    The AP server treats 503 as a "runner still booting" retry window; a
    configuration failure (workspace exposes no Claude models) can't be
    retried away, so it must use a distinct status.
    """
    import click

    from omnigent.harnesses.claude_native.main import ClaudeNativeUcodeConfig

    conv_id = "7b527915981fe729dd9a19a6dfcbca48"
    claude_spec = _harness_spec("claude-native")

    def _resolve(*, spec: AgentSpec | None) -> ClaudeNativeUcodeConfig:
        del spec
        raise click.ClickException("Databricks profile 'p' exposes no Claude model services.")

    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.main.resolve_native_claude_config", _resolve
    )

    async def _fake_auto_create(
        session_id: str,
        resource_registry: Any,
        publish_event: Any,
        **kwargs: Any,
    ) -> SessionResourceView:
        del resource_registry, publish_event, kwargs
        return SessionResourceView(
            id="terminal_claude_main",
            type="terminal",
            session_id=session_id,
            name="claude:main",
            metadata={"terminal_name": "claude", "session_key": "main", "running": True},
        )

    monkeypatch.setattr(
        "omnigent.runner.native.orchestration._auto_create_claude_terminal", _fake_auto_create
    )
    app, _ = await _build_app_for_spec(claude_spec)

    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={"session_id": conv_id, "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb"},
        )
        assert create_resp.status_code == 201, create_resp.text
        resp = await client.get(f"/v1/sessions/{conv_id}/claude-model-options")

    assert resp.status_code == 424
    body = resp.json()
    assert body["error"] == "claude_native_model_options_config"
    assert "exposes no Claude model services" in body["detail"]


@pytest.mark.asyncio
@pytest.mark.parametrize("empty", [False, True])
async def test_claude_native_model_options_expire_and_reread_the_store(
    monkeypatch: pytest.MonkeyPatch,
    empty: bool,
) -> None:
    """The session listing follows the store once its cache TTL passes.

    A store refresh (the background re-probe) must reach the picker without
    a runner restart: an expired entry re-reads the store instead of serving
    the rows it cached at first read, and a warm store costs no new probe.
    """
    from omnigent.harnesses.claude_native.main import (
        ClaudeModelProbe,
        ClaudeNativeUcodeConfig,
        claude_catalog_fingerprint,
    )
    from omnigent.models import model_catalog_store
    from tests.runner.conftest import REAL_CLAUDE_LAUNCH_CATALOG

    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.main.claude_launch_catalog", REAL_CLAUDE_LAUNCH_CATALOG
    )
    monkeypatch.setattr(
        "omnigent.runner.model_option_routes._CLAUDE_MODEL_OPTIONS_CACHE_TTL_S", 0.0
    )
    conv_id = "8c1f2e3d4a5b46c7d8e9f0a1b2c3d4e5"
    claude_spec = _harness_spec("claude-native")

    config = ClaudeNativeUcodeConfig(
        env={"ANTHROPIC_DEFAULT_OPUS_MODEL": "system.ai.claude-opus-4-10"},
        api_key_helper="printf token",
        model="system.ai.claude-opus-4-10",
    )

    def _resolve(*, spec: AgentSpec | None) -> ClaudeNativeUcodeConfig:
        del spec
        return config

    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.main.resolve_native_claude_config", _resolve
    )
    probe_calls: list[int] = []

    async def _probe(claude_config: object) -> ClaudeModelProbe:
        del claude_config
        probe_calls.append(1)
        return ClaudeModelProbe(
            alias_rows=[
                {"id": "opus", "model": "system.ai.claude-opus-4-10", "displayName": "Opus 4.10"}
            ],
            default_model="system.ai.claude-opus-4-10",
            default_label="Opus 4.10",
        )

    monkeypatch.setattr("omnigent.harnesses.claude_native.main.probe_claude_model_options", _probe)

    async def _fake_auto_create(
        session_id: str,
        resource_registry: Any,
        publish_event: Any,
        **kwargs: Any,
    ) -> SessionResourceView:
        del resource_registry, publish_event, kwargs
        return SessionResourceView(
            id="terminal_claude_main",
            type="terminal",
            session_id=session_id,
            name="claude:main",
            metadata={"terminal_name": "claude", "session_key": "main", "running": True},
        )

    monkeypatch.setattr(
        "omnigent.runner.native.orchestration._auto_create_claude_terminal", _fake_auto_create
    )
    app, _ = await _build_app_for_spec(claude_spec)
    refreshed = [
        {
            "id": "opus",
            "model": "system.ai.claude-opus-5",
            "displayName": "Opus 5",
            "isDefault": True,
        }
    ]
    if empty:
        refreshed = []

    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={"session_id": conv_id, "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb"},
        )
        assert create_resp.status_code == 201, create_resp.text
        first = await client.get(f"/v1/sessions/{conv_id}/claude-model-options")
        # The store converges on its own (a background re-probe); the
        # expired entry must pick that up on the next read.
        model_catalog_store.write_catalog(
            "claude-native", claude_catalog_fingerprint(config), refreshed
        )
        second = await client.get(f"/v1/sessions/{conv_id}/claude-model-options")

    assert first.status_code == 200
    assert [row["model"] for row in first.json()["models"]] == ["system.ai.claude-opus-4-10"]
    assert second.status_code == 200
    assert [row["model"] for row in second.json()["models"]] == [row["model"] for row in refreshed]
    # A warm store re-read costs no new harness probe.
    assert probe_calls == [1]


@pytest.mark.asyncio
async def test_claude_native_model_options_retire_when_a_launch_records_its_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A relaunch under another provider lists that provider's rows at once.

    The rows cache is keyed by session, not by launch config, so recording
    the config a launch resolved must retire rows listed under the previous
    one rather than serving them until the cache TTL passes.
    """
    from omnigent.harnesses.claude_native.main import ClaudeModelProbe, ClaudeNativeUcodeConfig
    from tests.runner.conftest import REAL_CLAUDE_LAUNCH_CATALOG

    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.main.claude_launch_catalog", REAL_CLAUDE_LAUNCH_CATALOG
    )
    conv_id = "9d2e3f4a5b6c47d8e9f0a1b2c3d4e5f6"
    claude_spec = _harness_spec("claude-native")

    def _config(model: str) -> ClaudeNativeUcodeConfig:
        return ClaudeNativeUcodeConfig(
            env={"ANTHROPIC_DEFAULT_OPUS_MODEL": model},
            api_key_helper="printf token",
            model=model,
        )

    def _resolve(*, spec: AgentSpec | None) -> ClaudeNativeUcodeConfig:
        del spec
        return _config("system.ai.claude-opus-4-10")

    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.main.resolve_native_claude_config", _resolve
    )

    async def _probe(claude_config: ClaudeNativeUcodeConfig) -> ClaudeModelProbe:
        return ClaudeModelProbe(
            alias_rows=[{"id": "opus", "model": claude_config.model, "displayName": "Opus"}],
            default_model=claude_config.model,
            default_label="Opus",
        )

    monkeypatch.setattr("omnigent.harnesses.claude_native.main.probe_claude_model_options", _probe)
    recorders: list[Any] = []

    async def _fake_auto_create(
        session_id: str,
        resource_registry: Any,
        publish_event: Any,
        **kwargs: Any,
    ) -> SessionResourceView:
        del resource_registry, publish_event
        recorders.append(kwargs["record_launch_config"])
        return SessionResourceView(
            id="terminal_claude_main",
            type="terminal",
            session_id=session_id,
            name="claude:main",
            metadata={"terminal_name": "claude", "session_key": "main", "running": True},
        )

    monkeypatch.setattr(
        "omnigent.runner.native.orchestration._auto_create_claude_terminal", _fake_auto_create
    )
    app, _ = await _build_app_for_spec(claude_spec)

    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={"session_id": conv_id, "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb"},
        )
        assert create_resp.status_code == 201, create_resp.text
        before = await client.get(f"/v1/sessions/{conv_id}/claude-model-options")
        # The next launch resolves another provider (a re-pointed default).
        recorders[-1](conv_id, _config("system.ai.claude-opus-5"))
        after = await client.get(f"/v1/sessions/{conv_id}/claude-model-options")

    assert [row["model"] for row in before.json()["models"]] == ["system.ai.claude-opus-4-10"]
    assert [row["model"] for row in after.json()["models"]] == ["system.ai.claude-opus-5"]


@pytest.mark.asyncio
async def test_events_codex_native_plan_mode_requires_loaded_bridge(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    Codex-native Plan-mode updates fail when no Codex bridge is loaded.

    The AP server treats a 2xx runner response as proof that the UI can show
    Plan mode. Returning 204 when no bridge state exists would therefore
    persist a false Plan indicator even though Codex app-server never received
    ``thread/settings/update``.
    """
    conv_id = "290b63ecec11a7ae5b93da19be2d9195"
    monkeypatch.setattr(codex_native_bridge, "_BRIDGE_ROOT", tmp_path / "codex-bridge")

    codex_native_spec = _harness_spec("codex-native", model="gpt-5.4")

    app, _ = await _build_app_for_spec(codex_native_spec)

    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={"session_id": conv_id, "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb"},
        )
        assert create_resp.status_code == 201, create_resp.text

        resp = await client.post(
            f"/v1/sessions/{conv_id}/events",
            json={"type": "plan_mode_change", "enabled": True},
        )

    assert resp.status_code == 503, resp.text
    assert "loaded Codex bridge" in resp.text


@pytest.mark.asyncio
@pytest.mark.parametrize("stalled_close", [False, True])
async def test_events_interrupt_on_codex_native_uses_turn_interrupt_without_marker(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    stalled_close: bool,
) -> None:
    """
    POST ``/events`` interrupt on a codex-native session calls
    Codex app-server ``turn/interrupt``.

    Codex's TUI interrupt key is only a UI shortcut for the structured
    app-server call. The runner/web path must use the app-server protocol
    directly so Codex validates the active turn id and returns only after the
    abort is accepted. Codex records the interrupt as a turn-status edge, not
    as a message, so the runner still must not synthesize a
    ``[System: interrupted]`` bubble.

    Pins:
    1. ``turn/interrupt`` is sent with the recorded thread/turn ids.
    2. NO ``[System: interrupted]`` marker is persisted to AP.
    3. The session is NOT added to ``_interrupted_sessions``; no marker in
       ``_session_histories``.
    """
    from omnigent.harnesses.codex_native import app_server as codex_native_app_server
    from omnigent.runner.app import _session_histories_ref

    conv_id = "83d1472d16e3e635c84ca44f29624fca"
    monkeypatch.setattr(codex_native_bridge, "_BRIDGE_ROOT", tmp_path / "codex-bridge")
    bridge_dir = codex_native_bridge.bridge_dir_for_bridge_id(conv_id)
    codex_native_bridge.write_bridge_state(
        bridge_dir,
        codex_native_bridge.CodexNativeBridgeState(
            session_id=conv_id,
            socket_path="ws://127.0.0.1:43210",
            thread_id="thread_codex",
            codex_home=str(tmp_path / "codex-home"),
            active_turn_id="turn_codex",
        ),
    )

    fake_client = _RecordingCodexAppServerClient(
        transport="ws://127.0.0.1:43210",
        client_name="omnigent-codex-native-runner",
    )
    close_cancelled: list[bool] = []
    if stalled_close:
        from omnigent.runner.native import interrupt as native_interrupt

        monkeypatch.setattr(native_interrupt, "_CODEX_INTERRUPT_CLOSE_TIMEOUT_S", 0.02)

        async def stall_close() -> None:
            try:
                await asyncio.Event().wait()
            finally:
                close_cancelled.append(True)

        monkeypatch.setattr(fake_client, "close", stall_close)

    def _fake_client_for_transport(
        transport: str,
        *,
        client_name: str = "omnigent",
    ) -> _RecordingCodexAppServerClient:
        """
        Return the fake Codex app-server client for the recorded bridge state.

        :param transport: App-server transport from bridge state, e.g.
            ``"ws://127.0.0.1:43210"``.
        :param client_name: Client name supplied by the runner, e.g.
            ``"omnigent-codex-native-runner"``.
        :returns: Fake client that records JSON-RPC calls.
        """
        assert transport == fake_client.transport
        assert client_name == fake_client.client_name
        return fake_client

    monkeypatch.setattr(
        codex_native_app_server,
        "client_for_transport",
        _fake_client_for_transport,
    )

    codex_native_spec = _harness_spec("codex-native")

    async def _resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        """Return the codex-native spec for any agent_id."""
        del agent_id, session_id
        return codex_native_spec

    server_client = _EventRecordingServerClient()
    pm = _FakeProcessManager(_ScriptedHarnessClient([]))
    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=server_client,  # type: ignore[arg-type]
    )

    async with _runner_client(app) as client:
        # Seeds _session_spec_cache so the dispatch detects "codex-native".
        create_resp = await client.post(
            "/v1/sessions",
            json={"session_id": conv_id, "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb"},
        )
        assert create_resp.status_code == 201, create_resp.text

        async with asyncio.timeout(budget(5)):
            int_resp = await client.post(
                f"/v1/sessions/{conv_id}/events",
                json={"type": "interrupt"},
            )

        captured_history = list(_session_histories_ref.get(conv_id, []))
        flagged = conv_id in app.state.interrupted_sessions

    assert int_resp.status_code == 204, (
        f"codex-native interrupt must return 204; got {int_resp.status_code}: {int_resp.text}"
    )

    # 1) The runner reached Codex app-server's structured interrupt path. If
    # this is empty, the handler regressed to a terminal-only or no-op cancel.
    assert fake_client.connected
    assert fake_client.closed is not stalled_close
    assert close_cancelled == ([True] if stalled_close else [])
    assert fake_client.requests == [
        (
            "turn/interrupt",
            {
                "threadId": "thread_codex",
                "turnId": "turn_codex",
            },
        )
    ], (
        f"codex-native interrupt must call turn/interrupt with the active "
        f"thread/turn ids; got {fake_client.requests!r}."
    )

    # 2) NO marker persisted — a synthesized [System: interrupted] would diverge
    # the web UI from Codex's own session (the mismatch this revert removes).
    marker_texts = [
        b.get("text")
        for data in server_client.posted_items
        for b in (data.get("item_data") or {}).get("content", [])
        if isinstance(b, dict)
    ]
    assert not any("interrupted" in (t or "").lower() for t in marker_texts), (
        f"codex-native interrupt must NOT persist an interrupted marker; "
        f"posted item texts were {marker_texts!r}."
    )

    # 3) Not flagged, and nothing leaks into the runner's in-memory history.
    assert not flagged, f"codex-native session {conv_id!r} must not be flagged interrupted."
    assert all(
        not (
            h.get("role") == "user"
            and any("interrupted" in (b.get("text") or "").lower() for b in h.get("content", []))
        )
        for h in captured_history
    ), f"no interrupt marker should enter _session_histories; got {captured_history!r}"


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["running", "idle", "newer_turn", "missing_turn", "rpc_failure"])
async def test_events_interrupt_codex_side_chat_leaves_parent_turn_running(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    case: str,
) -> None:
    from omnigent.harnesses.codex_native import app_server as codex_native_app_server

    conv_id = "acbeddbbce38421b921a7abbe82f7176"
    monkeypatch.setattr(codex_native_bridge, "_BRIDGE_ROOT", tmp_path / "codex-bridge")
    bridge_dir = codex_native_bridge.bridge_dir_for_bridge_id(conv_id)
    codex_native_bridge.write_bridge_state(
        bridge_dir,
        codex_native_bridge.CodexNativeBridgeState(
            session_id=conv_id,
            socket_path="ws://127.0.0.1:43210",
            thread_id="thread_parent",
            codex_home=str(tmp_path / "codex-home"),
            active_turn_id="turn_parent",
        ),
    )
    fake_client = _RecordingCodexAppServerClient(
        transport="ws://127.0.0.1:43210", client_name="omnigent-codex-native-runner"
    )
    original_request = fake_client.request

    async def request(method: str, params: dict[str, Any]) -> dict[str, Any]:
        result = await original_request(method, params)
        message = {
            "idle": "no active turn to interrupt",
            "newer_turn": "expected active turn id turn_side but found turn_new",
            "rpc_failure": "thread-store internal error",
        }.get(case)
        if message is not None:
            raise codex_native_app_server.CodexAppServerResponseError(
                {"code": -32603 if case == "rpc_failure" else -32600, "message": message}
            )
        return result

    monkeypatch.setattr(fake_client, "request", request)
    monkeypatch.setattr(
        codex_native_app_server, "client_for_transport", lambda *_args, **_kwargs: fake_client
    )
    spec = _harness_spec("codex-native")

    async def resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        return spec

    pm = _FakeProcessManager(_ScriptedHarnessClient([]))
    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        spec_resolver=resolver,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    payload = {"type": "interrupt", "codex_side_thread_id": "thread_side"}
    if case != "missing_turn":
        payload["codex_side_turn_id"] = "turn_side"
    async with _runner_client(app) as client:
        created = await client.post(
            "/v1/sessions", json={"session_id": conv_id, "agent_id": "agent_side"}
        )
        assert created.status_code == 201, created.text
        if case == "rpc_failure":
            response = await client.post(f"/v1/sessions/{conv_id}/events", json=payload)
            assert response.status_code == 409, response.text
            assert response.json()["error"] == "codex_side_chat_rejected"
            assert response.json()["detail"] == "thread-store internal error"
        else:
            response = await client.post(f"/v1/sessions/{conv_id}/events", json=payload)
            assert response.status_code == (400 if case == "missing_turn" else 202), response.text

    assert fake_client.connected == (case != "missing_turn")
    assert fake_client.closed == (case != "missing_turn")
    assert fake_client.requests == (
        []
        if case == "missing_turn"
        else [("turn/interrupt", {"threadId": "thread_side", "turnId": "turn_side"})]
    )
    parent_state = codex_native_bridge.read_bridge_state(bridge_dir)
    assert parent_state is not None and parent_state.active_turn_id == "turn_parent"
    assert pm.cancelled == []
    assert pm.released == []
    assert conv_id not in app.state.interrupted_sessions


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("child_id", "failure", "status"),
    [
        ("conv_side", None, 200),
        (None, None, 400),
        ("", None, 400),
        (12, None, 400),
        ("conv_side", SideChatValidationError("Internal validation detail"), 400),
        ("conv_side", json.JSONDecodeError("Internal parser detail", "invalid", 0), 503),
        ("conv_side", RuntimeError("The forwarder is unavailable."), 503),
        ("conv_side", httpx.ConnectError("Connection lost"), 503),
    ],
    ids=[
        "resumed",
        "missing-id",
        "empty-id",
        "invalid-id",
        "wrong-child",
        "invalid-history",
        "unavailable",
        "disconnected",
    ],
)
async def test_events_resume_codex_side_chat_leaves_parent_turn_running(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    child_id: str | int | None,
    failure: Exception | None,
    status: int,
) -> None:
    from omnigent.harnesses.codex_native import side_chat

    conv_id = "acbeddbbce38421b921a7abbe82f7176"
    monkeypatch.setattr(codex_native_bridge, "_BRIDGE_ROOT", tmp_path / "codex-bridge")
    bridge_dir = codex_native_bridge.bridge_dir_for_bridge_id(conv_id)
    codex_native_bridge.write_bridge_state(
        bridge_dir,
        codex_native_bridge.CodexNativeBridgeState(
            session_id=conv_id,
            socket_path="ws://127.0.0.1:43210",
            thread_id="thread_parent",
            codex_home=str(tmp_path / "codex-home"),
            active_turn_id="turn_parent",
        ),
    )
    resume = AsyncMock(side_effect=failure)
    monkeypatch.setattr(side_chat, "resume_side_chat", resume)
    app, pm = await _build_app_for_spec(_harness_spec("codex-native"))
    async with _runner_client(app) as client:
        created = await client.post(
            "/v1/sessions", json={"session_id": conv_id, "agent_id": "agent_side"}
        )
        assert created.status_code == 201, created.text
        spawns_before = list(pm.get_client_calls)
        response = await client.post(
            f"/v1/sessions/{conv_id}/events",
            json={"type": "codex_side_chat_resume", "codex_side_session_id": child_id},
        )

    assert response.status_code == status, response.text
    if status == 200:
        assert response.json() == {"resumed": True}
    elif isinstance(failure, SideChatValidationError):
        assert response.json() == {
            "error": "invalid_request",
            "detail": "This session is not a side chat of the active Codex parent.",
        }
    elif status == 503:
        assert response.json() == {
            "error": "codex_side_chat_unavailable",
            "detail": "The Codex side chat could not be resumed; try again.",
        }
    if isinstance(child_id, str) and child_id:
        resume.assert_awaited_once_with(bridge_dir, child_id)
    else:
        resume.assert_not_awaited()
    parent_state = codex_native_bridge.read_bridge_state(bridge_dir)
    assert parent_state is not None and parent_state.active_turn_id == "turn_parent"
    assert pm.get_client_calls == spawns_before
    assert pm.cancelled == []
    assert pm.released == []
    assert conv_id not in app.state.interrupted_sessions


@pytest.mark.asyncio
async def test_events_stop_session_on_codex_native_uses_turn_interrupt_without_marker(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    POST ``/events`` ``stop_session`` on codex-native interrupts the active turn.

    Regression guard for the cancel-floor work: ``stop_session`` only
    special-cased claude-native, so codex-native fell into
    ``_cancel_inprocess_turn``, which flags the session interrupted and (on the
    next turn or a live-task race) synthesizes the ``[System: interrupted]``
    marker Codex never emits. codex-native must reach the same app-server
    ``turn/interrupt`` path as the interrupt branch.

    Pins (sister to ``...interrupt_on_codex_native...``):
    1. ``turn/interrupt`` is sent with the recorded thread/turn ids.
    2. NO ``[System: interrupted]`` marker is persisted to AP.
    3. The session is NOT added to ``_interrupted_sessions``; no marker leaks
       into ``_session_histories``.
    """
    from omnigent.harnesses.codex_native import app_server as codex_native_app_server
    from omnigent.runner.app import _session_histories_ref

    conv_id = "fa87fda193a47e99e6a2599e44032807"
    monkeypatch.setattr(codex_native_bridge, "_BRIDGE_ROOT", tmp_path / "codex-bridge")
    bridge_dir = codex_native_bridge.bridge_dir_for_bridge_id(conv_id)
    codex_native_bridge.write_bridge_state(
        bridge_dir,
        codex_native_bridge.CodexNativeBridgeState(
            session_id=conv_id,
            socket_path="ws://127.0.0.1:43211",
            thread_id="thread_codex_stop",
            codex_home=str(tmp_path / "codex-home"),
            active_turn_id="turn_codex_stop",
        ),
    )

    fake_client = _RecordingCodexAppServerClient(
        transport="ws://127.0.0.1:43211",
        client_name="omnigent-codex-native-runner",
    )

    def _fake_client_for_transport(
        transport: str,
        *,
        client_name: str = "omnigent",
    ) -> _RecordingCodexAppServerClient:
        """
        Return the fake Codex app-server client for the stop-session path.

        :param transport: App-server transport from bridge state, e.g.
            ``"ws://127.0.0.1:43211"``.
        :param client_name: Client name supplied by the runner, e.g.
            ``"omnigent-codex-native-runner"``.
        :returns: Fake client that records JSON-RPC calls.
        """
        assert transport == fake_client.transport
        assert client_name == fake_client.client_name
        return fake_client

    monkeypatch.setattr(
        codex_native_app_server,
        "client_for_transport",
        _fake_client_for_transport,
    )

    codex_native_spec = _harness_spec("codex-native")

    async def _resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        """Return the codex-native spec for any agent_id."""
        del agent_id, session_id
        return codex_native_spec

    server_client = _EventRecordingServerClient()
    pm = _FakeProcessManager(_ScriptedHarnessClient([]))
    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=server_client,  # type: ignore[arg-type]
    )

    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={"session_id": conv_id, "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb"},
        )
        assert create_resp.status_code == 201, create_resp.text

        stop_resp = await client.post(
            f"/v1/sessions/{conv_id}/events",
            json={"type": "stop_session"},
        )

        captured_history = list(_session_histories_ref.get(conv_id, []))
        flagged = conv_id in app.state.interrupted_sessions

    assert stop_resp.status_code == 204, (
        f"codex-native stop_session must return 204; got {stop_resp.status_code}: {stop_resp.text}"
    )

    # 1) The runner reached Codex app-server's structured interrupt path. If
    # this is empty, stop_session regressed to the in-process cancel floor or
    # the old terminal-key path.
    assert fake_client.connected
    assert fake_client.closed
    assert fake_client.requests == [
        (
            "turn/interrupt",
            {
                "threadId": "thread_codex_stop",
                "turnId": "turn_codex_stop",
            },
        )
    ], (
        f"codex-native stop_session must call turn/interrupt with the active "
        f"thread/turn ids; got {fake_client.requests!r}."
    )

    # 2) NO marker persisted — the in-process floor would have synthesized one.
    marker_texts = [
        b.get("text")
        for data in server_client.posted_items
        for b in (data.get("item_data") or {}).get("content", [])
        if isinstance(b, dict)
    ]
    assert not any("interrupted" in (t or "").lower() for t in marker_texts), (
        f"codex-native stop_session must NOT persist an interrupted marker; "
        f"posted item texts were {marker_texts!r}."
    )

    # 3) Not flagged (the in-process floor's _interrupted_sessions.add never ran),
    # and nothing leaks into the runner's in-memory history.
    assert not flagged, (
        f"codex-native session {conv_id!r} must not be flagged interrupted — a "
        f"stale flag would taint the next turn with a bogus marker."
    )
    assert all(
        not (
            h.get("role") == "user"
            and any("interrupted" in (b.get("text") or "").lower() for b in h.get("content", []))
        )
        for h in captured_history
    ), f"no interrupt marker should enter _session_histories; got {captured_history!r}"


@pytest.mark.asyncio
@pytest.mark.parametrize("event_type", ["interrupt", "stop_session"])
async def test_events_stop_on_codex_native_cancels_mcp_startup_without_active_turn(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    event_type: str,
) -> None:
    """
    Stop/interrupt with no active turn cancels in-flight MCP startup.

    During codex-native startup no turn id is recorded yet, so Stop used to
    204 no-op while Codex sat wedged on a slow or failing MCP server
    (issue #2058). The handler must flip the bridge's pending servers to
    ``cancelled`` (unblocking the executor's first-turn gate) and send the
    Codex TUI's startup interrupt — ``turn/interrupt`` with an empty turn
    id — instead of doing nothing.
    """
    from omnigent.harnesses.codex_native import app_server as codex_native_app_server

    conv_id = f"36ea25fd09df4a2d85136100fbecd3e9{event_type}"
    monkeypatch.setattr(codex_native_bridge, "_BRIDGE_ROOT", tmp_path / "codex-bridge")
    # Abort the session-create auto-terminal path before it reaches
    # ``clear_bridge_state`` — otherwise the seeded bridge state below is
    # wiped on hosts where the codex CLI/provider config exist (in CI the
    # auto-create aborts on its own before the clear).
    from omnigent.runner import app as runner_app_module

    async def _fail_launch_config(**kwargs: Any) -> None:
        """Abort codex auto-create before it clears bridge state."""
        del kwargs
        raise RuntimeError("launch config disabled in test")

    monkeypatch.setattr(runner_app_module, "_codex_native_launch_config", _fail_launch_config)
    bridge_dir = codex_native_bridge.bridge_dir_for_bridge_id(conv_id)
    codex_native_bridge.write_bridge_state(
        bridge_dir,
        codex_native_bridge.CodexNativeBridgeState(
            session_id=conv_id,
            socket_path="ws://127.0.0.1:43212",
            thread_id="thread_codex_mcp",
            codex_home=str(tmp_path / "codex-home"),
            active_turn_id=None,
        ),
    )
    codex_native_bridge.update_mcp_server_startup(bridge_dir, "storage-console", "starting")

    fake_client = _RecordingCodexAppServerClient(
        transport="ws://127.0.0.1:43212",
        client_name="omnigent-codex-native-runner",
    )

    def _fake_client_for_transport(
        transport: str,
        *,
        client_name: str = "omnigent",
    ) -> _RecordingCodexAppServerClient:
        """
        Return the fake Codex app-server client for the startup-cancel path.

        :param transport: App-server transport from bridge state, e.g.
            ``"ws://127.0.0.1:43212"``.
        :param client_name: Client name supplied by the runner, e.g.
            ``"omnigent-codex-native-runner"``.
        :returns: Fake client that records JSON-RPC calls.
        """
        assert transport == fake_client.transport
        assert client_name == fake_client.client_name
        return fake_client

    monkeypatch.setattr(
        codex_native_app_server,
        "client_for_transport",
        _fake_client_for_transport,
    )

    codex_native_spec = _harness_spec("codex-native")

    async def _resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        """Return the codex-native spec for any agent_id."""
        del agent_id, session_id
        return codex_native_spec

    server_client = _EventRecordingServerClient()
    pm = _FakeProcessManager(_ScriptedHarnessClient([]))
    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=server_client,  # type: ignore[arg-type]
    )

    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={"session_id": conv_id, "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb"},
        )
        assert create_resp.status_code == 201, create_resp.text

        stop_resp = await client.post(
            f"/v1/sessions/{conv_id}/events",
            json={"type": event_type},
        )

    assert stop_resp.status_code == 204, (
        f"codex-native {event_type} must return 204; got {stop_resp.status_code}: {stop_resp.text}"
    )
    # The Codex TUI's startup interrupt shape: turn/interrupt with an
    # EMPTY turn id (its ``startup_interrupt``); a recorded-turn shape
    # here would be rejected by the app-server mid-startup.
    assert fake_client.requests == [
        (
            "turn/interrupt",
            {"threadId": "thread_codex_mcp", "turnId": ""},
        )
    ], (
        f"codex-native {event_type} during MCP startup must send the startup "
        f"interrupt (empty turnId); got {fake_client.requests!r}."
    )
    # The local flip is authoritative even if Codex never acknowledges
    # the interrupt.
    assert codex_native_bridge.read_mcp_startup(bridge_dir) == {
        "storage-console": {"status": "cancelled", "error": None}
    }
    # And the flipped map is PUBLISHED: the forwarder only reposts when it
    # changes the map itself and codex's cancelled edges are owner-only,
    # so without this post the web band would stay stuck on "starting".
    assert server_client.posted_mcp_startup == [
        {"servers": {"storage-console": {"status": "cancelled", "error": None}}}
    ], (
        f"codex-native {event_type} must publish the cancelled MCP map; "
        f"got {server_client.posted_mcp_startup!r}."
    )


@pytest.mark.asyncio
async def test_events_interrupt_on_codex_native_with_turn_and_mcp_stops_both(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    Stop during a startup-deferred turn interrupts the turn AND the startup.

    Codex accepts ``turn/start`` mid-MCP-startup and defers its execution
    until the round settles, so a Stop pressed in that window finds an
    active turn id recorded. Interrupting only the turn would leave the
    user watching a startup they asked to stop — the handler must also
    send the startup interrupt (empty turn id, best-effort, first) and
    flip the bridge's pending servers to ``cancelled``.
    """
    from omnigent.harnesses.codex_native import app_server as codex_native_app_server

    conv_id = "14fb6a0dde97fc0f7a58a84e1be2c538"
    monkeypatch.setattr(codex_native_bridge, "_BRIDGE_ROOT", tmp_path / "codex-bridge")
    # Keep the seeded bridge state alive through session create (see the
    # sister startup-cancel test for why auto-create must abort early).
    from omnigent.runner import app as runner_app_module

    async def _fail_launch_config(**kwargs: Any) -> None:
        """Abort codex auto-create before it clears bridge state."""
        del kwargs
        raise RuntimeError("launch config disabled in test")

    monkeypatch.setattr(runner_app_module, "_codex_native_launch_config", _fail_launch_config)
    bridge_dir = codex_native_bridge.bridge_dir_for_bridge_id(conv_id)
    codex_native_bridge.write_bridge_state(
        bridge_dir,
        codex_native_bridge.CodexNativeBridgeState(
            session_id=conv_id,
            socket_path="ws://127.0.0.1:43214",
            thread_id="thread_codex_dual",
            codex_home=str(tmp_path / "codex-home"),
            active_turn_id="turn_deferred",
        ),
    )
    codex_native_bridge.update_mcp_server_startup(bridge_dir, "storage-console", "starting")

    fake_client = _RecordingCodexAppServerClient(
        transport="ws://127.0.0.1:43214",
        client_name="omnigent-codex-native-runner",
    )

    def _fake_client_for_transport(
        transport: str,
        *,
        client_name: str = "omnigent",
    ) -> _RecordingCodexAppServerClient:
        """
        Return the fake Codex app-server client for the dual-stop path.

        :param transport: App-server transport from bridge state, e.g.
            ``"ws://127.0.0.1:43214"``.
        :param client_name: Client name supplied by the runner, e.g.
            ``"omnigent-codex-native-runner"``.
        :returns: Fake client that records JSON-RPC calls.
        """
        assert transport == fake_client.transport
        assert client_name == fake_client.client_name
        return fake_client

    monkeypatch.setattr(
        codex_native_app_server,
        "client_for_transport",
        _fake_client_for_transport,
    )

    codex_native_spec = _harness_spec("codex-native")

    async def _resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        """Return the codex-native spec for any agent_id."""
        del agent_id, session_id
        return codex_native_spec

    server_client = _EventRecordingServerClient()
    pm = _FakeProcessManager(_ScriptedHarnessClient([]))
    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=server_client,  # type: ignore[arg-type]
    )

    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={"session_id": conv_id, "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb"},
        )
        assert create_resp.status_code == 201, create_resp.text

        int_resp = await client.post(
            f"/v1/sessions/{conv_id}/events",
            json={"type": "interrupt"},
        )

    assert int_resp.status_code == 204, int_resp.text
    # Startup interrupt (empty turnId) first — best-effort — then the
    # recorded turn's interrupt.
    assert fake_client.requests == [
        ("turn/interrupt", {"threadId": "thread_codex_dual", "turnId": ""}),
        ("turn/interrupt", {"threadId": "thread_codex_dual", "turnId": "turn_deferred"}),
    ], f"dual stop must send startup interrupt then turn interrupt; got {fake_client.requests!r}."
    assert codex_native_bridge.read_mcp_startup(bridge_dir) == {
        "storage-console": {"status": "cancelled", "error": None}
    }
    # The cancelled map is published to the session (band + snapshot update).
    assert server_client.posted_mcp_startup == [
        {"servers": {"storage-console": {"status": "cancelled", "error": None}}}
    ]


@pytest.mark.asyncio
async def test_events_interrupt_on_codex_native_without_turn_or_mcp_is_noop(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    Stop with no active turn and no pending MCP startup stays a 204 no-op.

    An idle codex-native session must not send spurious ``turn/interrupt``
    requests to the app-server on every Stop press.
    """
    from omnigent.harnesses.codex_native import app_server as codex_native_app_server

    conv_id = "5cb0fd92163581dee07e5462a93d5021"
    monkeypatch.setattr(codex_native_bridge, "_BRIDGE_ROOT", tmp_path / "codex-bridge")
    # Keep the seeded bridge state alive through session create (see the
    # sister startup-cancel test for why auto-create must abort early).
    from omnigent.runner import app as runner_app_module

    async def _fail_launch_config(**kwargs: Any) -> None:
        """Abort codex auto-create before it clears bridge state."""
        del kwargs
        raise RuntimeError("launch config disabled in test")

    monkeypatch.setattr(runner_app_module, "_codex_native_launch_config", _fail_launch_config)
    bridge_dir = codex_native_bridge.bridge_dir_for_bridge_id(conv_id)
    codex_native_bridge.write_bridge_state(
        bridge_dir,
        codex_native_bridge.CodexNativeBridgeState(
            session_id=conv_id,
            socket_path="ws://127.0.0.1:43213",
            thread_id="thread_codex_idle",
            codex_home=str(tmp_path / "codex-home"),
            active_turn_id=None,
        ),
    )

    def _fail_client_for_transport(
        transport: str,
        *,
        client_name: str = "omnigent",
    ) -> _RecordingCodexAppServerClient:
        """Fail the test if the runner opens an app-server connection."""
        raise AssertionError(
            f"idle codex-native interrupt must not reach the app-server; "
            f"attempted connect to {transport!r} as {client_name!r}"
        )

    monkeypatch.setattr(
        codex_native_app_server,
        "client_for_transport",
        _fail_client_for_transport,
    )

    codex_native_spec = _harness_spec("codex-native")

    async def _resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        """Return the codex-native spec for any agent_id."""
        del agent_id, session_id
        return codex_native_spec

    server_client = _EventRecordingServerClient()
    pm = _FakeProcessManager(_ScriptedHarnessClient([]))
    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=server_client,  # type: ignore[arg-type]
    )

    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={"session_id": conv_id, "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb"},
        )
        assert create_resp.status_code == 201, create_resp.text

        int_resp = await client.post(
            f"/v1/sessions/{conv_id}/events",
            json={"type": "interrupt"},
        )

    assert int_resp.status_code == 204, int_resp.text


@pytest.mark.parametrize("stop_event", ["interrupt", "stop_session"])
@pytest.mark.parametrize(
    "codex_state", ["no-thread", "idle-thread", "mcp-starting", "accepted-in-flight-labelled"]
)
@pytest.mark.asyncio
async def test_events_interrupt_on_codex_native_before_its_thread_cancels_the_held_turn(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    codex_state: str,
    stop_event: str,
) -> None:
    """
    Stop reaches the runner's turn while its message is not yet in Codex.

    Before Codex has a thread, or once it has one but no turn yet (the thread
    started while the message was still waiting to be submitted, possibly with
    its MCP servers still starting), there is no Codex turn to interrupt: the
    message is in the runner's own turn. Stop must interrupt and cancel that
    turn, or the message would still be sent; a pending MCP startup is still
    stopped as before. The runner then closes the turn's ``running`` edge itself,
    unless Codex accepted the message while the Stop raced its submission: that
    turn, recorded in the session's own (here CLI-labelled) bridge, keeps its own
    status.
    """
    from omnigent.harnesses.codex_native import app_server as codex_native_app_server
    from omnigent.runner import app as runner_app_module
    from omnigent.runner.app import _session_event_queues_ref
    from tests.runner.conftest import _BlockingHarnessClient, _sse

    conv_id = "7a4e2c9b1d3f4e6a8c0b2d4f6a8c0e1b"
    monkeypatch.setattr(codex_native_bridge, "_BRIDGE_ROOT", tmp_path / "codex-bridge")
    accepted_in_flight = codex_state == "accepted-in-flight-labelled"
    bridge_id = "0c1d2e3f4a5b6c7d8e9f0a1b2c3d4e5f" if accepted_in_flight else conv_id
    if accepted_in_flight:

        async def _labels(*, server_client: Any, session_id: str) -> dict[str, str]:
            del server_client, session_id
            return {codex_native_bridge.CODEX_NATIVE_BRIDGE_ID_LABEL_KEY: bridge_id}

        monkeypatch.setattr(runner_app_module, "_session_labels_for_runner_spawn", _labels)
    bridge_dir = codex_native_bridge.bridge_dir_for_bridge_id(bridge_id)
    idle_thread = codex_native_bridge.CodexNativeBridgeState(
        session_id=conv_id,
        socket_path="ws://127.0.0.1:43214",
        thread_id="thread_codex_started",
        codex_home=str(tmp_path / "codex-home"),
        active_turn_id=None,
    )

    async def _fail_launch_config(**kwargs: Any) -> None:
        """Keep Codex from starting, so the session has no bridge state."""
        del kwargs
        raise RuntimeError("launch config disabled in test")

    monkeypatch.setattr(runner_app_module, "_codex_native_launch_config", _fail_launch_config)
    app_server = _RecordingCodexAppServerClient(
        transport="ws://127.0.0.1:43214", client_name="omnigent-codex-native-runner"
    )
    monkeypatch.setattr(
        codex_native_app_server, "client_for_transport", lambda transport, **_: app_server
    )

    class _HarnessEndingOnInterrupt(_BlockingHarnessClient):
        """Hold the turn's stream open until interrupted, then end it cancelled."""

        async def post(self, url: str, *, json: dict[str, Any], timeout: Any = None) -> Any:
            response = await super().post(url, json=json, timeout=timeout)
            if json == {"type": "interrupt"}:
                if accepted_in_flight:
                    # The submission the Stop raced completes: Codex's turn is recorded.
                    codex_native_bridge.write_bridge_state(
                        bridge_dir, replace(idle_thread, active_turn_id="turn_accepted")
                    )
                self._gate.set()
            return response

    harness = _HarnessEndingOnInterrupt(
        [
            _sse({"type": "response.created", "response": {"id": "resp_held"}}),
            _sse({"type": "response.cancelled", "response": {"id": "resp_held"}}),
        ],
        asyncio.Event(),
    )
    codex_native_spec = _harness_spec("codex-native")

    async def _resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        del agent_id, session_id
        return codex_native_spec

    app = create_runner_app(
        process_manager=_FakeProcessManager(harness),  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )

    async with _runner_client(app) as client:
        created = await client.post(
            "/v1/sessions",
            json={"session_id": conv_id, "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb"},
        )
        assert created.status_code == 201, created.text
        sent = await client.post(
            f"/v1/sessions/{conv_id}/events",
            json={
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "hello"}],
            },
        )
        assert sent.status_code == 202, sent.text
        await asyncio.wait_for(harness.post_seen.wait(), timeout=5)
        turn = app.state.active_turns[conv_id]
        queue = _session_event_queues_ref.get(conv_id)
        _drain_session_event_queue(queue)
        if codex_state != "no-thread":
            codex_native_bridge.write_bridge_state(bridge_dir, idle_thread)
        if codex_state == "mcp-starting":
            codex_native_bridge.update_mcp_server_startup(
                bridge_dir, "storage-console", "starting"
            )

        stopped = await client.post(f"/v1/sessions/{conv_id}/events", json={"type": stop_event})
        assert stopped.status_code == 204, stopped.text
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.wait_for(turn, timeout=5)
        events = _drain_session_event_queue(queue)

    # The harness was told to stop the held turn, which ended cancelled, and the Stop settled.
    assert {"type": "interrupt"} in harness.patched_events
    assert turn.done()
    assert conv_id not in app.state.interrupted_sessions
    # With no Codex turn, nothing else closes the turn's ``running`` edge, so the runner does.
    statuses = [e.get("status") for e in events if e.get("type") == "session.status"]
    assert statuses == ([] if accepted_in_flight else ["idle"]), events
    if codex_state == "mcp-starting":
        # The MCP startup is still stopped: its servers cancelled and the startup interrupt sent.
        assert codex_native_bridge.read_mcp_startup(bridge_dir) == {
            "storage-console": {"status": "cancelled", "error": None}
        }
        assert app_server.requests == [
            ("turn/interrupt", {"threadId": "thread_codex_started", "turnId": ""})
        ]
    else:
        assert app_server.requests == []


async def _agy_executor_after_a_finished_turn(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    conv_id: str,
    on_status_read: Callable[[], None] = lambda: None,
) -> tuple[Any, list[str]]:
    """Return a real agy executor whose first turn finished, and the messages typed into agy.

    :param on_status_read: Called from agy's run-status RPC, on the reading thread.
    """
    from omnigent.harnesses.antigravity_native import bridge as antigravity_native_bridge
    from omnigent.harnesses.antigravity_native import rpc as antigravity_rpc
    from omnigent.inner import antigravity_native_executor as antigravity_native_executor_module
    from omnigent.inner.antigravity_native_executor import AntigravityNativeExecutor
    from omnigent.inner.executor import TurnComplete

    monkeypatch.setattr(antigravity_native_bridge, "_BRIDGE_ROOT", tmp_path / "agy-bridge")
    bridge_dir = antigravity_native_bridge.bridge_dir_for_bridge_id(conv_id)
    antigravity_native_bridge.write_bridge_state(
        bridge_dir,
        antigravity_native_bridge.AntigravityNativeBridgeState(
            session_id=conv_id,
            conversation_id="90468e33-38c3-4e48-ae9f-03c843196227",
        ),
    )
    rpc_statuses = ["RUNNING", "IDLE", "IDLE"]
    typed: list[str] = []
    status_lock = threading.Lock()
    input_at = (datetime.now(UTC) + timedelta(days=1)).isoformat().replace("+00:00", "Z")

    def _rpc_response(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/GetCascadeTrajectorySteps"):
            return httpx.Response(
                200,
                json={
                    "steps": [
                        {
                            "type": "CORTEX_STEP_TYPE_USER_INPUT",
                            "status": "CORTEX_STEP_STATUS_DONE",
                        },
                        {
                            "type": "CORTEX_STEP_TYPE_PLANNER_RESPONSE",
                            "status": "CORTEX_STEP_STATUS_DONE",
                        },
                    ]
                },
            )
        assert request.url.path.endswith("/GetAllCascadeTrajectories")
        on_status_read()
        with status_lock:
            status = rpc_statuses.pop(0) if rpc_statuses else "IDLE"
        return httpx.Response(
            200,
            json={
                "trajectorySummaries": {
                    "90468e33-38c3-4e48-ae9f-03c843196227": {
                        "status": f"CASCADE_RUN_STATUS_{status}",
                        "lastUserInputTime": input_at,
                        "trajectoryType": "CORTEX_TRAJECTORY_TYPE_CASCADE",
                    }
                }
            },
        )

    monkeypatch.setattr(antigravity_rpc, "_HTTP_TRANSPORT", httpx.MockTransport(_rpc_response))
    monkeypatch.setattr(antigravity_rpc, "_csrf_token_for_port", lambda _port: "test-token")
    monkeypatch.setattr(
        antigravity_native_executor_module,
        "resolve_language_server_port",
        lambda _conversation_id, **_kwargs: 52548,
    )
    monkeypatch.setattr(
        antigravity_native_executor_module,
        "inject_user_message_via_tui",
        lambda _bridge_dir, *, content, **_kwargs: typed.append(content),
    )
    executor = AntigravityNativeExecutor(bridge_dir=bridge_dir)

    async def _finish_previous_turn() -> list[Any]:
        return [
            event
            async for event in executor.run_turn(
                messages=[{"role": "user", "content": "finish the earlier turn"}],
                tools=[],
                system_prompt="",
            )
        ]

    prior_events = await _finish_previous_turn()
    assert len(prior_events) == 1 and isinstance(prior_events[0], TurnComplete)
    return executor, typed


@pytest.mark.asyncio
async def test_events_interrupt_before_an_antigravity_turn_reaches_harness_fences_delivery(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A confirmed idle Stop fences an accepted input still in external metadata lookup."""
    from omnigent.inner.executor import InterruptOutcome
    from omnigent.runner import app as runner_app_module
    from tests.runner.conftest import _sse

    conv_id = "9c4e2a6b8d0f4a1c3e5b7d9f1a3c5e7b"
    executor, _ = await _agy_executor_after_a_finished_turn(monkeypatch, tmp_path, conv_id)

    metadata_waiting = asyncio.Event()
    release_metadata = asyncio.Event()
    delay_metadata = False

    async def _labels(*, server_client: Any, session_id: str) -> dict[str, str]:
        del server_client
        assert session_id == conv_id
        if delay_metadata:
            metadata_waiting.set()
            await release_metadata.wait()
        return {}

    monkeypatch.setattr(runner_app_module, "_session_labels_for_runner_spawn", _labels)
    monkeypatch.setattr(runner_app_module, "_launch_native_terminal", AsyncMock(return_value=True))

    class _RetainedExecutorHarness(_ScriptedHarnessClient):
        async def post(self, url: str, *, json: dict[str, Any], timeout: Any = None) -> Any:
            if json == {"type": "interrupt"}:
                outcome = await executor.interrupt_session_outcome("main")
                self.interrupt_outcomes.append(outcome)
                status = {
                    InterruptOutcome.ALREADY_FINISHED: 200,
                    InterruptOutcome.INTERRUPTED: 204,
                    InterruptOutcome.FAILED: 503,
                }[outcome]
                return httpx.Response(status)
            return await super().post(url, json=json, timeout=timeout)

        def __init__(self) -> None:
            super().__init__([_sse({"type": "response.completed", "response": {"id": "resp"}})])
            self.interrupt_outcomes: list[InterruptOutcome] = []

    harness = _RetainedExecutorHarness()
    manager = _FakeProcessManager(harness)
    spec = _harness_spec("antigravity-native")

    async def _resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        del agent_id, session_id
        return spec

    app = create_runner_app(
        process_manager=manager,  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    async with _runner_client(app) as client:
        created = await client.post(
            "/v1/sessions",
            json={"session_id": conv_id, "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb"},
        )
        assert created.status_code == 201, created.text
        delay_metadata = True
        sent = await client.post(
            f"/v1/sessions/{conv_id}/events",
            json={
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "delete the build dir"}],
            },
        )
        assert sent.status_code == 202, sent.text
        await asyncio.wait_for(metadata_waiting.wait(), timeout=5)
        turn = app.state.active_turns[conv_id]
        stopped = await client.post(f"/v1/sessions/{conv_id}/events", json={"type": "interrupt"})
        assert stopped.status_code == 204, stopped.text
        assert harness.interrupt_outcomes == [InterruptOutcome.ALREADY_FINISHED]
        release_metadata.set()
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.wait_for(turn, timeout=5)

    assert harness.posted_bodies == []


class _HeldTurnStream:
    """Hold a harness app's turn stream on the wire: its headers, then its first frame.

    The harness starts a turn only after its first frames are sent, so a held frame
    leaves the input accepted but not started.
    """

    def __init__(self, app: Any) -> None:
        self._app = app
        self.accepted = asyncio.Event()
        self.release_headers = asyncio.Event()
        self.release_body = asyncio.Event()

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        streaming = False

        async def _send(message: Any) -> None:
            nonlocal streaming
            if message["type"] == "http.response.start":
                headers = dict(message["headers"])
                streaming = headers.get(b"content-type", b"").startswith(b"text/event-stream")
                if streaming:
                    self.accepted.set()
                    await self.release_headers.wait()
            elif streaming:
                await self.release_body.wait()
            await send(message)

        await self._app(scope, receive, _send)


@pytest.mark.parametrize("control", ["interrupt", "stop_session"])
@pytest.mark.parametrize("headers_arrive", ["before-stop", "during-stop"])
@pytest.mark.asyncio
async def test_antigravity_stop_never_delivers_an_input_accepted_but_not_started(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, control: str, headers_arrive: str
) -> None:
    """agy is idle, but the harness already holds the next input when Stop succeeds."""
    from omnigent.runner import app as runner_app_module
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter

    conv_id = uuid.uuid4().hex
    loop = asyncio.get_running_loop()
    headers_received = threading.Event()
    stopping = threading.Event()

    def _on_status_read() -> None:
        if stopping.is_set():
            # The stream headers reach the runner while agy's idle is being confirmed.
            loop.call_soon_threadsafe(held.release_headers.set)
            assert headers_received.wait(budget(5))

    async def _on_response(response: httpx.Response) -> None:
        if response.headers.get("content-type", "").startswith("text/event-stream"):
            headers_received.set()

    executor, typed = await _agy_executor_after_a_finished_turn(
        monkeypatch, tmp_path, conv_id, on_status_read=_on_status_read
    )
    monkeypatch.setattr(runner_app_module, "_launch_native_terminal", AsyncMock(return_value=True))
    adapter = ExecutorAdapter(executor_factory=lambda: executor)
    adapter._executor = executor  # Retained from the finished turn.
    harness_app = adapter.build()
    harness_app.state.conversation_id = conv_id
    held = _HeldTurnStream(harness_app)
    harness_server = uvicorn.Server(
        uvicorn.Config(held, host="127.0.0.1", port=0, log_level="critical")
    )
    serving = asyncio.create_task(harness_server.serve())
    await poll_until_async(lambda: harness_server.started)
    port = harness_server.servers[0].sockets[0].getsockname()[1]
    spec = _harness_spec("antigravity-native")

    async def _resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        del agent_id, session_id
        return spec

    try:
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port}",
            event_hooks={"response": [_on_response]},
            trust_env=False,
        ) as harness_client:
            app = create_runner_app(
                process_manager=_FakeProcessManager(harness_client),  # type: ignore[arg-type]
                spec_resolver=_resolver,
                server_client=NullServerClient(),  # type: ignore[arg-type]
            )
            async with _runner_client(app) as client:
                created = await client.post(
                    "/v1/sessions", json={"session_id": conv_id, "agent_id": uuid.uuid4().hex}
                )
                assert created.status_code == 201, created.text
                sent = await client.post(
                    f"/v1/sessions/{conv_id}/events",
                    json={
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": "delete the build dir"}],
                    },
                )
                assert sent.status_code == 202, sent.text
                turn = app.state.active_turns[conv_id]
                await asyncio.wait_for(held.accepted.wait(), timeout=budget(5))
                if headers_arrive == "before-stop":
                    held.release_headers.set()
                    await poll_until_async(headers_received.is_set)
                stopping.set()
                stopped = await client.post(
                    f"/v1/sessions/{conv_id}/events", json={"type": control}
                )
                held.release_body.set()
                with contextlib.suppress(asyncio.CancelledError):
                    await asyncio.wait_for(turn, timeout=budget(5))
                await poll_until_async(lambda: not adapter._in_flight)
    finally:
        held.release_headers.set()
        held.release_body.set()
        harness_server.should_exit = True
        await asyncio.wait_for(serving, timeout=budget(10))

    assert stopped.status_code == 204, stopped.text
    assert typed == ["finish the earlier turn"]
    assert conv_id not in app.state.interrupted_sessions


@pytest.mark.parametrize("control", ["interrupt", "stop_session"])
@pytest.mark.asyncio
async def test_antigravity_stop_fails_when_the_harness_accepts_the_input_after_confirming_idle(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, control: str
) -> None:
    """An idle confirmed before the harness held the input cannot vouch for that input."""
    from omnigent.harnesses.antigravity_native import bridge as antigravity_native_bridge
    from omnigent.runner import app as runner_app_module
    from tests.runner.conftest import _BlockingHarnessClient, _sse

    conv_id = uuid.uuid4().hex
    monkeypatch.setattr(antigravity_native_bridge, "_BRIDGE_ROOT", tmp_path / "agy-bridge")
    monkeypatch.setattr(runner_app_module, "_launch_native_terminal", AsyncMock(return_value=True))
    release_headers, streaming, release_turn = (asyncio.Event() for _ in range(3))

    class _LateAcceptingHarness(_BlockingHarnessClient):
        def stream(self, *args: Any, **kwargs: Any) -> Any:
            response = super().stream(*args, **kwargs)

            @contextlib.asynccontextmanager
            async def _held() -> Any:
                await release_headers.wait()
                async with response as handle:
                    # Runs once the runner has the headers and reads on.
                    asyncio.get_running_loop().call_soon(streaming.set)
                    yield handle

            return _held()

        async def post(self, url: str, *, json: dict[str, Any], timeout: Any = None) -> Any:
            if json == {"type": "interrupt"}:
                release_headers.set()
                await streaming.wait()
                return httpx.Response(200)
            return await super().post(url, json=json, timeout=timeout)

    harness = _LateAcceptingHarness(
        [
            _sse({"type": "response.created", "response": {"id": "resp_late"}}),
            _sse({"type": "response.completed", "response": {"id": "resp_late"}}),
        ],
        release_turn,
    )
    spec = _harness_spec("antigravity-native")

    async def _resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        del agent_id, session_id
        return spec

    app = create_runner_app(
        process_manager=_FakeProcessManager(harness),  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    async with _runner_client(app) as client:
        created = await client.post(
            "/v1/sessions", json={"session_id": conv_id, "agent_id": uuid.uuid4().hex}
        )
        assert created.status_code == 201, created.text
        sent = await client.post(
            f"/v1/sessions/{conv_id}/events",
            json={
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "count"}],
            },
        )
        assert sent.status_code == 202, sent.text
        await asyncio.wait_for(harness.post_seen.wait(), timeout=budget(5))
        turn = app.state.active_turns[conv_id]
        stopped = await client.post(f"/v1/sessions/{conv_id}/events", json={"type": control})
        assert stopped.status_code == 503, stopped.text
        assert conv_id not in app.state.interrupted_sessions
        release_turn.set()
        await asyncio.wait_for(turn, timeout=budget(5))


@pytest.mark.parametrize("control", ["interrupt", "stop_session"])
@pytest.mark.asyncio
async def test_antigravity_stop_fences_a_queued_input_that_starts_while_confirming_idle(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, control: str
) -> None:
    """The finished turn unwinds during the Stop, and the input queued behind it starts."""
    from omnigent.harnesses.antigravity_native import bridge as antigravity_native_bridge
    from omnigent.runner import app as runner_app_module
    from tests.runner.conftest import _BlockingHarnessClient, _sse

    conv_id = uuid.uuid4().hex
    monkeypatch.setattr(antigravity_native_bridge, "_BRIDGE_ROOT", tmp_path / "agy-bridge")
    release_turn, next_in_setup, release_setup = (asyncio.Event() for _ in range(3))

    async def _labels(*, server_client: Any, session_id: str) -> dict[str, str]:
        del server_client, session_id
        if release_turn.is_set():
            next_in_setup.set()
            await release_setup.wait()
        return {}

    monkeypatch.setattr(runner_app_module, "_session_labels_for_runner_spawn", _labels)
    monkeypatch.setattr(runner_app_module, "_launch_native_terminal", AsyncMock(return_value=True))

    class _FinishedHarness(_BlockingHarnessClient):
        async def post(self, url: str, *, json: dict[str, Any], timeout: Any = None) -> Any:
            if json == {"type": "interrupt"}:
                release_turn.set()
                await asyncio.wait_for(next_in_setup.wait(), timeout=budget(5))
                return httpx.Response(200)
            return await super().post(url, json=json, timeout=timeout)

    harness = _FinishedHarness(
        [
            _sse({"type": "response.created", "response": {"id": "resp_done"}}),
            _sse({"type": "response.completed", "response": {"id": "resp_done"}}),
        ],
        release_turn,
    )
    spec = _harness_spec("antigravity-native")

    async def _resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        del agent_id, session_id
        return spec

    app = create_runner_app(
        process_manager=_FakeProcessManager(harness),  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    async with _runner_client(app) as client:
        created = await client.post(
            "/v1/sessions", json={"session_id": conv_id, "agent_id": uuid.uuid4().hex}
        )
        assert created.status_code == 201, created.text
        for text in ("count", "delete the build dir"):
            sent = await client.post(
                f"/v1/sessions/{conv_id}/events",
                json={
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": text}],
                },
            )
            assert sent.status_code == 202, sent.text
            await asyncio.wait_for(harness.post_seen.wait(), timeout=budget(5))
        stopped = await client.post(f"/v1/sessions/{conv_id}/events", json={"type": control})
        assert stopped.status_code == 204, stopped.text
        turn = app.state.active_turns[conv_id]
        release_setup.set()
        await asyncio.wait_for(turn, timeout=budget(5))

    assert len(harness.posted_bodies) == 1


@pytest.mark.parametrize("control", ["interrupt", "stop_session"])
@pytest.mark.parametrize("harness_status", [404, 503], ids=["no-executor-yet", "unconfirmed"])
@pytest.mark.asyncio
async def test_events_stop_on_a_fresh_antigravity_session_fences_the_first_message(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, control: str, harness_status: int
) -> None:
    """An unconfirmed Stop still fences a first message that has not reached the harness."""
    from omnigent.harnesses.antigravity_native import bridge as antigravity_native_bridge
    from omnigent.runner import app as runner_app_module
    from tests.runner.conftest import _sse

    conv_id = uuid.uuid4().hex
    monkeypatch.setattr(antigravity_native_bridge, "_BRIDGE_ROOT", tmp_path / "agy-bridge")
    metadata_waiting = asyncio.Event()
    release_metadata = asyncio.Event()
    delay_metadata = False

    async def _labels(*, server_client: Any, session_id: str) -> dict[str, str]:
        del server_client
        assert session_id == conv_id
        if delay_metadata:
            metadata_waiting.set()
            await release_metadata.wait()
        return {}

    monkeypatch.setattr(runner_app_module, "_session_labels_for_runner_spawn", _labels)
    monkeypatch.setattr(runner_app_module, "_launch_native_terminal", AsyncMock(return_value=True))

    class _FreshHarness(_ScriptedHarnessClient):
        # The adapter builds its executor on the first turn, so a Stop before that
        # turn reaches it finds nothing in flight (404) or cannot confirm agy (503).
        async def post(self, url: str, *, json: dict[str, Any], timeout: Any = None) -> Any:
            if json == {"type": "interrupt"}:
                self.interrupts += 1
                return httpx.Response(harness_status)
            return await super().post(url, json=json, timeout=timeout)

        def __init__(self) -> None:
            super().__init__([_sse({"type": "response.completed", "response": {"id": "resp"}})])
            self.interrupts = 0

    harness = _FreshHarness()
    spec = _harness_spec("antigravity-native")

    async def _resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        del agent_id, session_id
        return spec

    app = create_runner_app(
        process_manager=_FakeProcessManager(harness),  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    async with _runner_client(app) as client:
        created = await client.post(
            "/v1/sessions",
            json={"session_id": conv_id, "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb"},
        )
        assert created.status_code == 201, created.text
        delay_metadata = True
        sent = await client.post(
            f"/v1/sessions/{conv_id}/events",
            json={
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "delete the build dir"}],
            },
        )
        assert sent.status_code == 202, sent.text
        await asyncio.wait_for(metadata_waiting.wait(), timeout=5)
        turn = app.state.active_turns[conv_id]
        stopped = await client.post(f"/v1/sessions/{conv_id}/events", json={"type": control})
        # agy is not confirmed idle, so the Stop still reports failure.
        assert stopped.status_code == 503, stopped.text
        assert harness.interrupts == 1
        release_metadata.set()
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.wait_for(turn, timeout=5)

    # The stopped first message was never handed to agy's harness.
    assert turn.done()
    assert harness.posted_bodies == []


@pytest.mark.parametrize("control", ["interrupt", "stop_session"])
@pytest.mark.parametrize(
    ("agy_stops", "status_code"), [(False, 503), (True, 204)], ids=["agy-still-runs", "agy-stops"]
)
@pytest.mark.asyncio
async def test_events_interrupt_on_antigravity_native_checks_agy_after_the_turn_ends(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    agy_stops: bool,
    status_code: int,
    control: str,
) -> None:
    """Only a confirmed native stop may persist an interruption item."""
    from omnigent.harnesses.antigravity_native import bridge as antigravity_native_bridge
    from omnigent.runner.app import _session_histories_ref
    from tests._helpers.polling import poll_until_async
    from tests.runner.conftest import _BlockingHarnessClient, _sse

    conv_id = uuid.uuid4().hex
    monkeypatch.setattr(antigravity_native_bridge, "_BRIDGE_ROOT", tmp_path / "agy-bridge")
    reached, resolve = asyncio.Event(), asyncio.Event()

    class _HarnessConfirmingStop(_BlockingHarnessClient):
        async def post(self, url: str, *, json: dict[str, Any], timeout: Any = None) -> Any:
            if json == {"type": "interrupt"}:
                reached.set()
                await resolve.wait()
                if agy_stops:
                    self._gate.set()
                return httpx.Response(204 if agy_stops else 503)
            return await super().post(url, json=json, timeout=timeout)

    terminal_type = "response.cancelled" if agy_stops else "response.completed"
    harness = _HarnessConfirmingStop(
        [
            _sse({"type": "response.created", "response": {"id": "resp_held"}}),
            _sse({"type": terminal_type, "response": {"id": "resp_held"}}),
        ],
        asyncio.Event(),
    )
    spec = _harness_spec("antigravity-native")

    async def resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        del agent_id, session_id
        return spec

    server = _EventRecordingServerClient()
    app = create_runner_app(
        process_manager=_FakeProcessManager(harness),  # type: ignore[arg-type]
        spec_resolver=resolver,
        server_client=server,  # type: ignore[arg-type]
    )

    def markers() -> list[str]:
        return [
            block.get("text", "")
            for item in server.posted_items
            for block in (item.get("item_data") or {}).get("content", [])
            if isinstance(block, dict) and "[System: interrupted]" in block.get("text", "")
        ]

    async with _runner_client(app) as client:
        created = await client.post(
            "/v1/sessions",
            json={"session_id": conv_id, "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb"},
        )
        assert created.status_code == 201
        sent = await client.post(
            f"/v1/sessions/{conv_id}/events",
            json={
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "count"}],
            },
        )
        assert sent.status_code == 202
        await asyncio.wait_for(harness.post_seen.wait(), timeout=5)
        turn = app.state.active_turns[conv_id]
        stop = asyncio.create_task(
            client.post(f"/v1/sessions/{conv_id}/events", json={"type": control})
        )
        await asyncio.wait_for(reached.wait(), timeout=5)
        assert not markers()
        assert not any(
            "[System: interrupted]" in str(item)
            for item in _session_histories_ref.get(conv_id, [])
        )
        resolve.set()
        response = await asyncio.wait_for(stop, timeout=5)
        assert response.status_code == status_code, response.text
        if agy_stops:
            await poll_until_async(lambda: bool(markers()), timeout_s=5)
        else:
            harness._gate.set()
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.wait_for(turn, timeout=5)
        await asyncio.sleep(0)
        assert bool(markers()) is agy_stops


@pytest.mark.asyncio
@pytest.mark.parametrize("control", ["interrupt", "stop_session"])
async def test_antigravity_stop_after_natural_completion_does_not_mark_interrupted(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, control: str
) -> None:
    """A finished agy turn may still have an open runner stream when Stop arrives."""
    from omnigent.harnesses.antigravity_native import bridge as antigravity_native_bridge
    from omnigent.runner.app import _session_histories_ref
    from tests.runner.conftest import _BlockingHarnessClient, _sse

    conv_id = uuid.uuid4().hex
    monkeypatch.setattr(antigravity_native_bridge, "_BRIDGE_ROOT", tmp_path / "agy-bridge")

    class _FinishedHarness(_BlockingHarnessClient):
        async def post(self, url: str, *, json: dict[str, Any], timeout: Any = None) -> Any:
            if json == {"type": "interrupt"}:
                return httpx.Response(200)
            return await super().post(url, json=json, timeout=timeout)

    harness = _FinishedHarness(
        [
            _sse({"type": "response.created", "response": {"id": "resp_held"}}),
            _sse({"type": "response.completed", "response": {"id": "resp_held"}}),
        ],
        asyncio.Event(),
    )
    spec = _harness_spec("antigravity-native")

    async def resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        del agent_id, session_id
        return spec

    server = _EventRecordingServerClient()
    app = create_runner_app(
        process_manager=_FakeProcessManager(harness),  # type: ignore[arg-type]
        spec_resolver=resolver,
        server_client=server,  # type: ignore[arg-type]
    )
    async with _runner_client(app) as client:
        created = await client.post(
            "/v1/sessions", json={"session_id": conv_id, "agent_id": uuid.uuid4().hex}
        )
        assert created.status_code == 201
        sent = await client.post(
            f"/v1/sessions/{conv_id}/events",
            json={
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "count"}],
            },
        )
        assert sent.status_code == 202
        await asyncio.wait_for(harness.post_seen.wait(), timeout=5)
        turn = app.state.active_turns[conv_id]
        stopped = await client.post(f"/v1/sessions/{conv_id}/events", json={"type": control})
        assert stopped.status_code == 204, stopped.text
        assert not turn.done()
        assert conv_id not in app.state.interrupted_sessions
        harness._gate.set()
        await asyncio.wait_for(turn, timeout=5)
        await asyncio.sleep(0)
        assert not any(
            "[System: interrupted]" in str(item)
            for item in _session_histories_ref.get(conv_id, [])
        )
        assert not any("[System: interrupted]" in str(item) for item in server.posted_items)


@pytest.mark.asyncio
@pytest.mark.parametrize("control", ["interrupt", "stop_session"])
@pytest.mark.parametrize(
    ("scenario", "outcome", "expected_status"),
    [
        ("idle", "idle", 200),
        ("finished", "idle", 200),
        ("terminal-turn", "stopped", 204),
        ("unconfirmed", "still-running", 503),
    ],
)
async def test_antigravity_idle_and_terminal_turn_control_history(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    control: str,
    scenario: str,
    outcome: str,
    expected_status: int,
) -> None:
    """Only an RPC-confirmed cancellation of a running terminal turn leaves a marker.

    Every confirmed stop still settles the session's status to idle.
    """
    from omnigent.harnesses.antigravity_native import bridge as agy_bridge
    from omnigent.runner import app as runner_app
    from omnigent.runner.app import _session_event_queues_ref, _session_histories_ref
    from tests._helpers.native_bridge import isolate_native_bridge_roots
    from tests._helpers.polling import poll_until_async
    from tests.runner.conftest import _sse
    from tests.runner.test_native_interrupt_runner import _install_agy_rpc, _seed_agy_bridge

    isolate_native_bridge_roots(tmp_path, monkeypatch)
    # This test exercises an existing terminal through mocked RPC, not terminal launch.
    monkeypatch.setattr(runner_app, "_launch_native_terminal", AsyncMock(return_value=True))
    conv_id = uuid.uuid4().hex
    _seed_agy_bridge(agy_bridge.bridge_dir_for_bridge_id(conv_id), session_id=conv_id)
    methods = _install_agy_rpc(monkeypatch, outcome=outcome)
    harness = _ScriptedHarnessClient(
        [_sse({"type": "response.completed", "response": {"id": "finished"}})]
    )
    spec = _harness_spec("antigravity-native")

    async def resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        del agent_id, session_id
        return spec

    server = _EventRecordingServerClient()
    app = create_runner_app(
        process_manager=_FakeProcessManager(harness),  # type: ignore[arg-type]
        spec_resolver=resolver,
        server_client=server,  # type: ignore[arg-type]
    )
    async with _runner_client(app) as client:
        created = await client.post(
            "/v1/sessions", json={"session_id": conv_id, "agent_id": uuid.uuid4().hex}
        )
        assert created.status_code == 201
        if scenario == "finished":
            sent = await client.post(
                f"/v1/sessions/{conv_id}/events",
                json={
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "count"}],
                },
            )
            assert sent.status_code == 202
            turn = app.state.active_turns.get(conv_id)
            if turn is not None:
                await asyncio.wait_for(turn, timeout=5)
        queue = _session_event_queues_ref.setdefault(conv_id, asyncio.Queue())
        _drain_session_event_queue(queue)
        response = await client.post(f"/v1/sessions/{conv_id}/events", json={"type": control})
        assert response.status_code == expected_status, response.text
        # A confirmed idle Stop with no runner turn clears a stale ``running`` on the
        # status stream the server persists; an unconfirmed one leaves it running.
        statuses = [
            event.get("status")
            for event in _drain_session_event_queue(queue)
            if event.get("type") == "session.status"
        ]
        assert statuses == ([] if outcome == "still-running" else ["idle"]), statuses
        if outcome == "stopped":
            await poll_until_async(
                lambda: any("[System: interrupted]" in str(item) for item in server.posted_items),
                timeout_s=5,
            )
        assert (methods.count("CancelCascadeInvocation") == 1) is (outcome != "idle")
        assert any(
            "[System: interrupted]" in str(item)
            for item in _session_histories_ref.get(conv_id, [])
        ) is (outcome == "stopped")
        assert any("[System: interrupted]" in str(item) for item in server.posted_items) is (
            outcome == "stopped"
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("control", ["interrupt", "stop_session"])
@pytest.mark.parametrize("native_response", [True, False])
async def test_antigravity_stop_does_not_mark_a_newer_turn(
    monkeypatch: pytest.MonkeyPatch, control: str, native_response: bool
) -> None:
    """A confirmed old stop must not append its marker to a newer turn."""
    from fastapi.responses import Response

    from omnigent.runner.app import _session_histories_ref
    from omnigent.runner.native.interrupt import NativeInterruptRunner

    reached, resolve = asyncio.Event(), asyncio.Event()

    async def stop(_self: Any, _harness: str, _session: str) -> Response | None:
        reached.set()
        await resolve.wait()
        return Response(status_code=204) if native_response else None

    monkeypatch.setattr(
        NativeInterruptRunner, "interrupt" if control == "interrupt" else "stop", stop
    )
    session_id = uuid.uuid4().hex
    server = _EventRecordingServerClient()
    spec = _harness_spec("antigravity-native")

    async def resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        del agent_id, session_id
        return spec

    app = create_runner_app(
        process_manager=_FakeProcessManager(_ScriptedHarnessClient([])),  # type: ignore[arg-type]
        spec_resolver=resolver,
        server_client=server,  # type: ignore[arg-type]
    )
    async with _runner_client(app) as client:
        created = await client.post(
            "/v1/sessions", json={"session_id": session_id, "agent_id": uuid.uuid4().hex}
        )
        assert created.status_code == 201
        request = asyncio.create_task(
            client.post(f"/v1/sessions/{session_id}/events", json={"type": control})
        )
        await asyncio.wait_for(reached.wait(), timeout=5)
        app.state.turn_bind_epoch[session_id] = app.state.turn_bind_epoch.get(session_id, 0) + 1
        resolve.set()
        response = await asyncio.wait_for(request, timeout=5)
        assert response.status_code == (204 if native_response else 503)
        await asyncio.sleep(0)
        assert not any(
            "[System: interrupted]" in str(item)
            for item in _session_histories_ref.get(session_id, [])
        )
        assert not any("[System: interrupted]" in str(item) for item in server.posted_items)


class _StaleTurnCodexAppServerClient(_RecordingCodexAppServerClient):
    """Codex app-server double that faults the recorded-turn interrupt.

    Raises a configured :class:`CodexAppServerResponseError` for the recorded
    turn's ``turn/interrupt`` (non-empty ``turnId``), reproducing the stale-turn
    rejection a real Codex returns once the turn ended. Startup interrupt (empty
    ``turnId``) still succeeds.
    """

    def __init__(
        self,
        transport: str,
        client_name: str,
        *,
        error: Exception,
        on_active_interrupt: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(transport, client_name)
        self._error = error
        self._on_active_interrupt = on_active_interrupt

    async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        """Record the call, then fault the recorded-turn interrupt."""
        self.requests.append((method, params))
        if method == "turn/interrupt" and params.get("turnId"):
            if self._on_active_interrupt is not None:
                self._on_active_interrupt()
            raise self._error
        return {"result": {}}


def _build_codex_native_runner_for_stale_turn(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    conv_id: str,
    *,
    active_turn_id: str,
    thread_id: str,
    socket_path: str,
    fake_client: _RecordingCodexAppServerClient,
    bridge_id: str | None = None,
) -> tuple[Any, _EventRecordingServerClient, Path]:
    """Wire a codex-native runner app with a seeded active turn.

    Seeds bridge state with *active_turn_id*, aborts auto-create so it survives
    session create, and routes the app-server transport to *fake_client*.
    Returns the app, its recording server client, and the bridge directory.
    """
    from omnigent.harnesses.codex_native import app_server as codex_native_app_server
    from omnigent.runner import app as runner_app_module

    monkeypatch.setattr(codex_native_bridge, "_BRIDGE_ROOT", tmp_path / "codex-bridge")

    async def _fail_launch_config(**kwargs: Any) -> None:
        """Abort codex auto-create before it clears bridge state."""
        del kwargs
        raise RuntimeError("launch config disabled in test")

    monkeypatch.setattr(runner_app_module, "_codex_native_launch_config", _fail_launch_config)
    if bridge_id is not None:
        # A fresh Codex CLI session bridges under a non-default id; make the
        # label lookup resolve to it so state and directory stay consistent.
        from omnigent.harnesses.codex_native.bridge import CODEX_NATIVE_BRIDGE_ID_LABEL_KEY

        label_value = bridge_id

        async def _labels(*, server_client: Any, session_id: str) -> dict[str, str]:
            del server_client, session_id
            return {CODEX_NATIVE_BRIDGE_ID_LABEL_KEY: label_value}

        monkeypatch.setattr(runner_app_module, "_session_labels_for_runner_spawn", _labels)
    bridge_dir = codex_native_bridge.bridge_dir_for_bridge_id(bridge_id or conv_id)
    codex_native_bridge.write_bridge_state(
        bridge_dir,
        codex_native_bridge.CodexNativeBridgeState(
            session_id=conv_id,
            socket_path=socket_path,
            thread_id=thread_id,
            codex_home=str(tmp_path / "codex-home"),
            active_turn_id=active_turn_id,
        ),
    )

    def _fake_client_for_transport(
        transport: str,
        *,
        client_name: str = "omnigent",
    ) -> _RecordingCodexAppServerClient:
        assert transport == fake_client.transport
        assert client_name == fake_client.client_name
        return fake_client

    monkeypatch.setattr(
        codex_native_app_server,
        "client_for_transport",
        _fake_client_for_transport,
    )

    codex_native_spec = _harness_spec("codex-native")

    async def _resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        """Return the codex-native spec for any agent_id."""
        del agent_id, session_id
        return codex_native_spec

    server_client = _EventRecordingServerClient()
    pm = _FakeProcessManager(_ScriptedHarnessClient([]))
    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=server_client,  # type: ignore[arg-type]
    )
    return app, server_client, bridge_dir


@pytest.mark.asyncio
@pytest.mark.parametrize("event_type", ["interrupt", "stop_session"])
async def test_events_codex_native_stop_after_completed_turn_is_noop_not_503(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    event_type: str,
) -> None:
    """Stop/Interrupt on an already-ended Codex turn is a 204 no-op, not a 503.

    Codex finished the recorded turn but its completion was delayed or dropped,
    so the session still has it recorded as active and ``turn/interrupt`` is
    rejected with ``-32600 "no active turn to interrupt"``. The handler drops the
    stale turn, publishes a ``session.status: idle`` edge so the spinner clears,
    and returns 204 instead of a 503 that leaves the session stuck running.
    """
    from omnigent.harnesses.codex_native.app_server import CodexAppServerResponseError

    conv_id = f"c0dec0dec0dec0dec0dec0dec0de{event_type[:4]}"
    fake_client = _StaleTurnCodexAppServerClient(
        transport="ws://127.0.0.1:43221",
        client_name="omnigent-codex-native-runner",
        error=CodexAppServerResponseError(
            {"code": -32600, "message": "no active turn to interrupt"}
        ),
    )
    app, server_client, bridge_dir = _build_codex_native_runner_for_stale_turn(
        monkeypatch,
        tmp_path,
        conv_id,
        active_turn_id="turn_codex_ended",
        thread_id="thread_codex_ended",
        socket_path="ws://127.0.0.1:43221",
        fake_client=fake_client,
    )

    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={"session_id": conv_id, "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb"},
        )
        assert create_resp.status_code == 201, create_resp.text

        # The session still believes its just-ended turn is live.
        app.state.session_resource_registry.note_external_session_status(conv_id, "running")
        assert app.state.session_resource_registry.session_turn_is_active(conv_id)

        stop_resp = await client.post(
            f"/v1/sessions/{conv_id}/events",
            json={"type": event_type},
        )

        flagged = conv_id in app.state.interrupted_sessions
        turn_is_active = app.state.session_resource_registry.session_turn_is_active(conv_id)

        from omnigent.runner.app import _session_event_queues_ref

        queue = _session_event_queues_ref.get(conv_id)
        assert queue is not None, "session create must initialize the event queue."
        queued_events: list[dict[str, Any]] = []
        while not queue.empty():
            item = queue.get_nowait()
            if isinstance(item, dict):
                queued_events.append(item)

    # 1) An already-ended turn reconciles to 204, never a 503.
    assert stop_resp.status_code == 204, (
        f"codex-native {event_type} on an already-ended turn must be a 204 "
        f"no-op; got {stop_resp.status_code}: {stop_resp.text}"
    )
    # 2) The runner actually attempted the recorded-turn interrupt (so this is
    # the stale-turn reconcile path, not an idle no-op short-circuit).
    assert fake_client.requests == [
        ("turn/interrupt", {"threadId": "thread_codex_ended", "turnId": "turn_codex_ended"}),
    ], f"must attempt the recorded-turn interrupt; got {fake_client.requests!r}."
    # 3) The stale turn id is dropped so repeated controls and the next turn
    # are not confused by it.
    state = codex_native_bridge.read_bridge_state(bridge_dir)
    assert state is not None and state.active_turn_id is None, (
        f"stale active turn id must be cleared; got {state!r}."
    )
    # 4) The session is reconciled to idle so it does not stay stuck running.
    assert not turn_is_active, "session must be reconciled to idle, not left active."
    # A dropped completion leaves no idle edge, so the handler publishes one
    # (exactly once); without it the spinner sticks for clients after refresh.
    status_idle = [
        e for e in queued_events if e.get("type") == "session.status" and e.get("status") == "idle"
    ]
    assert len(status_idle) == 1, (
        f"stale-turn reconcile must publish exactly one session.status: idle; "
        f"got {len(status_idle)} in {queued_events!r}."
    )
    # 5) No interrupted marker is synthesized and the session is not flagged.
    assert not flagged
    marker_texts = [
        b.get("text")
        for data in server_client.posted_items
        for b in (data.get("item_data") or {}).get("content", [])
        if isinstance(b, dict)
    ]
    assert not any("interrupted" in (t or "").lower() for t in marker_texts), (
        f"stale-turn reconcile must not persist an interrupted marker; got {marker_texts!r}."
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_stage", ["response_error", "connect", "request", "close"])
@pytest.mark.parametrize("event_type", ["interrupt", "stop_session"])
async def test_events_codex_native_interrupt_genuine_app_server_error_still_503(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    failure_stage: str,
    event_type: str,
) -> None:
    """Failed and unanswered Codex controls return 503 without clearing the turn.

    The reconcile is narrow: only Codex's recognized stale-turn rejection is
    swallowed. Any other error (e.g. ``-32603`` thread-store) means the stop did
    not land, so the handler keeps returning 503 and leaves the recorded turn
    intact instead of falsely reporting idle.
    """
    from omnigent.harnesses.codex_native.app_server import CodexAppServerResponseError
    from omnigent.runner.native import interrupt as native_interrupt

    monkeypatch.setattr(native_interrupt, "_CODEX_INTERRUPT_TIMEOUT_S", 0.1, raising=False)
    monkeypatch.setattr(native_interrupt, "_CODEX_INTERRUPT_CLOSE_TIMEOUT_S", 0.02, raising=False)

    conv_id = "c0dec0dec0dec0dec0dec0dec0de9411"
    fake_client = _StaleTurnCodexAppServerClient(
        transport="ws://127.0.0.1:43222",
        client_name="omnigent-codex-native-runner",
        error=CodexAppServerResponseError(
            {"code": -32603, "message": "thread-store internal error"}
        ),
    )
    cancelled: list[str] = []

    async def stall(*_args: object, **_kwargs: object) -> None:
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.append(failure_stage)

    if failure_stage != "response_error":
        monkeypatch.setattr(fake_client, failure_stage, stall)
    app, _server_client, bridge_dir = _build_codex_native_runner_for_stale_turn(
        monkeypatch,
        tmp_path,
        conv_id,
        active_turn_id="turn_codex_live",
        thread_id="thread_codex_live",
        socket_path="ws://127.0.0.1:43222",
        fake_client=fake_client,
    )

    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={"session_id": conv_id, "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb"},
        )
        assert create_resp.status_code == 201, create_resp.text

        async with asyncio.timeout(budget(5)):
            stop_resp = await client.post(
                f"/v1/sessions/{conv_id}/events",
                json={"type": event_type},
            )

    assert stop_resp.status_code == 503, (
        f"a genuine interrupt failure must stay a 503; "
        f"got {stop_resp.status_code}: {stop_resp.text}"
    )
    assert stop_resp.json().get("error") == "codex_native_interrupt_failed"
    assert cancelled == ([] if failure_stage == "response_error" else [failure_stage])
    assert fake_client.closed is (failure_stage != "close")
    # The turn is still recorded: a genuine failure must not drop it.
    state = codex_native_bridge.read_bridge_state(bridge_dir)
    assert state is not None and state.active_turn_id == "turn_codex_live", (
        f"a genuine failure must leave the recorded turn intact; got {state!r}."
    )


@pytest.mark.asyncio
async def test_events_codex_native_stop_preserves_newer_turn_without_false_idle(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A turn that started mid-interrupt is preserved, with no false idle.

    If a newer ``turn/started`` replaced the recorded turn, Codex rejects the
    interrupt with ``-32600 "expected active turn id ... but found ..."``. The
    handler must NOT clear that newer turn or post idle, or it would hide the
    spinner for a turn that is actually still running.
    """
    from omnigent.harnesses.codex_native.app_server import CodexAppServerResponseError

    conv_id = "c0dec0dec0dec0dec0dec0dec0denewr"
    bridge_dir_box: dict[str, Path] = {}

    def _start_newer_turn() -> None:
        """Simulate a newer turn/started landing before the interrupt is rejected."""
        codex_native_bridge.update_active_turn_id(bridge_dir_box["dir"], "turn_codex_newer")

    fake_client = _StaleTurnCodexAppServerClient(
        transport="ws://127.0.0.1:43223",
        client_name="omnigent-codex-native-runner",
        error=CodexAppServerResponseError(
            {
                "code": -32600,
                "message": "expected active turn id turn_codex_old but found turn_codex_newer",
            }
        ),
        on_active_interrupt=_start_newer_turn,
    )
    app, _server_client, bridge_dir = _build_codex_native_runner_for_stale_turn(
        monkeypatch,
        tmp_path,
        conv_id,
        active_turn_id="turn_codex_old",
        thread_id="thread_codex_super",
        socket_path="ws://127.0.0.1:43223",
        fake_client=fake_client,
    )
    bridge_dir_box["dir"] = bridge_dir

    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={"session_id": conv_id, "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb"},
        )
        assert create_resp.status_code == 201, create_resp.text

        app.state.session_resource_registry.note_external_session_status(conv_id, "running")

        stop_resp = await client.post(
            f"/v1/sessions/{conv_id}/events",
            json={"type": "interrupt"},
        )

        turn_is_active = app.state.session_resource_registry.session_turn_is_active(conv_id)

        from omnigent.runner.app import _session_event_queues_ref

        queue = _session_event_queues_ref.get(conv_id)
        assert queue is not None, "session create must initialize the event queue."
        queued_events: list[dict[str, Any]] = []
        while not queue.empty():
            item = queue.get_nowait()
            if isinstance(item, dict):
                queued_events.append(item)

    assert stop_resp.status_code == 204, (
        f"a superseded-turn rejection must be a 204 no-op; "
        f"got {stop_resp.status_code}: {stop_resp.text}"
    )
    # The newer turn id survives; the stale clear only matches the old id.
    state = codex_native_bridge.read_bridge_state(bridge_dir)
    assert state is not None and state.active_turn_id == "turn_codex_newer", (
        f"a newer turn must be preserved, not cleared; got {state!r}."
    )
    # And no false idle: the newer turn is still running, so no idle edge is
    # published and the local activity memo stays active.
    assert turn_is_active, "a newer running turn must not be reconciled to idle."
    assert not [
        e for e in queued_events if e.get("type") == "session.status" and e.get("status") == "idle"
    ], "a preserved newer turn must not publish a false idle edge."


@pytest.mark.asyncio
async def test_events_codex_native_stop_superseded_turn_posts_no_idle_despite_stale_bridge(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A superseded-turn rejection posts no idle even if the bridge is still stale.

    Codex can reject with ``-32600 "expected active turn id ... but found ..."``
    before the forwarder records the newer turn, so bridge state still names the
    old turn here. Because a newer turn is live, the handler must leave the
    recorded id and status untouched rather than clearing the stale id and
    posting a false idle that would hide the running turn.
    """
    from omnigent.harnesses.codex_native.app_server import CodexAppServerResponseError

    conv_id = "c0dec0dec0dec0dec0dec0dec0desups"
    fake_client = _StaleTurnCodexAppServerClient(
        transport="ws://127.0.0.1:43225",
        client_name="omnigent-codex-native-runner",
        error=CodexAppServerResponseError(
            {
                "code": -32600,
                "message": "expected active turn id turn_codex_old but found turn_codex_newer",
            }
        ),
    )
    app, _server_client, bridge_dir = _build_codex_native_runner_for_stale_turn(
        monkeypatch,
        tmp_path,
        conv_id,
        active_turn_id="turn_codex_old",
        thread_id="thread_codex_sup",
        socket_path="ws://127.0.0.1:43225",
        fake_client=fake_client,
    )

    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={"session_id": conv_id, "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb"},
        )
        assert create_resp.status_code == 201, create_resp.text

        app.state.session_resource_registry.note_external_session_status(conv_id, "running")

        stop_resp = await client.post(
            f"/v1/sessions/{conv_id}/events",
            json={"type": "interrupt"},
        )

        turn_is_active = app.state.session_resource_registry.session_turn_is_active(conv_id)

        from omnigent.runner.app import _session_event_queues_ref

        queue = _session_event_queues_ref.get(conv_id)
        assert queue is not None, "session create must initialize the event queue."
        queued_events: list[dict[str, Any]] = []
        while not queue.empty():
            item = queue.get_nowait()
            if isinstance(item, dict):
                queued_events.append(item)

    assert stop_resp.status_code == 204, (
        f"a superseded-turn rejection must be a 204 no-op; "
        f"got {stop_resp.status_code}: {stop_resp.text}"
    )
    # The stale old id is left for the forwarder to supersede; the handler must
    # not clear it and claim idle while a newer turn is live.
    state = codex_native_bridge.read_bridge_state(bridge_dir)
    assert state is not None and state.active_turn_id == "turn_codex_old", (
        f"a superseded turn must not be cleared by the stale-id compare; got {state!r}."
    )
    assert turn_is_active, "a superseded (live newer) turn must not be reconciled to idle."
    assert not [
        e for e in queued_events if e.get("type") == "session.status" and e.get("status") == "idle"
    ], "a superseded turn must not publish a false idle edge."


@pytest.mark.asyncio
@pytest.mark.parametrize("event_type", ["interrupt", "stop_session"])
async def test_events_codex_native_stop_clears_resolved_bridge_not_conv_default(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    event_type: str,
) -> None:
    """Stale-turn reconcile clears the bridge it read state from, not conv id.

    A fresh Codex CLI session bridges under a non-default id. The handler must
    resolve the bridge directory and its state together, so the stale turn is
    cleared in that same directory and the idle it publishes refers to it.
    Resolving the directory separately could fall back to the conversation id
    and clear (and idle) a different bridge than the one it read.
    """
    from omnigent.harnesses.codex_native.app_server import CodexAppServerResponseError

    conv_id = f"c0dec0dec0dec0dec0dec0dec0db{event_type[:4]}"
    bridge_id = f"deadbeefdeadbeefdeadbeefdead{event_type[:4]}"
    fake_client = _StaleTurnCodexAppServerClient(
        transport="ws://127.0.0.1:43226",
        client_name="omnigent-codex-native-runner",
        error=CodexAppServerResponseError(
            {"code": -32600, "message": "no active turn to interrupt"}
        ),
    )
    app, _server_client, bridge_dir = _build_codex_native_runner_for_stale_turn(
        monkeypatch,
        tmp_path,
        conv_id,
        active_turn_id="turn_codex_nondefault",
        thread_id="thread_codex_nondefault",
        socket_path="ws://127.0.0.1:43226",
        fake_client=fake_client,
        bridge_id=bridge_id,
    )
    conv_default_dir = codex_native_bridge.bridge_dir_for_bridge_id(conv_id)
    assert bridge_dir != conv_default_dir, "test must seed a non-default bridge id."

    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={"session_id": conv_id, "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb"},
        )
        assert create_resp.status_code == 201, create_resp.text

        app.state.session_resource_registry.note_external_session_status(conv_id, "running")

        stop_resp = await client.post(
            f"/v1/sessions/{conv_id}/events",
            json={"type": event_type},
        )

        turn_is_active = app.state.session_resource_registry.session_turn_is_active(conv_id)

        from omnigent.runner.app import _session_event_queues_ref

        queue = _session_event_queues_ref.get(conv_id)
        assert queue is not None, "session create must initialize the event queue."
        queued_events: list[dict[str, Any]] = []
        while not queue.empty():
            item = queue.get_nowait()
            if isinstance(item, dict):
                queued_events.append(item)

    assert stop_resp.status_code == 204, (
        f"codex-native {event_type} on an already-ended turn must be a 204 "
        f"no-op; got {stop_resp.status_code}: {stop_resp.text}"
    )
    # The stale turn is cleared in the bridge the state was read from, proving
    # the directory was resolved together with the state and not separately.
    state = codex_native_bridge.read_bridge_state(bridge_dir)
    assert state is not None and state.active_turn_id is None, (
        f"stale turn must be cleared in the resolved bridge dir; got {state!r}."
    )
    # The conversation-id default directory is never written, so a fallback
    # resolution to it would have cleared and idled the wrong bridge.
    assert codex_native_bridge.read_bridge_state(conv_default_dir) is None, (
        "the conversation-id default bridge dir must not be touched."
    )
    assert not turn_is_active, "session must be reconciled to idle, not left active."
    status_idle = [
        e for e in queued_events if e.get("type") == "session.status" and e.get("status") == "idle"
    ]
    assert len(status_idle) == 1, (
        f"stale-turn reconcile must publish exactly one idle; got {status_idle!r}."
    )


@pytest.mark.asyncio
async def test_events_codex_native_repeated_stop_after_completed_turn_stays_204(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Pressing Stop again after the stale-turn reconcile stays a 204 no-op.

    The first Stop drops the stale turn; a second finds no active turn and must
    short-circuit to 204 without reopening the app-server connection, so
    repeated controls on a stuck session never regress to a 503.
    """
    from omnigent.harnesses.codex_native.app_server import CodexAppServerResponseError

    conv_id = "c0dec0dec0dec0dec0dec0dec0derept"
    fake_client = _StaleTurnCodexAppServerClient(
        transport="ws://127.0.0.1:43224",
        client_name="omnigent-codex-native-runner",
        error=CodexAppServerResponseError(
            {"code": -32600, "message": "no active turn to interrupt"}
        ),
    )
    app, _server_client, bridge_dir = _build_codex_native_runner_for_stale_turn(
        monkeypatch,
        tmp_path,
        conv_id,
        active_turn_id="turn_codex_repeat",
        thread_id="thread_codex_repeat",
        socket_path="ws://127.0.0.1:43224",
        fake_client=fake_client,
    )

    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={"session_id": conv_id, "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb"},
        )
        assert create_resp.status_code == 201, create_resp.text

        first = await client.post(f"/v1/sessions/{conv_id}/events", json={"type": "stop_session"})
        second = await client.post(f"/v1/sessions/{conv_id}/events", json={"type": "stop_session"})

    assert first.status_code == 204, first.text
    assert second.status_code == 204, second.text
    # Only the first Stop reached the app-server; the second short-circuited on
    # the now-empty active turn id.
    assert fake_client.requests == [
        ("turn/interrupt", {"threadId": "thread_codex_repeat", "turnId": "turn_codex_repeat"}),
    ], f"the second Stop must not reopen the app-server connection; got {fake_client.requests!r}."
    state = codex_native_bridge.read_bridge_state(bridge_dir)
    assert state is not None and state.active_turn_id is None


@pytest.mark.asyncio
@pytest.mark.parametrize("event_type", ["interrupt", "stop_session"])
async def test_events_interrupt_and_stop_on_pi_native_enqueue_bridge_interrupt(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    event_type: str,
) -> None:
    """
    POST ``/events`` interrupt / stop_session on a pi-native session queues an
    interrupt payload to the Pi extension inbox.

    A pi-native turn runs inside the resident Pi TUI process; the runner's
    harness task only enqueues the user message and returns, so the in-process
    cancel floor has nothing to cancel. Both the ``interrupt`` and
    ``stop_session`` dispatch must route to ``_handle_pi_native_interrupt``,
    which drops an ``interrupt`` payload into the bridge inbox for the extension
    to consume via ``ExtensionContext.abort()``.

    Regression guard: both branches originally enumerated only claude-native
    and codex-native, so pi-native silently fell through to the no-op
    ``_cancel_inprocess_turn`` floor — clicking Stop on a Pi turn did nothing.

    Pins:
    1. 204 returned.
    2. An ``interrupt_*`` payload is written to the session's bridge inbox.
    3. NO ``[System: interrupted]`` marker is persisted (the floor never ran).
    """
    import omnigent.harnesses.pi_native.bridge as pi_native_bridge
    from omnigent.runner.app import _session_histories_ref

    conv_id = uuid.uuid4().hex
    monkeypatch.setattr(pi_native_bridge, "_BRIDGE_ROOT", tmp_path / "pi-bridge")

    pi_native_spec = _harness_spec("pi-native")

    async def _resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        """Return the pi-native spec for any agent_id."""
        del agent_id, session_id
        return pi_native_spec

    server_client = _EventRecordingServerClient()
    pm = _FakeProcessManager(_ScriptedHarnessClient([]))
    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=server_client,  # type: ignore[arg-type]
    )

    async with _runner_client(app) as client:
        # Seeds _session_spec_cache so the dispatch detects "pi-native".
        create_resp = await client.post(
            "/v1/sessions",
            json={"session_id": conv_id, "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb"},
        )
        assert create_resp.status_code == 201, create_resp.text

        resp = await client.post(
            f"/v1/sessions/{conv_id}/events",
            json={"type": event_type},
        )

        captured_history = list(_session_histories_ref.get(conv_id, []))
        flagged = conv_id in app.state.interrupted_sessions

    assert resp.status_code == 204, (
        f"pi-native {event_type} must return 204; got {resp.status_code}: {resp.text}"
    )

    # 1) The request reached the bridge inbox (the extension's abort channel). If
    # empty, the dispatch fell through to the no-op in-process cancel floor
    # instead of _handle_pi_native_interrupt.
    inbox = pi_native_bridge.bridge_dir_for_session_id(conv_id) / "inbox"
    queued = sorted(p.name for p in inbox.glob("*.json")) if inbox.exists() else []
    assert any("interrupt_" in name for name in queued), (
        f"pi-native {event_type} must enqueue an interrupt payload to the bridge "
        f"inbox; inbox contained {queued!r}."
    )

    # 2) No synthesized marker — pi-native never goes through the in-process floor.
    marker_texts = [
        b.get("text")
        for data in server_client.posted_items
        for b in (data.get("item_data") or {}).get("content", [])
        if isinstance(b, dict)
    ]
    assert not any("interrupted" in (t or "").lower() for t in marker_texts), (
        f"pi-native {event_type} must NOT persist an interrupted marker; got {marker_texts!r}."
    )

    # 3) Not flagged, and nothing leaks into the runner's in-memory history.
    assert not flagged, f"pi-native session {conv_id!r} must not be flagged interrupted."
    assert all(
        not (
            h.get("role") == "user"
            and any("interrupted" in (b.get("text") or "").lower() for b in h.get("content", []))
        )
        for h in captured_history
    ), f"no interrupt marker should enter _session_histories; got {captured_history!r}"


@pytest.mark.asyncio
@pytest.mark.parametrize("effort", [None, "medium", "none", "ultra"])
async def test_events_model_change_on_pi_native_enqueues_bridge_model_change(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    effort: str | None,
) -> None:
    """A live model switch carries the explicit session effort in Pi vocabulary."""
    import json as _json

    import omnigent.harnesses.pi_native.bridge as pi_native_bridge

    conv_id = "conv_pi_native_model_change"
    monkeypatch.setattr(pi_native_bridge, "_BRIDGE_ROOT", tmp_path / "pi-bridge")

    pi_native_spec = _harness_spec("pi-native")

    async def _resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        del agent_id, session_id
        return pi_native_spec

    server_client = _EventRecordingServerClient()
    pm = _FakeProcessManager(_ScriptedHarnessClient([]))
    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=server_client,  # type: ignore[arg-type]
    )

    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={"session_id": conv_id, "agent_id": "ag_1"},
        )
        assert create_resp.status_code == 201, create_resp.text

        if effort is not None:
            effort_resp = await client.post(
                f"/v1/sessions/{conv_id}/events",
                json={"type": "effort_change", "effort": effort},
            )
            assert effort_resp.status_code == 204
        resp = await client.post(
            f"/v1/sessions/{conv_id}/events",
            json={"type": "model_change", "model": "databricks-claude-opus-4-1"},
        )

    assert resp.status_code == 204, (
        f"pi-native model_change must return 204; got {resp.status_code}: {resp.text}"
    )

    inbox = pi_native_bridge.bridge_dir_for_session_id(conv_id) / "inbox"
    payloads = [
        _json.loads(p.read_text(encoding="utf-8"))
        for p in (inbox.glob("*.json") if inbox.exists() else [])
    ]
    model_changes = [p for p in payloads if p.get("type") == "model_change"]
    assert len(model_changes) == 1, (
        f"pi-native model_change must enqueue exactly one payload; got {payloads!r}."
    )
    assert model_changes[0]["model"] == "databricks-claude-opus-4-1"
    assert model_changes[0]["id"].startswith("model_change_")

    expected_level = {"none": "off", "ultra": "max"}.get(effort, effort)
    assert model_changes[0].get("thinkingLevel") == expected_level


def test_interrupted_sessions_isolated_per_app_instance() -> None:
    """
    Each ``create_runner_app()`` gets its own ``_interrupted_sessions`` set.

    Regression guard: when ``_interrupted_sessions`` was a module-global,
    interrupt flags leaked between distinct app instances in the same
    process — app1 flagging a conv made app2 append a bogus
    ``[System: interrupted]`` marker on a normal turn for the same conv id.
    Keeping the set closure-local (exposed on ``app.state`` only for test
    inspection) prevents that.
    """
    app1 = create_runner_app(server_client=NullServerClient())  # type: ignore[arg-type]
    app2 = create_runner_app(server_client=NullServerClient())  # type: ignore[arg-type]

    # Distinct objects: a shared module-global would make these identical, so
    # a flag added to one app would be visible from the other.
    assert app1.state.interrupted_sessions is not app2.state.interrupted_sessions, (
        "Each app instance must own its _interrupted_sessions set; if they are "
        "the same object, the set is module-global again and flags leak across apps."
    )

    app1.state.interrupted_sessions.add("8af356d908005a65f872c246158c6293")
    assert "8af356d908005a65f872c246158c6293" not in app2.state.interrupted_sessions, (
        "app2 must not observe app1's interrupt flag. If it does, "
        "_interrupted_sessions is shared process-global state and a stale flag "
        "would fire a bogus [System: interrupted] marker on app2's next turn."
    )


@pytest.mark.parametrize(
    ("reader_before", "reader_statuses", "runner_idle"),
    [
        ([], [], True),
        ([], ["running"], False),
        ([], ["running", "idle"], True),
        # The web turn steers into a turn agy's reader already had open.
        (["running"], [], False),
    ],
    ids=["agy-never-ran", "reader-closes-it", "reader-already-closed", "steered-into-open-turn"],
)
@pytest.mark.asyncio
async def test_antigravity_native_turn_end_publishes_idle_only_when_agy_reader_has_no_turn(
    reader_before: list[str], reader_statuses: list[str], runner_idle: bool
) -> None:
    """
    A web turn agy never ran, such as ``/clear``, still ends with the session idle.

    agy's reader closes a turn it saw start, so the runner leaves that idle to it.
    """
    from omnigent.runner.app import _session_event_queues_ref
    from tests.runner.conftest import _BlockingHarnessClient, _sse

    conv_id = "7d3f1a9c2b4e4f6a8c0e2d4b6f8a1c3e"
    harness = _BlockingHarnessClient(
        [
            _sse({"type": "response.created", "response": {"id": "resp_agy"}}),
            _sse({"type": "response.completed", "response": {"id": "resp_agy"}}),
        ],
        asyncio.Event(),
    )
    spec = _harness_spec("antigravity-native")

    async def _resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        del agent_id, session_id
        return spec

    app = create_runner_app(
        process_manager=_FakeProcessManager(harness),  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    async with _runner_client(app) as client:
        created = await client.post(
            "/v1/sessions",
            json={"session_id": conv_id, "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb"},
        )
        assert created.status_code == 201, created.text
        for status in reader_before:
            relayed = await client.post(
                f"/v1/sessions/{conv_id}/events",
                json={"type": "external_session_status", "data": {"status": status}},
            )
            assert relayed.status_code < 300, relayed.text
        sent = await client.post(
            f"/v1/sessions/{conv_id}/events",
            json={
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "/clear"}],
            },
        )
        assert sent.status_code == 202, sent.text
        await asyncio.wait_for(harness.post_seen.wait(), timeout=5)
        turn = app.state.active_turns[conv_id]
        queue = _session_event_queues_ref.get(conv_id)
        _drain_session_event_queue(queue)
        for status in reader_statuses:
            relayed = await client.post(
                f"/v1/sessions/{conv_id}/events",
                json={"type": "external_session_status", "data": {"status": status}},
            )
            assert relayed.status_code < 300, relayed.text
        harness._gate.set()
        await asyncio.wait_for(turn, timeout=5)
        events = _drain_session_event_queue(queue)

    statuses = [e.get("status") for e in events if e.get("type") == "session.status"]
    assert ("idle" in statuses) is runner_idle, events


@pytest.mark.asyncio
async def test_events_stop_session_on_native_kills_tmux_and_publishes_idle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    POST ``/events`` ``{"type": "stop_session"}`` on a claude-native
    session kills the tmux session and clears the spinner.

    "Stop session" is the web UI affordance for terminating a
    claude-native session without re-attaching to tmux. Unlike
    ``interrupt`` (a single Escape that cancels the current response
    but leaves the session alive), it must:

    1. Call ``kill_session`` with the bridge dir derived from the
       conversation id and the snappy 1.0s timeout — this is what
       actually ends the ``claude`` process.
    2. Enqueue exactly one ``session.status: idle`` event so the web
       UI's "Working…" spinner clears immediately (Claude's ``Stop``
       hook never fires on a hard kill).
    3. NOT append a ``[System: interrupted]`` marker — the session is
       being torn down, not interrupted mid-turn. A stray marker would
       be the interrupt handler leaking into the stop path.
    """
    from omnigent.runner.app import _session_event_queues_ref, _session_histories_ref

    captured_kill: list[Any] = []

    def _fake_kill(bridge_dir: Any, *, timeout_s: float) -> None:
        """Record the call and return without touching tmux."""
        captured_kill.append((bridge_dir, timeout_s))

    monkeypatch.setattr(claude_native_bridge, "kill_session", _fake_kill)

    native_spec = _harness_spec("claude-native")

    app, _ = await _build_app_for_spec(native_spec)

    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={
                "session_id": "1fb90dd3b9d3f24e2356ace505314db1",
                "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb",
            },
        )
        assert create_resp.status_code == 201, create_resp.text

        stop_resp = await client.post(
            "/v1/sessions/1fb90dd3b9d3f24e2356ace505314db1/events",
            json={"type": "stop_session"},
        )

        captured_history = list(_session_histories_ref.get("1fb90dd3b9d3f24e2356ace505314db1", []))
        queue = _session_event_queues_ref.get("1fb90dd3b9d3f24e2356ace505314db1")
        assert queue is not None, (
            "Session creation should have initialized the event queue "
            "for ``1fb90dd3b9d3f24e2356ace505314db1``; without it ``_publish_event`` had "
            "nowhere to land its idle event."
        )
        queued_events: list[dict[str, Any]] = []
        while not queue.empty():
            item = queue.get_nowait()
            if isinstance(item, dict):
                queued_events.append(item)

    # 1) 204 + exactly one kill_session call on the conversation's
    # bridge dir. 0 = the dispatch fell through to the generic
    # forward-to-harness path (which 404s for native — silent
    # regression); 2+ = the handler ran twice.
    assert stop_resp.status_code == 204, (
        f"Native stop_session must return 204 from /events; "
        f"got {stop_resp.status_code}: {stop_resp.text}"
    )
    assert len(captured_kill) == 1, (
        f"Expected one kill_session call, got {len(captured_kill)}. "
        f"If 0, the dispatch in /events did not route to the native "
        f"stop handler — possibly _session_harness_name returned the "
        f"wrong canonical name."
    )
    bridge_dir, timeout_s = captured_kill[0]
    assert bridge_dir == bridge_dir_for_conversation_id("1fb90dd3b9d3f24e2356ace505314db1")
    # 1.0s short timeout: the UI stop must feel snappy. The helper's
    # 30s default would hang the user's click on a missing tmux.json.
    assert timeout_s == 1.0

    # 2) session.status: idle enqueued exactly once so the spinner
    # clears. 0 = _publish_event was skipped; 2+ = double-publish.
    status_idle = [
        e for e in queued_events if e.get("type") == "session.status" and e.get("status") == "idle"
    ]
    assert len(status_idle) == 1, (
        f"Expected exactly one session.status: idle event after a "
        f"native stop, got {len(status_idle)}. Full queue: {queued_events!r}."
    )

    # 3) No [System: interrupted] marker — stop is a teardown, not a
    # mid-turn interrupt. A marker here means the interrupt handler's
    # _append_cancellation_items leaked into the stop path.
    markers = [
        h
        for h in captured_history
        if h.get("type") == "message"
        and h.get("role") == "user"
        and any("interrupted" in (b.get("text") or "").lower() for b in h.get("content", []))
    ]
    assert markers == [], (
        f"stop_session must not append a [System: interrupted] marker; "
        f"got {markers!r}. If non-empty, the stop handler is reusing the "
        f"interrupt cleanup path."
    )


@pytest.mark.asyncio
async def test_stop_session_on_native_subagent_reclaims_work_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Hard-stopping a claude-native SUB-AGENT worker reclaims its work entry.

    When the stopped session is a tracked sub-agent, ``_handle_claude_native_stop``
    must mark the work entry ``cancelled`` and deliver a terminal payload to the
    parent's inbox — so the orchestrator (via ``sys_cancel_task`` → ``stop_session``)
    learns the worker is gone instead of waiting on the wrapper's reconnect loop.
    Pre-fix the kill happened but the entry was never reclaimed (the parent could
    hang thinking the worker was still running).
    """

    parent_id = "c4315225d4a12d320df065ed1ac8baad"
    worker_id = "8dcfd4c64c7a29cddaefa4af686da1da"
    session_inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

    monkeypatch.setattr(claude_native_bridge, "kill_session", lambda *a, **k: None)

    native_spec = _harness_spec("claude-native")

    app, _ = await _build_app_for_spec(native_spec)

    subagent_work._session_inboxes_ref[parent_id] = session_inbox
    subagent_work.register_subagent_work(
        parent_session_id=parent_id,
        child_session_id=worker_id,
        agent="claude_code",
        title="task",
    )

    try:
        async with _runner_client(app) as client:
            create_resp = await client.post(
                "/v1/sessions",
                json={"session_id": worker_id, "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb"},
            )
            assert create_resp.status_code == 201, create_resp.text
            stop_resp = await client.post(
                f"/v1/sessions/{worker_id}/events",
                json={"type": "stop_session"},
            )
            assert stop_resp.status_code == 204, stop_resp.text
    finally:
        subagent_work.unregister_subagent_work(worker_id)
        subagent_work._session_inboxes_ref.pop(parent_id, None)

    # The killed worker's entry was reclaimed: a single cancelled completion
    # landed in the parent's inbox. If 0, the stop path killed the pane but
    # left the parent thinking the worker was still running (the bug).
    assert session_inbox.qsize() == 1, (
        f"Expected one cancelled completion in the parent inbox after stopping "
        f"the worker, got {session_inbox.qsize()}."
    )
    delivered = session_inbox.get_nowait()
    assert delivered["status"] == "cancelled"
    assert delivered["task_id"] == worker_id


@pytest.mark.asyncio
async def test_stop_session_on_native_subagent_without_parent_inbox_returns_204(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Hard-stopping a tracked native sub-agent succeeds after the kill lands.

    ``stop_session`` is user-initiated stop orchestration, not the native
    terminal-status ACK path. Once the pane is killed, the runner must return
    204 so Omnigent can finish host-runner teardown and write the deliberate-stop
    label even if parent delivery cannot be confirmed.
    """

    parent_id = "a87dd01585f0c6f0f82f73d74e4124c0"
    worker_id = "d2af8cd6293253c5937d8c7d35fb3d6b"

    monkeypatch.setattr(claude_native_bridge, "kill_session", lambda *a, **k: None)

    native_spec = _harness_spec("claude-native")

    app, _ = await _build_app_for_spec(native_spec)
    subagent_work.register_subagent_work(
        parent_session_id=parent_id,
        child_session_id=worker_id,
        agent="claude_code",
        title="task",
    )

    try:
        async with _runner_client(app) as client:
            create_resp = await client.post(
                "/v1/sessions",
                json={"session_id": worker_id, "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb"},
            )
            assert create_resp.status_code == 201, create_resp.text
            stop_resp = await client.post(
                f"/v1/sessions/{worker_id}/events",
                json={"type": "stop_session"},
            )
        entry = subagent_work.get_subagent_work(worker_id)
    finally:
        subagent_work.unregister_subagent_work(worker_id)

    assert stop_resp.status_code == 204, stop_resp.text
    assert entry is not None
    # The worker was marked cancelled, but delivery is still unconfirmed. The
    # external_session_status path remains responsible for enforcing delivery
    # ACK failures; explicit stop must not report a failed kill after success.
    assert entry.status == "cancelled"
    assert entry.delivered is False


@pytest.mark.asyncio
async def test_events_stop_session_on_native_returns_503_when_kill_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    POST ``/events`` stop_session returns 503 when ``kill_session``
    can't reach tmux, and publishes no idle.

    Sister to the happy-path test. If the runner can't deliver the
    kill (tmux pane gone, bridge dir not yet advertised) it must
    surface a 503 rather than lie to the web UI with a 204 + idle
    that says "stopped" while the session may still be alive.
    """
    from omnigent.runner.app import _session_event_queues_ref

    def _fake_kill(bridge_dir: Any, *, timeout_s: float) -> None:
        """Simulate the bridge-not-ready path."""
        del bridge_dir, timeout_s
        raise RuntimeError("tmux target is not advertised")

    monkeypatch.setattr(claude_native_bridge, "kill_session", _fake_kill)

    native_spec = _harness_spec("claude-native")

    app, _ = await _build_app_for_spec(native_spec)

    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={
                "session_id": "baabd23def56efdbe0b84b9c924aa6a6",
                "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb",
            },
        )
        assert create_resp.status_code == 201, create_resp.text

        stop_resp = await client.post(
            "/v1/sessions/baabd23def56efdbe0b84b9c924aa6a6/events",
            json={"type": "stop_session"},
        )

        queue = _session_event_queues_ref.get("baabd23def56efdbe0b84b9c924aa6a6")
        assert queue is not None
        queued_events: list[dict[str, Any]] = []
        while not queue.empty():
            item = queue.get_nowait()
            if isinstance(item, dict):
                queued_events.append(item)

    assert stop_resp.status_code == 503, (
        f"Native stop_session with kill failure must return 503; "
        f"got {stop_resp.status_code}: {stop_resp.text}"
    )
    body = stop_resp.json()
    assert body.get("error") == "claude_native_stop_failed", (
        f"503 body must carry the stop-failure error code; got {body!r}"
    )
    # No idle on the failure path — clearing the spinner would tell the
    # UI the session stopped when the kill didn't actually land.
    status_idle = [
        e for e in queued_events if e.get("type") == "session.status" and e.get("status") == "idle"
    ]
    assert status_idle == [], (
        f"No session.status: idle should be enqueued when kill_session "
        f"failed; got {status_idle!r}."
    )


@pytest.mark.asyncio
async def test_events_stop_session_on_non_native_session_is_204_noop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Non-native sessions accept stop_session and 204 without killing tmux.

    In-process harnesses have no external tmux process for the runner to
    kill: stop cancels the in-flight turn via the cancel floor, or — with
    no turn in flight, as here — is a clean 204 no-op. The Omnigent server is
    harness-agnostic and forwards stop_session for any session, so the
    runner must accept it and 204 — never reach ``kill_session``.
    """
    from omnigent.spec.types import ExecutorSpec

    def _fake_kill(bridge_dir: Any, *, timeout_s: float) -> None:
        """Fail the test if a non-native session reaches the killer."""
        del bridge_dir, timeout_s
        raise AssertionError(
            "kill_session must never be called for non-native sessions — "
            "stop_session is a no-op for in-process harnesses."
        )

    monkeypatch.setattr(claude_native_bridge, "kill_session", _fake_kill)

    # Default harness (in-process LLM loop), NOT claude-native.
    default_spec = AgentSpec(
        spec_version=1,
        name="t",
        executor=ExecutorSpec(type="omnigent", config={}),
    )

    app, _ = await _build_app_for_spec(default_spec)

    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={
                "session_id": "aec413c7f4d6fc308bcaa55ad32c3b98",
                "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb",
            },
        )
        assert create_resp.status_code == 201, create_resp.text

        resp = await client.post(
            "/v1/sessions/aec413c7f4d6fc308bcaa55ad32c3b98/events",
            json={"type": "stop_session"},
        )

    # 204 = dispatch saw a non-native harness and short-circuited
    # before any kill. Anything else means the event leaked into a
    # code path it shouldn't reach.
    assert resp.status_code == 204, (
        f"Non-native stop_session must return 204 no-op; got {resp.status_code}: {resp.text}"
    )


@pytest.mark.asyncio
async def test_events_stop_session_closes_terminal_and_publishes_deleted(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    Native stop tears the session's terminal resource down.

    A host-spawned (web-UI-created) claude-native session has no CLI
    wrapper watching the pane, so after ``kill_session`` ends ``claude``
    nothing else removes the terminal resource — the web UI keeps showing
    a live terminal for the stopped session (the user-reported bug). The
    stop handler must therefore close each of the session's terminals and
    publish ``session.resource.deleted`` so connected clients drop them.
    """
    from omnigent.runner.app import _session_event_queues_ref
    from tests.runner.helpers import make_test_terminal_instance

    def _fake_kill(bridge_dir: Any, *, timeout_s: float) -> None:
        """Record nothing; the stub terminal needs no real tmux kill."""
        del bridge_dir, timeout_s

    monkeypatch.setattr(claude_native_bridge, "kill_session", _fake_kill)

    # Seed the runner's terminal registry with the session's live
    # ``claude:main`` terminal, mirroring what the host-spawned
    # auto-create path leaves behind. Private-attr seed matches the
    # existing resource-registry test convention (no real tmux).
    conv_id = "778e0486ee2f733acdf021ca8334d0bd"
    terminal_registry = TerminalRegistry(
        conversation_link_base_url="http://127.0.0.1:8000",
    )
    instance = make_test_terminal_instance("claude", "main", tmp_path)
    terminal_registry._by_conversation.setdefault(conv_id, {})[("claude", "main")] = instance

    native_spec = _harness_spec("claude-native")

    app, _ = await _build_app_for_spec(native_spec, terminal_registry=terminal_registry)

    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={"session_id": conv_id, "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb"},
        )
        assert create_resp.status_code == 201, create_resp.text
        # Precondition: the terminal is live before the stop, so a later
        # absence proves the stop closed it (not that it was never there).
        assert terminal_registry.get(conv_id, "claude", "main") is not None

        stop_resp = await client.post(
            f"/v1/sessions/{conv_id}/events",
            json={"type": "stop_session"},
        )

        queue = _session_event_queues_ref.get(conv_id)
        queued_events: list[dict[str, Any]] = []
        while queue is not None and not queue.empty():
            item = queue.get_nowait()
            if isinstance(item, dict):
                queued_events.append(item)

    assert stop_resp.status_code == 204, stop_resp.text

    # The terminal is gone from the registry → the resource list the web
    # UI reads no longer shows a live terminal. Still present = the stop
    # handler skipped teardown (the bug this guards against).
    assert terminal_registry.get(conv_id, "claude", "main") is None, (
        "stop_session must close the session's terminal; it is still "
        "registered, so the web UI would keep showing a live terminal."
    )

    # Exactly one session.resource.deleted for the claude terminal so
    # connected clients drop it live (the server relay also persists it).
    # 0 = teardown didn't publish (UI never updates); 2+ = double-publish.
    deleted = [e for e in queued_events if e.get("type") == "session.resource.deleted"]
    assert deleted == [
        {
            "type": "session.resource.deleted",
            "resource_id": "terminal_claude_main",
            "resource_type": "terminal",
            "session_id": conv_id,
        }
    ], f"expected one terminal session.resource.deleted event, got {deleted!r}"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "replacement", ["running_turn", "completed_turn", "terminal", "app_server", None]
)
async def test_terminal_exit_release_preserves_a_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, replacement: str | None
) -> None:
    """A queued exit cleanup owns its old runtime, even after a fast retry finishes."""
    from omnigent.runner import app as runner_app
    from omnigent.runner.app import _session_event_queues_ref
    from omnigent.runner.native import orchestration
    from tests._helpers.polling import poll_until_async
    from tests.runner.helpers import make_test_terminal_instance

    monkeypatch.setattr(runner_app, "_TERMINAL_EXIT_RELEASE_GRACE_S", 0.0)
    monkeypatch.setattr(runner_app, "_launch_native_terminal", AsyncMock(return_value=True))
    teardown = AsyncMock()
    monkeypatch.setattr(orchestration, "teardown_codex_native_app_server", teardown)
    session_id = uuid.uuid4().hex
    terminals = TerminalRegistry()
    app, manager = await _build_app_for_spec(
        _harness_spec("claude-native"), terminal_registry=terminals
    )
    async with _runner_client(app) as client:
        created = await client.post(
            "/v1/sessions", json={"session_id": session_id, "agent_id": uuid.uuid4().hex}
        )
        assert created.status_code == 201, created.text
    resources = app.state.session_resource_registry
    resources.note_external_session_status(session_id, "idle")
    app.state.native_pane_status[session_id] = "idle"
    assert app.state.request_session_compaction(session_id)["status"] == "queued"
    publish_exit = resources._terminal_exit_publisher
    assert publish_exit is not None
    publish_exit(
        TerminalExitEvent(
            session_id=session_id,
            terminal_id="terminal_worker_main",
            terminal_name="worker",
            session_key="main",
            lifecycle=TerminalLifecycle.REQUIRED,
            session_was_idle=True,
        )
    )
    release = next(
        task
        for task in asyncio.all_tasks()
        if task.get_name() == f"required-terminal-release:{session_id}"
    )
    try:
        if replacement in {"running_turn", "completed_turn"}:
            app.state.turn_bind_epoch[session_id] = 1
            if replacement == "running_turn":
                app.state.live_response_id[session_id] = "replacement-response"
        elif replacement == "terminal":
            terminals._by_conversation[session_id] = {
                ("worker", "main"): make_test_terminal_instance("worker", "main", tmp_path)
            }
        elif replacement == "app_server":
            monkeypatch.setitem(orchestration._AUTO_CODEX_APP_SERVERS, session_id, object())
        await asyncio.wait_for(release, timeout=budget(1.0))
        keep_harness = replacement in {"running_turn", "completed_turn", "terminal"}
        assert manager.released == ([] if keep_harness else [session_id])
        assert manager.has_session(session_id) == keep_harness
        if replacement is None:
            await poll_until_async(lambda: teardown.await_count == 1, timeout_s=2)
            teardown.assert_awaited_once_with(session_id)
            assert session_id not in app.state.session_compact_pending
            assert not app.state.has_active_work()
        else:
            teardown.assert_not_awaited()
            assert session_id in app.state.session_compact_pending
    finally:
        # A replacement keeps the request pending; withdraw it so the test's
        # settle loop ends with the app.
        app.state.session_compact_pending.discard(session_id)
        _session_event_queues_ref.pop(session_id, None)


@pytest.mark.asyncio
async def test_required_terminal_exit_publishes_deleted_and_failed(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """
    A required terminal disappearing fails the owning session.

    This uses a generic ``worker`` terminal name to pin the lifecycle rule,
    not a Claude-specific branch: if the terminal was registered as required,
    the runner must publish both resource deletion and ``session.status:
    failed`` when its watcher reports that tmux disappeared.

    :param tmp_path: Temporary directory for fake terminal paths.
    :param caplog: Captures the attributed failure log row.
    """
    caplog.set_level(logging.ERROR, logger="omnigent.runner.app")
    from omnigent.runner.app import _session_event_queues_ref
    from tests.runner.helpers import make_test_terminal_instance

    parent_id = uuid.uuid4().hex
    conv_id = uuid.uuid4().hex
    parent_inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    terminal_registry = TerminalRegistry()
    instance = make_test_terminal_instance("worker", "main", tmp_path)
    instance.command = "worker-cli"
    instance.args = ["--profile", "test"]
    instance.launch_cwd = str(tmp_path)
    instance._remember_pane_snapshot("startup failed\ncomplete setup first")
    terminal_registry._by_conversation.setdefault(conv_id, {})[("worker", "main")] = instance
    callbacks: dict[str, Any] = {}

    def _capture_watcher(
        on_idle: object | None = None,
        *,
        on_activity: object | None = None,
        on_exit: object | None = None,
        on_tick: object | None = None,
        idle_threshold_s: float | None = None,
        poll_interval_s: float | None = None,
        replace: bool = False,
    ) -> None:
        del on_idle, on_activity, on_tick, idle_threshold_s, poll_interval_s
        callbacks["on_exit"] = on_exit
        callbacks["replace"] = replace

    instance.start_idle_watcher_thread = _capture_watcher  # type: ignore[method-assign]
    pm = _FakeProcessManager(_ScriptedHarnessClient([]))
    pm._sessions.add(conv_id)
    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        server_client=NullServerClient(),  # type: ignore[arg-type]
        terminal_registry=terminal_registry,
    )
    resource_registry = app.state.session_resource_registry
    subagent_work._session_inboxes_ref[parent_id] = parent_inbox
    subagent_work.register_child_session(
        conv_id,
        parent_session_id=parent_id,
        title="worker:main",
        tool="worker",
        session_name="main",
    )
    subagent_work.register_subagent_work(
        parent_session_id=parent_id,
        child_session_id=conv_id,
        agent="worker",
        title="main",
    )

    async def _collect_exit_events() -> list[dict[str, Any]]:
        while True:
            queue = _session_event_queues_ref.get(conv_id)
            if queue is not None and queue.qsize() >= 2:
                events: list[dict[str, Any]] = []
                while not queue.empty():
                    item = queue.get_nowait()
                    if isinstance(item, dict):
                        events.append(item)
                return events
            await asyncio.sleep(0)

    try:
        await resource_registry.observe_required_terminal(
            conv_id,
            "worker",
            "main",
            instance,
        )
        on_exit = callbacks.get("on_exit")
        assert callable(on_exit)
        # The watcher marks a dead pane not running before reporting exit, so
        # cleanup skips tmux kill-server for the stub's never-started server.
        instance.running = False
        on_exit()
        queued_events = await asyncio.wait_for(_collect_exit_events(), timeout=budget(1.0))
        for _ in range(100):
            if pm.released:
                break
            await asyncio.sleep(0)
        parent_events = _drain_session_event_queue(_session_event_queues_ref.get(parent_id))
    finally:
        _session_event_queues_ref.pop(conv_id, None)
        _session_event_queues_ref.pop(parent_id, None)
        subagent_work.unregister_subagent_work(conv_id)
        subagent_work.unregister_child_session(conv_id)
        subagent_work._session_inboxes_ref.pop(parent_id, None)

    assert terminal_registry.get(conv_id, "worker", "main") is None
    assert {
        "type": "session.resource.deleted",
        "resource_id": "terminal_worker_main",
        "resource_type": "terminal",
        "session_id": conv_id,
    } in queued_events
    failed_events = [
        event
        for event in queued_events
        if event.get("type") == "session.status" and event.get("status") == "failed"
    ]
    assert len(failed_events) == 1, f"expected one failed status, got {queued_events!r}"
    assert failed_events[0]["error"]["code"] == "required_terminal_exited"
    assert "Required terminal exited unexpectedly" in failed_events[0]["error"]["message"]
    [exit_record] = [
        record
        for record in caplog.records
        if getattr(record, "event_name", None) == "required_terminal_exited"
    ]
    # Unrecognized output: the harness CLI died under the runner.
    assert exit_record.attributes["error_category"] == "runner"
    assert exit_record.attributes["error_impact"] == "blocking"
    assert exit_record.attributes["error_code"] == "required_terminal_exited"
    assert parent_events == [
        {
            "type": "session.child_session.updated",
            "conversation_id": parent_id,
            "child_session_id": conv_id,
            "child": {
                "id": conv_id,
                "title": "worker:main",
                "tool": "worker",
                "session_name": "main",
                "busy": False,
                "current_task_status": "failed",
                "last_task_error": failed_events[0]["error"],
            },
        }
    ]
    assert pm.released == [conv_id]
    inbox_item = parent_inbox.get_nowait()
    assert inbox_item["status"] == "failed"
    assert "Required terminal exited unexpectedly" in inbox_item["output"]
    assert "command: worker-cli (2 args; argv omitted" in inbox_item["output"]
    assert f"cwd: {tmp_path}" in inbox_item["output"]
    assert "startup failed\ncomplete setup first" in inbox_item["output"]
    assert "Suggested next checks" not in inbox_item["output"]


@pytest.mark.asyncio
async def test_required_terminal_exit_classifies_root_failure(tmp_path: Path) -> None:
    """A recognized failure carries structured title/cause/remediation.

    When the terminal output matches a known failure (Claude refusing
    ``--dangerously-skip-permissions`` as root), the ``failed`` status event
    carries the friendly ``title`` / ``cause`` / ``remediation`` fields (so the
    web UI can render a clear card) in addition to the composed ``message``.

    :param tmp_path: Temporary directory for fake terminal paths.
    """
    from omnigent.runner.app import _session_event_queues_ref
    from tests.runner.helpers import make_test_terminal_instance

    conv_id = uuid.uuid4().hex
    terminal_registry = TerminalRegistry()
    instance = make_test_terminal_instance("claude", "main", tmp_path)
    instance.command = "claude"
    instance.args = ["--dangerously-skip-permissions"]
    instance.launch_cwd = str(tmp_path)
    instance._remember_pane_snapshot(
        "--dangerously-skip-permissions cannot be run with root privileges for security reasons"
    )
    instance._remember_exit_status("1 1")
    terminal_registry._by_conversation.setdefault(conv_id, {})[("claude", "main")] = instance
    callbacks: dict[str, Any] = {}

    def _capture_watcher(
        on_idle: object | None = None,
        *,
        on_activity: object | None = None,
        on_exit: object | None = None,
        on_tick: object | None = None,
        idle_threshold_s: float | None = None,
        poll_interval_s: float | None = None,
        replace: bool = False,
    ) -> None:
        del on_idle, on_activity, on_tick, idle_threshold_s, poll_interval_s, replace
        callbacks["on_exit"] = on_exit

    instance.start_idle_watcher_thread = _capture_watcher  # type: ignore[method-assign]
    pm = _FakeProcessManager(_ScriptedHarnessClient([]))
    pm._sessions.add(conv_id)
    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        server_client=NullServerClient(),  # type: ignore[arg-type]
        terminal_registry=terminal_registry,
    )
    resource_registry = app.state.session_resource_registry

    async def _collect_failed() -> dict[str, Any]:
        while True:
            queue = _session_event_queues_ref.get(conv_id)
            if queue is not None:
                while not queue.empty():
                    item = queue.get_nowait()
                    if (
                        isinstance(item, dict)
                        and item.get("type") == "session.status"
                        and item.get("status") == "failed"
                    ):
                        return item
            await asyncio.sleep(0)

    try:
        await resource_registry.observe_required_terminal(conv_id, "claude", "main", instance)
        on_exit = callbacks.get("on_exit")
        assert callable(on_exit)
        # The watcher marks a dead pane not running before reporting exit, so
        # cleanup skips tmux kill-server for the stub's never-started server.
        instance.running = False
        on_exit()
        failed = await asyncio.wait_for(_collect_failed(), timeout=budget(1.0))
    finally:
        _session_event_queues_ref.pop(conv_id, None)

    error = failed["error"]
    assert error["code"] == "required_terminal_exited"
    assert error["title"] == "Claude Code can't run as root"
    assert "root" in error["cause"].lower()
    assert "non-root" in error["remediation"].lower()
    # The composed message leads with the diagnosis and still carries the raw
    # diagnostics (exit status included) for the collapsible details view.
    assert error["message"].startswith("Claude Code can't run as root")
    assert "exited with status 1" in error["message"]


@pytest.mark.asyncio
async def test_required_terminal_exit_while_idle_does_not_fail_session(tmp_path: Path) -> None:
    """
    A required terminal that exits while the session is idle is a clean shutdown.

    The native agent terminal is long-lived and goes ``idle`` once its turn
    completes. When the pane then disappears, the work for that turn was already
    delivered, so the runner must NOT publish ``session.status: failed`` — doing
    so was the source of spurious "failed" chats in the UI. The terminal
    resource is still removed and the harness subprocess released; the runner
    going offline is surfaced separately via liveness, not a failure.

    :param tmp_path: Temporary directory for fake terminal paths.
    """
    from omnigent.runner.app import _session_event_queues_ref
    from tests.runner.helpers import make_test_terminal_instance

    parent_id = uuid.uuid4().hex
    conv_id = uuid.uuid4().hex
    parent_inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    terminal_registry = TerminalRegistry()
    instance = make_test_terminal_instance("worker", "main", tmp_path)
    instance.command = "worker-cli"
    instance.launch_cwd = str(tmp_path)
    terminal_registry._by_conversation.setdefault(conv_id, {})[("worker", "main")] = instance
    callbacks: dict[str, Any] = {}

    def _capture_watcher(
        on_idle: object | None = None,
        *,
        on_activity: object | None = None,
        on_exit: object | None = None,
        on_tick: object | None = None,
        idle_threshold_s: float | None = None,
        poll_interval_s: float | None = None,
        replace: bool = False,
    ) -> None:
        del on_idle, on_activity, on_tick, idle_threshold_s, poll_interval_s, replace
        callbacks["on_exit"] = on_exit

    instance.start_idle_watcher_thread = _capture_watcher  # type: ignore[method-assign]
    pm = _FakeProcessManager(_ScriptedHarnessClient([]))
    pm._sessions.add(conv_id)
    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        server_client=NullServerClient(),  # type: ignore[arg-type]
        terminal_registry=terminal_registry,
    )
    resource_registry = app.state.session_resource_registry
    subagent_work._session_inboxes_ref[parent_id] = parent_inbox
    subagent_work.register_child_session(
        conv_id,
        parent_session_id=parent_id,
        title="worker:main",
        tool="worker",
        session_name="main",
    )
    subagent_work.register_subagent_work(
        parent_session_id=parent_id,
        child_session_id=conv_id,
        agent="worker",
        title="main",
    )

    try:
        await resource_registry.observe_required_terminal(
            conv_id,
            "worker",
            "main",
            instance,
        )
        # The session reached idle (turn completed) before the pane vanished.
        resource_registry._last_session_status[conv_id] = "idle"
        on_exit = callbacks.get("on_exit")
        assert callable(on_exit)
        on_exit()
        # Await terminal-exit cleanup deterministically instead of polling;
        # then await any pending harness-release task so ``pm.released`` is set.
        await resource_registry.wait_for_terminal_exit_cleanup()
        release_task_name = f"required-terminal-release:{conv_id}"
        pending_release = [
            task
            for task in asyncio.all_tasks()
            if task.get_name() == release_task_name and not task.done()
        ]
        if pending_release:
            await asyncio.gather(*pending_release)

        deleted_event = {
            "type": "session.resource.deleted",
            "resource_id": "terminal_worker_main",
            "resource_type": "terminal",
            "session_id": conv_id,
        }
        queued_events = _drain_session_event_queue(_session_event_queues_ref.get(conv_id))
        parent_events = _drain_session_event_queue(_session_event_queues_ref.get(parent_id))
    finally:
        _session_event_queues_ref.pop(conv_id, None)
        _session_event_queues_ref.pop(parent_id, None)
        subagent_work.unregister_subagent_work(conv_id)
        subagent_work.unregister_child_session(conv_id)
        subagent_work._session_inboxes_ref.pop(parent_id, None)

    # The terminal resource is still removed...
    assert terminal_registry.get(conv_id, "worker", "main") is None
    assert deleted_event in queued_events
    # ...but no failure is published, and the parent is not woken as failed.
    assert [
        event
        for event in queued_events
        if event.get("type") == "session.status" and event.get("status") == "failed"
    ] == []
    assert parent_events == []
    assert parent_inbox.empty()
    # The harness subprocess is still released — the terminal is gone.
    assert pm.released == [conv_id]


@pytest.mark.asyncio
async def test_auxiliary_codex_tui_exit_preserves_app_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Losing the streamable TUI does not cancel Codex's active control plane."""
    from omnigent.runner import app as runner_app
    from omnigent.runner.app import _session_event_queues_ref
    from omnigent.runner.resource_registry import TerminalExitEvent, TerminalLifecycle

    conv_id = uuid.uuid4().hex
    teardown_calls: list[str] = []

    async def _record_teardown(session_id: str) -> None:
        teardown_calls.append(session_id)

    monkeypatch.setattr(
        runner_app._native_runtime,
        "teardown_codex_native_app_server",
        _record_teardown,
    )
    app = create_runner_app(
        process_manager=_FakeProcessManager(_ScriptedHarnessClient([])),  # type: ignore[arg-type]
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    publish_exit = app.state.session_resource_registry._terminal_exit_publisher
    assert callable(publish_exit)

    try:
        publish_exit(
            TerminalExitEvent(
                session_id=conv_id,
                terminal_id="terminal_codex_main",
                terminal_name="codex",
                session_key="main",
                lifecycle=TerminalLifecycle.AUXILIARY,
            )
        )
        await asyncio.sleep(0)
        events = _drain_session_event_queue(_session_event_queues_ref.get(conv_id))
    finally:
        _session_event_queues_ref.pop(conv_id, None)

    assert teardown_calls == []
    assert {
        "type": "session.resource.deleted",
        "resource_id": "terminal_codex_main",
        "resource_type": "terminal",
        "session_id": conv_id,
    } in events
    assert not [event for event in events if event.get("type") == "session.status"]


@pytest.mark.parametrize("terminal_name", ["qwen", "antigravity"])
@pytest.mark.asyncio
async def test_required_terminal_clean_quit_publishes_idle_not_failed(
    terminal_name: str,
) -> None:
    """A clean ``/quit`` of qwen/antigravity-native is not a crash.

    Both harnesses leave the exit-classification memo stuck on ``running`` at
    quit time — qwen's "powering down" redraw trips the PTY-activity watcher,
    and antigravity-native is deliberately excluded from the PTY ``emit_status``
    role set (the RPC reader owns working-status). So ``session_was_idle`` is
    ``False`` even though the user quit normally. The runner must special-case
    these terminals: publish a final ``idle`` (to clear the web "Working…"
    spinner) and release the harness, but never render the spurious red
    ``required_terminal_exited`` failure card.

    :param terminal_name: The native terminal that the user quit cleanly.
    """
    from omnigent.runner.app import _session_event_queues_ref
    from omnigent.runner.resource_registry import (
        TerminalExitEvent,
        TerminalLifecycle,
    )

    conv_id = uuid.uuid4().hex
    pm = _FakeProcessManager(_ScriptedHarnessClient([]))
    pm._sessions.add(conv_id)
    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    resource_registry = app.state.session_resource_registry
    # Grab the runner's terminal-exit publisher (the branch under test) and
    # drive it directly, mimicking the registry firing on a clean quit.
    publish_exit = resource_registry._terminal_exit_publisher
    assert callable(publish_exit)

    try:
        publish_exit(
            TerminalExitEvent(
                session_id=conv_id,
                terminal_id=f"terminal_{terminal_name}_main",
                terminal_name=terminal_name,
                session_key="main",
                lifecycle=TerminalLifecycle.REQUIRED,
                # The memo never flipped to idle, so the generic guard would
                # otherwise misclassify this normal quit as a crash.
                session_was_idle=False,
            )
        )
        queued_events: list[dict[str, Any]] = []
        for _ in range(1000):
            queued_events.extend(
                _drain_session_event_queue(_session_event_queues_ref.get(conv_id))
            )
            if pm.released:
                break
            await asyncio.sleep(0)
    finally:
        _session_event_queues_ref.pop(conv_id, None)
        subagent_work.unregister_child_session(conv_id)

    # The terminal resource is removed and a final idle clears the spinner...
    assert {
        "type": "session.resource.deleted",
        "resource_id": f"terminal_{terminal_name}_main",
        "resource_type": "terminal",
        "session_id": conv_id,
    } in queued_events
    assert {"type": "session.status", "status": "idle"} in queued_events
    # ...but no spurious failure card renders — the user quit normally.
    assert [
        event
        for event in queued_events
        if event.get("type") == "session.status" and event.get("status") == "failed"
    ] == []
    # The harness subprocess is still released — the terminal is gone.
    assert pm.released == [conv_id]


@pytest.mark.asyncio
async def test_required_terminal_voluntary_exit_publishes_idle_not_failed() -> None:
    """A voluntary /exit (exit 0 + resume banner) is not a crash.

    When the user types /exit or /quit, the CLI prints a "Resume this session
    with:" banner and exits 0. The pane activity from printing the banner can
    trip the PTY watcher back to "running" before the pane dies, making
    session_was_idle False even though the user quit intentionally. The runner
    must detect the banner and treat the exit as a clean stop: publish idle,
    release the harness, and never render a red required_terminal_exited card.
    """
    from omnigent.runner.app import _session_event_queues_ref
    from omnigent.runner.resource_registry import (
        TerminalExitEvent,
        TerminalLifecycle,
    )

    conv_id = uuid.uuid4().hex
    pm = _FakeProcessManager(_ScriptedHarnessClient([]))
    pm._sessions.add(conv_id)
    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    resource_registry = app.state.session_resource_registry
    publish_exit = resource_registry._terminal_exit_publisher
    assert callable(publish_exit)

    try:
        publish_exit(
            TerminalExitEvent(
                session_id=conv_id,
                terminal_id="terminal_claude_main",
                terminal_name="claude",
                session_key="main",
                lifecycle=TerminalLifecycle.REQUIRED,
                exit_status=0,
                # The PTY activity from printing the banner reset the memo to
                # running, so the generic session_was_idle guard would otherwise
                # misclassify this normal quit as a crash.
                session_was_idle=False,
                last_output=(
                    "No changes made.\n\nResume this session with:\nclaude --resume abc123"
                ),
            )
        )
        queued_events: list[dict[str, Any]] = []
        for _ in range(1000):
            queued_events.extend(
                _drain_session_event_queue(_session_event_queues_ref.get(conv_id))
            )
            if pm.released:
                break
            await asyncio.sleep(0)
    finally:
        _session_event_queues_ref.pop(conv_id, None)
        subagent_work.unregister_child_session(conv_id)

    # The terminal resource is removed and a final idle clears the spinner.
    assert {
        "type": "session.resource.deleted",
        "resource_id": "terminal_claude_main",
        "resource_type": "terminal",
        "session_id": conv_id,
    } in queued_events
    assert {"type": "session.status", "status": "idle"} in queued_events
    # No spurious failure card — the user quit normally.
    assert [
        event
        for event in queued_events
        if event.get("type") == "session.status" and event.get("status") == "failed"
    ] == []
    # The harness subprocess is released.
    assert pm.released == [conv_id]


@pytest.mark.asyncio
async def test_required_terminal_exit_during_shutdown_does_not_fail_session(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A required terminal exit while the runner is shutting down is not a crash.

    The host stopping a runner mid-turn (SIGINT/SIGTERM) tears down tmux with
    the process group, so the idle watcher reports the required terminal as
    exited even though nothing crashed. With ``app.state.shutting_down`` set,
    the runner must still remove the terminal resource and release the
    harness, but must not log an ERROR or publish ``session.status: failed``
    — the server already handles a runner going away via the dropped tunnel.
    """
    import logging

    from omnigent.runner.app import _session_event_queues_ref
    from omnigent.runner.resource_registry import (
        TerminalExitEvent,
        TerminalLifecycle,
    )

    conv_id = uuid.uuid4().hex
    pm = _FakeProcessManager(_ScriptedHarnessClient([]))
    pm._sessions.add(conv_id)
    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    resource_registry = app.state.session_resource_registry
    app.state.shutting_down.set()
    publish_exit = resource_registry._terminal_exit_publisher
    assert callable(publish_exit)

    try:
        with caplog.at_level(logging.INFO, logger="omnigent.runner.app"):
            publish_exit(
                TerminalExitEvent(
                    session_id=conv_id,
                    terminal_id="terminal_claude_main",
                    terminal_name="claude",
                    session_key="main",
                    lifecycle=TerminalLifecycle.REQUIRED,
                    exit_status=None,
                    session_was_idle=False,
                )
            )
            queued_events: list[dict[str, Any]] = []
            for _ in range(1000):
                queued_events.extend(
                    _drain_session_event_queue(_session_event_queues_ref.get(conv_id))
                )
                if pm.released:
                    break
                await asyncio.sleep(0)
    finally:
        _session_event_queues_ref.pop(conv_id, None)
        subagent_work.unregister_child_session(conv_id)

    assert {
        "type": "session.resource.deleted",
        "resource_id": "terminal_claude_main",
        "resource_type": "terminal",
        "session_id": conv_id,
    } in queued_events
    # No spurious failure card while the runner is shutting down.
    assert [
        event
        for event in queued_events
        if event.get("type") == "session.status" and event.get("status") == "failed"
    ] == []
    assert [record for record in caplog.records if record.levelno >= logging.ERROR] == []
    assert any(
        "shutting down" in record.getMessage() and record.levelno == logging.INFO
        for record in caplog.records
    )
    # The harness subprocess is still released — the terminal is gone.
    assert pm.released == [conv_id]


@pytest.mark.asyncio
async def test_non_claude_terminal_with_resume_banner_still_fails() -> None:
    """A non-claude terminal exiting with the resume-banner text is still a failure.

    The voluntary-exit banner check is scoped to terminal_name=="claude". Another
    CLI printing similar text with exit 0 must not bypass the failure path.
    """
    from omnigent.runner.app import _session_event_queues_ref
    from omnigent.runner.resource_registry import (
        TerminalExitEvent,
        TerminalLifecycle,
    )

    conv_id = uuid.uuid4().hex
    pm = _FakeProcessManager(_ScriptedHarnessClient([]))
    pm._sessions.add(conv_id)
    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    resource_registry = app.state.session_resource_registry
    publish_exit = resource_registry._terminal_exit_publisher
    assert callable(publish_exit)

    try:
        publish_exit(
            TerminalExitEvent(
                session_id=conv_id,
                terminal_id="terminal_other_main",
                terminal_name="other",
                session_key="main",
                lifecycle=TerminalLifecycle.REQUIRED,
                exit_status=0,
                session_was_idle=False,
                last_output=("Resume this session with:\nother --resume abc123"),
            )
        )
        queued_events: list[dict[str, Any]] = []
        for _ in range(1000):
            queued_events.extend(
                _drain_session_event_queue(_session_event_queues_ref.get(conv_id))
            )
            if pm.released:
                break
            await asyncio.sleep(0)
    finally:
        _session_event_queues_ref.pop(conv_id, None)
        subagent_work.unregister_child_session(conv_id)

    # Non-claude terminal: the banner does not suppress the failure card.
    assert [
        event
        for event in queued_events
        if event.get("type") == "session.status" and event.get("status") == "failed"
    ] != []
    assert [
        event
        for event in queued_events
        if event.get("type") == "session.status" and event.get("status") == "idle"
    ] == []


@pytest.mark.asyncio
async def test_external_idle_status_makes_required_terminal_exit_clean(tmp_path: Path) -> None:
    """
    A structured native ``idle`` status prevents a later pane close from failing.

    Kiro completion is observed from its persisted JSONL session, not only from
    PTY diff-idle. After a web turn marks the required terminal ``running``, the
    forwarded ``external_session_status: idle`` must update the same exit memo
    used by the required-terminal watcher; otherwise a normal user close after
    Kiro answered is misclassified as ``required_terminal_exited``.

    :param tmp_path: Temporary directory for fake terminal paths.
    """
    from omnigent.runner.app import _session_event_queues_ref
    from tests.runner.helpers import make_test_terminal_instance

    conv_id = uuid.uuid4().hex
    terminal_registry = TerminalRegistry()
    instance = make_test_terminal_instance("kiro", "main", tmp_path)
    terminal_registry._by_conversation.setdefault(conv_id, {})[("kiro", "main")] = instance
    callbacks: dict[str, Any] = {}

    def _capture_watcher(
        on_idle: object | None = None,
        *,
        on_activity: object | None = None,
        on_exit: object | None = None,
        on_tick: object | None = None,
        idle_poll_backoff_allowed: object | None = None,
        idle_threshold_s: float | None = None,
        poll_interval_s: float | None = None,
        replace: bool = False,
    ) -> None:
        del on_idle, on_activity, on_tick, idle_poll_backoff_allowed
        del idle_threshold_s, poll_interval_s, replace
        callbacks["on_exit"] = on_exit

    instance.start_idle_watcher_thread = _capture_watcher  # type: ignore[method-assign]
    pm = _FakeProcessManager(_ScriptedHarnessClient([]))
    pm._sessions.add(conv_id)
    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        server_client=NullServerClient(),  # type: ignore[arg-type]
        terminal_registry=terminal_registry,
    )
    resource_registry = app.state.session_resource_registry

    try:
        await resource_registry.observe_required_terminal(
            conv_id,
            "kiro",
            "main",
            instance,
            resource_role=KIRO_NATIVE_TERMINAL_ROLE,
        )
        resource_registry.note_session_turn_started(conv_id)
        async with _runner_client(app) as client:
            status_resp = await client.post(
                f"/v1/sessions/{conv_id}/events",
                json={"type": "external_session_status", "data": {"status": "idle"}},
            )
        assert status_resp.status_code == 204, status_resp.text

        on_exit = callbacks.get("on_exit")
        assert callable(on_exit)
        on_exit()
        # Await terminal-exit cleanup deterministically instead of polling;
        # then await any pending harness-release task so ``pm.released`` is set.
        await resource_registry.wait_for_terminal_exit_cleanup()
        release_task_name = f"required-terminal-release:{conv_id}"
        pending_release = [
            task
            for task in asyncio.all_tasks()
            if task.get_name() == release_task_name and not task.done()
        ]
        if pending_release:
            await asyncio.gather(*pending_release)

        deleted_event = {
            "type": "session.resource.deleted",
            "resource_id": "terminal_kiro_main",
            "resource_type": "terminal",
            "session_id": conv_id,
        }
        queued_events = _drain_session_event_queue(_session_event_queues_ref.get(conv_id))
    finally:
        _session_event_queues_ref.pop(conv_id, None)

    assert terminal_registry.get(conv_id, "kiro", "main") is None
    assert deleted_event in queued_events
    assert [
        event
        for event in queued_events
        if event.get("type") == "session.status" and event.get("status") == "failed"
    ] == []
    assert pm.released == [conv_id]


@pytest.mark.asyncio
async def test_events_effort_change_on_native_session_types_slash_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    POST ``/events`` with ``{"type":"effort_change","effort":"high"}``
    on a claude-native session injects ``/effort high`` into tmux.

    With the unified-effort refactor Omnigent server no longer POSTs to
    ``/claude-native-effort`` — every PATCH effort goes through the
    generic ``/events`` path. The runner's ``/events`` dispatch must
    recognize the native harness and route to
    ``_handle_claude_native_effort_change``, which assembles the
    slash command and types it into the pane.

    A regression in the dispatch (wrong harness name, missing branch)
    would fall through to the generic harness-forward and 404, leaving
    the dropdown click silently ineffective.
    """
    from omnigent.runner.app import _session_event_queues_ref

    captured: list[Any] = []

    def _fake_inject(
        bridge_dir: Any,
        *,
        command: str,
        timeout_s: float,
        auto_confirm: bool = False,
        confirm_hint: str | None = None,
        ready_timeout_s: float | None = None,
    ) -> None:
        """Record the call and return without touching tmux."""
        captured.append((bridge_dir, command, timeout_s, confirm_hint))

    monkeypatch.setattr(claude_native_bridge, "inject_slash_command", _fake_inject)

    native_spec = _harness_spec("claude-native")

    app, _ = await _build_app_for_spec(native_spec)

    async with _runner_client(app) as client:
        # Seed _session_spec_cache so /events can detect "claude-native".
        create_resp = await client.post(
            "/v1/sessions",
            json={
                "session_id": "c7e9584b9bb34910a0068521106c1abc",
                "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb",
            },
        )
        assert create_resp.status_code == 201, create_resp.text
        # Drain creation-time events (the claude-native auto-create path
        # enqueues session.terminal_pending) so the post-effort_change
        # drain below isolates only what the control event emits.
        _drain_session_event_queue(
            _session_event_queues_ref.get("c7e9584b9bb34910a0068521106c1abc")
        )

        resp = await client.post(
            "/v1/sessions/c7e9584b9bb34910a0068521106c1abc/events",
            json={"type": "effort_change", "effort": "high"},
        )

        # Drain the event queue before delete clears it, so we can
        # assert that effort_change does NOT enqueue spurious events
        # (it's a control signal, not a session-state change).
        queue = _session_event_queues_ref.get("c7e9584b9bb34910a0068521106c1abc")
        queued_events: list[dict[str, Any]] = []
        if queue is not None:
            while not queue.empty():
                item = queue.get_nowait()
                if isinstance(item, dict):
                    queued_events.append(item)

    # 1) 204 = the dispatch correctly routed to the native handler and
    # the handler completed cleanly. 404 would mean the dispatch fell
    # through to the generic harness-forward.
    assert resp.status_code == 204, (
        f"Native effort_change must return 204 from /events; got {resp.status_code}: {resp.text}"
    )
    # 2) Exactly one inject call. 0 = native dispatch missed (likely
    # _session_harness_name returned the wrong canonical name); 2+ =
    # the handler ran twice.
    assert len(captured) == 1, (
        f"Expected one inject_slash_command call from native effort_change, got {len(captured)}."
    )
    bridge_dir, command, timeout_s, confirm_hint = captured[0]
    assert bridge_dir == bridge_dir_for_conversation_id("c7e9584b9bb34910a0068521106c1abc")
    # The effort dialog's own title, not "Switch model?". Watching for the wrong
    # one would leave the pane wedged behind an unconfirmed modal; watching for
    # "any dialog" would answer a foreign one (a permission prompt, a picker the
    # person opened) that rendered while the poll was running.
    assert confirm_hint == claude_native_bridge.EFFORT_DIALOG_HINT
    # Body contract: ``/effort high`` is the literal Claude Code's TUI
    # accepts. A regression in shape (``/efforthigh``, ``effort high``,
    # missing leading slash) would either 404 on the slash router or
    # land as plain text in the prompt.
    assert command == "/effort high", f"Expected '/effort high' literal, got {command!r}."
    # 1.0s short timeout: missing tmux.json means the pane isn't
    # attached; persisted effort still applies on next spawn. A 30s
    # default would hang the Omnigent PATCH whenever the pane is detached.
    assert timeout_s == 1.0
    # 3) effort_change is a control signal, not a state change.
    # Any session.status enqueued here would mislead the Omnigent relay.
    assert queued_events == [], (
        f"effort_change must not publish session events; got "
        f"{queued_events!r}. If non-empty, the native handler is "
        f"emitting spurious status events."
    )


async def test_events_interrupt_on_kiro_native_routes_to_escape(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """interrupt on a kiro-native session sends Escape via the kiro bridge.

    Regression for #1137: kiro-native had no entry in the interrupt dispatch
    ladder, so the web Stop button fell through to the in-process cancel floor —
    a no-op for a TUI turn the harness task already returned from — and silently
    did nothing. This pins that the dispatch routes kiro-native to
    ``kiro_native_bridge.inject_interrupt`` with the snappy 1.0s timeout.
    """

    captured: list[Any] = []
    monkeypatch.setattr(
        kiro_native_bridge,
        "inject_interrupt",
        lambda bridge_dir, *, timeout_s: captured.append((bridge_dir, timeout_s)),
    )

    native_spec = _harness_spec("kiro-native")

    app, _ = await _build_app_for_spec(native_spec)

    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={
                "session_id": "cd6b589814147431cc1a92ec2c979998",
                "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb",
            },
        )
        assert create_resp.status_code == 201, create_resp.text
        int_resp = await client.post(
            "/v1/sessions/cd6b589814147431cc1a92ec2c979998/events",
            json={"type": "interrupt"},
        )

    assert int_resp.status_code == 204, int_resp.text
    # 0 = the dispatch fell through to the generic path (the silent no-op bug);
    # 2+ = the handler ran twice.
    assert len(captured) == 1, (
        f"Expected one inject_interrupt call, got {len(captured)}. If 0, the "
        f"kiro-native interrupt dispatch entry is missing."
    )
    bridge_dir, timeout_s = captured[0]
    assert bridge_dir == kiro_native_bridge.bridge_dir_for_session_id(
        "cd6b589814147431cc1a92ec2c979998"
    )
    assert timeout_s == 1.0


async def test_events_stop_session_on_kiro_native_kills_tmux_and_publishes_idle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """stop_session on a kiro-native session kills the tmux pane and clears the spinner.

    Mirrors the goose/claude-native stop path: route to
    ``kiro_native_bridge.kill_session`` and enqueue exactly one
    ``session.status: idle`` (kiro-cli has no Stop hook on a hard kill).
    """
    from omnigent.runner.app import _session_event_queues_ref

    captured: list[Any] = []
    monkeypatch.setattr(
        kiro_native_bridge,
        "kill_session",
        lambda bridge_dir, *, timeout_s: captured.append((bridge_dir, timeout_s)),
    )

    native_spec = _harness_spec("kiro-native")

    app, _ = await _build_app_for_spec(native_spec)

    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={
                "session_id": "cd2a2b575af18bbc3a38fd025e379be0",
                "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb",
            },
        )
        assert create_resp.status_code == 201, create_resp.text
        stop_resp = await client.post(
            "/v1/sessions/cd2a2b575af18bbc3a38fd025e379be0/events",
            json={"type": "stop_session"},
        )
        queue = _session_event_queues_ref.get("cd2a2b575af18bbc3a38fd025e379be0")
        queued_events: list[dict[str, Any]] = []
        while queue is not None and not queue.empty():
            item = queue.get_nowait()
            if isinstance(item, dict):
                queued_events.append(item)

    assert stop_resp.status_code == 204, stop_resp.text
    assert len(captured) == 1, (
        f"Expected one kill_session call, got {len(captured)}. If 0, the "
        f"kiro-native stop dispatch entry is missing."
    )
    bridge_dir, timeout_s = captured[0]
    assert bridge_dir == kiro_native_bridge.bridge_dir_for_session_id(
        "cd2a2b575af18bbc3a38fd025e379be0"
    )
    assert timeout_s == 1.0
    idle_events = [
        e for e in queued_events if e.get("type") == "session.status" and e.get("status") == "idle"
    ]
    assert len(idle_events) == 1, f"stop must publish exactly one idle; got {queued_events!r}"


async def test_events_interrupt_on_kiro_native_503_skips_idle_when_inject_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """interrupt returns 503 and publishes no idle when Escape can't reach tmux.

    Failure-path parity with the sibling harnesses (e.g.
    ``..._interrupt_on_native_session_503_skips_cleanup_when_inject_fails``): if
    the bridge can't deliver Escape (pane gone, bridge dir not advertised), the
    runner must surface a 503 and must NOT publish ``session.status: idle`` — idle
    would clear the web-UI spinner while the kiro turn keeps generating. Guards
    against a reorder that moves the idle publish ahead of the ``try``.
    """
    from omnigent.runner.app import _session_event_queues_ref

    def _fake_inject(bridge_dir: Any, *, timeout_s: float) -> None:
        """Simulate the bridge-not-ready path."""
        del bridge_dir, timeout_s
        raise RuntimeError("tmux target is not advertised")

    monkeypatch.setattr(kiro_native_bridge, "inject_interrupt", _fake_inject)

    native_spec = _harness_spec("kiro-native")

    app, _ = await _build_app_for_spec(native_spec)

    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={
                "session_id": "b756aafcdc68c0ed2cf92b34085be5bb",
                "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb",
            },
        )
        assert create_resp.status_code == 201, create_resp.text
        int_resp = await client.post(
            "/v1/sessions/b756aafcdc68c0ed2cf92b34085be5bb/events",
            json={"type": "interrupt"},
        )
        queue = _session_event_queues_ref.get("b756aafcdc68c0ed2cf92b34085be5bb")
        queued_events: list[dict[str, Any]] = []
        while queue is not None and not queue.empty():
            item = queue.get_nowait()
            if isinstance(item, dict):
                queued_events.append(item)

    assert int_resp.status_code == 503, (
        f"kiro-native interrupt with inject_interrupt failure must return 503; "
        f"got {int_resp.status_code}: {int_resp.text}"
    )
    body = int_resp.json()
    assert body.get("error") == "kiro_native_interrupt_failed", (
        f"503 body must carry the bridge-failure error code; got {body!r}"
    )
    status_idle = [
        e for e in queued_events if e.get("type") == "session.status" and e.get("status") == "idle"
    ]
    assert status_idle == [], (
        f"No session.status: idle should be enqueued when Escape injection "
        f"failed; got {status_idle!r}."
    )


async def test_events_stop_session_on_kiro_native_503_when_kill_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """stop_session returns 503 and publishes no idle when the kill can't reach tmux.

    Failure-path parity with ``..._stop_session_on_native_returns_503_when_kill_fails``:
    a failed kill must surface 503 rather than lie to the web UI with 204 + idle
    while the ``kiro-cli`` process may still be alive.
    """
    from omnigent.runner.app import _session_event_queues_ref

    def _fake_kill(bridge_dir: Any, *, timeout_s: float) -> None:
        """Simulate the bridge-not-ready path."""
        del bridge_dir, timeout_s
        raise RuntimeError("tmux target is not advertised")

    monkeypatch.setattr(kiro_native_bridge, "kill_session", _fake_kill)

    native_spec = _harness_spec("kiro-native")

    app, _ = await _build_app_for_spec(native_spec)

    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={
                "session_id": "695c27b61206353f312efe5f6a7ca0f6",
                "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb",
            },
        )
        assert create_resp.status_code == 201, create_resp.text
        stop_resp = await client.post(
            "/v1/sessions/695c27b61206353f312efe5f6a7ca0f6/events",
            json={"type": "stop_session"},
        )
        queue = _session_event_queues_ref.get("695c27b61206353f312efe5f6a7ca0f6")
        queued_events: list[dict[str, Any]] = []
        while queue is not None and not queue.empty():
            item = queue.get_nowait()
            if isinstance(item, dict):
                queued_events.append(item)

    assert stop_resp.status_code == 503, (
        f"kiro-native stop_session with kill failure must return 503; "
        f"got {stop_resp.status_code}: {stop_resp.text}"
    )
    body = stop_resp.json()
    assert body.get("error") == "kiro_native_stop_failed", (
        f"503 body must carry the stop-failure error code; got {body!r}"
    )
    status_idle = [
        e for e in queued_events if e.get("type") == "session.status" and e.get("status") == "idle"
    ]
    assert status_idle == [], (
        f"No session.status: idle should be enqueued when kill_session failed; "
        f"got {status_idle!r}."
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "command,inherited,attachment",
    [(False, False, False), (False, True, False), (True, False, False), (True, False, True)],
    ids=["follow-up", "inherited-default", "side-command", "side-command-attachment"],
)
async def test_events_codex_side_chat_preserves_indentation(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    command: bool,
    inherited: bool,
    attachment: bool,
) -> None:
    from omnigent.harnesses.codex_native import app_server as codex_native_app_server
    from omnigent.harnesses.codex_native import side_chat

    monkeypatch.setattr(codex_native_app_server, "_effort_catalog_cache", {})
    monkeypatch.setattr(codex_native_app_server, "_effort_catalog_misses", {})

    monkeypatch.setattr(
        "omnigent.runner.native.orchestration._auto_create_codex_terminal",
        AsyncMock(return_value=None),
    )
    conv_id = "acbeddbbce38421b921a7abbe82f7176"
    monkeypatch.setattr(codex_native_bridge, "_BRIDGE_ROOT", tmp_path / "codex-bridge")
    bridge_dir = codex_native_bridge.bridge_dir_for_bridge_id(conv_id)
    codex_native_bridge.write_bridge_state(
        bridge_dir,
        codex_native_bridge.CodexNativeBridgeState(
            session_id=conv_id,
            socket_path="ws://127.0.0.1:43210",
            thread_id="thread_parent",
            codex_home=str(tmp_path / "codex-home"),
        ),
    )
    fake_client = _RecordingCodexAppServerClient(
        transport="ws://127.0.0.1:43210", client_name="omnigent-codex-native-runner"
    )
    fake_client.model_list_responses = [
        {
            "result": {
                "data": [
                    {
                        "id": "gpt-6-sol",
                        "defaultReasoningEffort": "medium",
                        "supportedReasoningEfforts": [{"reasoningEffort": "max"}],
                    }
                ]
            }
        }
    ]
    monkeypatch.setattr(
        codex_native_app_server, "client_for_transport", lambda *_args, **_kwargs: fake_client
    )
    app, _ = await _build_app_for_spec(_harness_spec("codex-native"))
    question = "  - First\n  - Second"
    payload: dict[str, Any] = {
        "type": "message",
        "content": [
            {"type": "input_text", "text": f" \n /side {question}" if command else question}
        ],
    }
    if not command:
        payload["codex_side_thread_id"] = "thread_side"
        payload["model_override"] = "gpt-6-sol"
        if not inherited:
            payload["reasoning_effort"] = "max"
    if attachment:
        payload["content"].append({"type": "input_file", "file_id": "attached-file"})
    async with _runner_client(app) as client:
        created = await client.post(
            "/v1/sessions", json={"session_id": conv_id, "agent_id": "agent_side"}
        )
        assert created.status_code == 201, created.text
        response = await client.post(f"/v1/sessions/{conv_id}/events", json=payload)
        if not command:
            repeated = await client.post(f"/v1/sessions/{conv_id}/events", json=payload)
            assert repeated.status_code == 202, repeated.text
    if attachment:
        assert response.status_code == 400, response.text
        assert "attachments" in response.json()["error"]["message"]
        assert side_chat.peek_side_chat_requests(bridge_dir) == []
        assert fake_client.requests == []
        return
    assert response.status_code == 202, response.text
    if command:
        assert [request.question for request in side_chat.peek_side_chat_requests(bridge_dir)] == [
            question
        ]
        assert fake_client.requests == []
    else:
        assert [call for call in fake_client.requests if call[0] != "model/list"] == [
            (
                "turn/start",
                {
                    "threadId": "thread_side",
                    "input": [{"type": "text", "text": question}],
                    "model": "gpt-6-sol",
                    **({"effort": "max"} if not inherited else {}),
                },
            )
        ] * 2
        assert sum(method == "model/list" for method, _ in fake_client.requests) == (
            0 if inherited else 1
        )
        assert fake_client.closed


@pytest.mark.parametrize(
    "lookup", ["unavailable", "missing-label", "explicit-label", "wrong-label", "no-map"]
)
async def test_events_rotated_codex_side_chat_uses_the_launch_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, lookup: str
) -> None:
    """Queue side questions in the forwarder's directory without starting a turn."""
    import httpx

    from omnigent.harnesses.codex_native import app_server as codex_native_app_server
    from omnigent.harnesses.codex_native import side_chat
    from omnigent.inner.databricks_executor import DatabricksAuthError
    from omnigent.runner.native import orchestration as native_runtime

    conv_id = "acbeddbbce38421b921a7abbe82f7176"
    rotated_id = "rotated-" + conv_id
    wrong_id = "wrong-" + conv_id
    monkeypatch.setattr(codex_native_bridge, "_BRIDGE_ROOT", tmp_path / "codex-bridge")
    default_dir = codex_native_bridge.bridge_dir_for_bridge_id(conv_id)
    rotated_dir = codex_native_bridge.bridge_dir_for_bridge_id(rotated_id)
    wrong_dir = codex_native_bridge.bridge_dir_for_bridge_id(wrong_id)
    mapped_dirs = {conv_id: rotated_dir}
    expected_dir = rotated_dir
    live_labels = {}
    if lookup == "explicit-label":
        live_labels[codex_native_bridge.CODEX_NATIVE_BRIDGE_ID_LABEL_KEY] = rotated_id
        mapped_dirs[conv_id] = default_dir
    elif lookup == "wrong-label":
        live_labels[codex_native_bridge.CODEX_NATIVE_BRIDGE_ID_LABEL_KEY] = wrong_id
        expected_dir = wrong_dir
    elif lookup == "no-map":
        mapped_dirs.clear()
        expected_dir = default_dir
    monkeypatch.setattr(native_runtime, "_AUTO_CODEX_BRIDGE_DIRS", mapped_dirs)
    monkeypatch.setattr(
        native_runtime, "_auto_create_codex_terminal", AsyncMock(return_value=None)
    )
    fake_client = _RecordingCodexAppServerClient(
        transport="ws://127.0.0.1:43210", client_name="omnigent-codex-native-runner"
    )
    monkeypatch.setattr(
        codex_native_app_server, "client_for_transport", lambda *_args, **_kwargs: fake_client
    )
    get = NullServerClient.get
    label_calls = []

    async def labels(self: Any, url: str, **kwargs: Any) -> Any:
        if not url.endswith("/labels"):
            return await get(self, url, **kwargs)
        label_calls.append(url)
        if lookup == "unavailable":
            raise DatabricksAuthError("Credential service could not supply callback credentials")
        return httpx.Response(200, json={"labels": live_labels}, request=httpx.Request("GET", url))

    monkeypatch.setattr(NullServerClient, "get", labels)
    app, pm = await _build_app_for_spec(_harness_spec("codex-native"))
    question = "  - First\n  - Second"
    async with _runner_client(app) as client:
        created = await client.post(
            "/v1/sessions", json={"session_id": conv_id, "agent_id": "agent_side"}
        )
        assert created.status_code == 201, created.text
        lookups_before = len(label_calls)
        spawns_before = list(pm.get_client_calls)
        response = await client.post(
            f"/v1/sessions/{conv_id}/events",
            json={
                "type": "message",
                "content": [{"type": "input_text", "text": "/side " + question}],
            },
        )
    assert response.status_code == 202, response.text
    assert len(label_calls) == lookups_before + 1
    assert pm.get_client_calls == spawns_before
    assert fake_client.requests == []
    assert [request.question for request in side_chat.peek_side_chat_requests(expected_dir)] == [
        question
    ]
    for unused_dir in {default_dir, rotated_dir, wrong_dir} - {expected_dir}:
        assert side_chat.peek_side_chat_requests(unused_dir) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "status", "error", "detail"),
    [
        (
            {
                "code": -32600,
                "message": "direct app-server input is not allowed for multi-agent v2 sub-agents",
            },
            409,
            "codex_side_chat_rejected",
            "direct app-server input is not allowed for multi-agent v2 sub-agents",
        ),
        (
            {"code": -32600, "message": "thread not found: 0199-abc"},
            404,
            "codex_side_chat_not_found",
            "thread not found: 0199-abc",
        ),
        (ConnectionError("websocket closed 1011"), 503, "codex_side_chat_unavailable", None),
        (
            SideChatEffortUnavailable("No model default"),
            409,
            "codex_side_chat_settings_unavailable",
            (
                "Could not resolve the side chat's default effort. "
                "Select an explicit effort and retry."
            ),
        ),
    ],
)
async def test_events_codex_side_chat_message_failure_is_structured(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    failure: Any,
    status: int,
    error: str,
    detail: str | None,
) -> None:
    from omnigent.harnesses.codex_native import app_server as codex_native_app_server

    conv_id = "acbeddbbce38421b921a7abbe82f7176"
    monkeypatch.setattr(codex_native_bridge, "_BRIDGE_ROOT", tmp_path / "codex-bridge")
    bridge_dir = codex_native_bridge.bridge_dir_for_bridge_id(conv_id)
    codex_native_bridge.write_bridge_state(
        bridge_dir,
        codex_native_bridge.CodexNativeBridgeState(
            session_id=conv_id,
            socket_path="ws://127.0.0.1:43210",
            thread_id="thread_parent",
            codex_home=str(tmp_path / "codex-home"),
        ),
    )
    fake_client = _RecordingCodexAppServerClient(
        transport="ws://127.0.0.1:43210", client_name="omnigent-codex-native-runner"
    )

    async def request(method: str, params: dict[str, Any]) -> dict[str, Any]:
        if isinstance(failure, dict):
            raise codex_native_app_server.CodexAppServerResponseError(failure)
        raise failure

    monkeypatch.setattr(fake_client, "request", request)
    monkeypatch.setattr(
        codex_native_app_server, "client_for_transport", lambda *_args, **_kwargs: fake_client
    )
    spec = _harness_spec("codex-native")

    async def resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        return spec

    app = create_runner_app(
        process_manager=_FakeProcessManager(_ScriptedHarnessClient([])),  # type: ignore[arg-type]
        spec_resolver=resolver,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    async with _runner_client(app) as client:
        created = await client.post(
            "/v1/sessions", json={"session_id": conv_id, "agent_id": "agent_side"}
        )
        assert created.status_code == 201, created.text
        response = await client.post(
            f"/v1/sessions/{conv_id}/events",
            json={
                "type": "message",
                "content": [{"type": "input_text", "text": "hi"}],
                "codex_side_thread_id": "thread_side",
            },
        )
    assert response.status_code == status, response.text
    assert response.json()["error"] == error
    if detail is not None:
        assert response.json()["detail"] == detail
    assert fake_client.closed


@pytest.mark.asyncio
async def test_events_stop_session_during_delivery_cancels_the_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Stop while Claude's terminal is still booting ends the turn cancelled, not failed.

    The kill makes the waiting delivery fail with a terminal-exit error; that
    error is the stop's own effect, so the turn must not be published as failed.
    """
    from omnigent.runner.app import _session_event_queues_ref
    from tests.runner.conftest import _BlockingHarnessClient, _sse

    session_id = "5d1c3e9a0b7f4e21a6c8d2f0e4b9a7c1"
    pane_killed = asyncio.Event()
    harness = _BlockingHarnessClient(
        [
            _sse({"type": "response.created", "response": {"id": "resp_stop"}}),
            _sse(
                {
                    "type": "response.failed",
                    "response": {
                        "id": "resp_stop",
                        "error": {
                            "code": "RuntimeError",
                            "message": "The Claude Code terminal is no longer running.",
                        },
                    },
                }
            ),
        ],
        pane_killed,
    )
    monkeypatch.setattr(
        claude_native_bridge,
        "kill_session",
        lambda bridge_dir, *, timeout_s: pane_killed.set(),
    )
    spec = _harness_spec("claude-native")

    async def _resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        del agent_id, session_id
        return spec

    app = create_runner_app(
        process_manager=_FakeProcessManager(harness),  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )

    async with _runner_client(app) as client:
        create = await client.post(
            "/v1/sessions", json={"session_id": session_id, "agent_id": "ag_stop"}
        )
        assert create.status_code == 201, create.text
        queue = _session_event_queues_ref.get(session_id)
        sent = await client.post(
            f"/v1/sessions/{session_id}/events",
            json={
                "type": "message",
                "role": "user",
                "agent_id": "ag_stop",
                "content": [{"type": "input_text", "text": "hello"}],
            },
        )
        assert sent.status_code == 202, sent.text
        await asyncio.wait_for(harness.post_seen.wait(), timeout=5)
        turn = app.state.active_turns[session_id]
        _drain_session_event_queue(queue)

        stop = await client.post(
            f"/v1/sessions/{session_id}/events", json={"type": "stop_session"}
        )
        assert stop.status_code == 204, stop.text
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.wait_for(turn, timeout=5)
        events = _drain_session_event_queue(queue)

    statuses = [e.get("status") for e in events if e.get("type") == "session.status"]
    assert "failed" not in statuses, events
    assert "idle" in statuses
    assert session_id not in app.state.interrupted_sessions
