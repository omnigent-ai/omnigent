"""Browser e2e: Chat tells the user when Codex's terminal is parked on "Hooks need review"."""

from __future__ import annotations

import json
import subprocess
import uuid
from pathlib import Path

import httpx
import pytest
from playwright.sync_api import expect

from tests._helpers.polling import poll_until
from tests.e2e_ui.chat.test_codex_plan_clear_context_terminal import _pane_text, _terminal_id
from tests.e2e_ui.conftest import (
    configure_mock_llm,
    native_codex_mock_session_context,
    reset_mock_llm,
    set_fallback_mock_llm,
)
from tests.e2e_ui.messages.test_message_render_parity import (
    _ASSISTANT,
    _WORKING,
    _ensure_chat_view,
    _send,
)
from tests.e2e_ui.messages.test_native_codex_render_parity import (
    _CODEX_MOCK_MODEL,
    _open_terminal_view,
    _type_into_tui,
    _wait_terminal_connected,
)

_TURN_TIMEOUT_MS = 90_000
_HOOK_REVIEW = "Hooks need review"
_CHAT_NOTICE = "Codex's terminal is waiting for you to review hooks"
_NOTICE_TIMEOUT_MS = 30_000


def _terminals_stopped(base_url: str, session_id: str) -> bool:
    response = httpx.get(f"{base_url}/v1/sessions/{session_id}/resources", timeout=10.0)
    response.raise_for_status()
    terminals = [row for row in response.json()["data"] if row.get("type") == "terminal"]
    return not any((row.get("metadata") or {}).get("running") for row in terminals)


def _pane_shows(base_url: str, session_id: str, wanted: str) -> bool:
    try:
        terminal_id = _terminal_id(base_url, session_id)
    except StopIteration:
        return False
    return wanted in _pane_text(base_url, session_id, terminal_id)


@pytest.mark.timeout(420)
def test_chat_surfaces_codex_hook_review_prompt(
    request: pytest.FixtureRequest,
    live_server: str,
    mock_llm_server_url: str,
    tmp_path_factory: pytest.TempPathFactory,
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "project"
    workspace.mkdir()
    subprocess.run(["git", "init", "-q", str(workspace)], check=True)
    uniq = uuid.uuid4().hex[:6]
    first_reply, second_reply = f"first-{uniq}", f"second-{uniq}"
    reset_mock_llm(mock_llm_server_url)
    for reply in (first_reply, second_reply):
        configure_mock_llm(mock_llm_server_url, [{"text": reply}], key=reply, match=reply)
    set_fallback_mock_llm(mock_llm_server_url, _CODEX_MOCK_MODEL, "")

    with native_codex_mock_session_context(
        live_server, mock_llm_server_url, tmp_path_factory, workspace=workspace
    ) as (base_url, session_id):
        httpx.patch(
            f"{base_url}/v1/sessions/{session_id}", json={"title": "Codex session"}, timeout=10.0
        ).raise_for_status()
        page = request.getfixturevalue("page")
        page.goto(f"{base_url}/c/{session_id}")
        _open_terminal_view(page)
        _wait_terminal_connected(page)
        _ensure_chat_view(page)
        _send(page, f"Reply with {first_reply}")
        expect(page.locator(_ASSISTANT, has_text=first_reply).first).to_be_visible(
            timeout=_TURN_TIMEOUT_MS
        )
        expect(page.locator(_WORKING)).to_have_count(0, timeout=_TURN_TIMEOUT_MS)
        chat_notice = page.locator(
            "[data-chat-surface] [data-testid=error-headline]", has_text=_CHAT_NOTICE
        )
        expect(chat_notice).to_have_count(0)

        (workspace / ".codex").mkdir()
        (workspace / ".codex" / "hooks.json").write_text(
            json.dumps({"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "true"}]}]}})
        )
        _open_terminal_view(page)
        _wait_terminal_connected(page)
        _type_into_tui(page, "/quit")
        poll_until(lambda: _terminals_stopped(base_url, session_id), timeout_s=30.0)

        _ensure_chat_view(page)
        _send(page, f"Reply with {second_reply}")
        poll_until(
            lambda: _pane_shows(base_url, session_id, _HOOK_REVIEW),
            timeout_s=90.0,
            interval_s=2.0,
        )
        _open_terminal_view(page)
        _wait_terminal_connected(page)

        _ensure_chat_view(page)
        expect(chat_notice.first).to_be_visible(timeout=_NOTICE_TIMEOUT_MS)
