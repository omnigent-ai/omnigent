"""E2E: a dead managed sandbox stays backed off for automations after a server restart.

An automation continues one session on a managed sandbox. Its first run launches
the sandbox, which registers, and the run creates the session. Then the sandbox
dies: its host daemon is stopped, and every later launch of it never registers.
The next run's wake fails, and the session records the failure streak. Runs
after that must not launch the dead sandbox again until the backoff passes, and
that holds after the server restarts, because the streak is saved on the session
(with ``shared_launch_failure_streaks`` on).

The server, host, runner and scheduler are real; only the cloud sandbox provider
is substituted. The provider counts each launch it starts. In ``never-register``
mode it starts no host, so the launch waits out the host registration timeout
and fails.

Run: uv run --no-sync pytest tests/e2e/test_managed_launch_backoff_survives_restart_e2e.py -v
"""

from __future__ import annotations

import os
import signal
import time
from pathlib import Path

import httpx
import pytest
import yaml

from omnigent.server.feature_flags import Feature
from tests._helpers.server_runner import ServerRunner, server_runner
from tests._helpers.session import bundle_files, post_session_bundle
from tests.e2e.conftest import set_fallback_mock_llm

_REGISTER = "register"
_NEVER_REGISTER = "never-register"
# Bounds how long a launch waits for its host; long enough that the first, registering
# launch is not failed on a loaded machine, short enough that a dead one fails quickly.
_ONLINE_TIMEOUT_S = "10"
_RUN_TIMEOUT_S = 120.0
_HOST_OFFLINE_TIMEOUT_S = 60.0
_BACKOFF_REFUSAL = "won't be woken automatically"
_SHARED_STREAKS_FEATURE = "shared_launch_failure_streaks"

# The server's entry point. The sandbox provider is the only substitution: it
# appends each launch to a file, and starts a real host daemon only in register mode.
_DEAD_SANDBOX_BOOTSTRAP = """
import os
import subprocess
import sys
from pathlib import Path

import omnigent.server.app as server_app
from omnigent.host.identity import HOST_ID_ENV_VAR, HOST_NAME_ENV_VAR, HOST_TOKEN_ENV_VAR
from omnigent.onboarding.sandboxes.base import SandboxHostLauncher
from omnigent.server.managed_hosts import ManagedSandboxConfig, ManagedSandboxDeployment

_ROOT = Path(os.environ["E2E_DEAD_SANDBOX_ROOT"])
_MODE_FILE = _ROOT / "launch-mode"
_LAUNCHES_FILE = _ROOT / "launches"
_DAEMON_PID_FILE = _ROOT / "daemon-pid"


class _DeadSandboxLauncher(SandboxHostLauncher):
    provider = "test-dead-sandbox"

    def prepare(self) -> None:
        pass

    def provision(self, name: str) -> str:
        return name

    def start_host(self, sandbox_id, *, token, host_id, host_name, server_url, **kwargs):
        workspace = _ROOT / "workspace" / sandbox_id
        workspace.mkdir(parents=True, exist_ok=True)
        with _LAUNCHES_FILE.open("a") as launches:
            launches.write(f"{sandbox_id}\\n")
        if _MODE_FILE.read_text().strip() == "register":
            env = {
                **os.environ,
                HOST_ID_ENV_VAR: host_id,
                HOST_NAME_ENV_VAR: host_name,
                HOST_TOKEN_ENV_VAR: token,
                "OMNIGENT_DATA_DIR": str(_ROOT / "host-data"),
            }
            with (_ROOT / "host.log").open("ab") as log:
                daemon = subprocess.Popen(
                    [sys.executable, "-m", "omnigent.host._daemon_entry", "--server", server_url],
                    env=env,
                    cwd=workspace,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                )
            _DAEMON_PID_FILE.write_text(str(daemon.pid))
        return str(workspace)

    def terminate(self, sandbox_id: str) -> None:
        pass


def main() -> None:
    from omnigent.cli import main as cli_main

    port = sys.argv[sys.argv.index("--port") + 1]
    deployment = ManagedSandboxDeployment.single(
        ManagedSandboxConfig(
            server_url=f"http://127.0.0.1:{port}",
            launcher_factory=_DeadSandboxLauncher,
            provider="test-dead-sandbox",
            token_ttl_s=3600,
        )
    )
    real_create_app = server_app.create_app

    def create_app(*args, **kwargs):
        kwargs["sandbox_config"] = deployment
        return real_create_app(*args, **kwargs)

    server_app.create_app = create_app
    cli_main()


main()
"""


