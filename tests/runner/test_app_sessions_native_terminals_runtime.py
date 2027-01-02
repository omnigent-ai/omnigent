"""Tests for Codex, Claude, Antigravity, and Kimi terminal runtime behavior."""

from __future__ import annotations

import ast
import asyncio
import contextlib
import json
import logging
import os
import shlex
import shutil
import sys
import threading
import uuid
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from omnigent.entities.session_resources import SessionResourceView
from omnigent.harnesses.antigravity_native.bridge import (
    is_placeholder_conversation_id as bridge_mod_is_placeholder,
)
from omnigent.harnesses.claude_native import bridge as claude_native_bridge
from omnigent.harnesses.claude_native.bridge import (
    bridge_dir_for_bridge_id,
    prepare_bridge_dir,
)
from omnigent.harnesses.codex_native import bridge as codex_native_bridge
from omnigent.harnesses.cursor_native import bridge as cursor_native_bridge
from omnigent.harnesses.kiro_native import bridge as kiro_native_bridge
from omnigent.runner import create_runner_app
from omnigent.runner.app import (
    ResolvedSpec,
    _auto_create_antigravity_terminal,
    _auto_create_codex_terminal,
)
from omnigent.runner.resource_registry import (
    ANTIGRAVITY_NATIVE_TERMINAL_ROLE,
    CODEX_NATIVE_TERMINAL_ROLE,
    SessionResourceRegistry,
)
from omnigent.runner.session_init_protocol import (
    SESSION_INIT_PAYLOAD_KEY,
    SESSION_INIT_PROTOCOL_VERSION,
    RunnerSessionInitEnvelope,
    RunnerSessionInitSnapshot,
)
from omnigent.runtime.prompt import WORKSPACE_IMAGE_INSTRUCTION
from omnigent.spec.types import AgentSpec, ExecutorSpec
from omnigent.stores.conversation_store import CODEX_NATIVE_COLLABORATION_MODE_LABEL_KEY
from omnigent.terminals import TerminalRegistry
from tests.budgets import budget
from tests.runner.conftest import (
    _FakeProcessManager,
    _runner_client,
    _ScriptedHarnessClient,
    _sse,
)
from tests.runner.helpers import NullServerClient, make_test_terminal_instance

# Synthetic id of the session whose Codex bridge a rotated session shares.
_ROTATED_BRIDGE_ID = "5f1c0a9e7b2d4c36a8e4d1f0b9a72c15"


@pytest.fixture(autouse=True)
def _isolated_user_config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Keep the developer's own Omnigent config and agy path out of launches."""
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path))
    monkeypatch.delenv("OMNIGENT_ANTIGRAVITY_PATH", raising=False)


@pytest.mark.asyncio
async def test_create_session_threads_cursor_bridge_dir_without_dead_guard_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cursor-native session pre-spawn emits only the bridge dir env.

    This locks the runner boundary, not just the bridge helper: the
    session-creation route must pass a cursor-native bridge dir into the
    harness process manager, while omitting the unread request-session-id
    guard env. Inject/stop/interrupt paths use the bridge dir and tmux target;
    none consume an active-session guard.
    """
    monkeypatch.setattr(cursor_native_bridge, "_BRIDGE_ROOT", tmp_path / "cursor-bridge")
    spec = AgentSpec(
        spec_version=1,
        name="cursor-native-agent",
        executor=ExecutorSpec(
            config={"harness": "cursor-native", "model": "cursor-default"},
        ),
    )
    harness_client = _ScriptedHarnessClient([])
    pm = _FakeProcessManager(harness_client)

    async def _resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        del agent_id, session_id
        return spec

    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )

    async with _runner_client(app) as client:
        resp = await client.post(
            "/v1/sessions",
            json={
                "session_id": "0229f28e408c700b084b2a2e265f9b3c",
                "agent_id": "209bc0df7e730c9f33fcda57504c2623",
            },
        )

    assert resp.status_code == 201
    assert pm.get_client_calls
    conversation_id, harness, env = pm.get_client_calls[-1]
    assert conversation_id == "0229f28e408c700b084b2a2e265f9b3c"
    assert harness == "cursor-native"
    assert env == {
        cursor_native_bridge.BRIDGE_DIR_ENV_VAR: str(
            cursor_native_bridge.bridge_dir_for_session_id("0229f28e408c700b084b2a2e265f9b3c")
        )
    }
    assert "HARNESS_CURSOR_NATIVE_REQUEST_SESSION_ID" not in env


@pytest.mark.asyncio
async def test_create_session_threads_kiro_bridge_dir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Kiro-native session pre-spawn emits the Kiro bridge dir env."""
    monkeypatch.setattr(kiro_native_bridge, "_BRIDGE_ROOT", tmp_path / "kiro-bridge")
    spec = AgentSpec(
        spec_version=1,
        name="kiro-native-agent",
        executor=ExecutorSpec(
            config={"harness": "kiro-native", "model": "auto"},
        ),
    )
    harness_client = _ScriptedHarnessClient([])
    pm = _FakeProcessManager(harness_client)

    async def _resolver(agent_id: str, session_id: str | None = None) -> ResolvedSpec:
        del agent_id, session_id
        return ResolvedSpec(spec=spec, workdir=tmp_path)

    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )

    async with _runner_client(app) as client:
        resp = await client.post(
            "/v1/sessions",
            json={
                "session_id": "823dbd1aab969b5a813fac59bb977a77",
                "agent_id": "2c515637c67d0717ad0bebc2747b71bc",
            },
        )

    assert resp.status_code == 201
    assert pm.get_client_calls
    conversation_id, harness, env = pm.get_client_calls[-1]
    assert conversation_id == "823dbd1aab969b5a813fac59bb977a77"
    assert harness == "kiro-native"
    assert env == {
        kiro_native_bridge.KIRO_NATIVE_BRIDGE_DIR_ENV_VAR: str(
            kiro_native_bridge.bridge_dir_for_session_id("823dbd1aab969b5a813fac59bb977a77")
        )
    }


@pytest.mark.asyncio
async def test_create_session_threads_workspace_to_pi_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pi pre-spawn receives the session workspace, not the bundle dir."""
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path / "config-home"))
    # Isolate $HOME too: ambient provider detection reads ~/.databrickscfg,
    # which on a multi-profile Databricks dev box otherwise 400s the create
    # with "match <host>; use --profile" (issue #4279).
    monkeypatch.setenv("HOME", str(tmp_path / "config-home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "config-home"))
    session_id = "18f39ab73f49285e4dab0c80ff7b8455"
    runner_workspace = tmp_path / "runner-workspace"
    runner_workspace.mkdir()
    bundle_dir = tmp_path / "runner-specs" / "86c64e0f9cab937bd04c79b9957dd55a-v1"
    bundle_dir.mkdir(parents=True)
    worktree = tmp_path / "repo-worktrees" / "feature-x"
    worktree.mkdir(parents=True)
    spec = AgentSpec(
        spec_version=1,
        name="pi-worktree-agent",
        skills_filter="none",
        executor=ExecutorSpec(config={"harness": "pi"}),
    )
    harness_client = _ScriptedHarnessClient([])
    pm = _FakeProcessManager(harness_client)

    async def _resolver(agent_id: str, session_id: str | None = None) -> ResolvedSpec:
        del agent_id, session_id
        return ResolvedSpec(spec=spec, workdir=bundle_dir)

    class _SessionWorkspaceClient(NullServerClient):
        async def get(self, url: str, **kwargs: Any) -> httpx.Response:
            del kwargs
            if url == f"/v1/sessions/{session_id}":
                return httpx.Response(
                    200,
                    json={
                        "id": session_id,
                        "agent_id": "86c64e0f9cab937bd04c79b9957dd55a",
                        "created_at": 1.0,
                        "workspace": str(worktree),
                    },
                    request=httpx.Request("GET", url),
                )
            return await super().get(url)

    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=_SessionWorkspaceClient(),  # type: ignore[arg-type]
        runner_workspace=runner_workspace,
    )

    async with _runner_client(app) as client:
        resp = await client.post(
            "/v1/sessions",
            json={"session_id": session_id, "agent_id": "86c64e0f9cab937bd04c79b9957dd55a"},
        )

    assert resp.status_code == 201
    assert pm.get_client_calls
    conversation_id, harness, env = pm.get_client_calls[-1]
    assert conversation_id == session_id
    assert harness == "pi"
    assert env is not None
    assert env["HARNESS_PI_CWD"] == str(worktree.resolve())
    assert env["HARNESS_PI_BUNDLE_DIR"] == str(bundle_dir)


@pytest.mark.parametrize("workspace_value", [None, "   "])
@pytest.mark.asyncio
async def test_create_session_threads_runner_workspace_to_pi_cwd_when_session_workspace_missing(
    workspace_value: str | None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pi pre-spawn falls back to runner workspace when session workspace is empty."""
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path / "config-home"))
    # Isolate $HOME too: ambient provider detection reads ~/.databrickscfg,
    # which on a multi-profile Databricks dev box otherwise 400s the create
    # with "match <host>; use --profile" (issue #4279).
    monkeypatch.setenv("HOME", str(tmp_path / "config-home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "config-home"))
    session_id = "3f1d20a97a7d0ba93e02cf17aeb92367"
    runner_workspace = tmp_path / "runner-workspace"
    runner_workspace.mkdir()
    bundle_dir = tmp_path / "runner-specs" / "86c64e0f9cab937bd04c79b9957dd55a-v1"
    bundle_dir.mkdir(parents=True)
    spec = AgentSpec(
        spec_version=1,
        name="pi-runner-workspace-agent",
        skills_filter="none",
        executor=ExecutorSpec(config={"harness": "pi"}),
    )
    harness_client = _ScriptedHarnessClient([])
    pm = _FakeProcessManager(harness_client)

    async def _resolver(agent_id: str, session_id: str | None = None) -> ResolvedSpec:
        del agent_id, session_id
        return ResolvedSpec(spec=spec, workdir=bundle_dir)

    class _SessionWorkspaceClient(NullServerClient):
        async def get(self, url: str, **kwargs: Any) -> httpx.Response:
            del kwargs
            if url == f"/v1/sessions/{session_id}":
                return httpx.Response(
                    200,
                    json={
                        "id": session_id,
                        "agent_id": "86c64e0f9cab937bd04c79b9957dd55a",
                        "created_at": 1.0,
                        "workspace": workspace_value,
                    },
                    request=httpx.Request("GET", url),
                )
            return await super().get(url)

    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=_SessionWorkspaceClient(),  # type: ignore[arg-type]
        runner_workspace=runner_workspace,
    )

    async with _runner_client(app) as client:
        resp = await client.post(
            "/v1/sessions",
            json={"session_id": session_id, "agent_id": "86c64e0f9cab937bd04c79b9957dd55a"},
        )

    assert resp.status_code == 201
    assert pm.get_client_calls
    conversation_id, harness, env = pm.get_client_calls[-1]
    assert conversation_id == session_id
    assert harness == "pi"
    assert env is not None
    assert env["HARNESS_PI_CWD"] == str(runner_workspace.resolve())
    assert env["HARNESS_PI_BUNDLE_DIR"] == str(bundle_dir)


@pytest.mark.parametrize(
    ("session_json", "expected"),
    [
        # Host-spawned (web UI): bound to a host -> auto-create.
        (
            {
                "id": "8af356d908005a65f872c246158c6293",
                "host_id": "abb32306b80732bdfa6153b2f5f6eb92",
            },
            True,
        ),
        # Top-level CLI session: no host_id and no parent, but the runner
        # still owns the Codex app-server and terminal.
        ({"id": "8af356d908005a65f872c246158c6293", "host_id": None}, True),
        ({"id": "8af356d908005a65f872c246158c6293"}, True),
    ],
)
@pytest.mark.asyncio
async def test_codex_top_level_session_needs_runner_terminal_for_all_session_shapes(
    session_json: dict[str, object], expected: bool
) -> None:
    """
    Codex-native terminal auto-create is runner-owned for every session.

    A top-level CLI session has no ``host_id`` and no parent, but the
    runner must still create the app-server and TUI terminal. If the old
    host-id gate returns ``False`` here, ``omnigent codex`` falls back to
    a CLI-owned app-server.
    """
    from omnigent.runner.app import _codex_session_needs_runner_terminal

    class _Client:
        async def get(
            self,
            url: str,
            *,
            timeout: float,
            params: dict[str, str] | None = None,
        ) -> httpx.Response:
            del timeout, params
            return httpx.Response(200, json=session_json, request=httpx.Request("GET", url))

    assert (
        await _codex_session_needs_runner_terminal(_Client(), "8af356d908005a65f872c246158c6293")
        is expected
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("labels", "expected"),
    [
        pytest.param({}, None, id="unlabelled"),
        pytest.param({codex_native_bridge.CODEX_NATIVE_BRIDGE_ID_LABEL_KEY: ""}, None, id="empty"),
        pytest.param(
            {codex_native_bridge.CODEX_NATIVE_BRIDGE_ID_LABEL_KEY: _ROTATED_BRIDGE_ID},
            _ROTATED_BRIDGE_ID,
            id="rotated",
        ),
    ],
)
async def test_codex_native_launch_config_reads_the_bridge_id_label(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    labels: dict[str, str],
    expected: str | None,
) -> None:
    """
    The launch config carries the session's bridge id label, and nothing without one.

    The executor reads bridge state from the label's directory, so a launch that
    ignores the label publishes its state where no turn looks. An unlabelled
    session keeps ``None`` so its bridge stays keyed by the session id.
    """
    from omnigent.runner.native.orchestration import _codex_native_launch_config

    monkeypatch.setenv("RUNNER_SERVER_URL", "http://ap.example")
    session_id = "76cbdcbbf84d4149b2a7d7441b6966c1"
    snapshot = RunnerSessionInitSnapshot(
        created_at=10, updated_at=11, workspace=str(tmp_path), labels=labels
    )
    envelope = RunnerSessionInitEnvelope.model_validate(
        {
            "protocol_version": 2,
            "server_version": "test",
            "session_id": session_id,
            "agent_id": "agent_codex",
            "snapshot": snapshot.model_dump(mode="json"),
        }
    )

    config = await _codex_native_launch_config(
        session_id=session_id, server_client=None, session_init=envelope
    )

    assert config.bridge_id == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("dependency", ["launch-routing", "gateway-host"])
async def test_auto_create_codex_terminal_keeps_loop_responsive_during_credential_resolution(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    dependency: str,
) -> None:
    """A blocking builder dependency must not stop the runner's event loop."""
    import omnigent.harnesses.codex_native.app_server as codex_app_mod

    loop = asyncio.get_running_loop()
    lookup_started = asyncio.Event()
    lookup_release = threading.Event()
    loop_progressed: list[bool] = []

    def wait_for_loop() -> None:
        loop.call_soon_threadsafe(lookup_started.set)
        loop_progressed.append(lookup_release.wait(timeout=1.0))

    def resolve_host(profile: str | None) -> None:
        assert profile == "test-profile"
        if dependency == "gateway-host":
            wait_for_loop()

    launch_resolutions = 0

    def resolve_launch(
        *, model: str | None, spec: Any = None, terminal_launch_args: Any = ()
    ) -> codex_app_mod.NativeCodexLaunch:
        nonlocal launch_resolutions
        launch_resolutions += 1
        if dependency == "launch-routing" and launch_resolutions == 1:
            wait_for_loop()
        return codex_app_mod.NativeCodexLaunch([], model, "test-profile")

    monkeypatch.setattr(codex_native_bridge, "_BRIDGE_ROOT", tmp_path / "codex-bridge")
    monkeypatch.setenv("OMNIGENT_RUNNER_WORKSPACE", str(tmp_path))
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://ap.example")
    monkeypatch.setattr("omnigent.runner._entry._make_auth_token_factory", lambda: None)
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.process_registry.reap_codex_native_processes_for_state_dir",
        lambda _bridge_dir: None,
    )
    monkeypatch.setattr(
        "omnigent.inner.codex_executor.populate_codex_skills_from_bundle",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr("omnigent.inner.codex_executor._find_codex_cli", lambda: "codex")
    monkeypatch.setattr(codex_app_mod, "_find_codex_cli", lambda: "codex")
    monkeypatch.setattr(codex_app_mod, "_clean_codex_env", dict)
    monkeypatch.setattr(codex_app_mod, "_databricks_gateway_host", resolve_host)
    monkeypatch.setattr(codex_app_mod, "resolve_native_codex_launch", resolve_launch)

    task = asyncio.create_task(
        _auto_create_codex_terminal(
            uuid.uuid4().hex,
            cast(SessionResourceRegistry, object()),
            lambda _session_id, _event: None,
            server_client=cast(httpx.AsyncClient, NullServerClient()),
        )
    )
    try:
        await asyncio.wait_for(lookup_started.wait(), timeout=2.0)
        lookup_release.set()
        with pytest.raises(OSError, match="profile 'test-profile'"):
            await task
    finally:
        lookup_release.set()
        await asyncio.gather(task, return_exceptions=True)

    assert loop_progressed == [True], f"{dependency} resolution blocked the runner's event loop"


_FULL_ACCESS_ARGS = ["--sandbox", "danger-full-access", "--ask-for-approval", "never"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    (
        "version",
        "permission_args",
        "retain_subscription",
        "cancel_launch",
        "use_envelope",
        "provider_profile",
        "codex_args_only",
        "app_server_version",
    ),
    [
        pytest.param(
            version,
            permission_args,
            retain_subscription,
            cancel_launch,
            use_envelope,
            None,
            False,
            version if version is None else (0, 153, 1),
            id=f"{version}-{'cancel' if cancel_launch else 'launch'}-"
            f"{'envelope' if use_envelope else 'legacy'}",
        )
        for version, permission_args, retain_subscription in [
            ((0, 153, 1), ["--config", "approval_policy=on-request"], False),
            ((0, 154, 0), [], True),
            (None, [], True),
        ]
        for cancel_launch in (False, True)
        for use_envelope in (False, True)
    ]
    + [
        pytest.param(
            (0, 154, 0),
            [],
            True,
            False,
            True,
            "configured-workspace",
            False,
            (0, 153, 1),
            id="configured-provider",
        ),
        pytest.param(
            (0, 154, 0), [], True, False, True, None, True, (0, 154, 0), id="configured-codex-args"
        ),
        pytest.param(
            (0, 153, 1),
            ["--config", "approval_policy=on-request"],
            False,
            False,
            True,
            None,
            False,
            (0, 154, 0),
            id="older-wrapper-newer-app-server",
        ),
    ],
)
@pytest.mark.parametrize("rotated", [False, True], ids=["session-dir", "label-dir"])
async def test_auto_create_codex_terminal_uses_persisted_resume_launch_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    version: tuple[int, int, int] | None,
    permission_args: list[str],
    retain_subscription: bool,
    cancel_launch: bool,
    use_envelope: bool,
    rotated: bool,
    provider_profile: str | None,
    codex_args_only: bool,
    app_server_version: tuple[int, int, int] | None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """
    Runner-owned Codex launch consumes persisted args and thread id.

    The CLI now persists launch intent and asks the runner to ensure the
    terminal. This test exercises the runner helper directly: it must read
    ``terminal_launch_args`` and ``external_session_id`` from the Omnigent snapshot,
    start the app-server itself, launch the TUI as ``codex ... resume
    --remote <runner-ws> <thread>``, and run the known-thread forwarder. If
    this regresses, the CLI falls back into split ownership or loses user
    pass-through flags on resume.

    A session the forwarder rotated onto carries a bridge id label naming another
    session. The executor reads bridge state from that label's directory, so the
    relaunch must publish there and leave its own id's directory untouched.

    :param tmp_path: Temporary directory for isolated bridge state.
    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: None.
    """
    import omnigent.harness_startup_config as startup_config_mod
    import omnigent.harnesses.codex_native.app_server as codex_app_mod
    from omnigent.runner import app as runner_app_mod
    from omnigent.runner.native import orchestration

    session_id = "76cbdcbbf84d4149b2a7d7441b6966c1"
    thread_id = "019e96aa-0be2-7343-8d3b-6f914d60936b"
    monkeypatch.setattr(codex_native_bridge, "_BRIDGE_ROOT", tmp_path / "codex-bridge")
    monkeypatch.setenv("OMNIGENT_RUNNER_WORKSPACE", str(tmp_path / "workspace"))
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://ap.example")
    monkeypatch.delenv("DATABRICKS_CONFIG_PROFILE", raising=False)
    monkeypatch.setattr("omnigent.runner._entry._make_auth_token_factory", lambda: None)
    session_reap_calls: list[Path] = []
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.process_registry.reap_codex_native_processes_for_state_dir",
        lambda bridge_dir: session_reap_calls.append(bridge_dir),
    )
    caplog.set_level(logging.INFO, logger="omnigent.runner.app")
    caplog.set_level(logging.INFO, logger="omnigent.runner.native.orchestration")
    bridge_id = _ROTATED_BRIDGE_ID if rotated else session_id
    bridge_dir = codex_native_bridge.bridge_dir_for_bridge_id(bridge_id)
    session_dir = codex_native_bridge.bridge_dir_for_bridge_id(session_id)
    session_labels: dict[str, str] = (
        {codex_native_bridge.CODEX_NATIVE_BRIDGE_ID_LABEL_KEY: bridge_id} if rotated else {}
    )
    plan_mode = provider_profile is not None
    plan_rejected = plan_mode and rotated
    if plan_mode:
        session_labels[CODEX_NATIVE_COLLABORATION_MODE_LABEL_KEY] = "plan"
    launch_snapshot = RunnerSessionInitSnapshot(
        created_at=10,
        updated_at=11,
        labels=session_labels,
        terminal_launch_args=["--config", "approval_policy=on-request"],
        model_override="gpt-5.4-mini",
        reasoning_effort="high",
        external_session_id=thread_id,
    ).model_dump(mode="json")
    session_init = (
        RunnerSessionInitEnvelope.model_validate(
            {
                "protocol_version": 2,
                "server_version": "test",
                "session_id": session_id,
                "agent_id": "agent_codex",
                "snapshot": launch_snapshot,
            }
        )
        if use_envelope
        else None
    )
    codex_native_bridge.write_bridge_state(
        bridge_dir,
        codex_native_bridge.CodexNativeBridgeState(
            session_id=session_id,
            socket_path="ws://127.0.0.1:1",
            thread_id="019e96aa-1111-7222-8333-444455556666",
            codex_home=str(tmp_path / "stale-codex-home"),
        ),
    )

    class _SnapshotServerClient:
        """Server client that returns the persisted Codex launch config."""

        async def get(self, url: str, **kwargs: Any) -> httpx.Response:
            """
            Return the session snapshot consumed by the runner helper.

            :param url: Request path, e.g.
                ``"/v1/sessions/76cbdcbbf84d4149b2a7d7441b6966c1"``.
            :param kwargs: Request keyword arguments such as
                ``{"timeout": 10.0}`` or ``{"params": {"limit": 1000}}``.
            :returns: HTTP 200 response carrying launch config.
            """
            if url == f"/v1/sessions/{session_id}/items":
                return httpx.Response(
                    200,
                    json={
                        "data": [
                            {
                                "id": "b1649a5cbfec3f92bec12275c14f4b5f",
                                "response_id": "codex_turn_1",
                                "type": "message",
                                "role": "user",
                                "content": [{"type": "input_text", "text": "remember this"}],
                            }
                        ],
                        "has_more": False,
                    },
                    request=httpx.Request("GET", url),
                )
            assert url == f"/v1/sessions/{session_id}", kwargs
            assert not use_envelope, "Codex init must use the supplied launch metadata"
            return httpx.Response(
                200,
                json=launch_snapshot,
                request=httpx.Request("GET", url),
            )

    relay_ready = False

    async def _ensure_relay(sid: str, **kwargs: Any) -> None:
        nonlocal relay_ready
        assert sid == session_id
        assert kwargs == {
            "explicit_bridge_dir": bridge_dir,
            "await_notify": False,
            "memory_suppressed": False,
        }
        relay_ready = True

    class _FakeCodexAppServer:
        """Minimal app-server object used by ``codex_terminal_env``."""

        codex_path = "/opt/codex/bin/codex"
        # Known wrappers can differ; unknown versions retain the server's fallback.
        codex_cli_version = app_server_version

        async def retrust_plugin_hooks(self, review_hook_count: int | None) -> list[str]:
            return []

        def __init__(self) -> None:
            """:returns: None."""
            self.env = {"OPENAI_API_KEY": "sk-test", "IGNORED": "nope"}
            self.codex_home = tmp_path / "unconfigured-codex-home"
            self.listen_url: str | None = None
            self.started = False
            self.closed = False
            # Provider/model -c overrides the runner forwards to the
            # --remote TUI; empty here (no profile in this test).
            self.config_overrides: list[str] = []

        async def start(self) -> None:
            """:returns: None."""
            assert list(self.codex_home.glob(f"sessions/**/rollout-*-{thread_id}.jsonl")), (
                "Codex resume rollout must be synthesized in app-server CODEX_HOME "
                "before app-server start"
            )
            assert relay_ready, "MCP relay must precede app-server startup"
            self.started = True

        async def close(self) -> None:
            """:returns: None."""
            self.closed = True

    app_server = _FakeCodexAppServer()
    build_calls: list[dict[str, Any]] = []
    resolve_calls: list[dict[str, Any]] = []
    real_resolve_launch = codex_app_mod.resolve_native_codex_launch

    def _recording_resolve_launch(**kwargs: Any) -> codex_app_mod.NativeCodexLaunch:
        resolve_calls.append(kwargs)
        return replace(
            real_resolve_launch(**kwargs), profile=provider_profile, config_overrides=[]
        )

    monkeypatch.setattr(codex_app_mod, "resolve_native_codex_launch", _recording_resolve_launch)

    def _fake_build_codex_native_server(**kwargs: Any) -> _FakeCodexAppServer:
        """
        Capture app-server construction.

        :param kwargs: Keyword arguments passed by the runner helper.
        :returns: Fake app-server.
        """
        assert session_reap_calls == [bridge_dir]
        build_calls.append(kwargs)
        app_server.codex_home = kwargs["codex_home"]
        return app_server

    class _UnexpectedDiscoveryClient:
        """
        App-server client that must not connect on a known-thread resume.

        Fresh sessions connect this listener to discover ``thread/started``.
        Resume sessions already have ``external_session_id`` and should go
        straight to the known-thread forwarder.
        """

        def __init__(self, *, ws_url: str, client_name: str) -> None:
            """
            :param ws_url: App-server WebSocket URL.
            :param client_name: JSON-RPC client name.
            """
            self.ws_url = ws_url
            self.client_name = client_name

        async def connect(self) -> None:
            """
            Fail if the resume path tries to discover a fresh thread.

            :returns: None.
            """
            raise AssertionError("resume path must not connect discovery client")

        async def close(self) -> None:
            """:returns: None."""

    class _RetainedClient:
        closed = False

        async def close(self) -> None:
            self.closed = True

    retained_client = _RetainedClient()
    launched_specs: list[Any] = []

    class _FakeResourceRegistry(SessionResourceRegistry):
        """Resource registry that records the launched terminal spec."""

        async def launch_auxiliary_terminal(
            self,
            *,
            session_id: str,
            terminal_name: str,
            session_key: str,
            spec: Any,
            resource_role: str | None = None,
            parent_os_env: Any = None,
        ) -> SessionResourceView:
            """
            Record the terminal launch request.

            :param session_id: Session id being launched.
            :param terminal_name: Terminal name, e.g. ``"codex"``.
            :param session_key: Terminal session key, e.g. ``"main"``.
            :param spec: Terminal launch spec.
            :param resource_role: Private runner resource marker.
            :returns: Terminal resource view.
            """
            assert session_id == "76cbdcbbf84d4149b2a7d7441b6966c1"
            assert terminal_name == "codex"
            assert session_key == "main"
            assert resource_role == CODEX_NATIVE_TERMINAL_ROLE
            assert not retained_client.closed
            assert effort_calls == [(thread_id, "high", None)], (
                "settings controls must not see the bridge until resume effort is applied"
            )
            assert plan_calls == (
                [(thread_id, "gpt-5.4-mini", "high", None)] if plan_mode else []
            ), "a resumed Plan-mode thread must be back in Plan before the bridge is published"
            preloaded_state = codex_native_bridge.read_bridge_state(bridge_dir)
            assert preloaded_state is not None
            assert preloaded_state.thread_id == thread_id
            launched_specs.append(spec)
            if cancel_launch:
                raise asyncio.CancelledError
            return SessionResourceView(
                id="terminal_codex_main",
                type="terminal",
                session_id=session_id,
                name="Codex",
            )

    published_events: list[dict[str, Any]] = []
    forward_calls: list[dict[str, Any]] = []
    preload_calls: list[tuple[str, str, list[str] | None, str | None]] = []
    effort_calls: list[tuple[str, str, object]] = []
    plan_calls: list[tuple[str, str, str | None, object]] = []

    async def _fake_apply_effort(
        transport: str, loaded_thread_id: str, effort: str, **kwargs: Any
    ) -> None:
        effort_calls.append(
            (loaded_thread_id, effort, codex_native_bridge.read_bridge_state(bridge_dir))
        )

    async def _fake_apply_collaboration_mode(
        transport: str, loaded_thread_id: str, mode: str, *, model: str, effort: str | None
    ) -> None:
        assert mode == "plan"
        plan_calls.append(
            (loaded_thread_id, model, effort, codex_native_bridge.read_bridge_state(bridge_dir))
        )
        if plan_rejected:
            raise RuntimeError("Plan settings update rejected")

    async def _fake_preload_thread(
        transport: str,
        loaded_thread_id: str,
        *,
        terminal_launch_args: list[str] | None = None,
        retain_client: bool = False,
        cwd: Path | None = None,
        model_provider: str | None = None,
        rollout_path: Path | None = None,
    ) -> Any:
        """
        Record preloading of the known Codex thread.

        :param transport: App-server transport URL.
        :param loaded_thread_id: Thread id passed to ``thread/resume``.
        :returns: None.
        """
        assert relay_ready, "MCP relay must precede thread resume"
        assert codex_native_bridge.read_bridge_state(bridge_dir) is None, (
            "stale bridge state must be cleared until the new app-server has "
            "loaded the resume thread"
        )
        preload_calls.append((transport, loaded_thread_id, terminal_launch_args, model_provider))
        assert isinstance(cwd, Path)
        assert retain_client is retain_subscription
        return retained_client if retain_client else None

    async def _fake_forward_known_thread(**kwargs: Any) -> None:
        """
        Record the known-thread forwarder invocation.

        :param kwargs: Forwarder keyword arguments.
        :returns: None.
        """
        forward_calls.append(kwargs)

    monkeypatch.setattr(
        codex_app_mod,
        "build_codex_native_server",
        _fake_build_codex_native_server,
    )
    monkeypatch.setattr(codex_app_mod, "CodexAppServerClient", _UnexpectedDiscoveryClient)
    monkeypatch.setattr(codex_app_mod, "preload_codex_thread_for_resume", _fake_preload_thread)
    monkeypatch.setattr(codex_app_mod, "apply_codex_thread_effort", _fake_apply_effort)
    monkeypatch.setattr(
        codex_app_mod, "apply_codex_thread_collaboration_mode", _fake_apply_collaboration_mode
    )
    monkeypatch.setattr(runner_app_mod, "_codex_forward_known_thread", _fake_forward_known_thread)
    wrapper_prefix = ["--", "MODE=test", "launcher", "--sandbox", "wrapper-only", "codex", "--"]
    wrapper_codex_args = ["-c", 'approvals_reviewer="auto_review"', "--no-alt-screen"]
    configured_args = (
        list(_FULL_ACCESS_ARGS) if codex_args_only else [*wrapper_prefix, *wrapper_codex_args]
    )
    harness_override = {"args": configured_args} if codex_args_only else {"command": "env"}
    monkeypatch.setattr(
        startup_config_mod,
        "resolve_harness_config",
        lambda _cfg: (None, {"codex-native": harness_override}),
    )
    monkeypatch.setattr(
        startup_config_mod,
        "resolve_harness_args",
        lambda _harness, args, *, cfg: [*configured_args, *args],
    )
    import omnigent.inner.codex_executor as codex_executor_mod

    monkeypatch.setattr(codex_executor_mod, "_find_codex_cli", lambda: app_server.codex_path)
    wrapper_probes: list[tuple[str, ...]] = []

    async def _fake_codex_cli_version(*argv: str) -> tuple[int, int, int] | None:
        if argv == (app_server.codex_path,):
            return app_server.codex_cli_version
        assert argv == ("env", *configured_args), f"unexpected version probe: {argv!r}"
        wrapper_probes.append(argv)
        return version

    monkeypatch.setattr(codex_executor_mod, "_codex_cli_version", _fake_codex_cli_version)

    agent_spec = AgentSpec(
        spec_version=1,
        name="codex",
        instructions="Be a concise, careful coding assistant.",
        executor=ExecutorSpec(
            type="omnigent",
            config={"harness": "codex-native", "model": "gpt-5-default"},
        ),
    )
    subagent_router, turn_router = object(), object()
    monkeypatch.setattr(
        orchestration,
        "_start_subagent_router_for_native_session",
        lambda *args, **kwargs: (None, subagent_router),
    )
    monkeypatch.setattr(
        orchestration,
        "_start_turn_router_for_native_session",
        lambda *args, **kwargs: turn_router,
    )
    stop_subagent_router, stop_turn_router = AsyncMock(), AsyncMock()
    monkeypatch.setattr(orchestration, "_shutdown_session_router_async", stop_subagent_router)
    monkeypatch.setattr(orchestration, "_shutdown_session_turn_router_async", stop_turn_router)

    try:
        if cancel_launch or plan_rejected:
            with pytest.raises(RuntimeError if plan_rejected else asyncio.CancelledError):
                await _auto_create_codex_terminal(
                    session_id,
                    _FakeResourceRegistry(),  # type: ignore[arg-type]
                    lambda _sid, event: published_events.append(event),
                    agent_spec=agent_spec,
                    server_client=_SnapshotServerClient(),  # type: ignore[arg-type]
                    session_init=session_init,
                    ensure_comment_relay=_ensure_relay,
                )
            assert retained_client.closed is retain_subscription
            assert app_server.closed
            assert not forward_calls
            assert session_id not in runner_app_mod._AUTO_CODEX_APP_SERVERS
            stop_subagent_router.assert_awaited_once_with(session_id, subagent_router)
            stop_turn_router.assert_awaited_once_with(session_id, turn_router)
            if plan_rejected:
                assert codex_native_bridge.read_bridge_state(bridge_dir) is None
                failure = codex_native_bridge.read_bridge_startup_failure(bridge_dir)
                assert failure is not None and failure.code == "codex_plan_mode_failed"
                assert not launched_specs
            if rotated:
                assert not session_dir.exists()
            return
        terminal_view = await _auto_create_codex_terminal(
            session_id,
            _FakeResourceRegistry(),  # type: ignore[arg-type]
            lambda _sid, event: published_events.append(event),
            agent_spec=agent_spec,
            server_client=_SnapshotServerClient(),  # type: ignore[arg-type]
            session_init=session_init,
            ensure_comment_relay=_ensure_relay,
        )
        await asyncio.sleep(0)
        remembered_dir = orchestration._AUTO_CODEX_BRIDGE_DIRS.get(session_id)
    finally:
        runner_app_mod._AUTO_CODEX_APP_SERVERS.pop(session_id, None)
        orchestration._AUTO_CODEX_BRIDGE_DIRS.pop(session_id, None)

    assert terminal_view.id == "terminal_codex_main"
    assert app_server.started is True
    expected_codex_home = codex_native_bridge.codex_home_for_bridge_dir(bridge_dir)
    assert app_server.codex_home == expected_codex_home
    # The terminal-reuse check reads the app-server's stop record from this directory.
    assert remembered_dir == bridge_dir
    if rotated:
        assert not session_dir.exists()
    assert build_calls[0]["model"] == "gpt-5.4-mini"
    assert build_calls[0]["cwd"] == tmp_path / "workspace"
    assert build_calls[0]["trust_project"] is True
    assert build_calls[0]["reconcile_process_registry"] is False
    assert build_calls[0]["developer_instructions"] == (
        f"Be a concise, careful coding assistant.\n\n{WORKSPACE_IMAGE_INSTRUCTION}"
    )
    # Persisted pass-through args must reach launch resolution (--profile layering).
    assert resolve_calls and all(
        call["terminal_launch_args"] == ["--config", "approval_policy=on-request"]
        for call in resolve_calls
    )
    assert len(launched_specs) == 1
    launched = launched_specs[0]
    expected_command = app_server.codex_path if codex_args_only else "env"
    assert launched.command == expected_command
    assert wrapper_probes == ([] if codex_args_only else [("env", *configured_args)])
    # Older TUIs still need permission flags; Codex 0.154+ rejects them.
    if codex_args_only:
        expected_prefix = []
        preload_config_args = _FULL_ACCESS_ARGS
    elif retain_subscription:
        expected_prefix = [*wrapper_prefix, "--no-alt-screen"]
        preload_config_args = wrapper_codex_args
    else:
        expected_prefix = configured_args
        preload_config_args = []
    assert launched.args == [
        *expected_prefix,
        "-c",
        "check_for_update_on_startup=false",
        "--dangerously-bypass-hook-trust",
        *permission_args,
        "resume",
        "--remote",
        app_server.listen_url,
        thread_id,
    ]
    assert app_server.listen_url is not None
    assert app_server.listen_url.startswith("ws://127.0.0.1:")
    assert launched.env["OPENAI_API_KEY"] == "sk-test"
    assert "IGNORED" not in launched.env
    assert launched.env["CODEX_HOME"] == str(app_server.codex_home)
    assert launched.tmux_start_on_attach is False
    assert launched.tmux_allow_passthrough is True
    # A kept pane is what lets the exit event carry Codex's exit status and
    # final screen; without it an early exit is just "no server running".
    assert launched.keep_alive_after_exit is True
    launch_events = [
        r for r in caplog.records if getattr(r, "event_name", None) == "codex_terminal_launch"
    ]
    assert len(launch_events) == 1
    assert launch_events[0].session_id == session_id
    assert launch_events[0].attributes["command"] == expected_command
    assert launch_events[0].attributes["resume"] is True
    from omnigent.harnesses.codex_native.launch_args import redact_codex_launch_args

    assert launch_events[0].attributes["args"] == shlex.join(
        redact_codex_launch_args(launched.args)
    )
    from omnigent.harnesses.codex_native.app_server import _format_codex_version

    assert launch_events[0].attributes["codex_cli_version"] == _format_codex_version(version)
    assert preload_calls == [
        (
            app_server.listen_url,
            thread_id,
            [
                *preload_config_args,
                "--config",
                "approval_policy=on-request",
            ],
            "omnigent_databricks" if provider_profile else None,
        )
    ]
    assert published_events[0]["type"] == "session.resource.created"
    assert len(forward_calls) == 1
    # The router handles are threaded through so the forwarder's ``finally``
    # tears down *its* endpoints, not a re-created session's live ones.
    assert "subagent_router" in forward_calls[0]
    del forward_calls[0]["subagent_router"]
    assert "turn_router" in forward_calls[0]
    del forward_calls[0]["turn_router"]
    # A thread the forwarder later starts gets a TUI on this launch's app-server.
    relaunch_terminal = forward_calls[0].pop("relaunch_terminal")
    assert relaunch_terminal.func is orchestration._relaunch_codex_native_tui_on_thread
    assert relaunch_terminal.keywords["app_server"] is app_server
    assert forward_calls == [
        {
            "session_id": session_id,
            "bridge_dir": bridge_dir,
            "codex_ws_url": app_server.listen_url,
            "thread_id": thread_id,
            "client": retained_client if retain_subscription else None,
            # The forwarder tears down only the app-server this launch started.
            "app_server": app_server,
        }
    ]
    bridge_state = codex_native_bridge.read_bridge_state(bridge_dir)
    assert bridge_state is not None
    assert bridge_state.thread_id == thread_id
    assert bridge_state.socket_path == app_server.listen_url
    # The bridge state must carry the session workspace: without it the
    # Codex executor starts turns with the runner process's own cwd, so
    # web-driven shell tools run from the wrong directory.
    assert bridge_state.cwd == str(tmp_path / "workspace")
    # The harness spawned for this session finds that state: it reads the
    # directory its own spawn env names, derived from the same labels.
    spawn_env = await orchestration._resolve_native_spawn_env(
        "codex-native",
        session_id,
        server_client=cast(httpx.AsyncClient, NullServerClient()),
        optional_labels=session_labels,
    )
    assert spawn_env is not None
    executor_dir = Path(spawn_env[codex_native_bridge.CODEX_NATIVE_BRIDGE_DIR_ENV_VAR])
    assert codex_native_bridge.read_bridge_state(executor_dir) == bridge_state
    # Resume state is published before the configured wrapper starts, so the
    # executor never needs a startup-timeout marker for this path.
    assert codex_native_bridge.read_bridge_startup_timeout(bridge_dir) is None
    if not codex_args_only:
        assert "bridge state is preloaded" in caplog.text
        assert "no bridge-state wait extension is needed" in caplog.text
        assert ("reported no Codex version" in caplog.text) is (version is None)


