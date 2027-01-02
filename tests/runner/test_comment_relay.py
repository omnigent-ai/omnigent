"""Tests for the claude-native comment-tool relay wiring in the runner.

These exercise the public runner HTTP surface — ``POST
/v1/sessions/{id}/resources/terminals`` and ``DELETE /v1/sessions/{id}`` —
to verify that launching a Claude terminal with ``bridge_inject_dir``
starts the per-session comment-tool relay (writing ``tool_relay.json``
into the bridge directory) and that deleting the session tears it down.

The full round-trip (Claude Code actually calling ``list_comments`` /
``update_comment`` over the MCP bridge) is covered by the e2e test
``tests/e2e/test_comment_tools_claude_native.py``; these unit tests cover
the runner-side wiring that the e2e test cannot pinpoint when it fails.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import shutil
import subprocess
import threading
import uuid
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from unittest.mock import DEFAULT, AsyncMock, Mock

import httpx
import pytest
from fastapi import FastAPI

from omnigent.entities.session_resources import (
    SessionResourceView,
    terminal_resource_id,
    terminal_resource_view,
)
from omnigent.harnesses.claude_native import bridge
from omnigent.harnesses.claude_native.bridge import (
    BRIDGE_ID_LABEL_KEY,
    bridge_dir_for_bridge_id,
    prepare_bridge_dir,
)
from omnigent.inner.datamodel import TerminalEnvSpec
from omnigent.runner import create_runner_app, native_file_observer
from omnigent.runner.native import ResolvedSpec
from omnigent.runner.native import orchestration as native_runtime
from omnigent.runner.resource_registry import SessionResourceRegistry
from omnigent.scheduled_context import SCHEDULED_RUN_HEADER
from omnigent.spec.types import (
    MEMORY_TOOL_NAMES,
    AgentSpec,
    ExecutorSpec,
    MCPServerConfig,
    ToolGroupsConfig,
    ToolsConfig,
)
from omnigent.terminals import TerminalListEntry, TerminalRegistry
from omnigent.terminals.pane_reaper import PaneRef
from tests.debug_log_helpers import capture_debug_rows
from tests.runner.conftest import _FakeProcessManager, _ScriptedHarnessClient, _sse
from tests.runner.helpers import NullServerClient, make_test_terminal_instance

# Matches ``_TOOL_RELAY_FILE`` in ``omnigent.harnesses.claude_native.bridge``.
_TOOL_RELAY_FILE = "tool_relay.json"


class _StubResourceRegistry:
    """Resource registry stub that returns a terminal view without spawning.

    The real :class:`SessionResourceRegistry` would launch an actual tmux
    terminal; this stub returns a valid resource view so the route reaches
    the ``bridge_inject_dir`` branch without side effects. ``terminal_registry``
    is ``None`` so ``_publish_tmux_target_for_bridge`` no-ops, keeping the test
    focused on the comment relay.
    """

    # _publish_tmux_target_for_bridge returns early when this is None.
    terminal_registry = None

    def __init__(self, tmp_path: Path) -> None:
        """
        Initialize the stub.

        :param tmp_path: Temporary directory returned as the default env root.
        :returns: None.
        """
        self._tmp_path = tmp_path

    def set_terminal_activity_publisher(
        self,
        publisher: Callable[[str, str], None],
    ) -> None:
        """
        Accept the terminal-activity publisher installed by the runner app.

        The stub never launches a real terminal, so it just retains the
        callback (unused) to satisfy ``create_runner_app``'s wiring.

        :param publisher: Callable ``(session_id, terminal_id) -> None``.
        :returns: None.
        """
        self._terminal_activity_publisher = publisher

    def wake_session_terminal_watchers(self, session_id: str) -> None:
        """
        Accept the turn-start wake the runner issues for every running status.

        The stub owns no terminals, so there is no idle watcher to wake.

        :param session_id: Session whose terminal watchers would be woken.
        :returns: None.
        """
        del session_id

    def set_session_background_publisher(
        self,
        publisher: Callable[[str, bool], None],
    ) -> None:
        """
        Accept the background-shell publisher installed by the runner app.

        The stub never launches a real terminal, so the callback stays unused.
        :returns: None.
        """
        del publisher

    def set_session_status_publisher(
        self,
        publisher: Callable[[str, str], None],
        *,
        accepts_inferred_status: Callable[[], bool] | None = None,
    ) -> None:
        """
        Accept the session-status publisher installed by the runner app.

        The stub never launches a real terminal, so it just retains the
        callback (unused) to satisfy ``create_runner_app``'s wiring.

        :param publisher: Callable ``(session_id, status) -> None``.
        :param accepts_inferred_status: Unused server capability check.
        :returns: None.
        """
        del accepts_inferred_status
        self._session_status_publisher = publisher

    def set_session_failure_publisher(self, publisher: Callable[[str, str], None]) -> None:
        self._session_failure_publisher = publisher

    def set_terminal_exit_publisher(
        self,
        publisher: Callable[[Any], None],
    ) -> None:
        """
        Accept the terminal-exit publisher installed by the runner app.

        :param publisher: Callable receiving a terminal-exit event.
        :returns: None.
        """
        self._terminal_exit_publisher = publisher

    def note_terminal_control_request(self, session_id: str, action: str) -> None:
        """No terminal is running, so control requests have no lifecycle evidence."""

    def note_session_turn_started(self, session_id: str) -> None:
        """No terminal is running, so turns have no lifecycle evidence."""

    def uses_copy_on_write(self, session_id: str) -> bool:
        """The stub has no sandbox environment."""
        return False

    def session_has_background_agents(self, session_id: str) -> bool:
        """No terminal is running, so no background agent outlives a turn."""
        return False

    def compute_default_env_root(self, session_id: str, agent_spec: Any) -> str:
        """
        Return a fixed env root for the launched terminal.

        :param session_id: Session/conversation identifier (unused).
        :param agent_spec: Resolved agent spec (unused).
        :returns: The temp directory path as a string.
        """
        del session_id, agent_spec
        return str(self._tmp_path)

    async def launch_required_terminal(
        self,
        session_id: str,
        terminal_name: str,
        session_key: str,
        spec: TerminalEnvSpec,
        cwd_override: str | None = None,
        sandbox_override: str | None = None,
        parent_os_env: object | None = None,
        resource_role: str | None = None,
    ) -> SessionResourceView:
        """Return a required terminal resource view for a fake instance."""
        return await self._launch(
            session_id=session_id,
            terminal_name=terminal_name,
            session_key=session_key,
            spec=spec,
            cwd_override=cwd_override,
            sandbox_override=sandbox_override,
            parent_os_env=parent_os_env,
            resource_role=resource_role,
        )

    async def launch_auxiliary_terminal(
        self,
        session_id: str,
        terminal_name: str,
        session_key: str,
        spec: TerminalEnvSpec,
        cwd_override: str | None = None,
        sandbox_override: str | None = None,
        parent_os_env: object | None = None,
        resource_role: str | None = None,
    ) -> SessionResourceView:
        """Return an auxiliary terminal resource view for a fake instance."""
        return await self._launch(
            session_id=session_id,
            terminal_name=terminal_name,
            session_key=session_key,
            spec=spec,
            cwd_override=cwd_override,
            sandbox_override=sandbox_override,
            parent_os_env=parent_os_env,
            resource_role=resource_role,
        )

    async def _launch(
        self,
        *,
        session_id: str,
        terminal_name: str,
        session_key: str,
        spec: TerminalEnvSpec,
        cwd_override: str | None = None,
        sandbox_override: str | None = None,
        parent_os_env: object | None = None,
        resource_role: str | None = None,
    ) -> SessionResourceView:
        """
        Return a terminal resource view for a fake instance.

        :param session_id: Session/conversation identifier.
        :param terminal_name: Terminal name from the request, e.g. ``"claude"``.
        :param session_key: Per-launch terminal key, e.g. ``"main"``.
        :param spec: Terminal environment spec (unused in the stub).
        :param cwd_override: Optional cwd override (unused).
        :param sandbox_override: Optional sandbox override (unused).
        :param parent_os_env: Agent's ``os_env`` threaded through by the
            runner so the launched terminal can inherit the sandbox
            (unused in the stub).
        :param resource_role: Runner-private role marker (e.g.
            ``"claude-native"``) for the bridge-inject path (unused in
            the stub).
        :returns: Terminal resource view for the fake instance.
        """
        del spec, cwd_override, sandbox_override, parent_os_env, resource_role
        instance = make_test_terminal_instance(terminal_name, session_key, self._tmp_path)
        return terminal_resource_view(
            session_id,
            TerminalListEntry(
                terminal_name=terminal_name,
                session_key=session_key,
                instance=instance,
            ),
        )

    async def cleanup_session(self, session_id: str) -> None:
        """
        No-op session cleanup invoked by ``DELETE /v1/sessions/{id}``.

        :param session_id: Session/conversation identifier (unused).
        :returns: None.
        """
        del session_id


@dataclass
class _RelayEnv:
    """
    Per-test environment for the comment-relay route tests.

    :param session_id: Unique session id, e.g. ``"conv_ab12cd34ef56"``.
    :param bridge_dir: Bridge directory derived from ``session_id``.
    :param client: HTTP client pointed at the runner app.
    """

    session_id: str
    bridge_dir: Path
    client: httpx.AsyncClient


@pytest.fixture(autouse=True)
def _skip_tools_changed_notification(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    Neutralize the cold-path ``notifications/tools/list_changed`` post.

    A ``bridge_inject_dir`` launch makes the runner's
    ``_ensure_comment_relay_started`` fire ``post_tools_changed`` as a
    fire-and-forget executor task (the cold path, ``await_notify=False``).
    These unit tests stub the terminal, so no real Claude Code MCP bridge
    ever publishes ``server.json`` — ``post_tools_changed`` then spins in
    ``_wait_for_server_info`` for the full 30s ``_TOOLS_CHANGED_READY_TIMEOUT_S``
    before giving up. The notify runs in the default ``ThreadPoolExecutor``,
    so the call returns instantly but the worker thread stays stuck; at
    teardown the event loop's ``shutdown_default_executor(wait=True)`` joins
    that thread, making every relay test's teardown take ~30s.

    The relay wiring these tests cover (``tool_relay.json`` written, socket
    bound, idempotency, teardown unlink) does not involve the notification —
    the real notify round-trip is covered by
    ``tests/e2e/test_comment_tools_claude_native.py`` — so stubbing it to a
    no-op removes the dead wait without weakening coverage. Mirrors the
    established stub in ``tests/runner/test_app_sessions_native.py``.
    """

    def _noop(*args: object, **kwargs: object) -> None:
        del args, kwargs

    # The runner imports the name from this module at call time, so patching
    # the module attribute is picked up by _ensure_comment_relay_started.
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge.post_tools_changed", _noop)


@pytest.fixture
def app(tmp_path: Path, request: pytest.FixtureRequest) -> FastAPI:
    """
    Build a runner app with a non-spawning resource registry stub.

    :param tmp_path: Pytest temp directory used for the stub env root.
    :returns: The runner FastAPI app.
    """
    return create_runner_app(
        resource_registry=_StubResourceRegistry(tmp_path),
        server_client=NullServerClient(),  # type: ignore[arg-type]
        runner_workspace=tmp_path if getattr(request, "param", False) else None,
    )


