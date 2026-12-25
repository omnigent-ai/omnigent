"""An open ticket panel still shows writes after its updates socket backs off.

A caught-up panel stops polling and relies on the Factory updates socket. An idle
socket's rescan backs off to about one read per 30 s heartbeat, so a write this
server never hears about (another replica's) must still show within that bound. A
write through this server wakes the socket at once. Real server, built web app.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
from playwright.sync_api import Page, Request, expect

from omnigent.factory.ticket_store import EventActor, SqlAlchemyProjectTicketStore, TicketChange
from tests._helpers.compat import compat_server_cwd, server_executable, server_pythonpath
from tests._helpers.live_server import isolated_local_server
from tests.e2e_ui.conftest import _BUILD_OUTPUT, _REPO_ROOT

# Long enough for the idle rescan to reach its heartbeat cap.
_IDLE_S = 45.0
# One 30 s heartbeat-capped rescan, plus the panel's refetch.
_REMOTE_WITHIN_MS = 40_000
_LOCAL_WITHIN_MS = 10_000
_DESKTOP = pytest.mark.browser_context_args(viewport={"width": 1400, "height": 900})


@pytest.fixture(scope="module")
def board_server(
    built_spa: None, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[tuple[str, str]]:
    """A server with project boards on; yields its URL and database URI."""
    root: Path = tmp_path_factory.mktemp("ticket_panel_server")
    with isolated_local_server(
        root,
        env={
            "OMNIGENT_FEATURES": "factory,project_kanban",
            "OMNIGENT_WEB_UI_DIST": str(_BUILD_OUTPUT),
            "PYTHONPATH": server_pythonpath(_REPO_ROOT),
        },
        executable=server_executable(),
        cwd=compat_server_cwd(),
        health_timeout=180.0,
    ) as base_url:
        yield base_url, f"sqlite:///{root / 'chat.db'}"


def _post(base_url: str, path: str, body: dict[str, object]) -> dict[str, object]:
    resp = httpx.post(f"{base_url}{path}", json=body, timeout=20.0)
    resp.raise_for_status()
    return resp.json()


@_DESKTOP
@pytest.mark.timeout(300)
def test_open_ticket_panel_shows_remote_and_local_writes(
    page: Page, board_server: tuple[str, str]
) -> None:
    base_url, db_uri = board_server
    name = f"panel-{uuid.uuid4().hex[:6]}"
    project_id = str(
        _post(base_url, "/v1/projects", {"name": name, "config": {"host_type": "managed"}})["id"]
    )
    httpx.put(
        f"{base_url}/v1/projects/{project_id}/factory", json={"enabled": True}, timeout=30.0
    ).raise_for_status()
    ticket_id = str(_post(base_url, f"/v1/projects/{project_id}/tickets", {"title": "Live"})["id"])
    events_reads: list[float] = []

    def record(request: Request) -> None:
        if f"/tickets/{ticket_id}/events" in request.url:
            events_reads.append(time.monotonic())

    page.on("request", record)
    page.goto(f"{base_url}/projects/{name}?projectId={project_id}&ticket={ticket_id}")
    expect(page.get_by_label("Comment", exact=True)).to_be_visible(timeout=60_000)

    page.wait_for_timeout(_IDLE_S * 1000)
    idle_since = time.monotonic() - _IDLE_S / 2
    # A caught-up panel isn't polling: only the socket can bring the next write.
    assert [read for read in events_reads if read > idle_since] == []

    remote = f"remote-{uuid.uuid4().hex[:6]}"
    # An independent store writes the shared database, so this server sends no wake.
    SqlAlchemyProjectTicketStore(db_uri).edit_ticket(
        project_id,
        ticket_id,
        actor=EventActor(user_id=None),
        edit=lambda _project, _ticket, _event: TicketChange(comment={"text": remote}),
    )
    written = time.monotonic()
    expect(page.get_by_text(remote)).to_be_visible(timeout=_REMOTE_WITHIN_MS)
    print(f"\nremote write shown after {time.monotonic() - written:.1f} s")

    page.wait_for_timeout(_IDLE_S * 1000)
    local = f"local-{uuid.uuid4().hex[:6]}"
    _post(base_url, f"/v1/projects/{project_id}/tickets/{ticket_id}/comments", {"text": local})
    written = time.monotonic()
    expect(page.get_by_text(local)).to_be_visible(timeout=_LOCAL_WITHIN_MS)
    print(f"local write shown after {time.monotonic() - written:.1f} s")