@pytest.mark.asyncio
async def test_auto_create_codex_terminal_fork_clones_rollout_and_resumes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A forked codex clone clones the source rollout and resumes its copy.

    When the clone has no ``external_session_id`` but carries the fork
    labels, the runner must clone the SOURCE's rollout into the clone's
    own ``CODEX_HOME`` under a freshly minted thread id, pre-set that id
    on the Omnigent session, and launch ``codex resume <minted_id>`` (not the
    source thread). A regression launches fresh (no ``resume`` subcommand)
    and the clone loses the source's Codex history.

    :param tmp_path: Temporary directory for isolated bridge state.
    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: None.
    """
    import omnigent.harnesses.codex_native.app_server as codex_app_mod
    from omnigent.harnesses.codex_native import main as codex_native
    from omnigent.harnesses.codex_native.bridge import (
        bridge_dir_for_bridge_id,
        codex_home_for_bridge_dir,
    )
    from omnigent.runner import app as runner_app_mod
    from omnigent.stores.conversation_store import (
        FORK_SOURCE_EXTERNAL_SESSION_LABEL_KEY,
        FORK_SOURCE_LABEL_KEY,
    )

    session_id = "8aedf63f5e4046ae21b35fec5b35da50"
    source_id = "f143372bb481f9e85ffe3415f56f744f"
    source_thread = "019e96aa-0be2-7343-8d3b-6f914d60936b"
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    monkeypatch.setattr(codex_native_bridge, "_BRIDGE_ROOT", tmp_path / "codex-bridge")
    monkeypatch.setenv("OMNIGENT_RUNNER_WORKSPACE", str(workspace))
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://ap.example")
    monkeypatch.delenv("DATABRICKS_CONFIG_PROFILE", raising=False)
    monkeypatch.setattr("omnigent.runner._entry._make_auth_token_factory", lambda: None)
    bridge_dir = bridge_dir_for_bridge_id(session_id)
    codex_native_bridge.write_bridge_state(
        bridge_dir,
        codex_native_bridge.CodexNativeBridgeState(
            session_id=session_id,
            socket_path="ws://127.0.0.1:1",
            thread_id="019e96aa-1111-7222-8333-444455556666",
            codex_home=str(tmp_path / "stale-codex-home"),
        ),
    )

    # Seed the SOURCE rollout in the source session's CODEX_HOME so the
    # fork branch finds something to clone.
    source_home = codex_home_for_bridge_dir(bridge_dir_for_bridge_id(source_id))
    source_rollout_dir = source_home / "sessions" / "2026" / "06" / "05"
    source_rollout_dir.mkdir(parents=True)
    (source_rollout_dir / f"rollout-2026-06-05T15-23-07-{source_thread}.jsonl").write_text(
        json.dumps(
            {
                "type": "session_meta",
                "payload": {"id": source_thread, "cwd": "/old/source/dir"},
            }
        )
        + "\n"
    )

    patched_external_ids: list[str] = []

    class _ForkSnapshotClient:
        """Server client returning a forked clone snapshot (no thread id)."""

        async def get(
            self,
            url: str,
            *,
            timeout: float,
            params: dict[str, str],
        ) -> httpx.Response:
            """
            Return the clone's snapshot carrying fork labels but no thread id.

            :param url: Request path, e.g. ``"/v1/sessions/8aedf63f5e4046ae21b35fec5b35da50"``.
            :param timeout: Request timeout in seconds.
            :param params: Snapshot metadata projection flags.
            :returns: HTTP 200 response with fork labels.
            """
            del timeout
            assert url == f"/v1/sessions/{session_id}"
            assert params == {
                "include_items": "false",
                "include_liveness": "false",
                "include_usage": "false",
                "include_live_status": "false",
            }
            return httpx.Response(
                200,
                json={
                    "external_session_id": None,
                    "labels": {
                        FORK_SOURCE_LABEL_KEY: source_id,
                        FORK_SOURCE_EXTERNAL_SESSION_LABEL_KEY: source_thread,
                    },
                },
                request=httpx.Request("GET", url),
            )

        async def patch(
            self,
            url: str,
            *,
            json: dict[str, Any],
            timeout: float,
            params: dict[str, str],
        ) -> httpx.Response:
            """
            Record the pre-set external_session_id PATCH.

            :param url: Request path.
            :param json: PATCH body, e.g. ``{"external_session_id": "..."}``.
            :param timeout: Request timeout in seconds.
            :param params: Snapshot response projection flags.
            :returns: HTTP 200 response.
            """
            del timeout
            assert url == f"/v1/sessions/{session_id}"
            assert params == {"include_usage": "false"}
            patched_external_ids.append(json["external_session_id"])
            return httpx.Response(200, json={}, request=httpx.Request("PATCH", url))

    class _FakeCodexAppServer:
        """Minimal app-server object used by ``codex_terminal_env``."""

        codex_path = "/opt/codex/bin/codex"
        codex_cli_version: tuple[int, int, int] | None = None

        async def retrust_plugin_hooks(self, review_hook_count: int | None) -> list[str]:
            return []

        def __init__(self) -> None:
            """:returns: None."""
            self.env = {"OPENAI_API_KEY": "sk-test"}
            self.codex_home = codex_home_for_bridge_dir(bridge_dir_for_bridge_id(session_id))
            self.listen_url: str | None = None
            self.started = False
            # Provider/model -c overrides forwarded to the --remote TUI.
            self.config_overrides: list[str] = []

        async def start(self) -> None:
            """:returns: None."""
            self.started = True

        async def close(self) -> None:
            """:returns: None."""

    app_server = _FakeCodexAppServer()

    def _fake_build_codex_native_server(**kwargs: Any) -> _FakeCodexAppServer:
        """
        Return the fake app-server.

        :param kwargs: Construction kwargs (ignored).
        :returns: Fake app-server.
        """
        del kwargs
        return app_server

    class _UnexpectedDiscoveryClient:
        """Discovery client that must not connect on the resume path."""

        def __init__(self, *, ws_url: str, client_name: str) -> None:
            """
            :param ws_url: App-server WebSocket URL.
            :param client_name: JSON-RPC client name.
            """
            self.ws_url = ws_url
            self.client_name = client_name

        async def connect(self) -> None:
            """:raises AssertionError: Always — the fork resumes a known thread."""
            raise AssertionError("fork resume path must not connect discovery client")

        async def close(self) -> None:
            """:returns: None."""

    launched_specs: list[Any] = []

    class _FakeResourceRegistry(SessionResourceRegistry):
        """Resource registry that records the launched terminal spec."""

        async def launch_auxiliary_terminal(
            self,
            *,
            session_id: str,
            terminal_name: str,
            session_key: str,
            spec: Any,
            resource_role: str | None = None,
            parent_os_env: Any = None,
        ) -> SessionResourceView:
            """
            Record the terminal launch request.

            :param session_id: Session id being launched.
            :param terminal_name: Terminal name, e.g. ``"codex"``.
            :param session_key: Terminal session key, e.g. ``"main"``.
            :param spec: Terminal launch spec.
            :param resource_role: Private runner resource marker.
            :returns: Terminal resource view.
            """
            del terminal_name, session_key, resource_role
            launched_specs.append(spec)
            return SessionResourceView(
                id="terminal_codex_main",
                type="terminal",
                session_id=session_id,
                name="Codex",
            )

    forward_calls: list[dict[str, Any]] = []
    preload_calls: list[tuple[str, str]] = []

    async def _fake_preload_thread(
        transport: str,
        loaded_thread_id: str,
        *,
        terminal_launch_args: list[str] | None = None,
        retain_client: bool = False,
        cwd: Path | None = None,
        model_provider: str | None = None,
        rollout_path: Path | None = None,
    ) -> None:
        """
        Record preloading of the cloned Codex thread.

        :param transport: App-server transport URL.
        :param loaded_thread_id: Thread id passed to ``thread/resume``.
        :returns: None.
        """
        assert codex_native_bridge.read_bridge_state(bridge_dir) is None, (
            "fork-resume must not expose stale bridge state before preload"
        )
        assert terminal_launch_args == []
        preload_calls.append((transport, loaded_thread_id))

    async def _fake_forward_known_thread(**kwargs: Any) -> None:
        """
        Record the known-thread forwarder invocation.

        :param kwargs: Forwarder keyword arguments.
        :returns: None.
        """
        forward_calls.append(kwargs)

    monkeypatch.setattr(
        codex_app_mod, "build_codex_native_server", _fake_build_codex_native_server
    )
    monkeypatch.setattr(codex_app_mod, "CodexAppServerClient", _UnexpectedDiscoveryClient)
    monkeypatch.setattr(codex_app_mod, "preload_codex_thread_for_resume", _fake_preload_thread)
    monkeypatch.setattr(runner_app_mod, "_codex_forward_known_thread", _fake_forward_known_thread)

    agent_spec = AgentSpec(
        spec_version=1,
        name="codex",
        executor=ExecutorSpec(
            type="omnigent",
            config={"harness": "codex-native", "model": "gpt-5-default"},
        ),
    )

    try:
        await _auto_create_codex_terminal(
            session_id,
            _FakeResourceRegistry(),  # type: ignore[arg-type]
            lambda _sid, event: None,
            agent_spec=agent_spec,
            server_client=_ForkSnapshotClient(),  # type: ignore[arg-type]
        )
        await asyncio.sleep(0)
    finally:
        runner_app_mod._AUTO_CODEX_APP_SERVERS.pop(session_id, None)

    # A thread id was minted (uuidv7), pre-set on AP, and used for resume —
    # never the source thread id.
    assert len(patched_external_ids) == 1
    minted = patched_external_ids[0]
    assert minted != source_thread
    assert codex_native._CODEX_THREAD_ID_RE.fullmatch(minted)
    assert preload_calls == [(app_server.listen_url, minted)]
    assert forward_calls and forward_calls[0]["thread_id"] == minted

    launched = launched_specs[0]
    assert "resume" in launched.args
    assert launched.args[-1] == minted, (
        f"resume must target the minted thread id, got {launched.args}"
    )

    # The cloned rollout exists in the CLONE's CODEX_HOME under the minted
    # id, with session_meta.id and cwd rewritten.
    clone_home = codex_home_for_bridge_dir(bridge_dir_for_bridge_id(session_id))
    cloned = list(clone_home.glob(f"sessions/**/rollout-*-{minted}.jsonl"))
    assert len(cloned) == 1, f"expected one cloned rollout under {clone_home}, found {cloned}"
    meta = json.loads(cloned[0].read_text().splitlines()[0])["payload"]
    assert meta["id"] == minted
    assert meta["cwd"] == str(workspace.resolve())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source_thread", "forked"),
    [(None, True), ("019e96aa-0be2-7343-8d3b-6f914d60936b", True), (None, False)],
    ids=["sdk-source", "missing-codex-rollout", "cli-import"],
)
async def test_auto_create_codex_terminal_fork_builds_rollout_from_items_and_resumes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    source_thread: str | None,
    forked: bool,
) -> None:
    """A carry-history codex session builds from items when no source rollout exists.

    This covers a non-Codex source with no source thread id, an imported Codex
    source whose rollout lives outside Omnigent's private ``CODEX_HOME``, and a
    ``session import`` copy that has import labels but no fork source.

    :param tmp_path: Temporary directory for isolated bridge state.
    :param monkeypatch: Pytest monkeypatch fixture.
    :param source_thread: Optional unavailable source Codex thread id.
    :param forked: Whether the session is a fork clone or a CLI import copy.
    :returns: None.
    """
    import omnigent.harnesses.codex_native.app_server as codex_app_mod
    from omnigent.harnesses.codex_native import main as codex_native
    from omnigent.harnesses.codex_native.bridge import (
        bridge_dir_for_bridge_id,
        codex_home_for_bridge_dir,
    )
    from omnigent.runner import app as runner_app_mod
    from omnigent.session_import.models import IMPORT_SOURCE_LABEL_KEY
    from omnigent.stores.conversation_store import (
        FORK_CARRY_HISTORY_LABEL_KEY,
        FORK_SOURCE_EXTERNAL_SESSION_LABEL_KEY,
        FORK_SOURCE_LABEL_KEY,
    )

    session_id = "70a19efac3ec27549a70acbb4d0c635a"
    source_id = "4bd4c10aa9a3237eb5213cbeda70b70f"
    codeword = "swordfish-7281"
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    monkeypatch.setattr(codex_native_bridge, "_BRIDGE_ROOT", tmp_path / "codex-bridge")
    monkeypatch.setenv("OMNIGENT_RUNNER_WORKSPACE", str(workspace))
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://ap.example")
    monkeypatch.delenv("DATABRICKS_CONFIG_PROFILE", raising=False)
    monkeypatch.setattr("omnigent.runner._entry._make_auth_token_factory", lambda: None)

    patched_external_ids: list[str] = []

    class _ItemsForkSnapshotClient:
        """Server client: clone snapshot (carry-history, no source thread)
        plus the copied Omnigent items the rollout is built from."""

        async def get(
            self,
            url: str,
            *,
            timeout: float | None = None,
            params: dict[str, Any] | None = None,
        ) -> httpx.Response:
            """
            Serve the clone snapshot and its copied items.

            :param url: Request path — the session snapshot or its items.
            :param timeout: Request timeout (snapshot fetch).
            :param params: Snapshot flags or items fetch pagination.
            :returns: HTTP 200 response.
            """
            del timeout
            if url == f"/v1/sessions/{session_id}":
                assert params == {
                    "include_items": "false",
                    "include_liveness": "false",
                    "include_usage": "false",
                    "include_live_status": "false",
                }
                labels = {FORK_CARRY_HISTORY_LABEL_KEY: "1"}
                if forked:
                    labels[FORK_SOURCE_LABEL_KEY] = source_id
                else:
                    labels[IMPORT_SOURCE_LABEL_KEY] = "codex"
                if source_thread is not None:
                    labels[FORK_SOURCE_EXTERNAL_SESSION_LABEL_KEY] = source_thread
                return httpx.Response(
                    200,
                    json={
                        "external_session_id": None,
                        "labels": labels,
                    },
                    request=httpx.Request("GET", url),
                )
            assert url == f"/v1/sessions/{session_id}/items"
            assert params is not None and params.get("order") == "asc"
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "type": "message",
                            "role": "user",
                            "content": [{"type": "input_text", "text": f"codeword {codeword}"}],
                        }
                    ],
                    "has_more": False,
                },
                request=httpx.Request("GET", url),
            )

        async def patch(
            self,
            url: str,
            *,
            json: dict[str, Any],
            timeout: float,
            params: dict[str, str],
        ) -> httpx.Response:
            """
            Record the pre-set external_session_id PATCH.

            :param url: Request path.
            :param json: PATCH body, e.g. ``{"external_session_id": "..."}``.
            :param timeout: Request timeout in seconds.
            :param params: Snapshot response projection flags.
            :returns: HTTP 200 response.
            """
            del timeout
            assert url == f"/v1/sessions/{session_id}"
            assert params == {"include_usage": "false"}
            patched_external_ids.append(json["external_session_id"])
            return httpx.Response(200, json={}, request=httpx.Request("PATCH", url))

    class _FakeCodexAppServer:
        """Minimal app-server object used by ``codex_terminal_env``."""

        codex_path = "/opt/codex/bin/codex"
        codex_cli_version: tuple[int, int, int] | None = None

        async def retrust_plugin_hooks(self, review_hook_count: int | None) -> list[str]:
            return []

        def __init__(self) -> None:
            """:returns: None."""
            self.env = {"OPENAI_API_KEY": "sk-test"}
            self.codex_home = codex_home_for_bridge_dir(bridge_dir_for_bridge_id(session_id))
            self.listen_url: str | None = None
            self.started = False
            self.config_overrides: list[str] = []

        async def start(self) -> None:
            """:returns: None."""
            self.started = True

        async def close(self) -> None:
            """:returns: None."""

    app_server = _FakeCodexAppServer()

    def _fake_build_codex_native_server(**kwargs: Any) -> _FakeCodexAppServer:
        """:param kwargs: Construction kwargs (ignored). :returns: Fake server."""
        del kwargs
        return app_server

    class _UnexpectedDiscoveryClient:
        """Discovery client that must not connect on the resume path."""

        def __init__(self, *, ws_url: str, client_name: str) -> None:
            """:param ws_url: App-server URL. :param client_name: RPC client name."""
            self.ws_url = ws_url
            self.client_name = client_name

        async def connect(self) -> None:
            """:raises AssertionError: Always — the fork resumes a known thread."""
            raise AssertionError("fork resume path must not connect discovery client")

        async def close(self) -> None:
            """:returns: None."""

    launched_specs: list[Any] = []

    class _FakeResourceRegistry(SessionResourceRegistry):
        """Resource registry that records the launched terminal spec."""

        async def launch_auxiliary_terminal(
            self,
            *,
            session_id: str,
            terminal_name: str,
            session_key: str,
            spec: Any,
            resource_role: str | None = None,
            parent_os_env: Any = None,
        ) -> SessionResourceView:
            """
            Record the terminal launch request.

            :param session_id: Session id being launched.
            :param terminal_name: Terminal name, e.g. ``"codex"``.
            :param session_key: Terminal session key.
            :param spec: Terminal launch spec.
            :param resource_role: Private runner resource marker.
            :returns: Terminal resource view.
            """
            del terminal_name, session_key, resource_role
            launched_specs.append(spec)
            return SessionResourceView(
                id="terminal_codex_main",
                type="terminal",
                session_id=session_id,
                name="Codex",
            )

    forward_calls: list[dict[str, Any]] = []
    preload_calls: list[tuple[str, str]] = []

    async def _fake_preload_thread(
        transport: str,
        loaded_thread_id: str,
        *,
        terminal_launch_args: list[str] | None = None,
        retain_client: bool = False,
        cwd: Path | None = None,
        model_provider: str | None = None,
        rollout_path: Path | None = None,
    ) -> None:
        """:param transport: App-server URL. :param loaded_thread_id: Resumed thread."""
        assert terminal_launch_args == []
        preload_calls.append((transport, loaded_thread_id))

    async def _fake_forward_known_thread(**kwargs: Any) -> None:
        """:param kwargs: Forwarder keyword arguments. :returns: None."""
        forward_calls.append(kwargs)

    monkeypatch.setattr(
        codex_app_mod, "build_codex_native_server", _fake_build_codex_native_server
    )
    monkeypatch.setattr(codex_app_mod, "CodexAppServerClient", _UnexpectedDiscoveryClient)
    monkeypatch.setattr(codex_app_mod, "preload_codex_thread_for_resume", _fake_preload_thread)
    monkeypatch.setattr(runner_app_mod, "_codex_forward_known_thread", _fake_forward_known_thread)

    agent_spec = AgentSpec(
        spec_version=1,
        name="codex",
        executor=ExecutorSpec(
            type="omnigent",
            config={"harness": "codex-native", "model": "gpt-5-default"},
        ),
    )

    try:
        await _auto_create_codex_terminal(
            session_id,
            _FakeResourceRegistry(),  # type: ignore[arg-type]
            lambda _sid, event: None,
            agent_spec=agent_spec,
            server_client=_ItemsForkSnapshotClient(),  # type: ignore[arg-type]
        )
        await asyncio.sleep(0)
    finally:
        runner_app_mod._AUTO_CODEX_APP_SERVERS.pop(session_id, None)

    # A thread id was minted, pre-set on AP, and used for resume.
    assert len(patched_external_ids) == 1
    minted = patched_external_ids[0]
    assert codex_native._CODEX_THREAD_ID_RE.fullmatch(minted)
    assert preload_calls == [(app_server.listen_url, minted)]
    assert forward_calls and forward_calls[0]["thread_id"] == minted

    launched = launched_specs[0]
    assert "resume" in launched.args
    assert launched.args[-1] == minted, (
        f"resume must target the minted thread id, got {launched.args}"
    )

    # The rollout was BUILT (not cloned) in the clone's CODEX_HOME under the
    # minted id, carrying the source conversation's codeword — proving the
    # copied Omnigent items, not a source rollout, seeded the history.
    clone_home = codex_home_for_bridge_dir(bridge_dir_for_bridge_id(session_id))
    built = list(clone_home.glob(f"sessions/**/rollout-*-{minted}.jsonl"))
    assert len(built) == 1, f"expected one built rollout under {clone_home}, found {built}"
    body = built[0].read_text()
    meta = json.loads(body.splitlines()[0])["payload"]
    assert meta["id"] == minted
    assert meta["cwd"] == str(workspace.resolve())
    assert codeword in body, (
        "Built rollout must carry the source conversation's text from the "
        "copied Omnigent items; missing it means history was not seeded."
    )


@pytest.mark.asyncio
async def test_auto_create_codex_terminal_uses_worktree_workspace_not_bundle_dir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Codex-native launches in the session worktree, not the bundle dir.

    Regression for the worktree bug: ``_codex_workspace_from_spec_or_env``
    preferred ``ResolvedSpec.workdir`` (the runner's spec-bundle
    extraction dir) over the session workspace, stranding Codex in a temp
    dir with no ``.git`` and ignoring the worktree entirely. The fix reads
    the workspace from the session snapshot (the worktree path), matching
    claude-native and the per-session filesystem registry.

    This test sets up the adversarial case the bug got wrong: the snapshot
    reports a worktree workspace that differs from BOTH the runner env var
    and the ResolvedSpec bundle dir. The launched Codex app-server's
    ``cwd`` must be the worktree. If reverted, ``cwd`` would be the bundle
    dir and the ``cwd == worktree`` assertion fails. A Plan-labelled launch
    must hand the discovery forwarder the switch to Plan mode.

    :param tmp_path: Temporary directory for isolated bridge/workspace state.
    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: None.
    """
    import omnigent.harness_startup_config as startup_config_mod
    import omnigent.harnesses.codex_native.app_server as codex_app_mod
    from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec
    from omnigent.runner import app as runner_app_mod

    session_id = "54e4d4410c43954c11e702f5a8646483"
    # Three distinct dirs so the assertion can only pass for the worktree:
    #   runner_env  — OMNIGENT_RUNNER_WORKSPACE (claude-native's source)
    #   bundle_dir  — ResolvedSpec.workdir (what the bug used)
    #   worktree    — the session's stored workspace (correct answer)
    runner_env = tmp_path / "runner_workspace"
    runner_env.mkdir()
    bundle_dir = tmp_path / "runner-specs" / f"{session_id}-v1"
    bundle_dir.mkdir(parents=True)
    worktree = tmp_path / "repo-worktrees" / "feature-x"
    worktree.mkdir(parents=True)

    monkeypatch.setattr(codex_native_bridge, "_BRIDGE_ROOT", tmp_path / "codex-bridge")
    monkeypatch.setenv("OMNIGENT_RUNNER_WORKSPACE", str(runner_env))
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://ap.example")
    monkeypatch.delenv("DATABRICKS_CONFIG_PROFILE", raising=False)
    monkeypatch.setattr("omnigent.runner._entry._make_auth_token_factory", lambda: None)
    bridge_dir = codex_native_bridge.bridge_dir_for_bridge_id(session_id)
    codex_native_bridge.write_bridge_state(
        bridge_dir,
        codex_native_bridge.CodexNativeBridgeState(
            session_id=session_id,
            socket_path="ws://127.0.0.1:1",
            thread_id="019e96aa-1111-7222-8333-444455556666",
            codex_home=str(tmp_path / "stale-codex-home"),
        ),
    )
    codex_native_bridge.write_bridge_startup_timeout(bridge_dir, 120.0)

    class _WorktreeSnapshotClient:
        """Server client whose session snapshot carries a worktree workspace."""

        async def get(
            self,
            url: str,
            *,
            timeout: float,
            params: dict[str, str] | None = None,
        ) -> httpx.Response:
            """
            Return the session snapshot with a worktree ``workspace``.

            :param url: Request path, e.g.
                ``"/v1/sessions/54e4d4410c43954c11e702f5a8646483"``.
            :param timeout: Request timeout in seconds.
            :param params: Snapshot metadata projection flags.
            :returns: HTTP 200 response carrying the worktree workspace.
            """
            del timeout, params
            assert url == f"/v1/sessions/{session_id}"
            return httpx.Response(
                200,
                json={
                    "workspace": str(worktree),
                    "terminal_launch_args": None,
                    "model_override": None,
                    "external_session_id": None,
                    "labels": {CODEX_NATIVE_COLLABORATION_MODE_LABEL_KEY: "plan"},
                },
                request=httpx.Request("GET", url),
            )

    class _FakeCodexAppServer:
        """Minimal app-server object used by ``codex_terminal_env``."""

        codex_path = "/opt/codex/bin/codex"
        codex_cli_version: tuple[int, int, int] | None = None

        async def retrust_plugin_hooks(self, review_hook_count: int | None) -> list[str]:
            return []

        def __init__(self) -> None:
            """:returns: None."""
            self.env = {"OPENAI_API_KEY": "sk-test"}
            self.codex_home = tmp_path / "codex-home"
            self.listen_url: str | None = None
            self.started = False
            # Provider/model -c overrides forwarded to the --remote TUI.
            self.config_overrides: list[str] = []

        async def start(self) -> None:
            """:returns: None."""
            self.started = True

        async def close(self) -> None:
            """:returns: None."""

    app_server = _FakeCodexAppServer()
    build_calls: list[dict[str, Any]] = []

    def _fake_build_codex_native_server(**kwargs: Any) -> _FakeCodexAppServer:
        """
        Capture app-server construction.

        :param kwargs: Keyword arguments passed by the runner helper.
        :returns: Fake app-server.
        """
        build_calls.append(kwargs)
        return app_server

    class _FakeDiscoveryClient:
        """App-server client for the fresh-thread discovery path."""

        def __init__(self, *, ws_url: str, client_name: str) -> None:
            """
            :param ws_url: App-server WebSocket URL.
            :param client_name: JSON-RPC client name.
            """
            self.ws_url = ws_url
            self.client_name = client_name

        async def connect(self) -> None:
            """:returns: None."""

        async def close(self) -> None:
            """:returns: None."""

    discovery_observations: list[tuple[dict[str, Any], Any, float | None]] = []

    async def _fake_discover_thread_and_forward(**kwargs: Any) -> None:
        """
        Stand in for the fresh-session discovery forwarder.

        :param kwargs: Forwarder keyword arguments.
        :returns: None.
        """
        discovery_observations.append(
            (
                kwargs,
                codex_native_bridge.read_bridge_state(bridge_dir),
                codex_native_bridge.read_bridge_startup_timeout(bridge_dir),
            )
        )

    launch_captured: dict[str, Any] = {}

    class _FakeResourceRegistry(SessionResourceRegistry):
        """Resource registry that records the launched terminal spec."""

        async def launch_auxiliary_terminal(
            self,
            *,
            session_id: str,
            terminal_name: str,
            session_key: str,
            spec: Any,
            resource_role: str | None = None,
            parent_os_env: Any = None,
        ) -> SessionResourceView:
            """
            Record the terminal launch request.

            :param session_id: Session id being launched.
            :param terminal_name: Terminal name, e.g. ``"codex"``.
            :param session_key: Terminal session key, e.g. ``"main"``.
            :param spec: Terminal launch spec.
            :param resource_role: Private runner resource marker.
            :param parent_os_env: Agent os_env threaded as the inheritance
                parent so the agent's sandbox / egress / passthrough apply.
            :returns: Terminal resource view.
            """
            del session_key, resource_role
            launch_captured["spec"] = spec
            launch_captured["parent_os_env"] = parent_os_env
            return SessionResourceView(
                id="terminal_codex_main",
                type="terminal",
                session_id=session_id,
                name="Codex",
            )

    monkeypatch.setattr(
        codex_app_mod,
        "build_codex_native_server",
        _fake_build_codex_native_server,
    )
    monkeypatch.setattr(codex_app_mod, "CodexAppServerClient", _FakeDiscoveryClient)
    monkeypatch.setattr(
        runner_app_mod,
        "_codex_discover_thread_and_forward",
        _fake_discover_thread_and_forward,
    )
    monkeypatch.setattr(
        startup_config_mod,
        "resolve_harness_config",
        lambda _cfg: (None, {}),
    )
    monkeypatch.setattr(
        startup_config_mod,
        "resolve_harness_args",
        lambda _harness, args, *, cfg: list(args),
    )

    # agent_spec is a ResolvedSpec whose workdir is the bundle dir — the
    # exact value the old code wrongly used as the cwd. Its os_env declares
    # sandbox: none, so the launched terminal must inherit that (not the
    # platform default) — see the sandbox-override regression note below.
    codex_os_env = OSEnvSpec(
        type="caller_process",
        cwd=".",
        sandbox=OSEnvSandboxSpec(type="none"),
    )
    agent_spec = ResolvedSpec(
        spec=AgentSpec(
            spec_version=1,
            name="codex",
            instructions="Be a concise, careful coding assistant.",
            executor=ExecutorSpec(
                type="omnigent",
                config={"harness": "codex-native", "model": "gpt-5-default"},
            ),
            os_env=codex_os_env,
        ),
        workdir=bundle_dir,
    )

    try:
        await _auto_create_codex_terminal(
            session_id,
            _FakeResourceRegistry(),  # type: ignore[arg-type]
            lambda _sid, event: None,
            agent_spec=agent_spec,
            server_client=_WorktreeSnapshotClient(),  # type: ignore[arg-type]
        )
        await asyncio.sleep(0)
    finally:
        runner_app_mod._AUTO_CODEX_APP_SERVERS.pop(session_id, None)

    assert len(discovery_observations) == 1
    discover_kwargs, observed_state, observed_timeout = discovery_observations[0]
    assert discover_kwargs["bridge_dir"] == bridge_dir
    assert observed_state is None, (
        "fresh Codex launch must clear stale bridge state before the "
        "discovery forwarder publishes the new thread"
    )
    assert observed_timeout is None
    assert discover_kwargs["thread_start_timeout_seconds"] is None

    # The Codex app-server cwd must be the worktree (resolved — the launch
    # config normalizes with expanduser().resolve()). A failure here means
    # the workspace resolution regressed: the bundle dir means the old
    # ResolvedSpec.workdir bug is back; the runner env dir means the
    # snapshot workspace was ignored.
    assert build_calls[0]["cwd"] == worktree.resolve(), (
        f"Codex launched in {build_calls[0]['cwd']!r}; expected the worktree "
        f"{worktree.resolve()!r}. bundle_dir={bundle_dir!r} would mean the "
        f"ResolvedSpec.workdir bug regressed; runner_env={runner_env!r} would "
        "mean the session snapshot workspace was ignored."
    )
    assert build_calls[0]["cwd"] != bundle_dir.resolve()  # never the spec-bundle dir
    assert build_calls[0]["developer_instructions"] == (
        f"Be a concise, careful coding assistant.\n\n{WORKSPACE_IMAGE_INSTRUCTION}"
    )

    # Sandbox-override regression: the launched Codex terminal must inherit
    # the agent's sandbox: none rather than falling back to the platform
    # default (bwrap). Without it, a codex-native agent declaring
    # ``os_env.sandbox.type: none`` is wrongly forced into bwrap.
    launched_sandbox = launch_captured["spec"].os_env.sandbox
    assert launched_sandbox is not None and launched_sandbox.type == "none"
    assert launch_captured["parent_os_env"] is codex_os_env

    # A transient / unparseable version probe must not strand a runner-owned
    # session behind Codex's terminal-only hook review screen. Omnigent's
    # supported Codex floor is newer than the release that added this flag.
    assert app_server.codex_cli_version is None
    assert launch_captured["spec"].args[:3] == [
        "-c",
        "check_for_update_on_startup=false",
        "--dangerously-bypass-hook-trust",
    ]

    apply_mode = AsyncMock()
    monkeypatch.setattr(codex_app_mod, "apply_codex_thread_collaboration_mode", apply_mode)
    await discover_kwargs["apply_plan_mode"]("thread_new")
    apply_mode.assert_awaited_once_with(
        discover_kwargs["codex_ws_url"], "thread_new", "plan", model="gpt-5-default", effort=None
    )