@pytest.fixture
async def client(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    """
    Yield an HTTP client bound to the runner app via ASGI transport.

    :param app: The runner FastAPI app.
    :yields: An ``httpx.AsyncClient`` for the runner.
    """
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://runner") as c:
        yield c


@pytest.fixture
async def relay_env(tmp_path: Path, client: httpx.AsyncClient) -> AsyncIterator[_RelayEnv]:
    """
    Prepare a bridge directory for a unique session and clean it up.

    ``start_tool_relay`` writes ``tool_relay.json`` into the bridge dir but
    does not create it, so this mirrors what ``omnigent claude`` does on
    the client (``prepare_bridge_dir``) before the terminal launches. On
    teardown it deletes the session (closing any relay and unbinding its
    localhost socket) and removes the bridge dir so tests do not leak.

    :param tmp_path: Pytest temp directory used as the bridge workspace.
    :param client: HTTP client bound to the runner app.
    :yields: A :class:`_RelayEnv` for the test.
    """
    session_id = f"conv_{uuid.uuid4().hex[:12]}"
    bridge_dir = bridge_dir_for_bridge_id(session_id)
    prepare_bridge_dir(session_id, workspace=tmp_path)
    try:
        yield _RelayEnv(session_id=session_id, bridge_dir=bridge_dir, client=client)
    finally:
        with contextlib.suppress(httpx.HTTPError):
            await client.delete(f"/v1/sessions/{session_id}")
        shutil.rmtree(bridge_dir, ignore_errors=True)


async def _launch_terminal(
    client: httpx.AsyncClient,
    session_id: str,
    *,
    bridge_inject_dir: bool,
) -> httpx.Response:
    """
    POST the claude terminal-launch request used by ``omnigent claude``.

    :param client: HTTP client bound to the runner app.
    :param session_id: Session/conversation identifier.
    :param bridge_inject_dir: When ``True``, set the ``bridge_inject_dir``
        opt-in that gates the comment-relay start (the claude-native signal).
    :returns: The route response.
    """
    body: dict[str, Any] = {"terminal": "claude", "session_key": "main"}
    if bridge_inject_dir:
        body["bridge_inject_dir"] = True
    return await client.post(
        f"/v1/sessions/{session_id}/resources/terminals",
        json=body,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("rejected", [False, True])
@pytest.mark.parametrize("command", ["claude", "/opt/tools/claude-pinned"])
async def test_cli_caller_settings_reach_terminal_preparation(
    relay_env: _RelayEnv,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    rejected: bool,
    command: str,
) -> None:
    from omnigent.harnesses.claude_native import main as cli
    from omnigent.harnesses.claude_native import settings_validation as validation
    from omnigent.host.harness_startup import env_wrapper_launch
    from omnigent.inner.terminal import TerminalInstance

    monkeypatch.chdir(tmp_path)
    validator = AsyncMock()
    if rejected:
        validator.side_effect = validation.CallerSettingsError(
            validation.CallerSettingsErrorReason.INVALID_SETTINGS
        )
    monkeypatch.setattr(validation, "validate_caller_settings", validator)
    instances = []
    original = _StubResourceRegistry.launch_required_terminal

    async def launch(self, *, prepare_terminal, **kwargs):
        spec = kwargs["spec"]
        private = tmp_path / "terminal"
        private.mkdir(mode=0o700)
        instance = TerminalInstance(
            name="claude",
            session_key="main",
            command=spec.command,
            args=list(spec.args),
            private_dir=private,
            socket_path=private / "tmux.sock",
            os_env=Mock(cwd=tmp_path),
            inherit_env=False,
            env=spec.env,
        )
        instances.append(instance)
        try:
            await prepare_terminal(instance)
        except BaseException:
            await instance.close()
            raise
        return await original(self, **kwargs)

    monkeypatch.setattr(_StubResourceRegistry, "launch_required_terminal", launch)
    if command != "claude" and not rejected:
        monkeypatch.setattr(
            cli,
            "resolve_claude_launch",
            lambda selected, args: ("env", ["-S", f"{selected} --verbose", *args]),
        )
    body = cli._claude_terminal_request(
        (
            "--settings",
            '{"env":{"CONFIGURED":"preserved"}}',
            "--settings",
            '{"env":{"CALLER_VALUE":"preserved"}}',
        ),
        command=command,
        bridge_dir=relay_env.bridge_dir,
    )
    response = await relay_env.client.post(
        f"/v1/sessions/{relay_env.session_id}/resources/terminals",
        json=body,
    )
    assert len(instances) == 1
    instance = instances[0]
    assert validator.await_args.kwargs["selected_command"] == command
    if instance.command == "env":
        wrapper = env_wrapper_launch(
            "env", validator.await_args.kwargs["wrapper_prefix"], instance.env
        )
        assert wrapper is not None and wrapper.args == []
    if rejected:
        assert response.status_code == 412
        assert "Claude rejected the merged caller settings" in response.json()["error"]["message"]
        assert not instance.private_dir.exists()
        assert not (relay_env.bridge_dir / _TOOL_RELAY_FILE).exists()
    else:
        assert response.status_code == 200
        settings_index = max(
            index for index, value in enumerate(instance.args) if value == "--settings"
        )
        output = Path(instance.args[settings_index + 1])
        assert json.loads(output.read_text())["env"]["CALLER_VALUE"] == "preserved"
        assert json.loads(output.read_text())["env"]["CONFIGURED"] == "preserved"
        assert "UserPromptSubmit" in json.loads(output.read_text())["hooks"]
        await instance.close()
        assert not output.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("scheduled", [False, True])
async def test_terminal_launch_with_bridge_inject_advertises_comment_tools(
    relay_env: _RelayEnv,
    monkeypatch: pytest.MonkeyPatch,
    scheduled: bool,
) -> None:
    """The session relay and its notifier must not retain the launching occurrence."""
    started = bridge.start_tool_relay
    notified = threading.Event()

    def start(**kwargs):
        logging.getLogger("omnigent.runner.test").info("session relay started")
        return started(**kwargs)

    def notify(*args, **kwargs):
        logging.getLogger("omnigent.runner.test").info("session relay notified")
        notified.set()

    monkeypatch.setattr(bridge, "start_tool_relay", start)
    monkeypatch.setattr(bridge, "post_tools_changed", notify)
    if scheduled:
        relay_env.client.headers[SCHEDULED_RUN_HEADER] = json.dumps(
            {
                "task_id": "task",
                "run_id": "run",
                "task_workspace_id": 7,
                "scheduled_at": 1000,
                "target": "connected_host",
                "session_mode": "continue",
            }
        )
    with capture_debug_rows("runner") as rows:
        resp = await _launch_terminal(
            relay_env.client, relay_env.session_id, bridge_inject_dir=True
        )
        assert await asyncio.to_thread(notified.wait, 5)
    relay_env.client.headers.pop(SCHEDULED_RUN_HEADER, None)
    probes = [
        row
        for row in rows
        if row["message"] in {"session relay started", "session relay notified"}
    ]
    assert len(probes) == 2
    assert all("run_id" not in row["attributes"] for row in probes)
    assert resp.status_code == 200, f"terminal launch failed: {resp.text}"

    relay_file = relay_env.bridge_dir / _TOOL_RELAY_FILE
    # The relay advertisement must exist: the bridge_inject_dir branch of
    # create_session_terminal called _ensure_comment_relay_started. If it is
    # missing, the wiring (gate or start) is broken and the bridge would never
    # expose the relay tools to Claude.
    assert relay_file.exists(), "tool_relay.json was not written by the relay"
    info = json.loads(relay_file.read_text())

    tools_by_name = {t["name"]: t for t in info["tools"]}
    # The framework comment tools, read-only session-discovery tools
    # (sys_session_list / sys_session_get_history / sys_session_get_info),
    # read-only agent tools (sys_agent_list / sys_agent_get /
    # sys_agent_download), policy tools (sys_add_policy /
    # sys_policy_registry) — claude-native ignores the harness tool
    # schemas, so this relay is the only surface that reaches Claude Code.
    # All are routed through the AP server's /mcp endpoint for policy
    # enforcement. The opt-in spawn writes (sys_session_send/close/create)
    # are absent here because this fixture's session has no resolvable
    # spec — the fallback can't evaluate the (tools.agents | spawn) gate;
    # specs that opt in get them via the ToolManager-derived branch. The
    # OS tools (sys_os_*) are absent too: native harnesses use their own
    # shell and file tools.
    # No more, no less: a missing entry means the schema loop dropped a class;
    # an extra entry means an unintended tool leaked into the relay.
    assert set(tools_by_name) == {
        "list_comments",
        "update_comment",
        "sys_session_list",
        "sys_session_get_history",
        "sys_session_get_info",
        "sys_session_compact",
        "sys_session_rename",
        "sys_scheduled_run_report",
        "sys_session_message",
        "sys_project_list",
        "sys_session_update",
        "sys_project_update",
        "sys_session_link_pr",
        "ui_open_file",
        "sys_agent_list",
        "sys_agent_get",
        "sys_agent_download",
        "sys_add_policy",
        "sys_policy_registry",
    }
    # Parameters must be the real schemas from the tool classes — proving
    # get_schema() flowed through rather than an empty placeholder. "status"
    # is a real list_comments filter; "comment_id" is required by update_comment;
    # "conversation_id" is the sys_session_get_history arg the runner dispatch matches.
    assert "status" in tools_by_name["list_comments"]["parameters"]["properties"]
    assert "comment_id" in tools_by_name["update_comment"]["parameters"]["properties"]
    assert (
        "conversation_id" in tools_by_name["sys_session_get_history"]["parameters"]["properties"]
    )
    assert tools_by_name["sys_session_message"]["parameters"]["required"] == [
        "session_id",
        "message",
    ]
    assert tools_by_name["sys_session_link_pr"]["parameters"]["required"] == ["url"]
    assert tools_by_name["ui_open_file"]["parameters"]["required"] == ["path"]
    assert tools_by_name["ui_open_file"]["parameters"]["additionalProperties"] is False
    # A url + token prove the localhost relay HTTP server actually started
    # (start_tool_relay bound a socket), not just that a file was written.
    assert info["url"].startswith("http://127.0.0.1:")
    assert info["token"]


@pytest.mark.parametrize("app", [True], indirect=True)
async def test_native_observer_uses_first_original_and_skips_git_reads(
    relay_env: _RelayEnv,
    app: FastAPI,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> None:
    resources = SessionResourceRegistry(runner_workspace=tmp_path)
    environment = resources.resolve_environment(relay_env.session_id, "default")
    request.addfinalizer(environment.close)
    monkeypatch.setattr(
        app.state.session_resource_registry,
        "resolve_environment",
        resources.resolve_environment,
        raising=False,
    )
    start = Mock(wraps=bridge.start_tool_relay)
    read_file = environment.read
    read = AsyncMock(wraps=read_file)
    resolve = Mock(wraps=native_file_observer.resolve_native_original)
    monkeypatch.setattr(bridge, "start_tool_relay", start)
    monkeypatch.setattr(environment, "read", read)
    monkeypatch.setattr(native_file_observer, "resolve_native_original", resolve)
    response = await _launch_terminal(
        relay_env.client, relay_env.session_id, bridge_inject_dir=True
    )
    assert response.status_code == 200, response.text
    observe = start.call_args.kwargs["file_change_observer"]

    async def patch_file(path: str, patch: str, started: asyncio.Event | None = None) -> None:
        if started is not None:
            started.set()
        await observe(
            {
                "hook_event_name": "PostToolUse",
                "tool_name": "apply_patch",
                "tool_input": {
                    "changes": [{"path": path, "kind": {"type": "update"}, "diff": patch}]
                },
            }
        )

    registry = app.state.filesystem_registry
    events: asyncio.Queue[dict[str, object]] = asyncio.Queue()
    app.state.session_event_queues[relay_env.session_id] = events
    for path in ("failed.txt", "continued.txt"):
        (tmp_path / path).write_text("first\n")
    read.side_effect = [OSError("helper startup failed"), DEFAULT]
    await observe(
        {
            "hook_event_name": "PostToolUse",
            "tool_name": "apply_patch",
            "tool_input": {
                "changes": [
                    {"path": path, "kind": "update", "diff": "@@ -1 +1 @@\n-old\n+first\n"}
                    for path in ("failed.txt", "continued.txt")
                ]
            },
        }
    )
    read.side_effect = None
    # The recovered original adds a read of the patched text for the revert check.
    assert read.await_count == 3
    assert resolve.call_count == 1
    for path in ("failed.txt", "continued.txt"):
        record = registry.get_changed_file(relay_env.session_id, path)
        assert record is not None and record["status"] == "modified"
    assert registry.get_baseline("continued.txt") == "old\n"
    assert events.get_nowait() == {
        "type": "session.changed_files.invalidated",
        "session_id": relay_env.session_id,
        "environment_id": "default",
    }
    read.reset_mock()
    resolve.reset_mock()
    (tmp_path / "failed.txt").write_text("second\n")
    await patch_file("failed.txt", "@@ -1 +1 @@\n-first\n+second\n")
    read.assert_not_awaited()
    resolve.assert_not_called()
    assert not registry.needs_snapshot("failed.txt")
    assert registry.get_baseline("failed.txt") is None

    first_read_started = asyncio.Event()
    release_first_read = asyncio.Event()
    second_event_started = asyncio.Event()

    async def gated_read(*args: Any, **kwargs: Any) -> Any:
        result = await read_file(*args, **kwargs)
        if not first_read_started.is_set():
            first_read_started.set()
            await release_first_read.wait()
        return result

    read.side_effect = gated_read
    for path, first_patch, original in (
        ("known.txt", "@@ -1 +1 @@\n-old\n+first\n", "old\n"),
        ("unknown.txt", "incomplete patch", None),
    ):
        first_read_started.clear()
        release_first_read.clear()
        second_event_started.clear()
        reads_before = read.await_count
        (tmp_path / path).write_text("first\n")
        tasks = [asyncio.create_task(patch_file(path, first_patch))]
        try:
            await asyncio.wait_for(first_read_started.wait(), timeout=5)
            (tmp_path / path).write_text("second\n")
            tasks.append(
                asyncio.create_task(
                    patch_file(path, "@@ -1 +1 @@\n-first\n+second\n", second_event_started)
                )
            )
            await asyncio.wait_for(second_event_started.wait(), timeout=5)
            assert read.await_count == reads_before + 1
        finally:
            release_first_read.set()
            await asyncio.wait_for(asyncio.gather(*tasks), timeout=5)
        assert app.state.filesystem_registry.get_baseline(path) == original
        record = app.state.filesystem_registry.get_changed_file(relay_env.session_id, path)
        assert record is not None and record["status"] == "modified"
    assert resolve.call_count == 2
    assert read.await_count == 4
    for call in read.await_args_list:
        assert call.kwargs == {"max_bytes": 1_048_576, "regular_only": True}
    subprocess.run(["git", "init", str(tmp_path / "repo")], check=True, capture_output=True)
    await patch_file("repo/file.txt", "@@ -1 +1 @@\n-old\n+new\n")
    assert resolve.call_count == 2
    assert read.await_count == 4

    for path in ("known.txt", "unknown.txt"):
        (tmp_path / path).write_text("old\n")
        await patch_file(path, "@@ -1 +1 @@\n-second\n+old\n")
    assert registry.get_changed_file(relay_env.session_id, "known.txt") is None
    record = registry.get_changed_file(relay_env.session_id, "unknown.txt")
    assert record is not None and record["status"] == "modified"

    edit = {"hook_event_name": "PostToolUse", "tool_name": "Edit", "tool_input": {}}
    (tmp_path / "edited.txt").write_text("after\n")
    await observe(
        {**edit, "tool_response": {"filePath": "edited.txt", "originalFile": "before\n"}}
    )
    record = registry.get_changed_file(relay_env.session_id, "edited.txt")
    assert record is not None and record["status"] == "modified"
    (tmp_path / "edited.txt").write_text("before\n")
    await observe({**edit, "tool_response": {"filePath": "edited.txt", "originalFile": "after\n"}})
    assert registry.get_changed_file(relay_env.session_id, "edited.txt") is None

    # A truncated or base64 read of these files would equal their original.
    for path, original, content in (
        ("grown.txt", "x" * 1_048_576, b"x" * 1_048_577),
        ("binary.txt", "AAE=", b"\0\1"),
    ):
        (tmp_path / path).write_bytes(content)
        await observe({**edit, "tool_response": {"filePath": path, "originalFile": original}})
        record = registry.get_changed_file(relay_env.session_id, path)
        assert record is not None and record["status"] == "modified"


@pytest.mark.asyncio
async def test_terminal_launch_without_bridge_inject_starts_no_relay(
    relay_env: _RelayEnv,
) -> None:
    """A plain terminal launch (no opt-in) must not start the comment relay."""
    resp = await _launch_terminal(relay_env.client, relay_env.session_id, bridge_inject_dir=False)
    assert resp.status_code == 200, f"terminal launch failed: {resp.text}"

    relay_file = relay_env.bridge_dir / _TOOL_RELAY_FILE
    # No bridge_inject_dir means no claude-native signal, so the relay must not
    # start. If this file exists, the gate fired for a non-claude-native launch
    # (e.g. a codex terminal would wrongly get a claude relay).
    assert not relay_file.exists(), "relay started without the bridge_inject_dir opt-in"


@pytest.mark.asyncio
async def test_session_delete_removes_comment_relay(relay_env: _RelayEnv) -> None:
    """Deleting the session closes the relay and removes tool_relay.json."""
    resp = await _launch_terminal(relay_env.client, relay_env.session_id, bridge_inject_dir=True)
    assert resp.status_code == 200
    relay_file = relay_env.bridge_dir / _TOOL_RELAY_FILE
    assert relay_file.exists()  # precondition: relay is up

    del_resp = await relay_env.client.delete(f"/v1/sessions/{relay_env.session_id}")
    assert del_resp.status_code == 200, f"delete failed: {del_resp.text}"

    # ClaudeNativeToolRelay.close() unlinks tool_relay.json and shuts the HTTP
    # server down. If the file remains, delete_session did not close the relay,
    # leaking a localhost socket and a stale advertisement for the next session.
    assert not relay_file.exists(), "tool_relay.json survived session deletion"


@pytest.mark.asyncio
async def test_repeated_terminal_launch_keeps_single_relay(relay_env: _RelayEnv) -> None:
    """A second bridge_inject_dir launch reuses the relay instead of rebinding."""
    first = await _launch_terminal(relay_env.client, relay_env.session_id, bridge_inject_dir=True)
    assert first.status_code == 200
    relay_file = relay_env.bridge_dir / _TOOL_RELAY_FILE
    first_url = json.loads(relay_file.read_text())["url"]

    second = await _launch_terminal(relay_env.client, relay_env.session_id, bridge_inject_dir=True)
    assert second.status_code == 200
    second_url = json.loads(relay_file.read_text())["url"]

    # The relay URL (its bound port) must be unchanged. A different port means
    # _ensure_comment_relay_started bound a second relay instead of
    # short-circuiting on the _session_comment_relays guard — which would leak
    # the first relay's HTTP server and socket.
    assert second_url == first_url, (
        f"second launch rebound the relay ({first_url!r} -> {second_url!r}); "
        f"the idempotency guard did not hold"
    )


class _ReapableStubResourceRegistry(_StubResourceRegistry):
    """Stub with a terminal registry, so the runner wires its idle pane reaper."""

    def __init__(self, tmp_path: Path) -> None:
        super().__init__(tmp_path)
        self.terminal_registry = TerminalRegistry()  # type: ignore[assignment]

    async def close_terminal(self, session_id: str, terminal_id: str) -> bool:
        """The stub launched no pane, so there is nothing to close."""
        del session_id, terminal_id
        return True


@pytest.mark.asyncio
async def test_idle_pane_reap_closes_comment_relay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reaping an idle pane closes its relay; the next launch starts a fresh one."""
    started_relays: list[bridge.ClaudeNativeToolRelay] = []
    start_tool_relay = bridge.start_tool_relay

    def start(**kwargs):
        relay = start_tool_relay(**kwargs)
        started_relays.append(relay)
        return relay

    monkeypatch.setattr(bridge, "start_tool_relay", start)
    app = create_runner_app(
        resource_registry=_ReapableStubResourceRegistry(tmp_path),
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    reaper = app.state.native_pane_reaper
    assert reaper is not None
    session_id = f"conv_{uuid.uuid4().hex[:12]}"
    bridge_dir = bridge_dir_for_bridge_id(session_id)
    prepare_bridge_dir(session_id, workspace=tmp_path)
    relay_file = bridge_dir / _TOOL_RELAY_FILE
    pane = PaneRef(
        session_id, terminal_resource_id("claude", "main"), "claude", tmp_path / "tmux.sock"
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://runner") as client:
        try:
            resp = await _launch_terminal(client, session_id, bridge_inject_dir=True)
            assert resp.status_code == 200, resp.text
            relay_socket = started_relays[0]._httpd.socket

            await reaper._reap(pane)
            # A surviving relay keeps a listening socket per reaped session
            # until the session is deleted, exhausting the runner's descriptors.
            assert not relay_file.exists(), "tool_relay.json survived the idle reap"
            # Another worker may already have reused the released pool port.
            assert relay_socket.fileno() == -1

            resp = await _launch_terminal(client, session_id, bridge_inject_dir=True)
            assert resp.status_code == 200, resp.text
            # The relay binds from a fixed port range, so the new one may reuse the port.
            async with httpx.AsyncClient() as probe:
                await probe.get(json.loads(relay_file.read_text())["url"], timeout=2.0)
        finally:
            with contextlib.suppress(httpx.HTTPError):
                await client.delete(f"/v1/sessions/{session_id}")
            shutil.rmtree(bridge_dir, ignore_errors=True)


@pytest.mark.asyncio
async def test_claude_launch_starts_the_comment_relay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every Claude launch starts the relay, including the Terminal view's re-create
    of a reaped pane, which runs no turn that would start it."""
    launched: list[str] = []
    relay_starts: list[str] = []

    async def launch(session_id: str, *args: object, **kwargs: object) -> str:
        del args, kwargs
        launched.append(session_id)
        if session_id == "conv_launch_fails":
            raise RuntimeError("tmux launch failed")
        return "terminal view"

    async def ensure_comment_relay(session_id: str, **kwargs: object) -> None:
        del kwargs
        relay_starts.append(session_id)

    monkeypatch.setattr(native_runtime, "_auto_create_claude_terminal", launch)
    for session_id in ("conv_relaunched", "conv_launch_fails"):
        ctx = native_runtime.NativeLaunchContext(
            session_id=session_id,
            resource_registry=_StubResourceRegistry(tmp_path),  # type: ignore[arg-type]
            publish_event=lambda *_args: None,
            server_client=NullServerClient(),  # type: ignore[arg-type]
            ensure_comment_relay=ensure_comment_relay,
        )
        with contextlib.suppress(RuntimeError):
            await native_runtime._launch_claude(ctx)
    await asyncio.gather(*native_runtime._CLAUDE_RELAY_START_TASKS)

    assert launched == ["conv_relaunched", "conv_launch_fails"]
    assert relay_starts == ["conv_relaunched"], "the relay must start only after a launch"


@pytest.mark.asyncio
async def test_relay_executor_routes_through_omnigent_in_omnigent_mode(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Route relay tool execution through Omnigent ``/mcp`` for policy enforcement.

    Verifies that when the runner is configured with a server_client (AP mode),
    the ``_relay_tool_executor`` closure routes calls through
    :class:`~omnigent.runner.proxy_mcp_manager.ProxyMcpManager` instead of
    dispatching directly to comment/session-query handlers.  Policy enforcement
    on these relay tools was previously bypassed; this test pins the fix.
    """
    import omnigent.harnesses.claude_native.bridge as _bridge_mod

    # Records every POST sent to the fake Omnigent server.
    ap_mcp_posts: list[dict[str, Any]] = []

    class _FakeApClient:
        """Fake Omnigent server client that captures /mcp calls and returns a fixed result.

        Appends each POST request body to the outer ``ap_mcp_posts`` list via
        closure so the test can assert on what was sent to the Omnigent server.
        """

        async def get(
            self, url: str, *, timeout: float = 10.0, params: dict[str, str] | None = None
        ) -> httpx.Response:
            """Return a session snapshot with no labels so bridge_id falls back to session_id.

            :param url: Request URL (unused beyond the response).
            :param timeout: Request timeout (unused).
            :returns: 200 response with an empty labels dict.
            """
            del timeout
            req = httpx.Request("GET", f"http://ap-server{url}")
            return httpx.Response(200, json={"labels": {}}, request=req)

        async def post(
            self,
            url: str,
            *,
            json: dict[str, Any],
            timeout: float = 60.0,
            headers: dict[str, str] | None = None,
        ) -> httpx.Response:
            """Record the request and return a valid MCP tools/call response.

            :param url: Target URL, e.g. ``"/v1/sessions/conv_x/mcp"``.
            :param json: JSON-RPC 2.0 request body.
            :param timeout: Request timeout (unused).
            :returns: 200 response with a fixed MCP result.
            """
            del timeout
            ap_mcp_posts.append({"url": url, "json": json})
            req = httpx.Request("POST", f"http://ap-server{url}")
            return httpx.Response(
                200,
                json={
                    "result": {
                        "content": [{"type": "text", "text": '{"items": []}'}],
                        "isError": False,
                    }
                },
                request=req,
            )

    # Intercept start_tool_relay to capture the _relay_tool_executor callback
    # before it's wired into the HTTP relay server.
    captured_executors: list[Any] = []
    _real_start = _bridge_mod.start_tool_relay

    def _capturing_relay(**kwargs: Any) -> Any:
        """Wrap start_tool_relay to capture the tool_executor callback.

        :param kwargs: Forwarded to the real start_tool_relay.
        :returns: The real relay handle.
        """
        captured_executors.append(kwargs["tool_executor"])
        return _real_start(**kwargs)

    monkeypatch.setattr(_bridge_mod, "start_tool_relay", _capturing_relay)
    # The autouse _skip_tools_changed_notification fixture already stubs
    # post_tools_changed to a no-op for every test in this module, so no
    # local suppression is needed here.

    session_id = f"conv_{uuid.uuid4().hex[:12]}"
    bridge_dir = bridge_dir_for_bridge_id(session_id)
    prepare_bridge_dir(session_id, workspace=tmp_path)

    try:
        app = create_runner_app(
            resource_registry=_StubResourceRegistry(tmp_path),
            server_client=_FakeApClient(),  # type: ignore[arg-type]  # duck-typed for test
            process_manager=_FakeProcessManager(_ScriptedHarnessClient([])),
        )
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://runner") as c:
            resp = await c.post(
                f"/v1/sessions/{session_id}/resources/terminals",
                json={"terminal": "claude", "session_key": "main", "bridge_inject_dir": True},
            )
            assert resp.status_code == 200, f"terminal launch failed: {resp.text}"

        # start_tool_relay must have fired exactly once — one terminal launch,
        # one relay. 0 means _ensure_comment_relay_started never called
        # start_tool_relay (wiring broken); >1 means multiple relays were
        # started for a single session (idempotency guard broken).
        assert len(captured_executors) == 1, (
            f"Expected start_tool_relay called once, got {len(captured_executors)}. "
            "0 means relay wiring is broken; >1 means idempotency guard failed."
        )
        executor = captured_executors[0]

        # Call the relay executor directly (simulates Claude Code invoking list_comments).
        result = await executor("list_comments", {"status": "pending"})

        # In Omnigent mode the executor must have POSTed a tools/call JSON-RPC to the
        # Omnigent server's /mcp endpoint, not called the direct comment handler.
        mcp_call = next(
            (
                r
                for r in ap_mcp_posts
                if "/mcp" in r["url"] and r["json"].get("method") == "tools/call"
            ),
            None,
        )
        assert mcp_call is not None, (
            "No tools/call request reached the Omnigent /mcp endpoint. "
            "The relay executor is bypassing ProxyMcpManager and policy enforcement."
        )
        # Tool name and arguments must be forwarded verbatim.
        assert mcp_call["json"]["params"]["name"] == "list_comments", (
            "Wrong tool name forwarded; policy would be evaluated against the wrong tool."
        )
        assert mcp_call["json"]["params"]["arguments"] == {"status": "pending"}, (
            "Arguments were not forwarded correctly to Omnigent /mcp."
        )
        # The request URL must be scoped to this session's /mcp endpoint.
        assert session_id in mcp_call["url"], (
            f"AP /mcp request URL {mcp_call['url']!r} does not contain session_id {session_id!r}."
        )
        # The Omnigent response's text content must be parsed back to a dict.
        assert result == {"items": []}, f"Expected parsed Omnigent response dict, got {result!r}."

        # A native request retains its cancellation generation through policy approval.
        entered, finish_policy = asyncio.Event(), asyncio.Event()

        class PausedPolicyProxy:
            def __init__(self, *_args: Any, compaction_admission_guard: Any, **_kwargs: Any):
                self.guard = compaction_admission_guard

            async def call_tool(self, *_args: Any) -> str:
                entered.set()
                await finish_policy.wait()
                return json.dumps({"origin_valid": self.guard()})

        monkeypatch.setattr("omnigent.runner.app.ProxyMcpManager", PausedPolicyProxy)
        from fastapi.responses import Response

        monkeypatch.setattr(
            "omnigent.runner.app.NativeInterruptRunner.interrupt",
            AsyncMock(return_value=Response(status_code=204)),
        )
        old_call = asyncio.create_task(executor("sys_session_compact", {}))
        try:
            await asyncio.wait_for(entered.wait(), timeout=2)
            async with httpx.AsyncClient(transport=transport, base_url="http://runner") as c:
                stopped = await c.post(
                    f"/v1/sessions/{session_id}/events", json={"type": "interrupt"}
                )
                assert stopped.status_code == 204, stopped.text
            finish_policy.set()
            assert await asyncio.wait_for(old_call, timeout=2) == {"origin_valid": False}
            # Policy replies from the stopped turn stay invalid after new input binds.
            app.state.interrupted_sessions.add(session_id)
            assert await executor("sys_session_compact", {}) == {"origin_valid": False}
            entered.clear()
            finish_policy.clear()
            stopping_call = asyncio.create_task(executor("sys_session_compact", {}))
            try:
                await asyncio.wait_for(entered.wait(), timeout=2)
                async with httpx.AsyncClient(transport=transport, base_url="http://runner") as c:
                    followed = await c.post(
                        f"/v1/sessions/{session_id}/events",
                        json={
                            "type": "message",
                            "content": [{"type": "input_text", "text": "next turn"}],
                        },
                    )
                    assert followed.status_code == 202, followed.text
                finish_policy.set()
                assert await asyncio.wait_for(stopping_call, timeout=2) == {"origin_valid": False}
                assert await executor("sys_session_compact", {}) == {"origin_valid": True}
            finally:
                finish_policy.set()
                await asyncio.gather(stopping_call, return_exceptions=True)
        finally:
            finish_policy.set()
            await asyncio.gather(old_call, return_exceptions=True)
    finally:
        shutil.rmtree(bridge_dir, ignore_errors=True)


@pytest.mark.asyncio
async def test_relay_executor_sends_codex_side_chat_messages_as_the_side_chat(
    relay_env: _RelayEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Codex side chat on its parent's relay sends ``sys_session_message`` as itself."""
    from omnigent.harnesses.codex_native import forwarder, side_chat

    mcp_calls: list[tuple[str, str]] = []
    null_post = NullServerClient.post

    async def record_mcp_post(client: NullServerClient, url: str, **kwargs: Any) -> Any:
        if not url.endswith("/mcp"):
            return await null_post(client, url, **kwargs)
        mcp_calls.append((kwargs["json"]["params"]["name"], url))
        result = {"content": [{"type": "text", "text": "{}"}], "isError": False}
        request = httpx.Request("POST", f"http://server{url}")
        return httpx.Response(200, json={"result": result}, request=request)

    monkeypatch.setattr(NullServerClient, "post", record_mcp_post)
    resp = await _launch_terminal(relay_env.client, relay_env.session_id, bridge_inject_dir=True)
    assert resp.status_code == 200, resp.text
    parent = relay_env.session_id
    side_chat_row = {
        "kind": "sub_agent",
        "parent_session_id": parent,
        "labels": {
            "omnigent.wrapper": "codex-native-ui-subagent",
            "omnigent.codex_native.subagent_thread_id": "thread_side",
            "omnigent.codex_native.agent_nickname": "Side chat",
        },
    }
    state = forwarder._CodexForwarderState(parent_session_id=parent)
    state.note_child_thread("thread_side", "conv_side")
    state.note_side_chat_thread("thread_side")
    codex_client = Mock()

    async def call_from(thread_id: str | None, name: str) -> None:
        params: dict[str, Any] = {"name": name, "arguments": {"session_id": parent}}
        if thread_id is not None:
            params["_meta"] = {"threadId": thread_id}
        result = await asyncio.to_thread(bridge._call_mcp_tool, params, relay_env.bridge_dir)
        assert "isError" not in result, result

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _request: httpx.Response(200, json=side_chat_row)),
        base_url="http://server",
    ) as ap_client:
        side_chat.register_side_chat_forwarder(
            relay_env.bridge_dir,
            codex_client=codex_client,
            ap_client=ap_client,
            forwarder_state=state,
        )
        try:
            for thread_id, name in (
                ("thread_side", "sys_session_message"),
                (None, "sys_session_message"),
                ("thread_parent", "sys_session_message"),
                ("thread_side", "list_comments"),
            ):
                await call_from(thread_id, name)
        finally:
            side_chat.unregister_side_chat_forwarder(relay_env.bridge_dir, codex_client)

    parent_mcp = f"/v1/sessions/{parent}/mcp"
    assert mcp_calls == [
        ("sys_session_message", "/v1/sessions/conv_side/mcp"),
        ("sys_session_message", parent_mcp),
        ("sys_session_message", parent_mcp),
        ("list_comments", parent_mcp),
    ]


@pytest.mark.asyncio
async def test_terminal_launch_writes_session_id_into_tool_relay_json(
    relay_env: _RelayEnv,
) -> None:
    """tool_relay.json written by bridge_inject_dir launch contains session_id."""
    resp = await _launch_terminal(relay_env.client, relay_env.session_id, bridge_inject_dir=True)
    assert resp.status_code == 200, f"terminal launch failed: {resp.text}"

    relay_file = relay_env.bridge_dir / _TOOL_RELAY_FILE
    assert relay_file.exists(), "tool_relay.json was not written"
    info = json.loads(relay_file.read_text())
    assert info.get("session_id") == relay_env.session_id, (
        f"session_id missing or wrong in tool_relay.json: {info}"
    )


@pytest.mark.asyncio
async def test_relay_policy_evaluate_proxies_to_server_client(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Relay POST /policies/evaluate forwards body to server_client and returns verdict."""
    import asyncio

    from omnigent.harnesses.claude_native.bridge import prepare_bridge_dir as _prep
    from omnigent.harnesses.claude_native.bridge import start_tool_relay

    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", tmp_path / "root")

    bridge_dir = _prep("relay-policy-test", workspace=tmp_path)
    session_id = "conv_relay_test"

    captured: dict[str, object] = {}

    class _CapturingServerClient:
        """Fake server_client that records the /policies/evaluate POST."""

        content = b'{"result":"POLICY_ACTION_DENY","reason":"blocked"}'
        status_code = 200
        headers: dict[str, str] = {"Content-Type": "application/json"}

        async def post(self, url: str, **kwargs: object) -> _CapturingServerClient:
            captured["url"] = url
            captured["json"] = kwargs.get("json")
            return self

    server_client = _CapturingServerClient()
    loop = asyncio.get_running_loop()

    relay = start_tool_relay(
        bridge_dir=bridge_dir,
        tools=[],
        tool_executor=lambda name, args: {},  # type: ignore[arg-type]
        loop=loop,
        policy_client=server_client,
        session_id=session_id,
    )
    try:
        relay_info = json.loads((bridge_dir / _TOOL_RELAY_FILE).read_text())
        relay_url = relay_info["url"]
        relay_token = relay_info["token"]

        eval_body = {"event": {"type": "PHASE_TOOL_CALL", "target": "", "data": {"name": "Bash"}}}

        async with httpx.AsyncClient() as c:
            resp = await c.post(
                f"{relay_url}/policies/evaluate",
                json=eval_body,
                headers={"Authorization": f"Bearer {relay_token}"},
                timeout=5.0,
            )

        assert resp.status_code == 200
        body = resp.json()
        assert body["result"] == "POLICY_ACTION_DENY"
        # Verify proxy forwarded to server_client at the correct path.
        assert captured.get("url") == f"/v1/sessions/{session_id}/policies/evaluate"
        assert captured.get("json") == eval_body
    finally:
        relay.close()


@pytest.mark.asyncio
async def test_relay_policy_evaluate_rejects_wrong_token(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Relay /policies/evaluate returns 401 for wrong bearer token."""
    import asyncio

    from omnigent.harnesses.claude_native.bridge import prepare_bridge_dir as _prep
    from omnigent.harnesses.claude_native.bridge import start_tool_relay

    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", tmp_path / "root")

    bridge_dir = _prep("relay-policy-auth-test", workspace=tmp_path)

    class _NeverCalledClient:
        async def post(self, *a: object, **kw: object) -> object:
            raise AssertionError("server_client.post should not be called on auth failure")

    loop = asyncio.get_running_loop()
    relay = start_tool_relay(
        bridge_dir=bridge_dir,
        tools=[],
        tool_executor=lambda name, args: {},  # type: ignore[arg-type]
        loop=loop,
        policy_client=_NeverCalledClient(),
        session_id="conv_auth_test",
    )
    try:
        relay_url = json.loads((bridge_dir / _TOOL_RELAY_FILE).read_text())["url"]

        async with httpx.AsyncClient() as c:
            resp = await c.post(
                f"{relay_url}/policies/evaluate",
                json={"event": {}},
                headers={"Authorization": "Bearer wrong-token"},
                timeout=5.0,
            )

        assert resp.status_code == 401
    finally:
        relay.close()


@pytest.mark.asyncio
async def test_relay_policy_evaluate_surfaces_upstream_error_in_502_body(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Relay /policies/evaluate returns a 502 whose body names the upstream failure.

    When the refresh-capable server_client raises (e.g. the Databricks token
    could not be refreshed), the relay must surface that reason instead of the
    generic http.server 502 page, so the hook's fail-closed ``Detail:`` is
    actionable rather than an opaque gateway error.
    """
    import asyncio

    from omnigent.harnesses.claude_native.bridge import prepare_bridge_dir as _prep
    from omnigent.harnesses.claude_native.bridge import start_tool_relay

    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", tmp_path / "root")

    bridge_dir = _prep("relay-policy-error-test", workspace=tmp_path)

    class _RaisingServerClient:
        """Fake server_client whose policy POST fails like a lapsed token."""

        async def post(self, *a: object, **kw: object) -> object:
            raise httpx.RequestError("Databricks token refresh returned no token")

    loop = asyncio.get_running_loop()
    relay = start_tool_relay(
        bridge_dir=bridge_dir,
        tools=[],
        tool_executor=lambda name, args: {},  # type: ignore[arg-type]
        loop=loop,
        policy_client=_RaisingServerClient(),
        session_id="conv_err_test",
    )
    try:
        relay_info = json.loads((bridge_dir / _TOOL_RELAY_FILE).read_text())
        relay_url = relay_info["url"]
        relay_token = relay_info["token"]

        async with httpx.AsyncClient() as c:
            resp = await c.post(
                f"{relay_url}/policies/evaluate",
                json={"event": {"type": "PHASE_REQUEST", "target": "", "data": {"text": "hi"}}},
                headers={"Authorization": f"Bearer {relay_token}"},
                timeout=5.0,
            )

        assert resp.status_code == 502
        # The body must name the upstream cause, not the generic HTML page, so
        # the hook's fail-closed reason is actionable.
        assert "Databricks token refresh returned no token" in resp.text
        assert "<html" not in resp.text.lower()
    finally:
        relay.close()


@pytest.mark.asyncio
async def test_relay_policy_evaluate_truncates_long_upstream_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A very long upstream error is truncated with its leading cause intact.

    The detail is capped before the fixed prefix is prepended, so the 502 body
    always starts with the actionable prefix + cause and ends with an ellipsis
    rather than being cut mid-reason by a cap applied to the whole message.
    """
    import asyncio

    from omnigent.harnesses.claude_native.bridge import prepare_bridge_dir as _prep
    from omnigent.harnesses.claude_native.bridge import start_tool_relay

    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", tmp_path / "root")

    bridge_dir = _prep("relay-policy-trunc-test", workspace=tmp_path)

    class _LongRaisingServerClient:
        """Fake server_client whose policy POST fails with a very long reason."""

        async def post(self, *a: object, **kw: object) -> object:
            raise httpx.RequestError("x" * 5000)

    loop = asyncio.get_running_loop()
    logging_started = asyncio.Event()
    release_logging = threading.Event()
    logging_finished = threading.Event()

    def blocked_warning(*args: object, **kwargs: object) -> None:
        loop.call_soon_threadsafe(logging_started.set)
        try:
            assert release_logging.wait(15), "error response waited for diagnostic logging"
        finally:
            logging_finished.set()

    warning = Mock(side_effect=blocked_warning)
    monkeypatch.setattr(bridge._logger, "warning", warning)
    relay = start_tool_relay(
        bridge_dir=bridge_dir,
        tools=[],
        tool_executor=lambda name, args: {},  # type: ignore[arg-type]
        loop=loop,
        policy_client=_LongRaisingServerClient(),
        session_id="conv_trunc_test",
    )
    try:
        relay_info = json.loads((bridge_dir / _TOOL_RELAY_FILE).read_text())
        relay_url = relay_info["url"]
        relay_token = relay_info["token"]

        async with httpx.AsyncClient() as c:
            resp = await c.post(
                f"{relay_url}/policies/evaluate",
                json={"event": {}},
                headers={"Authorization": f"Bearer {relay_token}"},
                timeout=5.0,
            )

        await asyncio.wait_for(logging_started.wait(), timeout=5)
        assert not logging_finished.is_set(), "response must arrive before logging finishes"
        assert resp.status_code == 502
        body = resp.text
        # The actionable prefix + leading cause survive; the tail is elided.
        assert body.startswith(
            "omnigent policy-eval proxy could not reach the Omnigent server: RequestError: "
        )
        assert body.endswith("...")
        # Bounded well under the raw 5000-char reason.
        assert len(body) < 500
        warning.assert_called_once()
        assert isinstance(warning.call_args.kwargs["exc_info"], httpx.RequestError)
        assert str(warning.call_args.kwargs["exc_info"]) == "x" * 5000
    finally:
        release_logging.set()
        relay.close()


# ---------------------------------------------------------------------------
# Agent switch: the relay must follow the session's current agent.
#
# The relay advertises a spec-derived tool surface. When the session moves to
# a different agent, the surface the native harness sees has to move with it —
# otherwise the harness keeps calling tools the new agent never granted, and
# same-named tools keep the previous agent's schema.
# ---------------------------------------------------------------------------


class _SwitchableServerClient:
    """Server client stub whose bound agent and bridge id can be reassigned.

    Mutating :attr:`agent_id` / :attr:`bridge_id` between requests simulates
    a server-side agent switch without restarting the runner: the runner
    re-reads both after ``POST /v1/sessions/{id}/reset-state`` drops its
    per-session caches.
    """

    def __init__(self, agent_id: str, bridge_id: str | None = None) -> None:
        """
        Initialize the stub.

        :param agent_id: Agent id reported by ``GET /v1/sessions/{id}``.
        :param bridge_id: Bridge id reported via the session labels
            endpoint. ``None`` omits the label so the runner falls back to
            the session id.
        :returns: None.
        """
        self.agent_id = agent_id
        self.bridge_id = bridge_id
        self.workflows_enabled = False
        self.chrome_browser_enabled = False

    class _Response:
        """Stub 200 response carrying a caller-supplied JSON body."""

        status_code = 200

        def __init__(self, body: dict[str, Any]) -> None:
            """
            Initialize the response.

            :param body: JSON body to return from :meth:`json`.
            :returns: None.
            """
            self._body = body

        def json(self) -> dict[str, Any]:
            """Return the stub JSON body."""
            return self._body

        def raise_for_status(self) -> None:
            """No-op: stub always succeeds."""

    async def get(self, url: str, **kwargs: Any) -> _Response:
        """Serve the session snapshot and label reads the runner performs.

        :param url: Request URL, e.g. ``"/v1/sessions/conv_x/labels"``.
        :param kwargs: Extra keyword arguments (ignored).
        :returns: Stub 200 response.
        """
        del kwargs
        if url == "/v1/info":
            return self._Response(
                {
                    "features": {
                        "workflows": self.workflows_enabled,
                        "chrome_browser": self.chrome_browser_enabled,
                        "chrome_browser_agent_tools": self.chrome_browser_enabled,
                    }
                }
            )
        if url.endswith("/labels"):
            labels = {BRIDGE_ID_LABEL_KEY: self.bridge_id} if self.bridge_id else {}
            return self._Response({"labels": labels})
        return self._Response({"agent_id": self.agent_id})

    async def post(self, url: str, **kwargs: Any) -> _Response:
        """Return an empty 200 for any POST request."""
        del url, kwargs
        return self._Response({})

    async def patch(self, url: str, **kwargs: Any) -> _Response:
        """Return an empty 200 for any PATCH request."""
        del url, kwargs
        return self._Response({})


class _FailingResourceRegistry(_StubResourceRegistry):
    """Resource registry stub whose terminal launch can be made to fail.

    Setting :attr:`fail_launch` makes the next launch raise ``RuntimeError``,
    driving the runner's bridge-injected launch-failure rollback.
    """

    def __init__(self, tmp_path: Path) -> None:
        """
        Initialize the stub.

        :param tmp_path: Temporary directory returned as the default env root.
        :returns: None.
        """
        super().__init__(tmp_path)
        self.fail_launch = False

    async def _launch(self, **kwargs: Any) -> SessionResourceView:
        """Raise when armed, otherwise defer to the non-spawning stub."""
        if self.fail_launch:
            raise RuntimeError("simulated terminal launch failure")
        return await super()._launch(**kwargs)


@pytest.fixture
def terminal_registry_singleton(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    Install a fresh ``TerminalRegistry`` as the runtime singleton.

    ``ToolManager`` registers ``sys_terminal_*`` for a spec that declares
    ``terminals:``, and looks the registry up via
    :func:`omnigent.runtime.get_terminal_registry`, which raises unless the
    runtime was initialized. These tests never run a real runtime, so they
    install the singleton directly — the same approach
    ``tests/runner/test_runner_dispatch.py`` uses for the relay schema
    builder.

    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: None.
    """
    from omnigent.runtime import _globals as rt_globals
    from omnigent.terminals.registry import TerminalRegistry

    monkeypatch.setattr(rt_globals, "_terminal_registry", TerminalRegistry())


def _spec_with_terminals() -> AgentSpec:
    """Return a spec that grants the ``sys_terminal_*`` family."""
    return AgentSpec(
        spec_version=1,
        name="agent-with-terminals",
        terminals={"bash": TerminalEnvSpec(command="bash")},
    )


def _spec_without_terminals() -> AgentSpec:
    """Return a spec that grants no terminal tools."""
    return AgentSpec(spec_version=1, name="agent-without-terminals")


def _spec_with_sub_agent(sub_agent_name: str) -> AgentSpec:
    """
    Return a spec granting exactly one named sub-agent.

    ``sys_session_send`` derives its ``agent`` enum from this list, so two
    such specs advertise the same tool name with different schemas.

    :param sub_agent_name: Sub-agent name to grant, e.g. ``"alpha"``.
    :returns: Parent spec declaring that single sub-agent.
    """
    return AgentSpec(
        spec_version=1,
        name=f"parent-of-{sub_agent_name}",
        tools=ToolsConfig(agents=[sub_agent_name]),
        sub_agents=[AgentSpec(spec_version=1, name=sub_agent_name)],
    )


def _relay_tool_names(relay_file: Path) -> set[str]:
    """
    Return the tool names advertised in a ``tool_relay.json``.

    :param relay_file: Path to the relay advertisement.
    :returns: Advertised tool names.
    """
    return {t["name"] for t in json.loads(relay_file.read_text())["tools"]}


def _sub_agent_enum(relay_file: Path) -> set[str]:
    """
    Return the ``sys_session_send`` sub-agent enum from a relay file.

    :param relay_file: Path to the relay advertisement.
    :returns: Allowed ``agent`` values, empty when the tool is absent.
    """
    for tool in json.loads(relay_file.read_text())["tools"]:
        if tool["name"] == "sys_session_send":
            agent_prop = tool.get("parameters", {}).get("properties", {}).get("agent", {})
            if enum := agent_prop.get("enum"):
                return set(enum)
            for variant in agent_prop.get("anyOf", []):
                if "enum" in variant:
                    return set(variant["enum"])
    return set()


def _switch_app(
    tmp_path: Path,
    server_client: _SwitchableServerClient,
    specs: dict[str, AgentSpec | ResolvedSpec],
    resource_registry: _StubResourceRegistry | None = None,
    process_manager: _FakeProcessManager | None = None,
) -> FastAPI:
    """
    Build a runner app that resolves each agent id to a distinct spec.

    :param tmp_path: Pytest temp directory used for the stub env root.
    :param server_client: Stub server client reporting the bound agent.
    :param specs: Agent id → spec the resolver hands back.
    :param resource_registry: Registry stub. ``None`` builds the default
        non-spawning one.
    :param process_manager: Optional scripted harness process manager.
    :returns: The runner FastAPI app.
    """

    async def spec_resolver(
        agent_id: str, session_id: str | None
    ) -> AgentSpec | ResolvedSpec | None:
        del session_id
        return specs.get(agent_id)

    return create_runner_app(
        process_manager=process_manager,  # type: ignore[arg-type]
        resource_registry=resource_registry or _StubResourceRegistry(tmp_path),
        server_client=server_client,  # type: ignore[arg-type]  # duck-typed for test
        spec_resolver=spec_resolver,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("with_mcp", [False, True])
async def test_native_relay_follows_launch_memory_preference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, with_mcp: bool
) -> None:
    import omnigent.runner.app as runner_app
    from omnigent.memory_availability import (
        with_authored_memory_tools,
        with_memory_preference,
        without_memory_tools,
    )

    register = runner_app.register_resource_routes
    callbacks: dict[str, Any] = {}

    def capture(*args: Any, **kwargs: Any) -> Any:
        callbacks.update(kwargs)
        return register(*args, **kwargs)

    monkeypatch.setattr(runner_app, "register_resource_routes", capture)
    agent_id = "ag_memory"
    spec = AgentSpec(
        spec_version=1,
        tool_groups=ToolGroupsConfig(memory=True),
        mcp_servers=[MCPServerConfig(name="alpha", transport="registry")] if with_mcp else [],
    )
    spec = with_memory_preference(without_memory_tools(spec, opted_out=True))

    class MemoryServer(_SwitchableServerClient):
        memory_reads = 0

        async def get(self, url: str, **kwargs: Any) -> _SwitchableServerClient._Response:
            if url == "/v1/info":
                return self._Response({"memory": True, "features": {}})
            if url == "/v1/memory/entry":
                self.memory_reads += 1
                return self._Response({"path": "/note", "content": "saved"})
            return await super().get(url, **kwargs)

    server = MemoryServer(agent_id)
    app = _switch_app(tmp_path, server, {agent_id: spec})
    session_id = f"conv_{uuid.uuid4().hex[:12]}"
    bridge_dir = prepare_bridge_dir(session_id, workspace=tmp_path)
    relay_file = bridge_dir / _TOOL_RELAY_FILE
    ensure = callbacks["_ensure_comment_relay_started"]

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://runner"
        ) as client:
            try:
                await ensure(session_id, explicit_bridge_dir=bridge_dir)
                assert not (_relay_tool_names(relay_file) & MEMORY_TOOL_NAMES)
                await client.post(
                    f"/v1/sessions/{session_id}/mcp/execute",
                    json={
                        "method": "tools/call",
                        "params": {"name": "memory_get", "arguments": {"path": "/note"}},
                    },
                )
                assert server.memory_reads == 0
                await ensure(session_id, explicit_bridge_dir=bridge_dir, memory_suppressed=False)
                assert _relay_tool_names(relay_file) & MEMORY_TOOL_NAMES
                result = await client.post(
                    f"/v1/sessions/{session_id}/mcp/execute",
                    json={
                        "method": "tools/call",
                        "params": {"name": "memory_get", "arguments": {"path": "/note"}},
                    },
                )
                assert json.loads(result.json()["result"]["output"])["content"] == "saved"
                assert server.memory_reads == 1
                enabled_spec = with_authored_memory_tools(spec)
                await ensure(
                    session_id,
                    explicit_bridge_dir=bridge_dir,
                    effective_spec_entry=ResolvedSpec(spec=enabled_spec, workdir=tmp_path),
                    memory_suppressed=True,
                )
                assert not (_relay_tool_names(relay_file) & MEMORY_TOOL_NAMES)
                await ensure(
                    session_id,
                    explicit_bridge_dir=bridge_dir,
                    effective_spec_entry=ResolvedSpec(spec=enabled_spec, workdir=tmp_path),
                )
                assert not (_relay_tool_names(relay_file) & MEMORY_TOOL_NAMES)
                await ensure(session_id, explicit_bridge_dir=bridge_dir, memory_suppressed=False)
                assert _relay_tool_names(relay_file) & MEMORY_TOOL_NAMES
            finally:
                await client.delete(f"/v1/sessions/{session_id}")
    finally:
        shutil.rmtree(bridge_dir, ignore_errors=True)


async def _launch_bridged(client: httpx.AsyncClient, session_id: str) -> None:
    """
    Launch the bridge-injected claude terminal, requiring success.

    :param client: HTTP client bound to the runner app.
    :param session_id: Session/conversation identifier.
    :returns: None.
    """
    resp = await _launch_terminal(client, session_id, bridge_inject_dir=True)
    assert resp.status_code == 200, f"terminal launch failed: {resp.text}"


async def _reset_state(client: httpx.AsyncClient, session_id: str) -> None:
    """
    Drop the runner's per-session caches, as an agent switch does.

    :param client: HTTP client bound to the runner app.
    :param session_id: Session/conversation identifier.
    :returns: None.
    """
    resp = await client.post(f"/v1/sessions/{session_id}/reset-state")
    assert resp.status_code == 200, f"reset-state failed: {resp.text}"


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", ["registry", "http"])
@pytest.mark.parametrize(
    ("fail_once", "opening_id"),
    [(False, "a" * 32), (True, "a" * 32), (False, None)],
    ids=["available", "retry-discovery", "no-headers"],
)
async def test_native_relay_discovers_session_mcp_tools_through_gateway(
    tmp_path: Path,
    transport: Literal["registry", "http"],
    fail_once: bool,
    opening_id: str | None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Native relays recover discovery on turns and withdraw tools on agent changes."""
    requests: list[str] = []
    tool_headers: list[dict[str, str]] = []

    class GatewayClient(_SwitchableServerClient):
        """Return per-service schemas for registry tools and session schemas otherwise."""

        async def post(self, url: str, **kwargs: Any) -> _SwitchableServerClient._Response:
            """Simulate discovery success or a temporary gateway outage."""
            if kwargs.get("json", {}).get("method") == "tools/call":
                tool_headers.append(kwargs["headers"])
                return self._Response({"result": {"content": []}})
            if kwargs.get("json", {}).get("method") != "tools/list":
                return self._Response({})
            requests.append(url)
            if fail_once and len(requests) == 1:
                raise httpx.ConnectError("gateway unavailable")
            return self._Response(
                {
                    "result": {
                        "tools": [
                            {
                                "name": "get_me" if transport == "registry" else "github__get_me",
                                "description": "Read the connected profile",
                                "inputSchema": {"type": "object", "properties": {}},
                            }
                        ]
                        + (
                            [{"name": "memory_get", "description": "Proxy memory tool"}]
                            if transport == "http"
                            else []
                        )
                    }
                }
            )

    server_client = GatewayClient("with-mcp")
    spec = AgentSpec(
        spec_version=1,
        executor=ExecutorSpec(type="omnigent", config={"harness": "claude-native"}),
        mcp_servers=[
            MCPServerConfig(
                name="github",
                transport=transport,
                url="https://mcp.example.com" if transport == "http" else None,
            )
        ],
    )
    turn_finished = asyncio.Event()
    harness_client = _ScriptedHarnessClient(
        [
            _sse({"type": "response.created", "response": {"id": "resp_1"}}),
            _sse({"type": "response.completed", "response": {"id": "resp_1"}}),
        ],
        stream_finished=turn_finished,
    )
    app = _switch_app(
        tmp_path,
        server_client,
        {
            "with-mcp": ResolvedSpec(spec=spec, workdir=tmp_path),
            "without-mcp": _spec_without_terminals(),
        },
        process_manager=_FakeProcessManager(harness_client),
    )
    session_id = f"conv_{uuid.uuid4().hex[:12]}"
    bridge_dir = prepare_bridge_dir(session_id, workspace=tmp_path)
    relay_file = bridge_dir / _TOOL_RELAY_FILE
    original_frames = _ScriptedHarnessClient._StreamHandle.aiter_text

    async def call_during_turn(handle: Any) -> AsyncIterator[str]:
        async for frame in original_frames(handle):
            yield frame
            if json.loads(frame.removeprefix("data: "))["type"] == "response.created":
                call = {"name": "github__get_me", "arguments": {}}
                await asyncio.to_thread(bridge._handle_mcp_request, "tools/call", call, bridge_dir)

    monkeypatch.setattr(_ScriptedHarnessClient._StreamHandle, "aiter_text", call_during_turn)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://runner"
        ) as client:
            try:
                await _launch_bridged(client, session_id)
                names = _relay_tool_names(relay_file)
                assert ("github__get_me" in names) is not fail_once
                assert "list_comments" in names
                assert requests == [
                    "/v1/mcp/github"
                    if transport == "registry"
                    else f"/v1/sessions/{session_id}/mcp"
                ]

                await _launch_bridged(client, session_id)
                assert len(requests) == 1
                assert _relay_tool_names(relay_file) == names

                response = await client.post(
                    f"/v1/sessions/{session_id}/events",
                    json={
                        "type": "message",
                        "role": "user",
                        "agent_id": "with-mcp",
                        "persisted_item_id": opening_id,
                        "content": [{"type": "input_text", "text": "Try again"}],
                    },
                )
                assert response.status_code == 202, response.text
                await asyncio.wait_for(turn_finished.wait(), timeout=5.0)
                [headers] = tool_headers
                assert headers.get("X-Omnigent-Turn-Id") == ("resp_1" if opening_id else None)
                assert headers.get("X-Omnigent-Turn-Item-Id") == opening_id
                assert headers.get("X-Omnigent-Session-Id") == (
                    session_id if transport == "registry" else None
                )
                assert len(harness_client.posted_bodies) == 1
                assert {"github__get_me", "list_comments"} <= _relay_tool_names(relay_file)
                if transport == "http":
                    listed = bridge._handle_mcp_request("tools/list", {}, bridge_dir)["tools"]
                    memory_tools = [tool for tool in listed if tool["name"] == "memory_get"]
                    assert len(memory_tools) >= 2
                    assert any(tool["description"] == "Proxy memory tool" for tool in memory_tools)
                    assert all("annotations" not in tool for tool in memory_tools)
                    assert any(
                        tool["name"] == "memory_list"
                        and tool.get("annotations") == {"readOnlyHint": True}
                        for tool in listed
                    )
                    relay_info = json.loads(relay_file.read_text())
                    async with httpx.AsyncClient(
                        base_url=relay_info["url"],
                        headers={"Authorization": f"Bearer {relay_info['token']}"},
                    ) as relay_client:
                        permission = await relay_client.post(
                            "/hook/claude/memory-permission",
                            json={
                                "hook_event_name": "PreToolUse",
                                "permission_mode": "dontAsk",
                                "tool_name": "mcp__omnigent__memory_get",
                                "mcp_server": {"name": "omnigent", "source": "dynamic"},
                            },
                        )
                        permission.raise_for_status()
                        assert permission.json() == {}
                discovery_count = len(requests)
                assert discovery_count > 1

                server_client.agent_id = "without-mcp"
                await _reset_state(client, session_id)
                await _launch_bridged(client, session_id)
                assert "github__get_me" not in _relay_tool_names(relay_file)
                assert len(requests) == discovery_count
            finally:
                await client.delete(f"/v1/sessions/{session_id}")
    finally:
        shutil.rmtree(bridge_dir, ignore_errors=True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "harness_name",
    [
        "claude-native",
        "codex-native",
        "cursor-native",
        "antigravity-native",
        "qwen-native",
        "kiro-native",
    ],
)
async def test_native_relay_offers_no_os_tools(tmp_path: Path, harness_name: str) -> None:
    """
    The relay never advertises ``sys_os_*`` to a native harness.

    Every native harness has its own shell and file tools, so relayed copies
    would only add a second route to the workspace. The relay's ``/tool``
    endpoint runs only advertised names, so withholding them also stops a
    same-uid caller holding the relay token from reaching ``sys_os_shell``.
    """
    spec = AgentSpec(
        spec_version=1,
        executor=ExecutorSpec(type="omnigent", config={"harness": harness_name}),
    )
    app = _switch_app(
        tmp_path,
        _SwitchableServerClient("agent"),
        {"agent": ResolvedSpec(spec=spec, workdir=tmp_path)},
    )
    session_id = f"conv_{uuid.uuid4().hex[:12]}"
    bridge_dir = prepare_bridge_dir(session_id, workspace=tmp_path)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://runner"
        ) as client:
            try:
                await _launch_bridged(client, session_id)
                tools = {
                    t["name"]
                    for t in json.loads((bridge_dir / _TOOL_RELAY_FILE).read_text())["tools"]
                }
                assert "list_comments" in tools
                assert not {name for name in tools if name.startswith("sys_os_")}
            finally:
                await client.delete(f"/v1/sessions/{session_id}")
    finally:
        shutil.rmtree(bridge_dir, ignore_errors=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("initial_revision", [None, "bundle.zip"])
@pytest.mark.parametrize("harness_name", ["claude-native", "kiro-native", "pi-native"])
async def test_native_revision_refreshes_relay_before_turn_without_reset(
    tmp_path: Path,
    initial_revision: str | None,
    harness_name: str,
) -> None:
    """Same-agent selection edits replace relay tools before native message delivery."""
    session_id = f"conv_{uuid.uuid4().hex[:12]}"
    bridge_id = f"bridge_{uuid.uuid4().hex[:12]}"
    bridge_dir = prepare_bridge_dir(bridge_id, workspace=tmp_path)
    relay_file = bridge_dir / _TOOL_RELAY_FILE
    tools_at_delivery: list[set[str]] = []

    class GatewayClient(_SwitchableServerClient):
        async def post(self, url: str, **kwargs: Any) -> _SwitchableServerClient._Response:
            if kwargs.get("json", {}).get("method") == "tools/list":
                return self._Response(
                    {"result": {"tools": [{"name": "status", "inputSchema": {"type": "object"}}]}}
                )
            return self._Response({})

    class RecordingHarness(_ScriptedHarnessClient):
        def stream(self, method: str, url: str, *, json: dict[str, Any], timeout: Any) -> Any:
            tools_at_delivery.append(_relay_tool_names(relay_file))
            return super().stream(method, url, json=json, timeout=timeout)

    harness = RecordingHarness(
        [
            _sse({"type": "response.created", "response": {"id": "resp_1"}}),
            _sse({"type": "response.completed", "response": {"id": "resp_1"}}),
        ]
    )
    manager = _FakeProcessManager(harness)
    base_spec = AgentSpec(
        spec_version=1,
        executor=ExecutorSpec(type="omnigent", config={"harness": harness_name}),
    )
    specs: dict[str, AgentSpec | ResolvedSpec] = {
        "same-agent": ResolvedSpec(spec=base_spec, workdir=tmp_path)
    }
    app = _switch_app(
        tmp_path, GatewayClient("same-agent", bridge_id), specs, process_manager=manager
    )
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://runner"
        ) as client:
            try:
                # Seed the shared relay; native CLI startup is outside this test.
                await _launch_bridged(client, session_id)
                initial_relay = json.loads(relay_file.read_text())
                for revision, service in (
                    (initial_revision, None),
                    ("bundle.zip:mcp:alpha", "alpha"),
                    (None, "alpha"),
                    ("bundle.zip:mcp:beta", "beta"),
                    ("bundle.zip", None),
                ):
                    specs["same-agent"] = ResolvedSpec(
                        spec=AgentSpec(
                            spec_version=1,
                            executor=base_spec.executor,
                            mcp_servers=[MCPServerConfig(name=service, transport="registry")]
                            if service is not None
                            else [],
                        ),
                        workdir=tmp_path,
                    )
                    message: dict[str, Any] = {
                        "type": "message",
                        "role": "user",
                        "agent_id": "same-agent",
                        "content": [{"type": "input_text", "text": "Check status"}],
                    }
                    if revision is not None:
                        message["agent_revision"] = revision
                    prior_deliveries = len(tools_at_delivery)
                    response = await client.post(f"/v1/sessions/{session_id}/events", json=message)
                    assert response.status_code == 202, response.text
                    turn = app.state.active_turns.get(session_id)
                    if turn is not None:
                        await asyncio.wait_for(turn, timeout=5.0)
                    assert len(tools_at_delivery) == prior_deliveries + 1
                    names = tools_at_delivery[-1]
                    assert names & {"alpha__status", "beta__status"} == (
                        {f"{service}__status"} if service is not None else set()
                    )
                    assert "list_comments" in names
                    assert manager.get_client_calls[-1][1] == harness_name
                    current_relay = json.loads(relay_file.read_text())
                    assert current_relay["url"] == initial_relay["url"]
                    assert current_relay["token"] == initial_relay["token"]
                assert manager.released == []
            finally:
                await client.delete(f"/v1/sessions/{session_id}")
    finally:
        shutil.rmtree(bridge_dir, ignore_errors=True)


@pytest.mark.asyncio
async def test_native_relay_updates_workflow_tools_after_server_reconnect(
    tmp_path: Path,
) -> None:
    from omnigent.runner.journal_tools import JOURNAL_TOOL_NAMES

    agent_id = "ag_workflows"
    server_client = _SwitchableServerClient(agent_id)
    app = _switch_app(tmp_path, server_client, {agent_id: _spec_without_terminals()})
    session_id = f"conv_{uuid.uuid4().hex[:12]}"
    bridge_dir = prepare_bridge_dir(session_id, workspace=tmp_path)
    relay_file = bridge_dir / _TOOL_RELAY_FILE

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://runner"
        ) as client:
            try:
                for enabled in (False, True, False):
                    server_client.workflows_enabled = enabled
                    await app.state.catch_up_scan()
                    await _launch_bridged(client, session_id)
                    names = _relay_tool_names(relay_file)
                    assert names & JOURNAL_TOOL_NAMES == (JOURNAL_TOOL_NAMES if enabled else set())
                    assert "list_comments" in names
            finally:
                await client.delete(f"/v1/sessions/{session_id}")
    finally:
        shutil.rmtree(bridge_dir, ignore_errors=True)


@pytest.mark.asyncio
async def test_native_relay_with_mcp_servers_follows_host_chrome_after_server_reconnect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Guard MCP relay advertisements across host-Chrome routing changes on reconnect."""
    monkeypatch.setenv("OMNIGENT_CHROME_BROWSER_CDP_URL", "http://127.0.0.1:9")
    monkeypatch.setenv("OMNIGENT_CHROME_BROWSER_STATE_FILE", str(tmp_path / "chrome.json"))

    class GatewayClient(_SwitchableServerClient):
        async def post(self, url: str, **kwargs: Any) -> _SwitchableServerClient._Response:
            if kwargs.get("json", {}).get("method") == "tools/list":
                return self._Response(
                    {"result": {"tools": [{"name": "status", "inputSchema": {"type": "object"}}]}}
                )
            return self._Response({})

    agent_id = "ag_host_chrome"
    server_client = GatewayClient(agent_id)
    spec = AgentSpec(
        spec_version=1,
        name="agent-host-chrome",
        mcp_servers=[MCPServerConfig(name="alpha", transport="registry")],
    )
    app = _switch_app(tmp_path, server_client, {agent_id: spec})
    session_id = f"conv_{uuid.uuid4().hex[:12]}"
    bridge_dir = prepare_bridge_dir(session_id, workspace=tmp_path)
    relay_file = bridge_dir / _TOOL_RELAY_FILE

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://runner"
        ) as client:
            try:
                for enabled in (False, True, False):
                    server_client.chrome_browser_enabled = enabled
                    await app.state.catch_up_scan()
                    await _launch_bridged(client, session_id)
                    names = _relay_tool_names(relay_file)
                    # Host Chrome performs press_key; the desktop's standard surface doesn't.
                    assert ("browser_press_key" in names) is enabled
                    assert "alpha__status" in names
            finally:
                await client.delete(f"/v1/sessions/{session_id}")
    finally:
        shutil.rmtree(bridge_dir, ignore_errors=True)


@pytest.mark.asyncio
async def test_a_host_owning_chrome_asks_the_server_nothing_more_while_the_flags_are_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An off answer keeps until the server says otherwise on a message it sends."""

    monkeypatch.setenv("OMNIGENT_CHROME_BROWSER_CDP_URL", "http://127.0.0.1:9")
    monkeypatch.setenv("OMNIGENT_CHROME_BROWSER_STATE_FILE", str(tmp_path / "chrome.json"))

    class CountingClient(_SwitchableServerClient):
        info_reads = 0

        async def get(self, url: str, **kwargs: Any) -> _SwitchableServerClient._Response:
            if url == "/v1/info":
                self.info_reads += 1
            return await super().get(url, **kwargs)

    agent_id = "ag_flags_off"
    server_client = CountingClient(agent_id)
    spec = _spec_without_terminals()
    app = _switch_app(
        tmp_path,
        server_client,
        {agent_id: spec},
        process_manager=_FakeProcessManager(_ScriptedHarnessClient([])),
    )
    session_id = f"conv_{uuid.uuid4().hex[:12]}"
    bridge_dir = prepare_bridge_dir(session_id, workspace=tmp_path)
    relay_file = bridge_dir / _TOOL_RELAY_FILE

    async def launches_ask_nothing(times: int) -> None:
        reads = server_client.info_reads
        for _ in range(times):
            await _launch_bridged(client, session_id)
            assert "browser_press_key" not in _relay_tool_names(relay_file)
        assert server_client.info_reads == reads

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://runner"
        ) as client:
            try:
                # The initial connection reads the flags; both are off.
                await app.state.catch_up_scan()
                await _launch_bridged(client, session_id)
                # An off answer isn't read again, however many launches follow.
                await launches_ask_nothing(3)

                async def server_says(on: bool) -> None:
                    # Every message the server sends the runner carries its live answer.
                    server_client.chrome_browser_enabled = on
                    sent = await client.post(
                        "/v1/sessions/conv_elsewhere/events",
                        json={"type": "btw_dismiss", "chrome_browser_agent_tools": on},
                    )
                    assert sent.status_code == 204, sent.text

                # Turned on live: heard from the message, without asking.
                reads = server_client.info_reads
                await server_says(True)
                await _launch_bridged(client, session_id)
                assert "browser_press_key" in _relay_tool_names(relay_file)
                assert server_client.info_reads == reads
                await server_says(False)
                await launches_ask_nothing(2)

            finally:
                await client.delete(f"/v1/sessions/{session_id}")
    finally:
        shutil.rmtree(bridge_dir, ignore_errors=True)


@pytest.mark.asyncio
async def test_the_servers_chrome_browser_answer_reaches_the_mac_chrome_stamp_live(
    tmp_path: Path,
) -> None:
    """With host Chrome's agent tools off, chrome_browser alone flips on the runner's messages."""
    from omnigent.runner.chrome_browser_agent_routing import mac_chrome_eligible

    class CountingClient(_SwitchableServerClient):
        info_reads = 0

        async def get(self, url: str, **kwargs: Any) -> _SwitchableServerClient._Response:
            if url == "/v1/info":
                self.info_reads += 1
            return await super().get(url, **kwargs)

    agent_id = "ag_mac_chrome_flip"
    server_client = CountingClient(agent_id)
    spec = _spec_without_terminals()
    app = _switch_app(
        tmp_path,
        server_client,
        {agent_id: spec},
        process_manager=_FakeProcessManager(_ScriptedHarnessClient([])),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://runner"
    ) as client:
        # The initial connection reads the flags; chrome_browser is off.
        await app.state.catch_up_scan()
        assert await mac_chrome_eligible(server_client, spec) is False
        reads = server_client.info_reads

        async def server_says(message: dict[str, object]) -> bool:
            sent = await client.post(
                "/v1/sessions/conv_elsewhere/events", json={"type": "btw_dismiss", **message}
            )
            assert sent.status_code == 204, sent.text
            return await mac_chrome_eligible(server_client, spec)

        assert await server_says({"chrome_browser_agent_tools": False, "chrome_browser": True})
        assert not await server_says(
            {"chrome_browser_agent_tools": False, "chrome_browser": False}
        )
        # An older server's message leaves the answer as it was.
        assert not await server_says({"chrome_browser_agent_tools": False})
        assert server_client.info_reads == reads


@pytest.mark.asyncio
async def test_a_reconnect_to_a_server_with_chrome_browser_off_stops_idle_tab_watches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No turn or tool call is needed: the reconnect itself closes the watches."""
    from omnigent.runner import chrome_browser_agent_watch

    closed: list[str] = []

    class _Watch:
        ended = False
        in_use = False

        def retire(self) -> None:
            self.ended = True

        async def close(self) -> None:
            closed.append("page-1")
            self.ended = True

    monkeypatch.setattr(chrome_browser_agent_watch, "_watches", {"page-1": _Watch()})
    server_client = _SwitchableServerClient("ag_watch")
    app = _switch_app(tmp_path, server_client, {"ag_watch": _spec_without_terminals()})

    server_client.chrome_browser_enabled = True
    await app.state.catch_up_scan()
    assert closed == []
    # The server restarted with the feature off; the runner reconnects.
    server_client.chrome_browser_enabled = False
    await app.state.catch_up_scan()

    assert closed == ["page-1"]
    assert not chrome_browser_agent_watch.has_tab_watches()


@pytest.mark.asyncio
async def test_native_relay_follows_a_routing_flip_in_both_directions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A routing change from a session-init envelope reaches an existing relay.

    The spec is unchanged, so the relay is reused unless its binding records the
    routing answer it was built under. Each relaunch must advertise the advisor
    exactly while the server routes, in both directions.
    """
    from omnigent.runtime import _globals, set_remote_routing_available
    from omnigent.runtime.caps import RuntimeCaps

    monkeypatch.setattr(_globals, "_caps", RuntimeCaps())
    agent_id = "ag_routing_relay"
    server_client = _SwitchableServerClient(agent_id)
    app = _switch_app(
        tmp_path,
        server_client,
        {agent_id: AgentSpec(spec_version=1, name="agent-routing", spawn=True)},
    )
    session_id = f"conv_{uuid.uuid4().hex[:12]}"
    bridge_dir = prepare_bridge_dir(session_id, workspace=tmp_path)
    relay_file = bridge_dir / _TOOL_RELAY_FILE

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://runner"
        ) as client:
            try:
                for routes in (False, True, False):
                    # The envelope handler's only write to routing state; the
                    # envelope round-trip is covered by the session-init tests.
                    set_remote_routing_available(routes)
                    await _launch_bridged(client, session_id)
                    names = _relay_tool_names(relay_file)
                    assert "list_comments" in names
                    assert ("sys_advise_models" in names) is routes, sorted(names)
            finally:
                await client.delete(f"/v1/sessions/{session_id}")
    finally:
        shutil.rmtree(bridge_dir, ignore_errors=True)


