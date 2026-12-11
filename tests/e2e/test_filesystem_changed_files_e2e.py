"""E2E tests for the session filesystem resources API.

Tests exercise the unified filesystem endpoints under
``/v1/sessions/{id}/resources/environments/{env_id}/filesystem``
that replaced the legacy ``/filesystem/changes`` and
``/filesystem/file-content`` routes (see
``designs/UI_SESSION_RESOURCES_MIGRATION.md`` §F1).

**No-LLM tests** (no LLM inference calls; ``--llm-api-key`` still
required to start the server):

- ``test_filesystem_listing_shape``: uploads the workspace-writer
  bundle as a session-scoped agent (no inference), binds the live
  runner, and verifies that the root directory listing has the
  correct envelope and per-entry fields.

- ``test_filesystem_user_write_put_round_trip``: exercises the
  user-facing ``PUT .../filesystem/{path}`` endpoint that the web
  editor's auto-save calls — write a new file, read it back, then
  overwrite it and read back again. No inference; distinct from the
  agent ``sys_os_write`` path.

**Mock-LLM tests** (driven by the mock LLM server, no real LLM
needed):

- ``test_filesystem_changes_appear_after_agent_write``: creates a
  bound session from the workspace-writer bundle, asks it to write a
  uniquely-named file via a mock ``sys_os_write`` tool call, then
  asserts it surfaces in the directory listing with a non-null
  ``status`` and that its content is readable via the file endpoint.

- ``test_diff_endpoint_shows_git_diff_for_modified_file``: asks the
  agent to overwrite an existing tracked file via a mock
  ``sys_os_write`` tool call, then asserts the diff endpoint returns
  the correct ``before`` (git HEAD) and ``after`` (modified) content.

Usage::

    pytest tests/e2e/test_filesystem_changed_files_e2e.py -v
"""

from __future__ import annotations

import json
import os
import subprocess
import time
import uuid
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
import yaml

from tests._helpers.live_server import terminate_process
from tests._helpers.polling import poll_until
from tests._helpers.server_runner import ServerRunner, server_runner
from tests._helpers.session import bind_session_runner, bundle_files, post_session_bundle
from tests.e2e.conftest import (
    build_agent_bundle,
    configure_mock_llm,
    reset_mock_llm,
)
from tests.e2e.helpers import HEALTH_TIMEOUT_S, POLL_INTERVAL_S

_REPO_ROOT = Path(__file__).resolve().parents[2]
_WORKSPACE_WRITER_DIR = _REPO_ROOT / "tests" / "resources" / "agents" / "workspace-file-writer"

# The default environment ID used by all runner resource endpoints.
_DEFAULT_ENV = "default"


# ── Helpers ───────────────────────────────────────────────────────────────────


def _fs_root_url(session_id: str) -> str:
    """Build the root filesystem listing URL for a session.

    :param session_id: Session/conversation identifier.
    :returns: URL string for ``GET .../filesystem``.
    """
    return f"/v1/sessions/{session_id}/resources/environments/{_DEFAULT_ENV}/filesystem"


def _fs_changes_url(session_id: str) -> str:
    """Build the filesystem changes URL for a session.

    :param session_id: Session/conversation identifier.
    :returns: URL string for ``GET .../changes``.
    """
    return f"/v1/sessions/{session_id}/resources/environments/{_DEFAULT_ENV}/changes"


def _fs_file_url(session_id: str, path: str) -> str:
    """Build a file or subdirectory URL for a session filesystem.

    :param session_id: Session/conversation identifier.
    :param path: Path relative to the environment root.
    :returns: URL string for ``GET .../filesystem/{path}``.
    """
    return f"/v1/sessions/{session_id}/resources/environments/{_DEFAULT_ENV}/filesystem/{path}"


