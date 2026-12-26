"""Polling bursts preserve caller isolation and disconnect cleanup."""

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
from fastapi import Request
from starlette.datastructures import Headers
from starlette.types import ASGIApp, Message, Scope

from omnigent.db.db_models import workspace_scope
from omnigent.db.query_context import current_query_name
from omnigent.db.utils import get_or_create_engine
from omnigent.runtime import set_runner_client
from omnigent.server.app import request_route_template_for_metrics
from omnigent.server.feature_flags import resolve_feature_flags
from omnigent.server.single_flight import PollSingleFlightMiddleware
from tests.budgets import budget
from tests.server.routes.test_factory_routes import _project
from tests.server.test_project_access_provider import ALICE, BOB, _build_app, _seed_session

POLL_FEATURES = "serving_capacity"


@pytest.mark.asyncio
async def test_default_startup_preserves_other_middleware(
    runtime_init: None, db_uri: str, tmp_path: Path
) -> None:
    # A real startup guards the sync-work limit and middleware order.
    from anyio import to_thread

    app = _build_app(db_uri, tmp_path, None)
    async with app.router.lifespan_context(app):
        assert (
            [middleware.cls.__name__ for middleware in app.user_middleware],
            to_thread.current_default_thread_limiter().total_tokens,
        ) == (
            [
                "_RejectAgentBrowserMiddleware",
                "_RejectInternalPathsMiddleware",
                "ProjectSessionAccessMiddleware",
                "PublicSharingPolicyMiddleware",
                "AccountAuthorityMiddleware",
                "ForeignSessionWriteMiddleware",
                "_HttpMetricsMiddleware",
                "WebSocketOriginMiddleware",
                "ClientCapabilitiesMiddleware",
                "_WebSocketMetricsMiddleware",
                "PollSingleFlightMiddleware",
            ],
            200,
        )