@pytest.mark.asyncio
async def test_auto_create_codex_terminal_fresh_launch_loads_relaunch_graph(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fresh Codex launch loads the module graph a later relaunch needs.

    The runner process is long-lived and upgraded in place. A resume/fork
    relaunch that imports a module for the first time after the files on
    disk changed pulls NEW code into the OLD process and dies on names the
    old graph lacks (ImportError at launch). Loading the graph on the first
    launch — which takes no resume branch — keeps the relaunch on modules
    the process already holds.

    :param tmp_path: Temporary directory for isolated bridge state.
    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: None.
    """
    import omnigent.harness_startup_config as startup_config_mod
    import omnigent.harnesses.codex_native.app_server as codex_app_mod
    from omnigent.runner import app as runner_app_mod

    session_id = "3f5b8d1e2a4c6b7d8e9f0a1b2c3d4e5f"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setattr(codex_native_bridge, "_BRIDGE_ROOT", tmp_path / "codex-bridge")
    monkeypatch.setenv("OMNIGENT_RUNNER_WORKSPACE", str(workspace))
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://ap.example")
    monkeypatch.delenv("DATABRICKS_CONFIG_PROFILE", raising=False)
    monkeypatch.setattr("omnigent.runner._entry._make_auth_token_factory", lambda: None)

    class _FreshSnapshotClient:
        """Server client whose snapshot describes a brand-new session."""

        async def get(self, url: str, **kwargs: Any) -> httpx.Response:
            """
            Return a session snapshot with no native thread to resume.

            :param url: Request path, e.g.
                ``"/v1/sessions/3f5b8d1e2a4c6b7d8e9f0a1b2c3d4e5f"``.
            :param kwargs: Request keyword arguments.
            :returns: HTTP 200 response carrying a fresh launch config.
            """
            del kwargs
            assert url == f"/v1/sessions/{session_id}"
            return httpx.Response(
                200,
                json={
                    "workspace": str(workspace),
                    "terminal_launch_args": None,
                    "model_override": None,
                    "external_session_id": None,
                },
                request=httpx.Request("GET", url),
            )

    class _FakeCodexAppServer:
        """Minimal app-server object used by ``codex_terminal_env``."""

        codex_path = "/opt/codex/bin/codex"
        codex_cli_version: tuple[int, int, int] | None = None

        async def retrust_plugin_hooks(self, review_hook_count: int | None) -> list[str]:
            return []

        def __init__(self) -> None:
            """:returns: None."""
            self.env = {"OPENAI_API_KEY": "sk-test"}
            self.codex_home = tmp_path / "codex-home"
            self.listen_url: str | None = None
            self.config_overrides: list[str] = []

        async def start(self) -> None:
            """:returns: None."""

        async def close(self) -> None:
            """:returns: None."""

    app_server = _FakeCodexAppServer()

    class _FakeDiscoveryClient:
        """App-server client for the fresh-thread discovery path."""

        def __init__(self, *, ws_url: str, client_name: str) -> None:
            """
            :param ws_url: App-server WebSocket URL.
            :param client_name: JSON-RPC client name.
            """
            self.ws_url = ws_url
            self.client_name = client_name

        async def connect(self) -> None:
            """:returns: None."""

        async def close(self) -> None:
            """:returns: None."""

    class _FakeResourceRegistry(SessionResourceRegistry):
        """Resource registry that accepts the launched terminal."""

        async def launch_auxiliary_terminal(self, **kwargs: Any) -> SessionResourceView:
            """
            Return a terminal resource view for the launch.

            :param kwargs: Launch keyword arguments.
            :returns: Terminal resource view.
            """
            return SessionResourceView(
                id="terminal_codex_main",
                type="terminal",
                session_id=kwargs["session_id"],
                name="Codex",
            )

    async def _fake_discover_thread_and_forward(**kwargs: Any) -> None:
        """
        Stand in for the fresh-session discovery forwarder.

        :param kwargs: Forwarder keyword arguments.
        :returns: None.
        """
        del kwargs

    monkeypatch.setattr(codex_app_mod, "build_codex_native_server", lambda **kwargs: app_server)
    monkeypatch.setattr(codex_app_mod, "CodexAppServerClient", _FakeDiscoveryClient)
    monkeypatch.setattr(
        runner_app_mod,
        "_codex_discover_thread_and_forward",
        _fake_discover_thread_and_forward,
    )
    monkeypatch.setattr(
        startup_config_mod,
        "resolve_harness_config",
        lambda _cfg: (None, {}),
    )
    monkeypatch.setattr(
        startup_config_mod,
        "resolve_harness_args",
        lambda _harness, args, *, cfg: list(args),
    )
    agent_spec = AgentSpec(
        spec_version=1,
        name="codex",
        executor=ExecutorSpec(
            type="omnigent",
            config={"harness": "codex-native", "model": "gpt-5-default"},
        ),
    )

    main_module_name = "omnigent.harnesses.codex_native.main"
    codex_native_pkg = sys.modules["omnigent.harnesses.codex_native"]
    original_module = sys.modules.pop(main_module_name, None)
    original_attr = codex_native_pkg.__dict__.get("main")
    try:
        await _auto_create_codex_terminal(
            session_id,
            _FakeResourceRegistry(),  # type: ignore[arg-type]
            lambda _sid, _event: None,
            agent_spec=agent_spec,
            server_client=_FreshSnapshotClient(),  # type: ignore[arg-type]
        )
        assert main_module_name in sys.modules, (
            "a fresh Codex launch must load the resume/fork module graph so a "
            "relaunch after an in-place upgrade never imports new code"
        )
    finally:
        sys.modules.pop(main_module_name, None)
        if original_module is not None:
            sys.modules[main_module_name] = original_module
        if original_attr is not None:
            codex_native_pkg.__dict__["main"] = original_attr
        else:
            codex_native_pkg.__dict__.pop("main", None)
        runner_app_mod._AUTO_CODEX_APP_SERVERS.pop(session_id, None)


def test_auto_create_codex_terminal_imports_branch_codex_native_modules_at_entry() -> None:
    """Every codex_native module the function imports loads unconditionally.

    A branch-local import can fire for the first time on a relaunch; after an
    in-place upgrade that pulls NEW files into the OLD process (ImportError
    on names the old graph lacks). A function-level import runs on the first
    launch, so the relaunch reuses modules the process already holds.

    :returns: None.
    """
    import omnigent.runner.native.orchestration as orchestration_mod

    source = Path(cast(str, orchestration_mod.__file__)).read_text()
    tree = ast.parse(source)
    fn = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "_auto_create_codex_terminal"
    )
    entry_modules: set[str] = set()
    for stmt in fn.body:
        if isinstance(stmt, ast.ImportFrom) and stmt.module:
            entry_modules.add(stmt.module)
        elif isinstance(stmt, ast.Import):
            entry_modules.update(alias.name for alias in stmt.names)
    entry_imports = {
        id(stmt) for stmt in fn.body if isinstance(stmt, (ast.Import, ast.ImportFrom))
    }
    branch_modules: set[str] = set()
    for node in ast.walk(fn):
        if id(node) in entry_imports:
            continue
        if isinstance(node, ast.ImportFrom) and node.module:
            if node.module.startswith("omnigent.harnesses.codex_native"):
                branch_modules.add(node.module)
        elif isinstance(node, ast.Import):
            branch_modules.update(
                alias.name
                for alias in node.names
                if alias.name.startswith("omnigent.harnesses.codex_native")
            )
    missing = branch_modules - entry_modules
    assert not missing, (
        "codex_native modules imported only inside branches of "
        f"_auto_create_codex_terminal: {sorted(missing)}; a relaunch after an "
        "in-place upgrade would import them into the old process for the first time"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("marker_write_fails", "login_required"),
    [
        pytest.param(False, False, id="marker-published"),
        pytest.param(True, False, id="marker-write-fails"),
        pytest.param(False, True, id="login-required"),
    ],
)
@pytest.mark.parametrize("rotated", [False, True], ids=["session-dir", "label-dir"])
async def test_auto_create_codex_terminal_starts_relay_at_session_creation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    marker_write_fails: bool,
    login_required: bool,
    rotated: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The first MCP tool list sees the relay without waiting for a notification.

    Root-cause fix for the ~30s first-turn stall: the relay (which writes
    ``tool_relay.json`` codex reads via serve-mcp) must be started when the
    session is created, into the same bridge dir codex uses, and WITHOUT
    awaiting the tools/list_changed notification. Previously the relay was
    only started on the first turn with ``await_notify=True``, which blocked
    on codex's MCP bridge ``server.json`` — a file that only appears once
    codex runs the turn — until ``post_tools_changed``'s 30s timeout.

    The app-server can list tools as soon as it starts.
    Asserts ``_auto_create_codex_terminal`` invokes the injected
    ``ensure_comment_relay`` exactly once, for this session's bridge dir,
    with ``await_notify=False``. If the call regressed to the first-turn
    path the spy would never fire here; if it regressed to
    ``await_notify=True`` the assertion on that kwarg would fail.

    A rotated session's bridge dir is its bridge id label's: the fresh-thread
    discovery, the startup timeout marker and the relay must all share it.

    :param tmp_path: Temporary directory for isolated bridge state.
    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: None.
    """
    import omnigent.harness_startup_config as startup_config_mod
    import omnigent.harnesses.codex_native.app_server as codex_app_mod
    from omnigent.runner import app as runner_app_mod
    from omnigent.runner.native import orchestration

    session_id = "de154ca6405fb8912623984a14a2b044"
    monkeypatch.setattr(codex_native_bridge, "_BRIDGE_ROOT", tmp_path / "codex-bridge")
    monkeypatch.setenv("OMNIGENT_RUNNER_WORKSPACE", str(tmp_path / "workspace"))
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://ap.example")
    monkeypatch.delenv("DATABRICKS_CONFIG_PROFILE", raising=False)
    monkeypatch.setattr("omnigent.runner._entry._make_auth_token_factory", lambda: None)
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.process_registry.reap_codex_native_processes_for_state_dir",
        lambda _bridge_dir: pytest.fail("fresh Codex launch ran stale-writer recovery"),
    )
    caplog.set_level(logging.INFO, logger="omnigent.runner.app")
    bridge_id = _ROTATED_BRIDGE_ID if rotated else session_id
    bridge_dir = codex_native_bridge.bridge_dir_for_bridge_id(bridge_id)
    session_labels: dict[str, str] = (
        {codex_native_bridge.CODEX_NATIVE_BRIDGE_ID_LABEL_KEY: bridge_id} if rotated else {}
    )

    class _SnapshotClient:
        """Fresh-session snapshot (no external thread → discovery path)."""

        async def get(
            self,
            url: str,
            *,
            timeout: float,
            params: dict[str, str] | None = None,
        ) -> httpx.Response:
            """:returns: HTTP 200 fresh-session snapshot."""
            del timeout, url, params
            return httpx.Response(
                200,
                json={
                    "workspace": str(tmp_path / "workspace"),
                    "labels": session_labels,
                    "terminal_launch_args": None,
                    "model_override": None,
                    "external_session_id": None,
                },
                request=httpx.Request("GET", f"/v1/sessions/{session_id}"),
            )

    class _FakeCodexAppServer:
        """Minimal app-server object."""

        codex_path = "/opt/codex/bin/codex"
        codex_cli_version: tuple[int, int, int] | None = None

        async def retrust_plugin_hooks(self, review_hook_count: int | None) -> list[str]:
            return []

        def __init__(self) -> None:
            """:returns: None."""
            self.env = {"OPENAI_API_KEY": "sk-test"}
            self.codex_home = tmp_path / "codex-home"
            self.listen_url: str | None = None
            # Provider/model -c overrides forwarded to the --remote TUI.
            self.config_overrides: list[str] = []

        async def start(self) -> None:
            """:returns: None."""
            tools = claude_native_bridge._read_relay_tool_specs(bridge_dir)
            assert "sys_session_get_info" in {tool["name"] for tool in tools}

        async def close(self) -> None:
            """:returns: None."""

    class _FakeDiscoveryClient:
        """No-op app-server client for the discovery path."""

        def __init__(self, *, ws_url: str, client_name: str) -> None:
            """:param ws_url: ws url. :param client_name: client name."""
            del ws_url, client_name

        async def connect(self) -> None:
            """:returns: None."""

        async def close(self) -> None:
            """:returns: None."""

    class _FakeResourceRegistry(SessionResourceRegistry):
        """Resource registry returning a fixed terminal view."""

        async def launch_auxiliary_terminal(
            self,
            *,
            session_id: str,
            terminal_name: str,
            session_key: str,
            spec: Any,
            resource_role: str | None = None,
            parent_os_env: Any = None,
        ) -> SessionResourceView:
            """:returns: A fixed terminal resource view."""
            del terminal_name, session_key, spec, resource_role
            return SessionResourceView(
                id="terminal_codex_main",
                type="terminal",
                session_id=session_id,
                name="Codex",
            )

    discover_calls: list[dict[str, Any]] = []

    async def _fake_discover(**kwargs: Any) -> None:
        """:returns: None — stands in for the discovery forwarder."""
        discover_calls.append(kwargs)

    monkeypatch.setattr(
        codex_app_mod, "build_codex_native_server", lambda **k: _FakeCodexAppServer()
    )
    monkeypatch.setattr(
        codex_app_mod,
        "resolve_native_codex_launch",
        lambda **_kwargs: codex_app_mod.NativeCodexLaunch(
            config_overrides=[],
            model="gpt-5-default",
            profile=None,
            summary="test route",
            login_required=login_required,
        ),
    )
    monkeypatch.setattr(codex_app_mod, "CodexAppServerClient", _FakeDiscoveryClient)
    monkeypatch.setattr(runner_app_mod, "_codex_discover_thread_and_forward", _fake_discover)
    monkeypatch.setattr(
        startup_config_mod,
        "resolve_harness_config",
        lambda _cfg: (None, {"codex-native": {"command": "codex-wrapper"}}),
    )
    monkeypatch.setattr(
        startup_config_mod,
        "resolve_harness_args",
        lambda _harness, args, *, cfg: list(args),
    )
    if marker_write_fails:

        def _raise_marker_write_error(_bridge_dir: Path, _timeout: float) -> None:
            raise OSError("read-only bridge directory")

        monkeypatch.setattr(
            codex_native_bridge,
            "write_bridge_startup_timeout",
            _raise_marker_write_error,
        )

    relay_calls: list[dict[str, Any]] = []
    relays: list[claude_native_bridge.ClaudeNativeToolRelay] = []

    async def _spy_ensure_relay(sid: str, **kwargs: Any) -> None:
        """Record the relay-start invocation."""
        from omnigent.runner.tool_dispatch import build_native_relay_tool_schemas

        relay_calls.append({"session_id": sid, **kwargs})
        relays.append(
            claude_native_bridge.start_tool_relay(
                bridge_dir=kwargs["explicit_bridge_dir"],
                tools=build_native_relay_tool_schemas(agent_spec),
                tool_executor=AsyncMock(return_value={}),
                loop=asyncio.get_running_loop(),
            )
        )

    agent_spec = AgentSpec(
        spec_version=1,
        name="codex",
        executor=ExecutorSpec(
            type="omnigent",
            config={"harness": "codex-native", "model": "gpt-5-default"},
        ),
    )

    try:
        await _auto_create_codex_terminal(
            session_id,
            _FakeResourceRegistry(),  # type: ignore[arg-type]
            lambda _sid, event: None,
            agent_spec=agent_spec,
            server_client=_SnapshotClient(),  # type: ignore[arg-type]
            ensure_comment_relay=_spy_ensure_relay,
        )
        await asyncio.sleep(0)
    finally:
        for relay in relays:
            relay.close()
        runner_app_mod._AUTO_CODEX_APP_SERVERS.pop(session_id, None)
        orchestration._AUTO_CODEX_BRIDGE_DIRS.pop(session_id, None)

    # Exactly one relay start, at session creation, for this session's bridge
    # dir, and non-blocking (await_notify=False) — the crux of the fix.
    assert len(relay_calls) == 1, relay_calls
    assert relay_calls[0]["session_id"] == session_id
    assert relay_calls[0]["explicit_bridge_dir"] == bridge_dir
    assert relay_calls[0]["await_notify"] is False
    assert len(discover_calls) == 1
    assert discover_calls[0]["bridge_dir"] == bridge_dir
    # A failed marker write falls the forwarder back to the legacy timeout
    # too, keeping it aligned with the executor's unextended legacy wait.
    expected_timeout = None if marker_write_fails or login_required else 120.0
    assert discover_calls[0]["thread_start_timeout_seconds"] == expected_timeout
    assert codex_native_bridge.read_bridge_startup_timeout(bridge_dir) == (
        None if marker_write_fails or login_required else 120.0
    )
    if rotated:
        # The rotated session's own id never gets a bridge directory.
        assert not codex_native_bridge.bridge_dir_for_bridge_id(session_id).exists()
    if login_required:
        assert "requires interactive login" in caplog.text
        assert "preserving the unbounded sign-in wait" in caplog.text
    else:
        assert "configured command 'codex-wrapper' gets a 120s thread-start budget" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["cancel", "ready", "rejected", "expired"])
