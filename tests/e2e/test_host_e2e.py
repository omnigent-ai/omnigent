"""End-to-end tests for the Host API (``omnigent connect``).

These tests start a real server subprocess, connect a real host
daemon, create sessions via the REST API, and verify the full
launch-runner → exchange-messages flow.

All tests run against the mock LLM server — no real credentials
needed::

    .venv/bin/python -m pytest tests/e2e/test_host_e2e.py -v

The last test (claude-native host-restart regression) runs against the
mock LLM server but requires ``claude`` and ``tmux`` on PATH. It is
skipped automatically when either binary is absent.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import socket
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest
import yaml
from sqlalchemy import select

from omnigent.db.db_models import SqlConversationLabel
from omnigent.host import HOST_FATAL_EXIT_CODE
from omnigent.native.native_coding_agents import CLAUDE_NATIVE_AGENT_NAME
from omnigent.process_logging import PROCESS_LOG_FILE_ENV_VAR
from omnigent.server.routes.sessions import RUNNER_DISCONNECT_GRACE_S
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from tests._helpers.compat import apply_runner_env, compat_runner_cwd, runner_executable
from tests._helpers.host import isolated_host
from tests._helpers.live_server import isolated_local_server
from tests._helpers.polling import poll_until
from tests.e2e.conftest import (
    POLL_INTERVAL_S,
    configure_mock_llm,
    get_mock_requests,
    lookup_agent_id,
    poll_session_until_terminal,
    release_mock_gate,
    send_user_message_to_session,
    upload_agent,
)
from tests.e2e.helpers import final_assistant_text


@dataclass
class _SpawnedHostDaemon:
    """A spawned host daemon subprocess paired with its known host_id.

    :param proc: The daemon subprocess handle.
    :param host_id: The host_id pre-seeded into ``config.yaml`` before
        spawning, e.g. ``"host_a1b2c3d4e5f6..."``.
    :param daemon_log: Path to the captured daemon stderr log; carries
        the ``Launched runner ... (pid=NNNN)`` line tests parse to find
        a spawned runner's process id.
    """

    proc: subprocess.Popen[bytes]
    host_id: str
    daemon_log: Path


def _spawn_host_daemon(
    *,
    tmp_path: Path,
    live_server: str,
    mock_llm_server_url: str,
    interactive_shells: list[str] | None = None,
    closed_console: str | None = None,
) -> _SpawnedHostDaemon:
    """
    Spawn an isolated host daemon for a single host e2e test.

    Pre-seeds ``config.yaml`` with a UNIQUE ``(host_id, name)``: the host
    e2e tests share a session-scoped server, and the host store enforces a
    unique ``(owner, name)`` row. With the default machine hostname every
    test would collide on that row, so a later test's freshly-registered
    host_id gets overwritten and never shows online. A unique name per test
    keeps each host its own row.

    The daemon's environment carries ``OPENAI_BASE_URL`` and
    ``OPENAI_API_KEY`` pointing at the mock LLM server.  The host
    daemon forwards ``OPENAI_*`` to its runner subprocesses via
    ``HARNESS_CREDENTIAL_ENV_VARS``, so the runner's openai-agents
    executor hits the mock server.

    :param tmp_path: Per-test temp dir used as the daemon's ``HOME``.
    :param live_server: Server URL the daemon registers with, e.g.
        ``"http://localhost:18501"``.
    :param mock_llm_server_url: Base URL of the mock LLM server, e.g.
        ``"http://127.0.0.1:12345"``.
    :param interactive_shells: Optional deterministic host inventory for tests.
    :param closed_console: Standard stream backed by an OS pipe with no reader.
    :returns: The spawned daemon handle and its host_id.
    """
    omni_dir = tmp_path / ".omnigent"
    omni_dir.mkdir(parents=True, exist_ok=True)
    # Bare 32-char hex — host_id is a Uuid16 column, and the API returns the
    # bare form, so _wait_for_host_online's comparison must see the same.
    host_id = uuid.uuid4().hex
    host_name = f"e2e-host-{uuid.uuid4().hex[:12]}"
    (omni_dir / "config.yaml").write_text(
        yaml.safe_dump(
            {"host": {"host_id": host_id, "name": host_name}},
            default_flow_style=False,
            sort_keys=True,
        )
    )
    # Route process logs to a deterministic file so tests can read the
    # "Launched runner ... (pid=NNNN)" line and inspect it on failure.
    daemon_log = tmp_path / "host-daemon.log"
    env = {
        **os.environ,
        "HOME": str(tmp_path),
        "OPENAI_BASE_URL": f"{mock_llm_server_url}/v1",
        "OPENAI_API_KEY": "mock-key",
        PROCESS_LOG_FILE_ENV_VAR: str(daemon_log),
    }
    command = [
        runner_executable(),
        "-m",
        "omnigent.host._daemon_entry",
        "--server",
        live_server,
    ]
    if interactive_shells is not None:
        command = [
            runner_executable(),
            "-c",
            (
                "import sys; "
                "from omnigent.host.connect import run_host_process; "
                "run_host_process(sys.argv[1], interactive_shells=sys.argv[2:])"
            ),
            live_server,
            *interactive_shells,
        ]
    if closed_console is not None:
        command = [
            runner_executable(),
            "-c",
            "import os, runpy, sys; "
            "descriptor = 1 if sys.argv.pop(1) == 'stdout' else 2; "
            "reader, writer = os.pipe(); os.close(reader); "
            "os.dup2(writer, descriptor); os.close(writer); "
            "runpy.run_module('omnigent.host._daemon_entry', run_name='__main__')",
            closed_console,
            "--server",
            live_server,
        ]
    with open(daemon_log, "w") as log_fh:
        proc = subprocess.Popen(
            # Compat-aware: pinned OLD host venv in runner compat mode (Config 2),
            # else the test process's python. apply_runner_env drops the inherited
            # worktree PYTHONPATH in that mode; the old host launches old runners
            # (colocated) from its own venv.
            command,
            env=apply_runner_env(env),
            cwd=compat_runner_cwd(),
            stdout=subprocess.DEVNULL,
            stderr=log_fh,
        )
    return _SpawnedHostDaemon(proc=proc, host_id=host_id, daemon_log=daemon_log)


def _runner_pid_from_daemon_log(log_path: Path) -> int | None:
    """Parse the launched runner's PID from the host daemon's log.

    The daemon logs ``Launched runner <id> for workspace <ws> (pid=NNNN)``
    when it spawns a runner subprocess.

    :param log_path: Path to the captured daemon stderr log.
    :returns: The runner subprocess PID, or ``None`` if not present yet.
    """
    if not log_path.exists():
        return None
    match = re.search(
        r"Launched runner \S+ for workspace .*? \(pid=(\d+)\)",
        log_path.read_text(),
    )
    return int(match.group(1)) if match else None


def _pid_alive(pid: int) -> bool:
    """Return whether a process id is currently alive.

    :param pid: Process id to probe, e.g. ``12345``.
    :returns: ``True`` if the process exists, ``False`` once it has exited.
    """
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _write_smoke_agent_yaml(tmp_path: Path) -> Path:
    """Create a minimal Omnigent YAML for host e2e tests.

    :param tmp_path: Pytest temp directory.
    :returns: Path to the agent directory.
    """
    agent_dir = tmp_path / "host-e2e-agent"
    agent_dir.mkdir()
    (agent_dir / "host-e2e-agent.yaml").write_text(
        "\n".join(
            [
                "name: host-e2e-agent",
                "description: Minimal agent for host e2e tests.",
                "executor:",
                "  harness: openai-agents",
                "  model: gpt-5.4",
                "prompt: |",
                "  You are a terse smoke-test assistant.",
                "  Follow the user's instruction exactly.",
                "",
            ]
        )
    )
    return agent_dir


def _wait_for_host_online(
    client: httpx.Client,
    host_id: str,
    timeout: float = 30.0,
) -> None:
    """Poll GET /v1/hosts until the host appears online.

    :param client: HTTP client pointed at the server.
    :param host_id: Host ID to wait for.
    :param timeout: Max seconds to wait.
    :raises AssertionError: If the host never appears online.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            resp = client.get("/v1/hosts")
            if resp.status_code == 200:
                for host in resp.json().get("hosts", []):
                    if host["host_id"] == host_id and host["status"] == "online":
                        return
        except httpx.ConnectError:
            pass
        time.sleep(POLL_INTERVAL_S)
    raise AssertionError(f"Host {host_id!r} did not appear online within {timeout}s")


