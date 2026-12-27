"""E2E: an API-written record reaches an open space on the idle, then the fast, change cadence."""

from __future__ import annotations

import time

import httpx
import pytest
from playwright.sync_api import Page, expect

_UI_MS = 20_000
# An idle page checks every 30 s, with up to 10% jitter; the budget leaves room for a round trip.
_IDLE_CHANGE_BUDGET_S = 40.0
# After a change the page checks every 3 s, but a watch re-reads at least 5 s after its last
# read started, so a second write lands about 5 s after the first is shown; the budget also
# covers one slow read, and stays under the page's 15 s poll-only interval.
_FAST_CHANGE_BUDGET_S = 12.0
_NOTES_PAGE = """<!doctype html>
<html><body>
<p id="status">Connecting</p>
<ul id="notes"></ul>
<script>
function show(snapshot) {
  var status = snapshot.status === 'live' ? 'Live' : snapshot.status;
  document.getElementById('status').textContent = status;
  var list = document.getElementById('notes');
  list.textContent = '';
  snapshot.items.forEach(function (item) {
    var entry = document.createElement('li');
    entry.textContent = item.value.text;
    list.appendChild(entry);
  });
}
window.omnigent.connect().then(function (client) {
  client.data.collection('notes').watch(show, { intervalMs: 15000 });
}, function (error) {
  document.getElementById('status').textContent = 'error: ' + String(error && error.message);
});
</script>
</body></html>
"""

_NOTES_REVISION = {
    "html": _NOTES_PAGE,
    "sdk_version": 1,
    "capabilities": ["data.read", "data.write"],
    "collections": {
        "notes": {"type": "object", "properties": {"text": {"type": "string"}}},
    },
    "collection_scopes": {},
}


def _publish_notes_space(base: str) -> tuple[str, str]:
    """A space whose page watches ``notes``; returns its ID and published revision ID."""
    space = httpx.post(f"{base}/v1/spaces", json={"name": "Change feed"}, timeout=30.0)
    space.raise_for_status()
    space_id = space.json()["id"]
    revision = httpx.post(
        f"{base}/v1/spaces/{space_id}/revisions", json=_NOTES_REVISION, timeout=60.0
    )
    revision.raise_for_status()
    revision_id = revision.json()["id"]
    published = httpx.post(
        f"{base}/v1/spaces/{space_id}/publish",
        json={"revision_id": revision_id, "if_version": None},
        timeout=60.0,
    )
    published.raise_for_status()
    return space_id, revision_id


def _write_note(base: str, space_id: str, revision_id: str, text: str) -> None:
    operation_id = f"note-{time.time_ns()}"
    resp = httpx.post(
        f"{base}/v1/spaces/{space_id}/rpc",
        json={
            "protocol": 1,
            "request_id": operation_id,
            "revision_id": revision_id,
            "method": "data.v1.create",
            "params": {
                "collection": "notes",
                "value": {"text": text},
                "operation_id": operation_id,
            },
        },
        timeout=10.0,
    )
    assert resp.status_code == 200, resp.text


@pytest.mark.min_server_version("0.25.0")
@pytest.mark.timeout(300)
def test_a_record_written_through_the_api_reaches_an_open_space_within_seconds(
    page: Page, spaces_server: str
) -> None:
    base = spaces_server
    space_id, revision_id = _publish_notes_space(base)
    page.goto(f"{base}/space/{space_id}")
    frame = page.frame_locator("iframe[sandbox]").frame_locator("iframe[sandbox]")
    expect(frame.locator("#status")).to_have_text("Live", timeout=_UI_MS)

    for text, budget_s in (
        ("first note", _IDLE_CHANGE_BUDGET_S),
        ("second note", _FAST_CHANGE_BUDGET_S),
    ):
        _write_note(base, space_id, revision_id, text)
        started = time.monotonic()
        expect(frame.get_by_text(text, exact=True)).to_be_visible(timeout=(budget_s + 5) * 1000)
        elapsed = time.monotonic() - started
        assert elapsed < budget_s, f"{text!r} took {elapsed:.1f}s to appear"
