"""Project board writes wait out a rate limit instead of failing once.

A ticket comment, a stage move and a new ticket are each refused with
``429, Retry-After: 1`` for a few seconds from their first refusal, then let
through. Each write must reach the server by itself, once, with no
"Too many requests." left under it. Everything else is a real server with
boards on, a project on the managed runtime, and the built web app.
"""

from __future__ import annotations

import json
import re
import time
import uuid
from collections.abc import Callable, Iterator

import httpx
import pytest
from playwright.sync_api import Page, Route, expect

from tests._helpers.compat import compat_server_cwd, server_executable, server_pythonpath
from tests._helpers.live_server import isolated_local_server
from tests.e2e_ui.conftest import _BUILD_OUTPUT, _REPO_ROOT

pytestmark = pytest.mark.min_server_version("0.26.0")

# How long the limiter refuses the write, from its first refusal.
_LIMIT_S = 10.0
# The scenario's observation deadline: the 60 s retry budget, plus the last request.
_LANDS_WITHIN_S = 75.0
_REFUSAL = {
    "status": 429,
    "headers": {"Content-Type": "application/json", "Retry-After": "1"},
    "body": json.dumps({"error_code": "REQUEST_LIMIT_EXCEEDED", "message": "Too many requests."}),
}
_DESKTOP = pytest.mark.browser_context_args(viewport={"width": 1400, "height": 900})