@dataclass
class _Poll:
    app: ASGIApp
    path: str = "/v1/sessions"
    user: str = ALICE
    workspace: int = 0
    headers: list[tuple[bytes, bytes]] | None = None
    query_string: bytes = b""
    scope: Scope = field(default_factory=dict, init=False)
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
            "query_string": self.query_string,
            "root_path": "",
            "headers": self.headers
            if self.headers is not None
            else [(b"host", b"test"), (b"x-forwarded-email", self.user.encode())],
            "client": ("127.0.0.1", 1234),
            "server": ("test", 80),
        }
        self.scope = scope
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
                    "SELECT project_shares.project_id",
                )
            )
        ):
            statements.append(statement)
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(budget(10)), "test did not release its database read"

    engine = get_or_create_engine(db_uri)
    sa.event.listen(engine, "before_cursor_execute", read)
    try:
        yield entered, release, statements
    finally:
        release.set()
        sa.event.remove(engine, "before_cursor_execute", read)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "isolation",
    [
        "same",
        "user",
        "workspace",
        "duplicate_order",
        "duplicate_same",
        "custom_auth",
        "request_ids",
        "route_labels",
    ],
)
async def test_poll_burst_shares_only_the_same_viewer(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    isolation: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Real SQL and outer metrics expose credential ambiguity and mutable replay across callers.
    session = _seed_session(db_uri, ALICE)
    with workspace_scope(1):
        other_session = _seed_session(db_uri, ALICE)
    expected_last = [session]
    if isolation in {"duplicate_order", "custom_auth"}:
        expected_last = [_seed_session(db_uri, BOB)]
    if isolation == "custom_auth":
        monkeypatch.setenv("OMNIGENT_AUTH_HEADER", "X-Request-Id")
    app = _build_app(db_uri, tmp_path, None, f"-factory,{POLL_FEATURES}")
    polls = [
        _Poll(app)
        for _ in range(
            2 if isolation in {"duplicate_order", "duplicate_same", "custom_auth"} else 20
        )
    ]
    executions = 1
    if isolation == "user":
        polls[-1].user = BOB
        expected_last = []
        executions = 2
    elif isolation == "workspace":
        polls[-1].workspace = 1
        expected_last = [other_session]
        executions = 2
    elif isolation in {"duplicate_order", "duplicate_same"}:
        credentials = [
            (b"x-forwarded-email", ALICE.encode()),
            (b"x-forwarded-email", BOB.encode()),
        ]
        polls[0].headers = [(b"host", b"test"), *credentials]
        polls[1].headers = [
            (b"host", b"test"),
            *(reversed(credentials) if isolation == "duplicate_order" else credentials),
        ]
        executions = 2
    elif isolation == "custom_auth":
        for poll, user in zip(polls, (ALICE, BOB), strict=True):
            poll.headers = [(b"host", b"test"), (b"x-request-id", user.encode())]
        executions = 2
    tasks = [asyncio.create_task(poll.run()) for poll in polls]
    try:
        with _blocked_reads(db_uri, "omnigent.conversation_store.list_conversations") as gate:
            entered, release, statements = gate
            await asyncio.gather(*(poll.started.wait() for poll in polls))
            await asyncio.wait_for(entered.wait(), budget(5))
            release.set()
            await asyncio.wait_for(asyncio.gather(*tasks), budget(10))
            bodies = [poll.body() for poll in polls]
            assert [row["id"] for row in bodies[0]["data"]] == [session]
            assert all(body == bodies[0] for body in bodies[:-1])
            assert [row["id"] for row in bodies[-1]["data"]] == expected_last
            assert len(statements) == executions, statements
            if isolation == "request_ids":
                request_ids = [
                    Headers(raw=poll.messages[0]["headers"])["x-request-id"] for poll in polls
                ]
                assert len(set(request_ids)) == len(polls)
            if isolation == "route_labels":
                assert {
                    request_route_template_for_metrics(Request(poll.scope)) for poll in polls
                } == {"/v1/sessions"}
            # A completed response is never cached; a later poll pays for another real read.
            later = _Poll(app, headers=polls[0].headers)
            await later.run()
            assert later.body() == bodies[0]
            assert len(statements) == executions + 1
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
    app = _build_app(db_uri, tmp_path, None, f"-factory,{POLL_FEATURES}")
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
            await asyncio.wait_for(entered.wait(), budget(5))
            gone = 1 if leaving == "follower" else 0
            polls[gone].disconnect.set()
            await asyncio.wait_for(asyncio.shield(tasks[gone]), budget(2))
            assert polls[gone].messages[0]["status"] == 499
            if leaving == "only":
                await asyncio.wait_for(cancelled.wait(), budget(2))
            else:
                assert not cancelled.is_set()
            release.set()
            await asyncio.wait_for(asyncio.gather(*tasks), budget(5))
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
@pytest.mark.parametrize(
    ("resource", "payload"),
    [
        ("", {"available": True, "pr": {"number": 1, "title": "Example change"}}),
        ("/commits", {"commits": [{"sha": "a" * 40, "title": "Example commit"}]}),
        (
            "/review-threads",
            {"data": [{"id": "thread-1", "comments": {"data": []}}], "has_more": False},
        ),
        (
            "/review-threads/thread-1/comments",
            {"data": [{"id": "comment-1", "body": "Example review"}], "has_more": False},
        ),
    ],
)
async def test_github_poll_bursts_share_only_identical_inflight_reads(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    resource: str,
    payload: dict[str, Any],
) -> None:
    # Fake only the runner transport so route authorization and sharing stay real.
    session = _seed_session(db_uri, ALICE)
    app = _build_app(db_uri, tmp_path, None, f"-factory,{POLL_FEATURES}")
    path = f"/v1/sessions/{session}/resources/github{resource}"
    entered, release = asyncio.Event(), asyncio.Event()
    requests: list[httpx.Request] = []

    async def remote(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        entered.set()
        await release.wait()
        return httpx.Response(200, json=payload)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(remote), base_url="http://runner"
    ) as runner:
        set_runner_client(runner)
        try:
            for features, distinct_pr, expected_reads in (
                (f"-factory,{POLL_FEATURES}", False, 1),
                (f"-factory,{POLL_FEATURES}", True, 2),
                ("-factory", False, 20),
                (f"-factory,{POLL_FEATURES}", False, 1),
            ):
                app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": features})
                entered, release = asyncio.Event(), asyncio.Event()
                before = len(requests)
                polls = [
                    _Poll(
                        app,
                        path,
                        query_string=str(
                            httpx.QueryParams(
                                {
                                    "pr_url": (
                                        "https://github.com/example/repository/pull/"
                                        f"{2 if distinct_pr and index == 19 else 1}"
                                    ),
                                    "allow_cached": "true",
                                    "after": "page-1",
                                }
                            )
                        ).encode(),
                    )
                    for index in range(20)
                ]
                tasks = [asyncio.create_task(poll.run()) for poll in polls]
                try:
                    await asyncio.gather(*(poll.started.wait() for poll in polls))
                    await asyncio.wait_for(entered.wait(), budget(5))
                    release.set()
                    await asyncio.wait_for(asyncio.gather(*tasks), budget(10))
                    assert all(poll.body() == payload for poll in polls)
                    assert len(requests) - before == expected_reads
                    assert {request.url.path for request in requests[before:]} == {path}
                    assert {request.url.params["pr_url"] for request in requests[before:]} == {
                        f"https://github.com/example/repository/pull/{number}"
                        for number in ([1, 2] if distinct_pr else [1])
                    }
                    # A completed read is never reused, including an allow_cached poll.
                    later = _Poll(app, path, query_string=polls[0].query_string)
                    await later.run()
                    assert later.body() == payload
                    assert len(requests) - before == expected_reads + 1
                finally:
                    release.set()
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            set_runner_client(None)
            app.state.factory.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "operation"),
    [
        ("/v1/projects/{project}/tickets", "omnigent.factory.ticket_store.list_tickets"),
        (
            "/v1/factory/shared-projects",
            "omnigent.factory.share_provider.list_projects_shared_with_user",
        ),
    ],
)
async def test_board_poll_burst_executes_one_store_read(
    runtime_init: None, db_uri: str, tmp_path: Path, path: str, operation: str
) -> None:
    # Board bursts must share the actual authorized SQL journey, not just session-list reads.
    app = _build_app(db_uri, tmp_path, None, "factory")
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            project = await _project(client, db_uri)
        # Reuse one running stack to prove enabling and disabling take effect on the next poll.
        for features, expected_reads in (
            ("factory", 20),
            (f"factory,{POLL_FEATURES}", 1),
            ("factory", 20),
        ):
            app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": features})
            polls = [_Poll(app, path.format(project=project)) for _ in range(20)]
            with _blocked_reads(db_uri, operation) as gate:
                entered, release, statements = gate
                tasks = [asyncio.create_task(poll.run()) for poll in polls]
                try:
                    await asyncio.gather(*(poll.started.wait() for poll in polls))
                    await asyncio.wait_for(entered.wait(), budget(5))
                    release.set()
                    await asyncio.wait_for(asyncio.gather(*tasks), budget(10))
                    assert all(poll.body()["data"] == [] for poll in polls)
                    assert len(statements) == expected_reads
                finally:
                    release.set()
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
    finally:
        app.state.factory.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path",
    [
        "/health",
        "/v1/hosts",
        "/v1/hosts/host",
        "/v1/hosts/host/harnesses/claude-native/model-options",
        "/v1/hosts/host/mcp-servers",
        "/v1/hosts/host/plugins",
        "/v1/projects/project/telemetry",
        "/v1/projects/project/factory/beta/spend",
        "/v1/projects/project/factory/mandate-proposals",
        "/v1/sandbox-providers/modal/harnesses/claude-native/model-options",
        "/v1/sessions/session/live-mcp-servers",
        "/v1/sessions/session/child_sessions",
        "/v1/sessions/session/descendants",
        "/v1/sessions/session/agent_costs",
        "/v1/scheduled-tasks/task/runs",
        "/v1/scheduled-tasks/task/run-steps",
        "/v1/scheduled-tasks/task/run-pull-requests",
        "/v1/scheduled-tasks/task/run-stats",
        "/v1/workflows/workflow/runs",
        "/v1/workflows/workflow/runs/run/descendant_runs",
    ],
)
@pytest.mark.parametrize("enabled", [True, False])
async def test_hot_poll_bursts_share_only_in_flight_reads(path: str, enabled: bool) -> None:
    # Hold the downstream read so both requests overlap, without replacing the coalescer.
    entered, release = asyncio.Event(), asyncio.Event()
    executions = 0

    async def endpoint(scope: Scope, receive: Any, send: Any) -> None:
        nonlocal executions
        executions += 1
        number = executions
        entered.set()
        await release.wait()
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": json.dumps({"read": number}).encode()})

    app = PollSingleFlightMiddleware(endpoint, enabled=enabled)
    leader, follower = _Poll(app, path), _Poll(app, path)
    tasks = [asyncio.create_task(leader.run())]
    try:
        await asyncio.wait_for(entered.wait(), budget(5))
        tasks.append(asyncio.create_task(follower.run()))
        await follower.started.wait()
        release.set()
        await asyncio.wait_for(asyncio.gather(*tasks), budget(5))
        expected_reads = 1 if enabled else 2
        assert leader.body() == {"read": 1}
        assert follower.body() == {"read": expected_reads}
        assert executions == expected_reads

        later = _Poll(app, path)
        await later.run()
        assert later.body() == {"read": expected_reads + 1}
        assert executions == expected_reads + 1
    finally:
        release.set()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["non_200", "exception", "set_cookie", "oversized"])
