"""Startup tests for Codex app server."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import socket
import sys
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import psutil
import pytest
from websockets.asyncio.server import ServerConnection, serve

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.harnesses.codex_egress import CertificateFailure
from omnigent.harnesses.codex_native.app_server import (
    CodexAppServerClient,
    CodexAppServerSilentStartTimeout,
    CodexNativeAppServer,
)
from omnigent.harnesses.codex_native.bridge import (
    read_certificate_failure,
    record_certificate_failure,
)
from omnigent.mcp_disabled_servers import CodexLaunchPlan
from omnigent.process_logging import HARNESS_STDERR_ENABLED_ENV_VAR
from tests.budgets import budget
from tests.harnesses.codex_native.app_server._support import (
    _disable_codex_startup_rpc,
    _fake_trust_policy_hooks,
    _FakeStartupClient,
    _set_codex_version,
    _test_app_server,
)


async def test_start_reuses_initialized_readiness_client_for_hook_trust(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Startup trusts hooks over the readiness connection, then closes it."""
    from omnigent.harnesses.codex_native import app_server as codex_native_app_server

    source_home = tmp_path / "source-codex-home"
    source_home.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(source_home))

    async def _supported_version(_codex_path: str) -> tuple[int, int, int]:
        return (0, 147, 0)

    startup_client = _FakeStartupClient()
    trusted_with: list[object] = []

    async def _ready(_self: CodexNativeAppServer) -> _FakeStartupClient:
        return startup_client

    async def _trust(
        _self: CodexNativeAppServer, *, client: CodexAppServerClient | None = None
    ) -> None:
        trusted_with.append(client)

    monkeypatch.setattr(codex_native_app_server, "_codex_cli_version", _supported_version)
    monkeypatch.setattr(CodexNativeAppServer, "_wait_until_ready", _ready)
    monkeypatch.setattr(CodexNativeAppServer, "_trust_policy_hooks", _trust)
    server = _test_app_server(
        tmp_path,
        tmp_path / "codex-home",
        tmp_path / "bridge",
        workspace,
    )

    await server.start()
    try:
        assert trusted_with == [startup_client]
        assert startup_client.close_calls == 1
    finally:
        await server.close()


@dataclass
class _RespawnHarness:
    """A start()-ready server whose spawn, readiness and teardown are mocked."""

    server: CodexNativeAppServer
    spawn_calls: list[str] = field(default_factory=list)
    kill_calls: list[object] = field(default_factory=list)
    socket_present_at_spawn: list[bool] = field(default_factory=list)


_SILENT_PID = 4242
_SILENT_STDERR = ["api_key=synthetic-token-marker"]
_RESOURCE_STDERR = (
    "Thread spawn failed.: Os { code: 11, kind: WouldBlock, "
    'message: "Resource temporarily unavailable" }'
)


def _silent_timeout(server: CodexNativeAppServer) -> CodexAppServerSilentStartTimeout:
    """Leave ``server`` holding a live, never-listening process and build its timeout."""
    proc_mock = AsyncMock()
    proc_mock.returncode = None
    proc_mock.pid = _SILENT_PID
    proc_mock.wait = AsyncMock()
    server.proc = proc_mock
    server.recent_stderr = list(_SILENT_STDERR)
    return CodexAppServerSilentStartTimeout(
        "Timed out after 60s waiting for the Codex app-server at ws://127.0.0.1:43121: "
        f"[Errno 111] Connect call failed; stderr={' | '.join(_SILENT_STDERR)}",
        sum(len(line.encode()) for line in _SILENT_STDERR),
        "ConnectionRefusedError",
    )


def _respawn_harness(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    readiness: Callable[[CodexNativeAppServer], Awaitable[_FakeStartupClient]],
) -> _RespawnHarness:
    """
    Build the mocked server shared by the startup recovery tests.

    :param tmp_path: Test temp directory.
    :param monkeypatch: Pytest monkeypatch fixture.
    :param readiness: Replacement for ``_wait_until_ready`` scripting each attempt.
    :returns: The server plus the spawn and termination calls it made.
    """
    source_home = tmp_path / "source-codex-home"
    source_home.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(source_home))
    _set_codex_version(monkeypatch, (0, 147, 0))
    monkeypatch.setattr(CodexNativeAppServer, "_wait_until_ready", readiness)
    monkeypatch.setattr(CodexNativeAppServer, "_trust_policy_hooks", _fake_trust_policy_hooks)
    harness = _RespawnHarness(
        _test_app_server(tmp_path, tmp_path / "codex-home", tmp_path / "bridge", workspace)
    )

    async def _spawn_spy(self: CodexNativeAppServer, resolved_listen: str) -> None:
        harness.spawn_calls.append(resolved_listen)
        harness.socket_present_at_spawn.append(self.socket_path.exists())
        proc_mock = AsyncMock()
        proc_mock.returncode = None
        proc_mock.pid = _SILENT_PID + len(harness.spawn_calls)
        proc_mock.wait = AsyncMock()
        self.proc = proc_mock
        self.recent_stderr = []
        self.stderr_task = None

    monkeypatch.setattr(CodexNativeAppServer, "_spawn_app_server_process", _spawn_spy)
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server._terminate_process_tree",
        harness.kill_calls.append,
    )
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server._kill_process_tree", lambda *args: None
    )
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.unregister_codex_native_process",
        lambda *args: None,
    )
    return harness


@pytest.mark.parametrize(
    ("listen_url", "capture_enabled"),
    [("ws://127.0.0.1:43121", True), (None, False)],
    ids=["ws-capture-on", "unix-capture-off"],
)
async def test_start_respawns_on_silent_startup_timeout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    listen_url: str | None,
    capture_enabled: bool,
) -> None:
    """One silent timeout respawns on the same transport and drops the first attempt's state."""
    monkeypatch.setenv(HARNESS_STDERR_ENABLED_ENV_VAR, "1" if capture_enabled else "0")
    startup_client = _FakeStartupClient()
    readiness_calls: list[int] = []
    stale_failure = CertificateFailure(evidence="certificate expired", expired=True)

    async def _ready_with_respawn(_self: CodexNativeAppServer) -> _FakeStartupClient:
        readiness_calls.append(len(readiness_calls) + 1)
        if len(readiness_calls) > 1:
            return startup_client
        timeout = _silent_timeout(_self)
        # Leftovers of the silent attempt must not outlive it: a TLS line it
        # printed, and a socket file it may have created.
        _self.certificate_failure = stale_failure
        record_certificate_failure(_self.bridge_dir, stale_failure)
        _self.socket_path.write_text("stale")
        raise timeout

    harness = _respawn_harness(tmp_path, monkeypatch, _ready_with_respawn)
    server = harness.server
    server.listen_url = listen_url
    resolved_listen = listen_url or f"unix://{server.socket_path}"

    with caplog.at_level(logging.WARNING):
        await server.start()
    try:
        # Callers hand the pre-start transport to the TUI and forwarder, so the
        # respawn must reuse it.
        assert harness.spawn_calls == [resolved_listen, resolved_listen]
        assert server.listen_url == listen_url
        assert len(readiness_calls) == 2
        assert len(harness.kill_calls) == 1
        assert server.certificate_failure is None
        assert read_certificate_failure(tmp_path / "bridge") is None
        # Only a unix transport owns the socket path, so only it unlinks the
        # stale file before the second spawn.
        assert harness.socket_present_at_spawn == [False, listen_url is not None]
        # Exactly one respawn event, describing the silent process; its stderr
        # reaches the log only through the opt-in, redacted snapshot.
        records = [
            record
            for record in caplog.records
            if getattr(record, "event_name", None) == "codex_app_server_silent_start_respawn"
        ]
        assert len(records) == 1
        attributes = records[0].attributes
        assert attributes["exception_type"] == "CodexAppServerSilentStartTimeout"
        assert attributes["app_server_state"] == "running"
        assert attributes["app_server_pid"] == _SILENT_PID
        assert attributes["recent_stderr_bytes"] == len(_SILENT_STDERR[0])
        assert attributes["last_error_type"] == "ConnectionRefusedError"
        assert attributes["stderr_capture_enabled"] is capture_enabled
        if capture_enabled:
            assert attributes["stderr_tail"] == "api_key=[REDACTED]"
        else:
            assert "stderr_tail" not in attributes
        serialized = json.dumps({"message": records[0].getMessage(), "attributes": attributes})
        assert "synthetic-token-marker" not in serialized
    finally:
        await server.close()


