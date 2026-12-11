"""E2E: sub-agent sessions the claude-native forwarder registers, across runner restarts and loss.

A claude-native runner keeps the sub-agents it registered in its bridge directory under the
temp dir, while Claude's transcript and ``subagents/`` folder live in the user's home. After a
restart or resume the bridge state is gone, so the forwarder sends ``external_subagent_start``
again for every sub-agent in the transcript. The server answers a live child idempotently. For a
child someone archived, it used to answer 500 on every attempt, and the forwarder, which treats a
5xx as transient, retried it forever.

When a sub-agent's runner is gone, a message to it becomes a turn that failed before any harness
ran: the server records the message and an error. It then tried to tell the parent through that
same runner and answered 503 when it couldn't, so a client that resends on a 5xx recorded the
message and the error again on every attempt.

Drives a real server, a real claude-native parent session, and the forwarder loop runners run
(``forward_claude_transcript_to_session``) as its own process; the runner-loss case adds a real
runner and a client that resends after 5xx answers.
"""

from __future__ import annotations

import itertools
import json
import os
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests._helpers.live_server import (
    isolated_local_server,
    isolated_process_env,
    terminate_process,
)
from tests._helpers.native_bridge import isolated_subprocess_bridge_root
from tests._helpers.native_session import create_native_session
from tests._helpers.server_runner import server_runner
from tests._helpers.session import bind_session_runner

_http = httpx.Client(trust_env=False, timeout=30.0)
_SUBAGENT_ID = "a7c1e2f30b4d5e6f7"
_REGISTER_TIMEOUT_S = 60.0
# Long enough for several registration retries, which back off 1, 2, 4, 8 and 16 s apart.
_RESUMED_WINDOW_S = 30.0
_SETTLE_S = 5.0
_HOP_HEADERS = {"connection", "content-length", "transfer-encoding", "keep-alive", "host"}
_PROBE_TEXT = "Summarize the failing test output for me."
# The resending client: up to this many sends, backing off 0.5, 1, 2 and 4 s after 5xx answers.
_CLIENT_ATTEMPTS = 5

_FORWARDER_BOOTSTRAP = """\
import asyncio
import sys
from pathlib import Path

from omnigent.harnesses.claude_native.forwarder import forward_claude_transcript_to_session

asyncio.run(
    forward_claude_transcript_to_session(
        base_url=sys.argv[1],
        headers={},
        session_id=sys.argv[2],
        bridge_dir=Path(sys.argv[3]),
        agent_name="claude",
        start_at_end=False,
        poll_interval_s=0.25,
    )
)
"""


class _Door:
    """Forward every request to the server, recording each sub-agent start's response status."""

    def __init__(self, origin: str) -> None:
        self._origin = origin
        self._upstream = httpx.Client(trust_env=False, timeout=60.0)
        self._lock = threading.Lock()
        self.starts: list[tuple[float, int]] = []
        door = self

        class _Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                door._relay(self)

            do_POST = do_PUT = do_PATCH = do_DELETE = do_GET

            def log_message(self, format: str, *args: object) -> None:
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def _relay(self, handler: BaseHTTPRequestHandler) -> None:
        body = handler.rfile.read(int(handler.headers.get("content-length") or 0))
        headers = {k: v for k, v in handler.headers.items() if k.lower() not in _HOP_HEADERS}
        response = self._upstream.request(
            handler.command, self._origin + handler.path, headers=headers, content=body
        )
        if handler.command == "POST" and handler.path.endswith("/events") and body:
            event = json.loads(body)
            if isinstance(event, dict) and event.get("type") == "external_subagent_start":
                with self._lock:
                    self.starts.append((time.monotonic(), response.status_code))
        handler.send_response(response.status_code)
        for name, value in response.headers.items():
            if name.lower() not in _HOP_HEADERS:
                handler.send_header(name, value)
        handler.send_header("content-length", str(len(response.content)))
        handler.end_headers()
        handler.wfile.write(response.content)

    def reset(self) -> None:
        with self._lock:
            self.starts.clear()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._upstream.close()