@pytest.mark.asyncio
async def test_agent_switch_replaces_relay_in_same_bridge_dir(
    tmp_path: Path,
    terminal_registry_singleton: None,
) -> None:
    """A switch to an agent without terminals drops the ``sys_terminal_*`` grant.

    Agent A declares ``terminals:``, so the relay advertises the terminal
    family. Agent B declares none. Once the session is switched and its
    caches are reset, the next relay lookup must rebuild the advertisement
    from agent B's spec — keeping agent A's terminal tools would let the
    harness call a family the current agent never granted.
    """
    agent_a, agent_b = "ag_terminals", "ag_plain"
    server_client = _SwitchableServerClient(agent_a)
    plain_spec = _spec_without_terminals()
    plain_spec.tool_groups.memory = False
    app = _switch_app(
        tmp_path,
        server_client,
        {agent_a: _spec_with_terminals(), agent_b: plain_spec},
    )

    session_id = f"conv_{uuid.uuid4().hex[:12]}"
    bridge_dir = bridge_dir_for_bridge_id(session_id)
    prepare_bridge_dir(session_id, workspace=tmp_path)
    relay_file = bridge_dir / _TOOL_RELAY_FILE

    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://runner") as c:
            await _launch_bridged(c, session_id)
            listed = bridge._handle_mcp_request("tools/list", {}, bridge_dir)["tools"]
            assert {
                t["name"] for t in listed if t.get("annotations") == {"readOnlyHint": True}
            } == {"memory_get", "memory_list", "memory_search"}
            relay_info = json.loads(relay_file.read_text())
            async with httpx.AsyncClient(
                base_url=relay_info["url"],
                headers={"Authorization": f"Bearer {relay_info['token']}"},
            ) as relay_client:

                async def permission() -> dict[str, Any]:
                    response = await relay_client.post(
                        "/hook/claude/memory-permission",
                        json={
                            "hook_event_name": "PreToolUse",
                            "permission_mode": "dontAsk",
                            "tool_name": "mcp__omnigent__memory_write",
                            "mcp_server": {"name": "omnigent", "source": "dynamic"},
                        },
                    )
                    response.raise_for_status()
                    return response.json()

                assert (await permission())["hookSpecificOutput"]["permissionDecision"] == "allow"
                before = _relay_tool_names(relay_file)
                # Precondition: agent A's spec gate really did grant the family.
                assert {n for n in before if n.startswith("sys_terminal_")}, (
                    f"agent A declares terminals but advertised no sys_terminal_*: {before}"
                )

                server_client.agent_id = agent_b
                await _reset_state(c, session_id)
                await _launch_bridged(c, session_id)

                assert await permission() == {}
            after = _relay_tool_names(relay_file)
            # The whole point of the fix: a stale relay would still be
            # advertising agent A's terminal family here.
            assert not {n for n in after if n.startswith("sys_terminal_")}, (
                f"terminal tools survived a switch to an agent without terminals: {after}"
            )
            # The rest of the always-on surface must still be advertised —
            # the relay was rebuilt, not torn down.
            assert "list_comments" in after
    finally:
        with contextlib.suppress(httpx.HTTPError):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://runner"
            ) as c:
                await c.delete(f"/v1/sessions/{session_id}")
        shutil.rmtree(bridge_dir, ignore_errors=True)


