"""The request-metrics middleware books every request the same way as before.

``_HttpMetricsMiddleware`` is pure ASGI so that a streamed response's chunks go
straight to the client instead of through a per-chunk relay. These tests drive
the real ``create_app`` stack with a few fault routes and pin what it records:
the status booked for normal, missing, failing and streamed responses, the
``X-Request-Id`` header, the access-log line written at response start (with
its duration and request id), that a client disconnecting mid-stream is booked once
and not as a failure, and that an exception after the response started keeps
its committed status.

Two behaviours are intentionally different from the former
``BaseHTTPMiddleware`` and are pinned too:

- the handler runs in the middleware's own context, so a ContextVar it sets is
  visible when the request's end-of-request audit event is emitted;
- the request duration covers the whole streamed body, not just the time to
  the response start.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import APIRouter, Request
from starlette.responses import StreamingResponse

from omnigent.debug_logging import current_session_id, set_current_session_id
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server import app as app_module
from omnigent.server import performance_metrics
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import (
    SqlAlchemyConversationStore,
)
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore

pytestmark = pytest.mark.asyncio

_OK = "/v1/__test_metrics_ok"
_BOOM = "/v1/__test_metrics_boom"
_STREAM = "/v1/__test_metrics_stream"
_ENDLESS = "/v1/__test_metrics_endless"
_LATE_BOOM = "/v1/__test_metrics_late_boom"
_SETS_CONTEXT = "/v1/__test_metrics_sets_context"
_HANGS = "/v1/__test_metrics_hangs"
_CHUNKS = [b"data: one\n\n", b"data: two\n\n", b"data: three\n\n"]
_CHUNK_GAP_S = 0.3


def _fault_router() -> APIRouter:
    router = APIRouter()

    @router.get(_OK)
    async def _ok() -> dict[str, str]:
        return {"ok": "yes"}

    @router.get(_BOOM)
    async def _boom() -> dict[str, str]:
        raise RuntimeError("boom")

    @router.get(_STREAM)
    async def _stream() -> StreamingResponse:
        async def chunks() -> AsyncIterator[bytes]:
            for chunk in _CHUNKS:
                yield chunk
                await asyncio.sleep(_CHUNK_GAP_S)

        return StreamingResponse(chunks(), media_type="text/event-stream")

    @router.get(_ENDLESS)
    async def _endless() -> StreamingResponse:
        async def chunks() -> AsyncIterator[bytes]:
            while True:
                yield b"data: tick\n\n"
                await asyncio.sleep(0.01)

        return StreamingResponse(chunks(), media_type="text/event-stream")

    @router.get(_LATE_BOOM)
    async def _late_boom() -> StreamingResponse:
        async def chunks() -> AsyncIterator[bytes]:
            yield b"data: first\n\n"
            raise RuntimeError("late boom")

        return StreamingResponse(chunks(), media_type="text/event-stream")

    @router.get(_HANGS)
    async def _hangs(request: Request) -> dict[str, str]:
        request.app.state.hang_started.set()
        await asyncio.sleep(3600)
        return {"unreachable": "yes"}  # pragma: no cover

    @router.get(_SETS_CONTEXT)
    async def _sets_context() -> dict[str, str]:
        set_current_session_id("conv_set_by_handler")
        return {"ok": "yes"}

    return router


def _make_app(db_uri: str, tmp_path: Path) -> Any:
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    return app_module.create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifact_store,
        agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
        extra_routers=[(_fault_router(), "", ["metrics-test"])],
    )


@pytest.fixture
def recorded(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[dict[str, Any]]]:
    """Capture each request's OTel duration record and end-of-request audit event."""
    calls: dict[str, list[dict[str, Any]]] = {"durations": [], "ends": []}
    publisher = performance_metrics.ServerMetricsOtelPublisher
    real_record = publisher.record_request_duration

    def record_request_duration(self: Any, **kwargs: Any) -> None:
        calls["durations"].append(kwargs)
        real_record(self, **kwargs)

    monkeypatch.setattr(publisher, "record_request_duration", record_request_duration)
    real_emit = app_module._emit_audit_event

    def emit(operation: str, phase: str, **kwargs: Any) -> None:
        if phase in {"ok", "error"}:
            ambient = current_session_id()
            calls["ends"].append({"phase": phase, "ambient_session_id": ambient, **kwargs})
        real_emit(operation, phase, **kwargs)

    monkeypatch.setattr(app_module, "_emit_audit_event", emit)
    return calls


