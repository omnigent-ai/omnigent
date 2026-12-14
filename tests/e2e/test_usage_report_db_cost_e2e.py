"""E2E: ``GET /v1/usage``'s database work must not grow with the caller's sessions.

The usage report (``omni usage``, the SDK's ``get_usage``, the web Usage page)
sums every listed session's sub-agent tree. Reading those trees one session at
a time cost about three SQL statements per session, so a user with a few
hundred sessions paid hundreds of statements per report.

Reproduction shape (no LLM, pure HTTP):

1. Start an in-test OTLP/HTTP collector, then a real ``omnigent server``
   subprocess from this checkout with telemetry on, so the server's own
   SQLAlchemy instrumentation exports one span per SQL statement.
2. As one user, create top-level sessions over HTTP, some with a small
   sub-agent tree (child and grandchild), and post each session's cost as an
   ``external_session_usage`` event, the way native harnesses report it.
3. Call ``GET /v1/usage`` under a known W3C ``traceparent`` and count the SQL
   spans in that trace. Then add more sessions and count again.
4. Assert the report is right (every root listed, each root's cost is its
   subtree's sum) and that the extra sessions add fewer statements than
   sessions. Reading each tree on its own adds about three per session.

The server always runs this checkout (``sys.executable`` plus the worktree on
``PYTHONPATH``), so compat cells that pin an older server still test this one.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import secrets
import signal
import subprocess
import sys
import tarfile
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN
from tests.e2e.conftest import find_free_port

_REPO_ROOT = Path(__file__).resolve().parents[2]
_OWNER_EMAIL = "usage-db-cost-owner@e2e.test"
_AGENT_NAME = "e2e-usage-db-cost"
# Sessions per seeding round: every third gets a child and a grandchild.
_FIRST_ROUND = 6
_SECOND_ROUND = 30
_SERVER_START_TIMEOUT_S = 90.0
_SPAN_SETTLE_S = 1.5
_SPAN_DEADLINE_S = 30.0
# The SQLAlchemy instrumentation's statement attribute (old and new semantic conventions).
_SQL_TEXT_ATTRIBUTES = frozenset({"db.statement", "db.query.text"})


class _OtlpTraceCollector:
    """Minimal OTLP/HTTP trace sink that records each exported span's trace and attributes."""

    def __init__(self) -> None:
        self.spans: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        self._port = find_free_port()
        collector = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # http.server API name
                length = int(self.headers.get("Content-Length", 0))
                body = self.rfile.read(length)
                if self.headers.get("Content-Encoding") == "gzip":
                    body = gzip.decompress(body)
                if self.path == "/v1/traces":
                    collector._record(body)
                self.send_response(200)
                self.send_header("Content-Type", "application/x-protobuf")
                self.end_headers()

            def log_message(self, *args: Any) -> None:
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", self._port), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    @property
    def endpoint(self) -> str:
        return f"http://127.0.0.1:{self._port}"

    def _record(self, body: bytes) -> None:
        from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
            ExportTraceServiceRequest,
        )

        req = ExportTraceServiceRequest()
        req.ParseFromString(body)
        rows = [
            {
                "trace_id": span.trace_id.hex(),
                "name": span.name,
                "attributes": {attr.key for attr in span.attributes},
            }
            for resource_spans in req.resource_spans
            for scope_spans in resource_spans.scope_spans
            for span in scope_spans.spans
        ]
        with self._lock:
            self.spans.extend(rows)

    def trace(self, trace_id: str) -> list[dict[str, Any]]:
        with self._lock:
            return [span for span in self.spans if span["trace_id"] == trace_id]

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


def _bundle() -> bytes:
    config = yaml.dump(
        {
            "spec_version": 1,
            "name": _AGENT_NAME,
            "executor": {"type": "omnigent", "config": {"harness": "openai-agents"}},
            "llm": {"model": _AGENT_NAME, "connection": {"api_key": "test-key"}},
        }
    ).encode()
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        info = tarfile.TarInfo(name="config.yaml")
        info.size = len(config)
        tf.addfile(info, io.BytesIO(config))
    return buf.getvalue()


