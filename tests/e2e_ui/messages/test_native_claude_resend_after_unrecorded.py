r"""E2E: a resent web message is not reported lost after an unrecorded first copy.

A hook refusal leaves the web message queued while its turn fails. The person
then resends the identical text, Claude records that resend, and a later,
different message is sent. The later message's transcript record used to
report the leftover copy of the resent text as "never recorded", although
Claude had recorded that text.

The journey drives the real claude-native stack (a live ``claude`` CLI in the
session terminal, fed by the in-process mock LLM). A workspace hook blocks only
the first prompt that carries the probe marker, so the first web send fails
and the resend goes through.
"""

from __future__ import annotations

import json
import shlex
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from playwright.sync_api import Page, expect

from tests.e2e_ui import conftest as ui_fixtures
from tests.e2e_ui.conftest import set_fallback_mock_llm

from .test_native_claude_shell_input import (  # noqa: F401 — autouse CLI availability guard
    _requires_mockable_claude,
)

_COMPOSER = "Send a message…"
_ASSISTANT = '[data-testid="message-bubble"][data-role="assistant"]'
_WORKING = '[data-testid="working-indicator"]'

# Must match the model in the mock anthropic provider config written by the
# native_claude_mock_session fixture (conftest._CLAUDE_MOCK_MODEL).
_CLAUDE_MOCK_MODEL = "claude-sonnet-4-20250514"
_REPLY = "Here is the reply to the probe."
_PROBE_MARKER = "RESEND-PROBE"
_LOST_CODE = "native_prompt_not_recorded"
_LOST_MESSAGE_TEXT = "never recorded this message"
_NOT_DELIVERED_TEXT = "Message not delivered"

# claude-native auto-launch + first-run pre-accept + first mock turn.
_FIRST_TURN_TIMEOUT_MS = 180_000

# Blocks only the first prompt carrying the probe marker. The state file marks
# that the refusal already happened, so the resend is allowed through.
_BLOCK_FIRST_PROBE_SCRIPT = f"""\
import json, pathlib, sys

payload = json.load(sys.stdin)
flag = pathlib.Path(__file__).with_name("probe-blocked.flag")
if {_PROBE_MARKER!r} in payload.get("prompt", "") and not flag.exists():
    flag.write_text("blocked\\n")
    print(json.dumps({{"decision": "block", "reason": "Synthetic first-send refusal."}}))
"""


def _send(page: Page, text: str) -> None:
    """Type *text* into the web composer and click Send.

    :param page: The Playwright page, on the session's chat surface.
    :param text: The message body to send.
    """
    composer = page.get_by_placeholder(_COMPOSER)
    expect(composer).to_be_visible(timeout=30_000)
    composer.fill(text)
    page.get_by_role("button", name="Send", exact=True).click()


def _ensure_chat_view(page: Page) -> None:
    """Switch the terminal-first native session to its chat bubble view.

    :param page: The Playwright page, on the session's chat surface.
    """
    toggle = page.get_by_test_id("view-mode-toggle")
    expect(toggle).to_be_visible(timeout=_FIRST_TURN_TIMEOUT_MS)
    segment = page.get_by_test_id("view-mode-chat")
    expect(segment).to_be_enabled(timeout=30_000)
    segment.click()


def _session_items(base_url: str, session_id: str) -> list[dict[str, object]]:
    """Return the session's canonical transcript items, oldest first.

    :param base_url: Spawned server base URL.
    :param session_id: The session/conversation id.
    :returns: Items from ``GET /v1/sessions/{id}/items``.
    """
    resp = httpx.get(
        f"{base_url}/v1/sessions/{session_id}/items",
        params={"limit": 100, "order": "asc"},
        timeout=15.0,
    )
    resp.raise_for_status()
    return list(resp.json().get("data", []))


def _write_probe_hook(workspace: Path) -> None:
    """Install a ``UserPromptSubmit`` hook that refuses only the first probe prompt.

    :param workspace: The session workspace; receives ``.claude/settings.json``.
    """
    claude_dir = workspace / ".claude"
    claude_dir.mkdir()
    hook_script = claude_dir / "block_first_probe.py"
    hook_script.write_text(_BLOCK_FIRST_PROBE_SCRIPT)
    command = f"{shlex.quote(sys.executable)} {shlex.quote(str(hook_script))}"
    (claude_dir / "settings.json").write_text(
        json.dumps(
            {"hooks": {"UserPromptSubmit": [{"hooks": [{"type": "command", "command": command}]}]}}
        )
    )


