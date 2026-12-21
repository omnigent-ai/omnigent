"""E2E: runner recovery re-admits an interrupted child against the harness allowlist.

A parent on ``openai-agents`` dispatches a child on ``codex``. The mock
LLM holds the child's turn in flight, the runner process is killed, and the
server restarts over the same database. With the allowlist still admitting both
harnesses, the replacement runner's recovery resumes the child's turn. With the
allowlist narrowed to the parent's harness, the child must be refused and must
not reach the model again.

The server, runner, tunnel, and SQLite store are real processes and storage;
only the model endpoint is the mock LLM.

Run::

    PYTHONPATH=<worktree> .venv/bin/python -m pytest \
        tests/e2e/test_allowed_harnesses_child_recovery_e2e.py -q -p no:cacheprovider
"""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from omnigent.runner.identity import token_bound_runner_id
from omnigent.server_listener import spawn_server_process
from tests._helpers.compat import apply_server_env
from tests._helpers.live_server import isolated_process_env
from tests.e2e.conftest import (
    _REPO_ROOT,
    configure_mock_llm,
    create_runner_bound_session,
    get_mock_requests,
    register_inline_agent,
    send_user_message_to_session,
)
from tests.e2e.helpers import POLL_INTERVAL_S

_BOTH_HARNESSES = ["openai-agents", "codex"]
_PARENT_HARNESS_ONLY = ["openai-agents"]
_CHILD_HELD_TURN = "CHILD_TURN_HELD_ACROSS_RUNNER_CRASH"
_CHILD_RESUMED_TURN = "CHILD_TURN_RESUMED_AFTER_RECOVERY"
_REFUSAL_FRAGMENT = "is not allowed on this server"
_STARTUP_TIMEOUT_S = 120.0
_OUTCOME_TIMEOUT_S = 240.0

pytestmark = [pytest.mark.timeout(600, method="signal")]


def _tool_call(name: str, arguments: dict[str, str], call_id: str) -> dict[str, object]:
    """Build one mock Responses API tool-call entry."""
    return {"call_id": call_id, "name": name, "arguments": json.dumps(arguments)}


