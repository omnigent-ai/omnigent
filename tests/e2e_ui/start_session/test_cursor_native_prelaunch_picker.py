"""E2E: New Chat lists the selected host's Cursor models before the first message.

Real ``omnigent host`` with a signed-in ``cursor-agent`` double, real server route and SPA."""

from __future__ import annotations

import os
import re
import shutil
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
from playwright.sync_api import Locator, Page, expect

from omnigent.harnesses.cursor_native.main import parse_cursor_cli_model_options
from tests._helpers.host import Host, isolated_host
from tests.e2e_ui.start_session.test_native_picker_cli_parity import (
    _MODELS_SECTION_TESTID,
    _dismiss_setup_review,
    _open_agent_menu,
)

_HOST_READY_TIMEOUT_S = 180.0
_CATALOG_TIMEOUT_MS = 60_000

_CURSOR_MODELS_OUTPUT = (
    "Available models\n\n"
    + "\n".join(
        (
            "auto - Auto (default)",
            "gpt-5.2 - GPT-5.2",
            "gpt-5.2-high - GPT-5.2 High",
            "claude-4.5-sonnet - Claude 4.5 Sonnet",
            "claude-4.5-sonnet-thinking - Claude 4.5 Sonnet Thinking",
            "gemini-3-pro - Gemini 3 Pro",
            "composer-1 - Composer 1 (current)",
        )
    )
    + "\n"
)

# Stands in for a signed-in Cursor CLI; the real one cannot list models without a login.
_CURSOR_AGENT_DOUBLE = Path(__file__).with_name("cursor_agent_double.py")


@pytest.fixture(scope="module")
def cursor_host(live_server: str, tmp_path_factory: pytest.TempPathFactory) -> Iterator[Host]:
    """An online host of ``live_server`` whose ``cursor-agent`` is the signed-in double."""
    root = tmp_path_factory.mktemp("cursor_host")
    stub_bin = root / "bin"
    stub_bin.mkdir()
    shutil.copy(_CURSOR_AGENT_DOUBLE, stub_bin / "cursor-agent")
    (stub_bin / "cursor-agent").chmod(0o755)
    (stub_bin / "models.txt").write_text(_CURSOR_MODELS_OUTPUT)
    env = {
        "PATH": f"{stub_bin}{os.pathsep}{os.environ['PATH']}",
        "CURSOR_AGENT_DOUBLE_MODELS_FILE": str(stub_bin / "models.txt"),
    }
    with (
        httpx.Client(base_url=live_server, timeout=10) as client,
        isolated_host(root / "host", live_server, env=env) as host,
    ):
        row = host.wait_online(client, timeout=_HOST_READY_TIMEOUT_S)
        readiness = (row.get("configured_harnesses") or {}).get("cursor-native")
        assert readiness is True, f"cursor-native readiness {readiness!r}"
        yield host


def _agent_id(base_url: str, name: str) -> str:
    rows = httpx.get(f"{base_url}/v1/agents", timeout=10).json().get("data", [])
    for row in rows:
        if row.get("name") == name:
            return str(row["id"])
    raise AssertionError(f"{name!r} is not offered by {base_url}/v1/agents")


def _cursor_row(page: Page, agent_id: str) -> Locator:
    _open_agent_menu(page)
    row = page.get_by_test_id(f"new-chat-landing-agent-{agent_id}")
    if row.count() == 0:
        page.get_by_test_id("new-chat-landing-harness-more").click()
    expect(row).to_be_visible(timeout=10_000)
    return row


def test_new_chat_offers_the_hosts_cursor_models_before_launch(
    request: pytest.FixtureRequest, live_server: str, cursor_host: Host
) -> None:
    """Selecting Cursor offers Edit → Models from the host's cursor-agent catalog."""
    cursor_id = _agent_id(live_server, "cursor-native-ui")
    expected = [row["id"] for row in parse_cursor_cli_model_options(_CURSOR_MODELS_OUTPUT)]

    page: Page = request.getfixturevalue("page")
    page.goto(live_server)
    expect(page.get_by_test_id("new-chat-landing-input")).to_be_visible(timeout=30_000)
    _dismiss_setup_review(page)
    page.get_by_test_id("new-chat-landing-workspace-chip").click()
    page.get_by_test_id("new-chat-landing-workspace-open-folder").click()
    expect(page.get_by_test_id("workspace-picker")).to_be_visible(timeout=30_000)
    page.get_by_test_id("workspace-picker-select").click()
    expect(page.get_by_test_id("workspace-picker")).to_be_hidden()

    _cursor_row(page, cursor_id).click()
    # The trigger's accessible label names the picked harness once the pick applies.
    expect(page.get_by_test_id("new-chat-landing-agent-select")).to_have_attribute(
        "aria-label", re.compile(r"^Cursor\b"), timeout=10_000
    )
    if page.get_by_role("menu").count():
        page.keyboard.press("Escape")

    # Reopen the picker on the selected Cursor row: its Edit entry lists the host's models.
    _cursor_row(page, cursor_id)
    page.get_by_test_id(f"new-chat-landing-agent-config-{cursor_id}").get_by_text(
        "Edit", exact=True
    ).click()
    expect(page.get_by_test_id(_MODELS_SECTION_TESTID)).to_be_visible(timeout=_CATALOG_TIMEOUT_MS)
    for model_id in expected:
        expect(page.get_by_test_id(f"new-chat-landing-agent-model-{model_id}")).to_be_visible(
            timeout=_CATALOG_TIMEOUT_MS
        )

    # The same host route serves exactly what the CLI prints, before any session exists.
    response = httpx.get(
        f"{live_server}/v1/hosts/{cursor_host.host_id}/harnesses/cursor-native/model-options",
        timeout=60,
    )
    assert response.status_code == 200, response.text[:300]
    assert {row["id"] for row in response.json()["models"]} == set(expected)
