from __future__ import annotations

import asyncio
import threading

import httpx
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from omnigent.server import request_ordered_executor
from omnigent.server.request_ordered_executor import (
    OldestRequestFirstExecutor,
    RequestOrderMiddleware,
)


def _submit_as_request(executor, started_at, job):
    token = request_ordered_executor._request_started_at.set(started_at)
    try:
        return executor.submit(job)
    finally:
        request_ordered_executor._request_started_at.reset(token)


def test_queued_jobs_run_oldest_request_first(monkeypatch):
    monkeypatch.setattr(request_ordered_executor.time, "monotonic", lambda: 100.0)
    executor = OldestRequestFirstExecutor(max_workers=1)
    release = threading.Event()
    order = []
    blocker = executor.submit(release.wait)
    futures = [
        _submit_as_request(executor, 99.0, lambda: order.append("newer request")),
        executor.submit(lambda: order.append("background")),
        _submit_as_request(executor, 98.0, lambda: order.append("older request")),
        _submit_as_request(executor, 1.0, lambda: order.append("past horizon")),
    ]
    release.set()
    for future in [blocker, *futures]:
        future.result(timeout=5)
    executor.shutdown(wait=True)

    assert order == ["older request", "newer request", "background", "past horizon"]


def test_middleware_stamps_http_requests_for_to_thread():
    async def endpoint(_request: Request) -> JSONResponse:
        return JSONResponse(
            {"stamped": request_ordered_executor._request_started_at.get() is not None}
        )

    app = RequestOrderMiddleware(Starlette(routes=[Route("/", endpoint)]))

    async def call() -> dict[str, bool]:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            return (await client.get("/")).json()

    assert asyncio.run(call()) == {"stamped": True}
    assert request_ordered_executor._request_started_at.get() is None