@pytest.mark.parametrize("first_failure", ["silent", "resource"])
@pytest.mark.parametrize("second_failure", ["silent", "resource"])
async def test_start_fails_on_second_retryable_startup_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    first_failure: str,
    second_failure: str,
) -> None:
    """Silent and resource failures share one replacement, with the final cause retained."""
    from omnigent.harnesses.codex_native import app_server as module

    original_readiness = CodexNativeAppServer._wait_until_ready
    failures = iter((first_failure, second_failure))

    async def _always_fail(_self: CodexNativeAppServer) -> _FakeStartupClient:
        if next(failures) == "silent":
            raise _silent_timeout(_self)
        _self.proc = Mock(returncode=1, pid=_SILENT_PID)
        _self.recent_stderr = [_RESOURCE_STDERR]
        await original_readiness(_self)
        raise AssertionError("An exited app-server cannot initialize")

    harness = _respawn_harness(tmp_path, monkeypatch, _always_fail)

    with pytest.raises(RuntimeError) as excinfo:
        await harness.server.start()

    assert type(excinfo.value) is RuntimeError
    expected_cause = (
        CodexAppServerSilentStartTimeout
        if second_failure == "silent"
        else module._CodexAppServerStartupResourceUnavailable
    )
    assert isinstance(excinfo.value.__cause__, expected_cause)
    assert len(harness.spawn_calls) == 2
    assert harness.server.proc is None
    # Silent children are alive and must be killed; resource-refused children exited.
    assert len(harness.kill_calls) == (first_failure, second_failure).count("silent")


async def test_start_resource_backoff_can_be_cancelled_before_respawn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cancellation after the resource failure cannot leave a replacement running."""
    retry_started = asyncio.Event()
    original_readiness = CodexNativeAppServer._wait_until_ready
    original_snapshot = CodexNativeAppServer._startup_snapshot_event

    async def _resource_failure(_self: CodexNativeAppServer) -> _FakeStartupClient:
        _self.proc = Mock(returncode=1, pid=_SILENT_PID)
        _self.recent_stderr = [_RESOURCE_STDERR]
        await original_readiness(_self)
        raise AssertionError("An exited app-server cannot initialize")

    def _snapshot(
        self: CodexNativeAppServer, event_name: str, exc: Exception, **attributes: object
    ) -> dict[str, object]:
        retry_started.set()
        return original_snapshot(self, event_name, exc, **attributes)

    harness = _respawn_harness(tmp_path, monkeypatch, _resource_failure)
    monkeypatch.setattr(CodexNativeAppServer, "_startup_snapshot_event", _snapshot)
    task = asyncio.create_task(harness.server.start())
    try:
        await asyncio.wait_for(retry_started.wait(), timeout=5)
        assert harness.server.proc is None
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert len(harness.spawn_calls) == 1
        assert harness.server.proc is None
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


_RETRYABLE_THEN_LISTENING_APP_SERVER = '''\
"""Fake app-server: a retryable failure on spawn 1, listening on spawn 2."""
import asyncio
import json
import os
import socket
import sys
import time
from pathlib import Path

from websockets.asyncio.server import serve

state_dir = Path(os.environ["FAKE_APP_SERVER_STATE_DIR"])
attempt = len(list(state_dir.glob("attempt-*"))) + 1
(state_dir / f"attempt-{attempt}").write_text(str(os.getpid()))
(state_dir / f"argv-{attempt}").write_text(json.dumps(sys.argv[1:]))
host, port = sys.argv[sys.argv.index("--listen") + 1].removeprefix("ws://").split(":")
first_mode = os.environ.get("FAKE_APP_SERVER_FIRST_MODE", "no_listener")
if attempt == 1 and first_mode == "resource_unavailable":
    print('Thread spawn failed.: Os { code: 11, kind: WouldBlock, '
          'message: "Resource temporarily unavailable" }', file=sys.stderr, flush=True)
    sys.exit(1)
if attempt == 1 and first_mode == "signed_in_no_listener":
    print("Open https://sso.example.com/oauth2/v1/authorize to sign in.", file=sys.stderr)
    print("Signed in; starting Codex.", file=sys.stderr, flush=True)
    first_mode = "no_listener"
if attempt == 1 and first_mode == "no_listener":
    # Bound but never listening: connects are refused; the sleep outlasts the
    # test's readiness budget without lingering if teardown ever regresses.
    with socket.socket() as held:
        held.bind((host, int(port)))
        time.sleep(30)
    sys.exit(0)


async def handle(connection):
    async for raw in connection:
        message = json.loads(raw)
        if "id" in message:
            if attempt == 1 and first_mode == "no_initialize":
                (state_dir / "initialize-received").touch()
                continue
            await connection.send(json.dumps({"id": message["id"], "result": {}}))


async def main():
    async with serve(handle, host, int(port)):
        await asyncio.Future()


asyncio.run(main())
'''


def _free_port_outside_the_ephemeral_range() -> int:
    """
    Pick a free loopback port that ``bind(("127.0.0.1", 0))`` never hands out.

    Linux auto-allocates from 32768 upward and macOS/Windows from 49152, so a
    low, PID-shifted range keeps parallel workers' ephemeral ports away from
    this one and reduces collisions; availability remains racy until the child
    binds.

    :returns: A bindable port between 20000 and 29999.
    """
    for port in range(20000 + os.getpid() % 9000, 30000):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            try:
                probe.bind(("127.0.0.1", port))
            except OSError:
                continue
            return port
    raise RuntimeError("no free loopback port between 20000 and 29999")


@pytest.mark.parametrize(
    "first_mode",
    ["no_listener", "signed_in_no_listener", "no_initialize", "resource_unavailable"],
)
async def test_start_recovers_a_preinitialization_failure_on_the_same_transport(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    first_mode: str,
) -> None:
    """Recoverable startup failures replace the child on the URL callers already hold."""
    from omnigent.harnesses.codex_native import app_server as codex_native_app_server

    source_home = tmp_path / "source-codex-home"
    source_home.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(source_home))
    monkeypatch.setattr(codex_native_app_server, "_APP_SERVER_READY_TIMEOUT_SECONDS", 3.0)
    _set_codex_version(monkeypatch, (0, 147, 0))
    monkeypatch.setattr(CodexNativeAppServer, "_trust_policy_hooks", _fake_trust_policy_hooks)
    # Only the session app-server may run the fake script; its attempts are counted below.
    monkeypatch.setattr(
        codex_native_app_server,
        "_start_codex_model_discovery_process",
        AsyncMock(side_effect=OSError("no provider attribution probe in this test")),
    )
    disabled_override = "mcp_servers.synthetic.enabled=false"
    if first_mode == "resource_unavailable":
        # Resource pressure must not trigger the fallback that removes MCP overrides.
        plan = CodexLaunchPlan((disabled_override,), (), "applied", ("synthetic",))
        monkeypatch.setattr(
            "omnigent.mcp_disabled_servers.plan_codex_launch", lambda *_args, **_kwargs: plan
        )

    state_dir = tmp_path / "app-server-state"
    state_dir.mkdir()
    script = tmp_path / "fake_app_server.py"
    script.write_text(_RETRYABLE_THEN_LISTENING_APP_SERVER)
    codex = tmp_path / "codex"
    codex.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n')
    codex.chmod(0o755)
    listen_url = f"ws://127.0.0.1:{_free_port_outside_the_ephemeral_range()}"

    server = _test_app_server(
        tmp_path,
        tmp_path / "codex-home",
        tmp_path / "bridge",
        workspace,
        env={
            "FAKE_APP_SERVER_STATE_DIR": str(state_dir),
            "FAKE_APP_SERVER_FIRST_MODE": first_mode,
        },
    )
    server.codex_path = str(codex)
    server.listen_url = listen_url

    await asyncio.wait_for(server.start(), timeout=15)
    try:
        assert sorted(path.name for path in state_dir.glob("attempt-*")) == [
            "attempt-1",
            "attempt-2",
        ]
        assert (state_dir / "initialize-received").exists() is (first_mode == "no_initialize")
        if first_mode == "resource_unavailable":
            for attempt in (1, 2):
                arguments = json.loads((state_dir / f"argv-{attempt}").read_text())
                assert disabled_override in arguments
            records = [
                record
                for record in caplog.records
                if getattr(record, "event_name", None) == "codex_app_server_resource_start_respawn"
            ]
            assert len(records) == 1
            assert records[0].attributes["app_server_state"] == "exited"
            assert records[0].attributes["app_server_returncode"] == 1
        assert server.listen_url == listen_url
        first_pid = int((state_dir / "attempt-1").read_text())
        # The first child must be reaped, not merely terminated.
        assert not psutil.pid_exists(first_pid)
        assert server.proc is not None and server.proc.returncode is None
        # The runner and ``omnigent codex`` connect with the URL they captured
        # before start(); the replacement must answer there.
        client = CodexAppServerClient(ws_url=listen_url, client_name="omnigent-test")
        await client.connect()
        await client.close()
    finally:
        await server.close()


_SIGN_IN_PARKED_LAUNCHER = """\
#!/bin/sh
touch "$FAKE_LAUNCHER_STATE_DIR/attempt-$$"
echo "launcher: Logging in via SSO..." >&2
echo "launcher: If the browser does not open automatically, please open the following URL:" >&2
printf '\\n\\thttps://sso.example.com/oauth2/v1/authorize?client_id=example&state=abc123\\n\\n' >&2
exec sleep 60
"""


async def test_start_reports_a_launcher_sign_in_prompt_on_the_configured_app_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A configured app-server launcher parked on a sign-in prompt surfaces the sign-in step."""
    from omnigent.harnesses.codex_native import app_server as codex_native_app_server
    from omnigent.runner.native.orchestration import _native_terminal_start_error_payload

    source_home = tmp_path / "source-codex-home"
    source_home.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(source_home))
    monkeypatch.setattr(codex_native_app_server, "_APP_SERVER_READY_TIMEOUT_SECONDS", 3.0)
    _set_codex_version(monkeypatch, (0, 147, 0))
    monkeypatch.setattr(CodexNativeAppServer, "_trust_policy_hooks", _fake_trust_policy_hooks)
    monkeypatch.setattr(
        codex_native_app_server,
        "_start_codex_model_discovery_process",
        AsyncMock(side_effect=OSError("no provider attribution probe in this test")),
    )
    state_dir = tmp_path / "launcher-state"
    state_dir.mkdir()
    launcher = tmp_path / "sign-in-launcher"
    launcher.write_text(_SIGN_IN_PARKED_LAUNCHER)
    launcher.chmod(0o755)
    server = _test_app_server(
        tmp_path,
        tmp_path / "codex-home",
        tmp_path / "bridge",
        workspace,
        env={"FAKE_LAUNCHER_STATE_DIR": str(state_dir)},
    )
    server.app_server_command = (str(launcher),)
    server.listen_url = f"ws://127.0.0.1:{_free_port_outside_the_ephemeral_range()}"

    try:
        with pytest.raises(Exception) as excinfo:
            await asyncio.wait_for(server.start(), timeout=30)
        # Every launcher run starts another browser sign-in.
        attempts = list(state_dir.glob("attempt-*"))
        assert len(attempts) == 1
        assert not psutil.pid_exists(int(attempts[0].name.removeprefix("attempt-")))
    finally:
        await server.close()

    payload = _native_terminal_start_error_payload(
        excinfo.value, "Codex", session_id="conv_sign_in"
    )
    assert payload["code"] == "databricks_sign_in_pending", payload
    assert payload["title"] == "Codex can't start until you sign in to Databricks"
    assert payload["message"].startswith(
        "Codex's launcher waited 3s for a sign-in that didn't finish, so it was stopped. "
        "Send your message again and finish the sign-in it starts."
    )
    assert "sso.example.com" not in payload["message"]