def _get_scope(path: str) -> dict[str, Any]:
    """An ASGI scope for ``GET path``, as a server builds it."""
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [(b"host", b"test")],
        "client": ("127.0.0.1", 1),
        "server": ("test", 80),
        "state": {},
    }


def _for(calls: list[dict[str, Any]], route: str) -> list[dict[str, Any]]:
    return [c for c in calls if c.get("route") == route]


async def test_status_codes_and_request_id_are_booked_as_before(
    runtime_init: None, db_uri: str, tmp_path: Path, recorded: dict[str, list[dict[str, Any]]]
) -> None:
    transport = httpx.ASGITransport(app=_make_app(db_uri, tmp_path), raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        ok = await client.get(_OK)
        missing = await client.get("/v1/__test_metrics_missing")
        boom = await client.get(_BOOM)

    assert ok.status_code == 200 and ok.headers.get("X-Request-Id")
    assert missing.status_code == 404 and missing.headers.get("X-Request-Id")
    assert boom.status_code == 500
    [ok_duration] = _for(recorded["durations"], _OK)
    assert ok_duration["status_code"] == 200 and ok_duration["failed"] is False
    [boom_duration] = _for(recorded["durations"], _BOOM)
    assert boom_duration["failed"] is True
    [ok_end] = _for(recorded["ends"], _OK)
    assert ok_end["phase"] == "ok" and ok_end["status"] == "200"
    assert ok_end["request_id"] == ok.headers["X-Request-Id"]
    [boom_end] = _for(recorded["ends"], _BOOM)
    assert boom_end["phase"] == "error"


async def test_a_streamed_response_is_booked_as_before(
    runtime_init: None, db_uri: str, tmp_path: Path, recorded: dict[str, list[dict[str, Any]]]
) -> None:
    transport = httpx.ASGITransport(app=_make_app(db_uri, tmp_path))
    async with (
        httpx.AsyncClient(transport=transport, base_url="http://test") as client,
        client.stream("GET", _STREAM) as streamed,
    ):
        body = b"".join([chunk async for chunk in streamed.aiter_raw()])
        request_id = streamed.headers.get("X-Request-Id")

    assert body == b"".join(_CHUNKS)
    assert request_id
    [duration] = _for(recorded["durations"], _STREAM)
    assert duration["status_code"] == 200 and duration["failed"] is False
    [end] = _for(recorded["ends"], _STREAM)
    assert end["phase"] == "ok" and end["request_id"] == request_id


async def test_the_access_log_line_at_response_start_has_its_duration_and_request_id(
    runtime_init: None, db_uri: str, tmp_path: Path
) -> None:
    """The server writes the access line on ``http.response.start``; it must be complete then."""
    app = _make_app(db_uri, tmp_path)
    formatter = performance_metrics.RequestDurationAccessFormatter(
        fmt="%(client_addr)s %(request_line)s %(status_code)s", use_colors=False
    )
    lines: list[str] = []
    request_ids: list[str] = []
    request_delivered = False

    async def receive() -> dict[str, Any]:
        nonlocal request_delivered
        if not request_delivered:
            request_delivered = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await asyncio.Event().wait()
        raise AssertionError("unreachable")  # pragma: no cover

    async def send(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.start":
            # What the server does on the response start: log the access record.
            record = logging.LogRecord(
                "uvicorn.access",
                logging.INFO,
                __file__,
                0,
                '%s - "%s %s HTTP/%s" %d',
                ("127.0.0.1:1", "GET", _STREAM, "1.1", message["status"]),
                None,
            )
            lines.append(formatter.format(record))
            request_ids.extend(v.decode() for k, v in message["headers"] if k == b"x-request-id")

    await asyncio.wait_for(app(_get_scope(_STREAM), receive, send), timeout=10)

    [line] = lines
    [request_id] = request_ids
    logged = re.search(r" (\d+\.\d)ms rid=(\w+)", line)
    assert logged is not None, line
    assert logged.group(2) == request_id
    # The line carries the time to response start, well before the stream's body ends.
    assert float(logged.group(1)) / 1000 < _CHUNK_GAP_S


async def test_a_client_disconnecting_mid_stream_is_booked_once_and_not_as_failed(
    runtime_init: None, db_uri: str, tmp_path: Path, recorded: dict[str, list[dict[str, Any]]]
) -> None:
    app = _make_app(db_uri, tmp_path)
    sent: list[dict[str, Any]] = []
    disconnected = asyncio.Event()
    request_delivered = False

    async def receive() -> dict[str, Any]:
        # Like a real server: the request body once, then block until the client leaves.
        nonlocal request_delivered
        if not request_delivered:
            request_delivered = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await disconnected.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)
        if message["type"] == "http.response.body" and len(sent) >= 3:
            disconnected.set()

    await asyncio.wait_for(app(_get_scope(_ENDLESS), receive, send), timeout=10)

    assert sent[0]["type"] == "http.response.start" and sent[0]["status"] == 200
    assert any(name == b"x-request-id" for name, _ in sent[0]["headers"])
    [duration] = _for(recorded["durations"], _ENDLESS)
    assert duration["status_code"] == 200 and duration["failed"] is False
    assert len(_for(recorded["ends"], _ENDLESS)) == 1


async def test_a_cancelled_request_task_propagates_and_is_booked_once_as_client_closed(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    recorded: dict[str, list[dict[str, Any]]],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A proxy sever or server teardown mid-handler propagates and is booked as a 499."""
    app = _make_app(db_uri, tmp_path)
    app.state.hang_started = asyncio.Event()
    sent: list[dict[str, Any]] = []
    request_delivered = False

    async def receive() -> dict[str, Any]:
        nonlocal request_delivered
        if not request_delivered:
            request_delivered = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await asyncio.Event().wait()
        raise AssertionError("unreachable")  # pragma: no cover

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    caplog.set_level(logging.INFO, logger="omnigent.server.app")
    request = asyncio.create_task(app(_get_scope(_HANGS), receive, send))
    await asyncio.wait_for(app.state.hang_started.wait(), timeout=10)
    request.cancel()
    with pytest.raises(asyncio.CancelledError):
        await request

    assert sent == []
    [duration] = _for(recorded["durations"], _HANGS)
    assert duration["status_code"] == 499 and duration["failed"] is False
    [end] = _for(recorded["ends"], _HANGS)
    assert end["phase"] == "ok" and end["status"] == "499"
    assert any(
        record.levelno == logging.INFO and record.getMessage().endswith(f": GET {_HANGS}")
        for record in caplog.records
        if record.name == "omnigent.server.app"
    ), [record.getMessage() for record in caplog.records]


async def test_an_exception_after_the_response_started_keeps_its_status(
    runtime_init: None, db_uri: str, tmp_path: Path, recorded: dict[str, list[dict[str, Any]]]
) -> None:
    # The transport swallows the app's exception and hands back what was sent.
    transport = httpx.ASGITransport(app=_make_app(db_uri, tmp_path), raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        late = await client.get(_LATE_BOOM)

    assert late.status_code == 200 and late.content == b"data: first\n\n"
    [duration] = _for(recorded["durations"], _LATE_BOOM)
    assert duration["status_code"] == 200 and duration["failed"] is False
    [end] = _for(recorded["ends"], _LATE_BOOM)
    assert end["phase"] == "ok" and end["status"] == "200"


async def test_a_contextvar_set_by_the_handler_is_visible_to_the_end_event(
    runtime_init: None, db_uri: str, tmp_path: Path, recorded: dict[str, list[dict[str, Any]]]
) -> None:
    """Changed on purpose: the handler no longer runs in a child context."""
    transport = httpx.ASGITransport(app=_make_app(db_uri, tmp_path))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        assert (await client.get(_SETS_CONTEXT)).status_code == 200

    [end] = _for(recorded["ends"], _SETS_CONTEXT)
    assert end["ambient_session_id"] == "conv_set_by_handler"


async def test_a_streamed_response_duration_covers_the_whole_body(
    runtime_init: None, db_uri: str, tmp_path: Path, recorded: dict[str, list[dict[str, Any]]]
) -> None:
    """Changed on purpose: the duration ends when the body ends, not at response start."""
    transport = httpx.ASGITransport(app=_make_app(db_uri, tmp_path))
    async with (
        httpx.AsyncClient(transport=transport, base_url="http://test") as client,
        client.stream("GET", _STREAM) as streamed,
    ):
        async for _ in streamed.aiter_raw():
            pass

    [duration] = _for(recorded["durations"], _STREAM)
    assert duration["duration_seconds"] >= _CHUNK_GAP_S * len(_CHUNKS) * 0.9, duration
