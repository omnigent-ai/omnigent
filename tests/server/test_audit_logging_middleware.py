"""Tests for the server request audit-logging helpers.

Covers the two pieces the ``_record_server_metrics`` middleware and the
exception handlers rely on: resolving the operation + session id from the
matched route before routing, and emitting a gated, table-only audit row.
"""

from __future__ import annotations

import logging
import threading

import httpx
import pytest
from fastapi import FastAPI
from starlette.requests import Request
from starlette.routing import Match, Route
from starlette.types import Scope

from omnigent import debug_logging as dl
from omnigent.server.app import _resolve_audit_route


def _app() -> FastAPI:
    app = FastAPI()

    @app.get("/v1/sessions/{session_id}")
    def get_session(session_id: str) -> dict[str, str]:  # pragma: no cover - not called
        return {}

    @app.get("/v1/sessions")
    def list_sessions() -> list[str]:  # pragma: no cover - not called
        return []

    @app.get("/v1/hosts")
    def list_hosts() -> list[str]:  # pragma: no cover - not called
        return []

    return app


def _request(app: FastAPI, method: str, path: str) -> Request:
    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "headers": [],
        "app": app,
        "router": app.router,
    }
    return Request(scope)


def test_resolve_audit_route_session_scoped_extracts_id() -> None:
    app = _app()
    operation, template, session_id, project_id = _resolve_audit_route(
        _request(app, "GET", "/v1/sessions/abc123")
    )
    assert operation == "get_session"
    assert template == "/v1/sessions/{session_id}"
    assert session_id == "abc123"
    assert project_id is None


def test_resolve_audit_route_project_scoped_extracts_id() -> None:
    """Board routes carry their project id without acquiring a session id."""
    app = _app()

    @app.get("/v1/projects/{project_id}/tickets")
    def list_tickets(project_id: str) -> list[str]:
        return []

    assert _resolve_audit_route(_request(app, "GET", "/v1/projects/project_1/tickets")) == (
        "list_tickets",
        "/v1/projects/{project_id}/tickets",
        None,
        "project_1",
    )


def test_resolve_audit_route_list_has_no_session_id() -> None:
    # The list route must NOT capture a spurious session id (the loose path
    # regex would treat a literal next segment as one; the route param does not).
    app = _app()
    operation, _template, session_id, _project_id = _resolve_audit_route(
        _request(app, "GET", "/v1/sessions")
    )
    assert operation == "list_sessions"
    assert session_id is None


def test_resolve_audit_route_non_session_route() -> None:
    app = _app()
    operation, _template, session_id, _project_id = _resolve_audit_route(
        _request(app, "GET", "/v1/hosts")
    )
    assert operation == "list_hosts"
    assert session_id is None


def test_resolve_audit_route_unmatched() -> None:
    app = _app()
    assert _resolve_audit_route(_request(app, "GET", "/nope")) == (
        "unmatched",
        "<unmatched>",
        None,
        None,
    )


@pytest.mark.parametrize("root_path", ["", "/proxy"])
@pytest.mark.parametrize("path", ["/v1/hosts", "/nope"])
def test_resolve_audit_route_skips_impossible_standard_paths(
    monkeypatch: pytest.MonkeyPatch, root_path: str, path: str
) -> None:
    app = _app()
    matched_paths: list[str] = []
    original_matches = Route.matches

    def matches(route: Route, scope: Scope) -> tuple[Match, Scope]:
        matched_paths.append(route.path)
        return original_matches(route, scope)

    monkeypatch.setattr(Route, "matches", matches)
    request = _request(app, "GET", root_path + path)
    request.scope["root_path"] = root_path
    result = _resolve_audit_route(request)
    if path == "/v1/hosts":
        assert result == ("list_hosts", "/v1/hosts", None, None)
        assert matched_paths == ["/v1/hosts"]
    else:
        assert result == ("unmatched", "<unmatched>", None, None)
        assert matched_paths == []