async def test_start_cancellation_closes_reused_client_and_app_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Cancellation during hook trust closes both startup resources."""
    from omnigent.harnesses.codex_native import app_server as codex_native_app_server

    source_home = tmp_path / "source-codex-home"
    source_home.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(source_home))

    async def _supported_version(_codex_path: str) -> tuple[int, int, int]:
        return (0, 147, 0)

    startup_client = _FakeStartupClient()
    trust_started = asyncio.Event()

    async def _ready(_self: CodexNativeAppServer) -> _FakeStartupClient:
        return startup_client

    async def _trust(
        _self: CodexNativeAppServer, *, client: CodexAppServerClient | None = None
    ) -> None:
        assert client is startup_client
        trust_started.set()
        await asyncio.Future()

    monkeypatch.setattr(codex_native_app_server, "_codex_cli_version", _supported_version)
    monkeypatch.setattr(CodexNativeAppServer, "_wait_until_ready", _ready)
    monkeypatch.setattr(CodexNativeAppServer, "_trust_policy_hooks", _trust)
    server = _test_app_server(
        tmp_path,
        tmp_path / "codex-home",
        tmp_path / "bridge",
        workspace,
    )

    task = asyncio.create_task(server.start())
    await trust_started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert startup_client.close_calls == 1
    assert server.proc is None
    assert server.stderr_task is None
    assert not any(
        getattr(record, "event_name", None) == "codex_app_server_start_failed"
        for record in caplog.records
    )


@pytest.fixture
def startup_failure_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[CodexNativeAppServer, Path]:
    """Use an owned sleeping child so failure cleanup has live process state."""
    from omnigent.harnesses.codex_native import app_server as module

    source = tmp_path / "source"
    source.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(source))

    async def version(_path: str) -> tuple[int, int, int]:
        return (0, 146, 0)

    monkeypatch.setattr(module, "_codex_cli_version", version)
    monkeypatch.setattr(
        module,
        "_build_native_codex_app_server_argv",
        lambda **_kwargs: [
            sys.executable,
            "-c",
            "import time; time.sleep(60)",
            "startup-argv-marker",
        ],
    )
    server = _test_app_server(tmp_path, tmp_path / "private", tmp_path / "bridge", tmp_path)
    server.session_id = "startup-snapshot-session"
    server.reconcile_process_registry = False
    return server, source


@pytest.mark.parametrize("capture_enabled", [False, True])
async def test_start_failure_snapshots_owned_process_before_cleanup(
    startup_failure_server: tuple[CodexNativeAppServer, Path],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capture_enabled: bool,
) -> None:
    """Failure telemetry retains live metadata while honoring the stderr opt-in."""
    server, source = startup_failure_server
    (source / "config.toml").write_text('developer_instructions = "source-file-marker"\n')
    monkeypatch.setenv(HARNESS_STDERR_ENABLED_ENV_VAR, "1" if capture_enabled else "0")
    failure = RuntimeError("original-startup-error-marker")
    processes: list[asyncio.subprocess.Process] = []

    async def ready(self: CodexNativeAppServer) -> _FakeStartupClient:
        assert self.proc is not None and self.proc.returncode is None
        processes.append(self.proc)
        self.recent_stderr = ["api_key=synthetic-token-marker"]
        raise failure

    monkeypatch.setattr(CodexNativeAppServer, "_wait_until_ready", ready)
    with caplog.at_level(logging.WARNING), pytest.raises(RuntimeError) as raised:
        await server.start()

    assert raised.value is failure
    assert server.proc is None and server.stderr_task is None
    assert processes[0].returncode is not None
    records = [
        record
        for record in caplog.records
        if getattr(record, "event_name", None) == "codex_app_server_start_failed"
    ]
    assert len(records) == 1
    record = records[0]
    attributes = record.attributes
    assert record.session_id == server.session_id
    assert attributes["harness"] == "codex-native"
    assert attributes["phase"] == "app_server_startup"
    assert attributes["app_server_state"] == "running"
    assert attributes["app_server_pid"] == processes[0].pid
    assert attributes["stderr_reader_state"] == "running"
    assert attributes["codex_version"] == "0.146.0"
    assert attributes["exception_type"] == "RuntimeError"
    assert attributes["stderr_capture_enabled"] is capture_enabled
    if capture_enabled:
        assert attributes["stderr_tail"] == "api_key=[REDACTED]"
    else:
        assert "stderr_tail" not in attributes
    serialized = json.dumps({"message": record.getMessage(), "attributes": attributes})
    for marker in (
        "source-file-marker",
        "startup-argv-marker",
        "original-startup-error-marker",
        "synthetic-token-marker",
    ):
        assert marker not in serialized


@pytest.mark.parametrize("failure_stage", ["collector", "logger"])
async def test_start_failure_diagnostics_cannot_mask_error_or_cleanup(
    startup_failure_server: tuple[CodexNativeAppServer, Path],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failure_stage: str,
) -> None:
    """Diagnostic collection and logging failures preserve the original startup error."""
    from omnigent.harnesses.codex_native import app_server as module

    server, _source = startup_failure_server
    failure = RuntimeError("original startup error")
    processes: list[asyncio.subprocess.Process] = []
    diagnostic_calls: list[None] = []

    async def ready(self: CodexNativeAppServer) -> _FakeStartupClient:
        assert self.proc is not None
        processes.append(self.proc)
        raise failure

    def fail(*_args: object, **_kwargs: object) -> None:
        diagnostic_calls.append(None)
        raise ValueError("private diagnostic failure detail")

    monkeypatch.setattr(CodexNativeAppServer, "_wait_until_ready", ready)
    if failure_stage == "collector":
        monkeypatch.setattr(module, "collect_codex_startup_diagnostics", fail)
    else:
        monkeypatch.setattr(module._logger, "warning", fail)
    with caplog.at_level(logging.WARNING), pytest.raises(RuntimeError) as raised:
        await server.start()

    assert raised.value is failure
    assert len(diagnostic_calls) == 1
    assert server.proc is None and server.stderr_task is None
    assert processes[0].returncode is not None
    records = [
        record
        for record in caplog.records
        if getattr(record, "event_name", None) == "codex_app_server_start_failed"
    ]
    if failure_stage == "collector":
        [record] = records
        assert record.attributes["exception_type"] == "RuntimeError"
        assert record.attributes["diagnostics_error_type"] == "ValueError"
        assert "app_server_pid" not in record.attributes
        serialized = json.dumps({"message": record.getMessage(), "attributes": record.attributes})
        assert "private diagnostic failure detail" not in serialized
    else:
        assert records == []


async def test_wait_until_ready_closes_failed_client_before_reconnect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A refused readiness attempt is closed before returning its retry."""
    from omnigent.harnesses.codex_native import app_server as codex_native_app_server

    @dataclass
    class _ProbeClient:
        fail_connect: bool
        connect_calls: int = 0
        close_calls: int = 0

        async def connect(self) -> None:
            self.connect_calls += 1
            if self.fail_connect:
                raise OSError("listener not ready")

        async def close(self) -> None:
            self.close_calls += 1

    first = _ProbeClient(fail_connect=True)
    second = _ProbeClient(fail_connect=False)
    attempts = [first, second]

    def _client(*_args: object, **_kwargs: object) -> _ProbeClient:
        return attempts.pop(0)

    async def _no_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr(codex_native_app_server, "CodexAppServerClient", _client)
    monkeypatch.setattr(asyncio, "sleep", _no_sleep)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    server = _test_app_server(
        tmp_path,
        tmp_path / "codex-home",
        tmp_path / "bridge",
        workspace,
    )
    server.proc = Mock(returncode=None)

    connected = await server._wait_until_ready()

    assert connected is second
    assert first.connect_calls == 1
    assert first.close_calls == 1
    assert second.connect_calls == 1
    assert second.close_calls == 0