def _agent_spec(mock_url: str) -> dict[str, object]:
    return {
        "name": "managed-launch-backoff",
        "prompt": "Answer the user.",
        "executor": {
            "harness": "openai-agents",
            "model": "gpt-4o",
            "auth": {"type": "api_key", "api_key": "mock-key", "base_url": f"{mock_url}/v1"},
        },
        "skills_filter": "none",
    }


def _sandbox_root(stack: ServerRunner) -> Path:
    return stack.root / "sandbox"


def _launch_count(stack: ServerRunner) -> int:
    """How many sandbox launches the provider has started."""
    launches = _sandbox_root(stack) / "launches"
    return len(launches.read_text().splitlines()) if launches.exists() else 0


def _set_launch_mode(stack: ServerRunner, mode: str) -> None:
    (_sandbox_root(stack) / "launch-mode").write_text(mode)


def _refusal_lines(stack: ServerRunner) -> list[str]:
    """The server's log lines recording a backoff refusal.

    A run refused by backoff records the same generic ``launch_failed`` detail as a
    run whose launch failed, so the refusal and its failure count are read from the
    server's log.
    """
    lines = []
    for path in stack.server_home.rglob("*.log"):
        lines.extend(
            line
            for line in path.read_text(errors="replace").splitlines()
            if _BACKOFF_REFUSAL in line
        )
    return lines


def _assert_refused_by_backoff(stack: ServerRunner, refusals_before: int) -> None:
    """The newest refusal reports the one failed launch the session has on record."""
    refusals = _refusal_lines(stack)
    assert len(refusals) > refusals_before, "the automation fire was not refused by backoff"
    assert "failed to start 1 time(s) in a row" in refusals[-1], refusals[-1]


def _run_now(client: httpx.Client, task_id: str) -> dict[str, object]:
    """Fire the automation and return its run once it has finished."""
    response = client.post(f"/v1/scheduled-tasks/{task_id}/run")
    assert response.status_code == 202, response.text
    run_id = response.json()["run_id"]
    deadline = time.monotonic() + _RUN_TIMEOUT_S
    while time.monotonic() < deadline:
        runs = client.get(f"/v1/scheduled-tasks/{task_id}/runs").json()["runs"]
        run = next((row for row in runs if row["id"] == run_id), None)
        if run is not None and run["status"] in {"succeeded", "failed"}:
            return run
        time.sleep(0.25)
    raise AssertionError(f"automation run {run_id} never finished")


def _wait_for(check, description: str, timeout: float) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if check():
            return
        time.sleep(0.2)
    raise AssertionError(f"Timed out waiting for {description}")


def _drive_to_dead_sandbox(stack: ServerRunner, client: httpx.Client, mock_url: str) -> str:
    """Create a continued session on a managed sandbox, then kill that sandbox.

    The first run launches a sandbox that registers, and the run creates the session
    it continues. The sandbox's host daemon is stopped by PID, and from then on the
    provider starts launches that never register.

    :returns: The automation's task ID.
    """
    set_fallback_mock_llm(mock_url, key="default", text="Done.")
    set_fallback_mock_llm(mock_url, key="_policy_llm_", text='{"action":"allow","reason":""}')
    agent_source = post_session_bundle(
        client.post,
        "/v1/sessions",
        bundle_files({"agent.yaml": yaml.safe_dump(_agent_spec(mock_url)).encode()}),
        metadata={"title": "Agent source"},
    )
    agent_source.raise_for_status()
    agent_id = client.get(f"/v1/sessions/{agent_source.json()['session_id']}").json()["agent_id"]
    task = client.post(
        "/v1/scheduled-tasks",
        json={
            "name": "Continue managed session",
            "prompt": "Say done.",
            "rrule": "FREQ=DAILY",
            "timezone": "UTC",
            "agent_id": agent_id,
            "execution_target": "managed_sandbox",
            "session_mode": "continue",
            # A retry would launch the sandbox again outside the run this test fires.
            "max_retries": 0,
        },
    )
    assert task.status_code == 200, task.text
    task_id = task.json()["id"]

    first = _run_now(client, task_id)
    assert first["status"] == "succeeded", first
    assert _launch_count(stack) == 1
    host_id = client.get(f"/v1/sessions/{first['conversation_id']}").json()["host_id"]
    assert host_id, "the first run's session is not bound to a sandbox host"

    pid = int((_sandbox_root(stack) / "daemon-pid").read_text())
    os.kill(pid, signal.SIGTERM)
    _wait_for(
        lambda: client.get(f"/v1/hosts/{host_id}").json().get("status") != "online",
        "the sandbox host to go offline",
        _HOST_OFFLINE_TIMEOUT_S,
    )
    _set_launch_mode(stack, _NEVER_REGISTER)
    return task_id