@pytest.mark.parametrize("method", ["GET", "POST", "DELETE"])
def test_resolve_audit_route_preserves_method_matching(method: str) -> None:
    app = _app()

    @app.post("/v1/sessions/{session_id}")
    def post_session(session_id: str) -> dict[str, str]:
        return {}

    result = _resolve_audit_route(_request(app, method, "/v1/sessions/abc123"))
    if method == "DELETE":
        assert result == ("unmatched", "<unmatched>", None, None)
    else:
        operation = "get_session" if method == "GET" else "post_session"
        assert result == (operation, "/v1/sessions/{session_id}", "abc123", None)


@pytest.mark.parametrize("raises", [False, True])
def test_resolve_audit_route_preserves_custom_matchers(raises: bool) -> None:
    app = _app()

    class CustomRoute(Route):
        def matches(self, scope: Scope) -> tuple[Match, Scope]:
            if raises:
                raise ValueError("unavailable custom matcher")
            return Match.FULL, {"path_params": {"session_id": "custom"}}

    async def endpoint(request: Request) -> None:
        pass

    app.router.routes.insert(0, CustomRoute("/other-path", endpoint, name="custom"))
    result = _resolve_audit_route(_request(app, "GET", "/v1/hosts"))
    assert result == (
        ("list_hosts", "/v1/hosts", None, None)
        if raises
        else ("custom", "/other-path", "custom", None)
    )


def test_resolve_audit_route_preserves_mount_matching() -> None:
    app = _app()
    app.mount("/workspace", _app(), name="workspace")
    request = _request(app, "GET", "/proxy/workspace/v1/sessions/abc123")
    request.scope["root_path"] = "/proxy"
    assert _resolve_audit_route(request) == ("workspace", "/workspace", None, None)


@pytest.mark.asyncio
async def test_route_templates_keep_path_converters_on_included_routes() -> None:
    """Start row, end row and metric label agree on one template, ``:path`` intact.

    fastapi 0.162 serves included routes through their original route objects
    with the prefix-applied view riding the request; the pre-routing audit
    row and the post-routing rows/metrics read different halves of that pair,
    so they must be pinned to the same converter-preserving template.
    """
    from fastapi import APIRouter

    from omnigent.server.app import request_route_template_for_metrics

    template_inside_request: str | None = None
    files = APIRouter()

    @files.get("/files/{relative_path:path}")
    async def get_file(session_id: str, relative_path: str, request: Request) -> dict[str, str]:
        # Inside the handler, routing has set scope["route"] and the effective
        # route context exactly as a production request would.
        nonlocal template_inside_request
        template_inside_request = request_route_template_for_metrics(request)
        return {}

    app = FastAPI()
    app.include_router(files, prefix="/v1/sessions/{session_id}")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get("/v1/sessions/abc123/files/a/b.txt")
    assert response.status_code == 200, response.text

    expected = "/v1/sessions/{session_id}/files/{relative_path:path}"
    assert template_inside_request == expected
    operation, start_template, session_id, _project_id = _resolve_audit_route(
        _request(app, "GET", "/v1/sessions/abc123/files/a/b.txt")
    )
    assert operation == "get_file"
    assert start_template == expected
    assert session_id == "abc123"


def test_emit_audit_event_is_noop_when_sink_disabled() -> None:
    # Gated on the debug sink: with no sink, building/emitting is skipped
    # entirely, so nothing reaches the audit logger.
    from omnigent.server.app import _emit_audit_event

    captured: list[logging.LogRecord] = []

    class _Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            captured.append(record)

    handler = _Capture()
    audit_logger = dl.audit_event_logger()
    audit_logger.addHandler(handler)
    try:
        assert not dl.debug_sink_enabled()
        _emit_audit_event(
            "get_session", "start", session_id="s1", route="/v1/sessions/{session_id}"
        )
        assert captured == []
    finally:
        audit_logger.removeHandler(handler)