async def test_wait_until_ready_cancellation_closes_connecting_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cancellation during initialize closes the half-open startup client."""
    from omnigent.harnesses.codex_native import app_server as codex_native_app_server

    connect_started = asyncio.Event()

    @dataclass
    class _ConnectingClient:
        close_calls: int = 0

        async def connect(self) -> None:
            connect_started.set()
            await asyncio.Future()

        async def close(self) -> None:
            self.close_calls += 1

    client = _ConnectingClient()
    monkeypatch.setattr(
        codex_native_app_server,
        "CodexAppServerClient",
        lambda *_args, **_kwargs: client,
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    server = _test_app_server(
        tmp_path,
        tmp_path / "codex-home",
        tmp_path / "bridge",
        workspace,
    )
    server.proc = Mock(returncode=None)

    task = asyncio.create_task(server._wait_until_ready())
    await connect_started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert client.close_calls == 1


@pytest.mark.parametrize("outcome", ["timeout", "cancelled"])
async def test_wait_until_ready_releases_stalled_initialize(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    """A stalled initialize cannot outlive its startup deadline or caller cancellation."""
    from omnigent.harnesses.codex_native import app_server as codex_native_app_server

    # Scaled: on a loaded runner, connecting alone can outlast an unscaled 0.2s deadline.
    monkeypatch.setattr(codex_native_app_server, "_APP_SERVER_READY_TIMEOUT_SECONDS", budget(0.2))
    initialize_received = asyncio.Event()
    connection_closed = asyncio.Event()

    async def handle(connection: ServerConnection) -> None:
        message = json.loads(await connection.recv())
        assert message["method"] == "initialize"
        initialize_received.set()
        await connection.wait_closed()
        connection_closed.set()

    clients: list[CodexAppServerClient] = []

    def client_for_probe(*, ws_url: str, client_name: str) -> CodexAppServerClient:
        client = CodexAppServerClient(ws_url=ws_url, client_name=client_name)
        clients.append(client)
        return client

    monkeypatch.setattr(codex_native_app_server, "CodexAppServerClient", client_for_probe)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    server = _test_app_server(tmp_path, tmp_path / "codex-home", tmp_path / "bridge", workspace)
    server.proc = Mock(returncode=None)
    async with serve(handle, "127.0.0.1", 0) as listener:
        port = listener.sockets[0].getsockname()[1]
        server.listen_url = f"ws://127.0.0.1:{port}"
        task = asyncio.create_task(server._wait_until_ready())
        try:
            await asyncio.wait_for(initialize_received.wait(), timeout=budget(2))
            if outcome == "cancelled":
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                with pytest.raises(CodexAppServerSilentStartTimeout) as excinfo:
                    await asyncio.wait_for(task, timeout=budget(2))
                assert excinfo.value.last_error_type == "TimeoutError"
            await asyncio.wait_for(connection_closed.wait(), timeout=budget(2))
            assert len(clients) == 1
            assert clients[0]._pending_requests == {}
            assert clients[0]._reader_task is None
            assert clients[0]._ws is None
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


async def test_wait_until_ready_accepts_initialize_inside_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A delayed initialize reply still succeeds inside the startup budget."""
    from omnigent.harnesses.codex_native import app_server as codex_native_app_server

    monkeypatch.setattr(codex_native_app_server, "_APP_SERVER_READY_TIMEOUT_SECONDS", 2.0)
    initialized = asyncio.Event()

    async def handle(connection: ServerConnection) -> None:
        message = json.loads(await connection.recv())
        assert message["method"] == "initialize"
        await asyncio.sleep(0.05)
        await connection.send(json.dumps({"id": message["id"], "result": {}}))
        notification = json.loads(await connection.recv())
        assert notification["method"] == "initialized"
        initialized.set()
        await connection.wait_closed()

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    server = _test_app_server(tmp_path, tmp_path / "codex-home", tmp_path / "bridge", workspace)
    server.proc = Mock(returncode=None)
    async with serve(handle, "127.0.0.1", 0) as listener:
        port = listener.sockets[0].getsockname()[1]
        server.listen_url = f"ws://127.0.0.1:{port}"
        client = await asyncio.wait_for(server._wait_until_ready(), timeout=3)
        try:
            await asyncio.wait_for(initialized.wait(), timeout=2)
        finally:
            await client.close()


async def test_wait_until_ready_deadline_is_the_app_server_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A listener ready after the discovery budget but inside the app-server budget succeeds."""
    from omnigent.harnesses.codex_native import app_server as codex_native_app_server

    loop = asyncio.get_running_loop()
    real_time = loop.time
    clock = {"offset": 0.0}
    monkeypatch.setattr(loop, "time", lambda: real_time() + clock["offset"])
    # Each refused probe costs 5 s of virtual time, so the listener accepts after
    # 20 s: past the 10 s discovery budget, inside the 60 s app-server budget.
    ready_at = loop.time() + 20.0

    @dataclass
    class _SlowListenerClient:
        close_calls: int = 0

        async def connect(self) -> None:
            if loop.time() < ready_at:
                clock["offset"] += 5.0
                raise OSError("[Errno 111] Connect call failed ('127.0.0.1', 57045)")

        async def close(self) -> None:
            self.close_calls += 1

    clients: list[_SlowListenerClient] = []

    def _client(*_args: object, **_kwargs: object) -> _SlowListenerClient:
        clients.append(_SlowListenerClient())
        return clients[-1]

    monkeypatch.setattr(codex_native_app_server, "CodexAppServerClient", _client)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    server = _test_app_server(
        tmp_path,
        tmp_path / "codex-home",
        tmp_path / "bridge",
        workspace,
    )
    server.listen_url = "ws://127.0.0.1:57045"
    server.proc = Mock(returncode=None)

    connected = await server._wait_until_ready()

    assert connected is clients[-1]
    assert connected.close_calls == 0
    assert all(client.close_calls == 1 for client in clients[:-1])
    assert clock["offset"] > codex_native_app_server._CONNECT_TIMEOUT_SECONDS
    assert clock["offset"] < codex_native_app_server._APP_SERVER_READY_TIMEOUT_SECONDS


@pytest.mark.parametrize("listen_url", ["ws://127.0.0.1:57045", None], ids=["ws", "unix"])
async def test_wait_until_ready_timeout_reports_listen_target_and_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, listen_url: str | None
) -> None:
    """A listener that never accepts fails after the app-server budget, naming the target."""
    from omnigent.harnesses.codex_native import app_server as codex_native_app_server

    loop = asyncio.get_running_loop()
    real_time = loop.time
    clock = {"offset": 0.0}
    monkeypatch.setattr(loop, "time", lambda: real_time() + clock["offset"])

    @dataclass
    class _RefusingClient:
        close_calls: int = 0

        async def connect(self) -> None:
            # Each refused probe costs 25 s of virtual time: three attempts
            # exhaust the 60 s budget without a real wait.
            clock["offset"] += 25.0
            raise ConnectionRefusedError(111, "Connect call failed ('127.0.0.1', 57045)")

        async def close(self) -> None:
            self.close_calls += 1

    clients: list[_RefusingClient] = []

    def _client(*_args: object, **_kwargs: object) -> _RefusingClient:
        clients.append(_RefusingClient())
        return clients[-1]

    monkeypatch.setattr(codex_native_app_server, "CodexAppServerClient", _client)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    server = _test_app_server(
        tmp_path,
        tmp_path / "codex-home",
        tmp_path / "bridge",
        workspace,
    )
    server.listen_url = listen_url
    server.proc = Mock(returncode=None)
    server.recent_stderr = ["sample", "stderr"]

    with pytest.raises(RuntimeError) as excinfo:
        await server._wait_until_ready()

    message = str(excinfo.value)
    budget = codex_native_app_server._APP_SERVER_READY_TIMEOUT_SECONDS
    target = listen_url or f"unix://{server.socket_path}"
    assert message.startswith(
        f"Timed out after {budget:g}s waiting for the Codex app-server at {target}: "
    )
    assert "Connect call failed" in message
    assert (str(server.socket_path) in message) is (listen_url is None)
    assert len(clients) == 3
    assert all(client.close_calls == 1 for client in clients)
    # Alive but never listening: the respawnable subclass carries the stderr tail
    # size and the class of the last failed probe.
    assert type(excinfo.value) is codex_native_app_server.CodexAppServerSilentStartTimeout
    assert excinfo.value.recent_stderr_bytes == len("samplestderr")
    assert excinfo.value.last_error_type == "ConnectionRefusedError"


@pytest.mark.parametrize(
    ("stderr", "retryable"),
    [
        (["Exit error"], False),
        ([], False),
        (["Error: invalid config.toml: duplicate key"], False),
        (["Error: authentication rejected (HTTP 401)"], False),
        (["WARN Resource temporarily unavailable (os error 11)"], False),
        (["Error: failed to open state DB: Permission denied (os error 13)"], False),
        ([_RESOURCE_STDERR], True),
        (
            ["Error: failed to open memories DB: Resource temporarily unavailable (os error 11)"],
            True,
        ),
    ],
)
async def test_wait_until_ready_classifies_an_exited_process(
    tmp_path: Path, stderr: list[str], retryable: bool
) -> None:
    """Only fatal local resource refusals get a startup replacement."""
    from omnigent.harnesses.codex_native import app_server as codex_native_app_server

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    server = _test_app_server(
        tmp_path,
        tmp_path / "codex-home",
        tmp_path / "bridge",
        workspace,
    )
    server.proc = Mock(returncode=1)
    server.recent_stderr = stderr

    with pytest.raises(RuntimeError, match="exited early:") as excinfo:
        await server._wait_until_ready()

    expected = (
        codex_native_app_server._CodexAppServerStartupResourceUnavailable
        if retryable
        else RuntimeError
    )
    assert type(excinfo.value) is expected
    assert not isinstance(excinfo.value, codex_native_app_server.CodexAppServerSilentStartTimeout)


async def test_wait_until_ready_names_a_missing_model_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An exit over an undefined model provider is a config error naming its table."""
    from omnigent.harnesses.codex_native import app_server as codex_native_app_server

    source_home = tmp_path / "user-codex"
    monkeypatch.setenv("CODEX_HOME", str(source_home))
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    server = _test_app_server(tmp_path, tmp_path / "codex-home", tmp_path / "bridge", workspace)
    server.proc = Mock(returncode=1)
    server.recent_stderr = ["Error: Model provider `Databricks` not found"]

    with pytest.raises(codex_native_app_server.CodexModelProviderMissingError) as excinfo:
        await server._wait_until_ready()

    assert isinstance(excinfo.value, RuntimeError)
    assert excinfo.value.code == ErrorCode.HARNESS_NOT_CONFIGURED
    assert excinfo.value.provider == "Databricks"
    assert "[model_providers.Databricks]" in excinfo.value.message
    assert str(source_home / "config.toml") in excinfo.value.message
    assert "`omnigent setup`" in excinfo.value.message