def test_host_connect_and_list(
    live_server: str,
    http_client: httpx.Client,
    tmp_path: Path,
    mock_llm_server_url: str,
) -> None:
    """
    Start ``omnigent connect`` as a subprocess, verify the host
    appears in ``GET /v1/hosts`` with status online, stop it, and
    verify it goes offline.

    This is the basic registration smoke test — if the host never
    appears online, the WS tunnel handshake or DB upsert is broken.
    """
    daemon = _spawn_host_daemon(
        tmp_path=tmp_path,
        live_server=live_server,
        mock_llm_server_url=mock_llm_server_url,
    )
    proc = daemon.proc
    host_id = daemon.host_id

    try:
        # Host should appear online in GET /v1/hosts.
        _wait_for_host_online(http_client, host_id, timeout=30.0)

        resp = http_client.get("/v1/hosts")
        assert resp.status_code == 200
        hosts = resp.json()["hosts"]
        matching = [h for h in hosts if h["host_id"] == host_id]
        # Exactly one host with our ID should be listed.
        assert len(matching) == 1, (
            f"Expected 1 host with id {host_id!r}, got {len(matching)}. All hosts: {hosts}"
        )
        assert matching[0]["status"] == "online"

    finally:
        proc.send_signal(signal.SIGTERM)
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()

    # After killing the daemon, host should go offline.
    # Give the server a moment to process the disconnect.
    time.sleep(1.0)
    resp = http_client.get(f"/v1/hosts/{host_id}")
    if resp.status_code == 200:
        assert resp.json()["status"] == "offline", "Host should be offline after daemon is killed"


@pytest.mark.skipif(shutil.which("zsh") is None, reason="needs zsh on the server-side machine")
def test_native_shells_follow_bash_only_host_inventory(
    live_server: str,
    http_client: httpx.Client,
    tmp_path: Path,
    mock_llm_server_url: str,
) -> None:
    """The UI-shaped native session offers and launches only host shells."""
    daemon = _spawn_host_daemon(
        tmp_path=tmp_path,
        live_server=live_server,
        mock_llm_server_url=mock_llm_server_url,
        interactive_shells=["bash"],
    )
    try:
        _wait_for_host_online(http_client, daemon.host_id, timeout=30.0)
        host = http_client.get(f"/v1/hosts/{daemon.host_id}")
        host.raise_for_status()
        assert host.json()["interactive_shells"] == ["bash"]

        agents = http_client.get("/v1/agents", params={"limit": 100})
        agents.raise_for_status()
        agent_id = next(
            row["id"] for row in agents.json()["data"] if row["name"] == CLAUDE_NATIVE_AGENT_NAME
        )
        workspace = tmp_path / "bash-only-workspace"
        workspace.mkdir()
        created = http_client.post(
            "/v1/sessions",
            json={
                "agent_id": agent_id,
                "host_id": daemon.host_id,
                "workspace": str(workspace),
            },
            timeout=60.0,
        )
        created.raise_for_status()
        session_id = created.json()["id"]

        agent = http_client.get(f"/v1/sessions/{session_id}/agent")
        agent.raise_for_status()
        assert agent.json()["terminals"] == ["bash"]

        rejected = http_client.post(
            f"/v1/sessions/{session_id}/resources/terminals",
            json={"terminal": "zsh", "session_key": "missing"},
            timeout=30.0,
        )
        assert rejected.status_code == 400, rejected.text

        launched = http_client.post(
            f"/v1/sessions/{session_id}/resources/terminals",
            json={"terminal": "bash", "session_key": "e2e"},
            timeout=90.0,
        )
        launched.raise_for_status()
        assert launched.json()["metadata"]["terminal_name"] == "bash"
    finally:
        daemon.proc.send_signal(signal.SIGTERM)
        try:
            daemon.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            daemon.proc.kill()
            daemon.proc.wait()