@pytest.fixture(scope="module")
def board_server(built_spa: None, tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    """A dedicated server with project boards on; yields its URL."""
    with isolated_local_server(
        tmp_path_factory.mktemp("board_server"),
        env={
            "OMNIGENT_FEATURES": "factory,project_kanban",
            "OMNIGENT_WEB_UI_DIST": str(_BUILD_OUTPUT),
            "PYTHONPATH": server_pythonpath(_REPO_ROOT),
        },
        executable=server_executable(),
        cwd=compat_server_cwd(),
        health_timeout=180.0,
    ) as base_url:
        yield base_url


def _project(base_url: str) -> tuple[str, str]:
    """Create a board project on the managed runtime; return its id and name."""
    name = f"rl-board-{uuid.uuid4().hex[:6]}"
    resp = httpx.post(
        f"{base_url}/v1/projects",
        json={"name": name, "config": {"host_type": "managed"}},
        timeout=20.0,
    )
    resp.raise_for_status()
    project_id = resp.json()["id"]
    httpx.put(
        f"{base_url}/v1/projects/{project_id}/factory", json={"enabled": True}, timeout=30.0
    ).raise_for_status()
    return project_id, name


def _ticket(base_url: str, project_id: str, title: str) -> str:
    resp = httpx.post(
        f"{base_url}/v1/projects/{project_id}/tickets", json={"title": title}, timeout=20.0
    )
    resp.raise_for_status()
    return resp.json()["id"]


def _get(base_url: str, path: str) -> object:
    resp = httpx.get(f"{base_url}{path}", timeout=20.0)
    resp.raise_for_status()
    return resp.json()


def _board(base_url: str, name: str, project_id: str, ticket: str) -> str:
    return f"{base_url}/projects/{name}?projectId={project_id}&ticket={ticket}"


class _Limiter:
    """Refuse one write for ``_LIMIT_S`` from its first refusal, then let it through."""

    def __init__(self, method: str, path: str) -> None:
        self.method = method
        self.path = re.compile(path)
        self.first: float | None = None
        self.refused: list[float] = []
        self.let_through: list[float] = []

    def __call__(self, route: Route) -> None:
        request = route.request
        path = "/" + request.url.split("://", 1)[-1].split("/", 1)[-1].split("?")[0]
        if request.method != self.method or not self.path.search(path):
            route.continue_()
            return
        now = time.monotonic()
        if self.first is None:
            self.first = now
        if now - self.first < _LIMIT_S:
            self.refused.append(round(now - self.first, 1))
            route.fulfill(**_REFUSAL)
            return
        self.let_through.append(round(now - self.first, 1))
        route.continue_()

    def summary(self) -> str:
        return f"refused at {self.refused} s; let through at {self.let_through} s"


def _wait_until(page: Page, predicate: Callable[[], bool], timeout_s: float) -> bool:
    """Wait in the page, so its routes keep being served, until *predicate* holds."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        page.wait_for_timeout(250)
    return bool(predicate())


def _check_landed(page: Page, limiter: _Limiter, landed: Callable[[], bool], what: str) -> None:
    assert _wait_until(page, lambda: bool(limiter.refused), 30), (
        f"the limiter never refused the {what}"
    )
    reached = _wait_until(page, landed, _LANDS_WITHIN_S)
    print(f"\n{what}: {limiter.summary()}")
    assert reached, (
        f"the {what} never reached the server after the limit lifted ({limiter.summary()})"
    )
    assert len(limiter.let_through) == 1, (
        f"the {what} was sent more than once ({limiter.summary()})"
    )
    assert len(limiter.refused) <= 8, (
        f"the {what} was retried without backing off ({limiter.summary()})"
    )
    expect(page.get_by_role("alert").filter(has_text="Too many requests")).to_have_count(0)


@_DESKTOP
@pytest.mark.timeout(600)
def test_rate_limited_ticket_comment_posts_on_its_own(page: Page, board_server: str) -> None:
    project_id, name = _project(board_server)
    ticket_id = _ticket(board_server, project_id, "Comment target")
    limiter = _Limiter("POST", rf"/v1/projects/{project_id}/tickets/{ticket_id}/comments$")
    page.route("**/v1/projects/**", limiter)

    page.goto(_board(board_server, name, project_id, ticket_id))
    box = page.get_by_label("Comment", exact=True)
    expect(box).to_be_visible(timeout=60_000)
    text = f"comment-{uuid.uuid4().hex[:6]}"
    box.fill(text)
    page.get_by_role("button", name="Comment", exact=True).click()

    events_path = f"/v1/projects/{project_id}/tickets/{ticket_id}/events"
    _check_landed(
        page, limiter, lambda: text in json.dumps(_get(board_server, events_path)), "comment"
    )


@_DESKTOP
@pytest.mark.timeout(600)
def test_rate_limited_stage_move_lands_on_its_own(page: Page, board_server: str) -> None:
    project_id, name = _project(board_server)
    ticket_id = _ticket(board_server, project_id, "Stage target")
    limiter = _Limiter("PATCH", rf"/v1/projects/{project_id}/tickets/{ticket_id}$")
    page.route("**/v1/projects/**", limiter)

    page.goto(_board(board_server, name, project_id, ticket_id))
    stage = page.get_by_role("combobox", name="Stage")
    expect(stage).to_be_visible(timeout=60_000)
    stage.click()
    page.get_by_role("option", name="Working").click()

    ticket_path = f"/v1/projects/{project_id}/tickets/{ticket_id}"
    _check_landed(
        page,
        limiter,
        lambda: _get(board_server, ticket_path).get("stage_id") == "in_progress",  # type: ignore[union-attr]
        "stage move",
    )
    expect(page.get_by_test_id("factory-ticket-stage")).to_contain_text("Working")


@_DESKTOP
@pytest.mark.timeout(600)
def test_rate_limited_new_ticket_is_created_on_its_own(page: Page, board_server: str) -> None:
    project_id, name = _project(board_server)
    _ticket(board_server, project_id, "Existing ticket")
    limiter = _Limiter("POST", rf"/v1/projects/{project_id}/tickets$")
    page.route("**/v1/projects/**", limiter)

    page.goto(_board(board_server, name, project_id, "new"))
    title_box = page.get_by_placeholder("What needs to be done?")
    expect(title_box).to_be_visible(timeout=60_000)
    title = f"new-{uuid.uuid4().hex[:6]}"
    title_box.fill(title)
    page.get_by_role("button", name="Create ticket").click()

    tickets_path = f"/v1/projects/{project_id}/tickets"
    _check_landed(
        page, limiter, lambda: title in json.dumps(_get(board_server, tickets_path)), "new ticket"
    )