async def test_claude_native_first_turn_not_blocked_by_cold_bridge_notify(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    outcome: str,
) -> None:
    """A cold bridge does not block dispatch, occupy a worker, or outlive cancellation."""
    from omnigent.runner import app as runner_app_mod
    from omnigent.runner.slow_io import run_slow_io
    from omnigent.util.dedicated_executor import DedicatedExecutor
    from tests._helpers.polling import poll_until_async

    notification_pool = DedicatedExecutor(max_workers=1, thread_name_prefix="test-bridge-notify")
    monkeypatch.setattr(runner_app_mod, "_BRIDGE_NOTIFICATIONS", notification_pool)
    if outcome == "expired":
        monkeypatch.setattr(claude_native_bridge, "TOOLS_CHANGED_READY_TIMEOUT_S", budget(2))
    session_id = uuid.uuid4().hex
    # claude-native pins the bridge tree under /tmp (see _ensure_secure_dir);
    # use the real per-user bridge dir like tests/runner/test_comment_relay.py
    # and rmtree it on teardown rather than redirecting _BRIDGE_ROOT.
    bridge_dir = bridge_dir_for_bridge_id(session_id)
    # start_tool_relay writes tool_relay.json INTO the bridge dir but does not
    # create it — mirror the client's prepare_bridge_dir before launch.
    prepare_bridge_dir(session_id, workspace=tmp_path)

    polling_started = threading.Event()
    worker_finished = threading.Event()
    cancellation_event: threading.Event | None = None
    notification_task: asyncio.Task[Any] | None = None
    read_json = claude_native_bridge._read_json_file
    post_tools_changed = claude_native_bridge.post_tools_changed
    connection = Mock()
    connection.getresponse.return_value.status = 503 if outcome == "rejected" else 200
    monkeypatch.setattr(claude_native_bridge, "_control_connection", lambda _: connection)

    def _observe_read(path: Path) -> dict[str, Any]:
        result = read_json(path)
        if path == bridge_dir / "server.json":
            polling_started.set()
        return result

    def _observe_notification(
        target: Path,
        *,
        cancelled: threading.Event,
        timeout_s: float = 30.0,
    ) -> None:
        nonlocal cancellation_event
        cancellation_event = cancelled
        try:
            post_tools_changed(target, cancelled=cancelled, timeout_s=timeout_s)
        finally:
            worker_finished.set()

    monkeypatch.setattr(claude_native_bridge, "_read_json_file", _observe_read)
    monkeypatch.setattr(claude_native_bridge, "post_tools_changed", _observe_notification)

    spec = AgentSpec(
        spec_version=1,
        name="claude",
        executor=ExecutorSpec(type="omnigent", config={"harness": "claude-native"}),
    )

    async def _resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        """Resolve every request to the claude-native spec under test."""
        del agent_id, session_id
        return spec

    hc = _ScriptedHarnessClient(
        [
            _sse({"type": "response.created", "response": {"id": "resp_1"}}),
            _sse({"type": "response.completed", "response": {"id": "resp_1"}}),
        ]
    )
    pm = _FakeProcessManager(hc)
    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )

    slow_release = threading.Event()
    slow_started = [threading.Event() for _ in range(4)]

    def hold_slow_worker(started: threading.Event) -> None:
        started.set()
        slow_release.wait(budget(30))

    slow_jobs = [asyncio.create_task(run_slow_io(hold_slow_worker, e)) for e in slow_started]
    try:
        await poll_until_async(lambda: all(e.is_set() for e in slow_started), timeout_s=budget(5))
        async with _runner_client(app) as client:
            resp = await client.post(
                f"/v1/sessions/{session_id}/events",
                json={
                    "type": "message",
                    "role": "user",
                    "model": "claude-agent",
                    "agent_id": "3a9725fd4de1720e83e53a632da41da8",
                    "content": [{"type": "input_text", "text": "hi"}],
                },
            )
            assert resp.status_code == 202, f"{resp.status_code} {resp.text}"

            # Observe the real readiness poll, not merely submission to the executor.
            for _ in range(300):
                if polling_started.is_set():
                    break
                await asyncio.sleep(0.01)
            assert polling_started.is_set(), "notification never reached bridge readiness polling"
            assert await asyncio.to_thread(worker_finished.wait, budget(1)), (
                "cold-bridge readiness polling occupied a notification worker"
            )
            assert await asyncio.wait_for(notification_pool.run(lambda: True), budget(1))

            # The absent bridge must not prevent the first turn reaching the harness.
            for _ in range(300):
                if hc.posted_bodies:
                    break
                await asyncio.sleep(0.01)
            assert hc.posted_bodies, (
                "claude-native first turn never reached the harness while the "
                "tools/list_changed delivery was blocked — the turn is gated on a "
                "cold-bridge notification."
            )
            assert not (bridge_dir / "server.json").exists()
            assert worker_finished.is_set()

            tasks = [
                task
                for task in asyncio.all_tasks()
                if task.get_name() == f"tools-changed:{session_id}"
            ]
            assert len(tasks) == 1
            notification_task = tasks[0]
            if outcome == "cancel":
                notification_task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await notification_task
                connection.request.assert_not_called()
            elif outcome == "expired":
                await asyncio.wait_for(notification_task, budget(4))
                connection.request.assert_not_called()
                assert not (bridge_dir / "server.json").exists()
            else:
                (bridge_dir / "server.json").write_text(
                    json.dumps({"token": "notification-token", "socket": "/unused.sock"})
                )
                await asyncio.wait_for(notification_task, budget(1))
                connection.request.assert_called_once_with(
                    "POST",
                    "/tools-changed",
                    body=b"{}",
                    headers={
                        "Authorization": "Bearer notification-token",
                        "Content-Type": "application/json",
                    },
                )
                connection.close.assert_called_once()
            assert await asyncio.to_thread(worker_finished.wait, 1.0), (
                "cancelling the notification task left its readiness worker running"
            )
    finally:
        slow_release.set()
        await asyncio.gather(*slow_jobs)
        # Release a worker after a failed assertion, without masking a broken cancel path.
        if cancellation_event is not None:
            cancellation_event.set()
        if notification_task is not None:
            notification_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await notification_task
        with contextlib.suppress(httpx.HTTPError):
            async with _runner_client(app) as cleanup_client:
                await cleanup_client.delete(f"/v1/sessions/{session_id}")
        shutil.rmtree(bridge_dir, ignore_errors=True)
        notification_pool._get_executor().shutdown(wait=True)


async def _run_antigravity_auto_create(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    session_id: str,
    snapshot: dict[str, Any],
    candidate_ports: list[int],
    pane: tuple[Path, str] | None = None,
    pane_scoped_port: int | None = None,
    pane_agy_found: bool = True,
    lsof_attributes_ports: bool = False,
    build_agy_launch_calls: list[dict[str, Any]] | None = None,
    auth_token_factory: Callable[[], str | None] | None = None,
    during_cold_start: Callable[[Any], None] | None = None,
) -> tuple[Any, list[tuple[int, str]], list[dict[str, Any]], list[tuple[str, dict[str, Any]]]]:
    """
    Drive ``_auto_create_antigravity_terminal`` with every live collaborator faked.

    No real agy is launched: ``build_agy_launch`` is stubbed to a no-op argv, the
    onboarding seed is a no-op, the resource registry records the launched spec,
    the forwarder is a counting stub, and the connect-RPC layer
    (``_candidate_agy_rpc_ports`` / ``resolve_pane_agy_rpc_port_state`` /
    ``start_cascade``) is mocked so the cold-start bootstrap runs without a socket.

    The cold-start exercises the REAL ``resolve_cold_start_agy_rpc_port`` dispatch:
    with no ``pane`` the pane is absent (``_terminal_tmux_pane`` → ``(None, None)``)
    and it falls back to the candidate scan; with a ``pane`` the pane-scoped
    resolver's 3-state result (driven by ``pane_scoped_port`` + ``pane_agy_found``)
    is consulted first.

    :param tmp_path: Temporary directory for isolated bridge state.
    :param monkeypatch: Pytest monkeypatch fixture.
    :param session_id: Session/conversation id under test.
    :param snapshot: The Omnigent session snapshot the helper should read.
    :param candidate_ports: Ports ``_candidate_agy_rpc_ports`` yields (``[]`` →
        the bootstrap never finds a candidate port).
    :param pane: ``(tmux_socket, tmux_target)`` ``_terminal_tmux_pane`` returns,
        or ``None`` (the default) → ``(None, None)`` (no local pane).
    :param pane_scoped_port: The port the pane-scoped resolver reports (``None`` →
        no port; combined with ``pane_agy_found`` to pick state 1/2/3).
    :param pane_agy_found: Whether the pane-scoped resolver found our agy in the
        pane subtree. ``True`` + a port → scoped (state 1); ``True`` + no port →
        candidate fallback (state 2); ``False`` → keep polling (state 3).
    :param build_agy_launch_calls: When provided, every kwargs dict passed to the
        stubbed ``build_agy_launch`` is appended here so a test can assert what
        the auto-create path forwards (e.g. snapshot ``terminal_launch_args`` →
        ``extra_args``).
    :param auth_token_factory: Optional runner credential source for the launch.
    :param during_cold_start: Called with the launched terminal spec while the
        cold start is in ``StartCascade``, before the pane is advertised.
    :returns: ``(bridge_state_after, start_cascade_calls, reader_calls,
        external_session_id_patch_calls)``.
    """
    import omnigent.harnesses.antigravity_native.launch as launch_mod
    import omnigent.harnesses.antigravity_native.reader as reader_mod
    import omnigent.harnesses.antigravity_native.rpc as rpc_mod
    from omnigent.harnesses.antigravity_native import bridge as bridge_mod
    from omnigent.runner import app as runner_app_mod

    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: tmp_path))
    monkeypatch.setattr(bridge_mod, "_BRIDGE_ROOT", tmp_path / "antigravity-native")
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://ap.example")
    monkeypatch.setenv("OMNIGENT_RUNNER_WORKSPACE", str(tmp_path / "workspace"))
    (tmp_path / "workspace").mkdir(parents=True, exist_ok=True)
    monkeypatch.delenv("DATABRICKS_CONFIG_PROFILE", raising=False)
    monkeypatch.setattr(
        "omnigent.runner._entry._make_auth_token_factory", lambda: auth_token_factory
    )

    # No-op the launch builder + onboarding seed so nothing tries to find agy.
    def _fake_build_agy_launch(**kwargs: Any) -> tuple[tuple[str, ...], dict[str, str]]:
        if build_agy_launch_calls is not None:
            build_agy_launch_calls.append(kwargs)
        return (("agy",), {"AGY_ENV": "1"})

    monkeypatch.setattr(launch_mod, "build_agy_launch", _fake_build_agy_launch)
    monkeypatch.setattr(bridge_mod, "ensure_agy_onboarding_complete", lambda: None)
    # Auto-create now spawns the RPC reader (NOT the transcript forwarder); stub
    # ``supervise_reader`` at its definition module (the helper imports it lazily)
    # so the test does not start a real one. The reader is wrapped in
    # ``_run_antigravity_reader``, which still opens (and, on teardown, closes) a
    # real Omnigent client around this stub — fine, since nothing posts here.
    reader_calls: list[dict[str, Any]] = []

    def _counting_reader(*args: Any, **kwargs: Any) -> Any:
        reader_calls.append(kwargs)

        async def _runner() -> None:
            await asyncio.Event().wait()

        return _runner()

    monkeypatch.setattr(reader_mod, "supervise_reader", _counting_reader)
    # The pane the runner resolves for cold-start scoping + the tmux advertise.
    # Default ``None`` → no local pane (``(None, None)``), so the cold-start uses
    # the candidate-scan fallback. A provided pane lets the test assert the
    # pane-scoped port path.
    resolved_pane = (None, None) if pane is None else pane
    monkeypatch.setattr(runner_app_mod, "_terminal_tmux_pane", lambda *_a, **_k: resolved_pane)
    # The pane-scoped resolver the REAL ``resolve_cold_start_agy_rpc_port``
    # consults first when a pane is present — returns the 3-state result.
    pane_resolution = rpc_mod.PaneAgyResolution(agy_found=pane_agy_found, port=pane_scoped_port)
    monkeypatch.setattr(
        rpc_mod, "resolve_pane_agy_rpc_port_state", lambda _sock, _tgt: pane_resolution
    )

    # Mock the connect-RPC cold-start surface. Collapse the port-poll budget +
    # backoff so the no-port case bails immediately instead of waiting the real
    # 20s (and the success case still finds its port on the first probe).
    monkeypatch.setattr(runner_app_mod, "_AGY_COLD_START_PORT_TIMEOUT_S", 0.0)

    async def _no_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr(runner_app_mod, "_agy_cold_start_poll_sleep", _no_sleep)
    monkeypatch.setattr(rpc_mod, "_candidate_agy_rpc_ports", lambda: list(candidate_ports))
    # Pinned so the cold-start's state-2 branch never reads the HOST's process
    # table: default False models restricted /proc (attribution impossible for
    # anyone), where the lone candidate really is ours.
    monkeypatch.setattr(rpc_mod, "_can_attribute_any_agy_port", lambda: lsof_attributes_ports)
    monkeypatch.setattr(
        rpc_mod,
        "get_available_models",
        lambda _port: {"models": {"ready": {"model": "ready"}}},
    )
    start_cascade_calls: list[tuple[int, str]] = []
    launched_specs: list[Any] = []

    def _fake_start_cascade(port: int, cascade_id: str, **_kwargs: Any) -> None:
        start_cascade_calls.append((port, cascade_id))
        if during_cold_start is not None:
            during_cold_start(launched_specs[0])
        # Mirror real agy: the conversation db is written into the Gemini dir of
        # whichever agy served the call. These fixtures model OUR agy answering,
        # so it lands in our bridge — which is the cold-start's ownership proof.
        convs = (
            bridge_mod.agy_gemini_dir(bridge_mod.bridge_dir_for_bridge_id(session_id))
            / "antigravity-cli"
            / "conversations"
        )
        convs.mkdir(parents=True, exist_ok=True)
        (convs / f"{cascade_id}.db").write_bytes(b"")

    monkeypatch.setattr(rpc_mod, "start_cascade", _fake_start_cascade)

    patch_calls: list[tuple[str, dict[str, Any]]] = []

    class _SnapshotServerClient:
        """Server client returning the snapshot + recording external_session_id PATCHes."""

        async def get(self, url: str, **_kwargs: Any) -> httpx.Response:
            assert url == f"/v1/sessions/{session_id}"
            return httpx.Response(200, json=snapshot, request=httpx.Request("GET", url))

        async def patch(self, url: str, *, json: dict[str, Any], **_kwargs: Any) -> httpx.Response:
            patch_calls.append((url, json))
            return httpx.Response(200, json={}, request=httpx.Request("PATCH", url))

    class _FakeResourceRegistry(SessionResourceRegistry):
        """Resource registry that records the required-terminal launch."""

        terminal_registry = None

        async def launch_required_terminal(
            self,
            session_id: str,
            terminal_name: str,
            session_key: str,
            spec: Any,
            *,
            resource_role: str | None = None,
            **_kwargs: Any,
        ) -> SessionResourceView:
            assert terminal_name == "antigravity"
            assert session_key == "main"
            assert resource_role == ANTIGRAVITY_NATIVE_TERMINAL_ROLE
            launched_specs.append(spec)
            return SessionResourceView(
                id="terminal_antigravity_main",
                type="terminal",
                session_id=session_id,
                name="Antigravity",
            )

    try:
        await _auto_create_antigravity_terminal(
            session_id,
            cast(SessionResourceRegistry, _FakeResourceRegistry()),
            lambda _sid, _event: None,
            server_client=cast(httpx.AsyncClient, _SnapshotServerClient()),
        )
        await asyncio.sleep(0)
    finally:
        await runner_app_mod._cancel_auto_forwarder_task(session_id)

    bridge_dir = bridge_mod.bridge_dir_for_bridge_id(session_id)
    return (
        bridge_mod.read_bridge_state(bridge_dir),
        start_cascade_calls,
        reader_calls,
        patch_calls,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("authenticated", [False, True])
async def test_auto_create_antigravity_cold_starts_real_conversation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    authenticated: bool,
) -> None:
    """
    A fresh runner launch cold-starts the agy conversation over RPC.

    The runner mints the cascade over ``StartCascade`` (no send-keys / no waiting
    for the TUI to lazily create it) so the executor's turn-1 has a real cascade
    id. This asserts the load-bearing integration: after the agy terminal launches
    and the connect-RPC port answers, the runner calls ``start_cascade`` with a
    runner-generated id, writes THAT real id into bridge state — NOT the
    ``agy_conv_*`` placeholder ``read_bridge_state`` would otherwise return — and
    PATCHes it onto the session as ``external_session_id`` so a later ``--resume``
    continues it.
    """
    session_id = "72a4f9222c7ac0f45ba2736b57b51f62"
    token_calls: list[str] = []

    def auth_token() -> str:
        with pytest.raises(RuntimeError, match="no running event loop"):
            asyncio.get_running_loop()
        token_calls.append("resolved")
        return "mock-reader-token"

    state, start_cascade_calls, reader_calls, patch_calls = await _run_antigravity_auto_create(
        tmp_path,
        monkeypatch,
        session_id=session_id,
        snapshot={},  # fresh: no external_session_id
        candidate_ports=[52548],
        auth_token_factory=auth_token if authenticated else None,
    )
    # start_cascade was called once, on the discovered port, with a real id.
    assert len(start_cascade_calls) == 1
    called_port, called_id = start_cascade_calls[0]
    assert called_port == 52548
    assert not bridge_mod_is_placeholder(called_id)
    # The real cold-started id is what reaches bridge state (no placeholder).
    assert state is not None
    assert state.conversation_id == called_id
    assert not bridge_mod_is_placeholder(state.conversation_id)
    # The same real id is PATCHed onto the session as external_session_id so a
    # later --resume continues agy's actual conversation (the read-path
    # replacement for the retired forwarder's _patch_external_session_id).
    assert patch_calls == []  # cold-start no longer records the phantom cascade (#2 data-loss)
    # The RPC reader spawns (it replaced the transcript forwarder).
    assert len(reader_calls) == 1
    assert token_calls == (["resolved"] if authenticated else [])


@pytest.mark.asyncio
async def test_auto_create_antigravity_forwards_launch_args_to_agy_argv(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Snapshot ``terminal_launch_args`` reach ``build_agy_launch`` as ``extra_args``.

    This is the seam the server-derived bypass flag rides: a named
    antigravity-native sub-agent with ``permission_mode: bypassPermissions``
    persists ``["--dangerously-skip-permissions"]`` on the session, and the
    runner's auto-create must forward it verbatim into the agy argv (with the
    web-attended stance kept: ``permission_mode=None`` / ``headless=False`` so
    bypass comes ONLY from the pass-through args). A failure means the derived
    flag is dropped and the worker parks on approval cards.
    """
    launch_calls: list[dict[str, Any]] = []
    await _run_antigravity_auto_create(
        tmp_path,
        monkeypatch,
        session_id="82b5f9222c7ac0f45ba2736b57b51f77",
        snapshot={"terminal_launch_args": ["--dangerously-skip-permissions"]},
        candidate_ports=[52549],
        build_agy_launch_calls=launch_calls,
    )
    assert len(launch_calls) == 1
    call = launch_calls[0]
    assert call["extra_args"] == ("--dangerously-skip-permissions",)
    # Bypass must come only from the pass-through args on this attended path.
    assert call["permission_mode"] is None
    assert call["headless"] is False


@pytest.mark.asyncio
async def test_auto_create_antigravity_runs_configured_command(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A web launch runs the host's ``harness.antigravity-native.command``."""
    (tmp_path / "config.yaml").write_text(
        "harness:\n  antigravity-native:\n    command: agy-wrapper\n", encoding="utf-8"
    )
    specs: list[Any] = []
    await _run_antigravity_auto_create(
        tmp_path,
        monkeypatch,
        session_id="a2b5f9222c7ac0f45ba2736b57b51f99",
        snapshot={},
        candidate_ports=[52550],
        during_cold_start=specs.append,
    )
    assert [spec.command for spec in specs] == ["agy-wrapper"]


@pytest.mark.asyncio
@pytest.mark.parametrize("authenticated", [False, True])
async def test_auto_create_kimi_forwards_launch_args_to_kimi_argv(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    authenticated: bool,
) -> None:
    """
    Snapshot ``terminal_launch_args`` reach the launched kimi argv.

    This is the seam the server-derived ``--yolo`` rides: a named kimi-native
    sub-agent with ``yolo: true`` persists ``["--yolo"]`` on the session, and
    the runner's auto-create must append it verbatim to the bare ``kimi`` TUI
    command. A failure means the derived flag is dropped, the worker launches
    as plain ``kimi``, and every risky tool call parks on an approval prompt
    no headless pane can answer.
    """
    import omnigent.harnesses.kimi_native.credentials as kimi_creds_mod
    import omnigent.harnesses.kimi_native.forwarder as kimi_fwd_mod
    import omnigent.harnesses.kimi_native.main as kimi_mod
    from omnigent.harnesses.kimi_native import bridge as kimi_bridge_mod
    from omnigent.runner import app as runner_app_mod
    from omnigent.runner.app import _auto_create_kimi_terminal
    from omnigent.runner.resource_registry import KIMI_NATIVE_TERMINAL_ROLE

    session_id = "92c6f9222c7ac0f45ba2736b57b51f88"
    workspace = tmp_path / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(kimi_bridge_mod, "_BRIDGE_ROOT", tmp_path / "kimi-native")
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://ap.example")
    loop = asyncio.get_running_loop()
    auth_started = asyncio.Event()
    auth_release = threading.Event()
    loop_progressed: list[bool] = []

    def auth_factory() -> str:
        loop.call_soon_threadsafe(auth_started.set)
        loop_progressed.append(auth_release.wait(timeout=1.0))
        return "mock-hook-token"

    monkeypatch.setattr(
        "omnigent.runner._entry._make_auth_token_factory",
        lambda: auth_factory if authenticated else None,
    )
    monkeypatch.setattr(kimi_mod, "resolve_kimi_executable", lambda: "/fake/bin/kimi")
    # Keep the session-home build off the user's real kimi config.
    monkeypatch.setattr(
        kimi_creds_mod,
        "build_kimi_session_home",
        lambda session_home, **_kwargs: {"KIMI_CODE_HOME": str(session_home)},
    )

    async def _sleeping_forwarder(**_kwargs: Any) -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(kimi_fwd_mod, "supervise_kimi_forwarder", _sleeping_forwarder)

    snapshot = {"workspace": str(workspace), "terminal_launch_args": ["--yolo"]}

    class _SnapshotServerClient:
        """Server client returning the persisted session snapshot."""

        async def get(self, url: str, **_kwargs: Any) -> httpx.Response:
            assert url == f"/v1/sessions/{session_id}"
            return httpx.Response(200, json=snapshot, request=httpx.Request("GET", url))

    launched_specs: list[Any] = []

    class _FakeResourceRegistry(SessionResourceRegistry):
        """Resource registry that records the required-terminal launch spec."""

        terminal_registry = None

        async def launch_required_terminal(
            self,
            session_id: str,
            terminal_name: str,
            session_key: str,
            spec: Any,
            *,
            resource_role: str | None = None,
            **_kwargs: Any,
        ) -> SessionResourceView:
            assert terminal_name == "kimi"
            assert session_key == "main"
            assert resource_role == KIMI_NATIVE_TERMINAL_ROLE
            launched_specs.append(spec)
            return SessionResourceView(
                id="terminal_kimi_main",
                type="terminal",
                session_id=session_id,
                name="Kimi",
            )

    task = asyncio.create_task(
        _auto_create_kimi_terminal(
            session_id,
            cast(SessionResourceRegistry, _FakeResourceRegistry()),
            lambda _sid, _event: None,
            server_client=cast(httpx.AsyncClient, _SnapshotServerClient()),
        )
    )
    try:
        if authenticated:
            await asyncio.wait_for(auth_started.wait(), timeout=2.0)
        auth_release.set()
        await task
        await asyncio.sleep(0)
    finally:
        auth_release.set()
        await asyncio.gather(task, return_exceptions=True)
        await runner_app_mod._cancel_auto_forwarder_task(session_id)

    assert loop_progressed == ([True] if authenticated else [])
    hook_config = kimi_bridge_mod.read_hook_config(
        kimi_bridge_mod.bridge_dir_for_session_id(session_id)
    )
    headers = hook_config["ap_auth_headers"]
    assert isinstance(headers, dict)
    assert headers.get("Authorization") == ("Bearer mock-hook-token" if authenticated else None)
    assert len(launched_specs) == 1
    spec = launched_specs[0]
    # Bare ``kimi`` plus the persisted pass-through args, verbatim.
    assert spec.command == "/fake/bin/kimi"
    assert spec.args == ["--yolo"]


def _kimi_launch_fakes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    session_id: str,
    snapshot: dict[str, Any],
) -> tuple[httpx.AsyncClient, SessionResourceRegistry, list[Any]]:
    """Fakes for driving ``_auto_create_kimi_terminal`` up to its launch spec.

    Returns a server client serving *snapshot*, a registry recording each
    launched spec, and that spec list. The session home build and forwarder
    are stubbed, and the user's global Kimi home is an empty temp dir.
    """
    import omnigent.harnesses.kimi_native.credentials as kimi_creds_mod
    import omnigent.harnesses.kimi_native.forwarder as kimi_fwd_mod
    import omnigent.harnesses.kimi_native.main as kimi_mod
    from omnigent.harnesses.kimi_native import bridge as kimi_bridge_mod
    from omnigent.runner.resource_registry import KIMI_NATIVE_TERMINAL_ROLE

    monkeypatch.setattr(kimi_bridge_mod, "_BRIDGE_ROOT", tmp_path / "kimi-native")
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://ap.example")
    monkeypatch.setenv("KIMI_CODE_HOME", str(tmp_path / "user-kimi-home"))
    monkeypatch.setattr(kimi_mod, "resolve_kimi_executable", lambda: "/fake/bin/kimi")
    # Keep the session-home build off the user's real kimi config.
    monkeypatch.setattr(
        kimi_creds_mod,
        "build_kimi_session_home",
        lambda session_home, **_kwargs: {"KIMI_CODE_HOME": str(session_home)},
    )

    async def _sleeping_forwarder(**_kwargs: Any) -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(kimi_fwd_mod, "supervise_kimi_forwarder", _sleeping_forwarder)

    class _SnapshotServerClient:
        """Server client returning the persisted session snapshot."""

        async def get(self, url: str, **_kwargs: Any) -> httpx.Response:
            assert url == f"/v1/sessions/{session_id}"
            return httpx.Response(200, json=snapshot, request=httpx.Request("GET", url))

    launched_specs: list[Any] = []

    class _FakeResourceRegistry(SessionResourceRegistry):
        """Resource registry that records the required-terminal launch spec."""

        terminal_registry = None

        async def launch_required_terminal(
            self,
            session_id: str,
            terminal_name: str,
            session_key: str,
            spec: Any,
            *,
            resource_role: str | None = None,
            **_kwargs: Any,
        ) -> SessionResourceView:
            assert terminal_name == "kimi"
            assert session_key == "main"
            assert resource_role == KIMI_NATIVE_TERMINAL_ROLE
            launched_specs.append(spec)
            return SessionResourceView(
                id="terminal_kimi_main",
                type="terminal",
                session_id=session_id,
                name="Kimi",
            )

    return (
        cast(httpx.AsyncClient, _SnapshotServerClient()),
        cast(SessionResourceRegistry, _FakeResourceRegistry()),
        launched_specs,
    )


_KIMI_RESUME_SESSION = "session_3f2b8c1e-4d5a-4b6c-8d7e-9f0a1b2c3d4e"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("prior", "launch_args", "expected_args"),
    [
        ("none", ["--yolo"], ["-m", "kimi-alias", "--yolo"]),
        ("valid", ["--yolo"], ["-S", _KIMI_RESUME_SESSION, "-m", "kimi-alias", "--yolo"]),
        ("valid", ["--model=user-alias"], ["-S", _KIMI_RESUME_SESSION, "--model=user-alias"]),
        ("other-workspace", ["--yolo"], ["-m", "kimi-alias", "--yolo"]),
        ("valid", ["-c"], ["-m", "kimi-alias", "-c"]),
        ("valid", ["--agent", "custom"], ["-m", "kimi-alias", "--agent", "custom"]),
    ],
)
async def test_auto_create_kimi_resumes_prior_session_and_pins_model(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    prior: str,
    launch_args: list[str],
    expected_args: list[str],
) -> None:
    """
    A recreated kimi terminal resumes its prior private session and pins the model.

    ``model_override`` rides as ``-m`` unless the pass-through args pin one. A
    prior forwarder state naming a valid private session relaunches with
    ``-S <id>`` and keeps the delivered cursor; an invalid one, or a user
    session/agent selector, launches fresh and clears that cursor. Every launch
    writes the startup instructions into the session's private ``SYSTEM.md``.
    """
    from omnigent.harnesses.kimi_native import bridge as kimi_bridge_mod
    from omnigent.harnesses.kimi_native.forwarder import _ForwardState, _read_state, _write_state
    from omnigent.runner import app as runner_app_mod
    from omnigent.runner.app import _auto_create_kimi_terminal
    from omnigent.runtime.prompt import build_native_startup_instructions

    session_id = "a3d7f9222c7ac0f45ba2736b57b51f99"
    workspace = tmp_path / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    snapshot = {
        "workspace": str(workspace),
        "terminal_launch_args": launch_args,
        "model_override": "kimi-alias",
    }
    server_client, registry, launched_specs = _kimi_launch_fakes(
        tmp_path, monkeypatch, session_id=session_id, snapshot=snapshot
    )
    monkeypatch.setattr("omnigent.runner._entry._make_auth_token_factory", lambda: None)
    bridge_dir = kimi_bridge_mod.bridge_dir_for_session_id(session_id)
    if prior != "none":
        session_dir = (
            bridge_dir / "kimi-code-home" / "sessions" / "wd_workspace_0123456789ab"
        ) / _KIMI_RESUME_SESSION
        wire = session_dir / "agents" / "main" / "wire.jsonl"
        wire.parent.mkdir(parents=True)
        wire.write_text('{"type": "metadata"}\n', encoding="utf-8")
        work_dir = str(tmp_path) if prior == "other-workspace" else os.path.realpath(workspace)
        (bridge_dir / "kimi-code-home" / "session_index.jsonl").write_text(
            json.dumps({"sessionDir": str(session_dir), "workDir": work_dir}) + "\n",
            encoding="utf-8",
        )
        _write_state(
            bridge_dir,
            _ForwardState(wire_path=str(wire), last_line=1, offset=wire.stat().st_size),
        )

    try:
        await _auto_create_kimi_terminal(
            session_id,
            registry,
            lambda _sid, _event: None,
            server_client=server_client,
        )
    finally:
        await runner_app_mod._cancel_auto_forwarder_task(session_id)

    assert [spec.args for spec in launched_specs] == [expected_args]
    system_prompt = (bridge_dir / "kimi-code-home" / "SYSTEM.md").read_text(encoding="utf-8")
    assert system_prompt == "${base_prompt}\n\n" + build_native_startup_instructions(None) + "\n"
    state = _read_state(bridge_dir)
    if "-S" in expected_args:
        assert state is not None
        assert (state.last_line, state.replay_floor_line) == (1, 1)
    else:
        assert state is None