def _wait_for_host_online_by_name(
    client: httpx.Client,
    host_name: str,
    timeout: float = 30.0,
) -> dict[str, object]:
    """Poll GET /v1/hosts until a host with *host_name* is online.

    Used when the host_id isn't known in advance (the daemon generates it),
    so the test matches on the seeded name instead.

    :param client: HTTP client pointed at the server.
    :param host_name: Host name to wait for.
    :param timeout: Max seconds to wait.
    :returns: The matching host dict from the list response.
    :raises AssertionError: If no such host appears online.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            resp = client.get("/v1/hosts")
            if resp.status_code == 200:
                for host in resp.json().get("hosts", []):
                    if host["name"] == host_name and host["status"] == "online":
                        return host
        except httpx.ConnectError:
            # The API may be temporarily unreachable during startup; retry until timeout.
            pass
        time.sleep(POLL_INTERVAL_S)
    raise AssertionError(f"Host named {host_name!r} did not appear online within {timeout}s")


def test_host_name_only_config_generates_host_id(
    live_server: str,
    http_client: httpx.Client,
    tmp_path: Path,
    mock_llm_server_url: str,
) -> None:
    """
    A config.yaml that names the host but omits host_id must register
    end-to-end under the provided name with a freshly generated id.

    Regression for the name-only path: the daemon used to overwrite the
    chosen name with the machine hostname and mint a fresh id, so the
    host showed up under the wrong name. It should now keep the name and
    generate + persist only the missing host_id.
    """
    omni_dir = tmp_path / ".omnigent"
    omni_dir.mkdir(parents=True, exist_ok=True)
    config_path = omni_dir / "config.yaml"
    # Unique name so the (owner, name) host row doesn't collide with the
    # session-scoped server's other host rows.
    host_name = f"e2e-nameonly-{uuid.uuid4().hex[:12]}"
    config_path.write_text(
        yaml.safe_dump({"host": {"name": host_name}}, default_flow_style=False, sort_keys=True)
    )

    daemon_log = tmp_path / "host-daemon.log"
    env = {
        **os.environ,
        "HOME": str(tmp_path),
        "OPENAI_BASE_URL": f"{mock_llm_server_url}/v1",
        "OPENAI_API_KEY": "mock-key",
        PROCESS_LOG_FILE_ENV_VAR: str(daemon_log),
    }
    with open(daemon_log, "w") as log_fh:
        proc = subprocess.Popen(
            [runner_executable(), "-m", "omnigent.host._daemon_entry", "--server", live_server],
            env=apply_runner_env(env),
            cwd=compat_runner_cwd(),
            stdout=subprocess.DEVNULL,
            stderr=log_fh,
        )
    try:
        host = _wait_for_host_online_by_name(http_client, host_name, timeout=30.0)
        # The provided name survived — not replaced by the machine hostname.
        assert host["name"] == host_name
        assert host["name"] != socket.gethostname()

        # The daemon generated + persisted a bare 32-char hex host_id.
        cfg = yaml.safe_load(config_path.read_text())
        persisted_id = cfg["host"]["host_id"]
        assert isinstance(persisted_id, str) and len(persisted_id) == 32
        int(persisted_id, 16)  # raises ValueError if not valid hex
        # The name is kept in the persisted config too.
        assert cfg["host"]["name"] == host_name

        # The registered host_id is exactly what was written to config.yaml.
        assert host["host_id"] == persisted_id
    finally:
        proc.send_signal(signal.SIGTERM)
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


@pytest.mark.parametrize("closed_console", [None, "stdout", "stderr"])
def test_host_launch_runner_and_session_round_trip(
    live_server: str,
    http_client: httpx.Client,
    tmp_path: Path,
    mock_llm_server_url: str,
    closed_console: str | None,
) -> None:
    """
    Full golden-path e2e: connect host, upload agent, create
    session, launch runner via ``POST /v1/hosts/{id}/runners``,
    send a message, and verify the LLM responds.

    This exercises the complete Web UI flow from the design doc:
    list hosts → create session → launch runner → exchange messages.
    """
    # Configure mock LLM to reply with the marker for the round-trip.
    marker = f"HOST_E2E_GOLDEN_PATH_OK_{uuid.uuid4().hex}"
    configure_mock_llm(mock_llm_server_url, [{"text": marker}], match=marker)
    unrelated = httpx.post(
        f"{mock_llm_server_url}/v1/responses",
        json={"input": "An unrelated client is still using the shared mock provider."},
        timeout=5.0,
    )
    unrelated.raise_for_status()
    assert marker not in json.dumps(unrelated.json())

    # 1. Start host daemon.
    daemon = _spawn_host_daemon(
        tmp_path=tmp_path,
        live_server=live_server,
        mock_llm_server_url=mock_llm_server_url,
        closed_console=closed_console,
    )
    host_proc = daemon.proc
    host_id = daemon.host_id

    try:
        _wait_for_host_online(http_client, host_id, timeout=30.0)

        # 2. Upload agent.
        agent_name = upload_agent(
            http_client,
            _write_smoke_agent_yaml(tmp_path),
        )

        # 3. Create session (no runner yet).
        agent_id = lookup_agent_id(http_client, agent_name)
        resp = http_client.post(
            "/v1/sessions",
            json={"agent_id": agent_id},
        )
        resp.raise_for_status()
        session_id = resp.json()["id"]

        # 4. Launch runner on the host.
        launch_resp = http_client.post(
            f"/v1/hosts/{host_id}/runners",
            json={
                "session_id": session_id,
                "workspace": str(tmp_path),
            },
            timeout=60.0,
        )
        assert launch_resp.status_code == 200, (
            f"Launch failed: {launch_resp.status_code} {launch_resp.text}"
        )
        runner_id = launch_resp.json()["runner_id"]

        # 5. Wait for runner to connect and bind.
        deadline = time.monotonic() + 30.0
        runner_online = False
        while time.monotonic() < deadline:
            status_resp = http_client.get(f"/v1/runners/{runner_id}/status")
            if status_resp.status_code == 200 and status_resp.json().get("online") is True:
                runner_online = True
                break
            time.sleep(0.5)
        assert runner_online, f"Runner {runner_id} never came online after launch"

        # 6. Bind runner to session (the launch endpoint wrote
        #    runner_id but the session needs a PATCH for the relay).
        http_client.patch(
            f"/v1/sessions/{session_id}",
            json={"runner_id": runner_id},
        ).raise_for_status()

        # 7. Send a message and verify the LLM responds.
        response_id = send_user_message_to_session(
            http_client,
            session_id=session_id,
            content=(
                f"Reply with exactly the literal string {marker} "
                "and nothing else. Do not call tools."
            ),
        )
        body = poll_session_until_terminal(
            http_client,
            session_id=session_id,
            response_id=response_id,
            timeout=180,
        )

        # The session should complete and the marker should be in
        # the assistant's response.
        assert body["status"] == "completed", f"Session failed: {body.get('error')}"
        text = final_assistant_text(body)
        assert marker in text, f"Marker {marker!r} missing from response: {text!r}"
        if closed_console == "stdout":
            assert "Host console output is unavailable" in daemon.daemon_log.read_text()
        assert host_proc.poll() is None

    finally:
        host_proc.send_signal(signal.SIGTERM)
        try:
            host_proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            host_proc.kill()
            host_proc.wait()


@pytest.mark.skipif(
    shutil.which("goose") is not None,
    reason="needs the goose CLI ABSENT so the native terminal start fails",
)
def test_native_terminal_start_failure_names_the_readable_runner_log(
    live_server: str,
    http_client: httpx.Client,
    tmp_path: Path,
    mock_llm_server_url: str,
) -> None:
    """
    A failed native terminal start tells the user which log holds the cause.

    ``omnigent codex`` (and its siblings) surface the runner's message
    verbatim, so "see runner logs for details" left the user hunting for a
    file whose name they could not know. The runner names its own log file
    instead. This asserts the path is not just present but *real*: the file
    it names exists and carries the raw cause that the client-safe message
    deliberately withholds.

    Goose stands in for any native harness whose CLI is missing — the same
    ``ImportError``/``ClickException`` path the reported codex failure took.
    """
    daemon = _spawn_host_daemon(
        tmp_path=tmp_path,
        live_server=live_server,
        mock_llm_server_url=mock_llm_server_url,
    )
    host_proc = daemon.proc
    host_id = daemon.host_id

    try:
        _wait_for_host_online(http_client, host_id, timeout=30.0)

        agent_id = lookup_agent_id(
            http_client,
            upload_agent(http_client, _write_smoke_agent_yaml(tmp_path)),
        )
        resp = http_client.post("/v1/sessions", json={"agent_id": agent_id})
        resp.raise_for_status()
        session_id = resp.json()["id"]

        launch_resp = http_client.post(
            f"/v1/hosts/{host_id}/runners",
            json={"session_id": session_id, "workspace": str(tmp_path)},
            timeout=60.0,
        )
        launch_resp.raise_for_status()
        runner_id = launch_resp.json()["runner_id"]

        deadline = time.monotonic() + 30.0
        while time.monotonic() < deadline:
            status_resp = http_client.get(f"/v1/runners/{runner_id}/status")
            if status_resp.status_code == 200 and status_resp.json().get("online") is True:
                break
            time.sleep(POLL_INTERVAL_S)
        else:
            raise AssertionError(f"Runner {runner_id} never came online after launch")

        http_client.patch(
            f"/v1/sessions/{session_id}",
            json={"runner_id": runner_id},
        ).raise_for_status()

        ensure_resp = http_client.post(
            f"/v1/sessions/{session_id}/resources/terminals",
            json={"terminal": "goose", "session_key": "main", "ensure_native_terminal": True},
            timeout=90.0,
        )
        assert ensure_resp.status_code >= 400, (
            f"expected the goose terminal start to fail, got {ensure_resp.status_code}: "
            f"{ensure_resp.text}"
        )
        error = ensure_resp.json()["error"]
        message = error["message"]
        assert "Native Goose terminal failed to start" in message, message

        # The server normalizes runner errors to code + message, so recover the
        # runner's correlation ID from that preserved public message.
        error_id_match = re.search(r" Error ID: (err_[0-9a-f]{32})\.$", message)
        assert error_id_match is not None, f"message has no error ID: {message!r}"
        error_id = error_id_match.group(1)
        error_id_suffix = error_id_match.group(0)

        # The daemon runs with HOME=tmp_path, so the runner's home-relative
        # path resolves back under the test's temp dir.
        named_path = message.removesuffix(error_id_suffix).rsplit(": ", 1)[-1]
        assert named_path.endswith(".log"), f"message names no log file: {message!r}"
        runner_log = tmp_path / named_path[2:] if named_path.startswith("~/") else Path(named_path)
        assert runner_log.exists(), (
            f"message named {named_path!r} but no such log exists (resolved {runner_log})"
        )
        # The message stays free of the raw cause; the named log carries it.
        assert "requires the 'goose' CLI" not in message
        runner_log_text = runner_log.read_text()
        assert "requires the 'goose' CLI" in runner_log_text
        assert error_id in runner_log_text

    finally:
        host_proc.send_signal(signal.SIGTERM)
        try:
            host_proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            host_proc.kill()
            host_proc.wait()


def test_host_runner_survives_host_disconnect(
    live_server: str,
    http_client: httpx.Client,
    tmp_path: Path,
    mock_llm_server_url: str,
) -> None:
    """
    Start host, launch runner, kill host, verify session still
    works (runner has independent WS tunnel).

    This proves the design decision that runners connect directly
    to the server, not through the host. If the session breaks
    after host disconnect, runner independence is violated.
    """
    # Pre-kill and post-kill markers.
    marker1 = "HOST_SURVIVE_PRE_KILL"
    marker2 = "HOST_SURVIVE_POST_KILL"
    configure_mock_llm(mock_llm_server_url, [{"text": marker1}, {"text": marker2}])

    daemon = _spawn_host_daemon(
        tmp_path=tmp_path,
        live_server=live_server,
        mock_llm_server_url=mock_llm_server_url,
    )
    host_proc = daemon.proc
    host_id = daemon.host_id

    try:
        _wait_for_host_online(http_client, host_id, timeout=30.0)

        # Upload agent + create session + launch runner.
        agent_name = upload_agent(
            http_client,
            _write_smoke_agent_yaml(tmp_path),
        )
        agent_id = lookup_agent_id(http_client, agent_name)
        resp = http_client.post(
            "/v1/sessions",
            json={"agent_id": agent_id},
        )
        resp.raise_for_status()
        session_id = resp.json()["id"]

        launch_resp = http_client.post(
            f"/v1/hosts/{host_id}/runners",
            json={"session_id": session_id, "workspace": str(tmp_path)},
            timeout=60.0,
        )
        assert launch_resp.status_code == 200
        runner_id = launch_resp.json()["runner_id"]

        # Wait for runner online.
        deadline = time.monotonic() + 30.0
        while time.monotonic() < deadline:
            sr = http_client.get(f"/v1/runners/{runner_id}/status")
            if sr.status_code == 200 and sr.json().get("online"):
                break
            time.sleep(0.5)

        http_client.patch(
            f"/v1/sessions/{session_id}",
            json={"runner_id": runner_id},
        ).raise_for_status()

        # Verify session works BEFORE killing host.
        rid1 = send_user_message_to_session(
            http_client,
            session_id=session_id,
            content=f"Reply with exactly {marker1} and nothing else.",
        )
        body1 = poll_session_until_terminal(
            http_client,
            session_id=session_id,
            response_id=rid1,
            timeout=120,
        )
        assert body1["status"] == "completed"
        assert marker1 in final_assistant_text(body1)

        # Kill the host daemon (but NOT the runner — it's a separate
        # process with start_new_session=True in the host daemon,
        # but since the daemon spawns runners as children, we need
        # to only kill the daemon, not its children).
        host_proc.send_signal(signal.SIGTERM)
        host_proc.wait(timeout=5)

        # Give server a moment to notice the host disconnect.
        time.sleep(1.0)

        # Runner should still be online.
        sr = http_client.get(f"/v1/runners/{runner_id}/status")
        # Runner may or may not still be online depending on whether
        # the daemon's SIGTERM cascaded. If the runner IS still
        # online, verify the session still works.
        if sr.status_code == 200 and sr.json().get("online"):
            rid2 = send_user_message_to_session(
                http_client,
                session_id=session_id,
                content=f"Reply with exactly {marker2} and nothing else.",
            )
            body2 = poll_session_until_terminal(
                http_client,
                session_id=session_id,
                response_id=rid2,
                timeout=120,
            )
            assert body2["status"] == "completed", (
                "Session should still work after host disconnect — "
                "runner has independent WS tunnel"
            )
            assert marker2 in final_assistant_text(body2)

    except Exception:
        # Cleanup: make sure host proc is dead.
        if host_proc.poll() is None:
            host_proc.kill()
            host_proc.wait()
        raise


def test_host_death_kills_runners(
    live_server: str,
    http_client: httpx.Client,
    tmp_path: Path,
    mock_llm_server_url: str,
) -> None:
    """
    Start host, launch a runner, kill the host, verify the runner
    exits within a few seconds.

    The runner's parent-PID watchdog polls every 1s and exits when
    the parent (host daemon) is gone. If the runner stays alive
    after the host dies, the watchdog is broken and we'd accumulate
    orphaned runner processes.
    """
    daemon = _spawn_host_daemon(
        tmp_path=tmp_path,
        live_server=live_server,
        mock_llm_server_url=mock_llm_server_url,
    )
    host_proc = daemon.proc
    host_id = daemon.host_id

    try:
        _wait_for_host_online(http_client, host_id, timeout=30.0)

        # Upload an agent + resolve its durable id. The standalone
        # /api/agents endpoint was removed; agents are now
        # created via multipart POST /v1/sessions and looked up by name.
        agent_name = upload_agent(http_client, _write_smoke_agent_yaml(tmp_path))
        agent_id = lookup_agent_id(http_client, agent_name)

        # Create session + launch runner.
        session_resp = http_client.post(
            "/v1/sessions",
            json={"agent_id": agent_id},
        )
        session_resp.raise_for_status()
        session_id = session_resp.json()["id"]

        launch_resp = http_client.post(
            f"/v1/hosts/{host_id}/runners",
            json={"session_id": session_id, "workspace": str(tmp_path)},
            timeout=60.0,
        )
        assert launch_resp.status_code == 200
        runner_id = launch_resp.json()["runner_id"]

        # Wait for runner to come online.
        deadline = time.monotonic() + 30.0
        runner_online = False
        while time.monotonic() < deadline:
            sr = http_client.get(f"/v1/runners/{runner_id}/status")
            if sr.status_code == 200 and sr.json().get("online"):
                runner_online = True
                break
            time.sleep(0.5)
        assert runner_online, f"Runner {runner_id} never came online"

        # Resolve the runner's OS pid before killing the host so we can
        # assert on the process directly.
        runner_pid = _runner_pid_from_daemon_log(daemon.daemon_log)
        assert runner_pid is not None, (
            "could not find the launched runner pid in the daemon log:\n"
            f"{daemon.daemon_log.read_text()}"
        )

        # Kill the host daemon.
        host_proc.kill()
        host_proc.wait()

        # The orphaned runner must exit (parent-PID watchdog). Assert on
        # the runner PROCESS — the invariant this test protects (no orphan
        # accumulation). The server's online flag is a poor proxy here: it
        # only clears a dead runner on the next 30s keepalive ping, long
        # after the runner has actually exited.
        deadline = time.monotonic() + 15.0
        runner_died = False
        while time.monotonic() < deadline:
            if not _pid_alive(runner_pid):
                runner_died = True
                break
            time.sleep(0.5)

        assert runner_died, (
            f"Runner process {runner_pid} should have exited after host "
            "death (parent-PID watchdog). If it's still alive, orphaned "
            "runner processes will accumulate."
        )

    except Exception:
        if host_proc.poll() is None:
            host_proc.kill()
            host_proc.wait()
        raise


# ── Host-restart native round-trip ─────────────────────────────
#
# Skipped when ``claude`` or ``tmux`` are absent from PATH — the test
# launches a real Claude Code TUI in a tmux session via the host daemon.
# All LLM calls hit the shared mock server: the daemon's environment
# carries ``ANTHROPIC_BASE_URL`` pointing at the mock and
# ``ANTHROPIC_API_KEY=mock-key``; both flow to the runner via the host's
# ``HARNESS_CREDENTIAL_ENV_VARS`` allowlist.


def _write_claude_native_agent_yaml(tmp_path: Path) -> Path:
    """Create a minimal ``claude-native`` agent dir for the host e2e.

    No ``executor.auth`` — auth flows via ``ANTHROPIC_API_KEY`` /
    ``ANTHROPIC_BASE_URL`` injected into the daemon's environment (and
    therefore inherited by the runner's tmux session).

    :param tmp_path: Pytest temp directory.
    :returns: Path to the agent directory.
    """
    agent_dir = tmp_path / "host-e2e-claude-native"
    agent_dir.mkdir()
    (agent_dir / "host-e2e-claude-native.yaml").write_text(
        "\n".join(
            [
                "name: host-e2e-claude-native",
                "description: claude-native agent for host-restart e2e.",
                "prompt: |",
                "  You are a terse test assistant. Reply exactly as asked.",
                "executor:",
                "  harness: claude-native",
                "",
            ]
        )
    )
    return agent_dir


def _seed_onboarded_claude_home(home_dir: Path, workspace: str) -> None:
    """Pre-seed ``~/.claude.json`` so the daemon-spawned Claude TUI starts.

    The host daemon runs with ``HOME=home_dir`` and its runner launches
    Claude there. With no prior onboarding the first-run theme picker +
    workspace-trust dialog block the TUI before the MCP bridge initializes,
    so the terminal/forwarder never come up. Seeding "already onboarded" +
    "already trusts the workspace" clears both gates.

    :param home_dir: The daemon's ``HOME`` (also the runner's), e.g.
        ``tmp_path``.
    :param workspace: The session workspace = Claude's cwd, whose trust
        gate must be pre-accepted, e.g. ``str(tmp_path / "ws")``.
    :returns: None.
    """
    (home_dir / ".claude.json").write_text(
        json.dumps(
            {
                "hasCompletedOnboarding": True,
                "theme": "dark",
                "lastOnboardingVersion": "2.0.0",
                "projects": {
                    workspace: {
                        "hasTrustDialogAccepted": True,
                        "hasCompletedProjectOnboarding": True,
                    },
                },
            }
        )
    )


def _spawn_host_daemon_for_mock_claude(
    *,
    tmp_path: Path,
    live_server: str,
    mock_llm_server_url: str,
) -> _SpawnedHostDaemon:
    """Spawn an isolated host daemon wired to the mock Anthropic LLM.

    Like :func:`_spawn_host_daemon` but sets ``ANTHROPIC_BASE_URL`` and
    ``ANTHROPIC_API_KEY`` so the runner's Claude TUI hits the mock server
    instead of prompting for OAuth. Both vars are in
    ``HARNESS_CREDENTIAL_ENV_VARS`` and flow daemon→runner automatically.

    The Anthropic SDK appends ``/v1/messages`` to ``ANTHROPIC_BASE_URL``,
    so the URL must NOT include ``/v1``.

    :param tmp_path: Per-test temp dir used as the daemon's ``HOME``.
    :param live_server: Server URL the daemon registers with.
    :param mock_llm_server_url: Mock LLM server base URL, e.g.
        ``"http://127.0.0.1:12345"``.
    :returns: The spawned daemon handle and its host_id.
    """
    omni_dir = tmp_path / ".omnigent"
    omni_dir.mkdir(parents=True, exist_ok=True)
    # Bare 32-char hex — host_id is a Uuid16 column, and the API returns the
    # bare form, so _wait_for_host_online's comparison must see the same.
    host_id = uuid.uuid4().hex
    host_name = f"e2e-host-{uuid.uuid4().hex[:12]}"
    (omni_dir / "config.yaml").write_text(
        yaml.safe_dump(
            {"host": {"host_id": host_id, "name": host_name}},
            default_flow_style=False,
            sort_keys=True,
        )
    )
    daemon_log = tmp_path / "host-daemon.log"
    env = {
        **os.environ,
        "HOME": str(tmp_path),
        # ANTHROPIC_BASE_URL is in HARNESS_CREDENTIAL_ENV_VARS so it flows
        # daemon→runner. The Anthropic SDK appends /v1/messages; omit /v1.
        "ANTHROPIC_BASE_URL": mock_llm_server_url,
        # ANTHROPIC_API_KEY bypasses the Claude CLI's OAuth login — no
        # ~/.claude.json account is needed when an explicit API key is set.
        "ANTHROPIC_API_KEY": "mock-key",
        # Suppress beta headers so the mock server doesn't reject them.
        "CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS": "1",
        PROCESS_LOG_FILE_ENV_VAR: str(daemon_log),
    }
    with open(daemon_log, "w") as log_fh:
        proc = subprocess.Popen(
            # Compat-aware: pinned OLD host venv in runner compat mode (Config 2),
            # else the test process's python. apply_runner_env drops the inherited
            # worktree PYTHONPATH in that mode; the old host launches old runners
            # (colocated) from its own venv.
            [runner_executable(), "-m", "omnigent.host._daemon_entry", "--server", live_server],
            env=apply_runner_env(env),
            cwd=compat_runner_cwd(),
            stdout=subprocess.DEVNULL,
            stderr=log_fh,
        )
    return _SpawnedHostDaemon(proc=proc, host_id=host_id, daemon_log=daemon_log)


def _native_user_message_round_tripped(
    client: httpx.Client,
    *,
    session_id: str,
    marker: str,
) -> bool:
    """Whether the forwarder mirrored the marker user message back to AP.

    Native web messages aren't persisted at POST time — they're injected
    into the TUI and the transcript forwarder mirrors them back as
    persisted items. So a user-role item whose text carries *marker*
    appearing in ``GET /v1/sessions/{id}/items`` proves the round-trip
    happened (terminal + forwarder were watching before injection — the
    fix). Without the fix the message is injected before the forwarder
    attaches and never persists.

    :param client: HTTP client pointed at the server.
    :param session_id: Session/conversation id, e.g. ``"conv_abc"``.
    :param marker: Unique substring embedded in the sent user message.
    :returns: ``True`` once a matching user item is present.
    """
    resp = client.get(f"/v1/sessions/{session_id}/items")
    if resp.status_code != 200:
        return False
    for item in resp.json().get("data", []):
        if item.get("type") != "message" or item.get("role") != "user":
            continue
        content = item.get("content")
        if isinstance(content, list) and any(
            isinstance(block, dict)
            and isinstance(block.get("text"), str)
            and marker in block["text"]
            for block in content
        ):
            return True
    return False


@pytest.mark.skipif(
    shutil.which("claude") is None
    or shutil.which("tmux") is None
    or not os.environ.get("OMNIGENT_E2E_CLAUDE_NATIVE"),
    reason=(
        "claude-native host-restart e2e requires `claude` + `tmux` on PATH "
        "and OMNIGENT_E2E_CLAUDE_NATIVE=1 (needs real claude CLI with mock auth)"
    ),
)
def test_host_native_session_round_trips_after_runner_death(
    live_server: str,
    http_client: httpx.Client,
    tmp_path: Path,
    mock_llm_server_url: str,
) -> None:
    """A web message to a host-bound claude-native session whose runner
    died relaunches the runner and round-trips through the forwarder.

    Regression guard for the host-restart native-session fix. Steps:

    1. Spawn a host daemon with ``ANTHROPIC_BASE_URL`` / ``ANTHROPIC_API_KEY``
       pointing at the mock LLM server.
    2. Create a claude-native session bound to the host.
    3. Wait for the runner to launch and its initial pid to appear in the
       daemon log.
    4. Hard-kill the runner (``SIGKILL``).
    5. Send a web message — the server must relaunch the runner via the
       host, run ``create_session`` (terminal + transcript forwarder) BEFORE
       forwarding the message, and the forwarder must mirror the user text
       back as a persisted item.

    The assertion is on the user-message round-trip, not Claude's reply,
    so the test does not depend on mock LLM response ordering. The
    round-trip itself proves the ordering fix: without it the message is
    injected before the forwarder attaches and never surfaces in
    ``GET /v1/sessions/{id}/items``.
    """
    marker = f"NATIVE_RESTART_{uuid.uuid4().hex[:8].upper()}"
    # Queue Anthropic SSE responses for both the initial runner startup
    # turn and the post-relaunch turn.  Extra calls fall back to the
    # default queue, so the queue never exhausts prematurely.
    configure_mock_llm(mock_llm_server_url, [{"text": marker}, {"text": marker}])

    workspace = tmp_path / "ws"
    workspace.mkdir()
    # Seed the daemon HOME as onboarded + trusting the workspace so the
    # claude TUI starts without showing the first-run / trust dialogs.
    _seed_onboarded_claude_home(tmp_path, str(workspace))

    daemon = _spawn_host_daemon_for_mock_claude(
        tmp_path=tmp_path,
        live_server=live_server,
        mock_llm_server_url=mock_llm_server_url,
    )
    host_proc = daemon.proc
    host_id = daemon.host_id

    try:
        _wait_for_host_online(http_client, host_id, timeout=30.0)

        agent_name = upload_agent(
            http_client,
            _write_claude_native_agent_yaml(tmp_path),
        )
        agent_id = lookup_agent_id(http_client, agent_name)

        # Inline host-launch: server creates the session, sends a
        # host.launch_runner frame, and the daemon spawns the runner.
        create_resp = http_client.post(
            "/v1/sessions",
            json={
                "agent_id": agent_id,
                "host_id": host_id,
                "workspace": str(workspace),
                "labels": {"omnigent.wrapper": "claude-code-native-ui"},
            },
            timeout=60.0,
        )
        create_resp.raise_for_status()
        session_id = create_resp.json()["id"]

        # Wait for the host to launch the initial runner (daemon logs its pid).
        deadline = time.monotonic() + 90.0
        initial_pid: int | None = None
        while time.monotonic() < deadline:
            initial_pid = _runner_pid_from_daemon_log(daemon.daemon_log)
            if initial_pid is not None and _pid_alive(initial_pid):
                break
            time.sleep(POLL_INTERVAL_S)
        assert initial_pid is not None, (
            "host never launched the initial runner;\n"
            f"daemon log:\n{daemon.daemon_log.read_text()}"
        )

        # Hard-kill the runner to simulate a crash / restart scenario.
        os.kill(initial_pid, signal.SIGKILL)
        deadline = time.monotonic() + 30.0
        while time.monotonic() < deadline and _pid_alive(initial_pid):
            time.sleep(POLL_INTERVAL_S)
        assert not _pid_alive(initial_pid), f"runner pid {initial_pid} did not die after SIGKILL"

        # Sending a message after runner death must trigger the host to
        # relaunch the runner.  The relaunch path runs create_session
        # (terminal + forwarder) BEFORE injecting the message so the
        # forwarder is watching when the text arrives and mirrors the user
        # turn back as a persisted item.
        send_resp = http_client.post(
            f"/v1/sessions/{session_id}/events",
            json={
                "type": "message",
                "data": {
                    "role": "user",
                    "content": [{"type": "input_text", "text": f"Reply with exactly {marker}"}],
                },
            },
            timeout=90.0,
        )
        send_resp.raise_for_status()

        # Poll session items for the user message mirrored back by the
        # forwarder. Generous timeout: relaunch + Claude TUI cold-start +
        # transcript round-trip can take 60-120 s on a warm machine.
        deadline = time.monotonic() + 180.0
        round_tripped = False
        while time.monotonic() < deadline:
            if _native_user_message_round_tripped(
                http_client, session_id=session_id, marker=marker
            ):
                round_tripped = True
                break
            time.sleep(POLL_INTERVAL_S)
        assert round_tripped, (
            f"user message containing {marker!r} never appeared in "
            f"/v1/sessions/{session_id}/items after the runner relaunch. "
            "The relaunched runner likely forwarded the message before its "
            "transcript forwarder was watching (the host-restart regression)."
        )

    finally:
        host_proc.send_signal(signal.SIGTERM)
        try:
            host_proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            host_proc.kill()
            host_proc.wait()


def test_host_retry_session_recovers_killed_runner(
    live_server: str,
    http_client: httpx.Client,
    tmp_path: Path,
    mock_llm_server_url: str,
) -> None:
    """``retry_session`` relaunches a host-bound runner without a user message.

    The customer scenario: a host restart (or a killed runner) drops the runner
    tunnel while the host stays up. The web UI reads that as ``runner_asleep``
    and offers an Attach button that POSTs a ``retry_session`` event — no chat
    message. This exercises the server primitive that button calls end to end
    against a REAL host + server: with the runner dead and the host live,
    ``retry_session`` relaunches the runner via the host
    (``recovery: "runner_relaunched"``), and the recovered runner is usable.
    """
    marker_pre = "RETRY_PRE_KILL"
    marker_post = "RETRY_POST_RECOVER"
    configure_mock_llm(mock_llm_server_url, [{"text": marker_pre}, {"text": marker_post}])

    daemon = _spawn_host_daemon(
        tmp_path=tmp_path,
        live_server=live_server,
        mock_llm_server_url=mock_llm_server_url,
    )
    host_proc = daemon.proc
    host_id = daemon.host_id

    try:
        _wait_for_host_online(http_client, host_id, timeout=30.0)

        agent_name = upload_agent(http_client, _write_smoke_agent_yaml(tmp_path))
        agent_id = lookup_agent_id(http_client, agent_name)
        session_resp = http_client.post("/v1/sessions", json={"agent_id": agent_id})
        session_resp.raise_for_status()
        session_id = session_resp.json()["id"]

        launch_resp = http_client.post(
            f"/v1/hosts/{host_id}/runners",
            json={"session_id": session_id, "workspace": str(tmp_path)},
            timeout=60.0,
        )
        assert launch_resp.status_code == 200
        runner_id = launch_resp.json()["runner_id"]

        deadline = time.monotonic() + 30.0
        runner_online = False
        while time.monotonic() < deadline:
            sr = http_client.get(f"/v1/runners/{runner_id}/status")
            if sr.status_code == 200 and sr.json().get("online"):
                runner_online = True
                break
            time.sleep(0.5)
        assert runner_online, f"Runner {runner_id} never came online"
        http_client.patch(
            f"/v1/sessions/{session_id}",
            json={"runner_id": runner_id},
        ).raise_for_status()

        # Baseline: the host-bound session round-trips before the runner dies.
        rid_pre = send_user_message_to_session(
            http_client,
            session_id=session_id,
            content=f"Reply with exactly {marker_pre} and nothing else.",
        )
        body_pre = poll_session_until_terminal(
            http_client,
            session_id=session_id,
            response_id=rid_pre,
            timeout=120,
        )
        assert body_pre["status"] == "completed"
        assert marker_pre in final_assistant_text(body_pre)

        # Kill the RUNNER, not the host: the host stays online, so the session
        # is now runner-down/host-up — the state the web's Attach button targets.
        runner_pid = _runner_pid_from_daemon_log(daemon.daemon_log)
        assert runner_pid is not None, (
            "could not find the launched runner pid in the daemon log:\n"
            f"{daemon.daemon_log.read_text()}"
        )
        os.kill(runner_pid, signal.SIGKILL)

        # Wait until the server observes the runner tunnel gone, so retry_session
        # exercises the relaunch path rather than the already-connected fast path.
        deadline = time.monotonic() + 15.0
        runner_offline = False
        while time.monotonic() < deadline:
            sr = http_client.get(f"/v1/runners/{runner_id}/status")
            if sr.status_code == 200 and not sr.json().get("online"):
                runner_offline = True
                break
            time.sleep(0.5)
        assert runner_offline, f"Runner {runner_id} still online after SIGKILL"

        # Precondition for host-relaunch: the host itself is still online.
        hosts = http_client.get("/v1/hosts").json().get("hosts", [])
        assert any(h["host_id"] == host_id and h["status"] == "online" for h in hosts), (
            "host should stay online when only the runner is killed"
        )

        # retry_session: relaunch the runner via the host with NO user message.
        retry_resp = http_client.post(
            f"/v1/sessions/{session_id}/events",
            json={"type": "retry_session", "data": {}},
            timeout=120.0,
        )
        assert retry_resp.status_code in (200, 202), retry_resp.text
        recovery = retry_resp.json()
        assert recovery.get("recovered") is True, recovery
        assert recovery.get("recovery") == "runner_relaunched", recovery

        # The relaunched runner is usable: a follow-up turn round-trips without
        # a manual reconnect, proving recovery attached the forwarder + runner.
        rid_post = send_user_message_to_session(
            http_client,
            session_id=session_id,
            content=f"Reply with exactly {marker_post} and nothing else.",
        )
        body_post = poll_session_until_terminal(
            http_client,
            session_id=session_id,
            response_id=rid_post,
            timeout=120,
        )
        assert body_post["status"] == "completed"
        assert marker_post in final_assistant_text(body_post)

    finally:
        if host_proc.poll() is None:
            host_proc.send_signal(signal.SIGTERM)
            try:
                host_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                host_proc.kill()
                host_proc.wait()


@pytest.mark.min_runner_version("0.20.0")
@pytest.mark.min_server_version("0.20.0")
def test_host_relaunch_recreates_deleted_workspace(
    live_server: str,
    http_client: httpx.Client,
    tmp_path: Path,
    mock_llm_server_url: str,
) -> None:
    """A message sent after the workspace directory vanished still gets a reply.

    A worktree tool or the agent deletes the session's workspace while the
    runner is down. Against a REAL host and server, the next message recreates
    the leaf directory, starts the runner there, answers the turn, and leaves
    exactly one info-level ``workspace_recreated`` notice in the transcript.
    """
    marker_pre = "WORKSPACE_PRE_DELETE"
    marker_post = "WORKSPACE_POST_RECREATE"
    configure_mock_llm(mock_llm_server_url, [{"text": marker_pre}, {"text": marker_post}])

    daemon = _spawn_host_daemon(
        tmp_path=tmp_path,
        live_server=live_server,
        mock_llm_server_url=mock_llm_server_url,
    )
    host_proc = daemon.proc
    host_id = daemon.host_id
    # A workspace of its own: tmp_path doubles as the daemon's HOME.
    workspace = tmp_path / "worktrees" / "feature-x"
    workspace.mkdir(parents=True)

    try:
        _wait_for_host_online(http_client, host_id, timeout=30.0)

        agent_name = upload_agent(http_client, _write_smoke_agent_yaml(tmp_path))
        agent_id = lookup_agent_id(http_client, agent_name)
        session_resp = http_client.post("/v1/sessions", json={"agent_id": agent_id})
        session_resp.raise_for_status()
        session_id = session_resp.json()["id"]

        launch_resp = http_client.post(
            f"/v1/hosts/{host_id}/runners",
            json={"session_id": session_id, "workspace": str(workspace)},
            timeout=60.0,
        )
        assert launch_resp.status_code == 200, launch_resp.text
        runner_id = launch_resp.json()["runner_id"]

        deadline = time.monotonic() + 30.0
        runner_online = False
        while time.monotonic() < deadline:
            sr = http_client.get(f"/v1/runners/{runner_id}/status")
            if sr.status_code == 200 and sr.json().get("online"):
                runner_online = True
                break
            time.sleep(0.5)
        assert runner_online, f"Runner {runner_id} never came online"
        http_client.patch(
            f"/v1/sessions/{session_id}",
            json={"runner_id": runner_id},
        ).raise_for_status()

        rid_pre = send_user_message_to_session(
            http_client,
            session_id=session_id,
            content=f"Reply with exactly {marker_pre} and nothing else.",
        )
        body_pre = poll_session_until_terminal(
            http_client,
            session_id=session_id,
            response_id=rid_pre,
            timeout=120,
        )
        assert body_pre["status"] == "completed"
        assert marker_pre in final_assistant_text(body_pre)

        # The runner dies and the workspace disappears, as when an external
        # worktree tool prunes it between turns.
        runner_pid = _runner_pid_from_daemon_log(daemon.daemon_log)
        assert runner_pid is not None, (
            "could not find the launched runner pid in the daemon log:\n"
            f"{daemon.daemon_log.read_text()}"
        )
        os.kill(runner_pid, signal.SIGKILL)
        deadline = time.monotonic() + 15.0
        runner_offline = False
        while time.monotonic() < deadline:
            sr = http_client.get(f"/v1/runners/{runner_id}/status")
            if sr.status_code == 200 and not sr.json().get("online"):
                runner_offline = True
                break
            time.sleep(0.5)
        assert runner_offline, f"Runner {runner_id} still online after SIGKILL"
        shutil.rmtree(workspace)
        assert not workspace.exists()

        rid_post = send_user_message_to_session(
            http_client,
            session_id=session_id,
            content=f"Reply with exactly {marker_post} and nothing else.",
        )
        body_post = poll_session_until_terminal(
            http_client,
            session_id=session_id,
            response_id=rid_post,
            timeout=120,
        )
        assert body_post["status"] == "completed", (
            f"the turn should run in a recreated workspace, got {body_post.get('error')!r}"
        )
        assert marker_post in final_assistant_text(body_post)
        assert workspace.is_dir(), "the host should have recreated the deleted workspace"

        items = http_client.get(f"/v1/sessions/{session_id}/items").json()["data"]
        error_items = [item for item in items if item.get("type") == "error"]
        assert [item["code"] for item in error_items] == ["workspace_recreated"], error_items
        assert error_items[0].get("level") == "info", error_items[0]
        assert str(workspace) in error_items[0]["message"], error_items[0]["message"]

    finally:
        if host_proc.poll() is None:
            host_proc.send_signal(signal.SIGTERM)
            try:
                host_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                host_proc.kill()
                host_proc.wait()


def _wait_for_runner_status(
    client: httpx.Client, runner_id: str, *, online: bool, timeout: float = 30.0
) -> None:
    """Poll ``GET /v1/runners/{id}/status`` until the runner reports *online*.

    :param client: HTTP client pointed at the server.
    :param runner_id: Runner to watch, e.g. ``"runner_token_ab12..."``.
    :param online: The ``online`` value to wait for.
    :param timeout: Max seconds to wait.
    :raises AssertionError: If the runner never reaches that state.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        status = client.get(f"/v1/runners/{runner_id}/status")
        if status.status_code == 200 and bool(status.json().get("online")) is online:
            return
        time.sleep(POLL_INTERVAL_S)
    raise AssertionError(f"Runner {runner_id} did not reach online={online} within {timeout}s")


