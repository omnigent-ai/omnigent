"""Polling bursts preserve caller isolation, disconnect cleanup and executor capacity."""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
from fastapi import FastAPI
from starlette.types import Message, Scope

from omnigent.db.db_models import workspace_scope
from omnigent.db.query_context import current_query_name
from omnigent.db.utils import get_or_create_engine
from omnigent.runtime import set_runner_client
from tests.server.routes.test_factory_routes import _project
from tests.server.test_project_access_provider import ALICE, BOB, _build_app, _seed_session


@dataclass
class _Poll:
    app: FastAPI
    path: str = "/v1/sessions"
    user: str = ALICE
    workspace: int = 0
    started: asyncio.Event = field(default_factory=asyncio.Event)
    disconnect: asyncio.Event = field(default_factory=asyncio.Event)
    messages: list[Message] = field(default_factory=list)

    async def run(self) -> None:
        scope: Scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "scheme": "http",
            "method": "GET",
            "path": self.path,
            "raw_path": self.path.encode(),
            "query_string": b"",
            "root_path": "",
            "headers": [(b"host", b"test"), (b"x-forwarded-email", self.user.encode())],
            "client": ("127.0.0.1", 1234),
            "server": ("test", 80),
        }
        request_sent = False

        async def receive() -> Message:
            nonlocal request_sent
            if not request_sent:
                request_sent = True
                return {"type": "http.request", "body": b"", "more_body": False}
            await self.disconnect.wait()
            return {"type": "http.disconnect"}

        async def send(message: Message) -> None:
            self.messages.append(message)

        with workspace_scope(self.workspace):
            self.started.set()
            await self.app(scope, receive, send)

    def body(self) -> Any:
        assert self.messages[0]["status"] == 200, self.messages
        return json.loads(b"".join(message.get("body", b"") for message in self.messages))