def _poll_until(condition: Callable[[], bool], *, timeout: float, what: str) -> None:
    """Poll *condition* until it holds or fail with *what* in the message."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return
        time.sleep(POLL_INTERVAL_S)
    raise AssertionError(f"Timed out after {timeout:.0f}s waiting for {what}")


def _terminate(proc: subprocess.Popen[bytes] | None) -> None:
    """SIGTERM a spawned process, escalating to SIGKILL if it lingers."""
    if proc is None or proc.poll() is not None:
        return
    proc.send_signal(signal.SIGTERM)
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)


class _Deployment:
    """A server and a runner over one database, restartable with a new allowlist."""

    def __init__(self, root: Path, mock_llm_server_url: str) -> None:
        self._root = root
        self._mock_base = f"{mock_llm_server_url}/v1"
        self._binding_token = uuid.uuid4().hex + uuid.uuid4().hex
        self.runner_id = token_bound_runner_id(self._binding_token)
        self._generation = 0
        self._server: subprocess.Popen[bytes] | None = None
        self._runner: subprocess.Popen[bytes] | None = None
        self._base_url = ""
        self._client: httpx.Client | None = None

    @property
    def client(self) -> httpx.Client:
        """HTTP client for the currently running server."""
        assert self._client is not None, "server not started"
        return self._client

    def _env(self, home_name: str, overrides: dict[str, str]) -> dict[str, str]:
        env = isolated_process_env(
            self._root / home_name,
            {
                "OPENAI_API_KEY": "mock-key",
                "OPENAI_BASE_URL": self._mock_base,
                **overrides,
            },
            None,
        )
        return apply_server_env(env, _REPO_ROOT)

    def start_server(self, allowed_harnesses: list[str]) -> None:
        """Start a server over the shared database, admitting *allowed_harnesses*."""
        self._generation += 1
        config_path = self._root / f"server-config-{self._generation}.yaml"
        config_path.write_text(yaml.safe_dump({"allowed_harnesses": allowed_harnesses}))
        (self._root / "artifacts").mkdir(exist_ok=True)
        listener = socket.create_server(("127.0.0.1", 0))
        port = int(listener.getsockname()[1])
        log = (self._root / f"server-{self._generation}.log").open("w")
        self._server = spawn_server_process(
            [
                sys.executable,
                "-m",
                "omnigent.cli",
                "server",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "--database-uri",
                f"sqlite:///{self._root / 'chat.db'}",
                "--artifact-location",
                str(self._root / "artifacts"),
            ],
            listener=listener,
            env=self._env(
                "server-home",
                {
                    "OMNIGENT_CONFIG": str(config_path),
                    "OMNIGENT_RUNNER_TUNNEL_TOKEN": self._binding_token,
                },
            ),
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        listener.close()
        self._base_url = f"http://127.0.0.1:{port}"
        self._client = httpx.Client(base_url=self._base_url, timeout=30.0, trust_env=False)
        _poll_until(self._healthy, timeout=_STARTUP_TIMEOUT_S, what="the server to be healthy")

    def start_runner(self) -> None:
        """Start the runner against the current server and wait for its tunnel."""
        log = (self._root / f"runner-{self._generation}.log").open("w")
        self._runner = subprocess.Popen(
            [sys.executable, "-m", "omnigent.runner._entry"],
            env=self._env(
                "runner-home",
                {
                    "OMNIGENT_RUNNER_ID": self.runner_id,
                    "OMNIGENT_RUNNER_TUNNEL_BINDING_TOKEN": self._binding_token,
                    "OMNIGENT_RUNNER_PARENT_PID": str(os.getpid()),
                    "RUNNER_SERVER_URL": self._base_url,
                },
            ),
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        _poll_until(self.runner_online, timeout=_STARTUP_TIMEOUT_S, what="the runner tunnel")

    def _healthy(self) -> bool:
        try:
            return self.client.get("/health", timeout=2.0).status_code == 200
        except httpx.HTTPError:
            return False

    def runner_online(self) -> bool:
        """Whether the server currently sees the runner tunnel as online."""
        # No user header: the server reports a token-bound runner offline to any other user.
        try:
            response = httpx.get(
                f"{self._base_url}/v1/runners/{self.runner_id}/status",
                timeout=2.0,
                trust_env=False,
            )
        except httpx.HTTPError:
            return False
        return response.status_code == 200 and response.json().get("online") is True

    def kill_runner(self) -> None:
        """Kill the runner process, as a crash would, and wait for the server to notice."""
        assert self._runner is not None
        self._runner.kill()
        self._runner.wait(timeout=10)
        _poll_until(
            lambda: not self.runner_online(), timeout=60, what="the server to see the runner go"
        )

    def stop_server(self) -> None:
        """Stop the server process and drop its client, keeping the database."""
        _terminate(self._server)
        self._server = None
        if self._client is not None:
            self._client.close()
            self._client = None

    def teardown(self) -> None:
        """Stop every process this deployment started."""
        _terminate(self._runner)
        self.stop_server()


def _session_snapshot(client: httpx.Client, session_id: str) -> dict[str, Any]:
    response = client.get(f"/v1/sessions/{session_id}")
    response.raise_for_status()
    return response.json()


def _child_session_id(client: httpx.Client, parent_id: str) -> str:
    """Return the id of the one sub-agent session that *parent_id* spawned."""
    holder: list[str] = []

    def found() -> bool:
        response = client.get(f"/v1/sessions/{parent_id}/child_sessions")
        response.raise_for_status()
        holder[:] = [child["id"] for child in response.json()["data"]]
        return bool(holder)

    _poll_until(found, timeout=_OUTCOME_TIMEOUT_S, what="the parent to spawn its child")
    assert len(holder) == 1, holder
    return holder[0]


@pytest.mark.parametrize(
    "child_harness_allowed",
    [True, False],
    ids=["allowed-child-resumes", "narrowed-child-refused"],
)
def test_runner_recovery_admits_interrupted_child_against_allowlist(
    tmp_path: Path,
    mock_llm_server_url: str,
    child_harness_allowed: bool,
) -> None:
    """An interrupted child resumes only while its harness remains allowed.

    The parent stays on an allowed harness in both cases. The child's turn is
    held at the model when the runner dies. After the server restarts with the
    allowlist either unchanged or narrowed to the parent's harness, the
    replacement runner recovers the child. The narrowed child must be refused
    before it is rebound or resumed, so the model sees only its first request.

    :param tmp_path: Per-test directory for the database, logs, and config.
    :param mock_llm_server_url: Mock LLM base URL shared by the test session.
    :param child_harness_allowed: Whether the restarted allowlist still admits
        the child's ``codex`` harness.
    """
    suffix = uuid.uuid4().hex[:8]
    parent_model = f"child-recovery-parent-{suffix}"
    child_model = f"child-recovery-child-{suffix}"
    deployment = _Deployment(tmp_path, mock_llm_server_url)
    try:
        deployment.start_server(_BOTH_HARNESSES)
        deployment.start_runner()
        client = deployment.client

        parent_name = register_inline_agent(
            client,
            name=f"child-recovery-parent-{suffix}",
            harness="openai-agents",
            model=parent_model,
            profile="",
            prompt="Dispatch the researcher and report back.",
            mock_llm_base_url=f"{mock_llm_server_url}/v1",
            extra_config={
                "tools": {
                    "researcher": {
                        "type": "agent",
                        "description": "Answers the held child turn.",
                        "executor": {
                            "harness": "codex",
                            "model": child_model,
                        },
                        "prompt": f"Return {_CHILD_HELD_TURN} verbatim.",
                    }
                }
            },
        )
        configure_mock_llm(
            mock_llm_server_url,
            [
                {
                    "tool_calls": [
                        _tool_call(
                            "sys_session_send",
                            {"agent": "researcher", "title": "held", "args": "run"},
                            "dispatch-call",
                        )
                    ]
                },
                {"text": "Child dispatched."},
            ],
            key=parent_model,
        )
        # The first child request is held at the model; the second is the resumed turn.
        configure_mock_llm(
            mock_llm_server_url,
            [{"text": _CHILD_HELD_TURN, "block": True}, {"text": _CHILD_RESUMED_TURN}],
            key=child_model,
        )

        parent_id = create_runner_bound_session(
            client, agent_name=parent_name, runner_id=deployment.runner_id
        )
        send_user_message_to_session(
            client, session_id=parent_id, content="Dispatch the researcher."
        )
        child_id = _child_session_id(client, parent_id)
        _poll_until(
            lambda: len(get_mock_requests(mock_llm_server_url, key=child_model)) >= 1,
            timeout=_OUTCOME_TIMEOUT_S,
            what="the child turn to reach the model",
        )
        _poll_until(
            lambda: _session_snapshot(client, child_id).get("status") == "running",
            timeout=_OUTCOME_TIMEOUT_S,
            what="the child turn to be running",
        )

        # Crash the runner mid-turn, then restart the server over the same database.
        deployment.kill_runner()
        deployment.stop_server()
        deployment.start_server(_BOTH_HARNESSES if child_harness_allowed else _PARENT_HARNESS_ONLY)
        deployment.start_runner()
        client = deployment.client

        def child_outcome_reached() -> bool:
            snapshot = _session_snapshot(client, child_id)
            requests_seen = len(get_mock_requests(mock_llm_server_url, key=child_model))
            if child_harness_allowed:
                return _CHILD_RESUMED_TURN in json.dumps(snapshot.get("items", []))
            return _REFUSAL_FRAGMENT in json.dumps(snapshot) or requests_seen > 1

        _poll_until(
            child_outcome_reached,
            timeout=_OUTCOME_TIMEOUT_S,
            what="the recovered child to resume or be refused",
        )
        snapshot = _session_snapshot(client, child_id)
        requests_seen = len(get_mock_requests(mock_llm_server_url, key=child_model))
        if child_harness_allowed:
            assert requests_seen == 2, (
                f"allowed child should resume exactly once; model saw {requests_seen} requests"
            )
        else:
            assert requests_seen == 1, (
                "child whose harness was narrowed out was resumed: the model saw "
                f"{requests_seen} requests; snapshot={json.dumps(snapshot)[:2000]}"
            )
            assert snapshot.get("status") == "failed", json.dumps(snapshot)[:2000]
            assert _REFUSAL_FRAGMENT in json.dumps(snapshot), json.dumps(snapshot)[:2000]
            assert _CHILD_RESUMED_TURN not in json.dumps(snapshot), json.dumps(snapshot)[:2000]
    finally:
        deployment.teardown()


_ROOT_HELD_TURN = "ROOT_TURN_HELD_ACROSS_RUNNER_CRASH"
_ROOT_RESUMED_TURN = "ROOT_TURN_RESUMED_AFTER_RECOVERY"
_REFUSED_ROOT_LOG = "Skipped runtime recovery for session"  # server log, per session


@pytest.mark.parametrize(
    "root_harness_allowed",
    [True, False],
    ids=["allowed-root-resumes", "narrowed-root-refused"],
)
def test_runner_recovery_admits_interrupted_root_against_allowlist(
    tmp_path: Path,
    mock_llm_server_url: str,
    root_harness_allowed: bool,
) -> None:
    """An interrupted root resumes only while its harness remains allowed.

    The root runs on ``codex`` and its turn is held at the model when the runner
    dies. After a restart the allowlist either still admits ``codex`` or narrows
    to ``openai-agents``. A refused root must not start its runtime, so the model
    sees only its first request and the server logs the refusal.

    :param tmp_path: Per-test directory for the database, logs, and config.
    :param mock_llm_server_url: Mock LLM base URL shared by the test session.
    :param root_harness_allowed: Whether the restarted allowlist still admits ``codex``.
    """
    suffix = uuid.uuid4().hex[:8]
    root_model = f"root-recovery-{suffix}"
    deployment = _Deployment(tmp_path, mock_llm_server_url)
    try:
        deployment.start_server(_BOTH_HARNESSES)
        deployment.start_runner()
        client = deployment.client

        root_name = register_inline_agent(
            client,
            name=f"root-recovery-{suffix}",
            harness="codex",
            model=root_model,
            profile="",
            prompt="Answer the user.",
            mock_llm_base_url=f"{mock_llm_server_url}/v1",
        )
        configure_mock_llm(
            mock_llm_server_url,
            [{"text": _ROOT_HELD_TURN, "block": True}, {"text": _ROOT_RESUMED_TURN}],
            key=root_model,
        )

        root_id = create_runner_bound_session(
            client, agent_name=root_name, runner_id=deployment.runner_id
        )
        send_user_message_to_session(client, session_id=root_id, content="Hold this turn.")
        _poll_until(
            lambda: len(get_mock_requests(mock_llm_server_url, key=root_model)) >= 1,
            timeout=_OUTCOME_TIMEOUT_S,
            what="the root turn to reach the model",
        )
        _poll_until(
            lambda: _session_snapshot(client, root_id).get("status") == "running",
            timeout=_OUTCOME_TIMEOUT_S,
            what="the root turn to be running",
        )

        deployment.kill_runner()
        deployment.stop_server()
        deployment.start_server(_BOTH_HARNESSES if root_harness_allowed else _PARENT_HARNESS_ONLY)
        deployment.start_runner()
        client = deployment.client

        if root_harness_allowed:

            def root_outcome_reached() -> bool:
                snapshot = _session_snapshot(client, root_id)
                return _ROOT_RESUMED_TURN in json.dumps(snapshot.get("items", []))

            _poll_until(
                root_outcome_reached,
                timeout=_OUTCOME_TIMEOUT_S,
                what="the recovered root to resume",
            )
            requests_seen = len(get_mock_requests(mock_llm_server_url, key=root_model))
            assert requests_seen == 2, (
                f"allowed root should resume exactly once; model saw {requests_seen} requests"
            )
        else:
            refusal = f"{_REFUSED_ROOT_LOG} {root_id}"
            server_logs = tmp_path / "server-home" / ".omnigent" / "logs" / "server"
            _poll_until(
                lambda: any(refusal in log.read_text() for log in server_logs.glob("*.log")),
                timeout=_OUTCOME_TIMEOUT_S,
                what="the server to refuse the root's recovery",
            )
            requests_seen = len(get_mock_requests(mock_llm_server_url, key=root_model))
            assert requests_seen == 1, (
                "root whose harness was narrowed out was initialized: the model saw "
                f"{requests_seen} requests"
            )
    finally:
        deployment.teardown()
