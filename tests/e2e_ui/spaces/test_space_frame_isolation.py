"""E2E: a space frame refuses nested browsing contexts and stops when it leaves its page.

The frame runs the space's script in a sandbox. Its nested browsing contexts and its own
navigation are the two places a frame can reach outside its policy, so the frame refuses to
create the first and the host stops the frame when it starts the second. These tests run the
real server and the built space frame, against loopback probe servers with synthetic data.
"""

from __future__ import annotations

import contextlib
import html as html_lib
import json
import socket
import struct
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
_SETTLE_S = 5.0
_STUN_COOKIE = 0x2112A442


@dataclass
class RequestRecorder:
    """Loopback HTTP server that records the paths requested from it."""

    base: str
    paths: list[str] = field(default_factory=list)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def requested(self, prefix: str) -> list[str]:
        with self.lock:
            return [path for path in self.paths if path.startswith(prefix)]


@pytest.fixture(scope="module")
def request_recorder() -> Iterator[RequestRecorder]:
    holder: dict[str, RequestRecorder] = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            with holder["recorder"].lock:
                holder["recorder"].paths.append(self.path)
            self.send_response(204)
            self.end_headers()

        def log_message(self, *args) -> None:  # quiet
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    holder["recorder"] = RequestRecorder(base=f"http://127.0.0.1:{server.server_address[1]}")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield holder["recorder"]
    finally:
        server.shutdown()
        server.server_close()


def _stun_attrs(data: bytes) -> dict[int, bytes]:
    out: dict[int, bytes] = {}
    i = 20
    while i + 4 <= len(data):
        atype, alen = struct.unpack("!HH", data[i : i + 4])
        out[atype] = data[i + 4 : i + 4 + alen]
        i += 4 + alen + ((4 - alen % 4) % 4)
    return out


def _stun_msg(mtype: int, txid: bytes, attrs: list[tuple[int, bytes]]) -> bytes:
    body = b""
    for atype, value in attrs:
        pad = (4 - len(value) % 4) % 4
        body += struct.pack("!HH", atype, len(value)) + value + b"\x00" * pad
    return struct.pack("!HHI", mtype, len(body), _STUN_COOKIE) + txid + body


@pytest.fixture(scope="module")
def stun_server() -> Iterator[dict]:
    """Loopback STUN responder that records the username each client request carries."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("127.0.0.1", 0))
    sock.settimeout(0.5)
    seen: dict = {"port": sock.getsockname()[1], "usernames": []}
    stop = threading.Event()

    def loop() -> None:
        while not stop.is_set():
            try:
                data, addr = sock.recvfrom(4096)
            except TimeoutError:
                continue
            except OSError:
                return
            if len(data) < 20:
                continue
            mtype = struct.unpack("!H", data[:2])[0]
            txid = data[8:20]
            username = _stun_attrs(data).get(0x0006)
            if username is not None:
                seen["usernames"].append(username.decode("utf-8", "replace"))
            if mtype == 0x0001:  # Binding Request
                resp = _stun_msg(0x0101, txid, [(0x0020, b"\x00\x01\x00\x00\x00\x00\x00\x00")])
            elif mtype == 0x0003 and username is None:  # Allocate: ask for long-term credentials
                resp = _stun_msg(
                    0x0113,
                    txid,
                    [
                        (0x0009, b"\x00\x00\x04\x01Unauthorized"),
                        (0x0014, b"omnigent"),
                        (0x0015, b"nonce0123456789ab"),
                    ],
                )
            else:
                continue
            with contextlib.suppress(OSError):
                sock.sendto(resp, addr)

    thread = threading.Thread(target=loop, daemon=True)
    thread.start()
    yield seen
    stop.set()
    thread.join(timeout=2)
    sock.close()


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


def _nested_probe(probe_token: str, ice_port: int) -> str:
    """Script for a nested frame: it creates a peer connection and reports to its parent."""
    ice_url = f"turn:127.0.0.1:{ice_port}?transport=udp"
    return (
        "(async () => {"
        "const pc = new RTCPeerConnection({iceServers: [{urls: "
        f"'{ice_url}', username: '{probe_token}', credential: 'x'"
        "}]});"
        "pc.createDataChannel('x');"
        "await pc.setLocalDescription(await pc.createOffer());"
        "parent.postMessage({child: 'peer connection gathering'}, '*');"
        "})().catch(e => parent.postMessage({child: 'error ' + e.name}, '*'));"
    )


def _space_page(script: str, extra_body: str = "") -> str:
    """A space page with a ``#log`` element, a relay for nested-frame reports, and its script."""
    return (
        "<!doctype html><html><head><meta charset=utf-8></head><body>"
        "<pre id=log></pre>"
        "<script>"
        "const log = (m) => { document.getElementById('log').textContent += m + '\\n'; };"
        "window.addEventListener('message', (ev) => {"
        " if (ev.data && ev.data.child) log('child: ' + ev.data.child); });"
        "</script>"
        f"{extra_body}"
        f"<script>{script}</script>"
        "</body></html>"
    )


