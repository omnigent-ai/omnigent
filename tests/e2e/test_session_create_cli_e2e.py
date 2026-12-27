"""``omnigent session create`` starts a worker from a script, end to end.

The CLI runs as its own process, the way a worker-pool script calls it. With
no ``--host-id`` it starts this machine's host daemon against the server, binds
the new session to that host and the current directory, queues the task, prints
the session id and exits. The runner then answers the task from the mock LLM,
which proves the queued message reached the session's turn.

Runs against the mock LLM server; no credentials needed::

    .venv/bin/python -m pytest tests/e2e/test_session_create_cli_e2e.py -v
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

import httpx
import pytest
import yaml

from tests._helpers.server_runner import server_runner
from tests.e2e.conftest import configure_mock_llm, lookup_agent_id, upload_agent
from tests.e2e.test_host_claude_native_e2e import _poll_for_assistant_marker
from tests.e2e.test_host_e2e import _wait_for_host_online, _write_smoke_agent_yaml

_AMBIENT_ENV_ALLOWLIST = frozenset(
    {"PATH", "LANG", "LC_ALL", "TMPDIR", "SSL_CERT_FILE", "SSL_CERT_DIR"}
)
_SERVER_HEALTH_TIMEOUT_S = 120.0
_MANAGED_REPLY_TIMEOUT_S = 180.0
_TEARDOWN_SLACK_S = 120.0


def _omnigent(
    args: list[str], *, env: dict[str, str], cwd: Path, stdin: str | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "omnigent", *args],
        input=stdin,
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
    )


def test_session_create_starts_a_worker_on_this_host_and_queues_its_task(
    live_server: str,
    http_client: httpx.Client,
    tmp_path: Path,
    mock_llm_server_url: str,
) -> None:
    marker = f"SESSION_CREATE_CLI_OK_{uuid.uuid4().hex}"
    configure_mock_llm(mock_llm_server_url, [{"text": marker}], match=marker)
    agent_id = lookup_agent_id(
        http_client, upload_agent(http_client, _write_smoke_agent_yaml(tmp_path))
    )

    # A machine of its own: the shared test server keeps one host row per name.
    home = tmp_path / "home"
    (home / ".omnigent").mkdir(parents=True)
    host_id = uuid.uuid4().hex
    (home / ".omnigent" / "config.yaml").write_text(
        yaml.safe_dump({"host": {"host_id": host_id, "name": f"e2e-cli-{host_id[:12]}"}})
    )
    workspace = tmp_path / "repo"
    workspace.mkdir()
    env = {
        **os.environ,
        "HOME": str(home),
        "OPENAI_BASE_URL": f"{mock_llm_server_url}/v1",
        "OPENAI_API_KEY": "mock-key",
        # A remote-mode host daemon forwards only the credentials its owner names.
        "OMNIGENT_RUNNER_ENV_PASSTHROUGH": "OPENAI_API_KEY,OPENAI_BASE_URL",
    }
    try:
        created = _omnigent(
            [
                *("session", "create", "--server", live_server, "--agent-id", agent_id),
                *("--title", "CLI worker", "--message-file", "-", "--json"),
            ],
            env=env,
            cwd=workspace,
            stdin=f"Reply with exactly the literal string {marker} and nothing else.",
        )
        assert created.returncode == 0, created.stderr
        result = json.loads(created.stdout)
        session_id = result["session_id"]
        assert result["message_queued"] is True
        assert result["url"].endswith(f"/c/{session_id}")

        _wait_for_host_online(http_client, host_id)
        session = http_client.get(f"/v1/sessions/{session_id}", params={"include_items": "false"})
        session.raise_for_status()
        snapshot = session.json()
        assert (snapshot["host_id"], snapshot["workspace"], snapshot["title"]) == (
            host_id,
            str(workspace.resolve()),
            "CLI worker",
        )

        answer = _poll_for_assistant_marker(
            http_client, session_id=session_id, marker=marker, timeout=180
        )
        assert marker in answer
    finally:
        _omnigent(["host", "stop", "--server", live_server], env=env, cwd=workspace)


@pytest.mark.posix_only
@pytest.mark.timeout(_SERVER_HEALTH_TIMEOUT_S + _MANAGED_REPLY_TIMEOUT_S + _TEARDOWN_SLACK_S)
def test_session_create_runs_a_worker_in_a_managed_sandbox(
    tmp_path: Path, isolated_mock_llm_server_url: str
) -> None:
    marker = f"SESSION_CREATE_MANAGED_OK_{uuid.uuid4().hex}"
    configure_mock_llm(isolated_mock_llm_server_url, [{"text": marker}], match=marker)
    base_env = {key: value for key, value in os.environ.items() if key in _AMBIENT_ENV_ALLOWLIST}
    home = tmp_path / "home"
    (home / ".omnigent").mkdir(parents=True)
    llm_env = {
        "OPENAI_BASE_URL": f"{isolated_mock_llm_server_url}/v1",
        "OPENAI_API_KEY": "mock-key",
        "OMNIGENT_RUNNER_ENV_PASSTHROUGH": "OPENAI_API_KEY,OPENAI_BASE_URL",
    }
    cli_env = {
        **base_env,
        **llm_env,
        "HOME": str(home),
        "OMNIGENT_CONFIG_HOME": str(home / ".omnigent"),
    }
    sandbox_host_id = uuid.uuid4().hex
    with (
        server_runner(
            tmp_path / "stack",
            server_bootstrap="from tests.e2e._gateway_preview_server import main; main()",
            server_env={**llm_env, "OMNIGENT_E2E_GATEWAY_ROOT": str(tmp_path)},
            base_env=base_env,
            server_cwd=Path(__file__).resolve().parents[2],
            health_timeout=_SERVER_HEALTH_TIMEOUT_S,
        ) as stack,
        httpx.Client(base_url=stack.base_url, trust_env=False, timeout=60) as client,
    ):
        agent_id = lookup_agent_id(client, upload_agent(client, _write_smoke_agent_yaml(tmp_path)))
        created = _omnigent(
            [
                *("session", "create", "--server", stack.base_url, "--agent-id", agent_id),
                *("--host-type", "managed", "--sandbox-provider", "test-gateway"),
                *("--host-id", sandbox_host_id, "--title", "Managed worker", "--json"),
                *("-m", f"Reply with exactly the literal string {marker} and nothing else."),
            ],
            env=cli_env,
            cwd=tmp_path,
        )
        assert created.returncode == 0, created.stderr
        session_id = json.loads(created.stdout)["session_id"]

        try:
            answer = _poll_for_assistant_marker(
                client, session_id=session_id, marker=marker, timeout=_MANAGED_REPLY_TIMEOUT_S
            )
        except Exception as exc:
            host_log = tmp_path / "host.log"
            host_tail = host_log.read_text(errors="replace")[-5000:] if host_log.exists() else ""
            raise AssertionError(f"{exc}\n{stack.log_tail()}\n{host_tail}") from exc
        assert marker in answer
        assert (tmp_path / "provisioned").exists()
        snapshot = client.get(f"/v1/sessions/{session_id}", params={"include_items": "false"})
        snapshot.raise_for_status()
        assert (snapshot.json()["host_id"], snapshot.json()["title"]) == (
            sandbox_host_id,
            "Managed worker",
        )
