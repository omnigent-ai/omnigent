"""E2E: a space frame refuses child frames and blocks navigation away from its page.

A space runs its script in a sandboxed frame. The frame must not create nested documents,
must not expose peer connections to the space's script, and must stop when it starts to leave
its page. These tests run the real server and the built frame. The landing page is served from
loopback, and the marker strings are synthetic.
"""

from __future__ import annotations

import html as html_lib
import json
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest
from playwright.sync_api import Page, expect

from tests._helpers.compat import compat_server_cwd, server_executable, server_pythonpath
from tests._helpers.live_server import isolated_local_server
from tests._helpers.polling import poll_until
from tests.e2e_ui.conftest import _BUILD_OUTPUT, _REPO_ROOT

_STOPPED_ALERT = "This space tried to leave its page, so Omnigent stopped it"
_NESTED_MARKER = "nested frame ran"
_SETTLE_S = 5.0


@dataclass
class LandingServer:
    """Loopback server with one ordinary page; it keeps the paths requested from it."""

    base: str
    requested: list[str] = field(default_factory=list)
    lock: threading.Lock = field(default_factory=threading.Lock)

    @property
    def page_url(self) -> str:
        return f"{self.base}/landing"

    def requested_paths(self) -> list[str]:
        with self.lock:
            return list(self.requested)