@contextmanager
def _blocked_reads(db_uri: str, operation: str) -> Iterator[Any]:
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    release = threading.Event()
    statements: list[str] = []

    def read(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        if current_query_name() == operation and (
            statement.startswith(
                (
                    "SELECT conversations.workspace_id, conversations.id",
                    "SELECT project_tickets.workspace_id",
                )
            )
        ):
            statements.append(statement)
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(10), "test did not release its database read"

    engine = get_or_create_engine(db_uri)
    sa.event.listen(engine, "before_cursor_execute", read)
    try:
        yield entered, release, statements
    finally:
        release.set()
        sa.event.remove(engine, "before_cursor_execute", read)


@pytest.mark.asyncio
@pytest.mark.parametrize("isolation", ["same", "user", "workspace"])
async def test_poll_burst_shares_only_the_same_viewer(
    runtime_init: None, db_uri: str, tmp_path: Path, isolation: str
) -> None:
    # Concurrent tenant isolation and query amplification are plainly useful load contracts.
    session = _seed_session(db_uri, ALICE)
    with workspace_scope(1):
        other_session = _seed_session(db_uri, ALICE)
    app = _build_app(db_uri, tmp_path, None, "-factory")
    polls = [_Poll(app) for _ in range(20)]
    if isolation == "user":
        polls[-1].user = BOB
    elif isolation == "workspace":
        polls[-1].workspace = 1
    tasks = [asyncio.create_task(poll.run()) for poll in polls]
    try:
        with _blocked_reads(db_uri, "omnigent.conversation_store.list_conversations") as gate:
            entered, release, statements = gate
            await asyncio.gather(*(poll.started.wait() for poll in polls))
            await asyncio.wait_for(entered.wait(), 5)
            release.set()
            await asyncio.wait_for(asyncio.gather(*tasks), 10)
        bodies = [poll.body() for poll in polls]
        assert [row["id"] for row in bodies[0]["data"]] == [session]
        assert all(body == bodies[0] for body in bodies[:-1])
        if isolation == "user":
            assert bodies[-1]["data"] == []
        elif isolation == "workspace":
            assert [row["id"] for row in bodies[-1]["data"]] == [other_session]
        else:
            assert bodies[-1] == bodies[0]
        # Each real list execution emits the same SQL shape; concurrent polls pay once per viewer.
        assert len(statements) == (1 if isolation == "same" else 2), statements
        later = _Poll(app)
        await later.run()
        assert later.body() == bodies[0]
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        app.state.factory.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("leaving", ["only", "leader", "follower"])
async def test_file_polls_cancel_only_when_the_last_caller_disconnects(
    runtime_init: None, db_uri: str, tmp_path: Path, leaving: str
) -> None:
    # Real route authorization and a blocked remote read expose cancellation ownership races.
    session = _seed_session(db_uri, ALICE)
    app = _build_app(db_uri, tmp_path, None, "-factory")
    entered, release, cancelled = asyncio.Event(), asyncio.Event(), asyncio.Event()
    requests = 0

    async def remote(request: httpx.Request) -> httpx.Response:
        nonlocal requests
        requests += 1
        entered.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return httpx.Response(200, json={"data": [{"path": "example.py", "status": "modified"}]})

    path = f"/v1/sessions/{session}/resources/environments/default/changes"
    polls = [_Poll(app, path)]
    if leaving != "only":
        polls.extend(_Poll(app, path) for _ in range(19))
    tasks: list[asyncio.Task[None]] = []
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(remote), base_url="http://runner"
    ) as runner:
        set_runner_client(runner)
        try:
            tasks = [asyncio.create_task(poll.run()) for poll in polls]
            await asyncio.gather(*(poll.started.wait() for poll in polls))
            await asyncio.wait_for(entered.wait(), 5)
            gone = 1 if leaving == "follower" else 0
            polls[gone].disconnect.set()
            await asyncio.wait_for(asyncio.shield(tasks[gone]), 2)
            assert polls[gone].messages[0]["status"] == 499
            if leaving == "only":
                await asyncio.wait_for(cancelled.wait(), 2)
            else:
                assert not cancelled.is_set()
            release.set()
            await asyncio.wait_for(asyncio.gather(*tasks), 5)
            for index, poll in enumerate(polls):
                if index != gone:
                    assert poll.body() == {"data": [{"path": "example.py", "status": "modified"}]}
            assert requests == 1
        finally:
            release.set()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            set_runner_client(None)
            app.state.factory.close()


@pytest.mark.asyncio
async def test_board_poll_burst_executes_one_store_read(
    runtime_init: None, db_uri: str, tmp_path: Path
) -> None:
    # Board bursts must share the actual authorized SQL journey, not just session-list reads.
    app = _build_app(db_uri, tmp_path, None, "factory")
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            project = await _project(client, db_uri)
        polls = [_Poll(app, f"/v1/projects/{project}/tickets") for _ in range(20)]
        with _blocked_reads(db_uri, "omnigent.factory.ticket_store.list_tickets") as gate:
            entered, release, statements = gate
            tasks = [asyncio.create_task(poll.run()) for poll in polls]
            try:
                await asyncio.gather(*(poll.started.wait() for poll in polls))
                await asyncio.wait_for(entered.wait(), 5)
                release.set()
                await asyncio.wait_for(asyncio.gather(*tasks), 10)
                assert all(poll.body()["data"] == [] for poll in polls)
                assert len(statements) == 1
            finally:
                release.set()
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
    finally:
        app.state.factory.close()


@pytest.mark.asyncio
async def test_startup_pool_runs_the_configured_number_of_blocking_calls(app: FastAPI) -> None:
    # A real executor barrier detects the separate asyncio cap that limiter checks miss.
    from anyio import to_thread

    async with app.router.lifespan_context(app):
        size = to_thread.current_default_thread_limiter().total_tokens
        barrier = threading.Barrier(size)
        completed = await asyncio.gather(
            *(asyncio.to_thread(barrier.wait, 10) for _ in range(size)),
            return_exceptions=True,
        )
        assert not any(isinstance(result, BaseException) for result in completed), completed
        assert set(completed) == set(range(size))
