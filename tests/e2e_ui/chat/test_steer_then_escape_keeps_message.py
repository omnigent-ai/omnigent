"""E2E: a Codex steer interrupted with Esc is still delivered and answered."""

from __future__ import annotations

import contextlib
import json
import uuid

import httpx
import pytest
from playwright.sync_api import expect

from tests._helpers.polling import poll_until
from tests.e2e_ui.conftest import configure_mock_llm, reset_mock_llm, set_fallback_mock_llm
from tests.e2e_ui.messages.test_message_render_parity import _ASSISTANT, _USER, _ensure_chat_view
from tests.e2e_ui.messages.test_native_codex_render_parity import _CODEX_MOCK_MODEL

_COMPOSER_LABEL = "Message the agent"
_PENDING_STEER_HINT = "The agent will read this after its current step"


def _saved_user_messages_containing(base_url: str, session_id: str, text: str) -> int:
    response = httpx.get(
        f"{base_url}/v1/sessions/{session_id}/items", params={"limit": 1000}, timeout=10.0
    )
    response.raise_for_status()
    return sum(
        1
        for item in response.json()["data"]
        if item.get("type") == "message"
        and item.get("role") == "user"
        and text in json.dumps(item.get("content"))
    )


@pytest.mark.timeout(300)
def test_codex_steer_interrupted_with_escape_is_still_processed(
    request: pytest.FixtureRequest,
    native_codex_mock_session: tuple[str, str],
    mock_llm_server_url: str,
) -> None:
    base_url, session_id = native_codex_mock_session
    token = uuid.uuid4().hex[:8]
    first = f"first-{token} please work on this"
    steer = f"steer-{uuid.uuid4().hex[:8]} change of plan"
    answer = f"answered-{token}"
    reset_mock_llm(mock_llm_server_url)
    set_fallback_mock_llm(mock_llm_server_url, _CODEX_MOCK_MODEL, f"reply-{token}")
    # Codex resends the whole conversation, so the steer's turn also routes here.
    configure_mock_llm(
        mock_llm_server_url,
        [{"text": f"held-{token}", "block": True}, {"text": answer}],
        key=f"held-{token}",
        match=token,
        required_tools=["exec_command"],
    )
    try:
        page = request.getfixturevalue("page")
        page.add_init_script("localStorage.setItem('omnigent:background-session-titles', 'off')")
        page.goto(f"{base_url}/c/{session_id}")
        _ensure_chat_view(page)
        assert page.evaluate("localStorage.getItem('omnigent:always-steer')") in (None, "true")
        composer = page.get_by_label(_COMPOSER_LABEL)
        expect(composer).to_be_editable(timeout=60_000)
        composer.fill(first)
        composer.press("Enter")
        expect(page.get_by_role("button", name="Interrupt", exact=True)).to_be_visible(
            timeout=90_000
        )
        gate_url = f"{mock_llm_server_url}/gate/pending"
        poll_until(lambda: httpx.get(gate_url, timeout=5.0).json()["pending"], timeout_s=90.0)

        composer.fill(steer)
        composer.press("Enter")
        steer_bubble = page.locator(_USER, has_text=steer)
        expect(steer_bubble).to_contain_text(_PENDING_STEER_HINT, timeout=30_000)
        composer.press("Escape")

        # The held reply never finishes, so this answer means the interrupt let the steer run.
        expect(page.locator(_ASSISTANT, has_text=answer)).to_be_visible(timeout=60_000)
        expect(steer_bubble).to_have_count(1)
        expect(steer_bubble).not_to_contain_text(_PENDING_STEER_HINT)
        expect(composer).to_have_value("")

        page.reload()
        expect(steer_bubble).to_have_count(1, timeout=30_000)
        expect(page.locator(_ASSISTANT, has_text=answer)).to_be_visible(timeout=30_000)
        assert _saved_user_messages_containing(base_url, session_id, steer) == 1
    finally:
        with contextlib.suppress(httpx.HTTPError):
            httpx.post(f"{mock_llm_server_url}/gate/release", timeout=5.0)