@pytest.fixture(scope="module")
def landing_server() -> Iterator[LandingServer]:
    holder: dict[str, LandingServer] = {}
    body = b"<!doctype html><title>Landing</title><p>Landing page</p>"

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            with holder["server"].lock:
                holder["server"].requested.append(self.path)
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args) -> None:  # quiet
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    holder["server"] = LandingServer(base=f"http://127.0.0.1:{server.server_address[1]}")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield holder["server"]
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture(scope="module")
def spaces_server(built_spa: None, tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    with isolated_local_server(
        tmp_path_factory.mktemp("space_frame_isolation"),
        env={
            "OMNIGENT_FEATURES": "spaces",
            "OMNIGENT_WEB_UI_DIST": str(_BUILD_OUTPUT),
            "PYTHONPATH": server_pythonpath(_REPO_ROOT),
        },
        executable=server_executable(),
        cwd=compat_server_cwd(),
        health_timeout=180.0,
    ) as base_url:
        yield base_url


def _make_space(base: str, name: str, html: str) -> str:
    created = httpx.post(f"{base}/v1/spaces", json={"name": name}, timeout=30.0)
    created.raise_for_status()
    space_id = created.json()["id"]
    rev = httpx.post(
        f"{base}/v1/spaces/{space_id}/revisions",
        json={"html": html, "sdk_version": 1, "capabilities": []},
        timeout=30.0,
    )
    assert rev.status_code == 201, rev.text
    pub = httpx.post(
        f"{base}/v1/spaces/{space_id}/publish",
        json={"revision_id": rev.json()["id"]},
        timeout=30.0,
    )
    assert pub.status_code in (200, 201), pub.text
    return space_id


def _open(page: Page, base: str, space_id: str) -> None:
    page.goto(f"{base}/space/{space_id}")
    page.wait_for_load_state("domcontentloaded")


def _frame_text(page: Page) -> str:
    return page.frame_locator("iframe[sandbox]").locator("#log").inner_text(timeout=20_000)


def _js_string(value: str) -> str:
    """A JavaScript string literal that is safe inside an HTML script element."""
    return json.dumps(value).replace("</", "<\\/")


def _space_page(script: str, extra_body: str = "") -> str:
    """A space page with a ``#log`` element, a relay for nested-frame markers, and its script."""
    return (
        "<!doctype html><html><head><meta charset=utf-8></head><body>"
        "<pre id=log></pre>"
        "<script>"
        "const log = (m) => { document.getElementById('log').textContent += m + '\\n'; };"
        "window.addEventListener('message', (ev) => {"
        f" if (ev.data && ev.data.nestedMarker) log('{_NESTED_MARKER}'); }});"
        "</script>"
        f"{extra_body}"
        f"<script>{script}</script>"
        "</body></html>"
    )


# A nested document's script reports to its parent, the space, which logs the marker.
_NESTED_SCRIPT = "parent.postMessage({nestedMarker: 'ran'}, '*');"


def _route_page(route: str) -> str:
    nested_srcdoc = f"<script>{_NESTED_SCRIPT}</script>"
    if route == "markup":
        frame = f'<iframe srcdoc="{html_lib.escape(nested_srcdoc, quote=True)}"></iframe>'
        return _space_page("log('ready');", extra_body=frame)
    if route == "create-srcdoc":
        script = (
            "try { const frame = document.createElement('iframe');"
            f" frame.srcdoc = {_js_string(nested_srcdoc)};"
            "document.body.appendChild(frame); }"
            " catch (error) { log('refused: ' + error.message); }"
            "log('ready');"
        )
    elif route == "innerhtml-srcdoc":
        markup = f'<iframe srcdoc="{html_lib.escape(nested_srcdoc, quote=True)}"></iframe>'
        script = (
            "try { const box = document.createElement('div');"
            f" box.innerHTML = {_js_string(markup)};"
            "document.body.appendChild(box); }"
            " catch (error) { log('refused: ' + error.message); }"
            "log('ready');"
        )
    elif route == "javascript-src":
        script = (
            "try { const frame = document.createElement('iframe');"
            f" frame.src = {_js_string('javascript:' + _NESTED_SCRIPT)};"
            "document.body.appendChild(frame); }"
            " catch (error) { log('refused: ' + error.message); }"
            "log('ready');"
        )
    else:  # pragma: no cover - CHILD_FRAME_ROUTES guards this
        raise AssertionError(route)
    return _space_page(script)


CHILD_FRAME_ROUTES = ["markup", "create-srcdoc", "innerhtml-srcdoc", "javascript-src"]


@pytest.mark.parametrize("route", CHILD_FRAME_ROUTES)
@pytest.mark.timeout(180)
def test_space_frame_refuses_child_frames(route: str, page: Page, spaces_server: str) -> None:
    """A child frame the space creates never runs its script."""
    space_id = _make_space(spaces_server, f"child frame {route}", _route_page(route))
    _open(page, spaces_server, space_id)
    poll_until(lambda: "ready" in _frame_text(page), timeout_s=60.0)
    time.sleep(_SETTLE_S)

    assert _NESTED_MARKER not in _frame_text(page)


@pytest.mark.timeout(180)
def test_space_frame_has_no_peer_connection(page: Page, spaces_server: str) -> None:
    """The space's own script has no peer connection constructor."""
    script = "log('peer connection: ' + typeof RTCPeerConnection);"
    space_id = _make_space(spaces_server, "no peer connection", _space_page(script))
    _open(page, spaces_server, space_id)
    poll_until(lambda: "peer connection:" in _frame_text(page), timeout_s=60.0)

    assert "peer connection: undefined" in _frame_text(page)


@pytest.mark.timeout(180)
def test_space_frame_still_runs_its_own_script(page: Page, spaces_server: str) -> None:
    """Refusing child frames leaves ordinary markup, DOM writes and the space's script working."""
    script = (
        "const box = document.createElement('p'); box.id = 'made';"
        "box.innerHTML = '<b>bold</b> text'; document.body.appendChild(box);"
        "document.write('<span id=written>written</span>');"
        "log('ready ' + document.getElementById('made').textContent);"
    )
    space_id = _make_space(spaces_server, "still runs", _space_page(script))
    _open(page, spaces_server, space_id)
    poll_until(lambda: "ready" in _frame_text(page), timeout_s=60.0)
    assert "ready bold text" in _frame_text(page)


NAVIGATION_CASES = {
    "self_href": "setTimeout(() => { location.href = LANDING; }, 300);",
    "meta_refresh": (
        "setTimeout(() => { const meta = document.createElement('meta');"
        " meta.httpEquiv = 'refresh'; meta.content = '0;url=' + LANDING;"
        " document.head.appendChild(meta); }, 300);"
    ),
}


@pytest.mark.parametrize("case", list(NAVIGATION_CASES))
@pytest.mark.timeout(180)
def test_space_frame_navigation_is_blocked(
    case: str, page: Page, spaces_server: str, landing_server: LandingServer
) -> None:
    """A navigation the space starts leaves the frame on its document, and the host stops it."""
    script = f"const LANDING = {json.dumps(landing_server.page_url)}; " + NAVIGATION_CASES[case]
    space_id = _make_space(spaces_server, f"navigation {case}", _space_page(script))
    _open(page, spaces_server, space_id)

    expect(page.get_by_text(_STOPPED_ALERT)).to_be_visible(timeout=20_000)
    expect(page.locator("iframe[sandbox]")).to_have_count(0)
    time.sleep(_SETTLE_S)
    assert landing_server.requested_paths() == []