@pytest.mark.asyncio
async def test_auto_create_antigravity_cold_start_scopes_to_pane_agy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    With several agy candidates, cold-start binds THIS session's pane agy.

    The cross-bind fix: on a host running several agy instances (sub-agent
    fan-out / shared runner), ``StartCascade`` must target the agy actually
    running under this session's tmux pane — NOT the lowest Heartbeat-answering
    candidate, which could be a FOREIGN agy and permanently cross-bind the
    session. With a resolvable pane the cold-start uses the pane-scoped port
    (61000) even though a lower foreign candidate (52548) exists.
    """
    session_id = "4130b87cea0f50aab661215a1c220d2a"
    state, start_cascade_calls, _reader_calls, patch_calls = await _run_antigravity_auto_create(
        tmp_path,
        monkeypatch,
        session_id=session_id,
        snapshot={},
        # Several agy ports on the host; 52548 is the lowest (a FOREIGN agy).
        candidate_ports=[52548, 61000],
        # This session's pane resolves to a DIFFERENT (higher) agy's port.
        pane=(tmp_path / "agy.sock", "main"),
        pane_scoped_port=61000,
    )
    # StartCascade fired on the PANE-SCOPED port, NOT candidates[0] (52548).
    assert len(start_cascade_calls) == 1
    called_port, called_id = start_cascade_calls[0]
    assert called_port == 61000
    assert not bridge_mod_is_placeholder(called_id)
    assert state is not None
    assert state.conversation_id == called_id
    assert patch_calls == []  # cold-start no longer records the phantom cascade (#2 data-loss)


@pytest.mark.asyncio
async def test_auto_create_antigravity_records_trust_answered_during_cold_start(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A trust answer given in the Terminal while agy cold-starts carries to later sessions.

    The terminal is attachable, and its watcher probing, seconds before the cold start
    ends and the pane is advertised.
    """
    from omnigent.harnesses.antigravity_native import bridge as bridge_mod
    from omnigent.inner.terminal import TerminalInstance

    session_id = "5d0b6f1e2a3c4b5d8e9f0a1b2c3d4e5f"
    workspace = tmp_path / "workspace"
    real_home = tmp_path / "real-home"
    real_home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: real_home))
    monkeypatch.setattr(bridge_mod, "_pane_identity", lambda *_args: ("4242", str(workspace)))

    def _isolated_settings(bridge_dir: Path) -> Path:
        return bridge_mod.agy_gemini_dir(bridge_dir) / "antigravity-cli" / "settings.json"

    def _answer_trust_in_the_terminal(spec: Any) -> None:
        """The watcher sees agy's trust menu, the user answers Yes, then the composer shows."""
        watched = TerminalInstance(
            name="antigravity",
            session_key="main",
            socket_path=tmp_path / "agy.sock",
            private_dir=tmp_path / "terminal",
            command=spec.command,
            args=list(spec.args),
        )
        watched._remember_pane_snapshot(
            "Do you trust the contents of this project?\n> Yes, I trust this folder\n  No, exit\n"
        )
        assert bridge_mod.native_input_ready(session_id, watched) is False
        settings = _isolated_settings(bridge_mod.bridge_dir_for_bridge_id(session_id))
        data = json.loads(settings.read_text(encoding="utf-8"))
        data.setdefault("trustedWorkspaces", []).append(str(workspace))
        settings.write_text(json.dumps(data), encoding="utf-8")
        watched._remember_pane_snapshot(f"{'─' * 60}\n>\n{'─' * 60}\n? for shortcuts")
        assert bridge_mod.native_input_ready(session_id, watched) is True

    await _run_antigravity_auto_create(
        tmp_path,
        monkeypatch,
        session_id=session_id,
        snapshot={},
        candidate_ports=[61000],
        pane=(tmp_path / "agy.sock", "main"),
        pane_scoped_port=61000,
        during_cold_start=_answer_trust_in_the_terminal,
    )

    assert bridge_mod.read_tmux_info(bridge_mod.bridge_dir_for_bridge_id(session_id)) is not None
    later = bridge_mod.prepare_bridge_dir("bridge_later")
    bridge_mod.seed_isolated_agy_home(later)
    later_settings = json.loads(_isolated_settings(later).read_text(encoding="utf-8"))
    assert later_settings["trustedWorkspaces"] == [str(workspace)]


