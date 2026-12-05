"""A pending plan must preserve a Chat follow-up until an answer or Stop."""

from __future__ import annotations

import contextlib
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

import httpx
import pytest

from tests._helpers.host import isolated_host
from tests._helpers.live_server import isolated_local_server
from tests._helpers.native_session import create_native_session
from tests._helpers.polling import poll_until
from tests._helpers.providers import isolate_provider_resolution
from tests._helpers.session import send_user_text
from tests.e2e.test_claude_native_delivery_timeout_e2e import _FAKE_CLAUDE_TUI
from tests.e2e.test_claude_native_sign_in_hold_e2e import _items, _pane, _sent
from tests.e2e.test_native_terminal_start_error_log_correlation_e2e import _ZeroBusCapture
from tests.harnesses.claude_native.test_claude_native_pending_prompt import (
    _WRAPPED_READY_PLAN_QUESTION,
)

pytestmark = [
    pytest.mark.skipif(shutil.which("tmux") is None, reason="requires tmux"),
    pytest.mark.min_runner_version("0.25.0"),
    pytest.mark.timeout(180),
]

_PLAN_GATE = r"""
import os, sys, termios, tty

input_descriptor = sys.stdin.fileno()
saved_terminal = termios.tcgetattr(input_descriptor)
tty.setraw(input_descriptor)
sys.stdout.write("\x1b[2J\x1b[H" + PLAN.replace("\n", "\r\n"))
sys.stdout.flush()
answer = bytearray()
try:
    while not answer.endswith(b"2\r"):
        received = os.read(input_descriptor, 1)
        if not received or received in (b"\x03", b"\x04"):
            raise SystemExit(130)
        with open(JOURNAL, "ab") as journal:
            journal.write(received)
        if received == b"\x1b":
            break
        answer.extend(received)
finally:
    termios.tcsetattr(input_descriptor, termios.TCSANOW, saved_terminal)
"""


def _has_buffered_prompt(capture: _ZeroBusCapture, session_id: str) -> bool:
    return any(
        row.get("session_id") == session_id
        and "buffering message for pending Claude prompt" in str(row.get("message", ""))
        for row in capture.rows()
    )


@pytest.mark.parametrize("finish", ["answer", "stop"])
def test_plan_approval_holds_the_original_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, finish: str
) -> None:
    isolate_provider_resolution(monkeypatch, tmp_path / "client-config")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-config"))
    journal = tmp_path / "input-bytes"
    journal.touch()
    peer = tmp_path / "peer.py"
    plan = _WRAPPED_READY_PLAN_QUESTION.replace("─" * 80, "─" * 30)
    peer.write_text(
        f"PLAN = {plan!r}\nJOURNAL = {str(journal)!r}\n" + _PLAN_GATE + _FAKE_CLAUDE_TUI
    )
    binary_dir = tmp_path / "bin"
    binary_dir.mkdir()
    launcher = binary_dir / "claude"
    launcher.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "--version" ]; then echo "2.1.296 (Claude Code)"; exit 0; fi\n'
        'case "$1" in -p|--print) exit 0 ;; auth) echo \'{"loggedIn":true}\'; exit 0 ;; esac\n'
        f"exec {shlex.join([sys.executable, str(peer), 'unused-trigger', '0'])}\n"
    )
    launcher.chmod(0o755)
    marker = f"held-plan-{uuid.uuid4().hex[:12]}"
    probe = f"after-stop-{uuid.uuid4().hex[:12]}"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    with (
        tempfile.TemporaryDirectory(prefix="plan-pty-", dir="/tmp") as terminal_root,
        contextlib.closing(_ZeroBusCapture()) as capture,
        isolated_local_server(
            tmp_path / "server",
            env={"CODEX_HOME": None, "CODEX_API_KEY": None, "OPENAI_API_KEY": None},
        ) as base_url,
        httpx.Client(base_url=base_url, trust_env=False, timeout=60) as client,
        isolated_host(
            tmp_path / "host",
            base_url,
            env={
                "PATH": f"{binary_dir}{os.pathsep}{os.environ.get('PATH', '')}",
                "OMNIGENT_HARNESS_TMP_PARENT": terminal_root,
                "TMPDIR": terminal_root,
                "OMNIGENT_DEBUG_LOG_CLIENT_ID": "test-client",
                "OMNIGENT_DEBUG_LOG_CLIENT_SECRET": "test-secret",
                "OMNIGENT_DEBUG_LOG_WORKSPACE_URL": capture.base_url,
                "OMNIGENT_DEBUG_LOG_ENDPOINT": capture.insert_url,
                "ANTHROPIC_API_KEY": "test-key",
                "ANTHROPIC_BASE_URL": "http://127.0.0.1:9",
                "OPENAI_API_KEY": None,
                "OPENAI_BASE_URL": None,
                "CODEX_HOME": None,
                "CODEX_API_KEY": None,
                "ANTHROPIC_AUTH_TOKEN": None,
            },
        ) as host,
        contextlib.ExitStack() as terminals,
    ):
        host.wait_online(client)
        session = create_native_session(
            client,
            base_url,
            harness="claude",
            metadata={"host_id": host.host_id, "workspace": str(workspace)},
        )
        session_id = session["session_id"]
        send_user_text(client, session_id=session_id, text=marker)
        adverts: list[Path] = []

        def pane_is_advertised() -> bool:
            adverts[:] = list(Path(terminal_root).rglob("tmux.json"))
            return bool(adverts)

        poll_until(pane_is_advertised, timeout_s=45, interval_s=0.2)
        advert = json.loads(adverts[0].read_text())
        assert Path(advert["socket_path"]).resolve().is_relative_to(Path(terminal_root).resolve())
        terminals.callback(
            subprocess.run,
            ["tmux", "-S", advert["socket_path"], "kill-server"],
            check=False,
            capture_output=True,
            timeout=5,
        )
        poll_until(lambda: "Would you like to proceed?" in _pane(advert), timeout_s=30)
        poll_until(
            lambda: _has_buffered_prompt(capture, session_id),
            timeout_s=30,
        )
        assert journal.read_bytes() == b""
        assert marker not in _pane(advert)
        if finish == "stop":
            client.post(
                f"/v1/sessions/{session_id}/events", json={"type": "interrupt", "data": {}}
            ).raise_for_status()
        else:
            subprocess.run(
                [
                    "tmux",
                    "-S",
                    advert["socket_path"],
                    "send-keys",
                    "-t",
                    advert["tmux_target"],
                    "2",
                    "Enter",
                ],
                check=True,
                timeout=5,
            )
        poll_until(lambda: "Would you like to proceed?" not in _pane(advert), timeout_s=15)
        assert journal.read_bytes() == (b"\x1b" if finish == "stop" else b"2\r")
        if finish == "stop":
            send_user_text(client, session_id=session_id, text=probe)
        expected = probe if finish == "stop" else marker
        poll_until(lambda: expected in _sent(_pane(advert)), timeout_s=45, interval_s=0.2)
        assert _sent(_pane(advert)) == [expected]
        failures = [
            item
            for item in _items(client, base_url, session_id)
            if item["type"] == "error" and item.get("level") != "info"
        ]
        assert not failures, failures
