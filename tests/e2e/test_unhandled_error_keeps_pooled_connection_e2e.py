"""An unhandled server error must not drop the next request sent on its keep-alive connection.

HTTP/1.1 lets a client reuse a connection for its next request unless the response
says ``Connection: close``, and pooling clients and proxies do. After the server's
catch-all answers an unhandled exception, the framework re-raises it and the server
closes the socket. A request already sent on that socket then gets no answer; a
proxy reports it as a 503 for an unrelated caller.

The server, its database and route are real. The poisoned lookup raises a plain bug-class
exception from below the route, which no specific handler maps, so the catch-all answers
it. The client is a plain HTTP/1.1 keep-alive client that reuses the connection unless
told to close it.

Run::

    .venv/bin/python -m pytest tests/e2e/test_unhandled_error_keeps_pooled_connection_e2e.py -v -s
"""

from __future__ import annotations

import hashlib
import json
import socket
import subprocess
import uuid
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

import pytest

from tests._helpers.live_server import isolated_local_server

_REPO = Path(__file__).resolve().parents[2]
_EXCHANGES = 10
_HEALTHY_PATH = "/v1/sessions?limit=1"

# The poisoned session's lookup fails with a bug-class error that reaches the catch-all.
_BOOTSTRAP = """
import os
import uuid

from sqlalchemy import event
from sqlalchemy.engine import Engine

# Session ids are stored as UUID bytes.
_POISON = uuid.UUID(os.environ["E2E_POISONED_SESSION_ID"]).bytes


@event.listens_for(Engine, "before_cursor_execute")
def _drop_poisoned_lookup(conn, cursor, statement, parameters, context, executemany):
    values = parameters.values() if isinstance(parameters, dict) else parameters or ()
    if any(isinstance(value, (bytes, memoryview)) and bytes(value) == _POISON for value in values):
        raise IndexError("list index out of range")


from omnigent.cli import main

main()
"""

pytestmark = pytest.mark.timeout(300)


@dataclass(frozen=True)
class _Response:
    status: int
    headers: dict[str, str]
    body: bytes


def _read_response(sock: socket.socket) -> _Response:
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = sock.recv(65536)
        if not chunk:
            raise ConnectionError("the server closed the connection before answering")
        data += chunk
    head, _, body = data.partition(b"\r\n\r\n")
    status_line, *header_lines = head.decode("latin-1").split("\r\n")
    headers = {
        name.strip().lower(): value.strip()
        for name, value in (line.split(":", 1) for line in header_lines)
    }
    if headers.get("transfer-encoding", "").lower() == "chunked":
        while not body.endswith(b"0\r\n\r\n"):
            chunk = sock.recv(65536)
            if not chunk:
                raise ConnectionError("the server closed the connection mid-body")
            body += chunk
    else:
        while len(body) < int(headers.get("content-length", "0")):
            chunk = sock.recv(65536)
            if not chunk:
                raise ConnectionError("the server closed the connection mid-body")
            body += chunk
    return _Response(int(status_line.split()[1]), headers, body)


def _request(sock: socket.socket, path: str) -> _Response:
    sock.sendall(f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1\r\nAccept: */*\r\n\r\n".encode())
    return _read_response(sock)


def _keep_alive_pair(port: int, first: str, second: str) -> tuple[_Response, _Response | str]:
    """Send *first*, then *second* on the same connection unless told to close it."""
    sock = socket.create_connection(("127.0.0.1", port), timeout=30)
    try:
        answer = _request(sock, first)
        if answer.headers.get("connection", "").lower() == "close":
            sock.close()
            sock = socket.create_connection(("127.0.0.1", port), timeout=30)
        try:
            return answer, _request(sock, second)
        except OSError as exc:
            return answer, f"{type(exc).__name__}: {exc}"
    finally:
        sock.close()


def test_the_request_after_an_unhandled_error_still_gets_its_answer(tmp_path: Path) -> None:
    poisoned = uuid.uuid4().hex
    with isolated_local_server(
        tmp_path / "server",
        bootstrap=_BOOTSTRAP,
        env={"E2E_POISONED_SESSION_ID": poisoned},
        cwd=_REPO,
    ) as base_url:
        port = urlparse(base_url).port
        assert port is not None
        pairs = [
            _keep_alive_pair(port, f"/v1/sessions/{poisoned}", _HEALTHY_PATH)
            for _ in range(_EXCHANGES)
        ]
    logs = (tmp_path / "server" / "server-home" / ".omnigent" / "logs" / "server").glob("*.log")
    log = "".join(path.read_text(errors="replace") for path in logs)
    failed = [after for _, after in pairs if not isinstance(after, _Response)]
    summary = {
        "commit": subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=_REPO, text=True
        ).strip(),
        "test_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "exchanges": _EXCHANGES,
        "error_statuses": sorted({error.status for error, _ in pairs}),
        "error_connection_headers": sorted(
            {error.headers.get("connection", "<none>") for error, _ in pairs}
        ),
        "next_request_statuses": sorted(
            {after.status for _, after in pairs if isinstance(after, _Response)}
        ),
        "next_requests_dropped": len(failed),
        "first_drop": failed[0] if failed else None,
        "unhandled_exception_logs": log.count("Unhandled exception"),
        "asgi_exception_logs": log.count("Exception in ASGI application"),
    }
    print(f"EVIDENCE {json.dumps(summary)}", flush=True)

    for error, _ in pairs:
        assert error.status == 500, summary
        assert json.loads(error.body)["error"]["code"] == "internal_error", summary
    assert not failed, f"the request after an unhandled error was dropped: {summary}"
    assert all(after.status == 200 for _, after in pairs), summary
    # The error is still logged by the app and by the server, once per failure.
    assert summary["unhandled_exception_logs"] >= _EXCHANGES, summary
    assert summary["asgi_exception_logs"] >= _EXCHANGES, summary