def _write_claude_transcript(root: Path) -> Path:
    """Write a parent transcript and one top-level sub-agent, as Claude Code lays them out."""
    transcript = root / "projects" / "-work" / "5d1e7a90.jsonl"
    subagents = transcript.parent / transcript.stem / "subagents"
    subagents.mkdir(parents=True)
    transcript.write_text("", encoding="utf-8")
    meta = {
        "agentType": "Explore",
        "description": "Map the repository layout",
        "toolUseId": "toolu_t2054_explore",
        "spawnDepth": 1,
    }
    (subagents / f"agent-{_SUBAGENT_ID}.meta.json").write_text(json.dumps(meta), encoding="utf-8")
    (subagents / f"agent-{_SUBAGENT_ID}.jsonl").write_text("", encoding="utf-8")
    return transcript


def _bridge_dir(path: Path, transcript: Path) -> Path:
    """A fresh bridge directory whose hooks have reported *transcript*."""
    path.mkdir(mode=0o700)
    (path / "state.json").write_text(json.dumps({"transcript_path": str(transcript)}))
    return path


@contextmanager
def _forwarder(
    server_url: str, session_id: str, bridge_dir: Path, home: Path, tmp_root: Path
) -> Iterator[None]:
    home.mkdir(exist_ok=True)
    env = isolated_process_env(home, {"TMPDIR": str(tmp_root)}, None)
    with (bridge_dir.parent / f"{bridge_dir.name}-forwarder.log").open("wb") as log:
        proc = subprocess.Popen(
            [sys.executable, "-c", _FORWARDER_BOOTSTRAP, server_url, session_id, str(bridge_dir)],
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
    try:
        yield
    finally:
        terminate_process(proc)


def _adopted_child(bridge_dir: Path, timeout_s: float) -> str | None:
    """The child id the forwarder recorded for the sub-agent, once it has one."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            state: dict[str, Any] = json.loads(
                (bridge_dir / "subagent_forwarder.json").read_text()
            )
        except (FileNotFoundError, json.JSONDecodeError):
            state = {}
        child = state.get("subagents", {}).get(_SUBAGENT_ID, {}).get("child_conversation_id")
        if child:
            return str(child)
        time.sleep(0.1)
    return None


def test_restarted_runner_adopts_an_archived_subagent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    transcript = _write_claude_transcript(tmp_path / "claude")
    with (
        isolated_subprocess_bridge_root(monkeypatch) as bridge_root,
        isolated_local_server(tmp_path / "server") as base_url,
    ):
        door = _Door(base_url)
        try:
            parent_id = str(create_native_session(_http, base_url, harness="claude")["session_id"])
            tmp_root = bridge_root.parent.parent
            first = _bridge_dir(bridge_root / "first-launch", transcript)
            with _forwarder(door.url, parent_id, first, tmp_path / "runner-home", tmp_root):
                child_id = _adopted_child(first, _REGISTER_TIMEOUT_S)
            assert child_id, "the forwarder never registered the sub-agent on its first launch"

            # Someone archives the sub-agent's session; then the runner restarts with fresh bridge
            # state while Claude's transcript, and its sub-agent, remain.
            _http.patch(
                f"{base_url}/v1/sessions/{child_id}", json={"archived": True}
            ).raise_for_status()
            door.reset()
            resumed = _bridge_dir(bridge_root / "resumed-launch", transcript)
            with _forwarder(door.url, parent_id, resumed, tmp_path / "runner-home", tmp_root):
                adopted = _adopted_child(resumed, _RESUMED_WINDOW_S)
                time.sleep(_SETTLE_S)
            starts = list(door.starts)
        finally:
            door.close()

        statuses = [status for _, status in starts]
        gaps = [
            round(later - earlier, 1) for (earlier, _), (later, _) in itertools.pairwise(starts)
        ]
        print(f"resumed runner: {len(starts)} sub-agent start(s), statuses {statuses}")
        print(f"resumed runner: gaps {gaps} s, adopted {adopted}, archived child {child_id}")
        assert all(status < 500 for status in statuses), (
            f"the server answered the resumed runner's sub-agent start with {statuses}"
        )
        assert adopted == child_id, (
            f"the resumed runner adopted {adopted!r}, not the archived child {child_id!r}"
        )
        assert len(starts) == 1, (
            f"the resumed runner sent {len(starts)} sub-agent starts, gaps {gaps} s"
        )
        child = _http.get(f"{base_url}/v1/sessions/{child_id}").json()
        assert child.get("archived") is True, (
            "re-registering the sub-agent un-archived its session"
        )


def _claude_stub(path: Path) -> None:
    """A ``claude`` that answers the runner's probes and otherwise idles in its pane."""
    path.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "--version" ]; then echo "2.1.296 (Claude Code)"; exit 0; fi\n'
        'case "$1" in -p|--print) exit 0 ;; -*) ;; ?*) exit 0 ;; esac\n'
        "while :; do sleep 60; done\n"
    )
    path.chmod(0o755)


