# Guards: two compactions in one session store two boundaries across a wiped bridge folder.
"""Fresh bridge folder: the second compaction must not reuse the first boundary's id.

The bridge's compaction sequence restarts at 1 in a new folder, so a boundary
keyed by that sequence alone would collide with the stored first boundary and
the events route would keep the old row. The test drives the real transcript
completion path, the real events route and store, and a new bridge folder per
compaction.
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx

from omnigent.harnesses.claude_native import forwarder as claude_forwarder
from omnigent.harnesses.claude_native.bridge import ClaudeTranscriptItem
from tests.server.helpers import create_test_agent


def _summary_item(source_id: str, text: str) -> ClaudeTranscriptItem:
    """Build the transcript ``isCompactSummary`` record for one compaction."""
    return ClaudeTranscriptItem(
        source_id=source_id,
        item_type="message",
        data={"role": "user", "content": [{"type": "input_text", "text": text}]},
        response_id=f"resp_{source_id}",
        is_compact_summary=True,
    )


async def test_second_compaction_in_a_fresh_bridge_folder_stores_its_own_boundary(
    client: httpx.AsyncClient, app, tmp_path: Path
) -> None:
    """Both boundaries are stored; the second is not dropped as a duplicate."""
    agent = await create_test_agent(client, name="fresh-bridge-compaction")
    created = await client.post("/v1/sessions", json={"agent_id": agent["id"]})
    assert created.status_code == 201, created.text
    session_id = created.json()["id"]

    native = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
    summaries = ["first compaction summary", "second compaction summary"]
    for index, text in enumerate(summaries, start=1):
        # Each compaction gets a new bridge folder, as on a new host or after a wipe.
        bridge = tmp_path / f"bridge-{index}"
        bridge.mkdir()
        (bridge / "state.json").write_text(json.dumps({"claude_session_id": "claude-session-1"}))
        await claude_forwarder._note_precompact(
            bridge, claude_session_id="claude-session-1", transcript_path=None
        )
        # No transcript exists here, so use the snapshot fallback as after
        # exhausted local snapshot reads. A fresh bridge's first boundary is seq 1.
        snapshot_tracker = claude_forwarder._PostRetryTracker()
        for _ in range(claude_forwarder._COMPACTION_SNAPSHOT_MAX_FAILURES):
            snapshot_tracker.record_snapshot_failure(
                "compaction-snapshot:1",
                max_attempts=claude_forwarder._COMPACTION_SNAPSHOT_MAX_FAILURES,
            )
        handled = await claude_forwarder._handle_compact_summary_item(
            native,
            session_id=session_id,
            bridge_dir=bridge,
            item=_summary_item(f"summary-{index}:0:compact_summary", text),
            retry_tracker=claude_forwarder._PostRetryTracker(),
            compaction_retry_tracker=snapshot_tracker,
        )
        assert handled is True

    await native.aclose()
    items = (await client.get(f"/v1/sessions/{session_id}/items")).json()["data"]
    boundaries = [item for item in items if item.get("type") == "compaction"]
    stored = [
        summary for summary in summaries if any(summary in json.dumps(b) for b in boundaries)
    ]
    assert stored == summaries
    assert len(boundaries) == 2
