"""E2E: a model's cybersecurity safeguard refusal is reported as a safeguard refusal.

A real server and runner run end to end. The runner launches the session's Claude
pane in tmux with the real bridge settings and hooks. A STAND-IN ``claude`` executable
(a test double for Claude Code; no model or provider calls) records the web message in
its transcript, runs the bridge's real UserPromptSubmit hook, then runs its real
StopFailure hook with the error Claude Code reports when a gateway-served OpenAI model's
cybersecurity safeguard refuses the request. The runner's real forwarder fails the turn
and the server classifies it; the outcome is read back through the HTTP session API.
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

pytestmark = [
    pytest.mark.posix_only,
    pytest.mark.min_runner_version("0.26.0"),
    pytest.mark.skipif(shutil.which("tmux") is None, reason="requires tmux"),
]

_REPO_ROOT = Path(__file__).resolve().parents[2]
CYBER_REFUSAL = (
    "This content was flagged for possible cybersecurity risk. If this seems wrong, try "
    "rephrasing your request. If you’re doing authorized security work that requires more "
    "cyber permissive safeguards, apply for Daybreak access via "
    "https://platform.openai.com/settings/organization/status-and-access before retrying."
)
OTHER_REJECTION = "API Error: 400 messages.3.content.0.marks: Extra inputs are not permitted"

_STANDIN_TUI = r"""
import datetime, json, os, subprocess, sys, termios, time, tty, uuid

ERROR_DETAILS = %(details)r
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
            # Claude Code 2.1.3xx reports an API refusal it cannot classify as "unknown".
            run_hooks("StopFailure", {"error": "unknown", "error_details": ERROR_DETAILS})
            # Hold the failed turn on screen before the prompt returns: the pane going
            # idle ends the failed state within a poll interval, so the test can't see it.
            time.sleep(3)
            render(["❯ " + prompt, "", "  ⎿  " + ERROR_DETAILS[:60], RULE, "❯ ", RULE])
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
    ("details", "expected_code"),
    [
        pytest.param(CYBER_REFUSAL, "content_policy_refusal", id="cyber-safeguard"),
        pytest.param(OTHER_REJECTION, "native_turn_error", id="other-rejection"),
    ],
)
def test_cyber_safeguard_refusal_is_a_content_policy_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, details: str, expected_code: str
) -> None:
    tui = tmp_path / "claude-standin.py"
    tui.write_text(_STANDIN_TUI % {"details": details})
    stub_bin = tmp_path / "bin"
    stub_bin.mkdir()
    (stub_bin / "claude").write_text(_claude_standin(tui))
    (stub_bin / "claude").chmod(0o755)
    with (
        tempfile.TemporaryDirectory(prefix="omni-cyb-") as native_tmp,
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
        error = snapshot.get("last_task_error") or {}
        result = {
            "status": snapshot.get("status"),
            "error_code": error.get("code"),
            "title": error.get("title"),
            "message_start": str(error.get("message") or "")[:60],
        }
        print(f"stop failure result: {result}")
        with contextlib.suppress(httpx.HTTPError):
            client.delete(f"/v1/sessions/{session_id}")
    assert result["status"] == "failed", result
    assert result["error_code"] == expected_code, result
    if expected_code == "content_policy_refusal":
        assert result["title"] == "The model's safeguards blocked this message", result
