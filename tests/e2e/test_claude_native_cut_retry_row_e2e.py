"""E2E: a rejected-retry row cut to the pane width reaches the server with its full error.

A real server and runner run end to end. The runner launches the session's Claude
pane in tmux with the real bridge settings, hooks and debug file. A STAND-IN
``claude`` executable (a test double for Claude Code; no model or provider calls)
does what Claude Code does when a request is rejected:

- it runs the bridge's real UserPromptSubmit hook command when the web message is
  submitted;
- it logs the attempt to its ``--debug-file``, as Claude Code 2.1.3xx does; and
- it shows the spinner row cut to the pane width.

The runner's real forwarder must then fail the turn with the full text. The
before/after outcome is read back through the HTTP session API.
"""

from __future__ import annotations

import contextlib
import os
import shlex
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN
from tests._helpers.native_session import create_native_session
from tests._helpers.server_runner import server_runner
from tests._helpers.session import send_user_text

# The runner reports the logged text from 0.27.0; the runner-compat CI pins older runners.
pytestmark = [
    pytest.mark.posix_only,
    pytest.mark.min_runner_version("0.27.0"),
    pytest.mark.skipif(shutil.which("tmux") is None, reason="requires tmux"),
]

_REPO_ROOT = Path(__file__).resolve().parents[2]
FULL_ERROR = (
    '403 Budget "example-budget" has reached its limit. '
    "To continue, contact an admin to increase the budget or use a different budget."
)
CUT_ROW = "✻ 403 Budget… · Retrying in 2s · attempt 3/10"

_STANDIN_TUI = r"""
import datetime, json, os, subprocess, sys, termios, tty, uuid

FULL_ERROR = %(full)r
CUT_ROW = %(row)r
LOG_ATTEMPT = %(attempt)d
LOG_STATUS = %(status)d
LOG_OFFSET_S = %(offset)f
args = sys.argv[1:]

def now():
    return datetime.datetime.now(datetime.UTC)

def arg(name):
    if name not in args or args.index(name) + 1 >= len(args):
        return None
    return args[args.index(name) + 1]

def hooks(event):
    raw = arg("--settings")
    if raw is None:
        return []
    settings = json.loads(open(raw).read() if os.path.exists(raw) else raw)
    groups = settings.get("hooks", {}).get(event, [])
    return [h["command"] for g in groups for h in g.get("hooks", []) if h.get("type") == "command"]

claude_session = arg("--session-id") or arg("--resume") or str(uuid.uuid4())
transcript = os.path.join(os.getcwd(), ".standin-claude", claude_session + ".jsonl")
os.makedirs(os.path.dirname(transcript), exist_ok=True)
open(transcript, "a").close()

def run_hooks(event, extra):
    payload = {"session_id": claude_session, "transcript_path": transcript, "cwd": os.getcwd(),
               "hook_event_name": event, **extra}
    for command in hooks(event):
        subprocess.run(["bash", "-c", command], input=json.dumps(payload), text=True,
                       capture_output=True, timeout=30)

def render(lines):
    sys.stdout.write("\x1b[2J\x1b[H")
    for line in lines:
        sys.stdout.write(line + "\r\n")
    sys.stdout.flush()

RULE = "─" * 30
fd = sys.stdin.fileno()
old = termios.tcgetattr(fd)
tty.setraw(fd)
run_hooks("SessionStart", {"source": "startup"})
draft = []
render([RULE, "❯ ", RULE])
try:
    while True:
        data = os.read(fd, 1)
        if not data or data[0] == 3:
            break
        byte = data[0]
        if byte == 13 and draft:
            prompt = "".join(draft)
            draft = []
            with open(transcript, "a") as fh:
                fh.write(json.dumps({
                    "type": "user", "uuid": str(uuid.uuid4()), "parentUuid": None,
                    "sessionId": claude_session, "cwd": os.getcwd(), "isSidechain": False,
                    "timestamp": now().isoformat().replace("+00:00", "Z"),
                    "message": {"role": "user", "content": prompt},
                }) + "\n")
            run_hooks("UserPromptSubmit", {"prompt": prompt})
            debug_file = arg("--debug-file")
            if debug_file:
                stamp = now() + datetime.timedelta(seconds=LOG_OFFSET_S)
                stamp = stamp.isoformat(timespec="milliseconds").replace("+00:00", "Z")
                with open(debug_file, "a") as fh:
                    fh.write(f"{stamp} [ERROR] API error (attempt {LOG_ATTEMPT}/11): {LOG_STATUS} "
                             + FULL_ERROR + "\n")
            render(["❯ " + prompt, "", CUT_ROW, RULE, "❯ ", RULE])
            continue
        if byte < 0x20:
            continue
        draft.append(chr(byte))
        render([RULE, "❯ " + "".join(draft), RULE])
finally:
    termios.tcsetattr(fd, termios.TCSADRAIN, old)
"""


