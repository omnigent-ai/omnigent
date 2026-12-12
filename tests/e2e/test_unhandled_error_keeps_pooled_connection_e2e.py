"""An unhandled server error must not drop the next request sent on its keep-alive connection.

HTTP/1.1 lets a client reuse a connection for its next request unless the response
says ``Connection: close``, and pooling clients and proxies do. After the server's
catch-all answers an unhandled exception, the framework re-raises it and the server
closes the socket. A request already sent on that socket then gets no answer; a
proxy reports it as a 503 for an unrelated caller.

The server, its database and route are real. The poisoned lookup raises a plain bug-class
exception from below the route, which no specific handler maps, so the catch-all answers
it. The client is the standard library's HTTP/1.1 keep-alive client, which reuses the
connection unless told to close it.

Run::

    .venv/bin/python -m pytest tests/e2e/test_unhandled_error_keeps_pooled_connection_e2e.py -v -s
"""

from __future__ import annotations

import http.client
import json
import uuid
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

import pytest

from tests._helpers.live_server import isolated_local_server

_REPO = Path(__file__).resolve().parents[2]
_EXCHANGES = 10
_HEALTHY_PATH = "/v1/info"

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


def _response(response: http.client.HTTPResponse) -> _Response:
    headers = {name.lower(): value for name, value in response.getheaders()}
    return _Response(response.status, headers, response.read())


def _keep_alive_pair(port: int, first: str, second: str) -> tuple[_Response, _Response | str]:
    """Send *first*, then *second* on one keep-alive connection, as http.client reuses it.

    http.client keeps the socket for the next request unless the response says
    ``Connection: close``, in which case it opens a fresh one.
    """
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
    try:
        connection.request("GET", first)
        answer = _response(connection.getresponse())
        try:
            connection.request("GET", second)
            return answer, _response(connection.getresponse())
        except (http.client.HTTPException, OSError) as exc:
            return answer, f"{type(exc).__name__}: {exc}"
    finally:
        connection.close()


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