async def test_poll_sharing_boundaries_execute_followers_independently(boundary: str) -> None:
    # These branches decide whether a response crosses callers.
    entered, release = asyncio.Event(), asyncio.Event()
    executions = 0

    async def endpoint(scope: Scope, receive: Any, send: Any) -> None:
        nonlocal executions
        executions += 1
        number = executions
        if number == 1:
            entered.set()
            await release.wait()
        if boundary == "exception" and number == 1:
            raise ValueError("read failed")
        headers = [(b"set-cookie", b"example=value")] if boundary == "set_cookie" else []
        await send(
            {
                "type": "http.response.start",
                "status": 503 if boundary == "non_200" else 200,
                "headers": headers,
            }
        )
        await send(
            {
                "type": "http.response.body",
                "body": str(number).encode() * (16 if boundary == "oversized" else 1),
            }
        )

    app = PollSingleFlightMiddleware(endpoint, max_body_bytes=8)
    leader, follower = _Poll(app), _Poll(app)
    tasks = [asyncio.create_task(leader.run())]
    try:
        await entered.wait()
        tasks.append(asyncio.create_task(follower.run()))
        await follower.started.wait()
        release.set()
        results = await asyncio.gather(*tasks, return_exceptions=True)
        assert executions == 2
        assert b"".join(m.get("body", b"") for m in follower.messages) == (
            b"2" * (16 if boundary == "oversized" else 1)
        )
        if boundary == "exception":
            assert isinstance(results[0], ValueError)
        else:
            assert results == [None, None]
    finally:
        release.set()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