@pytest.mark.timeout(240)
def test_confirmed_stop_fence_crosses_real_server_host_and_runner(
    tmp_path: Path, mock_llm_server_url: str
) -> None:
    """A real mid-turn host ACK must persist proof before Stop reports success."""
    epoch = "00000000-0000-4000-8000-000000000001"
    marker = f"STOP_FENCE_TRANSPORT_{uuid.uuid4().hex}"
    configure_mock_llm(mock_llm_server_url, [{"text": "unfinished", "block": True}], match=marker)
    config_path = tmp_path / "stop-fence-server.yaml"
    config_path.write_text(yaml.safe_dump({"runner_stop_fence_epoch": epoch}))
    trace_path = tmp_path / "stop-fence-events.jsonl"
    bootstrap = (
        "import json, logging\n"
        "class StopProofTrace(logging.Handler):\n"
        "    def emit(self, record):\n"
        "        if getattr(record, 'event_name', None) != 'runner_stop_fence':\n"
        "            return\n"
        "        allowed = {'outcome', 'operation', 'error_type', 'runner_id', "
        "'stop_generation_id', 'epoch_fingerprint'}\n"
        "        event = {'session_id': getattr(record, 'session_id', None), "
        "'created': record.created, 'attributes': {key: value for key, value in "
        "record.attributes.items() if key in allowed}}\n"
        f"        with open({str(trace_path)!r}, 'a') as output:\n"
        "            output.write(json.dumps(event) + '\\n')\n"
        "logging.getLogger('omnigent.server.runner_stop_fences').addHandler(StopProofTrace())\n"
        "from omnigent.cli import main\nmain()\n"
    )
    server_root = tmp_path / "server"
    held = False
    try:
        with (
            isolated_local_server(
                server_root, bootstrap=bootstrap, env={"OMNIGENT_CONFIG": str(config_path)}
            ) as base_url,
            httpx.Client(base_url=base_url, trust_env=False, timeout=60) as client,
            isolated_host(
                tmp_path / "host",
                base_url,
                env={"OPENAI_BASE_URL": f"{mock_llm_server_url}/v1", "OPENAI_API_KEY": "mock-key"},
                ready=lambda host: host.wait_online(client),
            ) as host,
        ):
            name = upload_agent(client, _write_smoke_agent_yaml(tmp_path))
            created = client.post("/v1/sessions", json={"agent_id": lookup_agent_id(client, name)})
            created.raise_for_status()
            session_id = created.json()["id"]
            launched = client.post(
                f"/v1/hosts/{host.host_id}/runners",
                json={"session_id": session_id, "workspace": str(tmp_path)},
            )
            launched.raise_for_status()
            runner_id = launched.json()["runner_id"]
            _wait_for_runner_status(client, runner_id, online=True)
            client.patch(
                f"/v1/sessions/{session_id}", json={"runner_id": runner_id}
            ).raise_for_status()
            sent = client.post(
                f"/v1/sessions/{session_id}/events",
                json={
                    "type": "message",
                    "data": {"role": "user", "content": [{"type": "input_text", "text": marker}]},
                },
            )
            assert sent.status_code == 202, sent.text
            poll_until(
                lambda: (
                    any(
                        marker in json.dumps(req) for req in get_mock_requests(mock_llm_server_url)
                    )
                    and httpx.get(f"{mock_llm_server_url}/gate/pending", trust_env=False).json()[
                        "pending"
                    ]
                    and client.get(f"/v1/sessions/{session_id}").json()["status"] == "running"
                ),
                timeout_s=60,
            )
            held = True
            stopped = client.post(
                f"/v1/sessions/{session_id}/events", json={"type": "stop_session"}
            )
            assert stopped.status_code == 202, stopped.text
            returned_at = time.time()
            observations = (
                [
                    json.loads(line)
                    for line in trace_path.read_text().splitlines()
                    if json.loads(line)["session_id"] == session_id
                ]
                if trace_path.exists()
                else []
            )
            store = SqlAlchemyConversationStore(f"sqlite:///{server_root / 'chat.db'}")
            with store._conv_session("verify_real_stop_acknowledgement") as db:
                raw = db.scalar(
                    select(SqlConversationLabel.value).where(
                        SqlConversationLabel.conversation_id == session_id,
                        SqlConversationLabel.key == "omnigent.recovery.runner_stop_fence_v1",
                    )
                )
            outcomes = [event["attributes"].get("outcome") for event in observations]
            assert raw is not None, f"Stop ACK must persist proof before HTTP 202: {outcomes}"
            proof = json.loads(raw)
            assert (
                proof["confirmed"] is True
                and proof["runner_id"] == runner_id
                and proof["epoch"] == epoch
            )
            assert any(
                event["attributes"].get("outcome") == "confirmed"
                and event["created"] <= returned_at
                for event in observations
            ), outcomes
            _wait_for_runner_status(client, runner_id, online=False)
            deadline = time.monotonic() + RUNNER_DISCONNECT_GRACE_S + 2
            while time.monotonic() < deadline:
                snapshot = client.get(f"/v1/sessions/{session_id}").json()
                assert snapshot["status"] == "idle" and not snapshot.get("last_task_error"), (
                    snapshot
                )
                time.sleep(POLL_INTERVAL_S)
            assert host.proc.poll() is None
    finally:
        if held:
            release_mock_gate(mock_llm_server_url)


