"""Known native delivery refusals keep the original web input after reload."""

from __future__ import annotations

import contextlib
import json
import os
import shlex
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

import httpx
import pytest
from playwright.sync_api import Page, expect

from tests._helpers.native_session import create_native_session
from tests.e2e.test_claude_native_delivery_timeout_e2e import _FAKE_CLAUDE_TUI
from tests.e2e.test_native_terminal_start_error_log_correlation_e2e import (
    _bind_session,
    _ensure_claude_terminal,
    _native_stack,
)
from tests.e2e_ui.messages.test_message_render_parity import _ensure_chat_view

# Booting until the sentinel file appears, then a permission prompt; no composer
# is ever drawn, so the readiness gate waits and the prompt appears only once the
# message has been admitted. Keys are swallowed.
_PROMPT_AFTER_ADMISSION_TUI = """\
import os, select, sys, termios, tty

PROMPT = (
    "  Bash command\\n"
    "    rm -rf build\\n"
    "  Do you want to proceed?\\n"
    "  \\u276f 1. Yes\\n"
    "    2. Yes, and don't ask again for rm commands\\n"
    "    3. No, and tell Claude what to do differently (esc)\\n"
)
SENTINEL = sys.argv[1]
sys.stdout.write("\\x1b[2J\\x1b[H" + "Loading Claude Code...\\r\\n")
sys.stdout.flush()
fd = sys.stdin.fileno()
old = termios.tcgetattr(fd)
tty.setraw(fd)
try:
    shown = False
    while True:
        if not shown and os.path.exists(SENTINEL):
            sys.stdout.write("\\x1b[2J\\x1b[H" + PROMPT.replace("\\n", "\\r\\n"))
            sys.stdout.flush()
            shown = True
        ready, _, _ = select.select([fd], [], [], 0.05)
        if ready:
            data = os.read(fd, 1024)
            if not data or b"\\x03" in data:
                break
finally:
    termios.tcsetattr(fd, termios.TCSADRAIN, old)
"""

# The error code each refusal carries onto its items, and the headline the card shows for it.
_REFUSAL_CODES = {
    "target_publication_failed": "claude_terminal_not_advertised",
    "draft_not_accepted": "claude_message_not_accepted",
    "prompt_pending": "claude_prompt_pending",
}
_REFUSAL_HEADLINES = {
    "target_publication_failed": (
        "Message not sent: Claude Code's terminal wasn't ready to receive input."
    ),
    "draft_not_accepted": (
        "Claude Code didn't accept the message; it may still be in the input box."
    ),
    "prompt_pending": (
        "Message not sent: Claude Code is waiting for you to answer a prompt in its terminal."
    ),
}