@pytest.fixture(scope="module")
def traced_server(
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[tuple[str, _OtlpTraceCollector]]:
    """A real server from this checkout, exporting its SQL spans to an in-test collector."""
    collector = _OtlpTraceCollector()
    root = tmp_path_factory.mktemp("usage_db_cost")
    for name in ("home", "config", "data", "artifacts"):
        (root / name).mkdir()
    port = find_free_port()
    env = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join(
            [str(_REPO_ROOT), *filter(None, [os.environ.get("PYTHONPATH")])]
        ),
        "HOME": str(root / "home"),
        "OMNIGENT_CONFIG_HOME": str(root / "config"),
        "OMNIGENT_DATA_DIR": str(root / "data"),
        "OMNIGENT_TELEMETRY_ENABLED": "true",
        "OMNIGENT_OTEL_FASTAPI_INSTRUMENTATION": "true",
        "OTEL_EXPORTER_OTLP_ENDPOINT": collector.endpoint,
        "OTEL_EXPORTER_OTLP_PROTOCOL": "http/protobuf",
        "OTEL_METRICS_EXPORTER": "none",
        "OTEL_LOGS_EXPORTER": "none",
        "OTEL_TRACES_SAMPLER": "parentbased_always_on",
        "OTEL_BSP_SCHEDULE_DELAY": "200",
    }
    log_path = root / "server.log"
    log_handle = open(log_path, "w")  # noqa: SIM115 — handle lives for Popen's lifetime
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "omnigent.cli",
            "server",
            "--port",
            str(port),
            "--database-uri",
            f"sqlite:///{root / 'usage.db'}",
            "--artifact-location",
            str(root / "artifacts"),
        ],
        env=env,
        cwd=str(_REPO_ROOT),
        stdout=log_handle,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    base_url = f"http://localhost:{port}"
    try:
        deadline = time.monotonic() + _SERVER_START_TIMEOUT_S
        while True:
            if proc.poll() is not None:
                raise RuntimeError(
                    f"server exited {proc.returncode}:\n{log_path.read_text()[-3000:]}"
                )
            try:
                if httpx.get(f"{base_url}/health", timeout=2).status_code == 200:
                    break
            except httpx.TransportError:
                pass
            if time.monotonic() > deadline:
                raise RuntimeError(f"server not healthy:\n{log_path.read_text()[-3000:]}")
            time.sleep(0.5)
        yield base_url, collector
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGTERM)
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait(timeout=5)
        log_handle.close()
        collector.close()


