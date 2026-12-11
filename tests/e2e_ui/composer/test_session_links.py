"""Session links can be pinned from chat or typed, opened, and unpinned."""

from __future__ import annotations

import os
import threading
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest
from playwright.sync_api import Page, expect

from tests.e2e_ui.conftest import _create_bundled_session, set_fallback_mock_llm

_COMPOSER = "Send a message…"
_ASSISTANT = '[data-testid="message-bubble"][data-role="assistant"]'
_DASHBOARD_TITLE = "Preview dashboard"
_VIEWPORT = {"width": 1280, "height": 720}

_AGENT_YAML = """\
spec_version: 1
name: {name}
prompt: |
  You are a deterministic test assistant. Reply with the preview link.

executor:
  model: {model}
  config:
    harness: openai-agents

os_env:
  type: caller_process
  cwd: {cwd}
  sandbox:
    type: none
"""


class _DashboardHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        body = f"<html><head><title>{_DASHBOARD_TITLE}</title></head>"
        body += f"<body><h1>{_DASHBOARD_TITLE}</h1></body></html>"
        encoded = body.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def log_message(self, format: str, *args: object) -> None:
        return


@dataclass(frozen=True)
class _LinksSession:
    base_url: str
    session_id: str
    dashboard_url: str


@pytest.fixture
def dashboard_url() -> Iterator[str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _DashboardHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://localhost:{server.server_address[1]}/"
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture
def links_session(live_server, runner_id, mock_llm_server_url, dashboard_url, tmp_path):
    model = f"session-links-probe-{uuid.uuid4().hex[:8]}"
    set_fallback_mock_llm(
        mock_llm_server_url, model, f"The [preview dashboard]({dashboard_url}) is running."
    )
    yaml_text = _AGENT_YAML.format(
        name=f"session_links_probe_{uuid.uuid4().hex[:8]}", model=model, cwd=tmp_path
    )
    session_id = _create_bundled_session(live_server, runner_id, yaml_text, operator_authored=True)
    try:
        yield _LinksSession(live_server, session_id, dashboard_url)
    finally:
        httpx.delete(f"{live_server}/v1/sessions/{session_id}", timeout=10.0)


def _pause(page: Page) -> None:
    if os.environ.get("OMNIGENT_E2E_RECORD_DIR"):
        page.wait_for_timeout(1800)


def _visit(page: Page, session: _LinksSession) -> None:
    page.goto(f"{session.base_url}/c/{session.session_id}")
    expect(page.get_by_placeholder(_COMPOSER)).to_be_visible(timeout=30_000)
    _pause(page)


def _run_turn(page: Page) -> None:
    page.get_by_placeholder(_COMPOSER).fill("Start the preview dashboard.")
    page.get_by_role("button", name="Send", exact=True).click()
    expect(page.locator(_ASSISTANT, has_text="is running").first).to_be_visible(timeout=90_000)
    expect(page.locator('[data-testid="working-indicator"]')).to_have_count(0, timeout=30_000)
    _pause(page)


def _pin_from_message(page: Page) -> None:
    message = page.locator(_ASSISTANT, has_text="is running").first
    message.get_by_role("link", name="preview dashboard").hover()
    _pause(page)
    message.get_by_role("button", name="Pin preview dashboard").click()
    expect(message.get_by_role("button", name="Unpin preview dashboard")).to_be_visible()
    _pause(page)


def _open_menu(page: Page):
    page.get_by_test_id("composer-session-links").click()
    menu = page.get_by_test_id("composer-session-links-menu")
    expect(menu).to_be_visible()
    _pause(page)
    return menu


@pytest.mark.timeout(300)
@pytest.mark.browser_context_args(viewport=_VIEWPORT, record_video_size=_VIEWPORT)
def test_pin_shared_local_link_opens_and_survives_reload(request, links_session):
    page: Page = request.getfixturevalue("page")
    _visit(page, links_session)
    _run_turn(page)
    _pin_from_message(page)
    menu = _open_menu(page)
    row = menu.get_by_test_id("session-links-pinned-row")
    link = row.get_by_role("link", name="preview dashboard")
    expect(link).to_have_attribute("href", links_session.dashboard_url)
    with page.context.expect_page() as opened:
        link.click()
    dashboard = opened.value
    dashboard.wait_for_url(links_session.dashboard_url, timeout=15_000)
    expect(dashboard.get_by_role("heading", name=_DASHBOARD_TITLE)).to_be_visible()
    _pause(page)
    dashboard.close()
    page.reload()
    expect(page.get_by_placeholder(_COMPOSER)).to_be_visible(timeout=30_000)
    menu = _open_menu(page)
    expect(menu.get_by_role("link", name="preview dashboard")).to_be_visible()
    _pause(page)


@pytest.mark.timeout(300)
@pytest.mark.browser_context_args(viewport=_VIEWPORT, record_video_size=_VIEWPORT)
def test_pin_typed_address_and_unpin_from_row(request, links_session):
    page: Page = request.getfixturevalue("page")
    _visit(page, links_session)
    menu = _open_menu(page)
    expect(menu.get_by_text("Nothing pinned yet", exact=False)).to_be_visible()
    menu.get_by_label("Link to pin").fill("localhost:3000")
    _pause(page)
    menu.get_by_role("button", name="Pin", exact=True).click()
    row = menu.get_by_test_id("session-links-pinned-row")
    expect(row.get_by_role("link")).to_have_attribute("href", "http://localhost:3000/")
    _pause(page)
    row.get_by_role("button", name="Unpin localhost:3000").click()
    expect(menu.get_by_text("Nothing pinned yet", exact=False)).to_be_visible()
    _pause(page)


@pytest.mark.timeout(300)
@pytest.mark.browser_context_args(viewport=_VIEWPORT, record_video_size=_VIEWPORT)
def test_unpin_from_message_removes_popover_row(request, links_session):
    page: Page = request.getfixturevalue("page")
    _visit(page, links_session)
    _run_turn(page)
    _pin_from_message(page)
    menu = _open_menu(page)
    expect(menu.get_by_role("link", name="preview dashboard")).to_be_visible()
    page.keyboard.press("Escape")
    message = page.locator(_ASSISTANT, has_text="is running").first
    message.get_by_role("button", name="Unpin preview dashboard").click()
    expect(message.get_by_role("button", name="Pin preview dashboard")).to_be_visible()
    _pause(page)
    menu = _open_menu(page)
    expect(menu.get_by_text("Nothing pinned yet", exact=False)).to_be_visible()
    _pause(page)