@pytest.mark.asyncio
async def test_auto_create_antigravity_cold_start_falls_back_when_no_pane(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    No local pane (remote runner) → cold-start uses the lowest candidate port.

    Preserves the current behavior on single-agy hosts and remote runners: when
    ``_terminal_tmux_pane`` yields no socket/target the pane cannot be scoped, so
    the cold-start falls back to ``_candidate_agy_rpc_ports()[0]``.
    """
    session_id = "dd3b597d06f41a0914a65689398c6047"
    state, start_cascade_calls, _reader_calls, patch_calls = await _run_antigravity_auto_create(
        tmp_path,
        monkeypatch,
        session_id=session_id,
        snapshot={},
        candidate_ports=[52548, 61000],
        pane=None,  # remote runner / no local pane
        pane_scoped_port=99999,  # must be ignored — there is no pane to scope to
    )
    assert len(start_cascade_calls) == 1
    called_port, _called_id = start_cascade_calls[0]
    assert called_port == 52548  # the lowest candidate, NOT the (ignored) pane port
    assert state is not None
    assert patch_calls == []  # cold-start no longer records the phantom cascade (#2 data-loss)


@pytest.mark.asyncio
async def test_auto_create_antigravity_cold_start_waits_when_pane_agy_absent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Pane present, our agy NOT up yet, FOREIGN candidate present → no cold-start.

    The cross-bind guard: with a local pane whose agy has not appeared yet
    (``agy_found=False``) and a foreign agy as the only candidate, the cold-start
    must NOT bind the foreign candidate — it keeps polling until its (collapsed)
    deadline, leaving the placeholder for the reader to bind later. No
    ``StartCascade``, no ``external_session_id`` PATCH.
    """
    session_id = "b4741a5530a1e4f6de788ecc6bf2ed16"
    state, start_cascade_calls, _reader_calls, patch_calls = await _run_antigravity_auto_create(
        tmp_path,
        monkeypatch,
        session_id=session_id,
        snapshot={},
        candidate_ports=[52548],  # a FOREIGN agy is the only candidate
        pane=(tmp_path / "agy.sock", "main"),
        pane_agy_found=False,  # our agy not exec'd into the pane yet
        pane_scoped_port=None,
    )
    # Never cold-started onto the foreign candidate; placeholder stands.
    assert start_cascade_calls == []
    assert patch_calls == []
    assert state is not None
    assert bridge_mod_is_placeholder(state.conversation_id)


@pytest.mark.asyncio
async def test_auto_create_antigravity_cold_start_falls_back_when_port_unattributable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Pane present, our agy found, port not lsof-attributable → candidate fallback.

    The restricted-/proc one-agy-per-pod case: our agy IS up in the pane
    (``agy_found=True``) but lsof cannot attribute its listener, so the scoped
    port is ``None``. Since agy exists here, the lone candidate is ours and the
    candidate fallback is safe.
    """
    session_id = "09ac5119b8cc54502810b565d8206821"
    state, start_cascade_calls, _reader_calls, patch_calls = await _run_antigravity_auto_create(
        tmp_path,
        monkeypatch,
        session_id=session_id,
        snapshot={},
        candidate_ports=[52548],  # one-agy-per-pod → the lone candidate is ours
        pane=(tmp_path / "agy.sock", "main"),
        pane_agy_found=True,  # our agy IS up...
        pane_scoped_port=None,  # ...but its port is not lsof-attributable
    )
    assert len(start_cascade_calls) == 1
    assert start_cascade_calls[0][0] == 52548  # safe candidate fallback
    assert state is not None
    assert patch_calls == []  # cold-start no longer records the phantom cascade (#2 data-loss)


@pytest.mark.asyncio
async def test_auto_create_antigravity_cold_start_waits_out_our_agy_boot_window(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pane agy present but not listening yet, on a host with ANOTHER live agy.

    The real-world race: the cold-start fires ~250ms after tmux exec-s agy, so
    agy IS in the pane subtree (``agy_found=True``) but has not bound its
    connect-RPC listener. lsof works fine here — it attributes a port for an
    OLDER agy (52548) — so the missing port means still-booting, not
    unattributable.

    Binding 52548 would StartCascade inside that other session's agy: the reader
    then adopts ITS active cascade, so the user's new chat mirrors an existing
    conversation while their own agy is orphaned. The cold-start must instead
    time out and leave the placeholder for the reader to resolve.
    """
    session_id = "0c1e4c0f6a3b45a2b19d0e6d5c4b3a29"
    state, start_cascade_calls, _reader_calls, patch_calls = await _run_antigravity_auto_create(
        tmp_path,
        monkeypatch,
        session_id=session_id,
        snapshot={},
        candidate_ports=[52548],  # a FOREIGN agy, the only one listening
        pane=(tmp_path / "agy.sock", "main"),
        pane_agy_found=True,  # our agy is exec-ed...
        pane_scoped_port=None,  # ...but has not bound its port yet
        lsof_attributes_ports=True,  # lsof works here → still-booting, not restricted
    )
    assert start_cascade_calls == [], "must not StartCascade onto a foreign agy"
    assert patch_calls == []
    assert state is not None
    assert bridge_mod_is_placeholder(state.conversation_id), (
        "the placeholder must survive so the reader binds our own agy's conversation"
    )


@pytest.mark.asyncio
async def test_auto_create_antigravity_resume_skips_cold_start(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A resume launch does NOT cold-start — the conversation already exists.

    On resume the snapshot carries agy's real ``external_session_id`` (persisted
    by a prior run), so the conversation already exists and ``StartCascade`` must
    not be issued (it would create a second, empty one). Bridge state keeps the
    resume id verbatim, and — since no cold-start runs — no ``external_session_id``
    PATCH is issued (it already holds the resume id).
    """
    session_id = "ac8a43ec8a770428cdb9eb718114efc5"
    resume_id = "68caaeac-2eaf-4e2c-9b95-721b022f4903"
    state, start_cascade_calls, _reader_calls, patch_calls = await _run_antigravity_auto_create(
        tmp_path,
        monkeypatch,
        session_id=session_id,
        snapshot={"external_session_id": resume_id},
        candidate_ports=[52548],
    )
    assert start_cascade_calls == []
    assert state is not None
    assert state.conversation_id == resume_id
    assert patch_calls == []


@pytest.mark.asyncio
async def test_cold_start_agy_conversation_returns_early_on_real_id_in_bridge_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    The runner cold-start refuses to run when bridge state already holds a real id.

    Defense-in-depth mirroring the CLI cold-start (``antigravity_native.py``): the
    caller only invokes this on a fresh launch (``if not resume:``), but if bridge
    state already names a NON-placeholder conversation id, cold-starting would
    create a second empty conversation and clobber the real id. The guard must
    early-return BEFORE probing for a port or calling ``StartCascade`` — so even a
    future caller that forgets the resume gate cannot cold-start over a real id.
    """
    import omnigent.harnesses.antigravity_native.rpc as rpc_mod
    from omnigent.harnesses.antigravity_native import bridge as bridge_mod
    from omnigent.runner import app as runner_app_mod

    monkeypatch.setattr(bridge_mod, "_BRIDGE_ROOT", tmp_path / "antigravity-native")
    session_id = "0f44894f77886259ee71e892a9e2afd7"
    real_id = "68caaeac-2eaf-4e2c-9b95-721b022f4903"  # NOT an agy_conv_* placeholder
    assert not bridge_mod.is_placeholder_conversation_id(real_id)

    bridge_dir = bridge_mod.prepare_bridge_dir(session_id)
    bridge_mod.write_bridge_state(
        bridge_dir,
        bridge_mod.AntigravityNativeBridgeState(
            session_id=session_id,
            conversation_id=real_id,
        ),
    )

    # The cold-start must touch NEITHER the port-scan NOR StartCascade.
    def _no_ports() -> list[int]:
        raise AssertionError("cold-start must not probe for a port when the id is real")

    start_cascade_calls: list[tuple[int, str]] = []

    def _fake_start_cascade(port: int, cascade_id: str, **_kwargs: Any) -> None:
        start_cascade_calls.append((port, cascade_id))

    monkeypatch.setattr(rpc_mod, "_candidate_agy_rpc_ports", _no_ports)
    monkeypatch.setattr(rpc_mod, "start_cascade", _fake_start_cascade)

    patch_calls: list[tuple[str, dict[str, Any]]] = []

    class _RecordingServerClient:
        async def patch(self, url: str, *, json: dict[str, Any], **_kwargs: Any) -> httpx.Response:
            patch_calls.append((url, json))
            return httpx.Response(200, json={}, request=httpx.Request("PATCH", url))

    result = await runner_app_mod._cold_start_agy_conversation(
        bridge_dir,
        session_id,
        server_client=cast(httpx.AsyncClient, _RecordingServerClient()),
    )

    # Returns the existing real id, and never cold-started or re-PATCHed.
    assert result == real_id
    assert start_cascade_calls == []
    assert patch_calls == []
    # Bridge state is untouched (still the real id, not a fresh cold-start id).
    state = bridge_mod.read_bridge_state(bridge_dir)
    assert state is not None
    assert state.conversation_id == real_id


@pytest.mark.asyncio
async def test_cold_start_agy_conversation_waits_for_model_readiness(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """StartCascade runs only after models appear and the settling delay passes."""
    import omnigent.harnesses.antigravity_native.rpc as rpc_mod
    from omnigent.harnesses.antigravity_native import bridge as bridge_mod
    from omnigent.runner.native import orchestration as runner_app_mod

    monkeypatch.setattr(bridge_mod, "_BRIDGE_ROOT", tmp_path / "antigravity-native")
    session_id = "158889f76b7143cd97d1c564db115235"
    bridge_dir = bridge_mod.prepare_bridge_dir(session_id)
    bridge_mod.write_bridge_state(
        bridge_dir,
        bridge_mod.AntigravityNativeBridgeState(
            session_id=session_id,
            conversation_id=f"agy_conv_{'a' * 32}",
        ),
    )

    convs = bridge_mod.agy_gemini_dir(bridge_dir) / "antigravity-cli" / "conversations"
    convs.mkdir(parents=True, exist_ok=True)

    events: list[tuple[str, object]] = []
    catalogs = iter(
        [
            {},
            {"models": {}},
            {"models": {"gemini": {"model": "MODEL_GEMINI"}}},
        ]
    )
    monkeypatch.setattr(
        rpc_mod,
        "resolve_cold_start_agy_rpc_port",
        lambda *_args: 52548,
    )

    def _models(port: int) -> dict[str, object]:
        events.append(("models", port))
        return next(catalogs)

    monkeypatch.setattr(rpc_mod, "get_available_models", _models)

    def _start(port: int, cascade_id: str) -> None:
        events.append(("start", (port, cascade_id)))
        # Mirror real agy: the conversation db lands in the Gemini dir of the agy
        # that served the call, which is the cold-start's ownership proof.
        (convs / f"{cascade_id}.db").write_bytes(b"")

    monkeypatch.setattr(rpc_mod, "start_cascade", _start)

    async def _sleep(seconds: float) -> None:
        events.append(("sleep", seconds))

    monkeypatch.setattr(runner_app_mod, "_agy_cold_start_poll_sleep", _sleep)

    result = await runner_app_mod._cold_start_agy_conversation(
        bridge_dir,
        session_id,
        timeout_s=1.0,
    )

    assert result is not None
    assert events[:-1] == [
        ("models", 52548),
        ("sleep", runner_app_mod._AGY_COLD_START_PORT_POLL_INTERVAL_S),
        ("models", 52548),
        ("sleep", runner_app_mod._AGY_COLD_START_PORT_POLL_INTERVAL_S),
        ("models", 52548),
        ("sleep", 4.0),
    ]
    assert events[-1] == ("start", (52548, result))


@pytest.mark.asyncio
async def test_cold_start_agy_conversation_model_timeout_keeps_placeholder(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A bound RPC port without models never receives StartCascade."""
    import omnigent.harnesses.antigravity_native.rpc as rpc_mod
    from omnigent.harnesses.antigravity_native import bridge as bridge_mod
    from omnigent.runner.native import orchestration as runner_app_mod

    monkeypatch.setattr(bridge_mod, "_BRIDGE_ROOT", tmp_path / "antigravity-native")
    session_id = "4908a3a50e4c4323a3f0183013ea79ba"
    bridge_dir = bridge_mod.prepare_bridge_dir(session_id)
    placeholder = f"agy_conv_{'b' * 32}"
    bridge_mod.write_bridge_state(
        bridge_dir,
        bridge_mod.AntigravityNativeBridgeState(
            session_id=session_id,
            conversation_id=placeholder,
        ),
    )
    monkeypatch.setattr(
        rpc_mod,
        "resolve_cold_start_agy_rpc_port",
        lambda *_args: 52548,
    )
    monkeypatch.setattr(rpc_mod, "get_available_models", lambda _port: {"models": {}})

    def _unexpected_start(_port: int, _cascade_id: str) -> None:
        raise AssertionError("StartCascade must wait for a non-empty model catalog")

    monkeypatch.setattr(rpc_mod, "start_cascade", _unexpected_start)

    result = await runner_app_mod._cold_start_agy_conversation(
        bridge_dir,
        session_id,
        timeout_s=0.0,
    )

    assert result is None
    state = bridge_mod.read_bridge_state(bridge_dir)
    assert state is not None
    assert state.conversation_id == placeholder


@pytest.mark.asyncio
async def test_auto_create_antigravity_cold_start_port_timeout_keeps_placeholder(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    When no connect-RPC port answers, the cold-start is best-effort: the launch
    still completes and leaves the placeholder id for the reader to bind.

    The cold-start must NOT abort the launch (which would leave a registered
    terminal with no reader, never self-healing). With no port, ``start_cascade``
    is never called, bridge state retains the ``agy_conv_*`` placeholder, and no
    ``external_session_id`` PATCH is issued (there is no real id to record).
    """
    session_id = "3d781eaf3cbda148c8f3212c7c21ea04"
    state, start_cascade_calls, reader_calls, patch_calls = await _run_antigravity_auto_create(
        tmp_path,
        monkeypatch,
        session_id=session_id,
        snapshot={},
        candidate_ports=[],  # port never comes up within the bounded poll
    )
    assert start_cascade_calls == []
    assert state is not None
    assert bridge_mod_is_placeholder(state.conversation_id)
    assert patch_calls == []
    # The RPC reader still spawns regardless of the cold-start outcome.
    assert len(reader_calls) == 1


@pytest.mark.asyncio
async def test_auto_create_antigravity_wires_reader_task_and_interaction_bridge(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Auto-create spawns the RPC reader task and wires its interaction bridge.

    Asserts the Task 11b integration linchpin end-to-end against fakes:

    * the background task is the ``antigravity-reader-{session_id}`` reader (NOT
      the transcript forwarder), registered in the single-instance task slot;
    * the reader is wired with an ``on_pending_interaction`` that, when a WAITING
      interaction is handed to it, POSTs the Task 9 antigravity-elicitation hook
      with ``{elicitation_id, params}``, then — on the human verdict — delivers
      the answer to agy via ``handle_user_interaction`` (the bridge default).
    """
    import omnigent.harnesses.antigravity_native.launch as launch_mod
    import omnigent.harnesses.antigravity_native.reader as reader_mod
    import omnigent.harnesses.antigravity_native.rpc as rpc_mod
    from omnigent.harnesses.antigravity_native import bridge as bridge_mod
    from omnigent.harnesses.antigravity_native import interactions as interactions_mod
    from omnigent.harnesses.antigravity_native.interactions import agy_elicitation_id
    from omnigent.harnesses.antigravity_native.steps import pending_interaction
    from omnigent.runner import app as runner_app_mod

    session_id = "b68c3f1da613f48fb4126e965ab594a3"
    monkeypatch.setattr(bridge_mod, "_BRIDGE_ROOT", tmp_path / "antigravity-native")
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://ap.example")
    monkeypatch.setenv("OMNIGENT_RUNNER_WORKSPACE", str(tmp_path / "workspace"))
    (tmp_path / "workspace").mkdir(parents=True, exist_ok=True)
    monkeypatch.delenv("DATABRICKS_CONFIG_PROFILE", raising=False)
    monkeypatch.setattr("omnigent.runner._entry._make_auth_token_factory", lambda: None)
    monkeypatch.setattr(
        launch_mod, "build_agy_launch", lambda **_kwargs: (("agy",), {"AGY_ENV": "1"})
    )
    monkeypatch.setattr(bridge_mod, "ensure_agy_onboarding_complete", lambda: None)
    monkeypatch.setattr(runner_app_mod, "_terminal_tmux_pane", lambda *_a, **_k: (None, None))
    # Skip the 11a cold-start network work (resume launch → no StartCascade).
    resume_id = "efb134b2-d69f-43de-bb54-c9ece346d8a3"
    monkeypatch.setattr(rpc_mod, "_candidate_agy_rpc_ports", list)

    # Capture the reader's wiring (client + on_pending_interaction) and park so the
    # owning ``_run_antigravity_reader`` keeps its client open while we drive the
    # callback. ``supervise_reader`` is patched at its definition module (the
    # helper imports it lazily).
    captured: dict[str, Any] = {}
    wired = asyncio.Event()

    def _capturing_reader(*_args: Any, **kwargs: Any) -> Any:
        captured.update(kwargs)
        wired.set()

        async def _runner() -> None:
            await asyncio.Event().wait()

        return _runner()

    monkeypatch.setattr(reader_mod, "supervise_reader", _capturing_reader)

    # Control the reader's Omnigent client transport: record the elicitation hook
    # POST and return the human's ACCEPT verdict as an ElicitationResult body.
    hook_posts: list[tuple[str, dict[str, Any]]] = []

    def _handle(request: httpx.Request) -> httpx.Response:
        hook_posts.append((request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={"action": "accept", "content": {}})

    real_async_client = httpx.AsyncClient

    def _mock_client(**kwargs: Any) -> httpx.AsyncClient:
        kwargs.pop("transport", None)
        return real_async_client(transport=httpx.MockTransport(_handle), **kwargs)

    # ``_run_antigravity_reader`` builds its client via ``httpx.AsyncClient``; patch
    # the httpx module itself (the reader is the only AsyncClient built on this
    # auto-create path — the snapshot client is a hand-rolled fake) so its POSTs hit
    # the MockTransport above instead of the network.
    monkeypatch.setattr(httpx, "AsyncClient", _mock_client)

    # The WAITING (permission) step the bridge re-reads at delivery time, and the
    # ``handle_user_interaction`` delivery sink (the bridge's default ``deliver``).
    waiting_step = json.loads(
        (
            Path(__file__).resolve().parents[1]
            / "fixtures"
            / "antigravity"
            / "steps"
            / "run_command_waiting.json"
        ).read_text()
    )
    # The shared ``run_reader_with_bridge`` helper's ``_get_steps`` closure binds
    # ``get_trajectory_steps`` from the reader module's top-level import, so patch
    # it there (matching how the reader's own poll-loop tests patch it).
    monkeypatch.setattr(reader_mod, "get_trajectory_steps", lambda _port, _cid: [waiting_step])
    delivered: list[dict[str, Any]] = []

    def _fake_deliver(
        port: int, cascade_id: str, *, trajectory_id: str, step_index: int, payload: Any
    ) -> None:
        delivered.append(
            {
                "port": port,
                "cascade_id": cascade_id,
                "trajectory_id": trajectory_id,
                "step_index": step_index,
                "payload": payload,
            }
        )

    monkeypatch.setattr(interactions_mod, "handle_user_interaction", _fake_deliver)

    class _SnapshotServerClient:
        async def get(self, url: str, **_kwargs: Any) -> httpx.Response:
            assert url == f"/v1/sessions/{session_id}"
            return httpx.Response(
                200,
                json={"external_session_id": resume_id},
                request=httpx.Request("GET", url),
            )

    class _FakeResourceRegistry(SessionResourceRegistry):
        terminal_registry = None

        async def launch_required_terminal(
            self,
            session_id: str,
            terminal_name: str,
            session_key: str,
            spec: Any,
            *,
            resource_role: str | None = None,
            **_kwargs: Any,
        ) -> SessionResourceView:
            return SessionResourceView(
                id="terminal_antigravity_main",
                type="terminal",
                session_id=session_id,
                name="Antigravity",
            )

    try:
        await _auto_create_antigravity_terminal(
            session_id,
            cast(SessionResourceRegistry, _FakeResourceRegistry()),
            lambda _sid, _event: None,
            server_client=cast(httpx.AsyncClient, _SnapshotServerClient()),
        )
        await asyncio.wait_for(wired.wait(), timeout=5.0)

        # The single-instance task slot holds the reader task, named for the reader.
        task = runner_app_mod._AUTO_FORWARDER_TASKS[session_id]
        assert task.get_name() == f"antigravity-reader-{session_id}"

        # Drive the captured wiring with a WAITING (permission) interaction, as the
        # reader would when it observes one. Use the SAME cascade id + port the
        # callback contract threads through.
        port = 52548
        pending = pending_interaction(waiting_step)
        assert pending is not None
        await captured["on_pending_interaction"](resume_id, port, pending)

        # 1) It POSTed the antigravity-elicitation hook with {elicitation_id, params}.
        assert len(hook_posts) == 1
        path, body = hook_posts[0]
        assert path == f"/v1/sessions/{session_id}/hooks/antigravity-elicitation-request"
        assert body["elicitation_id"] == agy_elicitation_id(
            resume_id, pending["trajectory_id"], pending["step_index"]
        )
        assert isinstance(body["params"], dict)

        # 2) On the ACCEPT verdict it delivered the answer to agy via the bridge.
        assert len(delivered) == 1
        assert delivered[0]["cascade_id"] == resume_id
        assert delivered[0]["port"] == port
        assert delivered[0]["trajectory_id"] == pending["trajectory_id"]
        assert delivered[0]["step_index"] == pending["step_index"]
        assert delivered[0]["payload"] == {"permission": {"allow": True}}
    finally:
        await runner_app_mod._cancel_auto_forwarder_task(session_id)


@pytest.mark.asyncio
async def test_auto_create_antigravity_wires_omnigent_mcp_relay(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Auto-create wires the Omnigent MCP relay so agy gets the sys_* tools (#1194).

    Asserts the three wiring points end-to-end against fakes:

    * the relay starter (``ensure_comment_relay``) is invoked for THIS session's
      bridge dir before launch, so its ``tool_relay.json`` is on disk when agy
      first scans the MCP server;
    * the relay ``mcp_config.json`` is written into the per-session isolated agy
      Gemini dir (``<bridge_dir>/agy-home/.gemini/config``), NOT the user's real
      ``~/.gemini`` — the config-scoping footgun the design avoids;
    * the launch args carry ``--gemini_dir=<isolated .gemini>`` while the launch
      env does not override ``HOME``, so agy keeps platform auth such as macOS
      Keychain but loads the bridge-scoped config.
    """
    import omnigent.harnesses.antigravity_native.launch as launch_mod
    import omnigent.harnesses.antigravity_native.reader as reader_mod
    import omnigent.harnesses.antigravity_native.rpc as rpc_mod
    from omnigent.harnesses.antigravity_native import bridge as bridge_mod
    from omnigent.runner import app as runner_app_mod

    session_id = "1fd85439049bbfc88cbf04221bad5079"
    monkeypatch.setattr(bridge_mod, "_BRIDGE_ROOT", tmp_path / "antigravity-native")
    # Keep a developer's real ~/.gemini MCP servers out of the relay config.
    real_home = tmp_path / "real-home"
    real_settings = real_home / ".gemini/antigravity-cli/settings.json"
    real_settings.parent.mkdir(parents=True)
    real_settings.write_text(json.dumps({"trustedWorkspaces": ["/already-trusted"]}))
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: real_home))
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://ap.example")
    monkeypatch.setenv("OMNIGENT_RUNNER_WORKSPACE", str(tmp_path / "workspace"))
    (tmp_path / "workspace").mkdir(parents=True, exist_ok=True)
    monkeypatch.delenv("DATABRICKS_CONFIG_PROFILE", raising=False)
    monkeypatch.setattr("omnigent.runner._entry._make_auth_token_factory", lambda: None)
    monkeypatch.setattr(bridge_mod, "ensure_agy_onboarding_complete", lambda: None)
    monkeypatch.setattr(runner_app_mod, "_terminal_tmux_pane", lambda *_a, **_k: (None, None))
    monkeypatch.setattr(rpc_mod, "_candidate_agy_rpc_ports", list)

    # Capture the env build_agy_launch starts from so we can assert it is preserved
    # without a HOME override (the launch env is the captured spec's ``env`` below).
    monkeypatch.setattr(
        launch_mod, "build_agy_launch", lambda **_kwargs: (("agy",), {"AGY_ENV": "1"})
    )

    def _noop_reader(*_args: Any, **_kwargs: Any) -> Any:
        async def _runner() -> None:
            await asyncio.Event().wait()

        return _runner()

    monkeypatch.setattr(reader_mod, "supervise_reader", _noop_reader)

    relay_calls: list[dict[str, Any]] = []

    async def _recording_relay(session_id_arg: str, **kwargs: Any) -> None:
        relay_calls.append({"session_id": session_id_arg, **kwargs})

    captured_spec: dict[str, Any] = {}

    snapshot = {
        "workspace": str(tmp_path / "workspace"),
        "labels": {"omnigent.test/source": "web"},
    }

    class _SnapshotServerClient:
        async def get(self, url: str, **_kwargs: Any) -> httpx.Response:
            assert url == f"/v1/sessions/{session_id}"
            return httpx.Response(200, json=snapshot, request=httpx.Request("GET", url))

        async def patch(self, url: str, *, json: dict[str, Any], **_kwargs: Any) -> httpx.Response:
            del json
            return httpx.Response(200, json={}, request=httpx.Request("PATCH", url))

    class _FakeResourceRegistry(SessionResourceRegistry):
        terminal_registry = None

        async def launch_required_terminal(
            self,
            session_id: str,
            terminal_name: str,
            session_key: str,
            spec: Any,
            *,
            resource_role: str | None = None,
            **_kwargs: Any,
        ) -> SessionResourceView:
            captured_spec["args"] = list(spec.args)
            captured_spec["env"] = dict(spec.env)
            return SessionResourceView(
                id="terminal_antigravity_main",
                type="terminal",
                session_id=session_id,
                name="Antigravity",
            )

    try:
        await _auto_create_antigravity_terminal(
            session_id,
            cast(SessionResourceRegistry, _FakeResourceRegistry()),
            lambda _sid, _event: None,
            server_client=cast(httpx.AsyncClient, _SnapshotServerClient()),
            ensure_comment_relay=_recording_relay,
        )
        await asyncio.sleep(0)
    finally:
        await runner_app_mod._cancel_auto_forwarder_task(session_id)

    bridge_dir = bridge_mod.bridge_dir_for_bridge_id(session_id)
    iso_home = bridge_mod.agy_home_dir(bridge_dir)
    iso_gemini = bridge_mod.agy_gemini_dir(bridge_dir)

    # 1) The relay starter was invoked for this session's bridge dir.
    assert len(relay_calls) == 1
    assert relay_calls[0]["session_id"] == session_id
    assert relay_calls[0]["explicit_bridge_dir"] == bridge_dir
    assert relay_calls[0]["await_notify"] is False
    assert relay_calls[0]["session_labels"] == {"omnigent.test/source": "web"}

    # 2) The relay mcp_config.json landed in the ISOLATED agy HOME, not ~/.gemini.
    mcp_config = iso_home / ".gemini" / "config" / "mcp_config.json"
    assert mcp_config.is_file()
    payload = json.loads(mcp_config.read_text(encoding="utf-8"))
    server = payload["mcpServers"]["omnigent"]
    assert server["args"][:4] == [
        "-I",
        "-m",
        "omnigent.harnesses.claude_native.bridge",
        "serve-mcp",
    ]
    assert str(bridge_dir) in server["args"]
    assert "enabledTools" not in server
    # The bridge token the shared relay needs was written into the bridge dir.
    assert (bridge_dir / "bridge.json").is_file()

    # 3) The launch args point agy at the isolated Gemini dir, while HOME stays
    #    real so platform auth such as macOS Keychain keeps working.
    assert captured_spec["args"] == [f"--gemini_dir={iso_gemini}"]
    assert "HOME" not in captured_spec["env"]
    assert captured_spec["env"]["AGY_ENV"] == "1"

    # 4) Existing trust is preserved without trusting this workspace. The relay
    #    is allowed and the survey disabled in the same isolated settings.
    settings = iso_gemini / "antigravity-cli" / "settings.json"
    assert settings.is_file()
    settings_data = json.loads(settings.read_text(encoding="utf-8"))
    workspace_key = str((tmp_path / "workspace").resolve())
    assert settings_data["trustedWorkspaces"] == ["/already-trusted"]
    assert workspace_key not in settings_data["trustedWorkspaces"]
    assert "mcp(omnigent/*)" in settings_data.get("permissions", {}).get("allow", [])
    assert settings_data.get("showFeedbackSurvey") is False


@pytest.mark.asyncio
async def test_auto_create_antigravity_prepends_gemini_dir_to_generated_flags(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``--gemini_dir`` is inserted right after the binary, ahead of every other flag.

    The sibling relay-wiring test mocks ``build_agy_launch`` to emit no flags, so it
    cannot prove the insertion does not corrupt the order of the REAL generated
    flags (``--conversation``, ``--model``, ``--dangerously-skip-permissions``, and
    pass-through ``extra_args``). agy global flags must precede any positional /
    subcommand token, so ``--gemini_dir`` is prepended at index 0 and the rest of
    argv is preserved verbatim. This guards that invariant against a future change
    to the argv-composition line in ``_auto_create_antigravity_terminal``.
    """
    import omnigent.harnesses.antigravity_native.launch as launch_mod
    import omnigent.harnesses.antigravity_native.reader as reader_mod
    import omnigent.harnesses.antigravity_native.rpc as rpc_mod
    from omnigent.harnesses.antigravity_native import bridge as bridge_mod
    from omnigent.runner import app as runner_app_mod

    session_id = "976793baf55bcdf96830aa376e394f80"
    monkeypatch.setattr(bridge_mod, "_BRIDGE_ROOT", tmp_path / "antigravity-native")
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://ap.example")
    monkeypatch.setenv("OMNIGENT_RUNNER_WORKSPACE", str(tmp_path / "workspace"))
    (tmp_path / "workspace").mkdir(parents=True, exist_ok=True)
    monkeypatch.delenv("DATABRICKS_CONFIG_PROFILE", raising=False)
    monkeypatch.setattr("omnigent.runner._entry._make_auth_token_factory", lambda: None)
    monkeypatch.setattr(bridge_mod, "ensure_agy_onboarding_complete", lambda: None)
    monkeypatch.setattr(runner_app_mod, "_terminal_tmux_pane", lambda *_a, **_k: (None, None))
    monkeypatch.setattr(rpc_mod, "_candidate_agy_rpc_ports", list)

    # A realistic build_agy_launch output: binary + a full set of generated flags.
    # The argv-composition line must preserve these verbatim after the prepend.
    generated_tail = [
        "--conversation",
        "abc-123",
        "--model",
        "gemini-2.5-pro",
        "--dangerously-skip-permissions",
        "--print-timeout",
        "30",
    ]
    monkeypatch.setattr(
        launch_mod,
        "build_agy_launch",
        lambda **_kwargs: (("agy", *generated_tail), {}),
    )

    def _noop_reader(*_args: Any, **_kwargs: Any) -> Any:
        async def _runner() -> None:
            await asyncio.Event().wait()

        return _runner()

    monkeypatch.setattr(reader_mod, "supervise_reader", _noop_reader)

    async def _recording_relay(_session_id_arg: str, **_kwargs: Any) -> None:
        return None

    captured_spec: dict[str, Any] = {}
    snapshot = {"workspace": str(tmp_path / "workspace")}

    class _SnapshotServerClient:
        async def get(self, url: str, **_kwargs: Any) -> httpx.Response:
            assert url == f"/v1/sessions/{session_id}"
            return httpx.Response(200, json=snapshot, request=httpx.Request("GET", url))

        async def patch(self, url: str, *, json: dict[str, Any], **_kwargs: Any) -> httpx.Response:
            del json
            return httpx.Response(200, json={}, request=httpx.Request("PATCH", url))

    class _FakeResourceRegistry(SessionResourceRegistry):
        terminal_registry = None

        async def launch_required_terminal(
            self,
            session_id: str,
            terminal_name: str,
            session_key: str,
            spec: Any,
            *,
            resource_role: str | None = None,
            **_kwargs: Any,
        ) -> SessionResourceView:
            captured_spec["command"] = spec.command
            captured_spec["args"] = list(spec.args)
            return SessionResourceView(
                id="terminal_antigravity_main",
                type="terminal",
                session_id=session_id,
                name="Antigravity",
            )

    try:
        await _auto_create_antigravity_terminal(
            session_id,
            cast(SessionResourceRegistry, _FakeResourceRegistry()),
            lambda _sid, _event: None,
            server_client=cast(httpx.AsyncClient, _SnapshotServerClient()),
            ensure_comment_relay=_recording_relay,
        )
        await asyncio.sleep(0)
    finally:
        await runner_app_mod._cancel_auto_forwarder_task(session_id)

    bridge_dir = bridge_mod.bridge_dir_for_bridge_id(session_id)
    iso_gemini = bridge_mod.agy_gemini_dir(bridge_dir)

    # The terminal command stays the agy binary; --gemini_dir leads the arg list and
    # every generated flag follows in its original order (none dropped or reordered).
    assert captured_spec["command"] == "agy"
    assert captured_spec["args"] == [f"--gemini_dir={iso_gemini}", *generated_tail]


@pytest.mark.parametrize("parent_host_id", ["21506f91db53823dba9a99e9b0db742d", None])
@pytest.mark.asyncio
async def test_codex_subagent_always_needs_runner_terminal(
    parent_host_id: str | None,
) -> None:
    """
    Codex-native sub-agent children always need a runner-created terminal.

    A sub-agent child (created via ``sys_session_send``) carries a
    ``parent_session_id`` but no ``host_id`` of its own, and no CLI ever
    manages its terminal. The gate must therefore return ``True`` regardless
    of whether the PARENT was host-spawned (``host_id`` present) or CLI-driven
    (``host_id`` None).

    The ``parent_host_id=None`` case is the regression: gating the child
    on the parent's ``host_id`` made codex-native sub-agents under a CLI-driven
    parent (e.g. nessie run via ``omnigent run --server``) silently never get
    a terminal, so ``sys_session_send`` dispatch no-op'd. If that case returns
    ``False``, the regression has reappeared.

    :param parent_host_id: The parent session's ``host_id`` value to simulate;
        ``"21506f91db53823dba9a99e9b0db742d"`` (web-UI parent) or ``None`` (CLI-driven parent).
    """
    from omnigent.runner.app import _codex_session_needs_runner_terminal

    class _Client:
        async def get(
            self,
            url: str,
            *,
            timeout: float,
            params: dict[str, str] | None = None,
        ) -> httpx.Response:
            """
            Return child then parent session snapshots.

            :param url: Omnigent session snapshot URL.
            :param timeout: HTTP timeout in seconds.
            :param params: Snapshot metadata projection flags.
            :returns: Fake Omnigent session response.
            """
            del timeout, params
            if url.endswith("/ff5cac23d0beb79fad914046049f32ff"):
                return httpx.Response(
                    200,
                    json={
                        "id": "ff5cac23d0beb79fad914046049f32ff",
                        "parent_session_id": "ead6d59a6b650d19dbdf61ec32426f4e",
                        "host_id": None,
                    },
                    request=httpx.Request("GET", url),
                )
            if url.endswith("/ead6d59a6b650d19dbdf61ec32426f4e"):
                return httpx.Response(
                    200,
                    json={"id": "ead6d59a6b650d19dbdf61ec32426f4e", "host_id": parent_host_id},
                    request=httpx.Request("GET", url),
                )
            return httpx.Response(404, request=httpx.Request("GET", url))

    # True for both parent host_ids; a False for the None parent = regressed.
    assert (
        await _codex_session_needs_runner_terminal(_Client(), "ff5cac23d0beb79fad914046049f32ff")
        is True
    )


@pytest.mark.asyncio
async def test_codex_session_needs_runner_terminal_false_without_client() -> None:
    """
    With no server client (embedded/test runner) the gate cannot confirm a
    host-spawned or sub-agent session, so it returns ``False`` — skipping
    auto-create rather than risking a competing setup.
    """
    from omnigent.runner.app import _codex_session_needs_runner_terminal

    assert (
        await _codex_session_needs_runner_terminal(None, "8af356d908005a65f872c246158c6293")
        is False
    )


@pytest.mark.asyncio
async def test_codex_child_from_init_envelope_gets_sub_agent_idle_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Codex child identified only by its init envelope's parent is reaped after an hour."""
    monkeypatch.delenv("OMNIGENT_NATIVE_PANE_IDLE_TIMEOUT_S", raising=False)
    terminal_registry = TerminalRegistry()
    app = create_runner_app(
        process_manager=_FakeProcessManager(_ScriptedHarnessClient([])),  # type: ignore[arg-type]
        server_client=NullServerClient(),  # type: ignore[arg-type]
        terminal_registry=terminal_registry,
        native_pane_idle_timeout_s=86400,
    )
    resource_registry = app.state.session_resource_registry
    async with _runner_client(app) as client:
        for session_id, parent_id in (("conv_top", None), ("conv_child", "conv_parent")):
            envelope = RunnerSessionInitEnvelope(
                protocol_version=SESSION_INIT_PROTOCOL_VERSION,
                server_version="0.16.0",
                session_id=session_id,
                agent_id="ag_worker",
                snapshot=RunnerSessionInitSnapshot(
                    created_at=1, updated_at=1, parent_session_id=parent_id
                ),
            )
            response = await client.post(
                "/v1/sessions",
                json={
                    "session_id": session_id,
                    "agent_id": "ag_worker",
                    SESSION_INIT_PAYLOAD_KEY: envelope.model_dump(mode="json"),
                },
            )
            assert response.status_code == 201, response.text
            terminal_registry._by_conversation[session_id] = {
                ("codex", "main"): make_test_terminal_instance(
                    "codex", "main", tmp_path / session_id
                )
            }
    monkeypatch.setattr(
        resource_registry, "terminal_resource_role", lambda *_args: CODEX_NATIVE_TERMINAL_ROLE
    )
    reaper = app.state.native_pane_reaper
    panes = reaper._list_native_panes()

    def reapable_at(now: float) -> set[str]:
        return {pane.conversation_id for pane in reaper._classify(now, panes, set())}

    assert reapable_at(0.0) == set()
    assert reapable_at(3599.0) == set()
    assert reapable_at(3600.0) == {"conv_child"}
    assert reapable_at(86400.0) == {"conv_top", "conv_child"}


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["success", "setup_error", "forward_error", "cancelled"])
async def test_codex_known_thread_forwarder_closes_retained_subscription(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, outcome: str
) -> None:
    """Ownership transfer must close the preload client on every forwarder exit."""
    from omnigent.harnesses.codex_native import forwarder as codex_forwarder
    from omnigent.runner import _entry
    from omnigent.runner.native import orchestration

    closed: list[str] = []

    class _Client:
        async def close(self) -> None:
            closed.append("client")

    class _AppServer:
        async def close(self) -> None:
            closed.append("server")

    client = _Client()

    def server_url(_name: str) -> str:
        if outcome == "setup_error":
            raise RuntimeError("setup failed")
        return "http://127.0.0.1:8000"

    async def forward(**kwargs: Any) -> None:
        assert kwargs["client"] is client
        assert not closed
        if outcome == "forward_error":
            raise RuntimeError("forward failed")
        if outcome == "cancelled":
            raise asyncio.CancelledError

    monkeypatch.setattr(orchestration, "_required_runner_env", server_url)
    monkeypatch.setattr(_entry, "_make_auth_token_factory", lambda: None)
    monkeypatch.setattr(codex_forwarder, "supervise_forwarder", forward)
    session_id = "conv_test_retained_preload"
    orchestration._AUTO_CODEX_APP_SERVERS[session_id] = _AppServer()  # type: ignore[assignment]
    operation = orchestration._codex_forward_known_thread(
        session_id=session_id,
        bridge_dir=tmp_path,
        codex_ws_url="ws://127.0.0.1:9876",
        thread_id="thread_test",
        client=client,  # type: ignore[arg-type]
    )
    if outcome == "success":
        await operation
    else:
        error = asyncio.CancelledError if outcome == "cancelled" else RuntimeError
        with pytest.raises(error):
            await operation
    assert closed == ["client", "server"]
    assert session_id not in orchestration._AUTO_CODEX_APP_SERVERS


@pytest.mark.asyncio
@pytest.mark.parametrize("forward_path", ["discovered", "resumed"])
@pytest.mark.parametrize("dependency", ["construction", "refresh"])
@pytest.mark.parametrize("bound_runner", [False, True], ids=["legacy", "bound"])
async def test_codex_forwarder_auth_keeps_tunnel_pings_responsive(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    forward_path: str,
    dependency: str,
    bound_runner: bool,
) -> None:
    from omnigent.harnesses.codex_native import forwarder
    from omnigent.runner import _entry
    from omnigent.runner.identity import (
        RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR,
        RUNNER_TUNNEL_TOKEN_HEADER,
    )
    from omnigent.runner.native import orchestration
    from omnigent.runner.transports.ws_tunnel.frames import (
        PingFrame,
        PongFrame,
        decode_frame,
        encode_frame,
    )
    from omnigent.runner.transports.ws_tunnel.serve import _handle_tunnel_frame

    loop = asyncio.get_running_loop()
    auth_started = asyncio.Event()
    auth_release = threading.Event()
    ping_during_auth: list[bool] = []
    forwarded: list[dict[str, Any]] = []
    sent: list[str] = []

    def wait_for_ping() -> None:
        loop.call_soon_threadsafe(auth_started.set)
        ping_during_auth.append(auth_release.wait(timeout=budget(2)))

    def token() -> str:
        if dependency == "refresh" and not ping_during_auth:
            wait_for_ping()
        return "mock-forwarder-token"

    def make_factory() -> Any:
        if dependency == "construction":
            wait_for_ping()
        return token

    async def forward(**kwargs: Any) -> None:
        forwarded.append(kwargs)

    async def send_text(text: str) -> None:
        sent.append(text)

    class Client:
        async def close(self) -> None:
            pass

    client = Client()
    real_async_client = httpx.AsyncClient
    monkeypatch.setattr(_entry, "_make_auth_token_factory", make_factory)
    monkeypatch.setattr(forwarder, "supervise_forwarder", forward)
    monkeypatch.setattr(
        forwarder,
        "wait_for_thread_started",
        lambda *_a, **_k: asyncio.sleep(0, result="thread-test"),
    )
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://ap.example")
    if bound_runner:
        monkeypatch.setenv(RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR, "fixture-runner-binding")
    else:
        monkeypatch.delenv(RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR, raising=False)
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: real_async_client(
            transport=httpx.MockTransport(lambda _request: httpx.Response(200)),
            **{key: value for key, value in kwargs.items() if key != "transport"},
        ),
    )
    kwargs: dict[str, Any] = {
        "session_id": "conv-forwarder-auth",
        "bridge_dir": tmp_path,
        "codex_ws_url": "ws://127.0.0.1:9876",
    }
    operation = (
        orchestration._codex_discover_thread_and_forward(
            **kwargs,
            codex_home=tmp_path / "codex-home",
            workspace=str(tmp_path),
            event_client=client,
            routing_summary="test",
        )
        if forward_path == "discovered"
        else orchestration._codex_forward_known_thread(
            **kwargs, thread_id="thread-test", client=client
        )
    )
    task = asyncio.create_task(operation)
    try:
        await asyncio.wait_for(auth_started.wait(), timeout=budget(4))
        await _handle_tunnel_frame(
            cast(Any, None), encode_frame(PingFrame(ts=123)), send_text, {}, {}
        )
        auth_release.set()
        await task
    finally:
        auth_release.set()
        await asyncio.gather(task, return_exceptions=True)

    assert ping_during_auth == [True], f"{dependency} blocked the runner event loop"
    assert decode_frame(sent[0]) == PongFrame(ts=123)
    assert forwarded[0]["headers"] == {
        "Authorization": "Bearer mock-forwarder-token",
        **({RUNNER_TUNNEL_TOKEN_HEADER: "fixture-runner-binding"} if bound_runner else {}),
    }
    assert forwarded[0]["client"] is client
    assert forwarded[0]["auth"]._factory is token


class _CodexPaneRegistry:
    """Report the Codex pane as runner-owned, as the resource registry does."""

    def terminal_resource_role(self, _session_id: str, _terminal_id: str) -> str:
        return CODEX_NATIVE_TERMINAL_ROLE


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outcome", ["success", "setup_error", "forward_error", "cancelled", "superseded"]
)
async def test_codex_known_thread_forwarder_marks_its_pane_for_replacement(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, outcome: str
) -> None:
    """
    A forwarder that ends on its own closes the session's app-server, so the pane
    on it stops counting as reusable and the next ensure replaces it. A deliberate
    cancel (teardown or re-create) records nothing. Neither does a forwarder whose
    app-server a newer launch has already replaced: that launch keeps its registry
    entry, and only the retiring forwarder's own server is closed.
    """
    from omnigent.harnesses.codex_native import forwarder as codex_forwarder
    from omnigent.runner import _entry
    from omnigent.runner.native import orchestration

    closed: list[str] = []

    class _AppServer:
        def __init__(self, name: str) -> None:
            self.name = name

        async def close(self) -> None:
            closed.append(self.name)

    launched, successor = _AppServer("launched"), _AppServer("successor")

    def server_url(_name: str) -> str:
        if outcome == "setup_error":
            raise RuntimeError("setup failed")
        return "http://127.0.0.1:8000"

    async def forward(**_kwargs: Any) -> None:
        if outcome == "forward_error":
            raise RuntimeError("forward failed")
        if outcome == "cancelled":
            raise asyncio.CancelledError

    session_id = "6f2e1d0c9b8a47f6a5e4d3c2b1a09f8e"
    monkeypatch.setattr(codex_native_bridge, "_BRIDGE_ROOT", tmp_path / "codex-bridge")
    bridge_dir = codex_native_bridge.prepare_bridge_dir(session_id)
    monkeypatch.setattr(orchestration, "_required_runner_env", server_url)
    monkeypatch.setattr(_entry, "_make_auth_token_factory", lambda: None)
    monkeypatch.setattr(codex_forwarder, "supervise_forwarder", forward)
    registered = successor if outcome == "superseded" else launched
    orchestration._AUTO_CODEX_APP_SERVERS[session_id] = registered  # type: ignore[assignment]
    try:
        operation = orchestration._codex_forward_known_thread(
            session_id=session_id,
            bridge_dir=bridge_dir,
            codex_ws_url="ws://127.0.0.1:9876",
            thread_id="thread_test",
            app_server=launched,  # type: ignore[arg-type]
        )
        if outcome in ("success", "superseded"):
            await operation
        else:
            error = asyncio.CancelledError if outcome == "cancelled" else RuntimeError
            with pytest.raises(error):
                await operation
        slot_after = orchestration._AUTO_CODEX_APP_SERVERS.get(session_id)
        view = SessionResourceView(
            id="terminal_codex_main", type="terminal", session_id=session_id, name="Codex"
        )
        reusable = orchestration._is_runner_owned_codex_terminal(_CodexPaneRegistry(), view)  # type: ignore[arg-type]
    finally:
        orchestration._AUTO_CODEX_APP_SERVERS.pop(session_id, None)

    # The retiring forwarder closes its own server, and only that one.
    assert closed == ["launched"]
    recorded = codex_native_bridge.read_bridge_startup_failure(bridge_dir)
    if outcome == "superseded":
        assert slot_after is successor
        assert recorded is None
        assert reusable is True
    elif outcome == "cancelled":
        assert slot_after is None
        assert recorded is None
        assert reusable is True
    else:
        assert slot_after is None
        assert recorded == codex_native_bridge.CODEX_APP_SERVER_STOPPED
        assert reusable is False


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["returns", "raises", "cancelled", "superseded"])
async def test_codex_discover_thread_and_forward_marks_its_pane_for_replacement(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, outcome: str
) -> None:
    """
    A fresh-session forwarder that ends on its own records that its app-server is
    gone. A cancel records nothing, and neither does a forwarder whose app-server a
    newer launch has already replaced: that launch owns the bridge now.
    """
    from omnigent.harnesses.codex_native import forwarder as codex_native_forwarder
    from omnigent.runner.app import (
        _AUTO_CODEX_APP_SERVERS,
        _codex_discover_thread_and_forward,
    )

    real_async_client = httpx.AsyncClient

    def _mock_client(**kwargs: Any) -> httpx.AsyncClient:
        kwargs.pop("transport", None)
        return real_async_client(
            transport=httpx.MockTransport(lambda _r: httpx.Response(200)), **kwargs
        )

    async def _fake_wait(*_args: object, **_kwargs: object) -> str:
        return "019e96aa-abcd-7343-8d3b-6f914d60936b"

    async def _fake_supervise(**_kwargs: object) -> None:
        if outcome == "raises":
            raise RuntimeError("forward failed")
        if outcome == "cancelled":
            raise asyncio.CancelledError

    class _Client:
        async def close(self) -> None:
            return None

    class _AppServer:
        async def close(self) -> None:
            return None

    monkeypatch.setattr(codex_native_forwarder, "wait_for_thread_started", _fake_wait)
    monkeypatch.setattr(codex_native_forwarder, "supervise_forwarder", _fake_supervise)
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://ap.example")
    monkeypatch.setattr("omnigent.runner._entry._make_auth_token_factory", lambda: None)
    monkeypatch.setattr(httpx, "AsyncClient", _mock_client)

    session_id = "9f1f7f7bd7f24f80a621d9a3ba3fbc10"
    launched = _AppServer()
    successor = _AppServer()
    _AUTO_CODEX_APP_SERVERS[session_id] = successor if outcome == "superseded" else launched
    try:
        operation = _codex_discover_thread_and_forward(
            session_id=session_id,
            bridge_dir=tmp_path,
            codex_ws_url="ws://127.0.0.1:1",
            codex_home=tmp_path / "codex-home",
            workspace=str(tmp_path / "workspace"),
            event_client=_Client(),  # type: ignore[arg-type]
            routing_summary="provider 'test' (model=gpt-test)",
            app_server=launched,  # type: ignore[arg-type]
        )
        if outcome in ("raises", "cancelled"):
            error = asyncio.CancelledError if outcome == "cancelled" else RuntimeError
            with pytest.raises(error):
                await operation
        else:
            await operation
        assert (_AUTO_CODEX_APP_SERVERS.get(session_id) is successor) is (outcome == "superseded")
    finally:
        _AUTO_CODEX_APP_SERVERS.pop(session_id, None)

    recorded = codex_native_bridge.read_bridge_startup_failure(tmp_path)
    if outcome in ("returns", "raises"):
        assert recorded == codex_native_bridge.CODEX_APP_SERVER_STOPPED
    else:
        assert recorded is None


@pytest.mark.asyncio
async def test_codex_discover_thread_and_forward_cleans_up_on_discovery_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """
    When the fresh TUI never starts a thread, the background task must close
    the listener AND the per-session app-server and drop it from the registry.
    Otherwise each failed host-spawned codex session orphans an app-server
    subprocess (and a dangling listener) for the runner's lifetime.
    """
    from omnigent.harnesses.codex_native import forwarder as codex_native_forwarder
    from omnigent.runner.app import (
        _AUTO_CODEX_APP_SERVERS,
        _codex_discover_thread_and_forward,
    )

    closed = {"client": False, "app_server": False}

    class _Client:
        async def close(self) -> None:
            closed["client"] = True

    class _AppServer:
        async def close(self) -> None:
            closed["app_server"] = True

    async def _raise_no_thread(_client: object) -> str:
        raise TimeoutError("no thread/started observed")

    # The helper lazily imports wait_for_thread_started from the forwarder
    # module on each call, so patching the module attribute takes effect.
    monkeypatch.setattr(codex_native_forwarder, "wait_for_thread_started", _raise_no_thread)

    session_id = "2053b47e49239a8c24e3cd30cdb21c8e"
    _AUTO_CODEX_APP_SERVERS[session_id] = _AppServer()
    try:
        await _codex_discover_thread_and_forward(
            session_id=session_id,
            bridge_dir=tmp_path,
            codex_ws_url="ws://127.0.0.1:1",
            codex_home=tmp_path / "codex-home",
            workspace=str(tmp_path / "workspace"),
            event_client=_Client(),  # type: ignore[arg-type]
            routing_summary="provider 'test' (model=gpt-test)",
        )
    finally:
        _AUTO_CODEX_APP_SERVERS.pop(session_id, None)

    # client closed = no dangling reader task/socket; app_server closed = no
    # orphaned subprocess; dropped from registry = no leaked dict reference.
    assert closed["client"] is True
    assert closed["app_server"] is True
    assert session_id not in _AUTO_CODEX_APP_SERVERS


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("exc", "thread_start_timeout_seconds", "expected_cause"),
    [
        (TimeoutError("no thread/started observed"), None, "startup timed out after 30s"),
        (TimeoutError("no thread/started observed"), 120.0, "startup timed out after 120s"),
        (
            RuntimeError("event stream ended"),
            None,
            "event stream ended before a thread was created",
        ),
    ],
)
async def test_codex_discover_thread_and_forward_records_accurate_startup_error(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    exc: Exception,
    thread_start_timeout_seconds: float | None,
    expected_cause: str,
) -> None:
    """
    The startup breadcrumb must describe the actual failure mode: a timeout
    reads as "startup timed out", while a RuntimeError (TUI exited / event
    stream ended) must NOT be mislabeled as a timeout.
    """
    from omnigent.harnesses.codex_native import forwarder as codex_native_forwarder
    from omnigent.harnesses.codex_native.bridge import (
        read_bridge_startup_error,
        read_bridge_startup_failure,
    )
    from omnigent.runner.app import (
        _AUTO_CODEX_APP_SERVERS,
        _codex_discover_thread_and_forward,
    )

    class _Client:
        async def close(self) -> None:
            return None

    class _AppServer:
        async def close(self) -> None:
            return None

    async def _raise(*_args: object, **_kwargs: object) -> str:
        raise exc

    monkeypatch.setattr(codex_native_forwarder, "wait_for_thread_started", _raise)

    session_id = "5cb1fea582a3bd8aad3619ca820af75b"
    _AUTO_CODEX_APP_SERVERS[session_id] = _AppServer()
    try:
        await _codex_discover_thread_and_forward(
            session_id=session_id,
            bridge_dir=tmp_path,
            codex_ws_url="ws://127.0.0.1:1",
            codex_home=tmp_path / "codex-home",
            workspace=str(tmp_path / "workspace"),
            event_client=_Client(),  # type: ignore[arg-type]
            routing_summary="provider 'test' (model=gpt-test)",
            thread_start_timeout_seconds=thread_start_timeout_seconds,
        )
    finally:
        _AUTO_CODEX_APP_SERVERS.pop(session_id, None)

    recorded = read_bridge_startup_error(tmp_path)
    assert recorded is not None
    assert expected_cause in recorded
    assert type(exc).__name__ in recorded
    # A RuntimeError must never be described as a timeout.
    if not isinstance(exc, TimeoutError):
        assert "timed out" not in recorded
    # A hard startup failure carries its own code so the turn error is not a
    # bare exception class name.
    failure = read_bridge_startup_failure(tmp_path)
    assert failure is not None
    assert failure.code == "codex_thread_not_started"


