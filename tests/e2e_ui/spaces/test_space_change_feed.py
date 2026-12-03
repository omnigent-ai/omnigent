"""E2E: a record written through the API reaches an open space without waiting for its timer.

The space's watch asks for a read every 15 s, so without the change feed a new record
shows up only after the timer, and with it the record shows up on the next change check
(about 3 s). The page is a minimal published revision, not a template, so the timer is
the one this test sets. The record is written through the same space RPC the frame uses.

No LLM runs; the server is the one the pending-input E2E uses.
"""

from __future__ import annotations

import time
from collections.abc import Iterator

import httpx
import pytest
from playwright.sync_api import Page, expect

from tests._helpers.compat import compat_server_cwd, server_executable, server_pythonpath
from tests._helpers.live_server import isolated_local_server
from tests.e2e_ui.conftest import _BUILD_OUTPUT, _REPO_ROOT

_UI_MS = 20_000
# The change check runs every 3 s; the budget leaves room for a round trip and rendering.
_CHANGE_BUDGET_S = 5.0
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


@pytest.fixture(scope="module")
def spaces_server(built_spa: None, tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    """A server with ``OMNIGENT_FEATURES=spaces``, as the pending-input E2E runs."""
    with isolated_local_server(
        tmp_path_factory.mktemp("change_feed_server"),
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


@pytest.mark.timeout(300)
def test_a_record_written_through_the_api_reaches_an_open_space_within_seconds(
    page: Page, spaces_server: str
) -> None:
    base = spaces_server
    space_id, revision_id = _publish_notes_space(base)
    page.goto(f"{base}/space/{space_id}")
    frame = page.frame_locator("iframe[sandbox]")
    expect(frame.locator("#status")).to_have_text("Live", timeout=_UI_MS)

    for text in ("first note", "second note"):
        _write_note(base, space_id, revision_id, text)
        started = time.monotonic()
        expect(frame.get_by_text(text, exact=True)).to_be_visible(
            timeout=(_CHANGE_BUDGET_S + 5) * 1000
        )
        elapsed = time.monotonic() - started
        assert elapsed < _CHANGE_BUDGET_S, f"{text!r} took {elapsed:.1f}s to appear"
