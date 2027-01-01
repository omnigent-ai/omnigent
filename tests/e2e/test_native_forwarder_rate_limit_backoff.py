"""E2E: the native transcript forwarder honors rate-limit hints and doesn't retry in lockstep.

Journey: four Claude Code sessions mirror their transcripts to a server through a front
door that rate-limits ``POST /v1/sessions/{id}/events`` with HTTP 429 until each session's
first transcript item gets the session's third rejection, or a later one. Three sessions are told
``Retry-After: 6``; the fourth gets ``Retry-After: 1``, what the platform's own limiter
sends. Each session runs the real transcript forwarder over its own bridge directory and
transcript, exactly as the runner does; only the transcript lines come from the test.

Expected:
- No event is re-posted sooner than the server's hint after a 429.
- A short hint doesn't stop the backoff: the waits the forwarder schedules still grow.
- Sessions limited at the same moment don't all compute the same retry wait.
- Every transcript item lands exactly once, in order, once the limit lifts.

Run with::

    .venv/bin/python -m pytest tests/e2e/test_native_forwarder_rate_limit_backoff.py -v
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import itertools
import json
import logging
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest

from omnigent.harnesses.claude_native.bridge import prepare_bridge_dir, record_hook_event
from omnigent.harnesses.claude_native.forwarder import forward_claude_transcript_to_session
from tests._helpers.native_session import create_native_session

_ITEMS = 3
_RETRY_AFTER_S = 6
# The platform limiter's hint: a floor for the wait, which must still back off.
_SHORT_RETRY_AFTER_S = 1
# One session per hint; sessions sharing a hint must not retry in lockstep.
_HINTS = (_RETRY_AFTER_S, _RETRY_AFTER_S, _RETRY_AFTER_S, _SHORT_RETRY_AFTER_S)
# Every rejection doubles the session's shared backoff, so the third is past the short hint.
_LIMITED_POSTS = 3
_DELIVERY_TIMEOUT_S = 90.0
_CLOCK_SLACK_S = 0.05
_EVENTS_PATH = re.compile(r"^/v1/sessions/([^/?]+)/events")
_HOP_HEADERS = {"connection", "keep-alive", "transfer-encoding", "content-length", "host"}
_FORWARDER_LOGGER = "omnigent.harnesses.claude_native.forwarder"
_ITEM_FAILURE = "Failed to forward Claude transcript item"


class _RateLimitingDoor:
    """HTTP reverse proxy for the live server that can rate-limit sessions' event POSTs.

    A limited session gets 429s until its transcript item is rejected after enough
    rejections of any of its events, or for a fixed duration when ``for_s`` is supplied.
    Each event POST is recorded with its arrival time, status and event: a re-post
    carries the same body.
    """

    def __init__(self, backend: str) -> None:
        # Requests only ever go to this server; the door forwards just their path and query.
        self._backend = backend.rstrip("/")
        self._client = httpx.Client(timeout=30.0, trust_env=False)
        self._lock = threading.Lock()
        self._hints: dict[str, int] = {}
        self._rejections: dict[str, int] = {}
        self._limited: set[str] = set()
        self._limit_until: float | None = None
        # (monotonic seconds, session id, event, answered status)
        self.posts: list[tuple[float, str, str, int]] = []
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

    def limit(self, hints: dict[str, int], *, for_s: float | None = None) -> None:
        with self._lock:
            self._hints = dict(hints)
            self._rejections = dict.fromkeys(hints, 0)
            self._limited = set(hints)
            self._limit_until = None if for_s is None else time.monotonic() + for_s

    def _forward(self, handler: BaseHTTPRequestHandler) -> None:
        length = int(handler.headers.get("Content-Length") or 0)
        body = handler.rfile.read(length) if length else b""
        match = _EVENTS_PATH.match(handler.path)
        session_id = match.group(1) if match and handler.command == "POST" else None
        event_payload = json.loads(body) if session_id is not None else {}
        with self._lock:
            hint = self._hints.get(session_id or "")
            tracked = hint is not None
            limited = tracked and (
                time.monotonic() < self._limit_until
                if self._limit_until is not None
                else session_id in self._limited
            )
            if limited and session_id is not None:
                self._rejections[session_id] += 1
                if (
                    self._rejections[session_id] >= _LIMITED_POSTS
                    and event_payload.get("type") == "external_conversation_item"
                ):
                    self._limited.discard(session_id)
        if limited:
            payload = json.dumps(
                {"error": {"code": "rate_limited", "message": "Too many requests."}}
            ).encode()
            handler.send_response(429)
            handler.send_header("Retry-After", str(hint))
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
        if tracked and session_id is not None:
            with self._lock:
                self.posts.append((time.monotonic(), session_id, _event_label(body), status))

    def posts_for(self, session_id: str) -> dict[str, list[tuple[float, int]]]:
        """Return each event's POSTs for *session_id*, in arrival order."""
        events: dict[str, list[tuple[float, int]]] = {}
        with self._lock:
            for at, sid, event, status in self.posts:
                if sid == session_id:
                    events.setdefault(event, []).append((at, status))
        return events

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._client.close()


