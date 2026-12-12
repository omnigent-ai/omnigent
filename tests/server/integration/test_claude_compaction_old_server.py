# Guards: a lost boundary response is not resent to a server that ignores source ids.
"""Claude boundary posted to an older server that does not dedupe compactions.

The new forwarder sends a source id, but an older server stores every
compaction it receives. The transport below runs the real events route with the
source id removed, as an older server would see the request, and loses the
first response after the server has committed the boundary.
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx

from omnigent.harnesses.claude_native import forwarder as claude_forwarder
from omnigent.harnesses.claude_native.bridge import ClaudeTranscriptItem
from tests.server.helpers import create_test_agent


class _OldServerCommitThenDrop(httpx.AsyncBaseTransport):
    """Forward compactions to the real app without their source id, dropping the first response.

    The first compaction is committed by the server, and its response is then
    lost, so the caller sees a read timeout after the send.
    """

    def __init__(self, inner: httpx.AsyncBaseTransport) -> None:
        self._inner = inner
        self.drops = 0

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        """Strip the compaction source id, forward, and drop the first response."""
        if request.method != "POST" or not request.url.path.endswith("/events"):
            return await self._inner.handle_async_request(request)
        body = json.loads(request.content)
        if body.get("type") != "compaction":
            return await self._inner.handle_async_request(request)
        body["data"].pop("source_id", None)
        headers = [
            (name, value)
            for name, value in request.headers.items()
            if name.lower() not in ("content-length", "content-type")
        ]
        old_server_request = httpx.Request("POST", request.url, headers=headers, json=body)
        response = await self._inner.handle_async_request(old_server_request)
        await response.aread()
        if self.drops == 0:
            self.drops += 1
            raise httpx.ReadTimeout("response lost after commit", request=request)
        return response


def _summary_item(text: str) -> ClaudeTranscriptItem:
    """Build a transcript ``isCompactSummary`` record."""
    return ClaudeTranscriptItem(
        source_id="summary-old-server:0:compact_summary",
        item_type="message",
        data={"role": "user", "content": [{"type": "input_text", "text": text}]},
        response_id="resp_summary_old_server",
        is_compact_summary=True,
    )


async def test_old_server_lost_response_stores_one_boundary(
    client: httpx.AsyncClient, app, tmp_path: Path
) -> None:
    """A lost boundary response is not resent, so the older server stores it once."""
    agent = await create_test_agent(client, name="claude-old-server")
    created = await client.post("/v1/sessions", json={"agent_id": agent["id"]})
    assert created.status_code == 201, created.text
    session_id = created.json()["id"]

    bridge = tmp_path / "bridge"
    bridge.mkdir()
    (bridge / "state.json").write_text(json.dumps({"claude_session_id": "claude-session-1"}))
    await claude_forwarder._note_precompact(
        bridge, claude_session_id="claude-session-1", transcript_path=None
    )
    # No transcript exists here, so use the snapshot fallback as after exhausted reads.
    snapshot_tracker = claude_forwarder._PostRetryTracker(base_delay_s=0, max_delay_s=0)
    for _ in range(claude_forwarder._COMPACTION_SNAPSHOT_MAX_FAILURES):
        snapshot_tracker.record_snapshot_failure(
            "compaction-snapshot:1",
            max_attempts=claude_forwarder._COMPACTION_SNAPSHOT_MAX_FAILURES,
        )
    transport = _OldServerCommitThenDrop(httpx.ASGITransport(app=app))
    native = httpx.AsyncClient(transport=transport, base_url="http://test")
    marker = "old-server-boundary-marker"
    for _attempt in range(2):
        # The forwarder calls the handler again for the same record; a retry must not repost.
        await claude_forwarder._handle_compact_summary_item(
            native,
            session_id=session_id,
            bridge_dir=bridge,
            item=_summary_item(marker),
            retry_tracker=claude_forwarder._PostRetryTracker(base_delay_s=0, max_delay_s=0),
            compaction_retry_tracker=snapshot_tracker,
        )
    await native.aclose()

    assert transport.drops == 1
    items = (await client.get(f"/v1/sessions/{session_id}/items")).json()["data"]
    boundaries = [item for item in items if item.get("type") == "compaction"]
    assert sum(marker in json.dumps(item) for item in boundaries) == 1