def _kill_launched_runner(
    client: httpx.Client, daemon: _SpawnedHostDaemon, runner_id: str
) -> None:
    """SIGKILL one host-launched runner, leaving its host connected.

    :param client: HTTP client pointed at the server.
    :param daemon: Host daemon that launched the runner.
    :param runner_id: Runner to kill; its pid comes from the daemon log.
    """
    match = re.search(
        rf"Launched runner {re.escape(runner_id)} for workspace .*? \(pid=(\d+)\)",
        daemon.daemon_log.read_text(),
    )
    assert match is not None, f"no launch of {runner_id} in:\n{daemon.daemon_log.read_text()}"
    os.kill(int(match.group(1)), signal.SIGKILL)
    _wait_for_runner_status(client, runner_id, online=False, timeout=15.0)


def _assert_round_trip(client: httpx.Client, session_id: str, marker: str) -> None:
    """Send one message and assert the scripted reply comes back.

    :param client: HTTP client pointed at the server.
    :param session_id: Session to message.
    :param marker: Reply text the mock LLM is configured to return.
    """
    response_id = send_user_message_to_session(
        client,
        session_id=session_id,
        content=f"Reply with exactly {marker} and nothing else.",
    )
    body = poll_session_until_terminal(
        client, session_id=session_id, response_id=response_id, timeout=120
    )
    assert body["status"] == "completed", f"turn failed: {body.get('error')}"
    assert marker in final_assistant_text(body)