@pytest.mark.nightly
@pytest.mark.timeout(600)
def test_resend_of_unrecorded_message_is_not_reported_lost(
    request: pytest.FixtureRequest,
    page: Page,
    live_server: str,
    mock_llm_server_url: str,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
    claude_managed_settings: None,
) -> None:
    """A later message must not report a resent, recorded message as lost.

    :param request: Pytest request; the output dir receives the item snapshots.
    :param page: Playwright page (fresh context per test).
    :param live_server: Base URL of the spawned omnigent server.
    :param mock_llm_server_url: The mock LLM server base URL.
    :param tmp_path_factory: Pytest temp-path factory for the runner's state.
    :param monkeypatch: Used to place the session in the hook workspace.
    :param claude_managed_settings: Exposes the host's managed-settings chain.
    """
    set_fallback_mock_llm(mock_llm_server_url, "default", _REPLY)
    set_fallback_mock_llm(mock_llm_server_url, _CLAUDE_MOCK_MODEL, _REPLY)

    workspaces = ui_fixtures._REPO_ROOT / ".omnigent" / "e2e-hook-workspaces"
    workspaces.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(
        prefix="resend-after-unrecorded-", dir=workspaces
    ) as directory:
        workspace = Path(directory)
        _write_probe_hook(workspace)
        original_create = ui_fixtures.create_native_session

        def create_in_workspace(*args: Any, **kwargs: Any) -> dict[str, Any]:
            kwargs["metadata"] = {**kwargs.get("metadata", {}), "workspace": str(workspace)}
            return original_create(*args, **kwargs)

        monkeypatch.setattr(ui_fixtures, "create_native_session", create_in_workspace)
        with ui_fixtures.native_claude_mock_session_context(
            live_server, mock_llm_server_url, tmp_path_factory
        ) as (base_url, session_id):
            page.goto(f"{base_url}/c/{session_id}")
            _ensure_chat_view(page)

            # Warm-up turn: proves the composer -> bridge -> CLI -> mock -> transcript
            # pipeline is live before the probe is sent.
            _send(page, "hello")
            expect(page.locator(_ASSISTANT).first).to_be_visible(timeout=_FIRST_TURN_TIMEOUT_MS)
            expect(page.locator(_WORKING)).to_have_count(0, timeout=60_000)
            replies = page.locator(_ASSISTANT).count()

            # 1. The first probe is refused by the hook; its turn fails and the
            #    web copy stays queued, never recorded in the transcript.
            _send(page, f"{_PROBE_MARKER} please reply")
            deadline = time.monotonic() + 120.0
            while not (workspace / ".claude" / "probe-blocked.flag").exists():
                assert time.monotonic() < deadline, "the hook never refused the probe"
                time.sleep(0.5)
            expect(page.locator(_WORKING)).to_have_count(0, timeout=120_000)

            # 2. The person resends the identical text; Claude records this copy.
            _send(page, f"{_PROBE_MARKER} please reply")
            expect(page.locator(_ASSISTANT)).to_have_count(replies + 1, timeout=180_000)
            expect(page.locator(_WORKING)).to_have_count(0, timeout=60_000)
            replies = page.locator(_ASSISTANT).count()

            # 3. A different message: its transcript record jumps over the leftover copy.
            _send(page, "follow-up after the resend")
            expect(page.locator(_ASSISTANT)).to_have_count(replies + 1, timeout=180_000)
            expect(page.locator(_WORKING)).to_have_count(0, timeout=60_000)
            time.sleep(3.0)

            items = _session_items(base_url, session_id)
            output = Path(request.config.getoption("--output")) / request.node.name
            output.mkdir(parents=True, exist_ok=True)
            (output / "session-items.json").write_text(json.dumps(items, indent=2, default=str))

            lost = [
                item
                for item in items
                if item.get("type") == "error" and item.get("code") == _LOST_CODE
            ]
            assert lost == [], f"the resent message was reported as not delivered: {lost!r}"
            expect(page.get_by_text(_LOST_MESSAGE_TEXT)).to_have_count(0)
            expect(page.get_by_text(_NOT_DELIVERED_TEXT)).to_have_count(0)
