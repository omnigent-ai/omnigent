"""Loop-local ticket watcher state with explicit listener and reader inputs."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio
from starlette.websockets import WebSocket

from omnigent.factory.ticket_updates import MAX_WATCHED_TICKETS, SocketTickets, socket_tickets
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER, RUNNER_TUNNEL_TOKEN_HEADER


@pytest_asyncio.fixture
async def watcher() -> AsyncIterator[SocketTickets]:
    listeners: list[Any] = []

    def register(listener: Any) -> Any:
        listeners.append(listener)
        return lambda: listeners.remove(listener) if listener in listeners else None

    watcher = SocketTickets(SimpleNamespace(on_ticket_events=register), "viewer@example.test")
    yield watcher
    watcher.close()
    assert listeners == []


@pytest.mark.asyncio
@pytest.mark.parametrize("position", [None, 7])
async def test_unsent_notifications_remain_retryable(
    watcher: SocketTickets, monkeypatch: pytest.MonkeyPatch, position: int | None
) -> None:
    project, ticket = uuid.uuid4().hex, uuid.uuid4().hex
    other = uuid.uuid4().hex
    other_project = uuid.uuid4().hex
    watcher.watch(
        {
            "tickets": [
                {"project_id": project, "ticket_id": ticket},
                {"project_id": other_project, "ticket_id": other},
            ]
        }
    )
    failed = False

    def read(read_project: str, keys: list[str]) -> dict[str, int]:
        nonlocal failed
        if read_project == other_project and not failed:
            failed = True
            raise RuntimeError("Temporary read failure")
        return {} if position is None else dict.fromkeys(keys, position)

    monkeypatch.setattr(watcher, "_read_positions", read)
    frames = watcher.frames()
    first = await anext(frames)
    await frames.aclose()  # A send failure never resumes the generator.
    frames = watcher.frames()
    assert await anext(frames) == first
    with pytest.raises(StopAsyncIteration):
        await anext(frames)  # First frame delivered, second project read failed.
    retried = [frame async for frame in watcher.frames()]
    assert [frame["ticket_id"] for frame in retried] == [other]


@pytest.mark.asyncio
async def test_ticket_watch_caps_and_deduplicates_untrusted_inputs(
    watcher: SocketTickets,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project, other_project = uuid.uuid4().hex, uuid.uuid4().hex
    project_tickets = [uuid.uuid4().hex for _ in range(MAX_WATCHED_TICKETS - 3)]
    other_tickets = [uuid.uuid4().hex for _ in range(3)]
    reads: list[tuple[str, list[str]]] = []

    def read(read_project: str, keys: list[str]) -> dict[str, int]:
        reads.append((read_project, list(keys)))
        return dict.fromkeys(keys, 0)

    monkeypatch.setattr(watcher, "_read_positions", read)
    watcher.watch(
        {
            "tickets": [None, {}, {"project_id": [], "ticket_id": 3}]
            + [{"project_id": project, "ticket_id": project_tickets[0]}] * 3
            + [{"project_id": other_project, "ticket_id": key} for key in other_tickets]
            + [{"project_id": project, "ticket_id": key} for key in project_tickets[1:]]
            + [
                {"project_id": read_project, "ticket_id": uuid.uuid4().hex}
                for read_project in (project, other_project)
            ]
        }
    )
    frames = [frame async for frame in watcher.frames()]
    assert len(frames) == MAX_WATCHED_TICKETS
    assert len({frame["ticket_id"] for frame in frames}) == MAX_WATCHED_TICKETS
    assert frames[0]["type"] == "ticket_activity"
    assert len(reads) == 2
    assert dict(reads) == {project: project_tickets, other_project: other_tickets}
    watcher.watch({"tickets": []})
    assert [frame async for frame in watcher.frames()] == []
    assert len(reads) == 2


@pytest.mark.parametrize("header", [ORCHESTRATION_SOURCE_HEADER, RUNNER_TUNNEL_TOKEN_HEADER])
def test_agent_origin_does_not_activate_ticket_watch(header: str) -> None:
    runtime = Mock()
    runtime.may_be_enabled.return_value = True
    socket = WebSocket(
        {
            "type": "websocket",
            "headers": [(header.lower().encode(), b"test")],
            "app": SimpleNamespace(state=SimpleNamespace(factory=runtime)),
        },
        receive=AsyncMock(),
        send=AsyncMock(),
    )
    assert (
        socket_tickets(
            socket,
            "viewer@example.test",
            {
                "tickets": [
                    {
                        "project_id": uuid.uuid4().hex,
                        "ticket_id": uuid.uuid4().hex,
                    }
                ]
            },
        )
        is None
    )
    runtime.on_ticket_events.assert_not_called()
    assert all(invocation[0] == "may_be_enabled" for invocation in runtime.mock_calls)
