"""E2E: a provider's safeguard, credential or request rejection gets its specific code.

A real server and runner run end to end. The runner launches the session's Claude
pane in tmux with the real bridge settings and hooks. A STAND-IN ``claude`` executable
(a test double for Claude Code; no model or provider calls) records the web message in
its transcript, runs the bridge's real UserPromptSubmit hook, then runs its real
StopFailure hook with the error Claude Code reports when the model provider refuses the
request. The runner's real forwarder fails the turn
and the server classifies it; the failed status edge is read off the session's live
event stream.
"""

from __future__ import annotations

import contextlib
import json
import os
import queue
import shlex
import shutil
import sys
import tempfile
import threading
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
SESSION_SAFEGUARD = (
    "API Error: Claude Opus 5's safeguards flagged this session "
    "(https://www.anthropic.com/legal/aup). You may be seeing this for the first time."
)
GEMINI_SAFETY = (
    "API Error: 400 BAD_REQUEST: Request to model example-gemini was blocked due to: SAFETY"
)
TOKEN_HELPER_FAILED = (
    "Your apiKeyHelper script is failing · This usually means you need to re-authenticate "
    "with your provider · Run /status to see the script's error output"
)
CREDENTIAL_REJECTED = (
    "API Error: 401 Credential was not sent or was of an unsupported type for this API."
)
CALL_ID_TOO_LONG = (
    "Invalid 'input[312].call_id': string too long. Expected a string with maximum length "
    "64, but got a string with length 1024 instead."
)
EXTRA_INPUT = "default_model: Extra inputs are not permitted"
OTHER_REJECTION = "API Error: Can't reach the API server — check your internet or DNS (ENOTFOUND)"

_STANDIN_TUI = r"""
import datetime, json, os, re, subprocess, sys, termios, tty, uuid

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
# The bridge clears the composer with Ctrl+K and Ctrl+U sent as CSI-u sequences.
KILL_KEYS = ("\x1b[107;5u", "\x1b[117;5u")
fd = sys.stdin.fileno()
old = termios.tcgetattr(fd)
tty.setraw(fd)
run_hooks("SessionStart", {"source": "startup"})
draft = []
render([RULE, "❯ ", RULE])
try:
    while True:
        data = os.read(fd, 256).decode(errors="replace")
        if not data or "\x03" in data:
            break
        for token in re.findall(r"\x1b\[[0-9;]*u|[\s\S]", data):
            if token in KILL_KEYS:
                draft = []
            elif token == "\r" and draft:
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
                render(["❯ " + prompt, "", "  ⎿  " + ERROR_DETAILS[:60], RULE, "❯ ", RULE])
                continue
            elif token == "\r" or token < " " or token.startswith("\x1b"):
                continue
            else:
                draft.append(token)
            render([RULE, "❯ " + "".join(draft), RULE])
finally:
    termios.tcsetattr(fd, termios.TCSADRAIN, old)
"""


def _claude_standin(tui: Path) -> str:
    return (
        "#!/bin/sh\n"
        'if [ "$1" = "--version" ]; then echo "2.1.325 (Claude Code)"; exit 0; fi\n'
        # Title and print-mode calls put the flag after other arguments.
        'for arg in "$@"; do case "$arg" in -p|--print) exit 0 ;; esac; done\n'
        'case "$1" in -*) ;; ?*) exit 0 ;; esac\n'
        f'exec {shlex.quote(sys.executable)} {shlex.quote(str(tui))} "$@"\n'
    )


def _watch_for_failure(
    base_url: str,
    session_id: str,
    connected: threading.Event,
    failures: queue.Queue[dict[str, Any]],
) -> None:
    """Queue the session's first failed status edge off its live SSE feed."""
    # The feed replays nothing, so this runs before the prompt is sent. The failed edge
    # outlives the status: the pane's idle clears the snapshot's error within a second.
    with (
        contextlib.suppress(httpx.HTTPError),
        httpx.Client(base_url=base_url, timeout=None, trust_env=False) as watcher,
        watcher.stream("GET", f"/v1/sessions/{session_id}/stream") as stream,
    ):
        for line in stream.iter_lines():
            if not line.startswith("data:"):
                continue
            connected.set()
            event = json.loads(line[len("data:") :])
            if event.get("type") == "session.status" and event.get("status") == "failed":
                failures.put(event)
                return


@pytest.mark.timeout(300)
@pytest.mark.parametrize(
    ("details", "expected_code"),
    [
        pytest.param(CYBER_REFUSAL, "content_policy_refusal", id="cyber-safeguard"),
        pytest.param(SESSION_SAFEGUARD, "content_policy_refusal", id="session-safeguard"),
        pytest.param(GEMINI_SAFETY, "content_policy_refusal", id="gemini-safety"),
        pytest.param(TOKEN_HELPER_FAILED, "provider_auth_failed", id="token-helper"),
        pytest.param(CREDENTIAL_REJECTED, "provider_auth_failed", id="credential-401"),
        pytest.param(CALL_ID_TOO_LONG, "provider_invalid_request", id="call-id-too-long"),
        pytest.param(EXTRA_INPUT, "provider_invalid_request", id="extra-input"),
        pytest.param(OTHER_REJECTION, "native_turn_error", id="other-rejection"),
    ],
)
def test_provider_rejection_gets_its_specific_code(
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
        connected = threading.Event()
        failures: queue.Queue[dict[str, Any]] = queue.Queue()
        threading.Thread(
            target=_watch_for_failure,
            args=(stack.base_url, session_id, connected, failures),
            daemon=True,
        ).start()
        assert connected.wait(30), "the session's event stream never connected"
        send_user_text(client, session_id=session_id, text="say hi")
        try:
            failure = failures.get(timeout=90)
        except queue.Empty:
            raise AssertionError("the turn never failed") from None
        error = failure.get("error") or {}
        result = {
            "status": failure.get("status"),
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
