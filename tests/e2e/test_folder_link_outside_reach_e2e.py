"""E2E: a folder the runner refuses to list reaches the user as that refusal, not a 502.

A workspace often holds links to folders its sandbox doesn't grant, such as Bazel's
``bazel-out``. The runner answers a listing of such a link with a typed 4xx: the owner,
whose listings may follow outward links, gets ``path_unreachable``, and a collaborator,
whose listings may not, gets ``invalid_path``. The server's runner proxy used to turn
every such answer into 502 "Bad Gateway". A collaborator must not learn where the link
points.

Real server, real host, the runner the host launches for a host-bound session, a
confined ``linux_bwrap`` sandbox and real directories, as two identities.
"""

from __future__ import annotations

import os
import shutil
import sys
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

pytestmark = pytest.mark.skipif(
    not (sys.platform.startswith("linux") and shutil.which("bwrap")),
    reason="needs the linux_bwrap sandbox",
)
# The relay is in the server, and this test starts its own, so that is the one it gates on.
_MIN_SERVER_VERSION = "0.26.0"

_REPO_ROOT = Path(__file__).resolve().parents[2]
# omnigent/server/auth.py LEVEL_EDIT, mirrored so a renumbering trips this test. Browsing a
# shared workspace takes edit access unless the owner enables file sharing.
_LEVEL_EDIT = 2
_COLLABORATOR = "collaborator@example.test"


@dataclass
class _LinkedWorkspace:
    owner: httpx.Client
    collaborator: httpx.Client
    session_id: str
    root: Path


def _listing(client: httpx.Client, session_id: str, folder: str) -> httpx.Response:
    """List *folder* as the Files tree does when it is expanded."""
    return client.get(
        f"/v1/sessions/{session_id}/resources/environments/default/filesystem/{folder}",
        params={"order": "asc", "limit": "1000"},
    )


@pytest.fixture(scope="module")
def linked_workspace(
    tmp_path_factory: pytest.TempPathFactory, mock_llm_server_url: str
) -> Iterator[_LinkedWorkspace]:
    """A host-bound session whose workspace links ``bazel-out`` to an ungranted folder."""
    root = tmp_path_factory.mktemp("folder_link")
    workspace = root / "workspace"
    (workspace / "src").mkdir(parents=True)
    (workspace / "src" / "main.py").write_text("print('hi')\n")
    outside = root / "bazel-cache" / "execroot"
    (outside / "bin").mkdir(parents=True)
    (workspace / "bazel-out").symlink_to(outside, target_is_directory=True)

    # The helper imports this checkout with this interpreter; the link's target stays ungranted.
    interpreter = {sys.prefix, sys.base_prefix, os.path.realpath(sys.prefix)}
    spec = {
        "name": "folder-links",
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
        "os_env": {
            "type": "caller_process",
            "cwd": ".",
            "sandbox": {
                "type": "linux_bwrap",
                "read_paths": sorted({str(_REPO_ROOT), *interpreter}),
            },
        },
    }
    env = {
        "OPENAI_API_KEY": "mock-key",
        "OPENAI_BASE_URL": f"{mock_llm_server_url}/v1",
        "OMNIGENT_SKIP_ONBOARD": "1",
        "OMNIGENT_NO_UPDATE_CHECK": "1",
    }
    with (
        server_runner(root / "stack", workspace=workspace, server_env=env) as stack,
        # Headerless requests are the local owner, who runs the host; a header names another user.
        httpx.Client(base_url=stack.base_url, timeout=60, trust_env=False) as owner,
        httpx.Client(
            base_url=stack.base_url,
            timeout=60,
            trust_env=False,
            headers={"X-Forwarded-Email": _COLLABORATOR},
        ) as collaborator,
    ):
        version = resolve_server_version(stack.base_url)
        if not meets_min_server_version(version, _MIN_SERVER_VERSION):
            pytest.skip(f"requires server >= {_MIN_SERVER_VERSION}; running {version}")
        stack.start_host(env=env, cwd=workspace)
        # A trusted fixture agent, because the sandbox grants here are host paths.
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
        listed = _listing(owner, session_id, "")
        assert listed.status_code == 200, listed.text
        assert {"src", "bazel-out"} <= {entry["name"] for entry in listed.json()["data"]}

        owner.put(
            f"/v1/sessions/{session_id}/permissions",
            json={"user_id": _COLLABORATOR, "level": _LEVEL_EDIT},
        ).raise_for_status()
        granted = _listing(collaborator, session_id, "src")
        assert granted.status_code == 200, granted.text  # the grant works
        yield _LinkedWorkspace(
            owner=owner, collaborator=collaborator, session_id=session_id, root=root
        )


def test_owner_listing_a_link_outside_the_sandbox_answers_its_reason(
    linked_workspace: _LinkedWorkspace,
) -> None:
    """The owner may follow the link, but the sandbox grants nothing where it points."""
    refused = _listing(linked_workspace.owner, linked_workspace.session_id, "bazel-out")
    assert refused.status_code == 403, refused.text
    assert "outside this session's reach" in refused.text


def test_collaborator_listing_a_link_outside_the_workspace_hides_its_target(
    linked_workspace: _LinkedWorkspace,
) -> None:
    """A collaborator learns that the folder can't be opened, not where it points."""
    hidden = _listing(linked_workspace.collaborator, linked_workspace.session_id, "bazel-out")
    assert hidden.status_code == 400, hidden.text
    for host_detail in (str(linked_workspace.root), "bazel-cache", "execroot", str(Path.home())):
        assert host_detail not in hidden.text, hidden.text