@pytest.mark.parametrize(
    ("screen", "expected_code", "expected_title"),
    [
        (
            "dbexec: launcher 1.2.3\nSign in to continue:\n"
            "  https://signin.example.com/device\n  code: HQ7M-2KPD\nwaiting for sign-in...\n",
            "databricks_sign_in_pending",
            "Codex can't start until you sign in to Databricks",
        ),
        ("Loading configuration...\n", "agent_startup_pending", "Codex is still starting"),
    ],
)
@pytest.mark.asyncio
async def test_codex_discover_thread_and_forward_waits_while_terminal_alive(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    screen: str,
    expected_code: str,
    expected_title: str,
) -> None:
    """
    A thread-start deadline with a live pane records a pending cause and keeps waiting.

    A launcher wrapper can park the pane on a sign-in prompt for longer than
    the thread-start budget. Tearing the backend down there strands the user:
    the pane cannot connect once the sign-in completes, and every send fails
    fast on the saved error until the terminal is recreated. Instead the
    runner records why chat turns cannot run yet (lifting the sign-in link
    from the pane when it shows one), waits without a deadline, and clears the
    record once the thread starts.
    """
    from omnigent.harnesses.codex_native import forwarder as codex_native_forwarder
    from omnigent.runner.app import (
        _AUTO_CODEX_APP_SERVERS,
        _codex_discover_thread_and_forward,
    )

    thread_id = "019e96aa-abcd-7343-8d3b-6f914d60936b"
    timeline: list[str] = []
    wait_calls: list[dict[str, object]] = []
    pending_seen: list[codex_native_bridge.CodexStartupFailure | None] = []
    record_at_forwarding: list[str | None] = []
    real_async_client = httpx.AsyncClient

    def _mock_client(**kwargs: Any) -> httpx.AsyncClient:
        kwargs.pop("transport", None)
        return real_async_client(
            transport=httpx.MockTransport(lambda _request: httpx.Response(200, json={})),
            **kwargs,
        )

    async def _fake_wait(*_args: object, **kwargs: object) -> str:
        wait_calls.append(kwargs)
        if len(wait_calls) == 1:
            raise TimeoutError
        pending_seen.append(codex_native_bridge.read_bridge_startup_failure(tmp_path))
        timeline.append("thread_started")
        return thread_id

    async def _fake_supervise(**_kwargs: object) -> None:
        record_at_forwarding.append(codex_native_bridge.read_bridge_startup_error(tmp_path))

    class _Client:
        async def close(self) -> None:
            return None

    class _AppServer:
        async def close(self) -> None:
            timeline.append("app_server_closed")

    class _Terminal:
        diagnostic_id = "terminal-1"
        reads = 0
        joined_reads = 0

        async def is_alive(self) -> bool:
            return True

        def liveness_refused_seconds(self) -> float:
            return 0.0

        async def read(
            self, scrollback: int = 0, *, join_wrapped: bool = False
        ) -> dict[str, object]:
            del scrollback
            self.reads += 1
            self.joined_reads += int(join_wrapped)
            return {"screen": screen}

    monkeypatch.setattr(codex_native_forwarder, "wait_for_thread_started", _fake_wait)
    monkeypatch.setattr(codex_native_forwarder, "supervise_forwarder", _fake_supervise)
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://ap.example")
    monkeypatch.setattr("omnigent.runner._entry._make_auth_token_factory", lambda: None)
    monkeypatch.setattr(httpx, "AsyncClient", _mock_client)

    session_id = "3c0a9d4e6b8f4a2c9e1d7b5a3f6c8e0d"
    app_server = _AppServer()
    terminal = _Terminal()
    _AUTO_CODEX_APP_SERVERS[session_id] = app_server  # type: ignore[assignment]
    try:
        await _codex_discover_thread_and_forward(
            session_id=session_id,
            bridge_dir=tmp_path,
            codex_ws_url="ws://127.0.0.1:1",
            codex_home=tmp_path / "codex-home",
            workspace=str(tmp_path / "workspace"),
            event_client=_Client(),  # type: ignore[arg-type]
            routing_summary="Databricks ucode profile 'oss'",
            app_server=app_server,  # type: ignore[arg-type]
            terminal_instance=terminal,  # type: ignore[arg-type]
            thread_start_timeout_seconds=120.0,
        )
    finally:
        _AUTO_CODEX_APP_SERVERS.pop(session_id, None)

    # One bounded wait, then an open-ended one once the pending cause is recorded.
    assert wait_calls == [{"timeout": 120.0}, {"timeout": None}]
    # Read once, with wrapped rows joined so a wide address comes back whole.
    assert (terminal.reads, terminal.joined_reads) == (1, 1)
    (pending,) = pending_seen
    assert pending is not None
    assert pending.code == expected_code
    assert pending.title == expected_title
    assert pending.remediation is not None
    # The transcript never carries the one-time address or code; the card
    # fetches the live link from the host when clicked.
    assert "http" not in pending.remediation
    if expected_code == "databricks_sign_in_pending":
        assert pending.remediation.startswith("Open the sign-in link and sign in. Codex continues")
    else:
        # A slow start with no prompt on screen must not send the user to sign in.
        assert "sign-in" not in pending.message
        assert "sign-in" not in pending.remediation
        assert pending.remediation.startswith("Your message is sent once Codex is ready.")
    # The backend outlived the deadline and closed only after forwarding ended.
    assert timeline == ["thread_started", "app_server_closed"]
    # The thread start cleared the pending record and published bridge state.
    assert record_at_forwarding == [None]
    state = codex_native_bridge.read_bridge_state(tmp_path)
    assert state is not None
    assert state.thread_id == thread_id


@pytest.mark.parametrize(
    ("screen", "expect_early"),
    [
        (
            "dbcert: Logging in via SSO...\n"
            "dbcert: If the browser does not open automatically, please open the following URL:\n"
            "https://databricks.okta.com/oauth2/v1/authorize?client_id=abc&state=xyz\n",
            True,
        ),
        ("Codex requirements updated at /etc/codex/requirements.toml\n", False),
    ],
)
@pytest.mark.asyncio
async def test_codex_discover_thread_and_forward_records_a_sign_in_prompt_before_the_budget(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    screen: str,
    expect_early: bool,
) -> None:
    """
    A stable sign-in prompt on the pane is recorded as soon as it is seen, not at the budget.

    The chat turn fails fast on the record, so the card with the sign-in step
    appears seconds after the send instead of two minutes later. Ordinary
    startup output is never mistaken for a prompt: that pane still waits for
    the full budget before the generic pending cause is recorded.
    """
    from omnigent.harnesses.codex_native import forwarder as codex_native_forwarder
    from omnigent.runner.app import (
        _AUTO_CODEX_APP_SERVERS,
        _codex_discover_thread_and_forward,
    )
    from omnigent.runner.native import orchestration

    thread_id = "019e96aa-abcd-7343-8d3b-6f914d60936b"
    wait_calls: list[dict[str, object]] = []
    at_deadline: list[codex_native_bridge.CodexStartupFailure | None] = []
    pending_seen: list[codex_native_bridge.CodexStartupFailure | None] = []
    record_at_forwarding: list[str | None] = []
    real_async_client = httpx.AsyncClient

    def _mock_client(**kwargs: Any) -> httpx.AsyncClient:
        kwargs.pop("transport", None)
        return real_async_client(
            transport=httpx.MockTransport(lambda _request: httpx.Response(200, json={})),
            **kwargs,
        )

    async def _fake_wait(*_args: object, **kwargs: object) -> str:
        wait_calls.append(kwargs)
        if len(wait_calls) == 1:
            # The budgeted wait: a prompt must interrupt it, anything else runs
            # it out (shortened here) with no record made in the meantime.
            await asyncio.sleep(3600.0 if expect_early else 0.2)
            at_deadline.append(codex_native_bridge.read_bridge_startup_failure(tmp_path))
            raise TimeoutError
        pending_seen.append(codex_native_bridge.read_bridge_startup_failure(tmp_path))
        return thread_id

    async def _fake_supervise(**_kwargs: object) -> None:
        record_at_forwarding.append(codex_native_bridge.read_bridge_startup_error(tmp_path))

    class _Client:
        async def close(self) -> None:
            return None

    class _AppServer:
        async def close(self) -> None:
            return None

    class _Terminal:
        diagnostic_id = "terminal-1"
        reads = 0

        async def is_alive(self) -> bool:
            return True

        def liveness_refused_seconds(self) -> float:
            return 0.0

        async def read(
            self, scrollback: int = 0, *, join_wrapped: bool = False
        ) -> dict[str, object]:
            del scrollback, join_wrapped
            self.reads += 1
            return {"screen": screen}

    monkeypatch.setattr(orchestration, "_CODEX_SIGN_IN_POLL_INTERVAL_S", 0.01)
    monkeypatch.setattr(codex_native_forwarder, "wait_for_thread_started", _fake_wait)
    monkeypatch.setattr(codex_native_forwarder, "supervise_forwarder", _fake_supervise)
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://ap.example")
    monkeypatch.setattr("omnigent.runner._entry._make_auth_token_factory", lambda: None)
    monkeypatch.setattr(httpx, "AsyncClient", _mock_client)

    session_id = "4d1b0e5f7c9a4b3d8f2e6c0a1b3d5f7e"
    app_server = _AppServer()
    terminal = _Terminal()
    _AUTO_CODEX_APP_SERVERS[session_id] = app_server  # type: ignore[assignment]
    try:
        await asyncio.wait_for(
            _codex_discover_thread_and_forward(
                session_id=session_id,
                bridge_dir=tmp_path,
                codex_ws_url="ws://127.0.0.1:1",
                codex_home=tmp_path / "codex-home",
                workspace=str(tmp_path / "workspace"),
                event_client=_Client(),  # type: ignore[arg-type]
                routing_summary="Databricks ucode profile 'oss'",
                app_server=app_server,  # type: ignore[arg-type]
                terminal_instance=terminal,  # type: ignore[arg-type]
                thread_start_timeout_seconds=120.0,
            ),
            timeout=10.0,
        )
    finally:
        _AUTO_CODEX_APP_SERVERS.pop(session_id, None)

    # The budgeted wait, then the open-ended one once the cause is recorded.
    assert wait_calls == [{"timeout": 120.0}, {"timeout": None}]
    (pending,) = pending_seen
    assert pending is not None
    if expect_early:
        # Two matching reads of the prompt, then the record's own read.
        assert terminal.reads >= 3
        assert at_deadline == []
        assert pending.code == "databricks_sign_in_pending"
    else:
        assert at_deadline == [None]
        assert pending.code == "agent_startup_pending"
    # The thread start cleared the record either way.
    assert record_at_forwarding == [None]


class _ScriptedCodexPane:
    """A live Codex pane whose screen text the test changes as the launcher moves on."""

    diagnostic_id = "terminal-1"

    def __init__(self, screen: str) -> None:
        self.screen = screen

    async def is_alive(self) -> bool:
        return True

    def liveness_refused_seconds(self) -> float:
        return 0.0

    async def read(self, scrollback: int = 0, *, join_wrapped: bool = False) -> dict[str, object]:
        del scrollback, join_wrapped
        return {"screen": self.screen}


class _ClosableStub:
    """The discovery wait's event client and app-server, closed on teardown."""

    async def close(self) -> None:
        return None


_LATE_SIGN_IN_SCREEN = (
    "launcher: Sign in to continue:\n"
    "  https://signin.example.com/device\n  code: HQ7M-2KPD\nwaiting for sign-in...\n"
)


@pytest.mark.parametrize(
    ("late_screen", "records_while_waiting", "record_at_plan_setup", "state_published_at_clear"),
    [
        (None, ["agent_startup_pending"], "agent_startup_pending", [True]),
        (
            _LATE_SIGN_IN_SCREEN,
            ["agent_startup_pending", "databricks_sign_in_pending"],
            None,
            [False, True],
        ),
    ],
    ids=["still-starting", "late-sign-in"],
)
@pytest.mark.asyncio
async def test_codex_discover_thread_and_forward_hands_a_waiting_turn_over_at_thread_start(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    late_screen: str | None,
    records_while_waiting: list[str],
    record_at_plan_setup: str | None,
    state_published_at_clear: list[bool],
) -> None:
    """
    Past the budget the pane is still watched for a sign-in, and the thread start hands over.

    A chat turn waits on the still-starting record rather than failing, so a
    launcher that only later asks for a sign-in must still replace the record
    with the sign-in card. When the thread starts, what a turn arriving during
    Plan setup sees depends on the record: a still-starting record stays until
    the bridge state is up, so that turn keeps waiting; a sign-in record is
    already resolved and is cleared first, so that turn waits for the state
    instead of failing on it.
    """
    from omnigent.harnesses.codex_native import forwarder as codex_native_forwarder
    from omnigent.runner.app import (
        _AUTO_CODEX_APP_SERVERS,
        _codex_discover_thread_and_forward,
    )
    from omnigent.runner.native import orchestration

    thread_id = "019e96aa-abcd-7343-8d3b-6f914d60936b"
    pane = _ScriptedCodexPane("launcher: login failed, retrying in 6 seconds...\n")
    wait_calls: list[dict[str, object]] = []
    records_seen: list[str | None] = []
    plan_setup_records: list[str | None] = []
    clears: list[bool] = []
    real_clear = codex_native_bridge.clear_bridge_startup_error

    def _record_code() -> str | None:
        failure = codex_native_bridge.read_bridge_startup_failure(tmp_path)
        return failure.code if failure is not None else None

    async def _fake_wait(*_args: object, **kwargs: object) -> str:
        wait_calls.append(kwargs)
        if len(wait_calls) == 1:
            raise TimeoutError
        records_seen.append(_record_code())
        if late_screen is not None and len(wait_calls) == 2:
            pane.screen = late_screen
            await asyncio.sleep(3600.0)
        return thread_id

    async def _plan_setup(started_thread_id: str) -> None:
        assert started_thread_id == thread_id
        plan_setup_records.append(_record_code())

    def _record_clear(bridge_dir: Path) -> None:
        clears.append(codex_native_bridge.read_bridge_state(bridge_dir) is not None)
        real_clear(bridge_dir)

    async def _fake_supervise(**_kwargs: object) -> None:
        records_seen.append(_record_code())

    real_async_client = httpx.AsyncClient

    def _mock_client(**kwargs: Any) -> httpx.AsyncClient:
        kwargs.pop("transport", None)
        return real_async_client(
            transport=httpx.MockTransport(lambda _request: httpx.Response(200, json={})),
            **kwargs,
        )

    monkeypatch.setattr(orchestration, "_CODEX_SIGN_IN_POLL_INTERVAL_S", 0.01)
    monkeypatch.setattr(codex_native_forwarder, "wait_for_thread_started", _fake_wait)
    monkeypatch.setattr(codex_native_forwarder, "supervise_forwarder", _fake_supervise)
    monkeypatch.setattr(codex_native_bridge, "clear_bridge_startup_error", _record_clear)
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://ap.example")
    monkeypatch.setattr("omnigent.runner._entry._make_auth_token_factory", lambda: None)
    monkeypatch.setattr(httpx, "AsyncClient", _mock_client)

    session_id = "5e2c1f6a8d0b4c4e9a3f7d1b2c4e6a8f"
    app_server = _ClosableStub()
    _AUTO_CODEX_APP_SERVERS[session_id] = app_server  # type: ignore[assignment]
    try:
        await asyncio.wait_for(
            _codex_discover_thread_and_forward(
                session_id=session_id,
                bridge_dir=tmp_path,
                codex_ws_url="ws://127.0.0.1:1",
                codex_home=tmp_path / "codex-home",
                workspace=str(tmp_path / "workspace"),
                event_client=_ClosableStub(),  # type: ignore[arg-type]
                routing_summary="provider 'test' (model=gpt-test)",
                app_server=app_server,  # type: ignore[arg-type]
                terminal_instance=pane,  # type: ignore[arg-type]
                thread_start_timeout_seconds=120.0,
                apply_plan_mode=_plan_setup,
            ),
            timeout=10.0,
        )
    finally:
        _AUTO_CODEX_APP_SERVERS.pop(session_id, None)

    expected_waits = [{"timeout": 120.0}] + [{"timeout": None}] * len(records_while_waiting)
    assert wait_calls == expected_waits
    # The record each open-ended wait began with, then none once forwarding starts.
    assert records_seen == [*records_while_waiting, None]
    assert plan_setup_records == [record_at_plan_setup]
    # Whether the bridge state was up at each clear of the record.
    assert clears == state_published_at_clear