@pytest.mark.asyncio
async def test_agent_switch_moves_relay_to_new_bridge_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A switch that changes the bridge id relays into the new directory.

    Switching between native harness families reassigns the session's
    bridge id. The relay has to follow: the new bridge directory needs an
    advertisement (otherwise the new harness sees no relay tools at all),
    and the old directory's advertisement must be withdrawn.
    """
    started_relays: list[bridge.ClaudeNativeToolRelay] = []
    start_tool_relay = bridge.start_tool_relay

    def start(**kwargs: Any) -> bridge.ClaudeNativeToolRelay:
        relay = start_tool_relay(**kwargs)
        started_relays.append(relay)
        return relay

    monkeypatch.setattr(bridge, "start_tool_relay", start)
    agent_a, agent_b = "ag_bridge_a", "ag_bridge_b"
    bridge_a = f"bridge_{uuid.uuid4().hex[:10]}"
    bridge_b = f"bridge_{uuid.uuid4().hex[:10]}"
    server_client = _SwitchableServerClient(agent_a, bridge_id=bridge_a)
    app = _switch_app(
        tmp_path,
        server_client,
        {agent_a: _spec_without_terminals(), agent_b: _spec_without_terminals()},
    )

    session_id = f"conv_{uuid.uuid4().hex[:12]}"
    dir_a = bridge_dir_for_bridge_id(bridge_a)
    dir_b = bridge_dir_for_bridge_id(bridge_b)
    prepare_bridge_dir(bridge_a, workspace=tmp_path)
    # Production names the conversation in bridge.json; a bridge id here would not match.
    prepare_bridge_dir(session_id, bridge_id=bridge_b, workspace=tmp_path)

    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://runner") as c:
            await _launch_bridged(c, session_id)
            assert (dir_a / _TOOL_RELAY_FILE).exists(), "no relay written for the first bridge"
            old_relay = json.loads((dir_a / _TOOL_RELAY_FILE).read_text())
            assert len(started_relays) == 1
            original_relay = started_relays[0]
            original_socket = original_relay._httpd.socket
            assert not original_relay._closed.is_set()
            assert original_socket.fileno() != -1

            server_client.agent_id = agent_b
            server_client.bridge_id = bridge_b
            await _reset_state(c, session_id)
            await _launch_bridged(c, session_id)

            # Without the fix the cached relay short-circuits before the new
            # bridge dir is computed, so the new harness gets nothing.
            assert (dir_b / _TOOL_RELAY_FILE).exists(), (
                "the new bridge directory received no relay after the switch"
            )
            # The superseded relay is closed, which unlinks its own file.
            assert not (dir_a / _TOOL_RELAY_FILE).exists(), (
                "the previous bridge directory kept a stale relay advertisement"
            )
            assert len(started_relays) == 2
            assert original_relay._closed.is_set()
            assert original_socket.fileno() == -1
            new_relay = json.loads((dir_b / _TOOL_RELAY_FILE).read_text())
            assert new_relay["token"] != old_relay["token"]
            mcp_post = AsyncMock(
                return_value=httpx.Response(
                    200,
                    json={"result": {"content": [{"type": "text", "text": '{"items": []}'}]}},
                    request=httpx.Request("POST", f"http://server/v1/sessions/{session_id}/mcp"),
                )
            )
            monkeypatch.setattr(server_client, "post", mcp_post)
            async with httpx.AsyncClient(trust_env=False) as relay_client:
                refused = await relay_client.post(
                    f"{new_relay['url']}/tool",
                    headers={"Authorization": f"Bearer {old_relay['token']}"},
                    json={"name": "list_comments", "arguments": {}},
                    timeout=2.0,
                )
                assert refused.status_code == 401
                mcp_post.assert_not_awaited()
                response = await relay_client.post(
                    f"{new_relay['url']}/tool",
                    headers={"Authorization": f"Bearer {new_relay['token']}"},
                    json={"name": "list_comments", "arguments": {"status": "pending"}},
                    timeout=2.0,
                )
                assert response.status_code == 200
                result = response.json()
                assert not result.get("isError")
                assert json.loads(result["content"][0]["text"]) == {"items": []}
                mcp_post.assert_awaited_once()
                assert mcp_post.call_args.args == (f"/v1/sessions/{session_id}/mcp",)
                mcp_call = mcp_post.call_args.kwargs["json"]
                assert mcp_call["method"] == "tools/call"
                assert mcp_call["params"]["name"] == "list_comments"
                assert mcp_call["params"]["arguments"] == {"status": "pending"}
    finally:
        with contextlib.suppress(httpx.HTTPError):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://runner"
            ) as c:
                await c.delete(f"/v1/sessions/{session_id}")
        for bdir in (dir_a, dir_b):
            shutil.rmtree(bdir, ignore_errors=True)


@pytest.mark.asyncio
async def test_agent_switch_rebuilds_same_named_tool_schema(tmp_path: Path) -> None:
    """Two agents advertising the same tool names get their own schemas.

    Both agents grant ``sys_session_send``, so the advertised name set is
    identical and a name-level comparison would see no change. The schemas
    differ: each enumerates only its own sub-agent. After a switch the
    harness must be handed agent B's contract.
    """
    agent_a, agent_b = "ag_alpha", "ag_beta"
    server_client = _SwitchableServerClient(agent_a)
    app = _switch_app(
        tmp_path,
        server_client,
        {agent_a: _spec_with_sub_agent("alpha"), agent_b: _spec_with_sub_agent("beta")},
    )

    session_id = f"conv_{uuid.uuid4().hex[:12]}"
    bridge_dir = bridge_dir_for_bridge_id(session_id)
    prepare_bridge_dir(session_id, workspace=tmp_path)
    relay_file = bridge_dir / _TOOL_RELAY_FILE

    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://runner") as c:
            await _launch_bridged(c, session_id)
            names_before = _relay_tool_names(relay_file)
            # Precondition: the spec gate produced the sub-agent enum this
            # test discriminates on.
            assert _sub_agent_enum(relay_file) == {"alpha"}

            server_client.agent_id = agent_b
            await _reset_state(c, session_id)
            await _launch_bridged(c, session_id)

            # Same tool names on both sides — only the schema moved, which is
            # exactly the case a name-only refresh check would miss.
            assert _relay_tool_names(relay_file) == names_before
            assert _sub_agent_enum(relay_file) == {"beta"}, (
                "sys_session_send still advertises the previous agent's sub-agents"
            )
    finally:
        with contextlib.suppress(httpx.HTTPError):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://runner"
            ) as c:
                await c.delete(f"/v1/sessions/{session_id}")
        shutil.rmtree(bridge_dir, ignore_errors=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("switch_bridge", [False, True])
async def test_failed_launch_rolls_back_only_new_relay(
    tmp_path: Path, switch_bridge: bool
) -> None:
    """Failed launches retain an updated existing relay but close a newly started one."""
    agent_a, agent_b = "ag_first", "ag_second"
    server_client = _SwitchableServerClient(agent_a)
    registry = _FailingResourceRegistry(tmp_path)
    app = _switch_app(
        tmp_path,
        server_client,
        {agent_a: _spec_without_terminals(), agent_b: _spec_with_sub_agent("beta")},
        resource_registry=registry,
    )

    session_id = f"conv_{uuid.uuid4().hex[:12]}"
    bridge_dir = bridge_dir_for_bridge_id(session_id)
    prepare_bridge_dir(session_id, workspace=tmp_path)
    relay_file = bridge_dir / _TOOL_RELAY_FILE
    next_bridge_id = f"bridge_{uuid.uuid4().hex[:12]}" if switch_bridge else session_id
    next_bridge_dir = prepare_bridge_dir(next_bridge_id, workspace=tmp_path)

    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://runner") as c:
            await _launch_bridged(c, session_id)
            assert relay_file.exists()  # precondition: agent A's relay is up

            server_client.agent_id = agent_b
            server_client.bridge_id = next_bridge_id
            await _reset_state(c, session_id)

            registry.fail_launch = True
            failed = await _launch_terminal(c, session_id, bridge_inject_dir=True)
            assert failed.status_code == 500

            if switch_bridge:
                assert not relay_file.exists()
                assert not (next_bridge_dir / _TOOL_RELAY_FILE).exists()
            else:
                assert _sub_agent_enum(relay_file) == {"beta"}
    finally:
        with contextlib.suppress(httpx.HTTPError):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://runner"
            ) as c:
                await c.delete(f"/v1/sessions/{session_id}")
        shutil.rmtree(bridge_dir, ignore_errors=True)
        shutil.rmtree(next_bridge_dir, ignore_errors=True)


@pytest.mark.asyncio
async def test_superseded_transfer_start_keeps_the_new_session_advertised(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A transferred session's retry that outlives its transfer must not replace the new relay.

    The previous session's first relay start fails before binding, and its retry
    waits out the backoff. Meanwhile the bridge transfers to the current session,
    whose relay publishes. The previous session's retry then runs the real starter
    and must not advertise over the current session.
    """
    import omnigent.runner.app as runner_app

    register = runner_app.register_resource_routes
    callbacks: dict[str, Any] = {}

    def capture(*args: Any, **kwargs: Any) -> Any:
        callbacks.update(kwargs)
        return register(*args, **kwargs)

    monkeypatch.setattr(runner_app, "register_resource_routes", capture)
    monkeypatch.setattr(runner_app, "_CLAUDE_TRANSFER_RELAY_RETRY_BACKOFF_S", 0.5)
    monkeypatch.setattr(bridge, "_RELAY_SESSION_SETTLE_TIMEOUT_S", 0.5)
    agent_id = "ag_transfer"
    spec = _spec_without_terminals()
    spec.tool_groups.memory = False
    app = _switch_app(tmp_path, _SwitchableServerClient(agent_id), {agent_id: spec})
    previous = f"conv_{uuid.uuid4().hex[:12]}"
    current = f"conv_{uuid.uuid4().hex[:12]}"
    bridge_dir = prepare_bridge_dir(previous, workspace=tmp_path)
    ensure = callbacks["_ensure_comment_relay_started"]

    real_start_tool_relay = bridge.start_tool_relay
    previous_starts = 0
    previous_failed = asyncio.Event()
    executed: list[tuple[str, str]] = []

    def start_tool_relay_failing_first_start(**kwargs: Any) -> Any:
        nonlocal previous_starts
        session_id = kwargs["session_id"]
        if session_id == previous:
            previous_starts += 1
            if previous_starts == 1:
                previous_failed.set()
                raise OSError("relay socket unavailable")
        recording_executor = kwargs["tool_executor"]

        async def record_then_execute(name: str, arguments: dict[str, Any]) -> Any:
            executed.append((session_id, name))
            return await recording_executor(name, arguments)

        return real_start_tool_relay(**{**kwargs, "tool_executor": record_then_execute})

    monkeypatch.setattr(bridge, "start_tool_relay", start_tool_relay_failing_first_start)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://runner"
    ) as client:
        try:
            retry_task = asyncio.create_task(
                runner_app._start_claude_relay_for_inbound_transfer(
                    previous,
                    server_client=None,
                    session_labels={},
                    ensure_comment_relay=ensure,
                )
            )
            await previous_failed.wait()
            # The terminal transfers while the previous session's retry backs off.
            bridge.write_active_session_id(bridge_dir, current)
            await ensure(current, explicit_bridge_dir=bridge_dir, await_notify=False)
            assert bridge.tool_relay_session_id(bridge_dir) == current

            await retry_task

            assert bridge.tool_relay_session_id(bridge_dir) == current
            answer = await asyncio.to_thread(
                bridge._call_relay_tool, bridge_dir, "list_comments", {}
            )
            # The stub server's MCP reply is not an object, so dispatch itself errors; what
            # matters is that the call reached the current session's relay executor.
            assert "does not serve the current session" not in json.dumps(answer)
            assert executed == [(current, "list_comments")]
        finally:
            for session_id in (previous, current):
                with contextlib.suppress(httpx.HTTPError):
                    await client.delete(f"/v1/sessions/{session_id}")
            shutil.rmtree(bridge_dir, ignore_errors=True)