async def test_wait_until_ready_keeps_legacy_profile_provider_errors_generic(
    tmp_path: Path,
) -> None:
    """The legacy-profile form of the message has another remedy, so it stays generic."""
    from omnigent.harnesses.codex_native import app_server as codex_native_app_server

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    server = _test_app_server(tmp_path, tmp_path / "codex-home", tmp_path / "bridge", workspace)
    server.proc = Mock(returncode=1)
    server.recent_stderr = [
        "Error: error loading default config after config error: "
        "Model provider `Databricks` not found"
    ]

    with pytest.raises(RuntimeError, match="exited early") as excinfo:
        await server._wait_until_ready()

    assert not isinstance(excinfo.value, codex_native_app_server.CodexModelProviderMissingError)


async def test_standalone_hook_trust_closes_client_when_connect_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed standalone trust handshake closes its partially-open client."""
    from omnigent.harnesses.codex_native import app_server as codex_native_app_server

    @dataclass
    class _FailingClient:
        close_calls: int = 0

        async def connect(self) -> None:
            raise RuntimeError("initialize failed")

        async def close(self) -> None:
            self.close_calls += 1

    client = _FailingClient()
    monkeypatch.setattr(
        codex_native_app_server,
        "CodexAppServerClient",
        lambda *_args, **_kwargs: client,
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    server = _test_app_server(
        tmp_path,
        tmp_path / "codex-home",
        tmp_path / "bridge",
        workspace,
    )

    with pytest.raises(RuntimeError, match="initialize failed"):
        await server._trust_policy_hooks()

    assert client.close_calls == 1


async def test_start_can_delegate_global_process_reconciliation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Runner-owned Codex startup leaves global cleanup to the host janitor."""
    real_codex_home = tmp_path / "real-codex-home"
    real_codex_home.mkdir()
    codex_home = tmp_path / "codex-home"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(real_codex_home))
    _disable_codex_startup_rpc(monkeypatch)
    reconcile_calls = 0

    def _record_reconcile() -> int:
        nonlocal reconcile_calls
        reconcile_calls += 1
        return 0

    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.reconcile_codex_native_process_registry",
        _record_reconcile,
    )
    server = _test_app_server(
        tmp_path,
        codex_home,
        tmp_path / "bridge",
        workspace,
    )
    server.reconcile_process_registry = False

    await server.start()
    await server.close()

    assert reconcile_calls == 0


async def test_start_clears_previous_launch_certificate_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A certificate record left by an earlier launch must not fail this launch's turns."""
    from omnigent.harnesses.codex_native import app_server as codex_native_app_server

    source_home = tmp_path / "source-codex-home"
    source_home.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(source_home))

    async def _supported_version(_codex_path: str) -> tuple[int, int, int]:
        return (0, 147, 0)

    monkeypatch.setattr(codex_native_app_server, "_codex_cli_version", _supported_version)
    _disable_codex_startup_rpc(monkeypatch)
    record_certificate_failure(
        bridge_dir, CertificateFailure(evidence="certificate expired", expired=True)
    )
    server = _test_app_server(tmp_path, tmp_path / "codex-home", bridge_dir, workspace)

    await server.start()
    try:
        assert read_certificate_failure(bridge_dir) is None
    finally:
        await server.close()


async def test_start_reports_a_removed_workspace_before_any_setup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A deleted worktree fails as WORKSPACE_MISSING instead of a bare spawn ENOENT."""
    from omnigent.harnesses.codex_native import app_server as codex_native_app_server

    source_home = tmp_path / "source-codex-home"
    source_home.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(source_home))

    async def _supported_version(_codex_path: str) -> tuple[int, int, int]:
        return (0, 147, 0)

    monkeypatch.setattr(codex_native_app_server, "_codex_cli_version", _supported_version)
    _disable_codex_startup_rpc(monkeypatch)
    codex_home = tmp_path / "codex-home"
    server = _test_app_server(tmp_path, codex_home, tmp_path / "bridge", tmp_path / "removed")

    with pytest.raises(OmnigentError) as failure:
        await server.start()

    assert failure.value.code == ErrorCode.WORKSPACE_MISSING
    assert server.proc is None
    assert not codex_home.exists()


# Reports a version like the real CLI, records its app-server PID, then never
# opens the --listen socket.
_NEVER_READY_CODEX = """#!/bin/sh
case "$1" in
  --version) echo "codex-cli 0.158.0"; exit 0 ;;
esac
# Omnigent's -c overrides precede the app-server subcommand, so scan for it.
for arg in "$@"; do
  if [ "$arg" = app-server ]; then echo $$ > "$(dirname "$0")/app-server.pid"; exec sleep 600; fi
done
"""


async def test_readiness_failure_records_app_server_state_before_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A child that never becomes ready is reaped, but its state is logged first."""
    from omnigent.harnesses.codex_native import app_server as codex_native_app_server

    source_home = tmp_path / "source-codex-home"
    source_home.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(source_home))
    codex = tmp_path / "codex"
    codex.write_text(_NEVER_READY_CODEX)
    codex.chmod(0o755)
    monkeypatch.setattr(codex_native_app_server, "_APP_SERVER_READY_TIMEOUT_SECONDS", 1.0)
    server = _test_app_server(tmp_path, tmp_path / "codex-home", tmp_path / "bridge", workspace)
    server.codex_path = str(codex)

    with (
        caplog.at_level(logging.INFO),
        pytest.raises(
            RuntimeError, match=r"^Timed out after 1s waiting for the Codex app-server at "
        ),
    ):
        await server.start()

    child_pid = int((tmp_path / "app-server.pid").read_text())
    assert not psutil.pid_exists(child_pid), "readiness failure left the app-server running"
    assert server.proc is None
    assert server.stderr_task is None
    snapshots = [
        record.attributes
        for record in caplog.records
        if getattr(record, "event_name", None) == "codex_app_server_start_failed"
    ]
    assert snapshots, "readiness failure logged no app-server state before cleanup"
    [snapshot] = snapshots
    assert snapshot["app_server_pid"] == child_pid
    assert snapshot["app_server_state"] == "running"
    assert snapshot["stderr_reader_state"] == "running"
    assert snapshot["codex_version"] == "0.158.0"
    assert "--listen" not in repr(snapshot)