def _stack_env(stack_root: Path) -> dict[str, str]:
    env = {
        "E2E_DEAD_SANDBOX_ROOT": str(stack_root / "sandbox"),
        "OMNIGENT_MANAGED_HOST_ONLINE_TIMEOUT_S": _ONLINE_TIMEOUT_S,
    }
    # Saving the streak on the session ships behind this flag. A build that predates it
    # has no flag to turn on, and a server refuses to start with an unknown feature name.
    if _SHARED_STREAKS_FEATURE in {feature.value for feature in Feature}:
        env["OMNIGENT_FEATURES"] = _SHARED_STREAKS_FEATURE
    return env


@pytest.mark.posix_only
def test_backoff_from_failed_launches_holds_after_server_restart(
    tmp_path: Path, isolated_mock_llm_server_url: str
) -> None:
    stack_root = tmp_path / "stack"
    (stack_root / "sandbox").mkdir(parents=True)
    with server_runner(
        stack_root,
        server_bootstrap=_DEAD_SANDBOX_BOOTSTRAP,
        server_env=_stack_env(stack_root),
        server_cwd=Path(__file__).resolve().parents[2],
    ) as stack:
        _set_launch_mode(stack, _REGISTER)
        with httpx.Client(base_url=stack.base_url, trust_env=False, timeout=60) as client:
            task_id = _drive_to_dead_sandbox(stack, client, isolated_mock_llm_server_url)
            failing = _run_now(client, task_id)
            assert failing["status"] == "failed", failing
            launches_before_restart = _launch_count(stack)
            assert launches_before_restart == 2, launches_before_restart

            stack.restart_server()

            refusals_before = len(_refusal_lines(stack))
            refused = _run_now(client, task_id)
            assert refused["status"] == "failed", refused
            assert _launch_count(stack) == launches_before_restart
            _assert_refused_by_backoff(stack, refusals_before)


def test_second_automation_fire_is_refused_without_a_restart(
    tmp_path: Path, isolated_mock_llm_server_url: str
) -> None:
    stack_root = tmp_path / "stack"
    (stack_root / "sandbox").mkdir(parents=True)
    with server_runner(
        stack_root,
        server_bootstrap=_DEAD_SANDBOX_BOOTSTRAP,
        server_env=_stack_env(stack_root),
        server_cwd=Path(__file__).resolve().parents[2],
    ) as stack:
        _set_launch_mode(stack, _REGISTER)
        with httpx.Client(base_url=stack.base_url, trust_env=False, timeout=60) as client:
            task_id = _drive_to_dead_sandbox(stack, client, isolated_mock_llm_server_url)
            failing = _run_now(client, task_id)
            assert failing["status"] == "failed", failing
            launches_before_refusal = _launch_count(stack)
            assert launches_before_refusal == 2, launches_before_refusal

            refusals_before = len(_refusal_lines(stack))
            refused = _run_now(client, task_id)
            assert refused["status"] == "failed", refused
            assert _launch_count(stack) == launches_before_refusal
            _assert_refused_by_backoff(stack, refusals_before)