@pytest.mark.asyncio
async def test_transfer_start_advertises_before_the_bridge_names_the_new_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A rotation binds the new session before it moves the bridge, and the relay still starts.

    The bridge names the previous session while the new session's inbound start runs the
    real starter, which must advertise the new session.
    """
    import omnigent.runner.app as runner_app

    register = runner_app.register_resource_routes
    callbacks: dict[str, Any] = {}

    def capture(*args: Any, **kwargs: Any) -> Any:
        callbacks.update(kwargs)
        return register(*args, **kwargs)

    monkeypatch.setattr(runner_app, "register_resource_routes", capture)
    monkeypatch.setattr(bridge, "_RELAY_SESSION_SETTLE_TIMEOUT_S", 0.5)
    agent_id = "ag_transfer"
    spec = _spec_without_terminals()
    spec.tool_groups.memory = False
    app = _switch_app(tmp_path, _SwitchableServerClient(agent_id), {agent_id: spec})
    previous = f"conv_{uuid.uuid4().hex[:12]}"
    current = f"conv_{uuid.uuid4().hex[:12]}"
    bridge_dir = prepare_bridge_dir(previous, workspace=tmp_path)
    bridge.write_active_session_id(bridge_dir, previous)
    ensure = callbacks["_ensure_comment_relay_started"]

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://runner"
    ) as client:
        try:
            await runner_app._start_claude_relay_for_inbound_transfer(
                current,
                server_client=None,
                session_labels={bridge.BRIDGE_ID_LABEL_KEY: previous},
                ensure_comment_relay=ensure,
            )
            assert bridge.tool_relay_session_id(bridge_dir) == current
        finally:
            for session_id in (previous, current):
                with contextlib.suppress(httpx.HTTPError):
                    await client.delete(f"/v1/sessions/{session_id}")
            shutil.rmtree(bridge_dir, ignore_errors=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("await_notify", [False, True])
@pytest.mark.parametrize(
    "change",
    [
        "identical",
        "added",
        "removed",
        "modified",
        "reordered",
        "annotations",
        "missing",
        "replaced",
        "bridge",
    ],
)
async def test_relay_refresh_notifies_only_when_rediscovery_is_needed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str, await_notify: bool
) -> None:
    import omnigent.runner.app as runner_app
    from omnigent.runner import tool_dispatch
    from omnigent.runner.proxy_mcp_manager import ProxyMcpManager

    register = runner_app.register_resource_routes
    callbacks: dict[str, Any] = {}

    def capture(*args: Any, **kwargs: Any) -> Any:
        callbacks.update(kwargs)
        return register(*args, **kwargs)

    monkeypatch.setattr(runner_app, "register_resource_routes", capture)
    notify = Mock()
    monkeypatch.setattr(bridge, "post_tools_changed", notify)
    schemas = [{"name": "memory_write"}, {"name": "memory_get"}]
    monkeypatch.setattr(tool_dispatch, "build_native_relay_tool_schemas", lambda spec: schemas)
    started: list[bridge.ClaudeNativeToolRelay] = []
    start = bridge.start_tool_relay

    def record_start(**kwargs: Any) -> bridge.ClaudeNativeToolRelay:
        relay = start(**kwargs)
        started.append(relay)
        return relay

    monkeypatch.setattr(bridge, "start_tool_relay", record_start)
    call_tool = AsyncMock(return_value='{"ok": true}')
    monkeypatch.setattr(ProxyMcpManager, "call_tool", call_tool)
    spec = _spec_without_terminals()
    app = _switch_app(tmp_path, _SwitchableServerClient("ag_refresh"), {"ag_refresh": spec})
    ensure = callbacks["_ensure_comment_relay_started"]
    session_id = f"conv_{uuid.uuid4().hex[:12]}"
    bridge_dir = prepare_bridge_dir(session_id, workspace=tmp_path)

    async def refresh(directory: Path, entry: ResolvedSpec) -> None:
        await ensure(
            session_id,
            explicit_bridge_dir=directory,
            effective_spec_entry=entry,
            await_notify=await_notify,
        )
        pending = [
            task
            for task in asyncio.all_tasks()
            if task.get_name() == f"tools-changed:{session_id}"
        ]
        if pending:
            await asyncio.wait_for(asyncio.gather(*pending), timeout=5)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://runner"
    ) as client:
        try:
            await refresh(bridge_dir, ResolvedSpec(spec=spec, workdir=tmp_path))
            assert notify.call_count == 1
            relay = started[0]
            previous_executor = relay._tool_executor
            relay_file = bridge_dir / _TOOL_RELAY_FILE
            previous_info = json.loads(relay_file.read_text())
            if change == "added":
                schemas = [*schemas, {"name": "extra"}]
            elif change == "removed":
                schemas = schemas[:1]
            elif change == "modified":
                schemas = [{**schemas[0], "description": "Updated description"}, schemas[1]]
            elif change == "reordered":
                schemas = list(reversed(schemas))
            elif change == "annotations":
                # Same names and parameters, but only built-in memory reads get annotations.
                schemas = [{"name": "memory_write"}, {"name": "memory_get"}]
                monkeypatch.setattr("omnigent.spec.types.MEMORY_TOOL_NAMES", frozenset())
            elif change == "missing":
                relay_file.unlink()
            elif change == "replaced":
                relay_file.write_text(json.dumps({**previous_info, "url": "http://localhost:1"}))
            elif change == "bridge":
                bridge_dir = prepare_bridge_dir(
                    session_id, bridge_id=f"bridge_{uuid.uuid4().hex[:12]}", workspace=tmp_path
                )
            # The write tool has no annotation: refreshing its live permission set alone
            # must not require rediscovery when the normalized schemas stay the same.
            relay._managed_memory_tools = frozenset()
            updated_spec = _spec_without_terminals()
            await refresh(bridge_dir, ResolvedSpec(spec=updated_spec, workdir=tmp_path))
            assert notify.call_count == (1 if change == "identical" else 2)
            active = started[-1]
            assert active._tool_executor is not previous_executor
            expected_memory = frozenset() if change == "annotations" else MEMORY_TOOL_NAMES
            assert active._managed_memory_tools == expected_memory.intersection(
                tool["name"] for tool in schemas
            )
            assert await active._tool_executor("memory_write", {}) == {"ok": True}
            assert call_tool.await_args.args[0] is updated_spec
            updated_info = json.loads((bridge_dir / _TOOL_RELAY_FILE).read_text())
            if change == "bridge":
                assert len(started) == 2
                assert relay._closed.is_set()
            else:
                assert len(started) == 1
                assert updated_info["url"] == previous_info["url"]
                assert updated_info["token"] == previous_info["token"]
            if change == "identical":
                assert updated_info["tools"] == previous_info["tools"]
        finally:
            await client.delete(f"/v1/sessions/{session_id}")
            for relay in started:
                shutil.rmtree(relay._bridge_dir, ignore_errors=True)