def _poll_until_session_idle(
    client: httpx.Client,
    session_id: str,
    timeout: float = 120,
) -> dict:
    """Poll GET /v1/sessions/{id} until the session leaves the running state.

    ``"idle"`` means the agent loop finished successfully; ``"failed"``
    is a terminal error.

    :param client: HTTP client pointed at the live server.
    :param session_id: The session to poll.
    :param timeout: Maximum seconds to wait before raising.
    :returns: The terminal session snapshot dict.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        resp = client.get(f"/v1/sessions/{session_id}")
        resp.raise_for_status()
        body = resp.json()
        if body["status"] in ("idle", "failed"):
            return body
        time.sleep(POLL_INTERVAL_S)
    raise AssertionError(f"Session {session_id!r} did not reach terminal state within {timeout}s")


def _create_bound_session(
    client: httpx.Client,
    *,
    live_runner_id: str,
    databricks_workspace_host: str | None,
    initial_text: str | None = None,
    mock_llm_server_url: str | None = None,
) -> str:
    """
    Create a session-scoped workspace-writer agent and bind the runner.

    :param client: HTTP client pointed at the live server.
    :param live_runner_id: Runner id registered by the live server,
        e.g. ``"runner_abc123"``.
    :param databricks_workspace_host: Workspace host URL when the
        test suite routes LLM calls through Databricks model serving.
    :param initial_text: Optional first user message to enqueue
        after binding.
    :param mock_llm_server_url: Mock LLM server URL. When set, injects
        mock auth into the agent bundle so the executor hits the mock
        server instead of a real LLM.
    :returns: The created session id.
    """
    if mock_llm_server_url is not None:
        bundle = _build_mock_workspace_writer_bundle(mock_llm_server_url)
    else:
        bundle = build_agent_bundle(
            _WORKSPACE_WRITER_DIR,
            rewrite_model_for_databricks=databricks_workspace_host is not None,
        )
    create_resp = post_session_bundle(client.post, "/v1/sessions", bundle)
    create_resp.raise_for_status()
    session_id: str = create_resp.json()["session_id"]

    bind_session_runner(client.patch, "", session_id, live_runner_id)

    if initial_text is not None:
        event_resp = client.post(
            f"/v1/sessions/{session_id}/events",
            json={
                "type": "message",
                "data": {
                    "role": "user",
                    "content": [{"type": "input_text", "text": initial_text}],
                },
            },
        )
        event_resp.raise_for_status()

    return session_id


def _build_mock_workspace_writer_bundle(mock_llm_server_url: str) -> bytes:
    """Read the on-disk workspace-file-writer YAML, inject mock auth, tarball.

    :param mock_llm_server_url: Mock LLM server base URL.
    :returns: Gzipped tarball bytes ready for upload.
    """
    yaml_path = _WORKSPACE_WRITER_DIR / "workspace-file-writer.yaml"
    spec = yaml.safe_load(yaml_path.read_text())
    spec.setdefault("executor", {})["auth"] = {
        "type": "api_key",
        "api_key": "mock-key",
        "base_url": f"{mock_llm_server_url}/v1",
    }
    patched = yaml.dump(spec, sort_keys=False).encode()
    return bundle_files({"./workspace-file-writer.yaml": patched})


# ── Workspace-rooted server+runner (for the agent-write tests) ─────────────────
#
# The shared ``live_server`` fixture spawns its runner with no
# ``OMNIGENT_RUNNER_WORKSPACE``. That leaves the runner with no filesystem
# registry (so ``GET .../changes`` is always empty) AND resolves the agent's
# ``sys_os_write`` cwd to a throwaway ``/tmp`` dir (so writes never land where a
# watcher could see them) — see ``_effective_runner_os_env_spec`` and
# ``_resolve_session_fs_registry`` in ``omnigent/runner/app.py``. The agent-write
# tests below need both pointed at a real workspace, so they use a dedicated
# server+runner pair rooted at an isolated, throwaway **git** workspace (a git
# tree so the diff test's ``git show HEAD`` baseline works and new files surface
# as ``"created"``). We deliberately do NOT root at the live repo checkout
# (writes would pollute the working tree and ``git show HEAD`` would be
# non-deterministic against a dirty tree) and we do NOT repoint the shared
# ``live_server`` (~50 other e2e modules depend on its current no-workspace
# behavior).

# A tracked file seeded into the workspace's initial commit; the diff test
# overwrites it and checks the diff endpoint's ``before`` against this content.
_SEED_TRACKED_FILE = "tracked.md"
_SEED_TRACKED_CONTENT = "# seed file\n\noriginal committed content\n"


@pytest.fixture(scope="module")
def fs_workspace(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """An isolated, throwaway git workspace for the agent-write tests.

    Initializes a real git repo (so ``create_filesystem_registry`` returns a
    :class:`GitFilesystemRegistry` and ``git show HEAD`` resolves a baseline)
    and seeds one tracked file in an initial commit. Lives under the pytest
    tmp root, so writes never touch the live checkout and the tree is always
    clean at the start of the module.

    :param tmp_path_factory: pytest temp path factory.
    :returns: Path to the initialized git workspace.
    """
    ws = tmp_path_factory.mktemp("e2e_fs_workspace")
    (ws / _SEED_TRACKED_FILE).write_text(_SEED_TRACKED_CONTENT, encoding="utf-8")
    # Inline identity (``-c``) so the commit does not depend on the dev's or
    # CI runner's global git config.
    subprocess.run(["git", "init", "-q"], cwd=str(ws), check=True)
    subprocess.run(["git", "add", "-A"], cwd=str(ws), check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.email=e2e@omnigent.test",
            "-c",
            "user.name=omnigent-e2e",
            "commit",
            "-q",
            "-m",
            "seed",
        ],
        cwd=str(ws),
        check=True,
    )
    return ws


@pytest.fixture(scope="module")
def fs_ws_stack(
    llm_api_key: str,
    mock_llm_server_url: str,
    tmp_path_factory: pytest.TempPathFactory,
    fs_workspace: Path,
) -> Iterator[ServerRunner]:
    """Run both processes in the workspace observed by the filesystem registry."""
    env = {
        "OPENAI_API_KEY": llm_api_key,
        "OPENAI_BASE_URL": f"{mock_llm_server_url}/v1",
        "OMNIGENT_SKIP_ONBOARD": "1",
        "OMNIGENT_NO_UPDATE_CHECK": "1",
    }
    with server_runner(
        tmp_path_factory.mktemp("fs_ws_stack"),
        workspace=fs_workspace,
        server_cwd=fs_workspace,
        server_env=env,
        health_timeout=HEALTH_TIMEOUT_S,
        poll_interval=POLL_INTERVAL_S,
        wait_ready=False,
    ) as stack:
        stack.start_runner(cwd=fs_workspace, env=env)
        yield stack


@pytest.fixture(scope="module")
def fs_ws_runner_id(fs_ws_stack: ServerRunner) -> str:
    return fs_ws_stack.runner_id


@pytest.fixture(scope="module")
def fs_ws_server(fs_ws_stack: ServerRunner) -> str:
    return fs_ws_stack.base_url


@pytest.fixture(scope="module")
def fs_ws_client(fs_ws_server: str) -> Iterator[httpx.Client]:
    """HTTP client pointed at the workspace-rooted server.

    :param fs_ws_server: Base URL from :func:`fs_ws_server`.
    :returns: Configured ``httpx.Client``.
    """
    with httpx.Client(base_url=fs_ws_server, timeout=60.0) as client:
        yield client


# ── No-LLM tests ──────────────────────────────────────────────────────────────


def test_filesystem_listing_shape(
    http_client: httpx.Client,
    live_runner_id: str,
    databricks_workspace_host: str | None,
) -> None:
    """GET .../filesystem returns a well-formed list envelope.

    Creates a real session (no initial items, so no LLM call) and calls
    the root directory listing to verify the response has the correct
    envelope shape and that every entry carries the required fields.

    A fresh session directory may be empty; the test verifies the shape
    regardless of whether data is present.

    :param http_client: HTTP client pointed at the live server.
    :param live_runner_id: Runner id registered by the live server.
    :param databricks_workspace_host: Workspace host URL when the
        test suite routes LLM calls through Databricks model serving.
    """
    session_id = _create_bound_session(
        http_client,
        live_runner_id=live_runner_id,
        databricks_workspace_host=databricks_workspace_host,
    )

    resp = http_client.get(_fs_root_url(session_id))
    resp.raise_for_status()
    body = resp.json()

    assert body["object"] == "list", f"Expected object='list', got {body.get('object')!r}"
    assert isinstance(body["data"], list), f"data must be a list, got {type(body.get('data'))}"
    assert "has_more" in body, "Response must include has_more pagination field"

    for entry in body["data"]:
        assert "id" in entry and "name" in entry and "type" in entry, (
            f"Entry missing required fields: {entry}"
        )


@pytest.mark.min_server_version("0.13.0")
@pytest.mark.min_runner_version("0.13.0")
def test_filesystem_download_returns_complete_file_past_read_cap(
    http_client: httpx.Client,
    live_runner_id: str,
    databricks_workspace_host: str | None,
) -> None:
    """``?download=true`` streams a file larger than the read cap intact.

    The runner runs on this machine, so the workspace root the listing
    reports is writable here: drop a file one byte over the cap into it,
    confirm the viewer read truncates it, then download it through the
    server (and the runner tunnel) and compare every byte.

    :param http_client: HTTP client pointed at the live server.
    :param live_runner_id: Runner id registered by the live server.
    :param databricks_workspace_host: Workspace host URL when the
        test suite routes LLM calls through Databricks model serving.
    """
    from omnigent.runner.environment_filesystem import _MAX_READ_BYTES

    session_id = _create_bound_session(
        http_client,
        live_runner_id=live_runner_id,
        databricks_workspace_host=databricks_workspace_host,
    )
    listing = http_client.get(_fs_root_url(session_id))
    listing.raise_for_status()
    payload = os.urandom(_MAX_READ_BYTES + 1)
    (Path(listing.json()["base"]) / "big.bin").write_bytes(payload)

    read = http_client.get(_fs_file_url(session_id, "big.bin"))
    read.raise_for_status()
    assert read.json()["truncated"] is True

    resp = http_client.get(_fs_file_url(session_id, "big.bin"), params={"download": "true"})
    resp.raise_for_status()
    assert resp.headers["content-disposition"] == 'attachment; filename="big.bin"'
    assert resp.headers["content-length"] == str(len(payload))
    assert resp.content == payload


def test_filesystem_user_write_put_round_trip(
    http_client: httpx.Client,
    live_runner_id: str,
    databricks_workspace_host: str | None,
) -> None:
    """User PUT write round-trips: create -> read-back -> overwrite -> read-back.

    Exercises the exact endpoint the web editor's auto-save calls
    (``PUT .../filesystem/{path}`` with ``{content, encoding}``), which is a
    different code path from the agent ``sys_os_write`` flow covered by the
    other tests in this module. No inference is involved. The file is written
    into the session's sandboxed environment root (an ephemeral per-session
    directory), so no repo-tree cleanup is needed.

    Steps:
    1. PUT a brand-new file -> ``write_result`` reports ``created=True`` and
       the UTF-8 byte length of the payload.
    2. GET the file -> content matches exactly (proves the bytes were
       persisted and read back from disk, not echoed from the request).
    3. PUT again with new content -> ``created=False`` (overwrite detected,
       the auto-save re-write case) and the new byte count.
    4. GET -> content reflects the overwrite.

    :param http_client: HTTP client pointed at the live server.
    :param live_runner_id: Runner id registered by the live server.
    :param databricks_workspace_host: Workspace host URL when the
        test suite routes LLM calls through Databricks model serving.
    """
    # UUID suffix so parallel workers don't collide on the same path.
    filename = f"e2e_user_write_{uuid.uuid4().hex[:8]}.md"
    initial = "# Auto-save round-trip\n\nfirst write\n"
    modified = "# Auto-save round-trip\n\nsecond write (overwritten)\n"

    session_id = _create_bound_session(
        http_client,
        live_runner_id=live_runner_id,
        databricks_workspace_host=databricks_workspace_host,
    )

    # 1. Write a brand-new file via the user-facing PUT endpoint.
    put_resp = http_client.put(
        _fs_file_url(session_id, filename),
        json={"content": initial, "encoding": "utf-8"},
    )
    assert put_resp.status_code == 200, f"PUT write failed: {put_resp.status_code} {put_resp.text}"
    result = put_resp.json()
    assert result["object"] == "session.environment.filesystem.write_result", (
        f"Wrong write-result envelope: {result.get('object')!r}"
    )
    # created=True proves the file did not exist before this write.
    assert result["created"] is True, (
        f"Expected created=True for a new file, got {result.get('created')!r}"
    )
    assert result["operation"] == "write", (
        f"Expected operation 'write', got {result.get('operation')!r}"
    )
    # A mismatch here means the server truncated or re-encoded the body
    # instead of writing the exact bytes the editor sent.
    assert result["bytes_written"] == len(initial.encode("utf-8")), (
        f"bytes_written {result.get('bytes_written')} != "
        f"{len(initial.encode('utf-8'))} (UTF-8 payload length)"
    )

    # 2. Read it back — content must match exactly, byte for byte.
    get_resp = http_client.get(_fs_file_url(session_id, filename))
    get_resp.raise_for_status()
    body = get_resp.json()
    assert body.get("content") == initial, (
        f"Read-back content mismatch.\n  expected: {initial!r}\n  got: {body.get('content')!r}"
    )

    # 3. Overwrite the same path with new content (the auto-save re-write).
    put2 = http_client.put(
        _fs_file_url(session_id, filename),
        json={"content": modified, "encoding": "utf-8"},
    )
    assert put2.status_code == 200, f"Overwrite PUT failed: {put2.status_code} {put2.text}"
    result2 = put2.json()
    # created=False proves the endpoint detected the existing file —
    # an overwrite, not a create. If True, the write target resolved to
    # the wrong path or the existence check is broken.
    assert result2["created"] is False, (
        f"Expected created=False on overwrite, got {result2.get('created')!r}"
    )
    assert result2["bytes_written"] == len(modified.encode("utf-8")), (
        f"bytes_written {result2.get('bytes_written')} != {len(modified.encode('utf-8'))}"
    )

    # 4. Read-back reflects the overwrite (not the original content).
    get2 = http_client.get(_fs_file_url(session_id, filename))
    get2.raise_for_status()
    assert get2.json().get("content") == modified, (
        "Read-back after overwrite did not reflect the new content — the "
        "second write did not replace the file on disk."
    )


# ── Mock-LLM tests ───────────────────────────────────────────────────────────


def test_filesystem_changes_appear_after_agent_write(
    fs_ws_client: httpx.Client,
    fs_ws_runner_id: str,
    databricks_workspace_host: str | None,
    mock_llm_server_url: str,
) -> None:
    """Agent write surfaces in the directory listing with a non-null status.

    Full round-trip verification via the resources API:
    1. Configure the mock LLM to return a ``sys_os_write`` tool call
       followed by a text confirmation.
    2. Ask the agent to write a uniquely-named file via POST /v1/sessions.
    3. Extract the session_id from the response.
    4. Poll GET .../changes until the written file appears.
    5. Assert the file entry has ``status`` in (``"created"``).
    6. Assert the file content is readable via the file endpoint.

    Failure modes this catches:
    - Watchdog observer not started (lifespan wiring bug) -> listing
      never shows the file with a non-null status.
    - File written outside the watched CWD -> path never appears in events.
    - ``_ensure_session_registered`` failing silently -> incorrect start
      boundary causes the file to be invisible.

    Uses the isolated git-workspace server+runner (``fs_ws_*``) rather than the
    shared ``live_server``: the runner needs ``OMNIGENT_RUNNER_WORKSPACE`` set so
    it builds a filesystem registry and resolves ``sys_os_write`` into the
    watched tree (see the fixtures above). The agent writes into the throwaway
    workspace, so no repo-tree cleanup is needed.

    :param fs_ws_client: HTTP client pointed at the workspace-rooted server.
    :param fs_ws_runner_id: Runner id for the workspace-rooted runner.
    :param databricks_workspace_host: Workspace host URL when the
        test suite routes LLM calls through Databricks model serving.
    :param mock_llm_server_url: Mock LLM server URL.
    """
    # Use a UUID suffix so parallel test runs don't collide.
    filename = f"e2e_workspace_test_{uuid.uuid4().hex[:8]}.md"
    file_content = "Hello from the workspace e2e test"

    reset_mock_llm(mock_llm_server_url)
    configure_mock_llm(
        mock_llm_server_url,
        [
            {
                "tool_calls": [
                    {
                        "call_id": "call_write_fs",
                        "name": "sys_os_write",
                        "arguments": json.dumps({"path": filename, "content": file_content}),
                    },
                ],
            },
            {"text": "File created successfully."},
        ],
        key="default",
    )

    session_id = _create_bound_session(
        fs_ws_client,
        live_runner_id=fs_ws_runner_id,
        databricks_workspace_host=databricks_workspace_host,
        initial_text=(
            f"Write a file named '{filename}' containing exactly: "
            f"'{file_content}'. Use sys_os_write."
        ),
        mock_llm_server_url=mock_llm_server_url,
    )

    terminal = _poll_until_session_idle(fs_ws_client, session_id, timeout=120)
    assert terminal["status"] == "idle", (
        f"Agent turn failed with status {terminal['status']!r}. "
        "The workspace-file-writer agent did not complete successfully."
    )

    # Poll the changes endpoint until the written file appears.
    # The watchdog observer may have a brief delay before delivering the event.
    deadline = time.monotonic() + 15
    found_entry: dict | None = None
    found_names: list[str] = []
    while time.monotonic() < deadline:
        changes_resp = fs_ws_client.get(_fs_changes_url(session_id))
        changes_resp.raise_for_status()
        entries = changes_resp.json()["data"]
        found_names = [e["name"] for e in entries]
        for entry in entries:
            if entry["name"] == filename:
                found_entry = entry
                break
        if found_entry is not None:
            break
        time.sleep(POLL_INTERVAL_S)

    assert found_entry is not None, (
        f"'{filename}' did not appear in the changes listing within 15s. "
        f"Files found: {found_names}. "
        "Likely cause: watchdog observer not started, or the session start time "
        "boundary excluded the write event."
    )
    # Status must be one of the full-word values from the F1 migration.
    assert found_entry["status"] == "created", (
        f"Expected status 'created', got {found_entry['status']!r}"
    )

    # Verify the file content is readable via the file endpoint.
    content_resp = fs_ws_client.get(_fs_file_url(session_id, filename))
    content_resp.raise_for_status()
    content_body = content_resp.json()

    assert content_body.get("object") == "session.environment.filesystem.file_content", (
        f"Wrong object type in file content response: {content_body.get('object')!r}"
    )
    # content_type must be present.
    assert content_body.get("content_type") is not None, (
        "content_type must be present in file content response (migration work item #5)"
    )
    # The content must match what the agent was asked to write.
    assert file_content in content_body.get("content", ""), (
        f"File content mismatch. Expected {file_content!r} in content, "
        f"got: {content_body.get('content', '')[:200]!r}. "
        "Either sys_os_write wrote different content or the file endpoint "
        "is not reading from the correct path."
    )


def _fs_diff_url(session_id: str, path: str) -> str:
    """Build the diff URL for a session filesystem file.

    :param session_id: Session/conversation identifier.
    :param path: Path relative to the environment root.
    :returns: URL string for ``GET .../diff/{path}``.
    """
    return f"/v1/sessions/{session_id}/resources/environments/{_DEFAULT_ENV}/diff/{path}"


def test_diff_endpoint_shows_git_diff_for_modified_file(
    fs_ws_client: httpx.Client,
    fs_ws_runner_id: str,
    fs_workspace: Path,
    databricks_workspace_host: str | None,
    mock_llm_server_url: str,
) -> None:
    """The diff endpoint returns the git HEAD content as ``before`` and the modified
    content as ``after`` for a file that exists in the git repo.

    Verifies the full round-trip from agent write -> diff endpoint -> git baseline:

    1. Configure the mock LLM to return a ``sys_os_write`` tool call that
       overwrites an existing tracked file.
    2. Poll the changes endpoint until the file appears as ``"modified"``.
    3. Call ``GET .../diff/{path}`` and assert:
       - ``before`` equals the committed content from ``git show HEAD:<path>``.
       - ``after`` equals the modified content the agent wrote.

    Failure modes this catches:
    - ``get_baseline`` not wired into the diff endpoint -> ``before`` is ``None``
      when it should have content.
    - ``git show HEAD:<path>`` path construction wrong -> ``before`` is ``None``.
    - ``after`` read path broken -> ``after`` is ``None`` or wrong content.

    Uses the isolated git-workspace server+runner (``fs_ws_*``): the agent
    overwrites the seed file tracked in that throwaway workspace's initial
    commit, so the runner's GitFilesystemRegistry watches it and
    ``git show HEAD`` resolves the baseline — without touching the live repo
    checkout (so no restore is needed and the result is deterministic).

    :param fs_ws_client: HTTP client pointed at the workspace-rooted server.
    :param fs_ws_runner_id: Runner id for the workspace-rooted runner.
    :param fs_workspace: The isolated git workspace the runner is rooted at.
    :param databricks_workspace_host: Workspace host URL when the
        test suite routes LLM calls through Databricks model serving.
    :param mock_llm_server_url: Mock LLM server URL.
    """
    # The seed file tracked in the workspace's initial commit (see the
    # fs_workspace fixture). Overwriting it gives the diff endpoint a real
    # git baseline to diff ``after`` against.
    target_rel = _SEED_TRACKED_FILE

    # Capture the committed content from the workspace's own git HEAD so we
    # assert the diff endpoint returns exactly that as ``before``.
    git_head_content = subprocess.check_output(
        ["git", "show", f"HEAD:{target_rel}"],
        cwd=str(fs_workspace),
    ).decode("utf-8", errors="replace")

    modified_content = f"modified by e2e diff test {uuid.uuid4().hex[:8]}"

    reset_mock_llm(mock_llm_server_url)
    configure_mock_llm(
        mock_llm_server_url,
        [
            {
                "tool_calls": [
                    {
                        "call_id": "call_write_diff",
                        "name": "sys_os_write",
                        "arguments": json.dumps({"path": target_rel, "content": modified_content}),
                    },
                ],
            },
            {"text": "File overwritten successfully."},
        ],
        key="default",
    )

    session_id = _create_bound_session(
        fs_ws_client,
        live_runner_id=fs_ws_runner_id,
        databricks_workspace_host=databricks_workspace_host,
        initial_text=(
            f"Overwrite the file '{target_rel}' with exactly this content "
            f"(no trailing newline): '{modified_content}'. Use sys_os_write."
        ),
        mock_llm_server_url=mock_llm_server_url,
    )

    terminal = _poll_until_session_idle(fs_ws_client, session_id, timeout=120)
    assert terminal["status"] == "idle", (
        f"Agent turn failed with status {terminal['status']!r}. "
        "The workspace-file-writer agent did not complete successfully."
    )

    # Poll the changes endpoint until the target file appears as modified.
    deadline = time.monotonic() + 15
    found_entry: dict | None = None
    while time.monotonic() < deadline:
        changes_resp = fs_ws_client.get(_fs_changes_url(session_id))
        changes_resp.raise_for_status()
        for entry in changes_resp.json()["data"]:
            if entry["path"] == target_rel or entry["name"] == target_rel:
                found_entry = entry
                break
        if found_entry is not None:
            break
        time.sleep(POLL_INTERVAL_S)

    assert found_entry is not None, (
        f"'{target_rel}' did not appear in the changes listing within 15s. "
        "The watchdog observer may not have recorded the write event."
    )
    assert found_entry["status"] == "modified", (
        f"Expected status 'modified' for an overwritten tracked file, "
        f"got {found_entry['status']!r}."
    )

    # Call the diff endpoint.
    diff_resp = fs_ws_client.get(_fs_diff_url(session_id, target_rel))
    assert diff_resp.status_code == 200, (
        f"Expected 200 from diff endpoint, got {diff_resp.status_code}. Body: {diff_resp.text}"
    )
    diff_body = diff_resp.json()

    assert diff_body["object"] == "session.environment.filesystem.file_diff", (
        f"Wrong object type: {diff_body.get('object')!r}"
    )
    # ``before`` must equal the content at git HEAD — proves get_baseline
    # is calling ``git show HEAD:<path>`` and returning the correct bytes.
    assert diff_body["before"] == git_head_content, (
        f"before content does not match git HEAD.\n"
        f"  expected: {git_head_content!r}\n"
        f"  got:      {diff_body['before']!r}\n"
        "get_baseline is either not calling git show or returning wrong content."
    )
    # ``after`` must contain the modified content — proves CallerProcessFilesystem
    # is reading the current on-disk state, not the snapshot.
    assert modified_content in (diff_body["after"] or ""), (
        f"after content does not contain modified text.\n"
        f"  expected substring: {modified_content!r}\n"
        f"  got: {diff_body['after']!r}\n"
        "The diff endpoint is not reading the current file content from disk."
    )


def _git(repository: Path, *arguments: str) -> str:
    """Run git in *repository* with an inline identity, returning its stdout."""
    return subprocess.check_output(
        ["git", "-c", "user.email=e2e@omnigent.test", "-c", "user.name=e2e", *arguments],
        cwd=repository,
        text=True,
    )


def _seed_sibling_repositories(workspace: Path, names: tuple[str, ...]) -> list[Path]:
    """Create one committed repository per name directly under *workspace*."""
    repositories = [workspace / name for name in names]
    for repository in repositories:
        repository.mkdir(parents=True)
        _git(repository, "init", "-q")
        (repository / "shared.txt").write_text(f"{repository.name} original\n")
        (repository / "deleted.txt").write_text("original deletion\n")
        _git(repository, "add", ".")
        _git(repository, "commit", "-qm", "seed")
    return repositories


def _edit_sibling_repositories(repositories: list[Path]) -> None:
    """Leave a staged edit, a deletion and an untracked file across two repositories."""
    for repository in repositories:
        (repository / "shared.txt").write_text(f"{repository.name} edited\n")
    _git(repositories[0], "add", "shared.txt")
    (repositories[0] / "deleted.txt").unlink()
    (repositories[1] / "new.txt").write_text("new file\n")


def _assert_changes_match_git(
    client: httpx.Client, session_id: str, workspace: Path, repositories: list[Path]
) -> dict[str, str]:
    """Assert the Changes listing and each diff equal what git reports per repository."""
    response = client.get(_fs_changes_url(session_id))
    assert response.status_code == 200, (
        f"Changes listing failed: {response.status_code} {response.text}"
    )
    rows = {row["path"]: row for row in response.json()["data"]}
    expected = {
        f"{repository.name}/{entry[3:]}": (
            "created" if entry[:2] == "??" else "deleted" if "D" in entry[:2] else "modified"
        )
        for repository in repositories
        for entry in _git(repository, "status", "--porcelain=v1", "-z").split("\0")
        if entry
    }
    assert {path: row["status"] for path, row in rows.items()} == expected
    for path, row in rows.items():
        repository_name, filename = path.split("/", 1)
        assert row["repository_root"] == repository_name
        repository = workspace / repository_name
        diff = client.get(_fs_diff_url(session_id, path))
        diff.raise_for_status()
        assert diff.json()["before"] == (
            None if row["status"] == "created" else _git(repository, "show", f"HEAD:{filename}")
        )
        assert diff.json()["after"] == (
            None if row["status"] == "deleted" else (workspace / path).read_text()
        )
    return expected


def _mock_stack_env(mock_llm_server_url: str) -> dict[str, str]:
    return {
        "OPENAI_API_KEY": "mock-key",
        "OPENAI_BASE_URL": f"{mock_llm_server_url}/v1",
        "OMNIGENT_SKIP_ONBOARD": "1",
        "OMNIGENT_NO_UPDATE_CHECK": "1",
    }


@pytest.mark.min_runner_version("0.21.0")
def test_parent_workspace_changes_survive_runner_restart(
    tmp_path: Path, mock_llm_server_url: str
) -> None:
    """The real runner reconstructs sibling repositories from disk without tool hooks."""
    workspace = tmp_path / "workspace"
    repositories = _seed_sibling_repositories(workspace, ("api", "web"))
    env = _mock_stack_env(mock_llm_server_url)
    with (
        server_runner(tmp_path / "stack", workspace=workspace, server_env=env) as stack,
        httpx.Client(base_url=stack.base_url, timeout=60, trust_env=False) as client,
    ):
        stack.start_runner(cwd=workspace, env=env)
        session_id = _create_bound_session(
            client,
            live_runner_id=stack.runner_id,
            databricks_workspace_host=None,
            mock_llm_server_url=mock_llm_server_url,
        )
        _edit_sibling_repositories(repositories)

        def assert_matches_git() -> dict[str, str]:
            return _assert_changes_match_git(client, session_id, workspace, repositories)

        before_restart = assert_matches_git()
        assert len(before_restart) == 4
        terminate_process(stack.runner)
        poll_until(
            lambda: not client.get(f"/v1/runners/{stack.runner_id}/status").json()["online"]
        )
        stack.runner = None
        stack.start_runner(cwd=workspace, env=env)
        bind_session_runner(client.patch, "", session_id, stack.runner_id)
        assert assert_matches_git() == before_restart
        _git(repositories[0], "commit", "-qam", "accept edits")
        _git(repositories[1], "restore", "shared.txt")
        (repositories[1] / "new.txt").unlink()
        assert assert_matches_git() == {}
        (repositories[0] / "shared.txt").write_text("next edit\n")
        assert assert_matches_git() == {"api/shared.txt": "modified"}


def _leave_stray_git_directory(entry: Path) -> None:
    """A folder holding a leftover ``.git`` directory that git does not accept as a repository."""
    (entry / ".git").mkdir(parents=True)
    (entry / "cache.bin").write_bytes(b"cache")


def _leave_orphaned_worktree(entry: Path) -> None:
    """A linked worktree whose main repository has since been deleted."""
    entry.mkdir(parents=True)
    missing_git_dir = entry.parent / "deleted-clone" / ".git" / "worktrees" / entry.name
    (entry / ".git").write_text(f"gitdir: {missing_git_dir}\n")
    (entry / "notes.md").write_text("left behind\n")


# Entries a home-directory workspace holds beside its repositories that git
# cannot read as one. In production they answer ``fatal: not a git repository
# (or any parent up to mount point /)`` and ``fatal: not a git repository: (null)``.
_ENTRIES_GIT_CANNOT_READ = {
    "stray-git-directory": _leave_stray_git_directory,
    "orphaned-worktree": _leave_orphaned_worktree,
}


@pytest.mark.parametrize("entry_kind", sorted(_ENTRIES_GIT_CANNOT_READ))
def test_parent_workspace_changes_skip_entries_git_cannot_read(
    tmp_path: Path, mock_llm_server_url: str, entry_kind: str
) -> None:
    """One entry git cannot read must not hide every sibling repository's changes."""
    workspace = tmp_path / "workspace"
    repositories = _seed_sibling_repositories(workspace, ("api", "web"))
    _ENTRIES_GIT_CANNOT_READ[entry_kind](workspace / "tooling")
    env = _mock_stack_env(mock_llm_server_url)
    with (
        server_runner(tmp_path / "stack", workspace=workspace, server_env=env) as stack,
        httpx.Client(base_url=stack.base_url, timeout=60, trust_env=False) as client,
    ):
        stack.start_runner(cwd=workspace, env=env)
        session_id = _create_bound_session(
            client,
            live_runner_id=stack.runner_id,
            databricks_workspace_host=None,
            mock_llm_server_url=mock_llm_server_url,
        )
        assert client.get(f"/v1/runners/{stack.runner_id}/status").json()["online"]
        _edit_sibling_repositories(repositories)

        assert len(_assert_changes_match_git(client, session_id, workspace, repositories)) == 4
        # Later listings follow the repositories too, not only the first read.
        _git(repositories[0], "commit", "-qam", "accept edits")
        assert _assert_changes_match_git(client, session_id, workspace, repositories) == {
            "web/shared.txt": "modified",
            "web/new.txt": "created",
        }
