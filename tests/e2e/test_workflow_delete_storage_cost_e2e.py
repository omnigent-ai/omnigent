"""Workflow deletion preserves ownership and sharing without loading the stored row."""

from __future__ import annotations

from pathlib import Path

import httpx

from tests._helpers.live_server import isolated_local_server
from tests._helpers.otlp import OtlpTraceCollector


def test_workflow_delete_uses_one_keyed_statement_and_removes_sharing(tmp_path: Path) -> None:
    owner = {"X-Forwarded-Email": "owner@example.test"}
    viewer = {"X-Forwarded-Email": "viewer@example.test"}
    with (
        OtlpTraceCollector() as collector,
        isolated_local_server(
            tmp_path / "server",
            env={
                **collector.exporter_env(),
                "OMNIGENT_LOCAL_SINGLE_USER": "0",
                "OMNIGENT_AUTH_HEADER": "X-Forwarded-Email",
                "OMNIGENT_SHARING_MODE": "on",
            },
        ) as base_url,
        httpx.Client(base_url=base_url, headers=owner, trust_env=False, timeout=30) as client,
    ):
        created = client.post(
            "/v1/workflows",
            json={
                "name": "storage-delete",
                "description": "A saved workflow. " * 100,
                "steps": [{"id": "build", "name": "Build"}],
            },
        )
        assert created.status_code == 200, created.text
        workflow = created.json()
        path = f"/v1/workflows/{workflow['id']}"
        granted = client.put(
            path + "/permissions",
            json={"user_id": viewer["X-Forwarded-Email"], "level": 1},
        )
        assert granted.status_code == 200, granted.text
        shared = client.get(path, headers=viewer)
        assert shared.status_code == 200, shared.text
        assert shared.json()["steps"] == workflow["steps"]

        denied = client.delete(path, headers=viewer)
        assert denied.status_code == 404, denied.text
        assert client.get(path).json() == workflow
        deleted, spans = collector.traced_request(
            client, "DELETE", path, route_span="DELETE /v1/workflows/{workflow_id}"
        )
        assert deleted.status_code == 200, deleted.text
        assert deleted.json() == {
            "id": workflow["id"],
            "object": "workflow.deleted",
            "deleted": True,
        }
        assert client.delete(path).status_code == 404
        assert client.get(path).status_code == 404
        assert client.get(path, headers=viewer).status_code == 404
        remaining = client.get("/v1/workflows/shared", headers=viewer)
        assert remaining.status_code == 200, remaining.text
        assert remaining.json()["data"] == []

    statements = [
        statement
        for span in spans
        if "FROM workflows" in (statement := span["attributes"].get("db.statement", ""))
    ]
    assert len(statements) == 1, statements
    assert "DELETE FROM workflows" in statements[0], statements
    assert "workflows.workspace_id" in statements[0], statements
    assert "workflows.user_id" in statements[0], statements
