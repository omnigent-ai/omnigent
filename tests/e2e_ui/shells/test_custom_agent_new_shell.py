"""E2E: a custom agent's session can open a host shell from the Workspace rail.

A real host reports ``bash``. A Claude Code session offers it as "Shell (bash)" in the
rail's "+" ("Open new") menu; a session for an agent made with "Create custom agent"
on the same host should offer the same shell, from the menu and from Control+`.
Only the model is mocked.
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


def _choose_claude_code(page: Page, picker) -> None:
    picker.click()
    page.get_by_role("menuitem", name="Claude Code", exact=True).click()
    if picker.get_attribute("aria-expanded") == "true":
        page.keyboard.press("Escape")
    expect(page.locator("[data-radix-popper-content-wrapper]")).to_have_count(0)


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
    """Both sessions offer "Shell (bash)"; the custom agent's also opens one from Control+`."""
    base_url, workspace = bash_host
    set_fallback_mock_llm(mock_llm_server_url, _MODEL, _REPLY)
    page: Page = request.getfixturevalue("page")
    rail = page.get_by_role("complementary", name="Workspace")
    created: list[str] = []
    try:
        claude_session = _start_from_landing(page, base_url, workspace, _choose_claude_code)
        created.append(claude_session)
        open_right_rail(page)
        rail.get_by_role("button", name="Open new").click()
        shell_item = page.get_by_role("menuitem", name=re.compile(r"^Shell \(bash\)"))
        expect(shell_item).to_be_visible()
        page.wait_for_timeout(2_000)
        shell_item.click()
        expect(rail.get_by_role("button", name=_BASH_TAB)).to_be_visible(timeout=60_000)
        expect(rail.get_by_test_id("terminal-view").last).to_have_attribute(
            "data-state", "connected", timeout=30_000
        )
        page.wait_for_timeout(2_000)
        print(f"Claude Code session {claude_session}: {_session_facts(base_url, claude_session)}")

        custom_session = _start_from_landing(page, base_url, workspace, _create_custom_agent)
        created.append(custom_session)
        _wait_until_idle_after_reply(page, base_url, custom_session)
        open_right_rail(page)
        problems: list[str] = []
        open_new = rail.get_by_role("button", name="Open new")
        menu_items: list[str] = []
        if open_new.count():
            open_new.click()
            menu = page.get_by_role("menu")
            expect(menu).to_be_visible()
            menu_items = [item.inner_text() for item in menu.get_by_role("menuitem").all()]
            page.wait_for_timeout(2_500)
            page.keyboard.press("Escape")
        if not any(item.startswith("Shell") for item in menu_items):
            problems.append(f"the Open new menu offers no Shell item (items={menu_items})")

        page.get_by_role("textbox", name="Message the agent").focus()
        page.keyboard.press("Control+Backquote")
        page.wait_for_timeout(10_000)
        if rail.get_by_role("button", name=_BASH_TAB).count() == 0:
            problems.append("Control+` opened no shell tab after 10 s")
        facts = _session_facts(base_url, custom_session)
        print(f"custom agent session {custom_session}: {facts}")
        assert not problems, "; ".join(problems) + f"; {facts}"
    finally:
        for session_id in created:
            httpx.delete(f"{base_url}/v1/sessions/{session_id}", timeout=10.0)