def _send_like_a_resending_client(client: httpx.Client, session_id: str) -> list[httpx.Response]:
    """Send one user message, resending after each 5xx answer with backoff, as a 503 invites."""
    body = {
        "type": "message",
        "data": {"role": "user", "content": [{"type": "input_text", "text": _PROBE_TEXT}]},
    }
    responses: list[httpx.Response] = []
    delay_s = 0.5
    for _attempt in range(_CLIENT_ATTEMPTS):
        response = client.post(f"/v1/sessions/{session_id}/events", json=body, timeout=120.0)
        responses.append(response)
        if response.status_code < 500:
            break
        time.sleep(delay_s)
        delay_s *= 2
    return responses


def test_message_to_a_subagent_whose_runner_is_gone_is_recorded_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stub_bin = tmp_path / "bin"
    stub_bin.mkdir()
    _claude_stub(stub_bin / "claude")
    transcript = _write_claude_transcript(tmp_path / "claude")
    with (
        isolated_subprocess_bridge_root(monkeypatch) as bridge_root,
        server_runner(tmp_path / "stack") as stack,
    ):
        stack.start_runner(env={"PATH": f"{stub_bin}{os.pathsep}{os.environ.get('PATH', '')}"})
        client = httpx.Client(base_url=stack.base_url, trust_env=False, timeout=30.0)
        parent_id = str(
            create_native_session(client, stack.base_url, harness="claude")["session_id"]
        )
        bind_session_runner(client.patch, stack.base_url, parent_id, stack.runner_id)
        bridge_dir = _bridge_dir(bridge_root / "parent-launch", transcript)
        tmp_root = bridge_root.parent.parent
        with _forwarder(stack.base_url, parent_id, bridge_dir, tmp_path / "runner-home", tmp_root):
            child_id = _adopted_child(bridge_dir, _REGISTER_TIMEOUT_S)
        assert child_id, f"the forwarder never registered the sub-agent\n{stack.log_tail()}"
        child = client.get(f"/v1/sessions/{child_id}").json()
        assert child.get("runner_id") == stack.runner_id, child

        # The runner goes away, leaving its sub-agent with no runner to start on.
        terminate_process(stack.runner)
        deadline = time.monotonic() + 60.0
        while client.get(f"/v1/runners/{stack.runner_id}/status").json()["online"]:
            assert time.monotonic() < deadline, (
                f"the stopped runner stayed online\n{stack.log_tail()}"
            )
            time.sleep(0.25)
        stack.runner = None

        responses = _send_like_a_resending_client(client, child_id)
        items = client.get(f"/v1/sessions/{child_id}/items", params={"limit": 100}).json()["data"]
        # Item fields may be top-level or under ``data``, depending on the item.
        fields = [{**item, **(item.get("data") or {})} for item in items]
        messages = [
            item
            for item in fields
            if item.get("type") == "message"
            and item.get("role") == "user"
            and _PROBE_TEXT in json.dumps(item.get("content"))
        ]
        errors = [item for item in fields if item.get("type") == "error"]
        summary = {
            "statuses": [response.status_code for response in responses],
            "last_body": responses[-1].text[:300],
            "recorded_messages": len(messages),
            "recorded_errors": len(errors),
            "item_types": [item.get("type") for item in fields],
        }
        print(f"sub-agent with no runner: {json.dumps(summary)}")

        # Recorded once, however the client resends: one copy of the message and one error.
        assert len(messages) == 1, (
            f"the sub-agent holds {len(messages)} copies of the message: {summary}"
        )
        assert len(errors) == 1, f"the sub-agent holds {len(errors)} errors: {summary}"
        # Once the message is recorded, the answer says it was taken and rejected, not to resend.
        assert [response.status_code for response in responses] == [202], summary
        reply = responses[0].json()
        assert reply.get("rejected") is True and reply.get("item_id") == messages[0].get("id"), (
            summary
        )
        assert errors[0].get("code") == "runner_failed_to_start", summary
