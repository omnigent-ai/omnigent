"""The runner's sender for terminal notifications."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import httpx
import pytest

from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.runner.terminal_notifications import (
    TERMINAL_NOTIFICATIONS_PATH,
    send_terminal_notification,
    terminal_notification_forwarder,
)
from omnigent.terminals.program_notifications import NotificationSource
from omnigent.terminals.program_status import ProgramNotification, append_notification

_SOURCE = NotificationSource("conv_a", "bash", "s1")


class _Server:
    """Records posts and answers each with *status*, or raises *error*."""

    def __init__(self, status: int = 200, error: Exception | None = None) -> None:
        self.status = status
        self.error = error
        self.posts: list[tuple[str, dict[str, Any]]] = []
        self.posted = asyncio.Event()

    async def post(self, path: str, **kwargs: Any) -> httpx.Response:
        self.posts.append((path, kwargs))
        self.posted.set()
        if self.error is not None:
            raise self.error
        return httpx.Response(self.status, request=httpx.Request("POST", path))


@pytest.mark.asyncio
async def test_sends_the_terminal_and_its_session() -> None:
    server = _Server()

    await send_terminal_notification(server.post, _SOURCE, ProgramNotification("done", "Build"))

    ((path, kwargs),) = server.posts
    assert path == TERMINAL_NOTIFICATIONS_PATH
    assert kwargs["json"] == {
        "terminal": "bash",
        "terminal_session": "s1",
        "body": "done",
        "title": "Build",
    }
    assert kwargs["headers"] == {ORCHESTRATION_SOURCE_HEADER: "conv_a"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "server",
    [_Server(status=404), _Server(status=500), _Server(error=httpx.ConnectError("down"))],
    ids=["older-server", "server-error", "unreachable"],
)
async def test_failures_are_logged_not_raised(server: _Server) -> None:
    await send_terminal_notification(server.post, _SOURCE, ProgramNotification("done"))

    assert len(server.posts) == 1
    assert "title" not in server.posts[0][1]["json"]


@pytest.mark.asyncio
async def test_forwarder_sends_on_the_runner_loop(tmp_path: Path) -> None:
    server = _Server()
    forwarder = terminal_notification_forwarder(server.post, asyncio.get_running_loop())
    spool = tmp_path / "spool.jsonl"
    append_notification(spool, ProgramNotification("ready"))
    try:
        forwarder.watch(_SOURCE, spool)
        await asyncio.wait_for(server.posted.wait(), timeout=5)
    finally:
        forwarder.stop()

    assert server.posts[0][1]["json"]["body"] == "ready"
