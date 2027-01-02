"""Diagnosis only, never merged: the real old-model test behind a proxy that logs every model
request and can hold the turn's request back, as a slow start of its tools would."""

from __future__ import annotations

import http.server
import threading
import time
import urllib.error
import urllib.request
from typing import Any

import pytest
from playwright.sync_api import Page

from tests.e2e_ui import conftest as fixtures
from tests.e2e_ui.chat import test_codex_old_model_startup as real

_LOG: list[str] = []
_HOLD = {"seconds": 0.0}


class _Proxy(http.server.BaseHTTPRequestHandler):
    target = ""

    def log_message(self, *args: Any) -> None:
        pass

    def do_POST(self) -> None:
        body = self.rfile.read(int(self.headers.get("content-length", 0)))
        who = "title" if b"user_message>" in body else "turn"
        arrived = time.strftime("%H:%M:%S")
        if who == "turn":
            time.sleep(_HOLD["seconds"])
        headers = {k: v for k, v in self.headers.items() if k.lower() not in {"host"}}
        request = urllib.request.Request(self.target + self.path, body, headers)
        try:
            reply = urllib.request.urlopen(request, timeout=30)
            status, kind, data = reply.status, reply.headers.get("content-type"), reply.read()
        except urllib.error.HTTPError as error:
            status, kind, data = error.code, "text/plain", error.read()
        _LOG.append(f"{who} arrived={arrived} status={status} {self.path}")
        self.send_response(status)
        self.send_header("content-type", kind or "text/plain")
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


@pytest.fixture(autouse=True, scope="module")
def _proxied_model() -> Any:
    original = fixtures._write_mock_codex_provider_config
    servers = []

    def write(config_home: Any, base_url: str, **kwargs: Any) -> Any:
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Proxy)
        _Proxy.target = base_url.removesuffix("/v1")
        servers.append(server)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return original(config_home, f"http://127.0.0.1:{server.server_port}/v1", **kwargs)

    fixtures._write_mock_codex_provider_config = write
    yield
    fixtures._write_mock_codex_provider_config = original
    for server in servers:
        server.shutdown()


@pytest.mark.timeout(280)
@pytest.mark.parametrize("hold", [0.0, 10.0])
@pytest.mark.parametrize("mocked_native_codex_session", [real._OLD_MODEL], indirect=True)
def test_report(page: Page, mocked_native_codex_session: Any, hold: float) -> None:
    _LOG.clear()
    _HOLD["seconds"] = hold
    try:
        real.test_codex_old_model_does_not_block_first_web_message(
            page, mocked_native_codex_session
        )
        result = "passed"
    except AssertionError as error:
        result = "FAILED " + str(error).splitlines()[0]
    page.wait_for_timeout(8_000)
    pytest.fail(f"WHO hold={hold} {result} log={_LOG}")