def test_emit_audit_event_ships_operation_and_phase(monkeypatch: pytest.MonkeyPatch) -> None:
    from omnigent.server.app import _emit_audit_event

    monkeypatch.setattr(dl.DebugLogHandler, "_FLUSH_WAIT", 0.01)
    monkeypatch.setattr(dl, "_active_sink", None)
    batches: list[list[dl.DebugLogRow]] = []
    delivered = threading.Event()

    def send(batch: list[dl.DebugLogRow]) -> None:
        batches.append(batch)
        delivered.set()

    dl.attach_debug_log_sink([], source="server", level=logging.INFO, send=send)
    sink = dl._active_sink
    assert sink is not None
    try:
        _emit_audit_event(
            "get_session",
            "ok",
            session_id="conv_1",
            route="/v1/sessions/{session_id}",
            method="GET",
            status="200",
        )
        assert delivered.wait(timeout=1.0)
        row = batches[0][0]
        assert row["event_name"] == "get_session"
        assert row["session_id"] == "conv_1"
        assert row["attributes"]["phase"] == "ok"
        assert row["attributes"]["route"] == "/v1/sessions/{session_id}"
        assert row["attributes"]["status"] == "200"
    finally:
        dl.audit_event_logger().removeHandler(sink)
        dl.sse_event_logger().removeHandler(sink)
        sink.close()


@pytest.mark.parametrize("project_scoped", [False, True], ids=["session", "project"])
def test_handler_audit_attrs_ride_the_envelope_end_event(
    monkeypatch: pytest.MonkeyPatch,
    project_scoped: bool,
) -> None:
    """Handler and route attrs must reach the production middleware's single end row."""
    from fastapi.testclient import TestClient

    from omnigent.server.app import _HttpMetricsMiddleware
    from omnigent.server.performance_metrics import (
        ServerMetricsOtelPublisher,
        ServerPerformanceMetrics,
    )

    monkeypatch.setattr(dl.DebugLogHandler, "_FLUSH_WAIT", 0.01)
    monkeypatch.setattr(dl, "_active_sink", None)
    rows: list[dl.DebugLogRow] = []
    got_end = threading.Event()

    def send(batch: list[dl.DebugLogRow]) -> None:
        rows.extend(batch)
        for row in batch:
            if row["attributes"].get("phase") in ("ok", "error"):
                got_end.set()

    dl.attach_debug_log_sink([], source="server", level=logging.INFO, send=send)
    sink = dl._active_sink
    assert sink is not None

    app = FastAPI()

    app.add_middleware(
        _HttpMetricsMiddleware,
        metrics=ServerPerformanceMetrics(),
        otel=ServerMetricsOtelPublisher(),
        auth_provider=None,
    )

    @app.post("/v1/sessions/{session_id}/events")
    def post_event(session_id: str) -> dict[str, bool]:
        dl.add_audit_attrs(event_type="message", item_id="it_1")
        return {"queued": True}

    @app.get("/v1/projects/{project_id}/tickets")
    def list_tickets(project_id: str) -> list[str]:
        return []

    try:
        with TestClient(app) as client:
            if project_scoped:
                response = client.get("/v1/projects/project_1/tickets")
            else:
                response = client.post("/v1/sessions/conv_9/events")
            assert response.status_code == 200
        assert got_end.wait(timeout=1.0)
        end_rows = [r for r in rows if r["attributes"].get("phase") == "ok"]
        assert len(end_rows) == 1
        end_row = end_rows[0]
        if project_scoped:
            assert end_row["event_name"] == "list_tickets"
            assert end_row["attributes"]["project_id"] == "project_1"
        else:
            assert end_row["event_name"] == "post_event"
            assert end_row["session_id"] == "conv_9"
            assert end_row["attributes"]["event_type"] == "message"
            assert end_row["attributes"]["item_id"] == "it_1"
            assert "project_id" not in end_row["attributes"]
        assert end_row["attributes"]["status"] == "200"
    finally:
        dl.set_current_session_id(None)
        dl.audit_event_logger().removeHandler(sink)
        dl.sse_event_logger().removeHandler(sink)
        sink.close()


