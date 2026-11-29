"""E2E: a follow-up Claude Code's input box cannot take must not end the turn it is working."""

from __future__ import annotations

import contextlib
import os
import subprocess
import threading
import time
import uuid
from collections.abc import Iterator

import httpx
import pytest
from playwright.sync_api import Page, expect

from omnigent.harnesses.claude_native import bridge
from tests._helpers.polling import poll_until
from tests.e2e_ui.chat.test_native_claude_tasks import _call, _script_turn
from tests.e2e_ui.conftest import native_claude_mock_session_context
from tests.e2e_ui.messages.test_message_render_parity import _ASSISTANT, _ensure_chat_view, _send
from tests.e2e_ui.messages.test_native_claude_render_parity import (
    _open_terminal_view,
    _pane_text,
    _tmux_advert,
    _wait_terminal_connected,
)
from tests.harnesses.claude_native.test_claude_native_overdrawn_prompt import _pane_tty

pytestmark = pytest.mark.skipif(
    bool(os.environ.get("LLM_API_KEY")),
    reason="requires the mock LLM lane: the turn scripts an exact Bash call",
)


# The job must outlast the follow-up's whole readiness wait.
_JOB_S = 230
# Printed by the job; the command line Claude shows does not contain it.
_JOB_DONE = "LONG_JOB_DONE"
_READINESS_MARGIN_S = 20.0
_FOREIGN_LINE = "background refresh failed: certificate expired; retrying"


@contextlib.contextmanager
def _input_box_drawn_over(socket_path: str, target: str) -> Iterator[None]:
    """Keep another process's text over the pane's bottom rows, from the input box down."""
    rows = bridge._capture_pane(socket_path, target).splitlines()
    rules = [index for index, line in enumerate(rows) if bridge._is_box_rule(line)]
    assert len(rules) >= 2, f"no framed input box on screen: {rows!r}"
    height = int(
        subprocess.run(
            ["tmux", "-S", socket_path, "display-message", "-p", "-t", target, "#{pane_height}"],
            check=True,
            capture_output=True,
            text=True,
            timeout=5,
        ).stdout
    )
    # A repaint reprints Claude Code's frame lower in the pane, so cover every row below the box.
    payload = (
        "\x1b7"
        + "".join(f"\x1b[{row + 1};1H\x1b[2K{_FOREIGN_LINE}" for row in range(rules[-2], height))
        + "\x1b8"
    ).encode()
    stop = threading.Event()

    def draw() -> None:
        # Writing fails once the pane is closed and its tty is gone.
        with (
            contextlib.suppress(OSError),
            open(_pane_tty(socket_path, target), "wb", buffering=0) as terminal,
        ):
            while not stop.is_set():
                terminal.write(payload)
                stop.wait(0.002)

    writer = threading.Thread(target=draw, daemon=True)
    writer.start()
    try:
        poll_until(
            lambda: not bridge._claude_prompt_rendered(bridge._capture_pane(socket_path, target)),
            timeout_s=5.0,
            interval_s=0.05,
        )
        yield
    finally:
        stop.set()
        writer.join(timeout=5.0)


def _show_the_ended_turn(page: Page) -> tuple[bool, str]:
    """Hold the Terminal and Chat views on what the person sees once the pane is gone."""
    notice = page.get_by_text("The harness is not running.")
    with contextlib.suppress(AssertionError):
        expect(notice).to_be_visible(timeout=30_000)
    notice_shown = notice.is_visible()
    page.wait_for_timeout(4_000)
    _ensure_chat_view(page)
    pill = page.get_by_test_id("error-pill").last
    with contextlib.suppress(AssertionError):
        expect(pill).to_be_visible(timeout=30_000)
        pill.click()
        page.wait_for_timeout(4_000)
        return notice_shown, pill.inner_text()
    return notice_shown, ""


