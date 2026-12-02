"""Recovering from a full session file-attachment quota in the web composer."""

from __future__ import annotations

import io
import re
import zipfile
from pathlib import Path

import pytest
from playwright.sync_api import Page, expect

from tests.e2e_ui.conftest import reset_mock_llm, set_fallback_mock_llm
from tests.e2e_ui.messages.test_message_render_parity import (
    _ASSISTANT,
    _USER,
    _WORKING,
    _ensure_chat_view,
)
from tests.e2e_ui.messages.test_native_claude_render_parity import (
    _CLAUDE_MOCK_MODEL,
    _open_terminal_view,
    _wait_terminal_connected,
)

_REPLY = "Received the archives."
_QUOTA_ERROR = "This session already holds 20 file attachments (limit 20)."
_SESSION_FILE_LIMIT = 20


def _write_archive(path: Path) -> Path:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(f"{path.stem}.txt", f"contents of {path.stem}\n")
    path.write_bytes(buffer.getvalue())
    return path


def _send_files(page: Page, files: list[Path], text: str) -> None:
    page.locator('input[type="file"][accept*="image/"]').first.set_input_files(
        [str(path) for path in files]
    )
    expect(page.get_by_role("button", name=f"Remove {files[-1].name}")).to_be_visible(
        timeout=30_000
    )
    page.get_by_label("Message the agent").fill(text)
    page.get_by_role("button", name="Send", exact=True).click()


@pytest.mark.timeout(600)
def test_full_attachment_quota_can_be_freed_from_the_session_ui(
    request: pytest.FixtureRequest,
    native_claude_mock_session: tuple[str, str],
    mock_llm_server_url: str,
    tmp_path: Path,
) -> None:
    base_url, session_id = native_claude_mock_session
    reset_mock_llm(mock_llm_server_url)
    set_fallback_mock_llm(mock_llm_server_url, "default", _REPLY)
    set_fallback_mock_llm(mock_llm_server_url, _CLAUDE_MOCK_MODEL, _REPLY)
    archives = [
        _write_archive(tmp_path / f"report-{index:02d}.zip")
        for index in range(1, _SESSION_FILE_LIMIT + 2)
    ]

    page: Page = request.getfixturevalue("page")
    page.goto(f"{base_url}/c/{session_id}")
    _open_terminal_view(page)
    _wait_terminal_connected(page)
    _ensure_chat_view(page)

    _send_files(page, archives[:_SESSION_FILE_LIMIT], "Here are twenty archives to review.")
    expect(page.locator(_ASSISTANT, has_text=_REPLY).first).to_be_visible(timeout=120_000)
    expect(page.locator(_WORKING)).to_have_count(0, timeout=60_000)

    _send_files(page, archives[-1:], "One more archive.")
    expect(page.get_by_text(_QUOTA_ERROR)).to_be_visible(timeout=30_000)

    # The error asks the user to remove a stored attachment; the UI must offer that,
    # either directly or behind a control that opens the session's attachments.
    attachments_control = page.get_by_role("button", name=re.compile(r"attachments", re.I))
    if attachments_control.count():
        attachments_control.first.click()
    remove_stored = page.get_by_role(
        "button", name=re.compile(r"(remove|delete)\b.*report-01\.zip", re.I)
    )
    expect(remove_stored.first).to_be_visible(timeout=15_000)
    remove_stored.first.click()
    confirm = page.get_by_role("button", name=re.compile(r"^(remove|delete)$", re.I))
    if confirm.count():
        confirm.first.click()

    failed_upload = page.get_by_role("button", name="Remove failed upload of report-21.zip")
    if failed_upload.count():
        failed_upload.click()
    _send_files(page, archives[-1:], "One more archive.")
    expect(page.locator(_USER).last.get_by_text("report-21.zip")).to_be_visible(timeout=30_000)
    expect(page.get_by_text(_QUOTA_ERROR)).to_have_count(0, timeout=30_000)
