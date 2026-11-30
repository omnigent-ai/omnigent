"""Tests for opencode-native runner orchestration helpers (launch, fork, TUI args)."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import subprocess
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

import omnigent.runner.native.orchestration as orchestration
from omnigent.harnesses.opencode_native import bridge as opencode_bridge
from omnigent.harnesses.opencode_native.bridge import (
    OpenCodeNativeBridgeState,
    opencode_db_path_for_bridge_dir,
    write_bridge_state,
)
from omnigent.harnesses.opencode_native.client import OpenCodeEvent
from omnigent.harnesses.opencode_native.forwarder import OpenCodeNativeForwarder
from omnigent.runner.native.orchestration import (
    _opencode_model_options_from_catalog,
    _opencode_model_ref,
    _OpenCodeNativeLaunchConfig,
    _prepare_opencode_native_fork,
    _sanitize_opencode_tui_args,
)
from tests.budgets import budget


class _Resp:
    def __init__(self, status_code: int, payload: Any) -> None:
        self.status_code = status_code
        self._payload = payload

    def json(self) -> Any:
        return self._payload


class _SnapshotClient:
    """Async client stub returning one session snapshot."""

    def __init__(self, snapshot: dict[str, Any]) -> None:
        self._snapshot = snapshot

    async def get(
        self, url: str, timeout: float | None = None, params: dict[str, str] | None = None
    ) -> _Resp:
        return _Resp(200, self._snapshot)


async def test_launch_config_reads_fork_source_labels(monkeypatch: Any) -> None:
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://127.0.0.1:8123")
    snapshot = {
        "workspace": "/tmp/repo",
        "labels": {
            "omnigent.fork.source_id": "conv_source",
            "omnigent.fork.source_external_session_id": "ses_src",
            "omnigent.fork.carry_history": "1",
        },
    }
    cfg = await orchestration._opencode_native_launch_config(
        session_id="conv_clone",
        server_client=_SnapshotClient(snapshot),  # type: ignore[arg-type]
    )
    assert cfg.fork_source_id == "conv_source"
    assert cfg.fork_source_external_id == "ses_src"
    assert cfg.fork_carry_history is True


async def test_launch_config_without_fork_labels(monkeypatch: Any) -> None:
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://127.0.0.1:8123")
    cfg = await orchestration._opencode_native_launch_config(
        session_id="conv_plain",
        server_client=_SnapshotClient({"workspace": "/tmp/repo"}),  # type: ignore[arg-type]
    )
    assert cfg.fork_source_id is None
    assert cfg.fork_source_external_id is None
    assert cfg.fork_carry_history is False


def _fork_config(**overrides: Any) -> _OpenCodeNativeLaunchConfig:
    values: dict[str, Any] = {
        "workspace": Path("/repo"),
        "policy_server_url": "http://127.0.0.1:8123",
        "terminal_launch_args": None,
        "model_override": None,
        "external_session_id": None,
        "fork_carry_history": True,
        "fork_source_id": "conv_source",
        "fork_source_external_id": "ses_src",
    }
    values.update(overrides)
    return _OpenCodeNativeLaunchConfig(**values)


@pytest.fixture
def bridge_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(opencode_bridge, "_BRIDGE_ROOT", tmp_path / "opencode-native")
    return tmp_path / "opencode-native"


def _seed_source(workspace: str) -> None:
    import sqlite3

    source_dir = opencode_bridge.prepare_bridge_dir("conv_source")
    with sqlite3.connect(opencode_db_path_for_bridge_dir(source_dir)) as conn:
        conn.execute("CREATE TABLE session_v2 (id TEXT PRIMARY KEY, time_suspended INTEGER)")
        conn.execute("INSERT INTO session_v2 VALUES ('ses_src', NULL)")
    conn.close()
    write_bridge_state(
        source_dir,
        OpenCodeNativeBridgeState(
            session_id="conv_source",
            server_base_url="http://127.0.0.1:1",
            opencode_session_id="ses_src",
            workspace=workspace,
        ),
    )


def test_prepare_native_fork_copies_source_db(bridge_root: Path) -> None:
    _seed_source("/repo")
    clone_dir = opencode_bridge.prepare_bridge_dir("conv_clone")

    source_session = _prepare_opencode_native_fork(
        _fork_config(), bridge_dir=clone_dir, workspace="/repo"
    )

    assert source_session == "ses_src"
    assert opencode_db_path_for_bridge_dir(clone_dir).is_file()


@pytest.mark.parametrize(
    "overrides",
    [
        {"external_session_id": "ses_own"},
        {"fork_carry_history": False},
        {"fork_source_id": None},
        {"fork_source_external_id": None},
        {"fork_source_external_id": "0b8f-claude-uuid"},
    ],
)
def test_prepare_native_fork_skips_without_directive(
    bridge_root: Path, overrides: dict[str, Any]
) -> None:
    _seed_source("/repo")
    clone_dir = opencode_bridge.prepare_bridge_dir("conv_clone")

    assert (
        _prepare_opencode_native_fork(
            _fork_config(**overrides), bridge_dir=clone_dir, workspace="/repo"
        )
        is None
    )
    assert not opencode_db_path_for_bridge_dir(clone_dir).exists()


def test_prepare_native_fork_skips_other_workspace(bridge_root: Path) -> None:
    _seed_source("/elsewhere")
    clone_dir = opencode_bridge.prepare_bridge_dir("conv_clone")

    assert (
        _prepare_opencode_native_fork(_fork_config(), bridge_dir=clone_dir, workspace="/repo")
        is None
    )
    assert not opencode_db_path_for_bridge_dir(clone_dir).exists()


def test_prepare_native_fork_keeps_an_existing_clone_db(bridge_root: Path) -> None:
    """A relaunch before the clone saved its session id must not wipe its turns."""
    import sqlite3

    _seed_source("/repo")
    clone_dir = opencode_bridge.prepare_bridge_dir("conv_clone")
    assert _prepare_opencode_native_fork(_fork_config(), bridge_dir=clone_dir, workspace="/repo")
    clone_db = opencode_db_path_for_bridge_dir(clone_dir)
    with sqlite3.connect(clone_db) as conn:
        conn.execute("INSERT INTO session_v2 VALUES ('ses_clone', NULL)")
    conn.close()

    relaunched = _prepare_opencode_native_fork(
        _fork_config(), bridge_dir=clone_dir, workspace="/repo"
    )

    assert relaunched == "ses_src"
    with sqlite3.connect(clone_db) as conn:
        ids = {row[0] for row in conn.execute("SELECT id FROM session_v2")}
    conn.close()
    assert ids == {"ses_src", "ses_clone"}


def test_prepare_native_fork_skips_unreachable_source(bridge_root: Path) -> None:
    clone_dir = opencode_bridge.prepare_bridge_dir("conv_clone")
    assert (
        _prepare_opencode_native_fork(_fork_config(), bridge_dir=clone_dir, workspace="/repo")
        is None
    )


@pytest.mark.parametrize(
    "args,expected",
    [
        (["--auto"], []),
        (["--standalone", "--continue", "-c"], []),
        (["--server", "http://x", "--session", "ses_1", "-s", "ses_2"], []),
        (["--server=http://x", "--session=ses_1"], []),
        (["--prompt", "hi", "--log-level", "debug"], ["--prompt", "hi", "--log-level", "debug"]),
        (["--auto", "--prompt", "hi"], ["--prompt", "hi"]),
    ],
)
def test_sanitize_opencode_tui_args(args: list[str], expected: list[str]) -> None:
    assert _sanitize_opencode_tui_args(args) == expected


def test_auto_create_opencode_terminal_accepts_fresh() -> None:
    parameter = inspect.signature(orchestration._auto_create_opencode_terminal).parameters["fresh"]
    assert parameter.kind is inspect.Parameter.KEYWORD_ONLY
    assert parameter.default is False


def test_auto_create_opencode_terminal_has_no_v1_session_calls() -> None:
    source = inspect.getsource(orchestration._auto_create_opencode_terminal)
    assert "create_session({" not in source, "v1 dict-payload create_session must be gone"
    assert "_resolve_opencode_session(" in source
    assert "_prepare_opencode_native_fork" in source
    assert "_sanitize_opencode_tui_args(" in source


@pytest.mark.parametrize(
    "model,expected",
    [
        ("anthropic/claude-sonnet-4-5", {"providerID": "anthropic", "id": "claude-sonnet-4-5"}),
        ("omnigent/omnigent/literal", {"providerID": "omnigent", "id": "omnigent/literal"}),
        ("openai/gpt-5#high", {"providerID": "openai", "id": "gpt-5", "variant": "high"}),
        (None, None),
        ("  ", None),
        ("no-provider", None),
        ("/missing-provider", None),
        ("openai/", None),
    ],
)
def test_opencode_model_ref(model: str | None, expected: dict[str, str] | None) -> None:
    assert _opencode_model_ref(model) == expected


def test_model_options_from_v2_catalog() -> None:
    catalog = [
        {
            "id": "glm-5.2",
            "modelID": "glm-5.2",
            "providerID": "opencode-go",
            "name": "GLM 5.2",
            "status": "active",
            "enabled": True,
        },
        {
            "id": "old",
            "modelID": "old",
            "providerID": "openai",
            "name": "Old",
            "status": "deprecated",
            "enabled": True,
        },
        {
            "id": "off",
            "modelID": "off",
            "providerID": "openai",
            "name": "Off",
            "status": "active",
            "enabled": False,
        },
        {
            "id": "glm-5.2",
            "modelID": "glm-5.2",
            "providerID": "opencode-go",
            "name": "dup",
            "status": "active",
            "enabled": True,
        },
        {"providerID": "broken"},
    ]
    assert _opencode_model_options_from_catalog(catalog) == [
        {
            "id": "opencode-go/glm-5.2",
            "model": "glm-5.2",
            "providerID": "opencode-go",
            "displayName": "opencode-go/glm-5.2",
            "name": "GLM 5.2",
            "isDefault": False,
        }
    ]


class _ServeKilledMidTurnClient:
    """OpenCode client whose ``serve`` dies after the turn starts."""

    def __init__(self) -> None:
        self.connections = 0

    async def list_messages(self, session_id: str, *, after_id: str | None = None) -> list[Any]:
        if self.connections > 1:
            raise httpx.ConnectError("All connection attempts failed")
        return []

    async def list_pending_permissions(self, session_id: str) -> list[Any]:
        return []

    async def list_pending_forms(self, session_id: str) -> list[Any]:
        return []

    async def stream_events(self) -> AsyncIterator[OpenCodeEvent]:
        self.connections += 1
        if self.connections > 1:
            raise httpx.ConnectError("All connection attempts failed")
        yield OpenCodeEvent(id=None, type="server.connected", data={}, location=None)
        for event_type, data in (
            ("session.execution.started", {}),
            (
                "session.step.started",
                {
                    "assistantMessageID": "msg_a",
                    "agent": "build",
                    "model": {"id": "m", "providerID": "p"},
                    "started": 1,
                },
            ),
        ):
            yield OpenCodeEvent(
                id=None, type=event_type, data={"sessionID": "ses_1", **data}, location=None
            )
        raise httpx.RemoteProtocolError("peer closed connection")


class _RecordingPosts:
    def __init__(self) -> None:
        self.posts: list[dict[str, Any]] = []

    async def post(self, url: str, *, json: dict[str, Any]) -> httpx.Response:
        self.posts.append(json)
        return httpx.Response(200, request=httpx.Request("POST", url))


async def test_killed_serve_mid_turn_ends_the_running_turn() -> None:
    serve = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    serve.kill()
    serve.wait()
    server = SimpleNamespace(process=serve, close=AsyncMock())
    posts = _RecordingPosts()
    forwarder = OpenCodeNativeForwarder(
        session_id="conv_1",
        opencode_session_id="ses_1",
        opencode_client=_ServeKilledMidTurnClient(),  # type: ignore[arg-type]
        server_client=posts,  # type: ignore[arg-type]
    )

    supervise = orchestration._supervise_opencode_forwarder
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(
            supervise("conv_1", server, forwarder),  # type: ignore[arg-type]
            timeout=budget(10),
        )

    statuses = [
        post["data"]["status"] for post in posts.posts if post["type"] == "external_session_status"
    ]
    assert statuses[:1] == ["running"]
    assert statuses[-1] in {"failed", "idle"}, statuses


async def test_persisted_opencode_session_id_becomes_the_relaunch_target() -> None:
    server_client = SimpleNamespace(patch=AsyncMock(side_effect=httpx.ConnectError("down")))

    await orchestration._persist_opencode_session_id(
        server_client,  # type: ignore[arg-type]
        "conv/1",
        "ses_next",
    )

    server_client.patch.assert_awaited_once_with(
        "/v1/sessions/conv%2F1",
        json={"external_session_id": "ses_next"},
        params={"include_usage": "false"},
        timeout=10.0,
    )
