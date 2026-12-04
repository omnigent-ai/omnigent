"""Identical in-flight polls share one run; different callers and routes never do."""

from __future__ import annotations

import asyncio

import httpx
import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from omnigent.server.single_flight import (
    PollSingleFlightMiddleware,
    _read_scopes,
    _write_scopes,
)


def _app(calls: list[str], release: asyncio.Event, *, status: int = 200) -> Starlette:
    async def handler(request: Request) -> Response:
        calls.append(request.headers.get("x-forwarded-email", ""))
        await release.wait()
        return JSONResponse(
            {"path": request.url.path, "viewer": request.headers.get("x-forwarded-email")},
            status_code=status,
            headers={"X-Request-Id": "leader"},
        )

    app = Starlette(
        routes=[
            Route("/v1/projects/{project}/identities", handler, methods=["GET", "POST"]),
            Route("/v1/other", handler),
        ]
    )
    app.add_middleware(PollSingleFlightMiddleware)
    return app


async def _together(
    app: Starlette, release: asyncio.Event, requests: list[tuple[str, str, dict[str, str]]]
):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        pending = [
            asyncio.ensure_future(client.request(method, url, headers=headers))
            for method, url, headers in requests
        ]
        await asyncio.sleep(0.05)
        release.set()
        return await asyncio.gather(*pending)


def test_identical_polls_in_flight_run_once() -> None:
    calls: list[str] = []
    release = asyncio.Event()
    viewer = {"X-Forwarded-Email": "alice@example.com"}
    responses = asyncio.run(
        _together(
            _app(calls, release), release, [("GET", "/v1/projects/p1/identities", viewer)] * 4
        )
    )
    assert calls == ["alice@example.com"]
    assert {r.status_code for r in responses} == {200}
    assert len({r.content for r in responses}) == 1
    # Each caller still gets its own request ID.
    assert len({r.headers["x-request-id"] for r in responses}) == 4


def test_different_viewers_query_routes_and_methods_never_share() -> None:
    calls: list[str] = []
    release = asyncio.Event()
    alice = {"X-Forwarded-Email": "alice@example.com"}
    bob = {"X-Forwarded-Email": "bob@example.com"}
    responses = asyncio.run(
        _together(
            _app(calls, release),
            release,
            [
                ("GET", "/v1/projects/p1/identities", alice),
                ("GET", "/v1/projects/p1/identities", bob),
                ("GET", "/v1/projects/p1/identities?x=1", alice),
                ("GET", "/v1/other", alice),
                ("POST", "/v1/projects/p1/identities", alice),
            ],
        )
    )
    assert sorted(calls) == sorted(
        ["alice@example.com", "bob@example.com"] + ["alice@example.com"] * 3
    )
    assert responses[1].json()["viewer"] == "bob@example.com"


def test_a_failed_run_is_not_shared() -> None:
    calls: list[str] = []
    release = asyncio.Event()
    viewer = {"X-Forwarded-Email": "alice@example.com"}
    responses = asyncio.run(
        _together(
            _app(calls, release, status=503),
            release,
            [("GET", "/v1/projects/p1/identities", viewer)] * 3,
        )
    )
    # Waiting callers ran on their own after the first failed.
    assert len(calls) == 3
    assert {r.status_code for r in responses} == {503}


def test_a_poll_finishes_even_when_its_caller_disconnects() -> None:
    """Some polled reads also repair state, so a caller leaving never stops one halfway."""
    reached_end: list[bool] = []
    started = asyncio.Event()

    async def handler(request: Request) -> Response:
        started.set()
        await asyncio.sleep(0.2)
        reached_end.append(True)
        return JSONResponse({})

    app = Starlette(routes=[Route("/v1/projects/{project}/identities", handler)])
    app.add_middleware(PollSingleFlightMiddleware)

    async def run() -> None:
        disconnect = asyncio.Event()
        messages = [{"type": "http.request", "body": b"", "more_body": False}]

        async def receive() -> dict:
            if messages:
                return messages.pop()
            await disconnect.wait()
            return {"type": "http.disconnect"}

        async def send(_message: dict) -> None:
            return None

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": "/v1/projects/p1/identities",
            "raw_path": b"/v1/projects/p1/identities",
            "query_string": b"",
            "root_path": "",
            "headers": [(b"host", b"test")],
            "client": ("127.0.0.1", 1),
            "server": ("test", 80),
        }
        call = asyncio.ensure_future(app(scope, receive, send))
        await started.wait()
        disconnect.set()
        await asyncio.wait_for(call, timeout=2)

    asyncio.run(run())
    assert reached_end == [True]


