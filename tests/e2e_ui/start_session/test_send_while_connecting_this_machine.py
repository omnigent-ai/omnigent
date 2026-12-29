"""E2E: a prompt sent while "This Mac" is still connecting must not start elsewhere.

In the desktop shell, picking this machine's offline host row in the landing
composer's host menu starts the host through the desktop bridge. Until that
connect finishes, the previously selected host (here an online remote host)
stays selected underneath. Pressing Enter during the connect must not create
the session on that remote host: Send waits until this machine is connected
and selected, and the session is then created on it.

The desktop bridge is injected (as in
``sessions/test_reconnect_local_host_from_app.py``) so the test controls when
the connect finishes. ``/v1/hosts`` and ``/v1/agents`` are stubbed because the
e2e harness's tunneled runner registers no host (see ``test_start_session.py``);
the create ``POST /v1/sessions`` is captured, since the host it names is what
is under test, and answered with a real seeded session id.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from urllib.parse import urlparse

import pytest
from playwright.sync_api import Page, Route, expect

_THIS_MACHINE_HOST_ID = "host_this_machine"
_REMOTE_HOST_ID = "host_remote_box"
_PROMPT = "e2e prompt sent while this machine connects 51c7"
# Bare create endpoint, not ``/v1/sessions/{id}/...``.
_SESSIONS_RE = re.compile(r"/v1/sessions(\?.*)?$")

# Boots the SPA as the macOS desktop shell. This machine has the CLI installed
# and a known host id; controlHost() stays pending until the test finishes it,
# like a slow "This Mac" connect.
_DESKTOP_BRIDGE_INIT_SCRIPT = f"""
Object.defineProperty(navigator, "platform", {{ value: "MacIntel" }});
Object.defineProperty(navigator, "userAgent", {{ value: "Mozilla/5.0 (Macintosh)" }});
window.__controlHostCalls = [];
window.__hostStatusListeners = [];
window.omnigentDesktop = {{
  kind: "electron",
  setBadgeCount: function () {{}},
  notify: function () {{ return Promise.resolve(false); }},
  onNotificationActivated: function () {{ return function () {{}}; }},
  getServerPicker: function () {{ return Promise.resolve(null); }},
  switchServer: function () {{ return Promise.resolve(); }},
  openServerSetup: function () {{}},
  getHostIdentity: function () {{
    return Promise.resolve({{ cliInstalled: true, hostId: {_THIS_MACHINE_HOST_ID!r} }});
  }},
  onHostStatusChanged: function (callback) {{
    window.__hostStatusListeners.push(callback);
    return () => {{
      window.__hostStatusListeners = window.__hostStatusListeners.filter(cb => cb !== callback);
    }};
  }},
  controlHost: function (action) {{
    window.__controlHostCalls.push(action);
    return new Promise(resolve => {{
      window.__finishConnect = result => {{
        resolve(result);
        window.__hostStatusListeners.forEach(callback => callback());
      }};
    }});
  }},
  getDesktopFeatures: function () {{ return Promise.resolve(null); }},
}};
"""


def _fulfill_json(route: Route, body: object) -> None:
    route.fulfill(status=200, content_type="application/json", body=json.dumps(body))


@pytest.fixture(autouse=True)
def _drop_routes(page: Page) -> Iterator[None]:
    """Drop route handlers before the page closes so in-flight polls don't raise."""
    yield
    if not page.is_closed():
        page.unroute_all(behavior="ignoreErrors")


