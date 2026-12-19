"""Forward an in-process harness agent's todo checklist to its session's todo panel."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import httpx

_logger = logging.getLogger("omnigent.runner.app")
# The runner's client has no read deadline, so bound how long a post can linger.
_POST_TIMEOUT_S = 10.0
# The newest list each session has not posted yet. One poster runs per session, so
# lists reach the server in order and a burst collapses to its latest list.
_unposted: dict[str, list[object]] = {}


def report_session_todos(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    todos: list[object],
    background: set[asyncio.Task[Any]],
) -> None:
    """Post *todos* without making the caller wait.

    :param background: The runner's set of detached tasks, which keeps the post
        alive until it ends.
    """
    poster_running = session_id in _unposted
    _unposted[session_id] = todos
    if poster_running:
        return
    task = asyncio.create_task(_post_until_current(client, session_id))
    background.add(task)
    task.add_done_callback(background.discard)


async def _post_until_current(client: httpx.AsyncClient, session_id: str) -> None:
    try:
        while (todos := _unposted.get(session_id)) is not None:
            await post_session_todos(client, session_id=session_id, todos=todos)
            if _unposted.get(session_id) is todos:
                del _unposted[session_id]
    finally:
        # A cancelled poster must not leave the session marked as having one.
        _unposted.pop(session_id, None)


async def post_session_todos(
    client: httpx.AsyncClient, *, session_id: str, todos: list[object]
) -> None:
    """POST ``external_session_todos`` so the session's todo panel shows *todos*.

    Best-effort and bounded: a failure or a stalled server is logged and never
    raised into the turn. The agent's next checklist update posts the whole list again.

    :param client: Omnigent HTTP client for the runner subprocess.
    :param session_id: The session the agent runs in.
    :param todos: The whole list, e.g. ``[{"content", "status", "activeForm"}]``.
    """
    try:
        response = await asyncio.wait_for(
            client.post(
                f"/v1/sessions/{session_id}/events",
                json={"type": "external_session_todos", "data": {"todos": todos}},
            ),
            timeout=_POST_TIMEOUT_S,
        )
        response.raise_for_status()
    except Exception as exc:  # noqa: BLE001 — the todo panel must never break the turn
        _logger.warning("session todos post failed (session=%s): %s", session_id, exc)