def _route_page(route: str, probe_token: str, ice_port: int) -> str:
    nested_script = _nested_probe(probe_token, ice_port)
    nested_srcdoc = f"<script>{nested_script}</script>"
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
            f" frame.src = {_js_string('javascript:' + nested_script)};"
            "document.body.appendChild(frame); }"
            " catch (error) { log('refused: ' + error.message); }"
            "log('ready');"
        )
    else:  # pragma: no cover - NESTED_ROUTES guards this
        raise AssertionError(route)
    return _space_page(script)


NESTED_ROUTES = ["markup", "create-srcdoc", "innerhtml-srcdoc", "javascript-src"]


@pytest.mark.parametrize("route", NESTED_ROUTES)
@pytest.mark.timeout(180)
def test_nested_frames_are_refused(
    route: str, page: Page, spaces_server: str, stun_server: dict
) -> None:
    """A nested frame never runs its script, so it creates no peer connection."""
    probe_token = f"probe-{route}"
    page_html = _route_page(route, probe_token, stun_server["port"])
    space_id = _make_space(spaces_server, f"nested {route}", page_html)
    _open(page, spaces_server, space_id)
    poll_until(lambda: "ready" in _frame_text(page), timeout_s=60.0)
    time.sleep(_SETTLE_S)

    assert "child:" not in _frame_text(page)
    assert not [name for name in stun_server["usernames"] if probe_token in name]


@pytest.mark.timeout(180)
def test_space_markup_and_scripts_still_run(page: Page, spaces_server: str) -> None:
    """Refusing frames leaves ordinary markup, DOM writes and the space's own script working."""
    script = (
        "const box = document.createElement('p'); box.id = 'made';"
        "box.innerHTML = '<b>bold</b> text'; document.body.appendChild(box);"
        "document.write('<span id=written>written</span>');"
        "log('ready ' + document.getElementById('made').textContent);"
    )
    space_id = _make_space(spaces_server, "markup still works", _space_page(script))
    _open(page, spaces_server, space_id)
    poll_until(lambda: "ready" in _frame_text(page), timeout_s=60.0)
    assert "ready bold text" in _frame_text(page)


LEAVE_CASES = {
    "self_href": (
        "setTimeout(() => { location.href = ATT + '/probe/self-href?value=SYNTH'; }, 300);",
        "/probe/self-href",
    ),
    "meta_refresh": (
        "setTimeout(() => { const meta = document.createElement('meta');"
        " meta.httpEquiv = 'refresh';"
        " meta.content = '0;url=' + ATT + '/probe/meta?value=SYNTH';"
        " document.head.appendChild(meta); }, 300);",
        "/probe/meta",
    ),
}


@pytest.mark.parametrize("case", list(LEAVE_CASES))
@pytest.mark.timeout(180)
def test_space_frame_leaving_its_page_is_stopped(
    case: str, page: Page, spaces_server: str, request_recorder: RequestRecorder
) -> None:
    """A frame that tries to leave its page is stopped at once, and its request never goes out."""
    script, path = LEAVE_CASES[case]
    space_id = _make_space(
        spaces_server,
        f"leave {case}",
        _space_page(f"const ATT = {json.dumps(request_recorder.base)}; log('ready');" + script),
    )
    _open(page, spaces_server, space_id)
    expect(page.get_by_text(_STOPPED_ALERT)).to_be_visible(timeout=60_000)
    time.sleep(_SETTLE_S)

    assert request_recorder.requested(path) == []