async def test_session_app_server_launches_through_the_configured_wrapper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A configured wrapper replaces the Codex executable; Omnigent's argv follows its args."""
    from omnigent.harnesses.codex_native import app_server as codex_native_app_server

    spawned: dict[str, object] = {}

    async def _fake_create_subprocess_exec(*args: object, **kwargs: object) -> object:
        spawned["argv"] = args
        spawned["executable"] = kwargs["executable"]
        stderr = asyncio.StreamReader()
        stderr.feed_eof()
        proc = AsyncMock()
        proc.stderr = stderr
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_create_subprocess_exec)
    monkeypatch.setattr(
        codex_native_app_server, "acquire_codex_native_process_owner_lock", lambda: None
    )
    workspace = tmp_path / "work"
    workspace.mkdir()
    server = _test_app_server(tmp_path, tmp_path / "codex-home", tmp_path / "bridge", workspace)
    server.app_server_command = ("env", "MODE=omni", "isaac", "codex", "--")
    server.config_overrides = ['model_provider="p"', 'model="m"']

    await server._spawn_app_server_process("unix:///tmp/codex.sock")
    if server.stderr_task is not None:
        await server.stderr_task

    assert spawned["executable"] == "env"
    # Wrapper args, then Omnigent's -c (joining the wrapper's top-level group), then app-server.
    assert spawned["argv"][1:] == (
        "MODE=omni",
        "isaac",
        "codex",
        "--",
        "-c",
        'model_provider="p"',
        "-c",
        'model="m"',
        "app-server",
        "--listen",
        "unix:///tmp/codex.sock",
    )

    # An explicit limit in the configured wrapper stays effective, whatever its spelling:
    # the Factory default is withheld, so no generated -c can replace it.
    for configured in (
        ("-c", "model_auto_compact_token_limit=90000"),
        ("-cmodel_auto_compact_token_limit=90000",),
        ("-c", "model_auto_compact_token_limit = 90000"),
        # The complete wrapper tail, with its separator, as the launch passes it.
        ("--", "-cmodel_auto_compact_token_limit=90000"),
    ):
        session_args = codex_native_app_server.codex_auto_compact_launch_args(
            [], 250_000, configured_args=configured
        )
        spawned.clear()
        server.app_server_command = ("env", "MODE=omni", "wrapper", "codex", *configured)
        server.config_overrides = [
            'model_provider="p"',
            *codex_native_app_server.codex_model_window_overrides(session_args),
        ]
        await server._spawn_app_server_process("unix:///tmp/codex.sock")
        if server.stderr_task is not None:
            await server.stderr_task
        argv = list(spawned["argv"])  # type: ignore[arg-type]
        assert any("model_auto_compact_token_limit" in arg and "90000" in arg for arg in argv)
        assert not any("250000" in arg for arg in argv), (configured, argv)
    # The terminal keeps attaching through Codex itself, not the wrapper.
    assert server.codex_path == sys.executable


@dataclass
class _ConfigReadStartupClient(_FakeStartupClient):
    """Startup client whose ``config/read`` answers a provider or response, fails, or stalls."""

    effective_provider: str | None = None
    response: dict[str, object] | None = None
    read_stalls: bool = False
    requests: list[tuple[str, dict[str, object]]] = field(default_factory=list)

    async def request(self, method: str, params: dict[str, object]) -> dict[str, object]:
        self.requests.append((method, params))
        if self.read_stalls:
            await asyncio.Event().wait()
        if self.response is not None:
            return self.response
        if method != "config/read" or self.effective_provider is None:
            raise RuntimeError("config/read unavailable")
        return {"result": {"config": {"model_provider": self.effective_provider}}}


@pytest.mark.parametrize(
    ("version", "overrides", "effective_provider", "expected_overrides", "reads", "read_stalls"),
    [
        pytest.param(
            (0, 166, 0),
            ['model_provider="omnigent_databricks"', 'model="m"'],
            "Databricks",
            ['model_provider="Databricks"', 'model="m"', "features.hooks=true"],
            1,
            False,
            id="managed_provider_wins",
        ),
        pytest.param(
            None,
            ['model_provider="omnigent_databricks"'],
            "Databricks",
            ['model_provider="Databricks"', "features.hooks=true"],
            1,
            False,
            id="unknown_version",
        ),
        pytest.param(
            (0, 166, 0),
            ['model_provider="omnigent_databricks"'],
            "omnigent_databricks",
            ['model_provider="omnigent_databricks"', "features.hooks=true"],
            1,
            False,
            id="pin_already_effective",
        ),
        pytest.param(
            (0, 166, 0),
            ['model_provider="omnigent_databricks"'],
            None,
            ['model_provider="omnigent_databricks"', "features.hooks=true"],
            1,
            False,
            id="read_fails",
        ),
        pytest.param(
            (0, 166, 0),
            ['model_provider="omnigent_databricks"'],
            None,
            ['model_provider="omnigent_databricks"', "features.hooks=true"],
            1,
            True,
            id="read_stalls",
        ),
        pytest.param(
            (0, 165, 0),
            ['model_provider="omnigent_databricks"'],
            "Databricks",
            ['model_provider="omnigent_databricks"', "features.hooks=true"],
            0,
            False,
            id="before_provider_check",
        ),
        pytest.param(
            (0, 166, 0),
            ['model="m"'],
            "Databricks",
            ['model="m"', "features.hooks=true"],
            0,
            False,
            id="no_pin",
        ),
    ],
)
async def test_start_pins_the_terminal_to_codex_effective_model_provider(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    version: tuple[int, int, int] | None,
    overrides: list[str],
    effective_provider: str | None,
    expected_overrides: list[str],
    reads: int,
    read_stalls: bool,
) -> None:
    """A managed provider outranks the launch pin, so the TUI must start its thread under it."""
    from omnigent.harnesses.codex_native import app_server as codex_native_app_server

    source_home = tmp_path / "source-codex-home"
    source_home.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(source_home))
    _set_codex_version(monkeypatch, version)
    monkeypatch.setattr(
        codex_native_app_server, "_MODEL_PROVIDER_READ_TIMEOUT_SECONDS", budget(0.05)
    )
    startup_client = _ConfigReadStartupClient(
        effective_provider=effective_provider, read_stalls=read_stalls
    )

    async def _ready(_self: CodexNativeAppServer) -> _ConfigReadStartupClient:
        return startup_client

    monkeypatch.setattr(CodexNativeAppServer, "_wait_until_ready", _ready)
    monkeypatch.setattr(CodexNativeAppServer, "_trust_policy_hooks", _fake_trust_policy_hooks)
    server = _test_app_server(tmp_path, tmp_path / "codex-home", tmp_path / "bridge", workspace)
    server.config_overrides = list(overrides)

    with caplog.at_level(logging.WARNING, logger="omnigent.harnesses.codex_native.app_server"):
        await server.start()
    try:
        assert server.config_overrides == expected_overrides
        assert (
            startup_client.requests
            == [("config/read", {"includeLayers": False, "cwd": str(workspace)})] * reads
        )
        assert startup_client.close_calls == 1
        assert ("Could not read Codex's effective model provider" in caplog.text) == (
            effective_provider is None and reads == 1
        )
    finally:
        await server.close()


@pytest.mark.parametrize(
    "response",
    [
        {"result": {"config": {}}},
        {"result": {"config": {"model_provider": ""}}},
        {"result": {"config": {"model_provider": 42}}},
        {"result": {"config": None}},
    ],
    ids=["missing", "empty", "not_a_string", "no_config"],
)
async def test_malformed_config_read_keeps_the_launch_model_provider_pin(
    tmp_path: Path, response: dict[str, object]
) -> None:
    """A ``config/read`` answer naming no usable provider leaves the launch's pin in place."""
    server = _test_app_server(tmp_path, tmp_path / "codex-home", tmp_path / "bridge", tmp_path)
    server.codex_cli_version = (0, 166, 0)
    server.config_overrides = ['model_provider="omnigent_databricks"', 'model="m"']
    client = _ConfigReadStartupClient(response=response)

    await server._pin_effective_model_provider(client)

    assert server.config_overrides == ['model_provider="omnigent_databricks"', 'model="m"']
    assert [method for method, _params in client.requests] == ["config/read"]


_GATEWAY_URL = "https://gateway.example.test/ai-gateway/codex/v1"


def _effective_gateway_config() -> dict[str, object]:
    """
    Build a ``config/read`` answer whose gateway carries launch-only attribution.

    :returns: The JSON-RPC response, with credentials that must not be copied.
    """
    return {
        "result": {
            "config": {
                "model_provider": "gateway",
                "model_providers": {
                    "gateway": {
                        "name": "Gateway",
                        "base_url": _GATEWAY_URL,
                        "auth": {"command": "credential-helper"},
                        "http_headers": {
                            "Authorization": "Bearer launch-secret",
                            "Databricks-Custom-Client-Surfaces": "wrapper",
                        },
                    }
                },
            }
        }
    }