def test_suppressed_request_emits_no_row(monkeypatch: pytest.MonkeyPatch) -> None:
    # A handler that calls mark_request_audit_suppressed() (transient POST /events
    # echoes) produces ZERO audit rows; a normal request on the same route
    # produces exactly one end row (no start row for post_event).
    from fastapi.testclient import TestClient

    from omnigent.server.app import _emit_audit_event, _resolve_audit_route

    monkeypatch.setattr(dl.DebugLogHandler, "_FLUSH_WAIT", 0.01)
    monkeypatch.setattr(dl, "_active_sink", None)
    rows: list[dl.DebugLogRow] = []
    delivered = threading.Event()

    def send(batch: list[dl.DebugLogRow]) -> None:
        rows.extend(batch)
        delivered.set()

    dl.attach_debug_log_sink([], source="server", level=logging.INFO, send=send)
    sink = dl._active_sink
    assert sink is not None

    app = FastAPI()
    _reserved = {
        "_suppress",
        "session_id",
        "phase",
        "route",
        "method",
        "request_id",
        "status",
        "duration_ms",
    }

    @app.middleware("http")
    async def _audit(request: Request, call_next):  # type: ignore[no-untyped-def]
        operation, route, session_id, _project_id = _resolve_audit_route(request)
        dl.set_current_session_id(session_id)
        dl.reset_request_audit_attrs()
        if operation != "post_event":
            _emit_audit_event(operation, "start", session_id=session_id, route=route)
        response = await call_next(request)
        bag = dl.current_request_audit_attrs()
        if not (bag.get("_suppress")):
            end = {k: v for k, v in bag.items() if k not in _reserved}
            end.update(route=route, status=str(response.status_code))
            _emit_audit_event(operation, "ok", session_id=session_id, **end)
        return response

    @app.post("/v1/sessions/{session_id}/events")
    def post_event(session_id: str, transient: bool = False) -> dict[str, bool]:
        dl.add_audit_attrs(event_type="external_output_text_delta" if transient else "message")
        if transient:
            dl.mark_request_audit_suppressed()
        return {"queued": True}

    try:
        with TestClient(app) as client:
            client.post("/v1/sessions/conv_1/events?transient=true")
            client.post("/v1/sessions/conv_1/events")  # normal
        assert delivered.wait(timeout=1.0)
        ev = [r for r in rows if r["event_name"] == "post_event"]
        # Transient -> nothing; normal -> a single end row (no start for post_event).
        assert all(r["attributes"].get("event_type") != "external_output_text_delta" for r in ev)
        assert len(ev) == 1
        assert ev[0]["attributes"]["phase"] == "ok"
        assert ev[0]["attributes"]["event_type"] == "message"
    finally:
        dl.set_current_session_id(None)
        dl.audit_event_logger().removeHandler(sink)
        dl.sse_event_logger().removeHandler(sink)
        sink.close()


def test_reserved_attr_keys_never_crash_and_session_id_binds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A handler that (mis)uses a reserved key like session_id/phase must not
    # collide with the envelope's own args (which would 500 the request); the
    # create-session pattern binds the id via set_current_session_id so the ok
    # row carries it in the session_id column even on a route with no path id.
    from fastapi.testclient import TestClient

    from omnigent.server.app import _emit_audit_event, _resolve_audit_route

    monkeypatch.setattr(dl.DebugLogHandler, "_FLUSH_WAIT", 0.01)
    monkeypatch.setattr(dl, "_active_sink", None)
    rows: list[dl.DebugLogRow] = []
    got_end = threading.Event()

    def send(batch: list[dl.DebugLogRow]) -> None:
        rows.extend(batch)
        for row in batch:
            if row["attributes"].get("phase") in ("ok", "error"):
                got_end.set()

    dl.attach_debug_log_sink([], source="server", level=logging.INFO, send=send)
    sink = dl._active_sink
    assert sink is not None

    app = FastAPI()
    _reserved = {"session_id", "phase", "route", "method", "request_id", "status", "duration_ms"}

    @app.middleware("http")
    async def _audit(request: Request, call_next):  # type: ignore[no-untyped-def]
        operation, route, session_id, _project_id = _resolve_audit_route(request)
        dl.set_current_session_id(session_id)
        dl.reset_request_audit_attrs()
        _emit_audit_event(operation, "start", session_id=session_id, route=route)
        response = await call_next(request)
        bag = dl.current_request_audit_attrs()
        end_session_id = bag.get("session_id") or session_id
        end = {k: v for k, v in bag.items() if k not in _reserved}
        end.update(route=route, status=str(response.status_code))
        _emit_audit_event(operation, "ok", session_id=end_session_id, **end)
        return response

    @app.post("/v1/sessions")
    def create_session() -> dict[str, str]:
        # Mimic the real handler: surface the created id via the bag, and
        # deliberately shove reserved keys through it to prove they can't crash us
        # (a ContextVar set here would not survive the child->parent boundary).
        dl.add_audit_attrs(session_id="sess_created", phase="shadow", agent="polly")
        return {"id": "sess_created"}

    try:
        with TestClient(app) as client:
            resp = client.post("/v1/sessions")
            assert resp.status_code == 200  # no 500 from a reserved-key collision
        assert got_end.wait(timeout=1.0)
        end_row = next(r for r in rows if r["attributes"].get("phase") == "ok")
        assert end_row["event_name"] == "create_session"
        # session_id column comes from set_current_session_id (route has no path id).
        assert end_row["session_id"] == "sess_created"
        # The reserved keys were dropped; the real attribute rode along.
        assert end_row["attributes"]["agent"] == "polly"
        assert end_row["attributes"]["phase"] == "ok"
    finally:
        dl.set_current_session_id(None)
        dl.audit_event_logger().removeHandler(sink)
        dl.sse_event_logger().removeHandler(sink)
        sink.close()