def _claude_standin(tui: Path) -> str:
    return (
        "#!/bin/sh\n"
        'if [ "$1" = "--version" ]; then echo "2.1.325 (Claude Code)"; exit 0; fi\n'
        'case "$1" in -p|--print) exit 0 ;; -*) ;; ?*) exit 0 ;; esac\n'
        f'exec {shlex.quote(sys.executable)} {shlex.quote(str(tui))} "$@"\n'
    )


def _failed_turn(client: httpx.Client, session_id: str, timeout_s: float) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_s
    snapshot: dict[str, Any] = {}
    while time.monotonic() < deadline:
        snapshot = client.get(f"/v1/sessions/{session_id}").json()
        if snapshot.get("status") == "failed":
            return snapshot
        time.sleep(0.5)
    raise AssertionError(f"the turn never failed: status={snapshot.get('status')}")


@pytest.mark.timeout(300)
@pytest.mark.parametrize(
    ("attempt", "status", "offset_s", "expect_full"),
    [
        pytest.param(3, 403, 0.0, True, id="same-attempt"),
        pytest.param(2, 403, 0.0, False, id="other-attempt"),
        pytest.param(3, 401, 0.0, False, id="other-status"),
        # Stamped before the UserPromptSubmit hook recorded this turn: another turn's record.
        pytest.param(3, 403, -30.0, False, id="before-this-prompt"),
        pytest.param(3, 403, 30.0, False, id="future-stamp"),
    ],
)
def test_cut_rejected_retry_row_reports_the_full_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    attempt: int,
    status: int,
    offset_s: float,
    expect_full: bool,
) -> None:
    tui = tmp_path / "claude-standin.py"
    tui.write_text(
        _STANDIN_TUI
        % {
            "full": FULL_ERROR,
            "row": CUT_ROW,
            "attempt": attempt,
            "status": status,
            "offset": offset_s,
        }
    )
    stub_bin = tmp_path / "bin"
    stub_bin.mkdir()
    (stub_bin / "claude").write_text(_claude_standin(tui))
    (stub_bin / "claude").chmod(0o755)
    with (
        tempfile.TemporaryDirectory(prefix="omni-cut-") as native_tmp,
        contextlib.ExitStack() as resources,
    ):
        monkeypatch.setenv("TMPDIR", native_tmp)
        stack = resources.enter_context(server_runner(tmp_path / "stack", poll_interval=0.1))
        client = resources.enter_context(
            httpx.Client(base_url=stack.base_url, timeout=30, trust_env=False)
        )
        stack.start_runner(
            cwd=_REPO_ROOT,
            env={
                "PATH": f"{stub_bin}{os.pathsep}{os.environ.get('PATH', '')}",
                "OMNIGENT_HARNESS_STDERR_ENABLED": "1",
            },
        )
        session_id = create_native_session(
            client, stack.base_url, harness="claude", metadata={"workspace": str(stack.workspace)}
        )["session_id"]
        client.patch(
            f"/v1/sessions/{session_id}", json={"runner_id": stack.runner_id}
        ).raise_for_status()
        launched = client.post(
            f"/v1/sessions/{session_id}/resources/terminals",
            json={"terminal": "claude", "session_key": "main", "ensure_native_terminal": True},
            headers={"Origin": OMNIGENT_INTERNAL_WS_ORIGIN},
            timeout=90,
        )
        assert launched.status_code == 200, launched.text
        send_user_text(client, session_id=session_id, text="say hi")
        snapshot = _failed_turn(client, session_id, 60)
        items = client.get(f"/v1/sessions/{session_id}/items").json()
        error = snapshot.get("last_task_error") or {}
        message = str(error.get("message") or "")
        debug_files = list(Path(native_tmp).rglob("claude-debug-*.log"))
        result = {
            "status": snapshot.get("status"),
            "error_code": error.get("code"),
            "full_error_shown": message.startswith(f"API Error: {FULL_ERROR}\n"),
            "cut_error_shown": message.startswith("API Error: 403 Budget…"),
            "interrupt_note_kept": "Omnigent stopped Claude Code from retrying" in message,
            "items": len(items.get("data", [])),
            "debug_files": len(debug_files),
        }
        print(f"cut retry row result: {result}")
        with contextlib.suppress(httpx.HTTPError):
            client.delete(f"/v1/sessions/{session_id}")
    assert result["status"] == "failed"
    assert result["debug_files"] >= 1, "the runner did not give Claude a debug file"
    assert result["interrupt_note_kept"], result
    if expect_full:
        assert result["full_error_shown"] and not result["cut_error_shown"], result
        assert result["error_code"] == "budget_exhausted", result
    else:
        assert result["cut_error_shown"] and not result["full_error_shown"], result