def _event_label(body: bytes) -> str:
    """Name an event POST by its type and source id, plus a body digest to tell repeats apart."""
    try:
        payload = json.loads(body)
    except ValueError:
        payload = None
    data = payload.get("data") if isinstance(payload, dict) else None
    kind = payload.get("type") if isinstance(payload, dict) else None
    source_id = data.get("source_id") if isinstance(data, dict) else None
    digest = hashlib.sha256(body).hexdigest()[:8]
    return f"{kind}:{source_id}:{digest}" if source_id else f"{kind}:{digest}"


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
# Released runners before this fix retry on their own schedule, so the compat run skips them.
@pytest.mark.min_runner_version("0.25.0")
def test_forwarders_honor_retry_after_and_spread_retries_when_rate_limited(
    live_server: str,
    http_client: httpx.Client,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Rate-limited transcript posts wait for the hint, spread out, and all land once."""
    door = _RateLimitingDoor(live_server)
    try:
        door_url = f"http://127.0.0.1:{door.port}"
        sessions: list[dict[str, object]] = []
        hints: dict[str, int] = {}
        for index, hint in enumerate(_HINTS):
            session_id = str(
                create_native_session(http_client, live_server, harness="claude")["session_id"]
            )
            workspace = tmp_path / f"workspace-{index}"
            workspace.mkdir()
            bridge = prepare_bridge_dir(session_id, workspace=workspace)
            transcript = bridge / "transcript.jsonl"
            prefix = f"fwd-{session_id[:8]}-"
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
            sessions.append({"id": session_id, "bridge": bridge, "prefix": prefix})
            hints[session_id] = hint
        door.limit(hints)

        async def drive() -> dict[str, list[str]]:
            tasks = [
                asyncio.create_task(
                    forward_claude_transcript_to_session(
                        base_url=door_url,
                        headers={},
                        session_id=str(session["id"]),
                        bridge_dir=Path(str(session["bridge"])),
                        agent_name="claude-native-ui",
                        start_at_end=False,
                    )
                )
                for session in sessions
            ]
            try:
                deadline = time.monotonic() + _DELIVERY_TIMEOUT_S
                while time.monotonic() < deadline:
                    committed = {
                        str(session["id"]): await asyncio.to_thread(
                            _committed_markers,
                            http_client,
                            str(session["id"]),
                            str(session["prefix"]),
                        )
                        for session in sessions
                    }
                    if all(len(set(found)) >= _ITEMS for found in committed.values()):
                        await asyncio.sleep(2.0)  # let a late duplicate show up
                        break
                    await asyncio.sleep(1.0)
                return {
                    str(session["id"]): await asyncio.to_thread(
                        _committed_markers, http_client, str(session["id"]), str(session["prefix"])
                    )
                    for session in sessions
                }
            finally:
                for task in tasks:
                    task.cancel()
                for task in tasks:
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await task

        with caplog.at_level(logging.WARNING, logger=_FORWARDER_LOGGER):
            committed = asyncio.run(drive())
    finally:
        door.close()

    # Positive evidence: every session was limited, then every item landed once, in order.
    for session in sessions:
        session_id, prefix = str(session["id"]), str(session["prefix"])
        statuses = [
            status for posts in door.posts_for(session_id).values() for _at, status in posts
        ]
        assert statuses.count(429) >= _LIMITED_POSTS, (session_id, statuses)
        expected = [f"{prefix}{item:02d}" for item in range(_ITEMS)]
        assert committed.get(session_id) == expected, (session_id, committed.get(session_id))

    failures: list[str] = []
    for session_id, hint in hints.items():
        for event, posts in door.posts_for(session_id).items():
            early = [
                round(later - earlier, 2)
                for (earlier, status), (later, _next) in itertools.pairwise(posts)
                if status == 429 and later - earlier < hint - _CLOCK_SLACK_S
            ]
            if early:
                failures.append(
                    f"session {session_id[:8]} re-posted {event} {early} s after a 429 that "
                    f"said Retry-After: {hint}"
                )
    # A short hint is a floor: the third wait is in [2, 4] s, above the hint's [1, 1.2] s.
    short_hint_id = str(sessions[-1]["id"])
    short_hint_waits = [
        float(record.args[5])  # type: ignore[index, arg-type]
        for record in caplog.records
        if record.name == _FORWARDER_LOGGER
        and record.msg.startswith(_ITEM_FAILURE)
        and str(record.args[0]) == short_hint_id  # type: ignore[index]
    ]
    if max(short_hint_waits, default=0.0) < 2.0:
        failures.append(
            f"told Retry-After: {_SHORT_RETRY_AFTER_S}, session {short_hint_id[:8]} scheduled "
            f"item retries {short_hint_waits} s; the backoff never grew past the hint"
        )
    first_waits = {
        str(record.args[0]): float(record.args[5])  # type: ignore[index, arg-type]
        for record in reversed(caplog.records)
        if record.name == _FORWARDER_LOGGER and record.msg.startswith(_ITEM_FAILURE)
    }
    assert set(first_waits) == set(hints), first_waits
    same_hint = [
        wait for session_id, wait in first_waits.items() if hints[session_id] == _RETRY_AFTER_S
    ]
    if len(set(same_hint)) == 1:
        failures.append(
            f"sessions told Retry-After: {_RETRY_AFTER_S} at the same moment all scheduled "
            f"the same retry wait: {sorted(same_hint)} s"
        )
    assert not failures, "\n".join(failures)
