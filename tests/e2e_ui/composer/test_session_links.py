"""E2E: the Session links menu lists what the agent shared and pins it above the composer.

A real runner turn writes a file and replies with a local dashboard link; the user pins both and
opens them from the chips, and a typed address pins without the agent mentioning it.
"""

from __future__ import annotations

import json
import shutil
import tempfile
import threading
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest
from playwright.sync_api import Page, expect

from tests.e2e_ui.conftest import (
    _create_bundled_session,
    configure_mock_llm,
    set_fallback_mock_llm,
)

_COMPOSER = "Send a message…"
_ASSISTANT = '[data-testid="message-bubble"][data-role="assistant"]'
_WORKING = '[data-testid="working-indicator"]'
_DASHBOARD_TITLE = "Preview dashboard"
_PLAN_FILE = "launch-plan.md"
_PLAN_BODY = "# Launch plan\n\n- Ship the preview build.\n"
_VIEWPORT = {"width": 1280, "height": 720}

_AGENT_YAML = """\
spec_version: 1
name: {name}
prompt: |
  You are a deterministic test assistant. When asked to start the preview you
  call sys_os_write once, then reply with one short sentence.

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
    workspace: Path
    dashboard_url: str
    reply: str


@pytest.fixture
def dashboard_url() -> Iterator[str]:
    """A local web page standing in for the dev server the agent started."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), _DashboardHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://localhost:{server.server_address[1]}/"
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture
def links_session(
    live_server: str,
    runner_id: str,
    mock_llm_server_url: str,
    dashboard_url: str,
) -> Iterator[_LinksSession]:
    """A runner-bound session whose turn writes a plan file and links the local dashboard."""
    workspace = Path(tempfile.mkdtemp(prefix="omnigent-e2e-session-links-"))
    session_id: str | None = None
    reply = f"Wrote {_PLAN_FILE}. The [preview dashboard]({dashboard_url}) is running."
    try:
        model = f"session-links-probe-{uuid.uuid4().hex[:8]}"
        arguments = json.dumps({"path": _PLAN_FILE, "content": _PLAN_BODY})
        configure_mock_llm(
            mock_llm_server_url,
            [
                {
                    "tool_calls": [
                        {
                            "call_id": "call_write_plan",
                            "name": "sys_os_write",
                            "arguments": arguments,
                        }
                    ]
                }
            ],
            key=model,
        )
        set_fallback_mock_llm(mock_llm_server_url, model, reply)
        name = f"session_links_probe_{uuid.uuid4().hex[:8]}"
        yaml_text = _AGENT_YAML.format(name=name, model=model, cwd=str(workspace))
        session_id = _create_bundled_session(
            live_server, runner_id, yaml_text, operator_authored=True
        )
        yield _LinksSession(live_server, session_id, workspace, dashboard_url, reply)
    finally:
        try:
            if session_id is not None:
                httpx.delete(f"{live_server}/v1/sessions/{session_id}", timeout=10.0)
        finally:
            shutil.rmtree(workspace, ignore_errors=True)


def _run_turn(page: Page, session: _LinksSession) -> None:
    """Ask the agent to start the preview and wait for its finished reply."""
    composer = page.get_by_placeholder(_COMPOSER)
    expect(composer).to_be_visible(timeout=30_000)
    composer.fill("Start the preview and write the launch plan.")
    page.get_by_role("button", name="Send", exact=True).click()
    expect(page.locator(_ASSISTANT, has_text="is running").first).to_be_visible(timeout=90_000)
    expect(page.locator(_WORKING)).to_have_count(0, timeout=30_000)
    assert (session.workspace / _PLAN_FILE).read_text() == _PLAN_BODY


def _open_menu(page: Page):
    page.get_by_test_id("composer-session-links").click()
    menu = page.get_by_test_id("composer-session-links-menu")
    expect(menu).to_be_visible()
    return menu