@pytest.mark.timeout(600)
def test_an_undeliverable_follow_up_keeps_the_working_turn(
    request: pytest.FixtureRequest,
    live_server: str,
    mock_llm_server_url: str,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    with native_claude_mock_session_context(
        live_server,
        mock_llm_server_url,
        tmp_path_factory,
        terminal_launch_args=["--allowedTools", "Bash"],
    ) as (base_url, session_id):
        marker = f"job{uuid.uuid4().hex[:8]}"
        final_reply = f"The long job finished ({marker})."
        follow_up = f"When it is done, also summarize the output (follow-up {marker})."
        _script_turn(
            mock_llm_server_url,
            marker,
            [
                {
                    "tool_calls": [
                        _call(
                            "Bash",
                            command=f"sleep {_JOB_S} && printf '%s_DONE\\n' LONG_JOB",
                            description="Run the long job",
                            timeout=300_000,
                        )
                    ]
                },
                {"text": final_reply},
            ],
            "Bash",
        )
        page = request.getfixturevalue("page")
        page.goto(f"{base_url}/c/{session_id}")
        _open_terminal_view(page)
        _wait_terminal_connected(page)
        _ensure_chat_view(page)
        _send(page, f"Context marker {marker}. Run the long job and tell me when it is done.")
        _open_terminal_view(page)
        poll_until(
            lambda: (
                f"sleep {_JOB_S}" in (pane := _pane_text(base_url, session_id))
                and "Running" in pane
            ),
            timeout_s=90.0,
        )
        advert = _tmux_advert(base_url, session_id)
        assert advert is not None
        socket_path, target = advert["socket_path"], advert["tmux_target"]
        job_started = time.monotonic()

        with _input_box_drawn_over(socket_path, target):
            page.wait_for_timeout(3_000)
            _ensure_chat_view(page)
            page.get_by_label("Message the agent").fill(follow_up)
            page.get_by_role("button", name="Send", exact=True).click()
            sent_at = time.monotonic()
            queued = page.get_by_test_id("composer-queued-strip").filter(has_text=follow_up)
            awaiting = page.get_by_test_id("message-awaiting-agent")
            expect(queued.or_(awaiting).first).to_be_visible(timeout=15_000)
            if queued.is_visible():
                queued.get_by_role("button", name="Send queued message now", exact=True).click()
                sent_at = time.monotonic()
            _open_terminal_view(page)
            while time.monotonic() - sent_at < (
                bridge._TMUX_READY_SLOW_BOOT_TIMEOUT_S + _READINESS_MARGIN_S
            ):
                if bridge._claude_pane_state(socket_path, target).alive is False:
                    ended_after = time.monotonic() - sent_at
                    status = httpx.get(f"{base_url}/v1/sessions/{session_id}", timeout=10).json()
                    notice_shown, error = _show_the_ended_turn(page)
                    pytest.fail(
                        f"Claude Code's pane closed {ended_after:.0f}s after the follow-up was "
                        f"sent, {time.monotonic() - job_started:.0f}s into its {_JOB_S}s "
                        f"Bash job; session status {status.get('status')!r}; terminal notice "
                        f"shown {notice_shown}; chat error {error!r}"
                    )
                page.wait_for_timeout(1_000)
            # The follow-up must have timed out undelivered, not slipped in during a repaint.
            _ensure_chat_view(page)
            pill = page.get_by_test_id("error-pill").last
            expect(pill).to_be_visible(timeout=30_000)
            pill.click()
            expect(pill).to_contain_text("did not become ready")
            expect(pill).to_contain_text("The message was not delivered.")

        poll_until(
            lambda: _JOB_DONE in _pane_text(base_url, session_id),
            timeout_s=_JOB_S + 60.0 - (time.monotonic() - job_started),
        )
        _ensure_chat_view(page)
        expect(page.locator(_ASSISTANT, has_text=final_reply).first).to_be_visible(timeout=120_000)
        expect(page.get_by_text(follow_up).first).to_be_visible()
