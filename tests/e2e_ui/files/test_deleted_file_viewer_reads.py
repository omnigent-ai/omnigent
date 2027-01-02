"""E2E: an open viewer whose file is deleted asks the host once per read, then stops polling.

A session on a real host shows ``notes.txt`` in the Files panel, then the file is deleted
on disk. The viewer keeps the last loaded text and says it couldn't refresh. After that:

- With ``workspace_api_server_access`` on, each read goes through the workspace API only.
  The API's "not found" is the answer, so the web doesn't ask the REST file route again.
- The 404 is a lasting refusal, so the viewer stops re-reading the file. Showing the
  viewer again re-reads it, so a file written back appears.

The workspace API case also runs with the flag off, where every read is a REST 404.
"""

from __future__ import annotations

import re
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

import httpx
import pytest
from playwright.sync_api import Page, Request, expect

from tests._helpers.server_runner import server_runner
from tests.e2e_ui.conftest import _BUILD_OUTPUT, open_right_rail

_FILE = "notes.txt"
# Longer than the 30 s re-check a failing viewer did, plus that check's retries.
_QUIET_S = 45.0


@dataclass
class _Reads:
    """The browser's reads of ``_FILE``, as (monotonic time, kind) pairs."""

    seen: list[tuple[float, str]] = field(default_factory=list)

    def record(self, request: Request) -> None:
        url = request.url.split("?", 1)[0]
        if request.method == "GET" and url.endswith(f"/filesystem/{_FILE}"):
            self.seen.append((time.monotonic(), "rest"))
        # The workspace holds only this file, so every ReadFile reads it.
        elif url.endswith(".WorkspaceService/ReadFile"):
            self.seen.append((time.monotonic(), "api"))

    def since(self, start: float, kind: str | None = None) -> int:
        return sum(1 for at, k in self.seen if at >= start and (kind is None or k == kind))


@pytest.fixture(params=["workspace_api", "rest_only"])
def host_session(
    request: pytest.FixtureRequest, built_spa: None, tmp_path: Path
) -> Iterator[tuple[str, str, Path, bool]]:
    """A session on a real host whose workspace holds ``_FILE``.

    Yields ``(base_url, session_id, workspace, workspace_api)``.
    """
    workspace_api = request.param == "workspace_api"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / _FILE).write_text("line one\nline two\n")
    server_env = {
        "OMNIGENT_FEATURES": "workspace_api_server_access" if workspace_api else "",
        "OMNIGENT_WEB_UI_DIST": str(_BUILD_OUTPUT),
    }
    with (
        server_runner(tmp_path / "stack", server_env=server_env) as stack,
        httpx.Client(base_url=stack.base_url, timeout=60.0, trust_env=False) as client,
    ):
        stack.start_host()
        agents = client.get("/v1/agents", params={"limit": 100})
        agents.raise_for_status()
        # An SDK agent needs no CLI on the host, and no turn runs here.
        agent_id = next(
            agent["id"] for agent in agents.json()["data"] if agent.get("harness") == "claude-sdk"
        )
        created = client.post(
            "/v1/sessions",
            json={"agent_id": agent_id, "host_id": stack.host_id, "workspace": str(workspace)},
        )
        created.raise_for_status()
        yield stack.base_url, created.json()["id"], workspace, workspace_api


def test_deleted_file_viewer_reads_once_then_stops(
    page: Page, host_session: tuple[str, str, Path, bool]
) -> None:
    """After the delete, no REST re-ask behind the API and no re-reads once the 404 lands."""
    base_url, session_id, workspace, workspace_api = host_session
    reads = _Reads()
    page.on("request", reads.record)

    page.goto(f"{base_url}/c/{session_id}")
    open_right_rail(page)
    rail = page.get_by_role("complementary", name="Workspace")
    rail.get_by_role("tab", name=re.compile("^Files")).click()
    row = rail.get_by_role("button", name=re.compile(re.escape(_FILE))).filter(has_text=_FILE)
    expect(row).to_be_visible(timeout=30_000)
    row.click()
    viewer = rail.get_by_test_id("file-viewer")
    expect(viewer).to_contain_text("line two", timeout=30_000)
    opened = time.monotonic()
    # The open viewer polls the file while it exists, through the route the flag picks.
    while reads.since(opened) < 2 and time.monotonic() - opened < 20:
        page.wait_for_timeout(250)
    assert reads.since(opened) >= 2, reads.seen
    if workspace_api:
        assert reads.since(opened, "rest") == 0, reads.seen

    (workspace / _FILE).unlink()
    deleted = time.monotonic()
    notice = viewer.get_by_role("status").filter(has_text="Couldn't refresh this file")
    expect(notice).to_contain_text("404", timeout=60_000)
    expect(viewer).to_contain_text("line two")
    failed = time.monotonic()
    after_delete = reads.since(deleted)
    assert after_delete >= 1, reads.seen
    if workspace_api:
        # The API's "not found" answers the read; REST is never asked for the same file.
        assert reads.since(deleted, "rest") == 0, reads.seen

    # A lasting refusal: the viewer stops re-reading the deleted file.
    while time.monotonic() - failed < _QUIET_S:
        assert reads.since(failed) == 0, (
            f"{reads.since(failed)} reads of the deleted file "
            f"{time.monotonic() - failed:.1f}s after its 404: {reads.seen}"
        )
        page.wait_for_timeout(500)
    expect(notice).to_be_visible()

    # Showing the viewer again re-reads the file, so one written back appears.
    (workspace / _FILE).write_text("line one\nline two\nline three\n")
    page.locator(
        'header.chat-header button[aria-label="Collapse right panel"], '
        'aside[aria-label="Workspace"] button[aria-label="Collapse right panel"]'
    ).filter(visible=True).first.click()
    expect(viewer).to_be_hidden()
    open_right_rail(page)
    expect(viewer).to_contain_text("line three", timeout=30_000)
    expect(notice).to_have_count(0)
