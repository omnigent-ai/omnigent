"""Diagnosis only, never merged: holds the turn back with its hook and records which request
reaches the model first, the turn's or the title's."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from playwright.sync_api import Page, expect

from tests.e2e_ui import conftest as fixtures
from tests.e2e_ui.messages.test_message_render_parity import _ensure_chat_view, _send
from tests.e2e_ui.messages.test_native_codex_render_parity import (
    _open_terminal_view,
    _wait_terminal_connected,
)

_TMP: dict[str, Path] = {}


@pytest.fixture(autouse=True, scope="module")
def _slow_prompt_hook() -> Any:
    original = fixtures._write_codex_unknown_version_shim

    def write(server_tmp: Path, *args: Any, **kwargs: Any) -> Path:
        _TMP["dir"] = server_tmp
        hooks = server_tmp / "source-codex-home" / "hooks.json"
        text = hooks.read_text(encoding="utf-8")
        command = f"cat >> {server_tmp}/hook.log; date >> {server_tmp}/hook.log; sleep 12"
        hooks.write_text(text.replace("/usr/bin/true", command), encoding="utf-8")
        return original(server_tmp, *args, **kwargs)

    fixtures._write_codex_unknown_version_shim = write
    yield
    fixtures._write_codex_unknown_version_shim = original


@pytest.mark.timeout(280)
@pytest.mark.parametrize("mocked_native_codex_session", ["gpt-5.4"], indirect=True)
def test_report(page: Page, mocked_native_codex_session: Any) -> None:
    session = mocked_native_codex_session
    page.goto(f"{session.base_url}/c/{session.session_id}")
    _open_terminal_view(page)
    _wait_terminal_connected(page)
    _ensure_chat_view(page)
    _send(page, "Process this first web message without waiting for terminal input.")
    page.wait_for_timeout(50_000)
    expect(page.locator("main").first).to_be_visible()
    lines = [
        "title" if "user_message" in str(r["body"]["input"]) else "turn"
        for r in session.sidecar.requests(min_count=1, timeout_ms=1_000)
    ]
    hook = _TMP["dir"] / "hook.log"
    print("\nWHO", lines, "assistant:", page.locator('[data-role="assistant"]').all_inner_texts())
    print("WHO hook:", hook.read_text()[-600:] if hook.exists() else "never ran")
    for name in ("server.log", "runner.log"):
        text = (_TMP["dir"] / name).read_text(errors="replace")
        print("\n".join(f"WHO {line[:260]}" for line in text.splitlines() if " title" in line))
    pytest.fail("report")
