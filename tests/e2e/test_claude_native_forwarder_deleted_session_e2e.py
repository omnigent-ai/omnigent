"""E2E: the Claude transcript forwarder stops once its session is deleted.

Journey: a user creates a Claude Code session and deletes it seconds later, before the
runner has finished starting it. The runner's transcript forwarder still starts on the
session's bridge directory, and Claude's statusLine has already reported a model. Each
event post for the deleted session gets a 404 "not found" from the server.

Expected: the forwarder gives up on the deleted session after a few posts and stops,
instead of re-posting the model change on every 0.25 s poll until the runner idles out
an hour later.

The test runs the real server and the same forwarder supervisor the runner runs, through
a pass-through proxy that counts the event posts.

Run with::

    .venv/bin/python -m pytest tests/e2e/test_claude_native_forwarder_deleted_session_e2e.py -v
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import threading
import time
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest

from omnigent.harnesses.claude_native.bridge import prepare_bridge_dir, record_hook_event
from omnigent.harnesses.claude_native.forwarder import supervise_forwarder
from tests._helpers.native_session import create_native_session

# How long the forwarder is watched. Before the fix it posts ~4 times a second for the
# whole window; after it, it stops within a few seconds.
_WATCH_S = 30.0
# A few posts may land before the forwarder sees that the session is gone.
_MAX_POSTS = 10
_EVENTS_PATH = re.compile(r"^/v1/sessions/([^/?]+)/events")
_HOP_HEADERS = {"connection", "keep-alive", "transfer-encoding", "content-length", "host"}


class _CountingDoor:
    """Pass-through HTTP proxy for the live server that records every event POST."""

    def __init__(self, backend: str) -> None:
        # Requests only ever go to this server; the door forwards just their path and query.
        self._backend = backend.rstrip("/")
        self._client = httpx.Client(timeout=30.0, trust_env=False)
        self._lock = threading.Lock()
        # (monotonic seconds, session id, answered status)
        self.posts: list[tuple[float, str, int]] = []
        door = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self) -> None:
                door._forward(self)

            do_POST = do_PUT = do_PATCH = do_DELETE = do_GET

            def log_message(self, format: str, *args: object) -> None:
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._server.daemon_threads = True
        self.port = self._server.server_address[1]
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def _forward(self, handler: BaseHTTPRequestHandler) -> None:
        if not handler.path.startswith("/"):
            handler.send_error(400)
            return
        length = int(handler.headers.get("Content-Length") or 0)
        body = handler.rfile.read(length) if length else b""
        headers = {k: v for k, v in handler.headers.items() if k.lower() not in _HOP_HEADERS}
        upstream = self._client.request(
            handler.command, self._backend + handler.path, headers=headers, content=body
        )
        handler.send_response(upstream.status_code)
        for key, value in upstream.headers.items():
            if key.lower() not in _HOP_HEADERS and key.lower() != "content-encoding":
                handler.send_header(key, value)
        handler.send_header("Content-Length", str(len(upstream.content)))
        handler.end_headers()
        handler.wfile.write(upstream.content)
        match = _EVENTS_PATH.match(handler.path)
        if match and handler.command == "POST":
            with self._lock:
                self.posts.append((time.monotonic(), match.group(1), upstream.status_code))

    def posts_for(self, session_id: str) -> list[tuple[float, int]]:
        """Return the event POSTs for *session_id* as (arrival time, status), in order."""
        with self._lock:
            return [(at, status) for at, sid, status in self.posts if sid == session_id]

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._client.close()


@pytest.mark.timeout(180)
# Released runners keep posting to a deleted session, so the compat run skips them.
@pytest.mark.min_runner_version("0.27.0")
def test_forwarder_stops_posting_once_its_session_is_deleted(
    live_server: str,
    http_client: httpx.Client,
    tmp_path: Path,
) -> None:
    """A deleted session's forwarder stops after a few posts instead of looping."""
    door = _CountingDoor(live_server)
    try:
        door_url = f"http://127.0.0.1:{door.port}"
        session_id = str(
            create_native_session(http_client, live_server, harness="claude")["session_id"]
        )
        deleted = http_client.delete(f"/v1/sessions/{session_id}")
        assert deleted.status_code in (200, 204), deleted.text
        assert http_client.get(f"/v1/sessions/{session_id}").status_code == 404

        # The runner's bridge directory, as Claude Code leaves it a few seconds after
        # launch: the statusLine reported a model and the first reply is on disk.
        bridge = prepare_bridge_dir(session_id, workspace=tmp_path / "workspace")
        (bridge / "context.json").write_text(
            json.dumps({"context_window_size": 200000, "model": "claude-opus-4-8"}),
            encoding="utf-8",
        )
        transcript = bridge / "transcript.jsonl"
        transcript.write_text(
            json.dumps(
                {
                    "type": "assistant",
                    "uuid": "a-deleted-1",
                    "message": {
                        "role": "assistant",
                        "model": "claude-opus-4-8",
                        "content": [{"type": "text", "text": "hello"}],
                    },
                }
            )
            + "\n",
            encoding="utf-8",
        )
        record_hook_event(
            bridge,
            {
                "hook_event_name": "Stop",
                "session_id": f"claude-{session_id[:8]}",
                "transcript_path": str(transcript),
            },
        )

        async def drive() -> tuple[bool, float]:
            started = time.monotonic()
            task = asyncio.create_task(
                supervise_forwarder(
                    base_url=door_url,
                    headers={},
                    session_id=session_id,
                    bridge_dir=bridge,
                    agent_name="claude-native-ui",
                    start_at_end=False,
                )
            )
            try:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(asyncio.shield(task), timeout=_WATCH_S)
                return task.done(), time.monotonic() - started
            finally:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task

        stopped, elapsed_s = asyncio.run(drive())
        posts = door.posts_for(session_id)
    finally:
        door.close()

    statuses = Counter(status for _at, status in posts)
    summary = (
        f"{len(posts)} event POSTs in {elapsed_s:.1f} s, by status {dict(statuses)}; "
        f"forwarder {'stopped' if stopped else 'still running'}"
    )
    print(summary)
    # The session really was gone for every post the forwarder made.
    assert posts, summary
    assert set(statuses) == {404}, summary
    assert stopped, summary
    assert len(posts) <= _MAX_POSTS, summary
