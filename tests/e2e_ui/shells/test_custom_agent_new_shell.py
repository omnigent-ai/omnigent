"""E2E: a custom agent's session can open a host shell from the Workspace rail.

A real host reports ``bash``. A session for an agent made with "Create custom agent"
on that host offers it as "Shell (bash)" in the rail's "+" ("Open new") menu and
opens another from Control+`. Only the model is mocked.
"""

from __future__ import annotations

import re
import time
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
from playwright.sync_api import Page, expect

from tests._helpers.host import isolated_host
from tests.e2e_ui.conftest import open_right_rail, set_fallback_mock_llm
from tests.helpers.ui_configuration import validate_native_claude_mock_routing

pytestmark = [pytest.mark.timeout(600)]

_MODEL = "claude-sonnet-4-20250514"
_REPLY = "Ready."
_SESSION_URL = re.compile(r"/c/(?!temp:)[^/?#]+$")
_ASSISTANT = '[data-testid="message-bubble"][data-role="assistant"]'
_BASH_TAB = re.compile(r"^Close bash · u-")
_SHELL_ITEM = re.compile(r"^Shell \(bash\)")


@pytest.fixture
def bash_host(
    live_server: str,
    mock_llm_server_url: str,
    tmp_path: Path,
    claude_managed_settings: None,
) -> Iterator[tuple[str, Path]]:
    """An online host with mock Anthropic credentials and a workspace folder."""
    validate_native_claude_mock_routing(mock_llm_server_url)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    providers = {
        "mock-claude": {
            "kind": "key",
            "default": ["anthropic"],
            "anthropic": {
                "base_url": mock_llm_server_url,
                "api_key": "mock-key",
                "models": {"default": _MODEL},
            },
        }
    }
    with (
        httpx.Client(base_url=live_server, trust_env=False, timeout=30.0) as client,
        isolated_host(
            tmp_path / "host",
            live_server,
            config={"providers": providers},
            env={
                "CLAUDE_CONFIG_DIR": str(tmp_path / "claude-config"),
                "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            },
            cwd=workspace,
        ) as host,
    ):
        row = host.wait_online(client, timeout=180, poll_interval=1)
        print(f"host {host.host_id} online; interactive_shells={row.get('interactive_shells')}")
        yield live_server, workspace


def _start_from_landing(page: Page, base_url: str, workspace: Path, choose_agent) -> str:
    """Pick the host folder and an agent on the new-session screen, send Hello."""
    page.goto(f"{base_url}/")
    picker = page.get_by_test_id("new-chat-landing-agent-select")
    expect(picker).to_be_enabled(timeout=60_000)
    page.get_by_test_id("new-chat-landing-workspace-chip").click()
    page.get_by_test_id("new-chat-landing-workspace-open-folder").click()
    page.get_by_test_id("workspace-picker-breadcrumbs").get_by_role("button").last.click()
    folder = page.get_by_test_id("workspace-picker-path-input")
    folder.fill(str(workspace))
    folder.press("Enter")
    page.get_by_test_id("workspace-picker-select").click()
    expect(page.get_by_test_id("workspace-picker")).to_be_hidden()
    choose_agent(page, picker)
    page.get_by_test_id("new-chat-landing-input").fill("Hello")
    page.get_by_test_id("new-chat-landing-submit").click()
    expect(page).to_have_url(_SESSION_URL, timeout=120_000)
    return page.url.rsplit("/", 1)[-1]


def _create_custom_agent(page: Page, picker) -> None:
    picker.click()
    page.get_by_test_id("new-chat-landing-custom-agents").click()
    page.get_by_test_id("new-chat-landing-create-agent").click()
    dialog = page.get_by_test_id("create-agent-dialog")
    expect(dialog).to_be_visible()
    page.get_by_test_id("create-agent-name").fill("shell-check-agent")
    page.get_by_test_id("create-agent-description").fill("Custom agent for the shell check")
    page.get_by_test_id("create-agent-model").fill(_MODEL)
    page.get_by_test_id("create-agent-instructions").fill("You are a terse assistant.")
    page.get_by_test_id("create-agent-submit").click()
    expect(dialog).to_be_hidden()
    expect(picker).to_contain_text("shell-check-agent")


def _wait_until_idle_after_reply(page: Page, base_url: str, session_id: str) -> None:
    expect(page.locator(_ASSISTANT, has_text=_REPLY).first).to_be_visible(timeout=180_000)
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        status = httpx.get(f"{base_url}/v1/sessions/{session_id}", timeout=10.0).json()["status"]
        if status == "idle":
            return
        time.sleep(1)
    pytest.fail(f"session {session_id} never returned to idle after its reply")


def _session_facts(base_url: str, session_id: str) -> str:
    agent = httpx.get(f"{base_url}/v1/sessions/{session_id}/agent", timeout=10.0).json()
    terminals = httpx.get(
        f"{base_url}/v1/sessions/{session_id}/resources/terminals", timeout=10.0
    ).json()
    user_terminals = [t["id"] for t in terminals.get("data", []) if "_u-" in t["id"]]
    return (
        f"agent name={agent.get('name')!r} terminals={agent.get('terminals')!r}; "
        f"user terminals={user_terminals}"
    )


def test_custom_agent_session_offers_the_host_shell(
    request: pytest.FixtureRequest,
    bash_host: tuple[str, Path],
    mock_llm_server_url: str,
) -> None:
    """The custom agent's session opens connected bash shells from the menu and Control+`."""
    base_url, workspace = bash_host
    set_fallback_mock_llm(mock_llm_server_url, _MODEL, _REPLY)
    page: Page = request.getfixturevalue("page")
    rail = page.get_by_role("complementary", name="Workspace")
    session_id = ""
    try:
        session_id = _start_from_landing(page, base_url, workspace, _create_custom_agent)
        _wait_until_idle_after_reply(page, base_url, session_id)
        open_right_rail(page)
        open_new = rail.get_by_role("button", name="Open new")
        expect(open_new).to_be_visible(timeout=30_000)
        open_new.click()
        shell_item = page.get_by_role("menuitem", name=_SHELL_ITEM)
        expect(shell_item).to_be_visible(timeout=30_000)
        shell_item.click()
        bash_tabs = rail.get_by_role("button", name=_BASH_TAB)
        expect(bash_tabs).to_have_count(1, timeout=60_000)
        first_view = rail.get_by_test_id("terminal-view").last
        expect(first_view).to_have_attribute("data-state", "connected", timeout=30_000)
        first_id = first_view.get_attribute("data-terminal-id")

        page.get_by_role("textbox", name="Message the agent").focus()
        page.keyboard.press("Control+Backquote")
        expect(bash_tabs).to_have_count(2, timeout=60_000)
        second_view = rail.locator(
            f'[data-testid="terminal-view"]:not([data-terminal-id="{first_id}"])'
        ).last
        expect(second_view).to_have_attribute("data-state", "connected", timeout=30_000)
    except AssertionError as error:
        try:
            facts = _session_facts(base_url, session_id) if session_id else "no session"
        except (httpx.HTTPError, ValueError) as diagnostics_error:
            facts = f"diagnostics unavailable: {diagnostics_error!r}"
        raise AssertionError(f"{error}; {facts}") from error
    finally:
        if session_id:
            httpx.delete(f"{base_url}/v1/sessions/{session_id}", timeout=10.0)
