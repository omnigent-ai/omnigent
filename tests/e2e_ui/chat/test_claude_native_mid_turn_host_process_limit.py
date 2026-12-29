"""E2E: a Claude Code terminal the host's process limit kills mid-turn says so.

At the host's process and thread limit (``ulimit -u`` or a cgroup's
``pids.max``) every fork, ``posix_spawn`` and thread start fails with
``EAGAIN``: Claude Code's hooks stop starting and Claude Code aborts once it
cannot start a thread. The turn must fail with ``host_process_limit`` and its
remediation, not the generic ``required_terminal_exited``.

A dedicated server and runner launch the session's Claude Code terminal
through ``OMNIGENT_CLAUDE_PATH``. The stand-in draws Claude's framed ``❯``
input box, so the readiness gate delivers the composer message. Once the
message is submitted it lowers its own ``RLIMIT_NPROC`` to zero, prints the
kernel's real refusals of a ``/bin/sh`` spawn and a thread start the way
Claude's hook errors read, and aborts while the turn is in flight. It keeps
Claude's session status file, so a slow death is not read as a finished turn.
"""

from __future__ import annotations

import os
import shutil
import sys
from collections.abc import Iterator

import httpx
import pytest
from playwright.sync_api import Page, expect

from tests._helpers.server_runner import server_runner
from tests.e2e_ui.conftest import _create_native_claude_session
from tests.e2e_ui.messages.test_message_render_parity import _ensure_chat_view, _send

_TURN_OUTCOME_TIMEOUT_MS = 150_000
_ERROR_PILL = '[data-testid="error-pill"]'
_TITLE = "The host ran out of processes"
# Matches the browser suite's mock anthropic model.
_CLAUDE_MOCK_MODEL = "claude-sonnet-4-20250514"

# Stand-in for Claude Code: a raw-mode framed input box that shows the draft
# and empties on Enter, then spawn exhaustion and an abort mid-turn. Without a
# terminal (the runner's model probe) it just exits.
_FAKE_CLAUDE = r"""
import json, os, pathlib, re, resource, subprocess, sys, threading, time, tty

if not sys.stdin.isatty():
    sys.exit(1)
RULE = "\u2500" * 40
lines = ["Claude Code (stand-in)"]
config_dir = pathlib.Path(os.environ.get("CLAUDE_CONFIG_DIR") or pathlib.Path.home() / ".claude")
status_file = config_dir / "sessions" / f"{os.getpid()}.json"
status_file.parent.mkdir(parents=True, exist_ok=True)


def report(status):
    status_file.write_text(json.dumps({"kind": "interactive", "status": status}))


def draw(draft="", footer=""):
    body = "".join(f"{line}\r\n" for line in lines) + footer
    sys.stdout.write(f"\x1b[2J\x1b[H{body}{RULE}\r\n\u276f {draft}\r\n{RULE}")
    sys.stdout.flush()


report("idle")
tty.setraw(0)
draft = ""
draw()
while True:
    keys = re.sub(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b", "", os.read(0, 65536).decode())
    submitted = "\r" in keys
    for key in keys.split("\r")[0]:
        draft = "" if key == "\x15" else draft[:-1] if key == "\x7f" else draft + key
    draft = "".join(char for char in draft if char.isprintable())
    draw(draft)
    if submitted and draft:
        break
report("busy")
lines.append(f"> {draft}")
resource.setrlimit(resource.RLIMIT_NPROC, (0, resource.getrlimit(resource.RLIMIT_NPROC)[1]))
try:
    subprocess.run(["/bin/sh", "-c", "true"], check=False)
except OSError as exc:
    lines.append(f"PreToolUse:Bash hook error: {exc}")
try:
    threading.Thread(target=lambda: None).start()
except RuntimeError as exc:
    lines.append(f"Error: {exc}")
# Claude's spinner animates every frame, so the pane never goes quiet mid-turn.
for tick in range(50):
    glyph = "\u00b7\u2722\u2733\u2736\u273b\u273d"[tick % 6]
    draw(footer=f"\r\n{glyph} Working\u2026 ({tick // 5}s \u00b7 esc to interrupt)\r\n")
    time.sleep(0.2)
os.abort()
"""


@pytest.fixture
def process_limited_claude_session(
    built_spa: None,
    mock_llm_server_url: str,
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[tuple[str, str]]:
    """A claude-native session whose Claude Code stand-in hits the process limit mid-turn.

    :returns: ``(base_url, session_id)``.
    """
    if shutil.which("tmux") is None:
        pytest.skip("tmux is required for the claude-native terminal")
    if os.geteuid() == 0:
        pytest.skip("RLIMIT_NPROC does not limit root, so the kernel would not refuse")
    work = tmp_path_factory.mktemp("claude_process_limit")
    stand_in = work / "claude"
    stand_in.write_text(f"#!{sys.executable}\n{_FAKE_CLAUDE}", encoding="utf-8")
    stand_in.chmod(0o755)
    config_home = work / "config-home"
    config_home.mkdir()
    (config_home / "config.yaml").write_text(
        "providers:\n"
        "  mock-claude:\n"
        "    kind: key\n"
        "    default: [anthropic]\n"
        "    anthropic:\n"
        f'      base_url: "{mock_llm_server_url}"\n'
        '      api_key: "mock-key"\n'
        "      models:\n"
        f"        default: {_CLAUDE_MOCK_MODEL}\n"
    )
    env = {"OMNIGENT_CONFIG_HOME": str(config_home), "LLM_API_KEY": ""}
    with server_runner(work / "stack", server_env=env) as stack:
        stack.start_runner(env={**env, "OMNIGENT_CLAUDE_PATH": str(stand_in)})
        yield stack.base_url, _create_native_claude_session(stack.base_url, stack.runner_id)


@pytest.mark.timeout(300)
def test_claude_terminal_killed_by_process_limit_mid_turn_names_it(
    page: Page,
    process_limited_claude_session: tuple[str, str],
) -> None:
    """Journey: send a message; Claude Code dies mid-turn at the host's process limit."""
    base_url, session_id = process_limited_claude_session
    page.goto(f"{base_url}/c/{session_id}")
    _ensure_chat_view(page)

    _send(page, "Run a harmless command and report the result.")
    pill = page.locator(_ERROR_PILL).first
    expect(pill).to_contain_text(_TITLE, timeout=_TURN_OUTCOME_TIMEOUT_MS)

    # The reload-visible failure record: the session snapshot's last_task_error.
    with httpx.Client(trust_env=False) as client:
        snapshot = client.get(f"{base_url}/v1/sessions/{session_id}", timeout=10.0)
    snapshot.raise_for_status()
    error = snapshot.json().get("last_task_error") or {}
    assert error.get("code") == "host_process_limit", (
        f"Expected host_process_limit; got {error.get('code')!r}: "
        f"{str(error.get('message', ''))[:400]!r}"
    )
    assert error.get("title") == _TITLE, error
    assert "limit on processes and threads" in str(error.get("cause", "")), error
    assert error.get("remediation"), error
    expect(pill.get_by_role("button", name="Resume session")).to_be_visible()
