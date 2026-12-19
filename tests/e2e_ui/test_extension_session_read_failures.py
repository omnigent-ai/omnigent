"""Exercise the extension iframe, message channel, limiter, and HTTP client together."""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from playwright.sync_api import Page, expect

_EXTENSION_ID = "example.read-pacing"
_SCRIPT = r"""
const root = document.getElementById('root');
root.innerHTML = '<main style="font:18px system-ui;padding:32px"><h1>Session read recovery</h1>' +
  '<p>Check failure handling, queued cancellation, and recovery.</p>' +
  '<button id="run" disabled>Run read journey</button><pre id="result">Connecting</pre></main>';
const identity = globalThis.__OMNIGENT_EXTENSION__;
const pending = new Map();
let port;
const send = (type, requestId, extra = {}) => port.postMessage({
  ...identity, source: 'omnigent-extension', type, requestId, ...extra
});
const read = (requestId) => new Promise(resolve => {
  pending.set(requestId, resolve);
  send('request', requestId, {
    method: 'sessions.listPage', params: {after: 'read-pacing-' + requestId}
  });
});
window.addEventListener('message', event => {
  if (event.data?.type !== 'init' || !event.ports[0]) return;
  port = event.ports[0];
  port.onmessage = ({data}) => {
    if (data.type === 'response') {
      pending.get(data.requestId)?.(data);
      pending.delete(data.requestId);
    }
  };
  port.postMessage({...identity, source: 'omnigent-extension', type: 'ready'});
  document.getElementById('run').disabled = false;
  document.getElementById('result').textContent = 'Ready';
});
document.getElementById('run').onclick = async () => {
  const result = document.getElementById('result');
  const failed = await read('failed');
  if (failed.error?.code !== 'Unavailable') {
    result.textContent = 'Unexpected failure response: ' + JSON.stringify(failed);
    return;
  }
  void read('cancelled');
  send('cancel', 'cancelled');
  const recovered = await read('recovered');
  result.textContent = JSON.stringify({
    failure: failed.error.code,
    recovered: recovered.result,
    cancelledResponse: !pending.has('cancelled')
  });
};
"""


@contextmanager
def _controlled_backend(upstream: str) -> Iterator[tuple[str, list[dict[str, object]]]]:
    reads: list[dict[str, object]] = []
    extension = {
        "object": "extension",
        "id": _EXTENSION_ID,
        "display_name": "Read pacing",
        "distribution": "example-read-pacing",
        "version": "1.0.0",
        "extension_api": 1,
        "status": "enabled",
        "permissions": ["sessions.read"],
        "pages": [
            {"id": "dashboard", "title": "Read pacing", "route": "dashboard", "view": "dashboard"}
        ],
        "primary_navigation": [],
        "browser": {
            "declared": True,
            "has_styles": False,
            "digest": "a" * 64,
            "script_url": "/read-pacing-extension.js",
            "style_url": None,
        },
    }

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            parsed = urlsplit(self.path)
            cursor = parse_qs(parsed.query).get("after", [""])[0]
            if parsed.path == "/v1/extensions":
                code, body, content_type = (
                    200,
                    json.dumps({"object": "list", "data": [extension]}).encode(),
                    "application/json",
                )
            elif parsed.path == "/read-pacing-extension.js":
                code, body, content_type = 200, _SCRIPT.encode(), "text/javascript"
            elif parsed.path == "/v1/sessions" and cursor.startswith("read-pacing-"):
                reads.append({"cursor": cursor, "at": time.monotonic()})
                code = 503 if cursor.endswith("failed") else 200
                payload = (
                    {"detail": "temporarily unavailable"}
                    if code == 503
                    else {"data": [], "has_more": False, "last_id": None}
                )
                body, content_type = json.dumps(payload).encode(), "application/json"
            else:
                try:
                    response = httpx.get(upstream + self.path, timeout=5, follow_redirects=True)
                    code, body = response.status_code, response.content
                    content_type = response.headers.get("content-type", "application/octet-stream")
                except httpx.HTTPError:
                    code, body, content_type = 502, b"upstream unavailable", "text/plain"
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", reads
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=2)


def test_extension_failed_read_cancellation_and_recovery(
    page: Page, request: pytest.FixtureRequest, tmp_path: Path
) -> None:
    """A failed read consumes the interval and a cancelled queued read sends no HTTP."""
    upstream = request.config.getoption("--ui-base-url") or request.getfixturevalue("live_server")
    with _controlled_backend(upstream) as (base_url, reads):
        page.goto(f"{base_url}/extensions/{_EXTENSION_ID}/dashboard")
        frame = page.frame_locator('iframe[title="Read pacing"]')
        frame.get_by_role("button", name="Run read journey").click()
        result = frame.locator("#result")
        expect(result).to_contain_text('"recovered":{"sessions":[]', timeout=10_000)
        assert json.loads(result.inner_text()) == {
            "failure": "Unavailable",
            "recovered": {"sessions": [], "nextCursor": None, "hasMore": False},
            "cancelledResponse": False,
        }
        assert [read["cursor"] for read in reads] == [
            "read-pacing-failed",
            "read-pacing-recovered",
        ]
        gap = float(reads[1]["at"]) - float(reads[0]["at"])
        assert gap >= 0.095, reads
        (tmp_path / "requests.json").write_text(
            json.dumps({"reads": reads, "gap_seconds": gap}, indent=2)
        )
        page.screenshot(path=str(tmp_path / "extension-read-recovery.png"))
