"""E2E: an error inside a space frame reaches the server as an enumerated report.

The space's own script throws a TypeError and then makes a network request its policy blocks.
The frame SDK reports each by category and detail, and the host posts them to the space's
frame-errors route. The test watches the page's requests, so it sees the real bodies: only the
enumerated values, with no message, URL or stack.

The space and its script are synthetic. The server runs with the ``spaces`` feature on.
"""

from __future__ import annotations

import json
import time

from playwright.sync_api import Page

from tests.e2e_ui.spaces.test_space_frame_isolation import _make_space, _open, _space_page

_TYPE_ERROR = {"category": "script_error", "detail": "TypeError"}
_BLOCKED_CONNECT = {"category": "policy_blocked", "detail": "connect-src"}


def test_frame_errors_reach_the_server_as_enumerated_reports(
    page: Page, spaces_server: str
) -> None:
    """A script error and a blocked request each produce one report, with nothing else sent."""
    reports: list[dict] = []

    def record(request) -> None:
        if request.method == "POST" and request.url.endswith("/frame-errors"):
            reports.append(json.loads(request.post_data or "{}"))

    page.on("request", record)
    script = (
        "log('starting');"
        "setTimeout(() => { null.secret_field_name; }, 100);"
        "fetch('https://synthetic.invalid/unreachable?token=abc').catch(() => log('blocked'));"
    )
    space_id = _make_space(spaces_server, "reports", _space_page(script))

    _open(page, spaces_server, space_id)
    # Sync Playwright delivers request events only while the test is inside a Playwright call,
    # so the wait pumps the page's event loop rather than sleeping.
    deadline = time.monotonic() + 60.0
    while not (_TYPE_ERROR in reports and _BLOCKED_CONNECT in reports):
        assert time.monotonic() < deadline, f"reports not sent in time: {reports}"
        page.wait_for_timeout(250)

    # Each report is one of the two expected, once each: nothing else left the page.
    assert sorted(reports, key=json.dumps) == sorted(
        [_TYPE_ERROR, _BLOCKED_CONNECT], key=json.dumps
    )
    serialized = json.dumps(reports)
    assert "secret_field_name" not in serialized
    assert "synthetic.invalid" not in serialized
    assert "token=abc" not in serialized
