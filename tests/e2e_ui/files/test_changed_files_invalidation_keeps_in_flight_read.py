"""E2E: a changed-files refresh during a slow read waits for it instead of cancelling it.

The Changes panel's list (``useWorkspaceChangedFiles``) refetches on every
``session.changed_files.invalidated`` event. On a large repository the read
behind it, one ``git status`` scan on the runner, takes many seconds, so a
second change often lands while the previous refresh is still in flight.
Cancelling that read gains nothing: the runner finishes its scan anyway, and
the replacement read waits for it before running its own. The browser logs a
cancelled request, and the user waits for two scans.

The correct behavior is to let the in-flight read land, then read once more,
because that scan may predate the newer change.

The test drives the real server, runner and SPA. It writes files through the
same filesystem API the editor uses, so the server publishes the invalidation
event. A Playwright route holds one refresh in flight, standing in for a slow
scan, and later answers it with the listing from before the second write. That
is what a scan that began before that write returns. The test then requires:

- the held read is not cancelled by the second invalidation;
- exactly one more read follows once it lands;
- the panel ends up listing both files.
"""

from __future__ import annotations

import os
import re
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from playwright.sync_api import Page, Request, Route, expect

from tests._helpers.operator_agents import post_operator_session
from tests._helpers.session import bind_session_runner, bundle_files
from tests.e2e_ui.conftest import _ensure_runner_online, _server_state, open_right_rail

# How long after the second write a cancellation would have shown up. The web
# debounces invalidation events by 750 ms; the rest is headroom for a loaded machine.
_CANCEL_WINDOW_S = 15.0

# File writes and the changes listing both resolve against the repository.
_REPO_AGENT_YAML = """\
name: changes_refresh_repo
prompt: You are a friendly assistant. Say hello and answer questions.

executor:
  model: gpt-4o-mini
  harness: openai-agents

os_env:
  type: caller_process
  cwd: {workspace}
  sandbox:
    type: none
"""

_FETCH_PROBE = """
window.__changesFetches = [];
(() => {
  const orig = window.fetch;
  window.fetch = function (...args) {
    let url = "";
    try {
      url = typeof args[0] === "string" ? args[0] : args[0].url;
    } catch {
      // Leave non-URL inputs unrecorded.
    }
    if (!/\\/resources\\/environments\\/[^/]+\\/changes(\\?|$)/.test(url)) {
      return orig.apply(this, args);
    }
    const entry = { outcome: "pending" };
    window.__changesFetches.push(entry);
    const result = orig.apply(this, args);
    result.then(
      () => { entry.outcome = "resolved"; },
      (err) => { entry.outcome = (err && err.name) || "rejected"; },
    );
    return result;
  };
})();
"""


def _git(repo: Path, *args: str) -> None:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, env=env)


