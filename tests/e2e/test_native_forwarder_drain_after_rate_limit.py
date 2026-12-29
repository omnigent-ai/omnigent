"""E2E: a transcript backlog built up during a rate limit doesn't drain in one burst.

Journey: a Claude Code session mirrors a 40-item transcript to a server through a front door
that rate-limits ``POST /v1/sessions/{id}/events`` with HTTP 429 for 6 s, so the whole
transcript becomes a backlog. The session runs the real transcript forwarder over its own
bridge directory and transcript, as the runner does; only the transcript lines come from the
test.

Expected: once the limit lifts, the forwarder posts the backlog at a few items per second
instead of all at once, and every item lands exactly once, in order.

Run with::

    .venv/bin/python -m pytest tests/e2e/test_native_forwarder_drain_after_rate_limit.py -v
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import threading
import time
from bisect import bisect_right
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest

from omnigent.harnesses.claude_native.bridge import prepare_bridge_dir, record_hook_event
from omnigent.harnesses.claude_native.forwarder import forward_claude_transcript_to_session
from tests._helpers.native_session import create_native_session

_ITEMS = 40
_LIMIT_WINDOW_S = 6.0
_DELIVERY_TIMEOUT_S = 90.0
# Most item posts the forwarder may make in any one second once the limit lifts.
_MAX_ITEM_POSTS_PER_SECOND = 6
_EVENTS_PATH = re.compile(r"^/v1/sessions/([^/?]+)/events")
_HOP_HEADERS = {"connection", "keep-alive", "transfer-encoding", "content-length", "host"}


class _RateLimitingDoor:
    """HTTP reverse proxy for the live server that rate-limits one session's event POSTs.

    Every request is forwarded to the server unless it's a ``POST .../events`` for the
    limited session while the limit lasts; that one gets a 429. Each transcript-item POST
    for that session is recorded with its arrival time and status.
    """

    def __init__(self, backend: str) -> None:
        # Requests only ever go to this server; the door forwards just their path and query.
        self._backend = backend.rstrip("/")
        self._client = httpx.Client(timeout=30.0, trust_env=False)
        self._lock = threading.Lock()
        self._session_id = ""
        self._limit_until = 0.0
        # (monotonic seconds, answered status)
        self.item_posts: list[tuple[float, int]] = []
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

    def limit(self, session_id: str, *, for_s: float) -> None:
        with self._lock:
            self._session_id = session_id
            self._limit_until = time.monotonic() + for_s

    def _forward(self, handler: BaseHTTPRequestHandler) -> None:
        length = int(handler.headers.get("Content-Length") or 0)
        body = handler.rfile.read(length) if length else b""
        match = _EVENTS_PATH.match(handler.path)
        with self._lock:
            tracked = (
                bool(match) and handler.command == "POST" and match.group(1) == self._session_id
            )
            limited = tracked and time.monotonic() < self._limit_until
        if limited:
            payload = json.dumps(
                {"error": {"code": "rate_limited", "message": "Too many requests."}}
            ).encode()
            handler.send_response(429)
            handler.send_header("Retry-After", "2")
            handler.send_header("Content-Type", "application/json")
            handler.send_header("Content-Length", str(len(payload)))
            handler.end_headers()
            handler.wfile.write(payload)
            status = 429
        elif not handler.path.startswith("/"):
            handler.send_error(400)
            return
        else:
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
            status = upstream.status_code
        if tracked and b'"external_conversation_item"' in body:
            with self._lock:
                self.item_posts.append((time.monotonic(), status))

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._client.close()


def _committed_markers(client: httpx.Client, session_id: str, prefix: str) -> list[str]:
    """Return this session's transcript markers as the server stored them, in order."""
    found: list[str] = []
    after: str | None = None
    while True:
        params: dict[str, object] = {"limit": 1000, "order": "asc"}
        if after:
            params["after"] = after
        resp = client.get(f"/v1/sessions/{session_id}/items", params=params)
        resp.raise_for_status()
        body = resp.json()
        for item in body["data"]:
            # One stored row can repeat its text in several fields; count it once.
            found.extend(sorted(set(re.findall(re.escape(prefix) + r"\d{2}", json.dumps(item)))))
        if not body.get("has_more"):
            return found
        after = body.get("last_id")


@pytest.mark.timeout(240)
# Released runners before this fix drain at full speed, so the compat run skips them.
@pytest.mark.min_runner_version("0.25.0")
def test_rate_limited_backlog_drains_gradually_after_the_limit_lifts(
    live_server: str,
    http_client: httpx.Client,
    tmp_path: Path,
) -> None:
    """The backlog drains at a few items per second, and every item lands once, in order."""
    door = _RateLimitingDoor(live_server)
    try:
        door_url = f"http://127.0.0.1:{door.port}"
        session_id = str(
            create_native_session(http_client, live_server, harness="claude")["session_id"]
        )
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        bridge = prepare_bridge_dir(session_id, workspace=workspace)
        transcript = bridge / "transcript.jsonl"
        prefix = f"drain-{session_id[:8]}-"
        with transcript.open("w", encoding="utf-8") as fh:
            for item in range(_ITEMS):
                marker = f"{prefix}{item:02d}"
                line = {
                    "type": "assistant",
                    "uuid": f"a-{marker}",
                    "message": {
                        "role": "assistant",
                        "content": [{"type": "text", "text": marker}],
                    },
                }
                fh.write(json.dumps(line) + "\n")
        record_hook_event(
            bridge,
            {
                "hook_event_name": "Stop",
                "session_id": f"claude-{session_id[:8]}",
                "transcript_path": str(transcript),
            },
        )
        door.limit(session_id, for_s=_LIMIT_WINDOW_S)
        lifted_at = time.monotonic() + _LIMIT_WINDOW_S

        async def drive() -> list[str]:
            task = asyncio.create_task(
                forward_claude_transcript_to_session(
                    base_url=door_url,
                    headers={},
                    session_id=session_id,
                    bridge_dir=Path(bridge),
                    agent_name="claude-native-ui",
                    start_at_end=False,
                )
            )
            try:
                await asyncio.sleep(_LIMIT_WINDOW_S)
                deadline = time.monotonic() + _DELIVERY_TIMEOUT_S
                while time.monotonic() < deadline:
                    found = await asyncio.to_thread(
                        _committed_markers, http_client, session_id, prefix
                    )
                    if len(set(found)) >= _ITEMS:
                        await asyncio.sleep(2.0)  # let a late duplicate show up
                        break
                    await asyncio.sleep(1.0)
                return await asyncio.to_thread(_committed_markers, http_client, session_id, prefix)
            finally:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task

        committed = asyncio.run(drive())
    finally:
        door.close()

    # Positive evidence: the session was limited, then every item landed once, in order.
    assert any(status == 429 for _at, status in door.item_posts), door.item_posts
    assert committed == [f"{prefix}{item:02d}" for item in range(_ITEMS)], committed

    accepted = sorted(at for at, status in door.item_posts if at >= lifted_at and status < 400)
    busiest = max(
        (bisect_right(accepted, start + 1.0) - index for index, start in enumerate(accepted)),
        default=0,
    )
    drain_s = accepted[-1] - accepted[0] if accepted else 0.0
    assert busiest <= _MAX_ITEM_POSTS_PER_SECOND, (
        f"after the limit lifted the forwarder posted {busiest} items within one second "
        f"({len(accepted)} items in {drain_s:.2f} s)"
    )