class _Caller:
    """One user's HTTP client against the traced server."""

    def __init__(self, base_url: str) -> None:
        self.client = httpx.Client(
            base_url=base_url,
            timeout=120,
            headers={"Origin": OMNIGENT_INTERNAL_WS_ORIGIN, "X-Forwarded-Email": _OWNER_EMAIL},
        )
        self.agent_id: str | None = None
        self.own_cost: dict[str, float] = {}
        self.children: dict[str, list[str]] = {}
        self.roots: list[str] = []

    def _create(self, *, parent: str | None = None) -> str:
        if self.agent_id is None:
            resp = self.client.post(
                "/v1/sessions",
                data={"metadata": json.dumps({})},
                files={"bundle": ("agent.tar.gz", _bundle(), "application/gzip")},
            )
        else:
            body: dict[str, Any] = {"agent_id": self.agent_id}
            if parent is not None:
                body["parent_session_id"] = parent
            resp = self.client.post("/v1/sessions", json=body)
        assert resp.status_code == 201, f"session create: {resp.status_code} {resp.text}"
        created = resp.json()
        session_id = created["session_id"] if "session_id" in created else created["id"]
        if self.agent_id is None:
            self.agent_id = created["agent_id"]
        cost = round(0.01 * (len(self.own_cost) + 1), 2)
        posted = self.client.post(
            f"/v1/sessions/{session_id}/events",
            json={"type": "external_session_usage", "data": {"cumulative_cost_usd": cost}},
        )
        assert posted.status_code == 202, f"usage event: {posted.status_code} {posted.text}"
        self.own_cost[session_id] = cost
        self.children[session_id] = []
        if parent is not None:
            self.children[parent].append(session_id)
        return session_id

    def seed(self, count: int) -> None:
        for index in range(count):
            root = self._create()
            self.roots.append(root)
            if index % 3 == 0:
                child = self._create(parent=root)
                self._create(parent=child)

    def subtree_cost(self, session_id: str) -> float:
        return self.own_cost[session_id] + sum(
            self.subtree_cost(c) for c in self.children[session_id]
        )

    def report(self, collector: _OtlpTraceCollector) -> tuple[dict[str, Any], int]:
        """``GET /v1/usage`` under a fresh trace; returns the report and its SQL span count."""
        trace_id = secrets.token_hex(16)
        resp = self.client.get(
            "/v1/usage", headers={"traceparent": f"00-{trace_id}-{secrets.token_hex(8)}-01"}
        )
        assert resp.status_code == 200, f"{resp.status_code} {resp.text}"
        # Spans arrive in batches; wait until the trace stops growing.
        deadline = time.monotonic() + _SPAN_DEADLINE_S
        seen, stable_since = -1, time.monotonic()
        while time.monotonic() < deadline:
            count = len(collector.trace(trace_id))
            if count != seen:
                seen, stable_since = count, time.monotonic()
            elif count and time.monotonic() - stable_since >= _SPAN_SETTLE_S:
                break
            time.sleep(0.1)
        spans = collector.trace(trace_id)
        assert spans, "no spans exported for the usage request: is server telemetry wired?"
        statements = [span for span in spans if span["attributes"] & _SQL_TEXT_ATTRIBUTES]
        assert statements, (
            f"no SQL spans in the request's trace: {sorted({s['name'] for s in spans})}"
        )
        return resp.json(), len(statements)


def _check_report(caller: _Caller, report: dict[str, Any]) -> None:
    by_id = {session["id"]: session for session in report["sessions"]}
    assert set(by_id) == set(caller.roots), (
        "the report must list exactly the caller's top-level sessions"
    )
    for root in caller.roots:
        assert by_id[root]["cost_usd"] == pytest.approx(caller.subtree_cost(root)), root
    assert report["total_cost_usd"] == pytest.approx(sum(caller.own_cost.values()))


def _digest(report: dict[str, Any]) -> str:
    # Session ids are random per run, so the digest covers each row's values in report order.
    rows = [
        {k: v for k, v in session.items() if k not in ("id", "created_at", "updated_at", "title")}
        for session in report["sessions"]
    ]
    return hashlib.sha256(json.dumps(rows, sort_keys=True).encode()).hexdigest()


def test_usage_report_sql_statements_do_not_grow_with_sessions(
    traced_server: tuple[str, _OtlpTraceCollector],
) -> None:
    base_url, collector = traced_server
    caller = _Caller(base_url)
    try:
        caller.seed(_FIRST_ROUND)
        caller.report(collector)  # warm the server's caches once
        first, first_statements = caller.report(collector)
        _check_report(caller, first)

        caller.seed(_SECOND_ROUND)
        second, second_statements = caller.report(collector)
        _check_report(caller, second)
    finally:
        caller.client.close()

    growth = second_statements - first_statements
    print(
        f"\nT2353E2E sessions {_FIRST_ROUND}->{_FIRST_ROUND + _SECOND_ROUND} "
        f"sql_statements {first_statements}->{second_statements} growth {growth} "
        f"report_digest {_digest(second)}"
    )
    # Reading each listed session's tree on its own costs about three statements
    # per session; the report should read a listing page's trees together.
    assert growth < _SECOND_ROUND, (
        f"{_SECOND_ROUND} more sessions added {growth} SQL statements to one usage report "
        f"({first_statements} -> {second_statements})"
    )