@pytest.mark.asyncio
async def test_codex_discover_thread_and_forward_ends_a_still_starting_record_on_teardown(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    A launch torn down while Codex is still starting leaves a record that ends a waiting turn.

    Only the thread start clears the still-starting record, and a chat turn
    waits on it. When the pane is closed or the session ends first, the record
    says the app-server stopped, so that turn fails instead of waiting on.
    """
    from omnigent.harnesses.codex_native import forwarder as codex_native_forwarder
    from omnigent.runner.app import (
        _AUTO_CODEX_APP_SERVERS,
        _codex_discover_thread_and_forward,
    )

    still_starting = asyncio.Event()

    async def _fake_wait(*_args: object, **kwargs: object) -> str:
        if kwargs["timeout"] is not None:
            raise TimeoutError
        still_starting.set()
        await asyncio.sleep(3600.0)
        raise AssertionError("the launch is torn down before Codex starts")

    monkeypatch.setattr(codex_native_forwarder, "wait_for_thread_started", _fake_wait)

    session_id = "6f3d2a7b9e1c4d5fa4b8c2e3d5f7a9b1"
    app_server = _ClosableStub()
    _AUTO_CODEX_APP_SERVERS[session_id] = app_server  # type: ignore[assignment]
    try:
        discovery = asyncio.create_task(
            _codex_discover_thread_and_forward(
                session_id=session_id,
                bridge_dir=tmp_path,
                codex_ws_url="ws://127.0.0.1:1",
                codex_home=tmp_path / "codex-home",
                workspace=str(tmp_path / "workspace"),
                event_client=_ClosableStub(),  # type: ignore[arg-type]
                routing_summary="provider 'test' (model=gpt-test)",
                app_server=app_server,  # type: ignore[arg-type]
                terminal_instance=_ScriptedCodexPane("Loading configuration...\n"),  # type: ignore[arg-type]
                thread_start_timeout_seconds=120.0,
            )
        )
        await asyncio.wait_for(still_starting.wait(), timeout=10.0)
        pending = codex_native_bridge.read_bridge_startup_failure(tmp_path)
        assert pending is not None
        assert pending.code == codex_native_bridge.CODEX_STARTUP_PENDING_CODE
        discovery.cancel()
        with pytest.raises(asyncio.CancelledError):
            await discovery
    finally:
        _AUTO_CODEX_APP_SERVERS.pop(session_id, None)

    failure = codex_native_bridge.read_bridge_startup_failure(tmp_path)
    assert failure == codex_native_bridge.CODEX_APP_SERVER_STOPPED


@pytest.mark.parametrize(
    ("role", "backend_alive", "startup_error", "expected"),
    [
        # A healthy runner-owned pane is reused as before.
        ("codex-native", True, False, True),
        ("codex-native", False, False, True),
        # Backend alive but startup still pending (e.g. a sign-in prompt): reuse.
        ("codex-native", True, True, True),
        # Backend gone after a recorded startup failure: replace on the next ensure.
        ("codex-native", False, True, False),
        # A generic terminal that merely shares the id is never the native TUI.
        ("generic", True, False, False),
    ],
)
@pytest.mark.parametrize("rotated", [False, True], ids=["session-dir", "label-dir"])
def test_codex_terminal_reuse_requires_a_live_backend_after_a_startup_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    role: str,
    backend_alive: bool,
    startup_error: bool,
    expected: bool,
    rotated: bool,
) -> None:
    """
    After a recorded startup failure, a registered Codex pane with no live
    app-server is not reusable: every send would fail fast on the saved error,
    so the ensure must close it and launch again (which clears the record).

    A rotated session's record lives in the directory its launch used, its bridge
    id label's. A record under the session's own id (an earlier launch's) is stale
    and must not count either way.
    """
    from omnigent.runner.app import _AUTO_CODEX_APP_SERVERS
    from omnigent.runner.native.orchestration import (
        _AUTO_CODEX_BRIDGE_DIRS,
        _is_runner_owned_codex_terminal,
    )
    from omnigent.runner.resource_registry import CODEX_NATIVE_TERMINAL_ROLE

    session_id = "6f2e1d0c9b8a47f6a5e4d3c2b1a09f8e"
    monkeypatch.setattr(codex_native_bridge, "_BRIDGE_ROOT", tmp_path / "codex-bridge")
    bridge_id = _ROTATED_BRIDGE_ID if rotated else session_id
    bridge_dir = codex_native_bridge.prepare_bridge_dir(bridge_id)
    if rotated:
        _AUTO_CODEX_BRIDGE_DIRS[session_id] = bridge_dir
        if not startup_error:
            codex_native_bridge.write_bridge_startup_error(
                codex_native_bridge.prepare_bridge_dir(session_id),
                "Stale record from an earlier launch.",
                code="codex_thread_not_started",
            )
    if startup_error:
        codex_native_bridge.write_bridge_startup_error(
            bridge_dir, "Codex stopped before it could start.", code="codex_thread_not_started"
        )

    class _Registry:
        def terminal_resource_role(self, _session_id: str, _terminal_id: str) -> str | None:
            return CODEX_NATIVE_TERMINAL_ROLE if role == "codex-native" else None

    view = SessionResourceView(
        id="terminal_codex_main", type="terminal", session_id=session_id, name="Codex"
    )
    if backend_alive:
        _AUTO_CODEX_APP_SERVERS[session_id] = object()  # type: ignore[assignment]
    try:
        assert _is_runner_owned_codex_terminal(_Registry(), view) is expected  # type: ignore[arg-type]
    finally:
        _AUTO_CODEX_APP_SERVERS.pop(session_id, None)
        _AUTO_CODEX_BRIDGE_DIRS.pop(session_id, None)


@pytest.mark.asyncio
async def test_codex_app_server_teardown_forgets_the_launch_bridge_dir(tmp_path: Path) -> None:
    """Tearing a session down drops its remembered bridge dir, so the map stays bounded."""
    from omnigent.runner.native import orchestration

    session_id = "a1b2c3d4e5f60718293a4b5c6d7e8f90"
    orchestration._AUTO_CODEX_BRIDGE_DIRS[session_id] = tmp_path
    try:
        await orchestration.teardown_codex_native_app_server(session_id)
        assert session_id not in orchestration._AUTO_CODEX_BRIDGE_DIRS
    finally:
        orchestration._AUTO_CODEX_BRIDGE_DIRS.pop(session_id, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("plan_rejected", [False, True])
async def test_codex_discover_thread_and_forward_persists_workspace_as_bridge_cwd(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    plan_rejected: bool,
) -> None:
    """
    The fresh-session bridge state must carry the session workspace as ``cwd``.

    A runner-owned codex-native session's shell tools run wherever
    ``CodexNativeBridgeState.cwd`` points; when the discovery path writes the
    state without it, the Codex executor falls back to the harness process's
    own working directory (the runner service's cwd), so web-driven shell
    commands run from the wrong directory instead of the selected workspace.
    A Plan-armed launch must switch the thread before that state is published.
    """
    from omnigent.harnesses.codex_native import app_server as codex_app_mod
    from omnigent.harnesses.codex_native import forwarder as codex_native_forwarder
    from omnigent.runner.app import (
        _AUTO_CODEX_APP_SERVERS,
        _codex_discover_thread_and_forward,
    )
    from omnigent.runner.native.orchestration import _apply_codex_launch_plan_mode

    thread_id = "019e96aa-abcd-7343-8d3b-6f914d60936b"
    workspace = tmp_path / "selected-workspace"
    wait_calls: list[dict[str, object]] = []
    patch_requests: list[httpx.Request] = []
    real_async_client = httpx.AsyncClient

    def _handle_patch(request: httpx.Request) -> httpx.Response:
        patch_requests.append(request)
        return httpx.Response(200, json={})

    def _mock_client(**kwargs: Any) -> httpx.AsyncClient:
        kwargs.pop("transport", None)
        return real_async_client(transport=httpx.MockTransport(_handle_patch), **kwargs)

    async def _fake_wait(*_args: object, **kwargs: object) -> str:
        wait_calls.append(kwargs)
        return thread_id

    async def _fake_supervise(**_kwargs: object) -> None:
        return None

    apply_mode = AsyncMock(side_effect=RuntimeError("rejected") if plan_rejected else None)
    monkeypatch.setattr(codex_app_mod, "apply_codex_thread_collaboration_mode", apply_mode)
    codex_home = tmp_path / "codex-home"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text('model = "gpt-test"\n')

    async def _apply_plan_mode(discovered_thread_id: str) -> None:
        assert codex_native_bridge.read_bridge_state(tmp_path) is None
        await _apply_codex_launch_plan_mode(
            discovered_thread_id,
            bridge_dir=tmp_path,
            codex_ws_url="ws://127.0.0.1:1",
            model=None,
            effort="high",
        )

    class _Client:
        async def close(self) -> None:
            return None

    class _AppServer:
        async def close(self) -> None:
            return None

    monkeypatch.setattr(codex_native_forwarder, "wait_for_thread_started", _fake_wait)
    monkeypatch.setattr(codex_native_forwarder, "supervise_forwarder", _fake_supervise)
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://ap.example")
    monkeypatch.setattr("omnigent.runner._entry._make_auth_token_factory", lambda: None)
    monkeypatch.setattr(httpx, "AsyncClient", _mock_client)

    session_id = "9f1f7f7bd7f24f80a621d9a3ba3fbc10"
    codex_native_bridge.write_bridge_startup_timeout(tmp_path, 120.0)
    _AUTO_CODEX_APP_SERVERS[session_id] = _AppServer()
    try:
        with (
            pytest.raises(RuntimeError, match="Could not enable Codex Plan mode")
            if plan_rejected
            else contextlib.nullcontext()
        ):
            await _codex_discover_thread_and_forward(
                session_id=session_id,
                bridge_dir=tmp_path,
                codex_ws_url="ws://127.0.0.1:1",
                codex_home=tmp_path / "codex-home",
                workspace=str(workspace),
                event_client=_Client(),  # type: ignore[arg-type]
                routing_summary="provider 'test' (model=gpt-test)",
                thread_start_timeout_seconds=120.0,
                apply_plan_mode=_apply_plan_mode,
            )
    finally:
        _AUTO_CODEX_APP_SERVERS.pop(session_id, None)

    apply_mode.assert_awaited_once_with(
        "ws://127.0.0.1:1", thread_id, "plan", model="gpt-test", effort="high"
    )
    if plan_rejected:
        assert codex_native_bridge.read_bridge_state(tmp_path) is None
        failure = codex_native_bridge.read_bridge_startup_failure(tmp_path)
        assert failure is not None and failure.code == "codex_plan_mode_failed"
        assert patch_requests == []
        return
    assert len(patch_requests) == 1
    patch_request = patch_requests[0]
    assert patch_request.method == "PATCH"
    assert patch_request.url.copy_with(query=None) == httpx.URL(
        f"http://ap.example/v1/sessions/{session_id}"
    )
    assert dict(patch_request.url.params) == {"include_usage": "false"}
    assert json.loads(patch_request.content) == {"external_session_id": thread_id}

    state = codex_native_bridge.read_bridge_state(tmp_path)
    assert state is not None
    assert state.session_id == session_id
    assert state.thread_id == thread_id
    assert state.cwd == str(workspace)
    assert wait_calls == [{"timeout": 120.0}]
    assert codex_native_bridge.read_bridge_startup_timeout(tmp_path) == 120.0


@pytest.mark.asyncio
async def test_cold_start_agy_conversation_rejects_a_foreign_agy_cascade(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cascade that did not land in THIS bridge's Gemini dir is not persisted.

    Defense-in-depth behind the port scoping. ``StartCascade`` on a foreign agy
    succeeds and returns an id, but agy writes the conversation into ITS OWN
    ``--gemini_dir``. Persisting that id cross-binds the session durably: the
    reader mirrors another session's conversation (the user sees a duplicate of
    an ongoing chat) while this session's own agy is orphaned and its replies
    never arrive. Refusing leaves the placeholder, which the reader's own
    discovery later resolves correctly.
    """
    import omnigent.harnesses.antigravity_native.rpc as rpc_mod
    from omnigent.harnesses.antigravity_native import bridge as bridge_mod
    from omnigent.runner import app as runner_app_mod

    monkeypatch.setattr(bridge_mod, "_BRIDGE_ROOT", tmp_path / "antigravity-native")
    session_id = "aa44894f77886259ee71e892a9e2af00"
    bridge_dir = bridge_mod.prepare_bridge_dir(session_id)
    placeholder = "agy_conv_placeholder"
    bridge_mod.write_bridge_state(
        bridge_dir,
        bridge_mod.AntigravityNativeBridgeState(
            session_id=session_id,
            conversation_id=placeholder,
        ),
    )

    monkeypatch.setattr(rpc_mod, "resolve_cold_start_agy_rpc_port", lambda _s, _t: 34601)
    monkeypatch.setattr(rpc_mod, "start_cascade", lambda _port, _cid, **_k: None)
    # The conversations dir stays EMPTY: the foreign agy wrote the .db into its
    # own Gemini dir, not ours.
    (bridge_mod.agy_gemini_dir(bridge_dir) / "antigravity-cli" / "conversations").mkdir(
        parents=True, exist_ok=True
    )

    result = await runner_app_mod._cold_start_agy_conversation(bridge_dir, session_id)

    assert result is None, "a foreign cascade must not be adopted"
    state = bridge_mod.read_bridge_state(bridge_dir)
    assert state is not None
    assert state.conversation_id == placeholder, "placeholder must survive for the reader"


@pytest.mark.asyncio
async def test_cold_start_agy_conversation_accepts_a_locally_owned_cascade(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The happy path still persists: our own agy wrote the conversation here."""
    import omnigent.harnesses.antigravity_native.rpc as rpc_mod
    from omnigent.harnesses.antigravity_native import bridge as bridge_mod
    from omnigent.runner import app as runner_app_mod
    from omnigent.runner.native import orchestration as orchestration_mod

    monkeypatch.setattr(bridge_mod, "_BRIDGE_ROOT", tmp_path / "antigravity-native")
    session_id = "bb44894f77886259ee71e892a9e2af11"
    bridge_dir = bridge_mod.prepare_bridge_dir(session_id)
    bridge_mod.write_bridge_state(
        bridge_dir,
        bridge_mod.AntigravityNativeBridgeState(
            session_id=session_id,
            conversation_id="agy_conv_placeholder",
        ),
    )
    convs = bridge_mod.agy_gemini_dir(bridge_dir) / "antigravity-cli" / "conversations"
    convs.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(rpc_mod, "resolve_cold_start_agy_rpc_port", lambda _s, _t: 34601)
    # StartCascade waits for a ready model catalog first; hand it one immediately
    # and collapse the settling delay so this test exercises only ownership.
    monkeypatch.setattr(
        rpc_mod,
        "get_available_models",
        lambda _port: {"models": {"gemini": {"model": "MODEL_GEMINI"}}},
    )

    async def _no_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr(orchestration_mod, "_agy_cold_start_poll_sleep", _no_sleep)

    def _start_cascade(_port: int, cascade_id: str, **_kwargs: Any) -> None:
        # Our agy owns it: the conversation db lands in OUR Gemini dir.
        (convs / f"{cascade_id}.db").write_bytes(b"")

    monkeypatch.setattr(rpc_mod, "start_cascade", _start_cascade)

    result = await runner_app_mod._cold_start_agy_conversation(bridge_dir, session_id)

    assert result is not None
    state = bridge_mod.read_bridge_state(bridge_dir)
    assert state is not None and state.conversation_id == result


@pytest.mark.asyncio
async def test_cold_start_agy_conversation_discards_phantom_when_reader_adopted_meanwhile(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cold-start must not clobber a real id the reader adopted mid-flight:
    it re-checks bridge state before writing and returns the adopted id instead
    of persisting its headless phantom over the live binding."""
    import omnigent.harnesses.antigravity_native.rpc as rpc_mod
    from omnigent.harnesses.antigravity_native import bridge as bridge_mod
    from omnigent.runner import app as runner_app_mod
    from omnigent.runner.native import orchestration as orchestration_mod

    monkeypatch.setattr(bridge_mod, "_BRIDGE_ROOT", tmp_path / "antigravity-native")
    session_id = "cc44894f77886259ee71e892a9e2af22"
    bridge_dir = bridge_mod.prepare_bridge_dir(session_id)
    bridge_mod.write_bridge_state(
        bridge_dir,
        bridge_mod.AntigravityNativeBridgeState(
            session_id=session_id,
            conversation_id="agy_conv_placeholder",
        ),
    )
    convs = bridge_mod.agy_gemini_dir(bridge_dir) / "antigravity-cli" / "conversations"
    convs.mkdir(parents=True, exist_ok=True)
    adopted_id = "2a6a4a8b-69da-4b90-ab6f-1c9e4a7d3f22"

    monkeypatch.setattr(rpc_mod, "resolve_cold_start_agy_rpc_port", lambda _s, _t: 34601)
    monkeypatch.setattr(
        rpc_mod,
        "get_available_models",
        lambda _port: {"models": {"gemini": {"model": "MODEL_GEMINI"}}},
    )

    async def _no_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr(orchestration_mod, "_agy_cold_start_poll_sleep", _no_sleep)

    def _start_cascade(_port: int, cascade_id: str, **_kwargs: Any) -> None:
        # Our agy owns the phantom, but the reader adopts the TUI cascade first.
        (convs / f"{cascade_id}.db").write_bytes(b"")
        bridge_mod.write_bridge_state(
            bridge_dir,
            bridge_mod.AntigravityNativeBridgeState(
                session_id=session_id,
                conversation_id=adopted_id,
            ),
        )

    monkeypatch.setattr(rpc_mod, "start_cascade", _start_cascade)

    result = await runner_app_mod._cold_start_agy_conversation(bridge_dir, session_id)

    assert result == adopted_id, "the adopted id stands; the phantom is discarded"
    state = bridge_mod.read_bridge_state(bridge_dir)
    assert state is not None
    assert state.conversation_id == adopted_id


@pytest.mark.asyncio
@pytest.mark.parametrize("freshness", ["fresh", "stale"])
async def test_auto_create_codex_terminal_default_pin_requires_a_fresh_catalog(
    freshness: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A Default codex launch pins the stored default only while it is fresh.

    Mirrors the claude rule: the store never forgets an entry, so a stale
    ``isDefault`` row can name a model the account no longer serves, and
    pinning it hard-fails the launch. A fresh entry resolves the Default
    launch; a stale one defers to codex's own account default (no model
    pin) while the store re-probes in the background.
    """
    import os
    import time

    import omnigent.harnesses.codex_native.app_server as codex_app_mod
    from omnigent.models import model_catalog_store
    from omnigent.runner import app as runner_app_mod
    from tests.runner.conftest import REAL_CODEX_LAUNCH_CATALOG

    session_id = "83acdbadf84d4149b2a7d7441b6966aa"
    thread_id = "019e96aa-0be2-7343-8d3b-6f914d60936c"
    monkeypatch.setattr(codex_native_bridge, "_BRIDGE_ROOT", tmp_path / "codex-bridge")
    monkeypatch.setenv("OMNIGENT_RUNNER_WORKSPACE", str(tmp_path / "workspace"))
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://ap.example")
    monkeypatch.delenv("DATABRICKS_CONFIG_PROFILE", raising=False)
    monkeypatch.setattr("omnigent.runner._entry._make_auth_token_factory", lambda: None)

    # A bare subscription default shape, with the real store-backed catalog
    # serving the seeded rows; the re-probe is stubbed off the real CLI.
    source_home = tmp_path / "source-home"
    source_home.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(source_home))
    monkeypatch.setattr(codex_app_mod, "_find_codex_cli", lambda: sys.executable)
    monkeypatch.setattr("omnigent.inner.codex_executor._find_codex_cli", lambda: sys.executable)
    monkeypatch.setattr(
        codex_app_mod,
        "resolve_native_codex_launch",
        lambda *, model, spec=None, terminal_launch_args=(): codex_app_mod.NativeCodexLaunch(
            config_overrides=[], model=model, profile=None
        ),
    )
    monkeypatch.setattr(codex_app_mod, "codex_launch_catalog", REAL_CODEX_LAUNCH_CATALOG)
    refreshed = [{"id": "gpt-5.6-terra", "model": "gpt-5.6-terra", "isDefault": True}]

    async def _fake_probe(
        *,
        codex_path: str | None = None,
        launch: codex_app_mod.NativeCodexLaunch | None = None,
    ) -> list[dict[str, object]]:
        """
        Stand in for the real codex probe on the background refresh path.

        :param codex_path: Ignored executable override.
        :param launch: Ignored provider launch shape.
        :returns: The refreshed catalog rows.
        """
        del codex_path, launch
        return refreshed

    monkeypatch.setattr(codex_app_mod, "probe_codex_model_options", _fake_probe)
    fingerprint = codex_app_mod.codex_catalog_fingerprint(
        codex_app_mod.resolve_native_codex_launch(model=None)
    )
    model_catalog_store.write_catalog(
        "codex-native",
        fingerprint,
        [{"id": "gpt-5.4-yesterday", "model": "gpt-5.4-yesterday", "isDefault": True}],
    )
    if freshness == "stale":
        path = model_catalog_store.catalog_path("codex-native", fingerprint)
        old = time.time() - (model_catalog_store.CATALOG_STALE_AFTER_S + 60)
        os.utime(path, (old, old))

    class _SnapshotServerClient:
        """Server client returning a Default-launch resume snapshot."""

        async def get(self, url: str, **kwargs: Any) -> httpx.Response:
            """
            Return the session snapshot / item history the helper reads.

            :param url: Request path.
            :param kwargs: Request keyword arguments.
            :returns: HTTP 200 response.
            """
            del kwargs
            if url == f"/v1/sessions/{session_id}/items":
                return httpx.Response(
                    200,
                    json={
                        "data": [
                            {
                                "id": "b1649a5cbfec3f92bec12275c14f4b60",
                                "response_id": "codex_turn_1",
                                "type": "message",
                                "role": "user",
                                "content": [{"type": "input_text", "text": "remember this"}],
                            }
                        ],
                        "has_more": False,
                    },
                    request=httpx.Request("GET", url),
                )
            return httpx.Response(
                200,
                json={"external_session_id": thread_id},
                request=httpx.Request("GET", url),
            )

    class _FakeCodexAppServer:
        """Minimal app-server object used by ``codex_terminal_env``."""

        codex_path = "/opt/codex/bin/codex"
        codex_cli_version: tuple[int, int, int] | None = (0, 145, 0)

        async def retrust_plugin_hooks(self, review_hook_count: int | None) -> list[str]:
            return []

        def __init__(self) -> None:
            """Initialize the fake app-server state."""
            self.env = {"OPENAI_API_KEY": "sk-test"}
            self.codex_home = tmp_path / "unconfigured-codex-home"
            self.listen_url: str | None = None
            self.started = False
            self.config_overrides: list[str] = []

        async def start(self) -> None:
            """Mark the fake app-server started."""
            self.started = True

        async def close(self) -> None:
            """No-op close."""

    app_server = _FakeCodexAppServer()
    build_calls: list[dict[str, Any]] = []

    def _fake_build_codex_native_server(**kwargs: Any) -> _FakeCodexAppServer:
        """
        Capture app-server construction.

        :param kwargs: Keyword arguments passed by the runner helper.
        :returns: Fake app-server.
        """
        build_calls.append(kwargs)
        app_server.codex_home = kwargs["codex_home"]
        return app_server

    class _UnexpectedDiscoveryClient:
        """App-server client that must not connect on a known-thread resume."""

        def __init__(self, *, ws_url: str, client_name: str) -> None:
            """
            :param ws_url: App-server WebSocket URL.
            :param client_name: JSON-RPC client name.
            """
            self.ws_url = ws_url
            self.client_name = client_name

        async def connect(self) -> None:
            """Fail if the resume path tries to discover a fresh thread."""
            raise AssertionError("resume path must not connect discovery client")

        async def close(self) -> None:
            """No-op close."""

    async def _fake_preload_thread(
        transport: str,
        loaded_thread_id: str,
        *,
        terminal_launch_args: list[str] | None = None,
        retain_client: bool = False,
        cwd: Path | None = None,
        model_provider: str | None = None,
        rollout_path: Path | None = None,
    ) -> None:
        """
        Accept preloading of the known Codex thread.

        :param transport: App-server transport URL.
        :param loaded_thread_id: Thread id passed to ``thread/resume``.
        :param terminal_launch_args: Pass-through args, unused.
        """
        del transport, loaded_thread_id, terminal_launch_args

    async def _fake_forward_known_thread(**kwargs: Any) -> None:
        """
        Accept the known-thread forwarder invocation.

        :param kwargs: Forwarder keyword arguments.
        """
        del kwargs

    class _FakeResourceRegistry(SessionResourceRegistry):
        """Resource registry that accepts the terminal launch."""

        async def launch_auxiliary_terminal(
            self,
            *,
            session_id: str,
            terminal_name: str,
            session_key: str,
            spec: Any,
            resource_role: str | None = None,
            parent_os_env: Any = None,
        ) -> SessionResourceView:
            """
            Accept the terminal launch request.

            :param session_id: Session id being launched.
            :param terminal_name: Terminal name.
            :param session_key: Terminal session key.
            :param spec: Terminal launch spec.
            :param resource_role: Private runner resource marker.
            :param parent_os_env: Inherited os env, unused.
            :returns: Terminal resource view.
            """
            del terminal_name, session_key, spec, resource_role, parent_os_env
            return SessionResourceView(
                id="terminal_codex_main",
                type="terminal",
                session_id=session_id,
                name="Codex",
            )

    monkeypatch.setattr(
        codex_app_mod, "build_codex_native_server", _fake_build_codex_native_server
    )
    monkeypatch.setattr(codex_app_mod, "CodexAppServerClient", _UnexpectedDiscoveryClient)
    monkeypatch.setattr(codex_app_mod, "preload_codex_thread_for_resume", _fake_preload_thread)
    monkeypatch.setattr(runner_app_mod, "_codex_forward_known_thread", _fake_forward_known_thread)

    agent_spec = AgentSpec(
        spec_version=1,
        name="codex",
        executor=ExecutorSpec(type="omnigent", config={"harness": "codex-native"}),
    )
    try:
        await _auto_create_codex_terminal(
            session_id,
            _FakeResourceRegistry(),  # type: ignore[arg-type]
            lambda _sid, _evt: None,
            agent_spec=agent_spec,
            server_client=_SnapshotServerClient(),  # type: ignore[arg-type]
        )
        await asyncio.sleep(0)
    finally:
        runner_app_mod._AUTO_CODEX_APP_SERVERS.pop(session_id, None)

    assert build_calls, "the app-server was never built"
    if freshness == "fresh":
        assert build_calls[0]["model"] == "gpt-5.4-yesterday"
    else:
        assert build_calls[0]["model"] is None, (
            f"a stale default was still pinned: {build_calls[0]['model']!r}"
        )
        task = model_catalog_store._inflight.get(("codex-native", fingerprint))
        if task is not None:
            await task
        # The background re-probe healed the store for the next launch.
        assert model_catalog_store.read_catalog("codex-native", fingerprint) == refreshed


@pytest.mark.asyncio
async def test_auto_create_codex_terminal_accepts_gateway_spelled_override(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A persisted override in the gateway spelling still resolves the catalog.

    The override is stored as the servable id ``databricks-gpt-5-6-sol`` while
    the catalog lists codex's own slug ``gpt-5.6-sol``. The launch translates
    between the two, so the pre-launch check must match by codex's vocabulary,
    not string equality — a raw membership test refuses a model this host serves.
    """
    import omnigent.harnesses.codex_native.app_server as codex_app_mod
    from omnigent.models import model_catalog_store
    from omnigent.runner import app as runner_app_mod
    from tests.runner.conftest import REAL_CODEX_LAUNCH_CATALOG

    session_id = "5b0c7e2a9d1f4c3b8e6a7d5f4c3b2a1e"
    thread_id = "019e96aa-0be2-7343-8d3b-6f914d60937f"
    override = "databricks-gpt-5-6-sol"
    monkeypatch.setattr(codex_native_bridge, "_BRIDGE_ROOT", tmp_path / "codex-bridge")
    monkeypatch.setenv("OMNIGENT_RUNNER_WORKSPACE", str(tmp_path / "workspace"))
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://ap.example")
    monkeypatch.delenv("DATABRICKS_CONFIG_PROFILE", raising=False)
    monkeypatch.setattr("omnigent.runner._entry._make_auth_token_factory", lambda: None)

    monkeypatch.setattr(
        codex_app_mod,
        "resolve_native_codex_launch",
        lambda *, model, spec=None, terminal_launch_args=(): codex_app_mod.NativeCodexLaunch(
            config_overrides=[], model=model, profile=None
        ),
    )
    monkeypatch.setattr(codex_app_mod, "codex_launch_catalog", REAL_CODEX_LAUNCH_CATALOG)

    async def _fake_probe(
        *,
        codex_path: str | None = None,
        launch: codex_app_mod.NativeCodexLaunch | None = None,
    ) -> list[dict[str, object]]:
        """Stand in for the real codex probe; unused on a store hit."""
        del codex_path, launch
        return [{"id": "gpt-5.6-sol", "model": "gpt-5.6-sol", "isDefault": True}]

    monkeypatch.setattr(codex_app_mod, "probe_codex_model_options", _fake_probe)
    fingerprint = codex_app_mod.codex_catalog_fingerprint(
        codex_app_mod.resolve_native_codex_launch(model=None)
    )
    # A fresh catalog carrying codex's own slug, not the gateway spelling.
    model_catalog_store.write_catalog(
        "codex-native",
        fingerprint,
        [{"id": "gpt-5.6-sol", "model": "gpt-5.6-sol", "isDefault": True}],
    )

    class _SnapshotServerClient:
        """Server client returning a resume snapshot with the gateway override."""

        async def get(self, url: str, **kwargs: Any) -> httpx.Response:
            """
            Return the session snapshot / item history the helper reads.

            :param url: Request path.
            :param kwargs: Request keyword arguments.
            :returns: HTTP 200 response.
            """
            del kwargs
            if url == f"/v1/sessions/{session_id}/items":
                return httpx.Response(
                    200,
                    json={
                        "data": [
                            {
                                "id": "b1649a5cbfec3f92bec12275c14f4b61",
                                "response_id": "codex_turn_1",
                                "type": "message",
                                "role": "user",
                                "content": [{"type": "input_text", "text": "remember this"}],
                            }
                        ],
                        "has_more": False,
                    },
                    request=httpx.Request("GET", url),
                )
            return httpx.Response(
                200,
                json={"model_override": override, "external_session_id": thread_id},
                request=httpx.Request("GET", url),
            )

    class _FakeCodexAppServer:
        """Minimal app-server object used by ``codex_terminal_env``."""

        codex_path = "/opt/codex/bin/codex"
        codex_cli_version: tuple[int, int, int] | None = (0, 145, 0)

        async def retrust_plugin_hooks(self, review_hook_count: int | None) -> list[str]:
            return []

        def __init__(self) -> None:
            """Initialize the fake app-server state."""
            self.env = {"OPENAI_API_KEY": "sk-test"}
            self.codex_home = tmp_path / "unconfigured-codex-home"
            self.listen_url: str | None = None
            self.started = False
            self.config_overrides: list[str] = []

        async def start(self) -> None:
            """Mark the fake app-server started."""
            self.started = True

        async def close(self) -> None:
            """No-op close."""

    app_server = _FakeCodexAppServer()
    build_calls: list[dict[str, Any]] = []

    def _fake_build_codex_native_server(**kwargs: Any) -> _FakeCodexAppServer:
        """
        Capture app-server construction.

        :param kwargs: Keyword arguments passed by the runner helper.
        :returns: Fake app-server.
        """
        build_calls.append(kwargs)
        app_server.codex_home = kwargs["codex_home"]
        return app_server

    class _UnexpectedDiscoveryClient:
        """App-server client that must not connect on a known-thread resume."""

        def __init__(self, *, ws_url: str, client_name: str) -> None:
            """
            :param ws_url: App-server WebSocket URL.
            :param client_name: JSON-RPC client name.
            """
            self.ws_url = ws_url
            self.client_name = client_name

        async def connect(self) -> None:
            """Fail if the resume path tries to discover a fresh thread."""
            raise AssertionError("resume path must not connect discovery client")

        async def close(self) -> None:
            """No-op close."""

    async def _fake_preload_thread(
        transport: str,
        loaded_thread_id: str,
        *,
        terminal_launch_args: list[str] | None = None,
        retain_client: bool = False,
        cwd: Path | None = None,
        model_provider: str | None = None,
        rollout_path: Path | None = None,
    ) -> None:
        """Accept preloading of the known Codex thread."""
        del transport, loaded_thread_id, terminal_launch_args

    async def _fake_forward_known_thread(**kwargs: Any) -> None:
        """Accept the known-thread forwarder invocation."""
        del kwargs

    class _FakeResourceRegistry(SessionResourceRegistry):
        """Resource registry that accepts the terminal launch."""

        async def launch_auxiliary_terminal(
            self,
            *,
            session_id: str,
            terminal_name: str,
            session_key: str,
            spec: Any,
            resource_role: str | None = None,
            parent_os_env: Any = None,
        ) -> SessionResourceView:
            """Accept the terminal launch request."""
            del terminal_name, session_key, spec, resource_role, parent_os_env
            return SessionResourceView(
                id="terminal_codex_main",
                type="terminal",
                session_id=session_id,
                name="Codex",
            )

    monkeypatch.setattr(
        codex_app_mod, "build_codex_native_server", _fake_build_codex_native_server
    )
    monkeypatch.setattr(codex_app_mod, "CodexAppServerClient", _UnexpectedDiscoveryClient)
    monkeypatch.setattr(codex_app_mod, "preload_codex_thread_for_resume", _fake_preload_thread)
    monkeypatch.setattr(runner_app_mod, "_codex_forward_known_thread", _fake_forward_known_thread)

    agent_spec = AgentSpec(
        spec_version=1,
        name="codex",
        executor=ExecutorSpec(type="omnigent", config={"harness": "codex-native"}),
    )
    try:
        await _auto_create_codex_terminal(
            session_id,
            _FakeResourceRegistry(),  # type: ignore[arg-type]
            lambda _sid, _evt: None,
            agent_spec=agent_spec,
            server_client=_SnapshotServerClient(),  # type: ignore[arg-type]
        )
        await asyncio.sleep(0)
    finally:
        runner_app_mod._AUTO_CODEX_APP_SERVERS.pop(session_id, None)

    # The gateway-spelled override was accepted (not refused) and passed
    # through to the launch, which translates it to codex's slug downstream.
    assert build_calls, "a servable override was refused as unknown"
    assert build_calls[0]["model"] == override


@pytest.mark.asyncio
@pytest.mark.parametrize("launch_fails", [False, True])
@pytest.mark.parametrize("rotated", [False, True], ids=["session-dir", "label-dir"])
async def test_codex_tui_recovery_preserves_live_control_plane(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, launch_fails: bool, rotated: bool
) -> None:
    """A lost TUI reattaches to the live app-server without cancelling the forwarder.

    The app-server owns thread state and the forwarder owns transcript delivery.
    Replacing only the TUI must not disturb either — even if the new TUI fails to
    launch. A rotated session's live bridge state sits in its bridge id label's
    directory, which is where the reattach has to look for it.
    """
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from omnigent.harnesses.codex_native.bridge import CodexNativeBridgeState
    from omnigent.memory_availability import with_memory_preference, without_memory_tools
    from omnigent.runner.native import orchestration as native
    from omnigent.runner.native.orchestration import (
        _CodexNativeLaunchConfig,
        _CodexNativeTuiLaunch,
    )

    session_id = "tui-recovery-test-session"
    bridge_id = _ROTATED_BRIDGE_ID if rotated else session_id
    server_url = "ws://127.0.0.1:9876"
    thread_id = "thread-live-1234"
    monkeypatch.setattr(codex_native_bridge, "_BRIDGE_ROOT", tmp_path)
    bridge_dir = codex_native_bridge.prepare_bridge_dir(bridge_id)
    codex_native_bridge.write_bridge_state(
        bridge_dir,
        CodexNativeBridgeState(
            session_id=session_id,
            socket_path=server_url,
            thread_id=thread_id,
            codex_home=str(tmp_path),
        ),
    )
    config = _CodexNativeLaunchConfig(
        workspace=tmp_path,
        policy_server_url="http://localhost",
        terminal_launch_args=None,
        model_override=None,
        external_session_id=thread_id,
        fork_source_id=None,
        fork_source_external_id=None,
        fork_carry_history=False,
        bypass_sandbox=False,
        bridge_id=_ROTATED_BRIDGE_ID if rotated else None,
    )
    fake_server = SimpleNamespace(
        proc=SimpleNamespace(returncode=None),
        listen_url=server_url,
        codex_home=tmp_path,
    )
    forwarder = asyncio.create_task(asyncio.Event().wait())
    monkeypatch.setitem(native._AUTO_CODEX_APP_SERVERS, session_id, fake_server)
    monkeypatch.setitem(native._AUTO_FORWARDER_TASKS, session_id, forwarder)
    monkeypatch.setattr(native, "_codex_native_launch_config", AsyncMock(return_value=config))
    cancel = AsyncMock()
    monkeypatch.setattr(native, "_cancel_auto_forwarder_task", cancel)
    fake_view = SessionResourceView(
        id="terminal_codex_main", type="terminal", session_id=session_id, name="Codex"
    )
    launch_result = _CodexNativeTuiLaunch(fake_view, None, None)
    launch = AsyncMock(return_value=launch_result)
    monkeypatch.setattr(native, "_launch_codex_native_tui", launch)
    spec = with_memory_preference(without_memory_tools(AgentSpec(spec_version=1), opted_out=True))
    bundle = tmp_path / "bundle"
    import_skill = bundle / "skills" / "import-memory"
    relay = AsyncMock()
    enabled = True
    transport = httpx.MockTransport(
        lambda request: httpx.Response(
            200,
            json=(
                {"enabled": enabled}
                if request.url.path == "/v1/settings/managed-memory"
                else {"features": {}}
            ),
        )
    )
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://ap.example") as client:
            result = await native._auto_create_codex_terminal(
                session_id,
                cast(Any, None),
                lambda *_: None,
                agent_spec=spec,
                bundle_dir=bundle,
                server_client=client,
                ensure_comment_relay=relay,
            )
            assert result is fake_view
            assert import_skill.is_symlink()
            relay.assert_awaited_once_with(
                session_id,
                explicit_bridge_dir=bridge_dir,
                await_notify=False,
                memory_suppressed=False,
            )
            enabled = False
            relay.reset_mock()
            launch.reset_mock()
            if launch_fails:
                launch.side_effect = RuntimeError("TUI launch failed")
            if launch_fails:
                with pytest.raises(RuntimeError, match="TUI launch failed"):
                    await native._auto_create_codex_terminal(
                        session_id,
                        cast(Any, None),
                        lambda *_: None,
                        agent_spec=spec,
                        bundle_dir=bundle,
                        server_client=client,
                        ensure_comment_relay=relay,
                    )
            else:
                result = await native._auto_create_codex_terminal(
                    session_id,
                    cast(Any, None),
                    lambda *_: None,
                    agent_spec=spec,
                    bundle_dir=bundle,
                    server_client=client,
                    ensure_comment_relay=relay,
                )
                assert result is fake_view
        assert not import_skill.exists()
        relay.assert_awaited_once_with(
            session_id, explicit_bridge_dir=bridge_dir, await_notify=False, memory_suppressed=True
        )
        cancel.assert_not_awaited()
        assert not forwarder.done()
        assert native._AUTO_CODEX_APP_SERVERS.get(session_id) is fake_server
        assert launch.await_count == 1
        assert launch.await_args is not None
        assert launch.await_args.kwargs["app_server"] is fake_server
        assert launch.await_args.kwargs["thread_id"] == thread_id
        assert launch.await_args.kwargs["bridge_dir"] == bridge_dir
    finally:
        forwarder.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await forwarder
        native._AUTO_CODEX_APP_SERVERS.pop(session_id, None)
        native._AUTO_FORWARDER_TASKS.pop(session_id, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("triggers_on", [True, False])
async def test_a_fresh_codex_launch_links_the_framework_skills_the_server_enables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, triggers_on: bool
) -> None:
    """A re-ensure reuses its bundle; the launch itself links what the server turns on now."""

    class _Stop(Exception):
        pass

    bundle = tmp_path / "bundle"
    linked: list[bool] = []

    def populate(_codex_home: Path, bundle_dir: Path, *_args: Any, **_kwargs: Any) -> None:
        linked.append((bundle_dir / "skills" / "orchestrator").is_symlink())
        raise _Stop

    monkeypatch.setattr(codex_native_bridge, "_BRIDGE_ROOT", tmp_path / "codex-bridge")
    monkeypatch.setenv("OMNIGENT_RUNNER_WORKSPACE", str(tmp_path))
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://ap.example")
    monkeypatch.setattr("omnigent.runner._entry._make_auth_token_factory", lambda: None)
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.process_registry.reap_codex_native_processes_for_state_dir",
        lambda _bridge_dir: None,
    )
    monkeypatch.setattr(
        "omnigent.inner.codex_executor.populate_codex_skills_from_bundle", populate
    )
    info = {"features": {"session_triggers": triggers_on}}
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json=info))
    async with httpx.AsyncClient(transport=transport, base_url="http://ap.example") as client:
        with pytest.raises(_Stop):
            await _auto_create_codex_terminal(
                uuid.uuid4().hex,
                cast(SessionResourceRegistry, object()),
                lambda _session_id, _event: None,
                server_client=client,
                agent_spec=AgentSpec(spec_version=1),
                bundle_dir=bundle,
            )
    assert linked == [triggers_on]


@pytest.mark.asyncio
async def test_a_recreated_codex_tui_follows_the_servers_session_triggers(tmp_path: Path) -> None:
    """The live-app-server path reconciles the persistent Codex home like a fresh launch."""
    from omnigent.runner.native.orchestration import _link_codex_framework_skills
    from omnigent.spec.types import ToolGroupsConfig

    spec = AgentSpec(
        spec_version=1,
        tool_groups=ToolGroupsConfig(
            journal=False, memory=False, spaces=False, scheduled_tasks=True
        ),
    )
    bundle, codex_home = tmp_path / "bundle", tmp_path / "codex-home"

    async def launch(triggers_on: bool) -> bool:
        info = {"features": {"session_triggers": triggers_on}}
        transport = httpx.MockTransport(lambda request: httpx.Response(200, json=info))
        # A new client per launch: the runner keeps each client's answer for a minute.
        async with httpx.AsyncClient(transport=transport, base_url="http://ap.example") as client:
            await _link_codex_framework_skills(
                uuid.uuid4().hex,
                bundle_dir=bundle,
                agent_spec=spec,
                server_client=client,
                codex_home=codex_home,
                skills_filter="all",
            )
        return (codex_home / "skills" / "orchestrator" / "SKILL.md").is_file()

    assert await launch(True)
    assert not await launch(False)
    assert await launch(True)
