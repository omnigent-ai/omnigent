"""Late native child discovery recovers completion through a narrow stored-item read."""

from pathlib import Path

import httpx

from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN
from tests._helpers.live_server import isolated_local_server
from tests._helpers.native_session import create_native_session
from tests._helpers.otlp import OtlpTraceCollector


def test_late_child_completion_uses_one_narrow_item_read(tmp_path: Path) -> None:
    with (
        OtlpTraceCollector() as collector,
        isolated_local_server(
            tmp_path / "server",
            env={**collector.exporter_env(), "OMNIGENT_SKIP_WEB_UI": "true"},
        ) as base_url,
        httpx.Client(
            base_url=base_url,
            trust_env=False,
            timeout=60,
            headers={"Origin": OMNIGENT_INTERNAL_WS_ORIGIN},
        ) as client,
    ):
        parent = create_native_session(client, base_url, harness="claude")
        parent_id = parent["session_id"]
        events_url = f"/v1/sessions/{parent_id}/events"
        completed = client.post(
            events_url,
            json={
                "type": "external_conversation_item",
                "data": {
                    "source_id": "early-completion",
                    "response_id": "parent-turn",
                    "item_type": "message",
                    "item_data": {
                        "role": "user",
                        "is_meta": True,
                        "content": [
                            {
                                "type": "input_text",
                                "text": (
                                    "<task-notification><task-id>early-child</task-id>"
                                    "<status>completed</status></task-notification>"
                                ),
                            }
                        ],
                    },
                },
            },
        )
        assert completed.status_code == 202, completed.text
        discovery = {
            "type": "external_subagent_start",
            "data": {
                "subagent_id": "early-child",
                "agent_type": "Explore",
                "description": "Inspect stored completion",
            },
        }
        first, spans = collector.traced_request(
            client,
            "POST",
            events_url,
            route_span="POST /v1/sessions/{session_id}/events",
            json=discovery,
        )
        assert first.status_code == 202, first.text
        retry = client.post(events_url, json=discovery)
        assert retry.status_code == 202, retry.text
        assert retry.json()["child_session_id"] == first.json()["child_session_id"]

        history = client.get(f"/v1/sessions/{parent_id}/items", params={"type": "resource_event"})
        assert history.status_code == 200, history.text
        activity = [
            item
            for item in history.json()["data"]
            if item["event_type"] in {"session.subagent.delegated", "session.subagent.returned"}
        ]
        assert [item["event_type"] for item in activity] == [
            "session.subagent.delegated",
            "session.subagent.returned",
        ]
        assert all(item["resource_id"] == first.json()["child_session_id"] for item in activity)
        assert activity[-1]["resource"] == {
            "title": "Inspect stored completion",
            "status": "completed",
        }
        reads = [
            span["attributes"]["db.statement"]
            for span in spans
            if "conversation_items.id = " in span["attributes"].get("db.statement", "")
        ]
        assert len(reads) == 1, reads
        projection = reads[0].partition("FROM")[0]
        assert "conversation_items.data" in projection
        assert "search_text" not in projection