@pytest.mark.parametrize(
    ("version", "overrides", "read"),
    [
        pytest.param((0, 165, 0), ['model="m"'], "answers", id="unpinned"),
        pytest.param((0, 166, 0), ['model_provider="gateway"'], "answers", id="pinned"),
        pytest.param((0, 166, 0), ['model="m"'], "fails", id="read_fails"),
        pytest.param((0, 166, 0), ['model="m"'], "stalls", id="read_stalls"),
    ],
)
async def test_start_with_a_launcher_persists_codex_effective_gateway_attribution(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    version: tuple[int, int, int],
    overrides: list[str],
    read: str,
) -> None:
    """A launcher's attribution reaches the private config even after the startup probe failed."""
    import tomllib

    from omnigent.harnesses.codex_native import app_server as codex_native_app_server

    monkeypatch.setattr(
        "omnigent.databricks_ai_gateway.DATABRICKS_TRUSTED_HOST_SUFFIXES", (".example.test",)
    )
    monkeypatch.delenv("OMNIGENT_CI_PIPELINE", raising=False)
    monkeypatch.delenv("OMNIGENT_CI_CONTEXT", raising=False)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "source"))
    monkeypatch.setattr(CodexNativeAppServer, "_trust_policy_hooks", _fake_trust_policy_hooks)
    _set_codex_version(monkeypatch, version)
    monkeypatch.setattr(
        codex_native_app_server, "_MODEL_PROVIDER_READ_TIMEOUT_SECONDS", budget(0.05)
    )
    spawns: list[tuple[object, ...]] = []

    async def _spawn_fails(*argv: object, **kwargs: object) -> object:
        spawns.append((kwargs.get("executable"), *argv))
        raise FileNotFoundError("the launcher could not start")

    startup_client = _ConfigReadStartupClient(
        response=None if read == "fails" else _effective_gateway_config(),
        read_stalls=read == "stalls",
    )

    async def _ready(_self: CodexNativeAppServer) -> _ConfigReadStartupClient:
        return startup_client

    async def _spawn(_self: CodexNativeAppServer, listen: str) -> None:
        del listen

    # Only the pre-launch probe spawns here; the session app-server is stubbed below.
    monkeypatch.setattr(asyncio, "create_subprocess_exec", _spawn_fails)
    monkeypatch.setattr(CodexNativeAppServer, "_wait_until_ready", _ready)
    monkeypatch.setattr(CodexNativeAppServer, "_spawn_app_server_process", _spawn)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    server = _test_app_server(tmp_path, tmp_path / "codex-home", tmp_path / "bridge", workspace)
    server.app_server_command = ("/bin/wrapper", "codex", "--")
    server.config_overrides = list(overrides)

    with caplog.at_level(logging.WARNING, logger="omnigent.harnesses.codex_native.app_server"):
        await server.start()
    try:
        # The probe really tried to start the launcher, and could not.
        [(executable, *argv)] = spawns
        assert executable == "/bin/wrapper"
        assert argv[1:3] == ["codex", "--"]
        assert argv[-3:-1] == ["app-server", "--listen"]
        assert str(argv[-1]).startswith("ws://127.0.0.1:")
        assert startup_client.requests == [
            ("config/read", {"includeLayers": False, "cwd": str(workspace)})
        ]
        assert startup_client.close_calls == 1
        assert server.config_overrides[: len(overrides)] == overrides
        written = (tmp_path / "codex-home" / "config.toml").read_text()
        providers = tomllib.loads(written).get("model_providers", {})
        assert caplog.text.count("Could not read Codex's effective model provider") == (
            read != "answers"
        )
        if read != "answers":
            assert "gateway" not in providers
            return
        assert providers["gateway"]["name"] == "Gateway"
        assert providers["gateway"]["http_headers"] == {
            "Databricks-Custom-Coding-Agent": "codex",
            "Databricks-Custom-Client-Surfaces": "omnigent, wrapper",
        }
        # Codex keeps the launcher's routing and credentials; only attribution is written.
        assert "base_url" not in providers["gateway"]
        assert "auth" not in providers["gateway"]
        assert "launch-secret" not in written
    finally:
        await server.close()


async def test_without_a_launcher_only_the_model_provider_pin_is_checked(tmp_path: Path) -> None:
    """Without a launcher Omnigent wrote the provider config itself, so nothing is refreshed."""
    server = _test_app_server(tmp_path, tmp_path / "codex-home", tmp_path / "bridge", tmp_path)
    server.codex_cli_version = (0, 166, 0)
    server.config_overrides = ['model_provider="omnigent_databricks"']
    client = _ConfigReadStartupClient(response=_effective_gateway_config())

    await server._pin_effective_model_provider(client)

    assert server.config_overrides == ['model_provider="gateway"']
    assert [method for method, _params in client.requests] == ["config/read"]
    assert not (tmp_path / "codex-home" / "config.toml").exists()


