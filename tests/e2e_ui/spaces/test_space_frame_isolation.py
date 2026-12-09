"""E2E: a space frame stops when it tries to leave its page, and its own script still works.

A space runs its script in a sandboxed frame, which the app embeds through a host document that
carries the frame's navigation policy. These tests run the real server and the built frame. The
landing page is served from loopback, and the marker strings are synthetic.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest
from playwright.sync_api import FrameLocator, Page, expect

from tests._helpers.compat import compat_server_cwd, server_executable, server_pythonpath
from tests._helpers.live_server import isolated_local_server
from tests._helpers.polling import poll_until
from tests.e2e_ui.conftest import _BUILD_OUTPUT, _REPO_ROOT

_STOPPED_ALERT = "This space tried to leave its page, so Omnigent stopped it"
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


def _space_frame(page: Page) -> FrameLocator:
    """The space's own document: the host document's frame holds it."""
    return page.frame_locator("iframe[sandbox]").frame_locator("iframe[sandbox]")


def _frame_text(page: Page) -> str:
    return _space_frame(page).locator("#log").inner_text(timeout=20_000)


def _js_string(value: str) -> str:
    """A JavaScript string literal that is safe inside an HTML script element."""
    return json.dumps(value).replace("</", "<\\/")


def _space_page(script: str) -> str:
    """A space page with a ``#log`` element and its script."""
    return (
        "<!doctype html><html><head><meta charset=utf-8></head><body>"
        "<pre id=log></pre>"
        "<script>const log = (m) => {"
        " document.getElementById('log').textContent += m + '\\n'; };</script>"
        f"<script>{script}</script>"
        "</body></html>"
    )


@pytest.mark.timeout(180)
def test_space_frame_still_runs_its_own_script(page: Page, spaces_server: str) -> None:
    """The space's script runs in the frame, and its window has no peer connection constructor."""
    script = (
        "log('peer connection: ' + typeof RTCPeerConnection);"
        "const box = document.createElement('p'); box.id = 'made';"
        "box.innerHTML = '<b>bold</b> text'; document.body.appendChild(box);"
        "document.write('<span id=written>written</span>');"
        "log('ready ' + document.getElementById('made').textContent);"
    )
    space_id = _make_space(spaces_server, "still runs", _space_page(script))
    _open(page, spaces_server, space_id)
    poll_until(lambda: "ready" in _frame_text(page), timeout_s=60.0)

    text = _frame_text(page)
    assert "ready bold text" in text, "the space's own script or DOM writes did not run"
    assert "peer connection: undefined" in text, "the space's script sees a peer connection"


# Emits a marker right before the attempt, so a test can wait for the attempt itself.
NAVIGATION_CASES = {
    "self_href": (
        "setTimeout(() => { console.log('navigation attempt: ' + leaveNoticeState());"
        " location.href = LANDING; }, 300);"
    ),
    "meta_refresh": (
        "setTimeout(() => { console.log('navigation attempt: ' + leaveNoticeState());"
        " const meta = document.createElement('meta'); meta.httpEquiv = 'refresh';"
        " meta.content = '0;url=' + LANDING; document.head.appendChild(meta); }, 300);"
    ),
}

# Drops the frame's early leave notice, so only the frame policy can stop a navigation.
_SUPPRESS_LEAVE_NOTICE = """
(() => {
  if (window.top === window) return;
  const addEventListener = EventTarget.prototype.addEventListener;
  EventTarget.prototype.addEventListener = function (type, listener, options) {
    if (this === window && type === 'beforeunload') return;
    return addEventListener.call(this, type, listener, options);
  };
  window.__leaveNoticeSuppressed = true;
})();
"""


def _leave_notice_state() -> str:
    """Script helper that reports whether the early leave notice was suppressed in this frame."""
    return "(window.__leaveNoticeSuppressed ? 'leave notice suppressed' : 'leave notice enabled')"


def _attempt_marker(message: str) -> callable:
    return lambda console_message: message in console_message.text


@pytest.mark.parametrize("case", list(NAVIGATION_CASES))
@pytest.mark.timeout(180)
def test_space_frame_navigation_is_blocked(
    case: str, page: Page, spaces_server: str, landing_server: LandingServer
) -> None:
    """A navigation the space starts leaves the frame on its document, and the host stops it."""
    script = (
        f"const LANDING = {_js_string(landing_server.page_url)}; "
        f"const leaveNoticeState = () => {_leave_notice_state()}; " + NAVIGATION_CASES[case]
    )
    space_id = _make_space(spaces_server, f"navigation {case}", _space_page(script))
    with page.expect_console_message(_attempt_marker("navigation attempt"), timeout=60_000):
        _open(page, spaces_server, space_id)

    expect(page.get_by_text(_STOPPED_ALERT)).to_be_visible(timeout=20_000)
    expect(page.locator("iframe[sandbox]")).to_have_count(0)
    time.sleep(_SETTLE_S)
    assert landing_server.requested_paths() == []


@pytest.mark.parametrize("case", list(NAVIGATION_CASES))
@pytest.mark.timeout(180)
def test_space_frame_navigation_is_blocked_by_frame_policy_alone(
    case: str, page: Page, spaces_server: str, landing_server: LandingServer
) -> None:
    """Without the early leave notice, the frame policy alone keeps the navigation from leaving."""
    page.add_init_script(_SUPPRESS_LEAVE_NOTICE)
    script = (
        f"const LANDING = {_js_string(landing_server.page_url)}; "
        f"const leaveNoticeState = () => {_leave_notice_state()}; " + NAVIGATION_CASES[case]
    )
    space_id = _make_space(spaces_server, f"policy alone {case}", _space_page(script))
    with page.expect_console_message(
        _attempt_marker("navigation attempt: leave notice suppressed"), timeout=60_000
    ):
        _open(page, spaces_server, space_id)
    time.sleep(_SETTLE_S)

    assert landing_server.requested_paths() == []


@pytest.mark.parametrize("leave_notice", ["enabled", "suppressed"])
@pytest.mark.timeout(180)
def test_space_frame_reload_stops_the_frame(
    leave_notice: str, page: Page, spaces_server: str
) -> None:
    """A space whose document reloads is stopped by the host, with or without a leave notice."""
    if leave_notice == "suppressed":
        page.add_init_script(_SUPPRESS_LEAVE_NOTICE)
    space_id = _make_space(
        spaces_server,
        f"reload {leave_notice}",
        _space_page(
            "setTimeout(() => { console.log('reload attempt'); location.reload(); }, 300);"
        ),
    )
    with page.expect_console_message(_attempt_marker("reload attempt"), timeout=60_000):
        _open(page, spaces_server, space_id)

    expect(page.get_by_text(_STOPPED_ALERT)).to_be_visible(timeout=20_000)
    expect(page.locator("iframe[sandbox]")).to_have_count(0)
