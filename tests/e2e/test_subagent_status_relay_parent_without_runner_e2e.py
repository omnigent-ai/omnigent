"""A sub-agent of a parent that never ran finishes without a false 503.

A script creates a parent session through the sessions API and never runs it,
then creates a native sub-agent session under it and runs that child on a
runner. When the child's turn ends, its forwarder posts the terminal status.
The server stores it and relays it to the child's runner, which holds no inbox
for the parent, because no runner ever ran the parent. The server answered that
relay 503, so the forwarder resent a status that was already stored until its
retry budget ran out, and every resend was another 5xx on the events route.

A parent bound to a runner is the control: its inbox may still appear, so its
child's relay keeps the 503 and the forwarder keeps its bounded retries. A
parent that starts later still finds its child's result in its inbox. Real
server, two real runners and real Codex CLIs; only the model API is scripted::

    uv run --no-sync pytest -o addopts='' \
        tests/e2e/test_subagent_status_relay_parent_without_runner_e2e.py -v
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN, token_bound_runner_id
from tests._helpers.live_server import isolated_process_env, terminate_process
from tests._helpers.server_runner import ServerRunner, server_runner
from tests._helpers.session import bind_session_runner, send_user_text
from tests.e2e.conftest import configure_mock_llm, lookup_agent_id, upload_agent

pytestmark = [
    pytest.mark.timeout(480, method="signal"),
    pytest.mark.min_server_version("0.26.0"),
]
_REPO = Path(__file__).resolve().parents[2]
_PARENT_MODEL = "mock-relay-parent"
_CHILD_MODEL = "mock-relay-worker"
# Equal-length tasks and markers: the mock's longest match token wins.
_MAIN_TASK = "Report the worker marker MAIN-5174."
_CONTROL_TASK = "Report the worker marker CTRL-5174."
_MAIN_MARKER = "MAIN_WORKER_DONE_5174"
_CONTROL_MARKER = "CTRL_WORKER_DONE_5174"
# The runner's wake notice when a child's result reaches its parent's inbox.
_WAKE_NOTICE = "waiting in inbox"
# Logged by the child's runner each time a relayed terminal status finds no parent inbox.
_MISSING_INBOX_LINE = "parent inbox is missing"
# Long enough for the forwarder's bounded resends, which come within about a second.
_SETTLE_S = 10.0


@pytest.fixture
def relay_rig(
    isolated_mock_llm_server_url: str, tmp_path: Path
) -> Iterator[tuple[httpx.Client, ServerRunner, dict[str, str], dict[str, str], str]]:
    """Start a server and one runner with native Codex on a local mock provider."""
    for binary in ("codex", "tmux"):
        if shutil.which(binary) is None:
            pytest.skip(f"requires the real {binary} binary")
    mock_url = isolated_mock_llm_server_url
    workspace = tmp_path / "workspace"
    config_dir = tmp_path / "config"
    codex_home = tmp_path / "home" / ".codex"
    for directory in (workspace, config_dir, codex_home):
        directory.mkdir(parents=True)
    (config_dir / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "providers": {
                    "relay-test": {
                        "kind": "key",
                        "default": ["openai"],
                        "openai": {
                            "base_url": f"{mock_url}/v1",
                            "api_key": "mock-key",
                            "wire_api": "responses",
                            "models": {"default": _PARENT_MODEL, "worker": _CHILD_MODEL},
                        },
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    base_env = {
        key: value
        for key, value in os.environ.items()
        if key in {"PATH", "LANG", "LC_ALL", "TMPDIR", "SSL_CERT_FILE", "SSL_CERT_DIR"}
    }
    env = {
        "CODEX_HOME": str(codex_home),
        "OMNIGENT_CONFIG_HOME": str(config_dir),
        "OMNIGENT_RUNNER_WORKSPACE": str(workspace),
        "OMNIGENT_SKIP_ONBOARD": "1",
        "OMNIGENT_NO_UPDATE_CHECK": "1",
        "OMNIGENT_SKIP_WEB_UI": "true",
        "OMNIGENT_CODEX_PATH": str(shutil.which("codex")),
    }
    token = secrets.token_urlsafe(32)
    with (
        server_runner(
            tmp_path,
            workspace=workspace,
            server_cwd=_REPO,
            base_env=base_env,
            server_env=env,
            binding_token=token,
            health_timeout=60,
            poll_interval=0.5,
            wait_ready=False,
        ) as stack,
        httpx.Client(
            base_url=stack.base_url,
            timeout=15,
            trust_env=False,
            headers={"x-omnigent-background-session-titles": "off"},
        ) as client,
    ):
        stack.start_runner(cwd=_REPO, env=env)
        yield client, stack, env, base_env, token


def _wait_for(probe: Callable[[], Any], *, description: str, deadline: float) -> Any:
    """Poll *probe* until it returns a truthy value; share one deadline across the journey."""
    while time.monotonic() < deadline:
        result = probe()
        if result:
            return result
        time.sleep(0.5)
    raise AssertionError(f"Timed out waiting for {description}")


def _snapshot(client: httpx.Client, session_id: str) -> dict[str, Any]:
    response = client.get(f"/v1/sessions/{session_id}")
    response.raise_for_status()
    return response.json()


def _items_blob(client: httpx.Client, session_id: str) -> str:
    return json.dumps(_snapshot(client, session_id).get("items", []))


def _create_session(client: httpx.Client, body: dict[str, Any]) -> str:
    response = client.post(
        "/v1/sessions", json=body, headers={"Origin": OMNIGENT_INTERNAL_WS_ORIGIN}
    )
    assert response.status_code == 201, response.text
    return str(response.json()["id"])


def _log_lines(root: Path) -> list[str]:
    return [
        line
        for path in sorted(root.rglob("*.log"))
        for line in path.read_text(errors="replace").splitlines()
    ]


def _event_post_statuses(stack: ServerRunner, session_id: str) -> list[int]:
    """Statuses the server answered to POSTs on *session_id*'s events route, in order."""
    request_line = re.compile(
        rf'"POST /v1/sessions/{re.escape(session_id)}/events HTTP/[\d.]+" (\d{{3}})'
    )
    return [
        int(match.group(1))
        for line in _log_lines(stack.server_home / ".omnigent" / "logs")
        if (match := request_line.search(line))
    ]