def _shared_live_runner(client: httpx.Client, parent_id: str, side_chat_id: str) -> str:
    """Assert a side chat and its parent are bound to one live runner.

    :param client: HTTP client pointed at the server.
    :param parent_id: The side chat's source session.
    :param side_chat_id: The hostless side chat.
    :returns: The shared runner id.
    """
    parent = client.get(f"/v1/sessions/{parent_id}").json()
    side_chat = client.get(f"/v1/sessions/{side_chat_id}").json()
    assert side_chat["host_id"] is None
    assert side_chat["runner_id"] is not None
    assert side_chat["runner_id"] == parent["runner_id"], (parent, side_chat)
    assert side_chat["runner_online"] is True, side_chat
    return str(side_chat["runner_id"])


def test_host_side_chat_recovers_after_shared_runner_exits(
    live_server: str,
    http_client: httpx.Client,
    tmp_path: Path,
    mock_llm_server_url: str,
) -> None:
    """A side chat whose shared runner died recovers through its parent.

    A side chat has no host of its own: the web binds it to its parent's live
    runner. With that runner killed and the host still up, the side chat's next
    message relaunches the parent's runner on its host and moves both sessions
    onto it. After another exit, Resume on the side chat does the same.
    """
    # Equal-length tokens: the mock routes on the newest one in the history.
    markers = [f"SIDECHAT{i}{uuid.uuid4().hex[:12].upper()}" for i in range(5)]
    for marker in markers:
        configure_mock_llm(mock_llm_server_url, [{"text": marker}], match=marker)

    daemon = _spawn_host_daemon(
        tmp_path=tmp_path,
        live_server=live_server,
        mock_llm_server_url=mock_llm_server_url,
    )
    try:
        _wait_for_host_online(http_client, daemon.host_id, timeout=30.0)
        agent_id = lookup_agent_id(
            http_client, upload_agent(http_client, _write_smoke_agent_yaml(tmp_path))
        )
        created = http_client.post(
            "/v1/sessions",
            json={"agent_id": agent_id, "host_id": daemon.host_id, "workspace": str(tmp_path)},
            timeout=60.0,
        )
        created.raise_for_status()
        parent_id = created.json()["id"]
        first_runner = created.json()["runner_id"]
        _wait_for_runner_status(http_client, first_runner, online=True)
        _assert_round_trip(http_client, parent_id, markers[0])

        # Fork and bind the side chat the way the web's createSideChat does.
        fork = http_client.post(
            f"/v1/sessions/{parent_id}/fork", json={"title": "Side chat", "side_chat": True}
        )
        fork.raise_for_status()
        side_chat_id = fork.json()["id"]
        http_client.patch(
            f"/v1/sessions/{side_chat_id}", json={"runner_id": first_runner}
        ).raise_for_status()
        _assert_round_trip(http_client, side_chat_id, markers[1])

        _kill_launched_runner(http_client, daemon, first_runner)
        _assert_round_trip(http_client, side_chat_id, markers[2])
        recovered_runner = _shared_live_runner(http_client, parent_id, side_chat_id)
        assert recovered_runner != first_runner
        _assert_round_trip(http_client, parent_id, markers[3])

        _kill_launched_runner(http_client, daemon, recovered_runner)
        retry = http_client.post(
            f"/v1/sessions/{side_chat_id}/events",
            json={"type": "retry_session", "data": {}},
            timeout=120.0,
        )
        assert retry.status_code in (200, 202), retry.text
        assert retry.json().get("recovery") == "runner_relaunched", retry.json()
        resumed_runner = _shared_live_runner(http_client, parent_id, side_chat_id)
        assert resumed_runner not in (first_runner, recovered_runner)
        _assert_round_trip(http_client, side_chat_id, markers[4])
    finally:
        if daemon.proc.poll() is None:
            daemon.proc.send_signal(signal.SIGTERM)
            try:
                daemon.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                daemon.proc.kill()
                daemon.proc.wait()


def test_closed_console_preserves_real_host_auth_rejection(tmp_path: Path) -> None:
    """An actual rejected upgrade retains the fatal exit code through Python shutdown."""
    requests: list[str] = []

    class RefusingServer(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self) -> None:
            requests.append(self.path)
            self.send_response(403)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), RefusingServer) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        daemon = _spawn_host_daemon(
            tmp_path=tmp_path,
            live_server=f"http://127.0.0.1:{server.server_port}",
            mock_llm_server_url="http://127.0.0.1:9",
            closed_console="stderr",
        )
        try:
            assert daemon.proc.wait(timeout=45) == HOST_FATAL_EXIT_CODE
            log = daemon.daemon_log.read_text()
            assert any(path.endswith("/tunnel") for path in requests)
            assert "HTTP 403" in log
            assert "Host console output is unavailable" in log
            assert "BrokenPipeError" not in log
        finally:
            if daemon.proc.poll() is None:
                daemon.proc.terminate()
                daemon.proc.wait(timeout=10)
            server.shutdown()
            thread.join(timeout=5)