@pytest.mark.parametrize("refusal", list(_REFUSAL_CODES))
@pytest.mark.parametrize(
    "delivery_timeout_s",
    [
        pytest.param(2.0, id="short-delivery-budget"),
        pytest.param(None, id="production-delivery-budget", marks=pytest.mark.nightly),
    ],
)
@pytest.mark.timeout(180)
def test_claude_refused_message_survives_reload(
    built_spa: None,
    page: Page,
    mock_llm_server_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    refusal: str,
    delivery_timeout_s: float | None,
) -> None:
    marker = f"refused-input-{uuid.uuid4().hex[:8]}"
    tui = tmp_path / "controlled-tui.py"
    tui.write_text(
        _PROMPT_AFTER_ADMISSION_TUI if refusal == "prompt_pending" else _FAKE_CLAUDE_TUI
    )
    prompt_sentinel = tmp_path / "prompt-appears"
    trigger = {
        "draft_not_accepted": marker,
        "prompt_pending": str(prompt_sentinel),
    }.get(refusal, "unused-trigger")
    script = (
        "#!/bin/sh\n"
        'if [ "$1" = "--version" ]; then echo "2.1.296 (Claude Code)"; exit 0; fi\n'
        # A TUI that reads the submit Enter but keeps the draft rejects the message;
        # one that stops reading may still run it, so it is not a refusal.
        f"exec {shlex.quote(sys.executable)} {shlex.quote(str(tui))} {shlex.quote(trigger)} 0 "
        "swallow-enter\n"
    )
    monkeypatch.setenv("OPENAI_BASE_URL", f"{mock_llm_server_url}/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "mock-key")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", mock_llm_server_url)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "mock-key")
    runner_env = {}
    observed_budget = tmp_path / "delivery-budget.json"
    publication_failure = tmp_path / "target-publication-failure"
    if delivery_timeout_s is not None or refusal in (
        "target_publication_failed",
        "prompt_pending",
    ):
        startup = tmp_path / "startup"
        startup.mkdir()
        startup_code = (
            "import json\n"
            "from pathlib import Path\n"
            "from omnigent.harnesses.claude_native import bridge\n"
        )
        if delivery_timeout_s is not None:
            startup_code += (
                f"bridge._SUBMIT_VERIFY_TIMEOUT_S = {delivery_timeout_s!r}\n"
                "inject = bridge.inject_user_message\n"
                "def short_inject(*args, **kwargs):\n"
                f"    kwargs['timeout_s'] = {delivery_timeout_s!r}\n"
                f"    Path({str(observed_budget)!r}).write_text(json.dumps(\n"
                "        {'target_wait_s': kwargs['timeout_s'], "
                "'submit_wait_s': bridge._SUBMIT_VERIFY_TIMEOUT_S}))\n"
                "    return inject(*args, **kwargs)\n"
                "bridge.inject_user_message = short_inject\n"
            )
        if refusal == "target_publication_failed":
            startup_code += (
                "publish = bridge.write_tmux_target\n"
                "def failing_publish(*args, **kwargs):\n"
                f"    failure = Path({str(publication_failure)!r})\n"
                "    if failure.exists():\n"
                "        failure.write_text('attempted')\n"
                "        raise PermissionError('injected target publication failure')\n"
                "    return publish(*args, **kwargs)\n"
                "bridge.write_tmux_target = failing_publish\n"
            )
        if refusal == "prompt_pending":
            # Shorten the hold a pending prompt gets before the turn fails.
            startup_code += (
                "from omnigent.inner import claude_native_executor\n"
                "claude_native_executor._MESSAGE_HOLD_S = 3.0\n"
            )
        (startup / "sitecustomize.py").write_text(startup_code)
        runner_env["PYTHONPATH"] = os.pathsep.join(
            [
                str(startup),
                str(Path(__file__).resolve().parents[3]),
                os.environ.get("PYTHONPATH", ""),
            ]
        )
    with (
        tempfile.TemporaryDirectory(prefix="omni-refusal-") as native_tmp,
        contextlib.ExitStack() as resources,
    ):
        monkeypatch.setenv("TMPDIR", native_tmp)
        stack = resources.enter_context(_native_stack(tmp_path, script, runner_env=runner_env))
        client = resources.enter_context(httpx.Client(trust_env=False, timeout=15))
        session = create_native_session(client, stack.base_url, harness="claude")
        session_id = session["session_id"]
        _bind_session(stack, session_id)
        ensured = _ensure_claude_terminal(stack, session_id)
        assert ensured.status_code == 200, ensured.text
        deadline = time.monotonic() + 20
        adverts = []
        while time.monotonic() < deadline:
            adverts = list(Path(native_tmp).rglob("tmux.json"))
            if adverts:
                break
            time.sleep(0.1)
        assert len(adverts) == 1
        advert = json.loads(adverts[0].read_text())
        if refusal == "target_publication_failed":
            # Block re-publication after launch so the missing target stays unavailable.
            publication_failure.write_text("armed")
            adverts[0].unlink()
        page.goto(f"{stack.base_url}/c/{session_id}")
        _ensure_chat_view(page)
        composer = page.get_by_label("Message the agent")
        composer.fill(marker)
        with page.expect_response(
            lambda response: response.request.method == "POST" and "/events" in response.url
        ) as posted:
            composer.press("Enter")
        if refusal == "prompt_pending":
            # The send was admitted (not buffered), so the prompt now pops up before typing.
            assert posted.value.json().get("status") != "buffered", posted.value.text()
            prompt_sentinel.touch()
        deadline = time.monotonic() + 80
        items = []
        while time.monotonic() < deadline:
            items = client.get(
                f"{stack.base_url}/v1/sessions/{session_id}/items",
                params={"order": "asc", "limit": 100},
            ).json()["data"]
            if any(item["type"] == "error" for item in items):
                break
            page.wait_for_timeout(100)
        assert any(item["type"] == "error" for item in items), stack.runner_log_tail()
        users = [item for item in items if item.get("role") == "user"]
        assert len(users) == 1 and marker in json.dumps(users[0])
        errors = [item for item in items if item["type"] == "error"]
        detail = json.dumps(errors)
        expected = {
            "target_publication_failed": "tmux target is not advertised",
            "draft_not_accepted": "draft is still in the input box",
            "prompt_pending": "Answer the pending Claude question or permission request",
        }[refusal]
        assert expected in detail, detail
        assert [error.get("code") for error in errors] == [_REFUSAL_CODES[refusal]], detail
        # Items carry no undelivered flag; the harness logs the refusal as not delivered.
        harness_logs = "".join(
            log.read_text() for log in (tmp_path / "home" / ".omnigent" / "logs").rglob("*.log")
        )
        assert "message not delivered" in harness_logs, stack.runner_log_tail()
        if refusal == "target_publication_failed":
            assert publication_failure.read_text() == "attempted"
        if delivery_timeout_s is not None:
            assert json.loads(observed_budget.read_text()) == {
                "target_wait_s": delivery_timeout_s,
                "submit_wait_s": delivery_timeout_s,
            }
        assert (
            not client.get(f"{stack.base_url}/v1/sessions/{session_id}")
            .json()
            .get("pending_inputs")
        )
        alive = subprocess.run(
            [
                "tmux",
                "-S",
                advert["socket_path"],
                "has-session",
                "-t",
                advert["tmux_target"].split(":")[0],
            ],
            capture_output=True,
            timeout=5,
        )
        assert alive.returncode == 0, alive.stderr.decode()
        page.reload()
        _ensure_chat_view(page)
        expect(
            page.locator('[data-testid="message-bubble"][data-role="user"]', has_text=marker)
        ).to_have_count(1)
        expect(page.get_by_test_id("error-pill")).to_have_count(1)
        expect(page.get_by_test_id("error-headline")).to_have_text(_REFUSAL_HEADLINES[refusal])
        (tmp_path / "persisted-items.json").write_text(json.dumps(items, indent=2))