@pytest.mark.parametrize("requested_runner", ["", "new_runner"], ids=["clear", "bind"])
@pytest.mark.asyncio
async def test_attachment_requests_correlate_with_binding_change(
    app: FastAPI,
    client: httpx.AsyncClient,
    requested_runner: str,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Correlate status with clear/rebind requests and isolate subsequent requests."""
    from unittest.mock import AsyncMock

    from omnigent.cli_auth import OMNIGENT_SLICE_KEY_HEADER
    from omnigent.host.launch_audit import launch_audit_headers
    from omnigent.server import app as app_module
    from omnigent.server.auth import RESERVED_USER_LOCAL
    from omnigent.server.routes import sessions as sessions_module
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
    from omnigent.stores.host_store import HostStore
    from tests.server.helpers import create_test_agent, register_test_runner

    agent = await create_test_agent(client, "attachment-audit")
    created = await client.post("/v1/sessions", json={"agent_id": agent["id"]})
    assert created.status_code == 201, created.text
    session_id = created.json()["id"]
    store = SqlAlchemyConversationStore(db_uri)
    HostStore(db_uri).upsert_on_connect("a" * 32, "owner-host", RESERVED_USER_LOCAL)
    store.set_host_id(session_id, "a" * 32, workspace="/test")
    store.replace_runner_id(session_id, "old_runner")
    if requested_runner:
        register_test_runner(app, requested_runner, owner=RESERVED_USER_LOCAL)
        # The registered test runner has no HTTP service or event stream.
        monkeypatch.setattr(sessions_module, "_get_runner_client", AsyncMock(return_value=None))
    rows: list[dict[str, object]] = []

    def capture(operation: str, phase: str, **fields: object) -> None:
        rows.append({"operation": operation, "phase": phase, **fields})

    monkeypatch.setattr(app_module, "_emit_audit_event", capture)
    headers = launch_audit_headers(host_id="caller_b", fresh=False)
    headers.update({"User-Agent": "test-launcher", OMNIGENT_SLICE_KEY_HEADER: "host:caller_b"})
    status = await client.get("/v1/runners/old_runner/status", headers=headers)
    assert status.status_code == 200, status.text
    with caplog.at_level(logging.INFO):
        changed = await client.patch(
            f"/v1/sessions/{session_id}", json={"runner_id": requested_runner}, headers=headers
        )
    assert changed.status_code == 200, changed.text
    assert all(r["client_launch_id"] == headers["X-Omnigent-Launch-Id"] for r in rows)
    assert all(r["client_host_id"] == "caller_b" for r in rows)
    assert all(r["client_user_agent"] == "test-launcher" for r in rows)
    assert all(r["request_slice_key"] == "host:caller_b" for r in rows)
    ended = [r for r in rows if r["phase"] == "ok"]
    assert len(ended) == 2
    assert ended[0]["runner_id"] == "old_runner"
    assert ended[0]["runner_online"] == "False"
    assert ended[1]["session_id"] == session_id
    assert ended[1]["binding_action"] == ("bind" if requested_runner else "clear")
    assert ended[1]["previous_runner_id"] == "old_runner"
    assert ended[1]["previous_host_id"] == "a" * 32
    assert ended[1]["requested_runner_id"] == requested_runner
    assert ended[0]["request_id"] == status.headers["X-Request-Id"]
    assert ended[1]["request_id"] == changed.headers["X-Request-Id"]
    assert ended[0]["request_id"] != ended[1]["request_id"]
    event_name = "session_runner_bound" if requested_runner else "session_runner_unbound"
    binding_events = [r for r in caplog.records if getattr(r, "event_name", None) == event_name]
    assert len(binding_events) == 1
    assert binding_events[0].attributes["previous_runner_id"] == "old_runner"
    assert binding_events[0].attributes["previous_host_id"] == "a" * 32
    if requested_runner:
        assert binding_events[0].attributes["runner_id"] == requested_runner
    conversation = store.get_conversation(session_id)
    assert conversation is not None
    assert conversation.runner_id == (requested_runner or None)
    rows.clear()
    response = await client.get(f"/v1/sessions/{session_id}")
    assert response.status_code == 200
    assert len(rows) == 2
    assert {r["phase"] for r in rows} == {"start", "ok"}
    assert all(r["operation"] == "get_session" for r in rows)
    assert all("client_launch_id" not in r and "client_host_id" not in r for r in rows)


@pytest.mark.parametrize(
    ("runner_id", "included"),
    [("r" * 256, True), ("r" * 257, False), ("runner\ninvalid", False), ("runner\u00e9", False)],
    ids=["at-limit", "over-limit", "control-character", "non-ascii"],
)
async def test_rejected_runner_id_audit_is_bounded(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    runner_id: str,
    included: bool,
) -> None:
    """Rejected bindings retain action context without copying unbounded IDs."""
    from omnigent.server import app as app_module
    from tests.server.helpers import create_test_agent

    agent = await create_test_agent(client, "rejected-binding-audit")
    created = await client.post("/v1/sessions", json={"agent_id": agent["id"]})
    assert created.status_code == 201, created.text
    rows: list[dict[str, object]] = []

    def capture(operation: str, phase: str, **fields: object) -> None:
        rows.append({"operation": operation, "phase": phase, **fields})

    monkeypatch.setattr(app_module, "_emit_audit_event", capture)
    response = await client.patch(
        f"/v1/sessions/{created.json()['id']}", json={"runner_id": runner_id}
    )
    assert response.status_code == 400, response.text
    rejected = [row for row in rows if row.get("status") == "400"]
    assert len(rejected) == 1
    assert rejected[0]["binding_action"] == "bind"
    if included:
        assert rejected[0]["requested_runner_id"] == runner_id
    else:
        assert "requested_runner_id" not in rejected[0]


@pytest.mark.asyncio
async def test_offline_host_send_refusal_logs_warning_and_keeps_response(
    app: FastAPI, client: httpx.AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    from omnigent.errors import ErrorCode, OmnigentError

    async def refuse_send() -> None:
        raise OmnigentError("The host for this session is offline.", code=ErrorCode.HOST_OFFLINE)

    app.add_api_route("/v1/_probe/offline-host-send", refuse_send, methods=["POST"])
    with caplog.at_level(logging.WARNING, logger="omnigent.server.app"):
        response = await client.post("/v1/_probe/offline-host-send")
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "host_offline"
    assert response.json()["error"]["message"] == "The host for this session is offline."
    records = [record for record in caplog.records if record.name == "omnigent.server.app"]
    assert [record.levelno for record in records] == [logging.WARNING]
    assert records[0].getMessage().startswith("Host offline:")
    assert records[0].exc_info is None
