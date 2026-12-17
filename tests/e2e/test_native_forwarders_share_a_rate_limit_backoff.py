"""E2E: under a sustained rate limit, a native session backs off once for all its posts.

Journey: a Codex native session and a Claude Code session mirror a finished turn to a
live server through a front door that answers their ``POST /v1/sessions/{id}/events``
with HTTP 429 and ``Retry-After: 1`` (the platform limiter's hint) for a full minute.
The Codex side runs the real ``supervise_forwarder`` against a loopback app-server that
completes the real handshake and reports one turn; the Claude side runs the real
transcript forwarder over its own bridge directory. Only the turn content comes from
the test.

Expected:
- Each session sends fewer than 10 rejected posts in the limited minute, whichever of
  its events (statuses, background work, items) the server refuses.
- No event is dropped: every Codex event the server refused lands once the limit lifts.
  (Claude rebuilds a status on each attempt and never gives up on one.)
- Every item lands exactly once.

Run with::

    .venv/bin/python -m pytest tests/e2e/test_native_forwarders_share_a_rate_limit_backoff.py -v
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from pathlib import Path

import httpx
import pytest
from websockets.asyncio.server import ServerConnection, serve
from websockets.exceptions import ConnectionClosed

from omnigent.harnesses.claude_native.bridge import prepare_bridge_dir, record_hook_event
from omnigent.harnesses.claude_native.forwarder import forward_claude_transcript_to_session
from omnigent.harnesses.codex_native.forwarder import supervise_forwarder
from tests._helpers.live_server import find_free_port
from tests._helpers.native_session import create_native_session
from tests.e2e.test_native_forwarder_rate_limit_backoff import (
    _committed_markers,
    _RateLimitingDoor,
)

_LIMIT_WINDOW_S = 60.0
# The longest wait the backoff may reach is 60 s, so the last retry can land that late.
_DELIVERY_TIMEOUT_S = 100.0
_MAX_REJECTIONS_PER_MINUTE = 10
_CLAUDE_ITEMS = 3
_THREAD_ID = "thread_rate_limited"


def _turn_notifications(text: str) -> list[dict[str, object]]:
    """Codex app-server notifications for one finished turn that says *text*."""
    message = {"type": "agentMessage", "id": "item_1", "text": text}
    return [
        {"method": "turn/started", "params": {"threadId": _THREAD_ID, "turn": {"id": "turn_1"}}},
        {
            "method": "item/completed",
            "params": {"threadId": _THREAD_ID, "turnId": "turn_1", "item": message},
        },
        {
            "method": "turn/completed",
            "params": {
                "threadId": _THREAD_ID,
                "turn": {"id": "turn_1", "status": "completed", "items": [message]},
            },
        },
    ]


@contextlib.asynccontextmanager
async def _loopback_app_server(text: str):
    """Serve a Codex app-server that answers requests and reports one turn saying *text*."""

    async def report_turn(ws: ServerConnection) -> None:
        # After the forwarder has subscribed, as Codex reports a turn the user started.
        await asyncio.sleep(0.5)
        for note in _turn_notifications(text):
            await ws.send(json.dumps(note))

    async def handler(ws: ServerConnection) -> None:
        reporter: asyncio.Task[None] | None = None
        with contextlib.suppress(ConnectionClosed, OSError):
            async for raw in ws:
                message = json.loads(raw)
                if "id" not in message:
                    continue
                method = message.get("method")
                result = (
                    {"thread": {"id": _THREAD_ID, "turns": []}}
                    if method == "thread/resume"
                    else {}
                )
                await ws.send(json.dumps({"id": message["id"], "result": result}))
                if method == "initialize" and reporter is None:
                    reporter = asyncio.create_task(report_turn(ws))
        if reporter is not None:
            reporter.cancel()

    port = find_free_port()
    async with serve(handler, "127.0.0.1", port):
        yield f"ws://127.0.0.1:{port}"


def _claude_session(http_client: httpx.Client, live_server: str, tmp_path: Path) -> dict:
    """Create a Claude native session whose transcript holds one finished turn."""
    session_id = str(
        create_native_session(http_client, live_server, harness="claude")["session_id"]
    )
    workspace = tmp_path / "claude-workspace"
    workspace.mkdir()
    bridge = prepare_bridge_dir(session_id, workspace=workspace)
    transcript = bridge / "transcript.jsonl"
    prefix = f"gate-{session_id[:8]}-"
    with transcript.open("w", encoding="utf-8") as fh:
        for item in range(_CLAUDE_ITEMS):
            marker = f"{prefix}{item:02d}"
            line = {
                "type": "assistant",
                "uuid": f"a-{marker}",
                "message": {"role": "assistant", "content": [{"type": "text", "text": marker}]},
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
    expected = [f"{prefix}{item:02d}" for item in range(_CLAUDE_ITEMS)]
    return {"id": session_id, "bridge": bridge, "prefix": prefix, "expected": expected}


@pytest.mark.timeout(300)
def test_native_sessions_back_off_once_for_all_their_posts_when_rate_limited(
    live_server: str,
    http_client: httpx.Client,
    tmp_path: Path,
) -> None:
    """Rate-limited sessions send few rejected posts, lose no event, and deliver each item once."""
    door = _RateLimitingDoor(live_server)
    try:
        door_url = f"http://127.0.0.1:{door.port}"
        codex_id = str(
            create_native_session(http_client, live_server, harness="codex")["session_id"]
        )
        codex_prefix = f"gate-{codex_id[:8]}-"
        codex_bridge = tmp_path / "codex-bridge"
        codex_bridge.mkdir()
        claude = _claude_session(http_client, live_server, tmp_path)
        door.limit({codex_id: 1, str(claude["id"]): 1}, for_s=_LIMIT_WINDOW_S)
        limited_at = time.monotonic()

        async def drive() -> dict[str, list[str]]:
            async with _loopback_app_server(f"{codex_prefix}00") as app_server_url:
                tasks = [
                    asyncio.create_task(
                        supervise_forwarder(
                            base_url=door_url,
                            headers={},
                            session_id=codex_id,
                            bridge_dir=codex_bridge,
                            app_server_url=app_server_url,
                            thread_id=_THREAD_ID,
                        )
                    ),
                    asyncio.create_task(
                        forward_claude_transcript_to_session(
                            base_url=door_url,
                            headers={},
                            session_id=str(claude["id"]),
                            bridge_dir=Path(str(claude["bridge"])),
                            agent_name="claude-native-ui",
                            start_at_end=False,
                        )
                    ),
                ]
                try:
                    await asyncio.sleep(_LIMIT_WINDOW_S)
                    deadline = time.monotonic() + _DELIVERY_TIMEOUT_S
                    while time.monotonic() < deadline:
                        codex_found, claude_found = await asyncio.gather(
                            asyncio.to_thread(
                                _committed_markers, http_client, codex_id, codex_prefix
                            ),
                            asyncio.to_thread(
                                _committed_markers,
                                http_client,
                                str(claude["id"]),
                                str(claude["prefix"]),
                            ),
                        )
                        if codex_found and len(set(claude_found)) >= _CLAUDE_ITEMS:
                            await asyncio.sleep(2.0)  # let a late duplicate show up
                            break
                        await asyncio.sleep(1.0)
                    return {
                        codex_id: _committed_markers(http_client, codex_id, codex_prefix),
                        str(claude["id"]): _committed_markers(
                            http_client, str(claude["id"]), str(claude["prefix"])
                        ),
                    }
                finally:
                    for task in tasks:
                        task.cancel()
                    for task in tasks:
                        with contextlib.suppress(asyncio.CancelledError, Exception):
                            await task

        committed = asyncio.run(drive())
    finally:
        door.close()

    expected = {codex_id: [f"{codex_prefix}00"], str(claude["id"]): claude["expected"]}
    failures: list[str] = []
    for session_id, harness in ((codex_id, "codex"), (str(claude["id"]), "claude")):
        events = door.posts_for(session_id)
        rejected = [
            at
            for posts in events.values()
            for at, status in posts
            if status == 429 and at < limited_at + _LIMIT_WINDOW_S
        ]
        # Positive evidence: the session was rate limited and its items still landed once.
        assert rejected, (harness, events)
        assert committed.get(session_id) == expected[session_id], (harness, committed)
        if len(rejected) >= _MAX_REJECTIONS_PER_MINUTE:
            failures.append(
                f"{harness} session sent {len(rejected)} posts the server rejected in the "
                f"{_LIMIT_WINDOW_S:.0f} s it was told Retry-After: 1"
            )
    # A Codex event re-sends the same payload, so each rejected one must be accepted later.
    dropped = sorted(
        event
        for event, posts in door.posts_for(codex_id).items()
        if any(status == 429 for _at, status in posts)
        and not any(200 <= status < 300 for _at, status in posts)
    )
    if dropped:
        failures.append(f"codex session gave up on rate-limited events: {dropped}")
    assert not failures, "\n".join(failures)
