"""E2E: the Files tree comes back by itself after a 502 outage on a folder listing.

The Workspace rail's Files tree lists the session's folder on open, and a folder's
own entries when it's opened (``GET .../environments/default/filesystem[/<folder>]``).
Nothing re-reads a listing that gave up, so a gateway that answers one with 502
for longer than its quick retries last leaves "Failed to load" in the rail until
the page reloads. Once the gateway answers again, the tree should load unclicked.

The server runs with ``serving_capacity`` on, which ``transient_read_retries``
(riding out gateway errors) follows; a server without that flag ignores it.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import httpx
import pytest
from playwright.sync_api import Locator, Page, Route, expect

from tests._helpers.server_runner import server_runner
from tests.e2e_ui.conftest import _BUILD_OUTPUT, open_right_rail

pytestmark = pytest.mark.min_server_version("0.27.0")

# Longer than the listing's own retries last, so the tree has given up before the lift.
_OUTAGE_S = 50.0
# The read budget's backoff cap is 30 s, jittered to at most 45 s; plus page time.
_RECOVERS_WITHIN_S = 60.0
_FILE = "outage_notes.md"
_FOLDER = "nested"
_NESTED_FILE = "nested_notes.md"
_FILESYSTEM = r"/v1/sessions/[^/]+/resources/environments/default/filesystem"
_ROOT_LISTING = re.compile(_FILESYSTEM + r"(?:\?.*)?$")
_FOLDER_LISTING = re.compile(_FILESYSTEM + rf"/{_FOLDER}(?:\?.*)?$")
_FAILED = re.compile(r"^Failed to load")
_BODY = json.dumps({"detail": "Upstream unavailable."})


class _Gateway:
    """Answer the folder listings it's routed with 502 until lifted."""

    def __init__(self) -> None:
        self.failing = True
        self.failed: list[float] = []
        self.served: list[float] = []

    def handle(self, route: Route) -> None:
        if route.request.method != "GET":
            route.continue_()
            return
        if not self.failing:
            self.served.append(time.monotonic())
            route.continue_()
            return
        self.failed.append(time.monotonic())
        route.fulfill(status=502, headers={"content-type": "application/json"}, body=_BODY)


def _wait_until(page: Page, done: Callable[[], bool], timeout_s: float) -> None:
    deadline = time.monotonic() + timeout_s
    while not done() and time.monotonic() < deadline:
        # Wait through Playwright so the route handler keeps answering.
        page.wait_for_timeout(100)


@pytest.fixture
def workspace_session(built_spa: None, tmp_path: Path) -> Iterator[tuple[str, str]]:
    """A session on a real host whose workspace holds a file and a folder with a file.

    Its server runs with ``serving_capacity`` on.
    """
    workspace = tmp_path / "workspace"
    (workspace / _FOLDER).mkdir(parents=True)
    (workspace / _FILE).write_text("# Notes\n")
    (workspace / _FOLDER / _NESTED_FILE).write_text("# Nested\n")
    server_env = {
        "OMNIGENT_FEATURES": "serving_capacity",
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
        yield stack.base_url, created.json()["id"]


def _ride_out(page: Page, rail: Locator, gateway: _Gateway) -> float:
    """Wait for the tree to give up, then for the outage to end, and lift it; returns when."""
    _wait_until(page, lambda: bool(gateway.failed), timeout_s=60)
    assert gateway.failed, "the folder was never listed"
    started = gateway.failed[0]
    # The tree has given up and says so while the gateway still fails.
    expect(rail.get_by_text(_FAILED)).to_be_visible(timeout=_OUTAGE_S * 1000)
    _wait_until(page, lambda: time.monotonic() - started >= _OUTAGE_S, timeout_s=_OUTAGE_S + 5)
    gateway.failing = False
    return time.monotonic()


def _expect_recovered(
    page: Page, rail: Locator, gateway: _Gateway, name: str, lifted: float, tries: int
) -> None:
    row = rail.get_by_text(name, exact=True)
    _wait_until(page, lambda: row.count() > 0, timeout_s=_RECOVERS_WITHIN_S)
    print(
        f"502 reads during the outage: {tries}; reads after the lift: {len(gateway.served)}; "
        f"recovered: {row.count() > 0} after {time.monotonic() - lifted:.1f} s"
    )
    expect(row).to_be_visible(timeout=1_000)
    expect(rail.get_by_text(_FAILED)).to_have_count(0)


def _open_rail(page: Page, base_url: str, session_id: str) -> Locator:
    page.goto(f"{base_url}/c/{session_id}")
    open_right_rail(page)
    return page.get_by_role("complementary", name="Workspace")


def test_file_tree_recovers_by_itself_after_a_502_outage(
    page: Page, workspace_session: tuple[str, str]
) -> None:
    """The tree's folder listing gives up during the outage, then loads once it ends."""
    base_url, session_id = workspace_session
    gateway = _Gateway()
    page.route(_ROOT_LISTING, gateway.handle)
    rail = _open_rail(page, base_url, session_id)
    lifted = _ride_out(page, rail, gateway)
    _expect_recovered(page, rail, gateway, _FILE, lifted, len(gateway.failed))


def test_opened_folder_recovers_by_itself_after_a_502_outage(
    page: Page, workspace_session: tuple[str, str]
) -> None:
    """An opened folder's listing gives up during the outage, then loads once it ends."""
    base_url, session_id = workspace_session
    gateway = _Gateway()
    page.route(_FOLDER_LISTING, gateway.handle)
    rail = _open_rail(page, base_url, session_id)
    folder = rail.get_by_role("button", name=re.compile(rf"^{_FOLDER}\b"))
    expect(folder).to_be_visible(timeout=60_000)
    folder.click()
    lifted = _ride_out(page, rail, gateway)
    _expect_recovered(page, rail, gateway, _NESTED_FILE, lifted, len(gateway.failed))