@pytest.mark.parametrize("value", ["0", "off"])
def test_the_setting_turns_it_off(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    from omnigent.server.single_flight import SINGLE_FLIGHT_ENV, single_flight_enabled

    monkeypatch.setenv(SINGLE_FLIGHT_ENV, value)
    assert not single_flight_enabled()
    monkeypatch.delenv(SINGLE_FLIGHT_ENV)
    assert single_flight_enabled()


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _cached_app(
    calls: list[str], clock: _Clock, ttl_s: float = 3.0, gate: asyncio.Event | None = None
) -> Starlette:
    async def read(request: Request) -> Response:
        calls.append(f"{request.headers.get('x-forwarded-email', '')} {request.url.path}")
        if gate is not None:
            await gate.wait()
        return JSONResponse({"n": len(calls), "viewer": request.headers.get("x-forwarded-email")})

    async def write(request: Request) -> Response:
        return JSONResponse({"ok": True})

    app = Starlette(
        routes=[
            Route("/v1/projects/{project}", read, methods=["GET"]),
            Route("/v1/projects/{project}", write, methods=["PATCH"]),
            Route("/v1/projects/{project}/identities", read, methods=["GET"]),
            Route("/v1/projects/{project}/identities", write, methods=["POST"]),
            Route("/v1/projects/{project}/identities/{identity}", write, methods=["PATCH"]),
            Route("/v1/projects/{project}/tickets", read, methods=["GET"]),
            Route("/v1/projects/{project}/tickets", write, methods=["POST"]),
            Route("/v1/projects/{project}/tickets/summary", read),
            Route("/v1/projects/{project}/tickets/stages", read, methods=["GET"]),
            Route("/v1/projects/{project}/tickets/stages", write, methods=["PUT"]),
            Route("/v1/projects/{project}/tickets/{ticket}/comments", write, methods=["POST"]),
            Route("/v1/sessions/{session}/events", write, methods=["POST"]),
            Route("/v1/sessions", read),
            Route("/v1/sessions/{session}", read, methods=["GET"]),
            Route("/v1/sessions/{session}", write, methods=["PATCH"]),
        ]
    )
    app.add_middleware(PollSingleFlightMiddleware, ttl_s=ttl_s, clock=clock)
    return app


def _client(app: Starlette) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


ALICE = {"X-Forwarded-Email": "alice@example.com"}
BOB = {"X-Forwarded-Email": "bob@example.com"}


def test_a_repeat_read_within_the_ttl_is_served_kept_then_recomputed() -> None:
    calls: list[str] = []
    clock = _Clock()

    async def run() -> list[int]:
        async with _client(_cached_app(calls, clock)) as client:
            first = await client.get("/v1/projects/p1/identities", headers=ALICE)
            clock.now += 2
            second = await client.get("/v1/projects/p1/identities", headers=ALICE)
            clock.now += 2
            third = await client.get("/v1/projects/p1/identities", headers=ALICE)
            return [first.json()["n"], second.json()["n"], third.json()["n"]]

    assert asyncio.run(run()) == [1, 1, 2]


def test_writes_from_the_same_caller_or_project_make_kept_reads_stale() -> None:
    calls: list[str] = []
    clock = _Clock()

    async def run() -> list[int]:
        async with _client(_cached_app(calls, clock)) as client:
            seen = []
            read = lambda who: client.get("/v1/projects/p1/identities", headers=who)  # noqa: E731
            seen.append((await read(ALICE)).json()["n"])  # computed
            # Alice writes somewhere else entirely: her own reads are stale.
            await client.post("/v1/sessions/s9/events", headers=ALICE)
            seen.append((await read(ALICE)).json()["n"])  # recomputed
            # Bob writes to an unrelated project: Alice's kept read still holds.
            await client.post("/v1/projects/p2/tickets", headers=BOB)
            seen.append((await read(ALICE)).json()["n"])  # kept
            # Bob adds a ticket to the same project: the team list doesn't show tickets.
            await client.post("/v1/projects/p1/tickets", headers=BOB)
            seen.append((await read(ALICE)).json()["n"])  # kept
            # Bob changes the project itself: every kept read of it is stale.
            await client.patch("/v1/projects/p1", headers=BOB)
            seen.append((await read(ALICE)).json()["n"])  # recomputed
            return seen

    assert asyncio.run(run()) == [1, 2, 2, 2, 3]


def test_a_sessions_channel_traffic_marks_only_that_session() -> None:
    calls: list[str] = []
    clock = _Clock()

    async def run() -> list[int]:
        async with _client(_cached_app(calls, clock)) as client:
            read = lambda path: client.get(path, headers=ALICE)  # noqa: E731
            await read("/v1/sessions")  # 1
            await read("/v1/sessions/a")  # 2
            await read("/v1/sessions/b")  # 3
            # Bob's runner posts events to session a: only a's kept read is stale.
            await client.post("/v1/sessions/a/events", headers=BOB)
            seen = [(await read(path)).json()["n"] for path in ("/v1/sessions", "/v1/sessions/b")]
            seen.append((await read("/v1/sessions/a")).json()["n"])  # 4
            # Renaming session b changes the list and b.
            await client.patch("/v1/sessions/b", headers=BOB)
            seen += [(await read(path)).json()["n"] for path in ("/v1/sessions", "/v1/sessions/b")]
            # Alice's own event makes all her kept reads stale.
            await client.post("/v1/sessions/a/events", headers=ALICE)
            seen.append((await read("/v1/sessions")).json()["n"])  # 7
            return seen

    assert asyncio.run(run()) == [1, 3, 4, 5, 6, 7]


@pytest.mark.parametrize(
    ("path", "reads", "writes"),
    [
        ("/v1/sessions", [("sessions",)], [("sessions",)]),
        ("/v1/sessions/s1", [("session", "s1")], [("sessions",), ("session", "s1")]),
        ("/v1/sessions/s1/labels", [("session", "s1")], [("sessions",), ("session", "s1")]),
        ("/v1/sessions/s1/events", [("session", "s1")], [("session", "s1")]),
        ("/v1/sessions/s1/mcp", [("session", "s1")], [("session", "s1")]),
        ("/v1/sessions/s1/policies/evaluate", [("session", "s1")], [("session", "s1")]),
        ("/v1/sessions/s1/policies", [("session", "s1")], [("sessions",), ("session", "s1")]),
        (
            "/v1/projects/p1",
            [("project", "p1", part) for part in ("record", "roles", "stages")],
            [("project", "p1", "record")],
        ),
        (
            "/v1/projects/p1/identities",
            [("project", "p1", "record"), ("project", "p1", "roles")],
            [("project", "p1", "roles")],
        ),
        (
            "/v1/projects/p1/identities/i1/session",
            [("project", "p1", part) for part in ("record", "roles", "stages", "tickets")],
            [("project", "p1", "roles")],
        ),
        (
            "/v1/projects/p1/tickets",
            [("project", "p1", part) for part in ("record", "roles", "stages", "tickets")],
            [("project", "p1", "tickets")],
        ),
        (
            "/v1/projects/p1/tickets/summary",
            [("project", "p1", part) for part in ("record", "roles", "stages", "tickets")],
            [("project", "p1", "tickets")],
        ),
        (
            "/v1/projects/p1/tickets/t1/comments",
            [("project", "p1", part) for part in ("record", "roles", "stages", "tickets")],
            [("project", "p1", "tickets")],
        ),
        (
            "/v1/projects/p1/tickets/stages",
            [("project", "p1", "record"), ("project", "p1", "stages")],
            [("project", "p1", "stages"), ("project", "p1", "tickets")],
        ),
        (
            "/v1/projects/p1/mandate/proposals",
            [("project", "p1", part) for part in ("record", "roles", "stages", "tickets")],
            [("project", "p1", "record")],
        ),
        ("/v1/hosts", [], []),
    ],
)
def test_what_reads_depend_on_and_writes_mark(
    path: str, reads: list[tuple[str, ...]], writes: list[tuple[str, ...]]
) -> None:
    assert list(_read_scopes(path)) == reads
    assert list(_write_scopes(path)) == writes


def test_stage_usage_also_depends_on_tickets() -> None:
    path = "/v1/projects/p1/tickets/stages"
    assert ("project", "p1", "tickets") not in _read_scopes(path, b"")
    assert ("project", "p1", "tickets") in _read_scopes(path, b"include_usage=true")
    assert ("project", "p1", "tickets") in _read_scopes(path, b"x=1&include_usage=1")
    assert ("project", "p1", "tickets") not in _read_scopes(path, b"not_include_usage=1")
    # The board's plain read sends the parameter as false.
    for plain in (b"include_usage=false", b"x=1&include_usage=false", b"include_usage=0"):
        assert ("project", "p1", "tickets") not in _read_scopes(path, plain), plain
    assert ("project", "p1", "tickets") in _read_scopes(path, b"include_usage=True&x=1")


def test_a_project_write_marks_only_the_kept_reads_it_can_change() -> None:
    calls: list[str] = []
    clock = _Clock()
    reads = {
        "record": "/v1/projects/p1",
        "team": "/v1/projects/p1/identities",
        # As the board asks for it.
        "stages": "/v1/projects/p1/tickets/stages?include_usage=false",
        "stage usage": "/v1/projects/p1/tickets/stages?include_usage=true",
        "lanes": "/v1/projects/p1/tickets",
        "summary": "/v1/projects/p1/tickets/summary",
    }

    async def run() -> list[set[str]]:
        async with _client(_cached_app(calls, clock)) as client:

            async def recomputed_after(method: str, path: str) -> set[str]:
                for read in reads.values():
                    await client.get(read, headers=ALICE)
                before = len(calls)
                await client.request(method, path, headers=BOB)
                fresh = set()
                for name, read in reads.items():
                    await client.get(read, headers=ALICE)
                    if len(calls) > before:
                        fresh.add(name)
                        before = len(calls)
                return fresh

            return [
                await recomputed_after("POST", "/v1/projects/p1/tickets/t1/comments"),
                await recomputed_after("PUT", "/v1/projects/p1/tickets/stages"),
                await recomputed_after("PATCH", "/v1/projects/p1/identities/i1"),
                await recomputed_after("PATCH", "/v1/projects/p1"),
            ]

    comment, stages, role, project = asyncio.run(run())
    # A comment changes tickets: the lanes, summary and which stages hold tickets, never
    # the team, the stage definitions or the record.
    assert comment == {"lanes", "summary", "stage usage"}
    assert stages == {"record", "stages", "stage usage", "lanes", "summary"}
    assert role == {"record", "team", "lanes", "summary"}
    assert project == set(reads)


def test_kept_reads_never_cross_viewers() -> None:
    calls: list[str] = []
    clock = _Clock()

    async def run() -> tuple[str, str]:
        async with _client(_cached_app(calls, clock)) as client:
            await client.get("/v1/projects/p1/identities", headers=ALICE)
            bob = await client.get("/v1/projects/p1/identities", headers=BOB)
            alice = await client.get("/v1/projects/p1/identities", headers=ALICE)
            return bob.json()["viewer"], alice.json()["viewer"]

    assert asyncio.run(run()) == ("bob@example.com", "alice@example.com")
    assert calls == [
        "alice@example.com /v1/projects/p1/identities",
        "bob@example.com /v1/projects/p1/identities",
    ]


def test_a_matching_etag_gets_a_304_without_a_body() -> None:
    calls: list[str] = []
    clock = _Clock()

    async def run() -> tuple[int, bytes, str, int]:
        async with _client(_cached_app(calls, clock)) as client:
            first = await client.get("/v1/projects/p1/identities", headers=ALICE)
            etag = first.headers["etag"]
            again = await client.get(
                "/v1/projects/p1/identities", headers={**ALICE, "If-None-Match": etag}
            )
            return (
                again.status_code,
                again.content,
                again.headers.get("etag", ""),
                first.status_code,
            )

    status, body, etag, first_status = asyncio.run(run())
    assert (first_status, status, body) == (200, 304, b"")
    assert etag.startswith('W/"')


def test_a_ttl_of_zero_keeps_nothing() -> None:
    calls: list[str] = []
    clock = _Clock()

    async def run() -> None:
        async with _client(_cached_app(calls, clock, ttl_s=0)) as client:
            await client.get("/v1/projects/p1/identities", headers=ALICE)
            await client.get("/v1/projects/p1/identities", headers=ALICE)

    asyncio.run(run())
    assert len(calls) == 2


def test_a_read_that_overlaps_a_write_is_not_kept_as_current() -> None:
    calls: list[str] = []
    clock = _Clock()
    gate = asyncio.Event()

    async def run() -> int:
        async with _client(_cached_app(calls, clock, gate=gate)) as client:
            slow_read = asyncio.ensure_future(
                client.get("/v1/projects/p1/identities", headers=BOB)
            )
            await asyncio.sleep(0.05)
            # A write the read depends on lands while the read is still building its answer.
            await client.post("/v1/projects/p1/identities", headers=ALICE)
            gate.set()
            await slow_read
            after = await client.get("/v1/projects/p1/identities", headers=BOB)
            return after.json()["n"]

    assert asyncio.run(run()) == 2


def _middleware(calls: list[str], clock: _Clock) -> PollSingleFlightMiddleware:
    async def read(request: Request) -> Response:
        calls.append(f"{request.headers.get('x-forwarded-email', '')} {request.url.path}")
        return JSONResponse({"n": len(calls)})

    async def write(request: Request) -> Response:
        return JSONResponse({"ok": True})

    inner = Starlette(
        routes=[
            Route("/v1/projects/{project}/identities", read),
            Route("/v1/sessions", read),
            Route("/v1/projects/{project}/shares", write, methods=["POST"]),
            Route("/v1/sessions/{session}/events", write, methods=["POST"]),
        ]
    )
    return PollSingleFlightMiddleware(inner, ttl_s=3.0, clock=clock)


def test_the_version_table_stays_bounded() -> None:
    """Old write marks are dropped once nothing kept could depend on them."""
    clock = _Clock()
    middleware = _middleware([], clock)

    async def run() -> None:
        transport = httpx.ASGITransport(app=middleware)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            for index in range(200):
                await client.post(
                    f"/v1/sessions/s{index}/events",
                    headers={"X-Forwarded-Email": f"agent{index}@example.com"},
                )
            clock.now += 10
            await client.post("/v1/sessions/last/events", headers=ALICE)

    asyncio.run(run())
    assert len(middleware._bumped) <= 3


def test_per_launch_headers_on_a_write_still_bump_the_caller() -> None:
    calls: list[str] = []
    clock = _Clock()
    middleware = _middleware(calls, clock)

    async def run() -> list[int]:
        transport = httpx.ASGITransport(app=middleware)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            first = await client.get("/v1/projects/p1/identities", headers=ALICE)
            launch = {**ALICE, "X-Omnigent-Launch-Id": "launch-123"}
            await client.post("/v1/sessions/s1/events", headers=launch)
            second = await client.get("/v1/projects/p1/identities", headers=ALICE)
            return [first.json()["n"], second.json()["n"]]

    assert asyncio.run(run()) == [1, 2]


@pytest.mark.parametrize(
    "access_write",
    ["/v1/projects/p1/shares", "/v1/projects/p1/transfer/t1/accept", "/v1/sharing"],
)
def test_a_sharing_change_makes_every_kept_read_stale(access_write: str) -> None:
    calls: list[str] = []
    clock = _Clock()
    middleware = _middleware(calls, clock)

    async def run() -> list[int]:
        transport = httpx.ASGITransport(app=middleware)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            first = await client.get("/v1/sessions", headers=BOB)
            kept = await client.get("/v1/sessions", headers=BOB)
            # Alice changes who may read what: Bob's kept session list must not outlive it.
            await client.post(access_write, headers=ALICE)
            after = await client.get("/v1/sessions", headers=BOB)
            return [first.json()["n"], kept.json()["n"], after.json()["n"]]

    assert asyncio.run(run()) == [1, 1, 2]


def test_shared_builds_share_one_run_and_fall_back_when_it_fails_or_stalls():
    import threading

    from omnigent.server.single_flight import SharedBuilds

    builds: SharedBuilds[str] = SharedBuilds(wait_s=5.0)
    release = threading.Event()
    calls: list[str] = []
    results: dict[str, object] = {}

    def leading(outcome: str):
        def build() -> str:
            calls.append("leader")
            release.wait(5.0)
            if outcome == "raise":
                raise RuntimeError("leader failed")
            return "shared"

        return build

    def follower() -> str:
        calls.append("follower")
        return "own"

    def run(name: str, build) -> None:
        try:
            results[name] = builds.run("key", build)
        except RuntimeError as exc:
            results[name] = exc

    for outcome, expected in (("ok", "shared"), ("raise", "own")):
        calls.clear()
        release.clear()
        leader = threading.Thread(target=run, args=("leader", leading(outcome)))
        leader.start()
        while "key" not in builds._running:
            release.wait(0.01)
        waiter = threading.Thread(target=run, args=("waiter", follower))
        waiter.start()
        while builds._running["key"].waiters < 1:
            release.wait(0.01)
        release.set()
        leader.join()
        waiter.join()
        assert results["waiter"] == expected
        # A waiter builds only when the build it waited for failed.
        assert calls.count("follower") == (outcome == "raise")
    assert builds._running == {}

    stalled: SharedBuilds[str] = SharedBuilds(wait_s=0.05)
    hold = threading.Event()
    started = threading.Event()

    def slow() -> str:
        started.set()
        hold.wait(5.0)
        return "slow"

    leader = threading.Thread(target=lambda: stalled.run("key", slow))
    leader.start()
    started.wait(5.0)
    assert stalled.run("key", lambda: "own") == "own"
    hold.set()
    leader.join()


async def test_async_shared_builds_share_one_run_survive_a_leaving_caller_and_fall_back():
    from omnigent.server.single_flight import AsyncSharedBuilds

    builds: AsyncSharedBuilds[str] = AsyncSharedBuilds()
    release = asyncio.Event()
    calls: list[str] = []

    async def build(outcome: str = "ok") -> str:
        calls.append(outcome)
        await release.wait()
        if outcome == "raise":
            raise RuntimeError("leader failed")
        return "shared"

    async def own() -> str:
        calls.append("own")
        return "own"

    # Two callers, one build; the first leaving early doesn't cancel it for the second.
    first = asyncio.create_task(builds.run("key", build))
    await asyncio.sleep(0)
    second = asyncio.create_task(builds.run("key", own))
    await asyncio.sleep(0)
    first.cancel()
    release.set()
    assert await second == "shared"
    assert calls == ["ok"]
    with pytest.raises(asyncio.CancelledError):
        await first

    # A failed build makes the waiting caller build its own.
    release.clear()
    calls.clear()
    leader = asyncio.create_task(builds.run("key", lambda: build("raise")))
    await asyncio.sleep(0)
    waiter = asyncio.create_task(builds.run("key", own))
    await asyncio.sleep(0)
    release.set()
    with pytest.raises(RuntimeError):
        await leader
    assert await waiter == "own"
    assert calls == ["raise", "own"]
    assert builds._running == {}
