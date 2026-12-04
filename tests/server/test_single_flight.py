"""Identical in-flight polls share one run; different callers and routes never do."""

from __future__ import annotations

import asyncio

import httpx
import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from omnigent.server.single_flight import PollSingleFlightMiddleware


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