@pytest.fixture
def git_workspace_session(
    live_server: str,
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[tuple[str, str]]:
    """A runner-bound session whose workspace is a fresh, clean git repository.

    :param live_server: Spawned server fixture; its runner is reused.
    :param tmp_path: Per-test dir holding the repository.
    :param tmp_path_factory: Pytest temp path factory (for a respawn log).
    :returns: ``(base_url, session_id)``.
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    # As on large repositories; it also skips the probe's temporary mtime-test dirs.
    _git(repo, "config", "core.untrackedCache", "true")
    (repo / "tracked.txt").write_text("committed\n")
    _git(repo, "add", "tracked.txt")
    _git(repo, "commit", "-q", "-m", "init")

    respawned = _ensure_runner_online(live_server, tmp_path_factory)
    bundle = bundle_files(
        {"changes_refresh_repo.yaml": _REPO_AGENT_YAML.format(workspace=repo).encode()}
    )
    created = post_operator_session(
        httpx.post,
        f"{live_server}/v1/sessions",
        bundle,
        metadata={"workspace": str(repo)},
        timeout=30.0,
    )
    created.raise_for_status()
    session_id = str(created.json()["session_id"])
    bind_session_runner(
        httpx.patch, live_server, session_id, str(_server_state["runner_id"]), timeout=10.0
    )
    try:
        yield (live_server, session_id)
    finally:
        httpx.delete(f"{live_server}/v1/sessions/{session_id}", timeout=10.0)
        if respawned is not None:
            respawned.terminate()
            try:
                respawned.wait(timeout=5)
            except subprocess.TimeoutExpired:
                respawned.kill()
                respawned.wait(timeout=5)


def test_refresh_during_a_slow_read_waits_for_it_then_reads_once_more(
    page: Page,
    git_workspace_session: tuple[str, str],
) -> None:
    """A second change during a refresh neither cancels it nor loses the change."""
    base_url, session_id = git_workspace_session
    changes_url = f"{base_url}/v1/sessions/{session_id}/resources/environments/default/changes"
    changes = re.compile(
        rf"/v1/sessions/{re.escape(session_id)}/resources/environments/[^/]+/changes(\?|$)"
    )

    state: dict[str, Any] = {"hold_next": False, "held": None, "after_release": 0}
    cancelled: list[str] = []

    def _route_changes(route: Route) -> None:
        if state["hold_next"] and state["held"] is None:
            state["hold_next"] = False
            # Deliberately unanswered for now: a scan still running on the runner.
            state["held"] = route
            return
        if state.get("released"):
            state["after_release"] += 1
        route.continue_()

    def _on_request_failed(request: Request) -> None:
        if changes.search(request.url):
            cancelled.append(request.failure or "failed")

    page.route(changes, _route_changes)
    page.on("requestfailed", _on_request_failed)
    page.add_init_script(_FETCH_PROBE)

    def _write(name: str) -> None:
        response = httpx.put(
            f"{base_url}/v1/sessions/{session_id}/resources/environments/default/filesystem/{name}",
            json={"content": f"{name}\n", "encoding": "utf-8"},
            timeout=30.0,
        )
        response.raise_for_status()

    def _aborted() -> bool:
        outcomes = [e["outcome"] for e in page.evaluate("window.__changesFetches")]
        return bool(cancelled) or "AbortError" in outcomes

    page.goto(f"{base_url}/c/{session_id}")
    # Headroom for a loaded machine: the app's own boot comes before anything tested here.
    expect(page.locator("header.chat-header")).to_be_visible(timeout=180_000)
    open_right_rail(page)
    rail = page.get_by_role("complementary", name="Workspace")
    changes_tab = rail.get_by_role("tab", name=re.compile("^Changes"))
    changes_tab.click()
    expect(changes_tab).to_have_attribute("aria-selected", "true")
    # The first read passes through, so the panel already holds data. A refresh
    # of a query with data is what the invalidation could cancel.
    expect(rail.get_by_text("No workspace changes yet")).to_be_visible(timeout=60_000)

    # The first change starts a refresh, which stays in flight like a slow scan.
    state["hold_next"] = True
    _write("first_change.txt")
    deadline = time.monotonic() + 60.0
    while time.monotonic() < deadline and state["held"] is None:
        page.wait_for_timeout(100)
    held: Route | None = state["held"]
    assert held is not None, "the first change never triggered a changed-files refresh"
    # What a scan that began before the second change returns.
    before_second = httpx.get(changes_url, timeout=60.0)
    before_second.raise_for_status()
    assert [e["path"] for e in before_second.json()["data"]] == ["first_change.txt"]

    # The second change arrives while that refresh is still in flight.
    _write("second_change.txt")
    deadline = time.monotonic() + _CANCEL_WINDOW_S
    while time.monotonic() < deadline and not _aborted():
        page.wait_for_timeout(100)
    assert not _aborted(), (
        "the second change cancelled the changed-files refresh already in flight "
        f"(requestfailed: {cancelled}); the runner still finishes that scan, so the "
        "replacement read waits for it and then runs its own"
    )

    # The slow read lands with its pre-second-change listing.
    state["released"] = True
    held.fulfill(status=200, content_type="application/json", body=before_second.text)

    # Exactly one more read follows, and the panel shows both changes.
    expect(rail.get_by_text("first_change.txt")).to_be_visible(timeout=60_000)
    expect(rail.get_by_text("second_change.txt")).to_be_visible(timeout=60_000)
    # A quiet window: no further read may follow.
    page.wait_for_timeout(2_000)  # custom-lint: disable=sleep-then-assert -- quiet window
    assert state["after_release"] == 1, (
        f"expected exactly one changed-files read after the slow one landed, saw "
        f"{state['after_release']}"
    )
    assert not _aborted(), f"a changed-files read was cancelled: {cancelled}"
