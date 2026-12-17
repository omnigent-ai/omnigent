"""File pagination reads cursor keys without fetching the cursor's upload metadata."""

from __future__ import annotations

import json
from pathlib import Path

import httpx

from tests._helpers.live_server import isolated_local_server
from tests._helpers.native_session import create_native_session
from tests._helpers.otlp import OtlpTraceCollector


def test_file_list_cursor_projection_preserves_http_pages(tmp_path: Path) -> None:
    with (
        OtlpTraceCollector() as collector,
        isolated_local_server(tmp_path / "server", env=collector.exporter_env()) as base_url,
        httpx.Client(base_url=base_url, trust_env=False, timeout=30) as client,
    ):
        session = create_native_session(client, base_url, harness="codex")
        route = f"/v1/sessions/{session['session_id']}/resources/files"
        uploaded = []
        for i in range(3):
            response = client.post(
                route, files={"file": (f"notes-{i}.txt", f"note {i}".encode(), "text/plain")}
            )
            assert response.status_code == 201, response.text
            uploaded.append(response.json())
        full = client.get(route, params={"order": "asc"})
        assert full.status_code == 200, full.text
        expected = full.json()["data"]
        assert {item["id"] for item in expected} == {item["id"] for item in uploaded}

        first = client.get(route, params={"order": "asc", "limit": 1}).json()
        page, spans = collector.traced_request(
            client,
            "GET",
            route,
            params={"order": "asc", "limit": 1, "after": first["last_id"]},
            route_span="GET /v1/sessions/{session_id}/resources/files",
        )
        assert page.status_code == 200, page.text
        second = page.json()
        last = client.get(
            route, params={"order": "asc", "limit": 1, "after": second["last_id"]}
        ).json()
        previous = client.get(
            route, params={"order": "asc", "limit": 1, "before": second["first_id"]}
        ).json()
        assert first["data"] + second["data"] + last["data"] == expected
        assert previous["data"] == first["data"]
        assert previous["has_more"] is False
        assert [first["has_more"], second["has_more"], last["has_more"]] == [True, True, False]
        for result in (first, second, last):
            assert result["first_id"] == result["last_id"] == result["data"][0]["id"]

    statements = [
        statement
        for span in spans
        if "FROM files" in (statement := span["attributes"].get("db.statement", ""))
    ]
    cursor_reads = [statement for statement in statements if "LIMIT" not in statement]
    print(json.dumps({"file_reads": len(statements), "cursor_reads": cursor_reads}))
    assert len(statements) == 2, statements
    assert len(cursor_reads) == 1, statements
    projection = cursor_reads[0].split("FROM files", 1)[0]
    assert "files.created_at" in projection and "files.id" in projection, projection
    assert "source_metadata" not in projection and "filename" not in projection, projection