def _terminal_relays(stack: ServerRunner, child_id: str) -> int:
    """How many relayed terminal statuses for *child_id* found no parent inbox on its runner."""
    return sum(
        1
        for line in _log_lines(stack.runner_home / ".omnigent" / "logs")
        if _MISSING_INBOX_LINE in line and f"child={child_id}" in line
    )


def _settled_relays(stack: ServerRunner, child_id: str, *, deadline: float) -> int:
    """Wait until *child_id*'s relay count holds still for the settle window."""
    count, since = _terminal_relays(stack, child_id), time.monotonic()
    while time.monotonic() < deadline:
        time.sleep(1.0)
        latest = _terminal_relays(stack, child_id)
        if latest != count:
            count, since = latest, time.monotonic()
        elif count and time.monotonic() - since >= _SETTLE_S:
            return count
    raise AssertionError(f"relays for {child_id} never settled (last count {count})")


def _bind_to_a_second_runner(
    client: httpx.Client,
    stack: ServerRunner,
    session_id: str,
    *,
    env: dict[str, str],
    base_env: dict[str, str],
    token: str,
    home: Path,
) -> None:
    """Bind *session_id* to another real runner, then stop that runner; the binding stays."""
    runner_id = token_bound_runner_id(secrets.token_urlsafe(32))
    (home / ".codex").mkdir(parents=True)
    with (home / "runner.log").open("ab") as log:
        runner = subprocess.Popen(
            [sys.executable, "-m", "omnigent.runner._entry"],
            env=isolated_process_env(
                home,
                {
                    **env,
                    "CODEX_HOME": str(home / ".codex"),
                    "OMNIGENT_RUNNER_ID": runner_id,
                    "OMNIGENT_RUNNER_TUNNEL_BINDING_TOKEN": token,
                    "OMNIGENT_RUNNER_PARENT_PID": str(os.getpid()),
                    "RUNNER_SERVER_URL": stack.base_url,
                },
                base_env,
            ),
            cwd=_REPO,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
    try:
        _wait_for(
            lambda: client.get(f"/v1/runners/{runner_id}/status").json().get("online") is True,
            description="the second runner to connect",
            deadline=time.monotonic() + 60,
        )
        bind_session_runner(client.patch, stack.base_url, session_id, runner_id)
    finally:
        terminate_process(runner)
    assert _snapshot(client, session_id)["runner_id"] == runner_id


def test_terminal_status_for_a_parent_that_never_ran_is_accepted_once(
    relay_rig: tuple[httpx.Client, ServerRunner, dict[str, str], dict[str, str], str],
    isolated_mock_llm_server_url: str,
    tmp_path: Path,
) -> None:
    """The child's stored result is accepted once; a runner-bound parent keeps the 503."""
    client, stack, env, base_env, token = relay_rig
    mock_url = isolated_mock_llm_server_url
    deadline = time.monotonic() + 420
    common = {
        "spec_version": 1,
        "executor": {
            "type": "omnigent",
            "auth": {"type": "provider", "name": "relay-test"},
            "config": {"harness": "codex-native", "yolo": True},
        },
        "os_env": {"type": "caller_process", "cwd": ".", "sandbox": {"type": "none"}},
    }
    bundle = tmp_path / "bundle"
    worker_dir = bundle / "agents" / "worker"
    worker_dir.mkdir(parents=True)
    (bundle / "config.yaml").write_text(
        yaml.safe_dump(
            {
                **common,
                "name": "relay-orchestrator",
                "llm": {"model": _PARENT_MODEL},
                "prompt": "You orchestrate the worker sub-agent.",
                "tools": {"agents": ["worker"]},
            }
        ),
        encoding="utf-8",
    )
    (worker_dir / "config.yaml").write_text(
        yaml.safe_dump(
            {
                **common,
                "name": "worker",
                "llm": {"model": _CHILD_MODEL},
                "prompt": "You are the worker. Complete the task and reply with the result.",
            }
        ),
        encoding="utf-8",
    )
    # Codex's auxiliary title and summary requests must not drain the scripted turns.
    for marker in ("<session>", "<user_message>", "Generate a concise, single-line task title"):
        configure_mock_llm(mock_url, [{"text": "Working."}], match=marker)
    # One queue per child: the mock keeps a single queue per key.
    for queue_key, task, marker in (
        ("relay-main-worker", _MAIN_TASK, _MAIN_MARKER),
        ("relay-control-worker", _CONTROL_TASK, _CONTROL_MARKER),
    ):
        configure_mock_llm(mock_url, [{"text": f"Done. {marker}"}] * 4, key=queue_key, match=task)
    configure_mock_llm(mock_url, [{"text": "Noted the worker's result."}] * 4, key=_PARENT_MODEL)
    agent_id = lookup_agent_id(client, upload_agent(client, bundle))

    # A script's shape: parents created over the API that never run a turn.
    parent_id = _create_session(client, {"agent_id": agent_id})
    child_id = _create_session(
        client, {"agent_id": agent_id, "parent_session_id": parent_id, "sub_agent_name": "worker"}
    )
    control_parent_id = _create_session(client, {"agent_id": agent_id})
    control_child_id = _create_session(
        client,
        {"agent_id": agent_id, "parent_session_id": control_parent_id, "sub_agent_name": "worker"},
    )
    for session_id in (child_id, control_child_id):
        bind_session_runner(client.patch, stack.base_url, session_id, stack.runner_id)
    _bind_to_a_second_runner(
        client,
        stack,
        control_parent_id,
        env=env,
        base_env=base_env,
        token=token,
        home=tmp_path / "home-b",
    )
    assert _snapshot(client, parent_id)["runner_id"] is None

    for session_id, task, marker in (
        (child_id, _MAIN_TASK, _MAIN_MARKER),
        (control_child_id, _CONTROL_TASK, _CONTROL_MARKER),
    ):
        send_user_text(client, session_id=session_id, text=task)
        _wait_for(
            lambda session_id=session_id, marker=marker: (
                marker in _items_blob(client, session_id)
                and _snapshot(client, session_id)["status"] == "idle"
            ),
            description=f"{session_id} storing its result and going idle",
            deadline=deadline,
        )
    relays = _settled_relays(stack, child_id, deadline=deadline)
    control_relays = _settled_relays(stack, control_child_id, deadline=deadline)
    statuses = _event_post_statuses(stack, child_id)
    control_statuses = _event_post_statuses(stack, control_child_id)
    print(
        f"OBSERVED parent never ran: relays={relays} events answers={statuses}; "
        f"parent bound to a runner: relays={control_relays} events answers={control_statuses}"
    )

    # The result is stored and readable, whatever the relay answered.
    child = _snapshot(client, child_id)
    assert child["status"] == "idle", child
    assert _MAIN_MARKER in _items_blob(client, child_id)
    # Accepted the first time, so the forwarder sent the terminal status once.
    failed = [status for status in statuses if status >= 500]
    assert not failed and relays == 1, (
        f"the child's stored terminal status was refused {failed} and relayed {relays} times "
        f"(all event POST answers: {statuses}): a parent that never ran has no inbox to wake, "
        "so the forwarder resent a status the server had already stored"
    )
    # A parent bound to a runner may still get its inbox, so its child's relay stays refused.
    assert control_relays >= 2, (control_relays, control_statuses)
    assert [s for s in control_statuses if s >= 500] == [503] * control_relays, control_statuses

    # A parent that starts later still finds the child's result in its inbox.
    bind_session_runner(client.patch, stack.base_url, parent_id, stack.runner_id)
    _wait_for(
        lambda: _WAKE_NOTICE in _items_blob(client, parent_id),
        description="the parent's wake notice for the worker's result",
        deadline=deadline,
    )
    assert "finished (completed)" in _items_blob(client, parent_id)
    print("OBSERVED the parent, started later, got the worker's result in its inbox")