def test_send_while_this_machine_connects_does_not_start_on_another_host(
    page: Page,
    seeded_session: tuple[str, str],
) -> None:
    """Enter during the connect creates nothing; after it, the session runs on this machine."""
    base_url, session_id = seeded_session
    this_machine_online = {"value": False}
    created_bodies: list[dict] = []

    def handle_hosts(route: Route) -> None:
        if route.request.method != "GET" or urlparse(route.request.url).path != "/v1/hosts":
            route.continue_()
            return
        _fulfill_json(
            route,
            {
                "hosts": [
                    {
                        "host_id": _REMOTE_HOST_ID,
                        "name": "remote-box",
                        "owner": "e2e",
                        "status": "online",
                    },
                    {
                        "host_id": _THIS_MACHINE_HOST_ID,
                        "name": "e2e-mac",
                        "owner": "e2e",
                        "status": "online" if this_machine_online["value"] else "offline",
                    },
                ]
            },
        )

    def handle_agents(route: Route) -> None:
        _fulfill_json(
            route,
            {
                "data": [
                    {
                        "id": "ag_e2e",
                        "name": "hello_world",
                        "display_name": "Hello World",
                        "description": None,
                        "harness": None,
                    }
                ]
            },
        )

    def handle_sessions(route: Route) -> None:
        if route.request.method == "POST":
            created_bodies.append(route.request.post_data_json)
            _fulfill_json(route, {"id": session_id})
        else:
            route.continue_()

    page.add_init_script(_DESKTOP_BRIDGE_INIT_SCRIPT)
    page.route(re.compile(r"/v1/hosts(\?|$)"), handle_hosts)
    for host_id in (_REMOTE_HOST_ID, _THIS_MACHINE_HOST_ID):
        page.route(
            f"**/v1/hosts/{host_id}/harnesses/*/model-options",
            lambda route: route.fulfill(json={"models": []}),
        )
        page.route(
            f"**/v1/hosts/{host_id}/worktrees?*",
            lambda route: route.fulfill(json={"data": []}),
        )
    page.route("**/v1/agents", handle_agents)
    page.route(_SESSIONS_RE, handle_sessions)
    # No turn runs: the first prompt's delivery isn't under test.
    page.route(
        f"**/v1/sessions/{session_id}/events",
        lambda route: _fulfill_json(route, {"queued": True, "item_id": "ci_e2e"}),
    )

    page.goto(f"{base_url}/c/{session_id}")
    # Recents seed after boot so each host's working-directory chip auto-fills.
    page.evaluate(
        """hosts => localStorage.setItem(
            "omnigent:recent-workspaces",
            JSON.stringify(Object.fromEntries(hosts.map(id => [id, ["/tmp"]]))),
        )""",
        [_REMOTE_HOST_ID, _THIS_MACHINE_HOST_ID],
    )
    page.get_by_test_id("new-chat-button").click()

    host_chip = page.get_by_test_id("new-chat-landing-host-chip")
    expect(host_chip).to_have_attribute(
        "aria-label", re.compile(r"remote-box, Online"), timeout=15_000
    )

    # Pick this machine's offline row: the desktop bridge starts connecting it.
    host_chip.click()
    page.get_by_test_id("new-chat-landing-run-on-this-machine").click()
    page.wait_for_function("() => window.__controlHostCalls.length === 1")

    prompt_input = page.get_by_test_id("new-chat-landing-input")
    prompt_input.fill(_PROMPT)
    prompt_input.press("Enter")
    # Give a wrongly allowed create time to reach the server before asserting none did.
    page.wait_for_timeout(1_500)
    assert created_bodies == [], (
        f"session created while this machine was connecting: {created_bodies}"
    )
    expect(page.get_by_test_id("new-chat-landing-submit-error-tooltip")).to_contain_text(
        "Connecting"
    )

    this_machine_online["value"] = True
    page.evaluate("window.__finishConnect({ ok: true })")
    expect(host_chip).to_have_attribute(
        "aria-label", re.compile(r"This Mac.*, Online"), timeout=10_000
    )

    with page.expect_request(
        lambda request: request.method == "POST" and _SESSIONS_RE.search(request.url) is not None,
        timeout=15_000,
    ) as create_request:
        prompt_input.press("Enter")
    assert create_request.value.post_data_json["host_id"] == _THIS_MACHINE_HOST_ID
