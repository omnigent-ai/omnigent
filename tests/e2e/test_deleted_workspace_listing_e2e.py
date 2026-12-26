"""E2E: listing a session whose workspace folder was deleted answers 404, not a 5xx.

The Files panel lists the workspace root and its changed files. When the user deletes the
folder the session works in, those listings can never succeed again. A 502 tells the web
UI's transient-read recovery to keep retrying a gateway outage; a 404 tells it to stop.

Real server, real host, and the runner the host launches for a host-bound session.
"""

from __future__ import annotations

import shutil
import subprocess
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest
import yaml

from tests._helpers.polling import poll_until
from tests._helpers.server_runner import server_runner
from tests._helpers.session import bundle_files, post_session_bundle


@dataclass
class _Session:
    client: httpx.Client
    session_id: str
    workspace: Path


def _env_url(session_id: str, route: str) -> str:
    return f"/v1/sessions/{session_id}/resources/environments/default/{route}"


@pytest.fixture(
    params=[
        pytest.param(("git", True), id="git-live-runner"),
        pytest.param(("plain", True), id="plain-live-runner"),
        pytest.param(("git", False), id="git-host-served"),
        pytest.param(("plain", False), id="plain-host-served"),
    ]
)
def host_session(
    request: pytest.FixtureRequest,
    tmp_path_factory: pytest.TempPathFactory,
    mock_llm_server_url: str,
) -> Iterator[_Session]:
    """A host-bound session on a real (git or plain) workspace.

    With a live runner the runner serves the reads; without one the server serves them
    from the workspace over the host tunnel, which is what a Files panel sees once the
    agent goes idle.
    """
    kind, live_runner = request.param
    root = tmp_path_factory.mktemp("deleted_ws")
    workspace = root / "workspace"
    (workspace / "src").mkdir(parents=True)
    (workspace / "src" / "main.py").write_text("print('hi')\n")
    if kind == "git":
        git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.test"]
        subprocess.run([*git, "init", "-q"], cwd=workspace, check=True)
        subprocess.run([*git, "add", "-A"], cwd=workspace, check=True)
        subprocess.run([*git, "commit", "-qm", "init"], cwd=workspace, check=True)

    spec = {
        "name": "deleted-workspace",
        "prompt": "Reply briefly.",
        "executor": {
            "harness": "openai-agents",
            "model": "gpt-4o",
            "auth": {
                "type": "api_key",
                "api_key": "mock-key",
                "base_url": f"{mock_llm_server_url}/v1",
            },
        },
        "os_env": {"type": "caller_process", "cwd": "."},
    }
    env = {
        "OPENAI_API_KEY": "mock-key",
        "OPENAI_BASE_URL": f"{mock_llm_server_url}/v1",
        "OMNIGENT_SKIP_ONBOARD": "1",
        "OMNIGENT_NO_UPDATE_CHECK": "1",
    }
    # The host stays outside the workspace so deleting it does not pull its cwd away.
    with (
        server_runner(root / "stack", workspace=workspace, server_env=env) as stack,
        httpx.Client(base_url=stack.base_url, timeout=60, trust_env=False) as client,
    ):
        stack.start_host(env=env, cwd=root)
        created = post_session_bundle(
            client.post,
            "/v1/sessions",
            bundle_files({"agent.yaml": yaml.safe_dump(spec).encode()}),
            metadata={"host_id": stack.host_id, "workspace": str(workspace)},
        )
        assert created.status_code in (200, 201), created.text
        session_id = created.json()["session_id"]

        if live_runner:
            # A shell call wakes the runner the host launches; it answers once connected.
            shell = _env_url(session_id, "shell")
            poll_until(
                lambda: client.post(shell, json={"command": "echo ready"}).status_code == 200,
                timeout_s=120,
            )
        yield _Session(client=client, session_id=session_id, workspace=workspace)


def test_deleted_workspace_listings_answer_not_found(host_session: _Session) -> None:
    """Root listing and changed files answer 404 once the workspace folder is gone."""
    client, sid = host_session.client, host_session.session_id
    listing = _env_url(sid, "filesystem")
    changes = _env_url(sid, "changes")
    params = {"order": "asc", "limit": "1000"}

    before = client.get(listing, params=params)
    assert before.status_code == 200, before.text
    assert "src" in {entry["name"] for entry in before.json()["data"]}
    assert client.get(changes).status_code == 200

    shutil.rmtree(host_session.workspace)

    gone = {"filesystem": client.get(listing, params=params), "changes": client.get(changes)}
    statuses = {route: resp.status_code for route, resp in gone.items()}
    bodies = {route: resp.text for route, resp in gone.items()}
    assert statuses == {"filesystem": 404, "changes": 404}, f"{statuses} {bodies}"