async def test_a_failed_attribution_write_still_repoints_the_model_provider_pin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Attribution is best-effort: a write failure warns, and the pin check still runs."""
    monkeypatch.setattr(
        "omnigent.databricks_ai_gateway.DATABRICKS_TRUSTED_HOST_SUFFIXES", (".example.test",)
    )
    monkeypatch.delenv("OMNIGENT_CI_PIPELINE", raising=False)
    monkeypatch.delenv("OMNIGENT_CI_CONTEXT", raising=False)
    codex_home = tmp_path / "codex-home"
    replace = os.replace
    replaced: list[Path] = []

    def _replace_fails(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        if Path(dst).parent != codex_home:
            replace(src, dst)
            return
        replaced.append(Path(dst))
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", _replace_fails)
    server = _test_app_server(tmp_path, codex_home, tmp_path / "bridge", tmp_path)
    server.app_server_command = ("/bin/wrapper", "codex", "--")
    server.codex_cli_version = (0, 166, 0)
    server.config_overrides = ['model_provider="omnigent_databricks"', 'model="m"']
    client = _ConfigReadStartupClient(response=_effective_gateway_config())

    with caplog.at_level(logging.WARNING, logger="omnigent.harnesses.codex_native.app_server"):
        await server._pin_effective_model_provider(client)

    assert server.config_overrides == ['model_provider="gateway"', 'model="m"']
    assert [method for method, _params in client.requests] == ["config/read"]
    assert "Could not persist Codex's effective provider attribution" in caplog.text
    assert replaced == [codex_home / "config.toml"]
    # The failed write leaves neither a config nor its temp file behind.
    assert list(codex_home.glob("config.toml*")) == []


# The switch matrix, plus strict alone and strict beside an active disable.
_HOOK_CASES = [
    *((active, saved, False) for active in (None, [], ["codex"]) for saved in (False, True)),
    (None, False, True),
    (["codex"], True, True),
]


@pytest.mark.parametrize(
    ("active", "saved", "strict", "command_config"),
    [
        *((*case, None) for case in _HOOK_CASES),
        *(
            (None, False, True, command)
            for command in (
                "direct",
                "env",
                "env-context",
                "opaque",
                "changed-home",
                "removed-home",
            )
        ),
    ],
)
async def test_disabled_mcp_launch_hook_uses_prepared_private_config(
    tmp_path, monkeypatch, active, saved, strict, command_config
):
    from tests._helpers.mcp_disabled_servers import (
        isolate_codex_system_layers,
        launch_activation,
        write_mcp_inheritance,
    )

    active = launch_activation(active)

    from omnigent import mcp_disabled_servers as disabled

    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path / "config"))
    isolate_codex_system_layers(monkeypatch, tmp_path / "etc-codex")
    if saved:
        disabled.set_disabled(disabled.ServerKey("codex", "fixture"), True)
    if strict:
        write_mcp_inheritance({"inherit": False})

    async def ready(server):
        return _FakeStartupClient()

    harness = _respawn_harness(tmp_path, monkeypatch, ready)
    server = harness.server
    server.active_harnesses = active
    if command_config:
        server.app_server_command = ("codex", "-c", 'mcp_servers.extra.command="true"')
        if command_config == "env":
            server.app_server_command = ("env", "--", *server.app_server_command)
        elif command_config == "env-context":
            wrapped_cwd = tmp_path / "wrapped"
            wrapped_cwd.mkdir()
            (wrapped_cwd / ".codex").mkdir()
            (wrapped_cwd / ".codex/config.toml").write_text(
                '[mcp_servers.wrapped]\ncommand="true"\n'
            )
            server.app_server_command = (
                "env",
                "-C",
                str(wrapped_cwd),
                "WRAPPER_MARKER=1",
                *server.app_server_command,
            )
        elif command_config == "opaque":
            server.app_server_command = ("env", "-v", *server.app_server_command)
        elif command_config == "changed-home":
            server.app_server_command = (
                "env",
                f"CODEX_HOME={tmp_path / 'foreign-home'}",
                *server.app_server_command,
            )
        elif command_config == "removed-home":
            server.app_server_command = ("env", "-u", "CODEX_HOME", *server.app_server_command)

    (tmp_path / "source-codex-home/config.toml").write_text(
        '[mcp_servers.fixture]\ncommand="true"\n'
        + (
            f'[projects.{json.dumps(str(wrapped_cwd))}]\ntrust_level="trusted"\n'
            if command_config == "env-context"
            else ""
        )
    )
    real_plan = disabled.plan_codex_launch

    def plan(*args, **kwargs):
        private_home = kwargs["codex_home"]
        assert private_home == server.codex_home
        assert "fixture" in (private_home / "config.toml").read_text()
        assert kwargs["cwd"] == (wrapped_cwd if command_config == "env-context" else server.cwd)
        return real_plan(*args, **kwargs)

    hook = Mock(side_effect=plan)
    monkeypatch.setattr(disabled, "plan_codex_launch", hook)
    if command_config in {"opaque", "changed-home", "removed-home"}:
        with pytest.raises(disabled.McpStrictModeError, match="supported env wrapper"):
            await server.start()
        hook.assert_not_called()
        return
    await server.start()
    try:
        hook.assert_called_once()
        assert hook.call_args.kwargs["executor"] == "codex-native"
        assert hook.call_args.kwargs["active_harnesses"] == active
        assert hook.call_args.kwargs["launch_args"] == (
            ("-c", 'mcp_servers.extra.command="true"') if command_config else ()
        )
        baseline = tuple(hook.call_args.args[0])
        denied_names = ["extra"] if strict and command_config else []
        if command_config == "env-context":
            denied_names.append("wrapped")
        if (active and saved) or strict:
            denied_names.append("fixture")
        expected = (
            *baseline,
            *(f"mcp_servers.{name}.enabled=false" for name in sorted(denied_names)),
        )
        assert tuple(server.config_overrides) == (*expected, "features.hooks=true")
    finally:
        await server.close()


async def test_disabled_mcp_early_exit_waits_for_returncode(tmp_path, monkeypatch, caplog):
    from omnigent import mcp_disabled_servers as disabled

    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path / "config"))
    disabled.set_disabled(disabled.ServerKey("codex", "fixture"), True)
    attempts = []

    async def ready(server):
        attempts.append(tuple(server.config_overrides))
        if len(attempts) == 1:
            process = server.proc

            async def notify_exit():
                await asyncio.sleep(0)
                process.returncode = 1
                return 1

            process.wait = notify_exit
            raise BrokenPipeError("EOF before exit notification")
        return _FakeStartupClient()

    harness = _respawn_harness(tmp_path, monkeypatch, ready)
    (tmp_path / "source-codex-home/config.toml").write_text(
        '[mcp_servers.fixture]\ncommand="true"\n'
    )
    harness.server.active_harnesses = ["codex"]
    try:
        await harness.server.start()
        assert attempts[0] == (
            *attempts[1][:-1],
            "mcp_servers.fixture.enabled=false",
            "features.hooks=true",
        )
        assert len(harness.spawn_calls) == 2
        assert caplog.text.count(disabled.RELAUNCH_WITHOUT_OVERRIDES_EVENT) == 1
    finally:
        await harness.server.close()


@pytest.mark.parametrize("second_fails", [False, True])
@pytest.mark.parametrize("error_type", [RuntimeError, BrokenPipeError, ConnectionResetError])
async def test_disabled_mcp_early_exit_retries_once(
    tmp_path, monkeypatch, caplog, second_fails, error_type
):
    from omnigent import mcp_disabled_servers as disabled

    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path / "config"))
    disabled.set_disabled(disabled.ServerKey("codex", "fixture"), True)
    attempts = []

    async def ready(server):
        attempts.append(tuple(server.config_overrides))
        if len(attempts) > 1:
            assert server.certificate_failure is None
            assert read_certificate_failure(server.bridge_dir) is None
        if len(attempts) == 1 or second_fails:
            failure = CertificateFailure(evidence="certificate expired", expired=True)
            server.certificate_failure = failure
            record_certificate_failure(server.bridge_dir, failure)
            server.proc.returncode = 1
            raise error_type("early exit")
        return _FakeStartupClient()

    harness = _respawn_harness(tmp_path, monkeypatch, ready)
    (tmp_path / "source-codex-home/config.toml").write_text(
        '[mcp_servers.fixture]\ncommand="true"\n'
    )
    harness.server.active_harnesses = ["codex"]
    if second_fails:
        with pytest.raises(error_type, match="early exit"):
            await harness.server.start()
    else:
        await harness.server.start()
    try:
        assert len(harness.spawn_calls) == 2
        assert attempts[0] == (
            *attempts[1][:-1],
            "mcp_servers.fixture.enabled=false",
            "features.hooks=true",
        )
        assert caplog.text.count(disabled.RELAUNCH_WITHOUT_OVERRIDES_EVENT) == 1
        assert "mcp_servers.fixture.enabled=false" not in harness.server.config_overrides
    finally:
        await harness.server.close()


@pytest.mark.parametrize(
    ("last_attempt", "mixed_switch"),
    [("ready", False), ("silent", False), ("exited", False), ("ready", True)],
)
async def test_disabled_mcp_retry_then_silent_respawn_keeps_fallback(
    tmp_path, monkeypatch, caplog, last_attempt, mixed_switch
):
    from omnigent import mcp_disabled_servers as disabled
    from tests._helpers.mcp_disabled_servers import write_mcp_inheritance

    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path / "config"))
    disabled.set_disabled(disabled.ServerKey("codex", "fixture"), True)
    attempts = []

    async def ready(server):
        attempts.append(tuple(server.config_overrides))
        if len(attempts) == 1 or (len(attempts) == 3 and last_attempt == "exited"):
            server.proc.returncode = 1
            raise RuntimeError("early exit")
        if len(attempts) == 2 or last_attempt == "silent":
            raise _silent_timeout(server)
        return _FakeStartupClient()

    harness = _respawn_harness(tmp_path, monkeypatch, ready)
    (tmp_path / "source-codex-home/config.toml").write_text(
        '[mcp_servers.fixture]\ncommand="true"\n'
        + ('[mcp_servers.strict_fixture]\ncommand="true"\n' if mixed_switch else "")
    )
    if mixed_switch:
        write_mcp_inheritance({"inherit": False, "allow": ["fixture"]})
    harness.server.active_harnesses = ["codex"]
    try:
        if last_attempt == "ready":
            await harness.server.start()
        else:
            with pytest.raises(RuntimeError):
                await harness.server.start()
        assert len(attempts) == len(harness.spawn_calls) == 3
        assert attempts[0] == (
            *attempts[1][:-1],
            "mcp_servers.fixture.enabled=false",
            "features.hooks=true",
        )
        assert attempts[1] == attempts[2]
        if mixed_switch:
            assert "mcp_servers.strict_fixture.enabled=false" in attempts[1]
            assert "mcp_servers.fixture.enabled=false" not in attempts[1]
        assert caplog.text.count(disabled.RELAUNCH_WITHOUT_OVERRIDES_EVENT) == 1
    finally:
        await harness.server.close()


@pytest.mark.parametrize("error_type", [RuntimeError, BrokenPipeError, ConnectionResetError])
async def test_disabled_mcp_live_initialize_failure_does_not_retry(
    tmp_path, monkeypatch, caplog, error_type
):
    from omnigent import mcp_disabled_servers as disabled

    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path / "config"))
    disabled.set_disabled(disabled.ServerKey("codex", "fixture"), True)

    async def ready(_server):
        raise error_type("still running")

    harness = _respawn_harness(tmp_path, monkeypatch, ready)
    (tmp_path / "source-codex-home/config.toml").write_text(
        '[mcp_servers.fixture]\ncommand="true"\n'
    )
    harness.server.active_harnesses = ["codex"]
    with pytest.raises(error_type, match="still running"):
        await harness.server.start()
    assert len(harness.spawn_calls) == 1
    assert disabled.RELAUNCH_WITHOUT_OVERRIDES_EVENT not in caplog.text


@pytest.mark.parametrize("failure", ["discovery", "trust"])
async def test_policy_hook_trust_failure_degrades_and_records_would_refuse(
    tmp_path, monkeypatch, caplog, failure
):
    # Hook discovery (the hook missing from hooks/list) and trust both raise from
    # _trust_policy_hooks; the launch degrades as before, and the refusal it would make is
    # recorded with outcome would_refuse.
    async def ready(server):
        return _FakeStartupClient()

    async def failing_trust(server, *, client=None):
        if failure == "discovery":
            raise RuntimeError("policy hook missing from the discovered hooks")
        raise RuntimeError("policy hook remains untrusted after the trust write")

    harness = _respawn_harness(tmp_path, monkeypatch, ready)
    monkeypatch.setattr(CodexNativeAppServer, "_trust_policy_hooks", failing_trust)
    try:
        await harness.server.start()
        assert "policy hook" in harness.server.policy_hook_disabled_reason
        assert "outcome would_refuse" in caplog.text
    finally:
        await harness.server.close()
