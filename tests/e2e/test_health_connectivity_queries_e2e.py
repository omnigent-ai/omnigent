"""The runner-health poll reads connectivity and marker presence in one statement."""

from __future__ import annotations

import json
from pathlib import Path

import httpx

from omnigent.session_import.models import IMPORT_SOURCE_LABEL_KEY
from omnigent.stores.conversation_store import FORK_SOURCE_LABEL_KEY
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from tests._helpers.live_server import isolated_local_server
from tests._helpers.otlp import OtlpTraceCollector


def test_health_batches_connectivity_without_reading_label_values(tmp_path: Path) -> None:
    root = tmp_path / "server"
    with (
        OtlpTraceCollector() as collector,
        isolated_local_server(root, env=collector.exporter_env()) as base_url,
        httpx.Client(base_url=base_url, trust_env=False, timeout=30) as client,
    ):
        store = SqlAlchemyConversationStore(f"sqlite:///{root / 'chat.db'}")
        markers = [
            {},
            {FORK_SOURCE_LABEL_KEY: ""},
            {IMPORT_SOURCE_LABEL_KEY: ""},
            {FORK_SOURCE_LABEL_KEY: "source", IMPORT_SOURCE_LABEL_KEY: "codex"},
        ]
        sessions = [
            store.create_conversation(labels=markers[index % len(markers)]) for index in range(40)
        ]
        expected = {
            session.id: {
                "runner_online": index % len(markers) == 0,
                "host_online": None,
                "host_version": None,
            }
            for index, session in enumerate(sessions)
        }
        missing_id = "0" * 32
        expected[missing_id] = {
            "runner_online": True,
            "host_online": None,
            "host_version": None,
        }
        requested_ids = [*expected, sessions[0].id]
        response, spans = collector.traced_request(
            client,
            "GET",
            "/health",
            params={"session_id": sessions[1].id, "session_ids": ",".join(requested_ids)},
            route_span="GET /health",
        )
        assert response.status_code == 200, response.text
        assert response.json() == {
            "status": "ok",
            "session": {"id": sessions[1].id, **expected[sessions[1].id]},
            "sessions": expected,
        }

        store.delete_label(sessions[1].id, FORK_SOURCE_LABEL_KEY)
        store.set_labels(sessions[0].id, {IMPORT_SOURCE_LABEL_KEY: ""})
        changed = client.get(
            "/health", params={"session_ids": f"{sessions[0].id},{sessions[1].id}"}
        )
        assert changed.status_code == 200, changed.text
        assert changed.json()["sessions"] == {
            sessions[0].id: {**expected[sessions[0].id], "runner_online": False},
            sessions[1].id: {**expected[sessions[1].id], "runner_online": True},
        }
        bare = client.get("/health")
        assert bare.status_code == 200, bare.text
        assert bare.json() == {"status": "ok"}

    statements = [
        statement
        for span in spans
        if "FROM omnigent_conversation_metadata"
        in (statement := span["attributes"].get("db.statement", ""))
        or "FROM conversation_labels" in statement
    ]
    print(json.dumps({"sessions": len(sessions), "connectivity_reads": statements}))
    assert len(statements) == 1, statements
    assert "omnigent_conversation_metadata.runner_last_seen" in statements[0], statements
    assert "conversation_labels.value" not in statements[0], statements
