"""E2E: a file write or edit whose body isn't a JSON object is refused and leaves the file alone.

Writing a workspace file takes a JSON object such as ``{"content": ...}``, and an edit
takes ``{"old_text": ..., "new_text": ...}``. The server refuses any other body with a 400
before it reaches the runner: an empty or non-JSON body, or JSON that isn't an object
(``null`` would otherwise be read as an empty write and empty the file).

Real server, real host, the runner the host launches for a host-bound session, and a
real workspace file.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest
import yaml

from tests._helpers.compat import meets_min_server_version, resolve_server_version
from tests._helpers.operator_agents import operator_agent_store, post_operator_session
from tests._helpers.polling import poll_until
from tests._helpers.server_runner import server_runner
from tests._helpers.session import bundle_files

# The check is in the server, and this test starts its own, so that is the one it gates on.
_MIN_SERVER_VERSION = "0.26.0"
_ORIGINAL = "hello\n"


@dataclass
class _WorkspaceFile:
    base_url: str
    url: str
    path: Path


@pytest.fixture(scope="module")
def workspace_file(
    tmp_path_factory: pytest.TempPathFactory, mock_llm_server_url: str
) -> Iterator[_WorkspaceFile]:
    """A host-bound session whose workspace holds ``notes.txt``."""
    root = tmp_path_factory.mktemp("file_body")
    workspace = root / "workspace"
    workspace.mkdir()
    spec = {
        "name": "file-body",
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
        "os_env": {"type": "caller_process", "cwd": ".", "sandbox": {"type": "none"}},
    }
    env = {
        "OPENAI_API_KEY": "mock-key",
        "OPENAI_BASE_URL": f"{mock_llm_server_url}/v1",
        "OMNIGENT_SKIP_ONBOARD": "1",
        "OMNIGENT_NO_UPDATE_CHECK": "1",
    }
    with (
        server_runner(root / "stack", workspace=workspace, server_env=env) as stack,
        # Headerless requests are the local owner, who runs the host.
        httpx.Client(base_url=stack.base_url, timeout=60, trust_env=False) as owner,
    ):
        version = resolve_server_version(stack.base_url)
        if not meets_min_server_version(version, _MIN_SERVER_VERSION):
            pytest.skip(f"requires server >= {_MIN_SERVER_VERSION}; running {version}")
        stack.start_host(env=env, cwd=workspace)
        with operator_agent_store(stack.base_url, stack.database_uri, stack.artifact_location):
            created = post_operator_session(
                owner.post,
                "/v1/sessions",
                bundle_files({"agent.yaml": yaml.safe_dump(spec).encode()}),
                metadata={"host_id": stack.host_id, "workspace": str(workspace)},
            )
        assert created.status_code in (200, 201), created.text
        session_id = created.json()["session_id"]

        # The owner's shell call wakes the runner the host launches; it answers once connected.
        shell = f"/v1/sessions/{session_id}/resources/environments/default/shell"
        poll_until(
            lambda: owner.post(shell, json={"command": "echo ready"}).status_code == 200,
            timeout_s=120,
        )
        yield _WorkspaceFile(
            base_url=stack.base_url,
            url=f"/v1/sessions/{session_id}/resources/environments/default/filesystem/notes.txt",
            path=workspace / "notes.txt",
        )


def _send(workspace_file: _WorkspaceFile, method: str, **request: object) -> httpx.Response:
    """Send one request on its own connection, as an independent client would."""
    with httpx.Client(base_url=workspace_file.base_url, timeout=60, trust_env=False) as client:
        return client.request(method, workspace_file.url, **request)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("method", "body"),
    [
        ("PUT", b""),
        ("PUT", b"not json"),
        ("PUT", b"null"),
        ("PATCH", b""),
        ("PATCH", b"not json"),
        ("PATCH", b'"text"'),
    ],
    ids=["put-empty", "put-not-json", "put-null", "patch-empty", "patch-not-json", "patch-string"],
)
def test_file_write_or_edit_whose_body_is_not_a_json_object_is_refused(
    workspace_file: _WorkspaceFile, method: str, body: bytes
) -> None:
    """The request gets a 400 that says why, and the file keeps its content."""
    workspace_file.path.write_text(_ORIGINAL)

    refused = _send(
        workspace_file, method, content=body, headers={"content-type": "application/json"}
    )

    assert refused.status_code == 400, refused.text
    assert refused.json()["detail"].startswith("Request body must be a JSON object"), refused.text
    assert workspace_file.path.read_text() == _ORIGINAL


@pytest.mark.parametrize(
    ("method", "body", "content_after"),
    [
        ("PUT", {"content": "replaced\n"}, "replaced\n"),
        ("PATCH", {"old_text": "hello", "new_text": "bye"}, "bye\n"),
    ],
    ids=["put", "patch"],
)
def test_file_write_and_edit_with_a_json_object_still_apply(
    workspace_file: _WorkspaceFile, method: str, body: dict[str, str], content_after: str
) -> None:
    """An object body is written or applied through the runner as before."""
    workspace_file.path.write_text(_ORIGINAL)

    applied = _send(workspace_file, method, json=body)

    assert applied.status_code == 200, applied.text
    assert workspace_file.path.read_text() == content_after