@pytest.mark.timeout(300)
@pytest.mark.browser_context_args(viewport=_VIEWPORT, record_video_size=_VIEWPORT)
def test_pin_shared_local_link_opens_and_survives_reload(
    request: pytest.FixtureRequest,
    links_session: _LinksSession,
) -> None:
    """A dashboard link the agent shared pins above the composer, opens a tab and stays pinned."""
    # Open the recorded page only after the session and runner are ready.
    page: Page = request.getfixturevalue("page")
    page.goto(f"{links_session.base_url}/c/{links_session.session_id}")
    _run_turn(page, links_session)

    menu = _open_menu(page)
    links = menu.get_by_role("region", name="Links")
    expect(links.get_by_test_id("session-links-link-row")).to_contain_text("preview dashboard")
    links.get_by_role("button", name="Pin preview dashboard").click()
    expect(menu.get_by_role("region", name="Pinned")).to_contain_text("preview dashboard")
    page.keyboard.press("Escape")
    expect(menu).to_be_hidden()

    chip = page.get_by_test_id("composer-pinned-links").get_by_role(
        "link", name="preview dashboard"
    )
    expect(chip).to_be_visible()
    expect(chip).to_have_attribute("href", links_session.dashboard_url)
    with page.context.expect_page() as opened:
        chip.click()
    dashboard = opened.value
    dashboard.wait_for_url(links_session.dashboard_url, timeout=15_000)
    expect(dashboard.get_by_role("heading", name=_DASHBOARD_TITLE)).to_be_visible()
    dashboard.close()

    page.reload()
    expect(page.get_by_placeholder(_COMPOSER)).to_be_visible(timeout=30_000)
    chip = page.get_by_test_id("composer-pinned-links").get_by_role(
        "link", name="preview dashboard"
    )
    expect(chip).to_be_visible(timeout=15_000)


@pytest.mark.timeout(300)
@pytest.mark.browser_context_args(viewport=_VIEWPORT, record_video_size=_VIEWPORT)
def test_pin_typed_address_then_unpin(
    request: pytest.FixtureRequest,
    links_session: _LinksSession,
) -> None:
    """An address the user types pins as a chip, and unpinning it from the menu removes it."""
    page: Page = request.getfixturevalue("page")
    page.goto(f"{links_session.base_url}/c/{links_session.session_id}")
    expect(page.get_by_placeholder(_COMPOSER)).to_be_visible(timeout=30_000)

    menu = _open_menu(page)
    address = menu.get_by_role("textbox", name="Link to pin")
    address.fill("not a link")
    address.press("Enter")
    expect(menu.get_by_role("status")).to_contain_text("Enter a web address")
    address.fill("localhost:5173/admin")
    address.press("Enter")
    expect(address).to_have_value("")
    pinned = menu.get_by_role("region", name="Pinned")
    expect(pinned.get_by_test_id("session-links-pinned-row")).to_contain_text(
        "localhost:5173/admin"
    )
    page.keyboard.press("Escape")

    chips = page.get_by_test_id("composer-pinned-links")
    chip = chips.get_by_role("link", name="localhost:5173/admin")
    expect(chip).to_have_attribute("href", "http://localhost:5173/admin")

    menu = _open_menu(page)
    menu.get_by_role("region", name="Pinned").get_by_role(
        "button", name="Unpin localhost:5173/admin"
    ).click()
    expect(menu.get_by_role("region", name="Pinned")).to_have_count(0)
    page.keyboard.press("Escape")
    expect(chips).to_have_count(0)


@pytest.mark.timeout(300)
@pytest.mark.browser_context_args(viewport=_VIEWPORT, record_video_size=_VIEWPORT)
def test_pin_written_file_opens_file_viewer(
    request: pytest.FixtureRequest,
    links_session: _LinksSession,
) -> None:
    """A file the agent wrote is listed under Files; its pinned chip opens it in the viewer."""
    page: Page = request.getfixturevalue("page")
    page.goto(f"{links_session.base_url}/c/{links_session.session_id}")
    _run_turn(page, links_session)

    menu = _open_menu(page)
    files = menu.get_by_role("region", name="Files")
    expect(files.get_by_test_id("session-links-file-row")).to_contain_text(_PLAN_FILE)
    files.get_by_role("button", name=f"Pin {_PLAN_FILE}").click()
    page.keyboard.press("Escape")

    chip = page.get_by_test_id("composer-pinned-links").get_by_role("button", name=_PLAN_FILE)
    expect(chip).to_be_enabled()
    chip.click()
    viewer = page.locator('[data-testid="file-viewer"]:visible')
    expect(viewer).to_be_visible(timeout=20_000)
    expect(viewer.get_by_text("Ship the preview build.").first).to_be_visible(timeout=20_000)
