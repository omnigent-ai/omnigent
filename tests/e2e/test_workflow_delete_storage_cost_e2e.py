"""Workflow storage costs through a real server process."""

from __future__ import annotations

from pathlib import Path

import httpx

from omnigent.stores.conversation_store import CREATED_BY_SESSION_LABEL_KEY
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.session_journal_store import SessionJournalStore
from tests._helpers.live_server import isolated_local_server
from tests._helpers.otlp import OtlpTraceCollector


def test_workflow_run_descendants_batch_their_first_plan_reads(tmp_path: Path) -> None:
    with (
        OtlpTraceCollector() as collector,
        isolated_local_server(tmp_path / "server", env=collector.exporter_env()) as base_url,
        httpx.Client(base_url=base_url, trust_env=False, timeout=30) as client,
    ):
        steps = [{"id": "build", "name": "Build"}]
        created = client.post(
            "/v1/workflows",
            json={"name": "batch-first-plans", "description": "Build a change.", "steps": steps},
        )
        assert created.status_code == 200, created.text
        workflow = created.json()
        db_uri = f"sqlite:///{tmp_path / 'server' / 'chat.db'}"
        conversations = SqlAlchemyConversationStore(db_uri)
        journal = SessionJournalStore(db_uri)
        root = conversations.create_conversation(title="Build coordinator")
        plan = {"name": workflow["name"], "steps": steps}
        root_plan = journal.append(
            root.id, "plan", plan, idempotency_key="root", workflow_id=workflow["id"]
        ).entry
        expected: set[str] = set()
        for index in range(12):
            child = conversations.create_conversation(
                title=f"Build {index}", labels={CREATED_BY_SESSION_LABEL_KEY: root.id}
            )
            conversations.add_new_sibling(root.id, child.id, user_id=None)
            if index == 0:
                journal.append(child.id, "plan", plan, idempotency_key="unsaved")
            if index == 1:
                journal.append(child.id, "note", {"body": "Not planned"}, idempotency_key="note")
                continue
            journal.append(
                child.id, "plan", plan, idempotency_key="saved", workflow_id=workflow["id"]
            )
            if index != 0:
                expected.add(child.id)

        response, spans = collector.traced_request(
            client,
            "GET",
            f"/v1/workflows/{workflow['id']}/runs",
            params={"session_id": root.id},
            route_span="GET /v1/workflows/{workflow_id}/runs",
        )
        assert response.status_code == 200, response.text
        (run,) = response.json()["data"]
        assert run["id"] == root_plan.id
        assert run["descendant_run_count"] == len(expected)
        assert {descendant["session_id"] for descendant in run["descendant_runs"]} == expected
        assert all(
            descendant["workflow_id"] == workflow["id"] for descendant in run["descendant_runs"]
        )
        assert run["descendant_runs_cursor"] is None

    statements = [span["attributes"].get("db.statement", "") for span in spans]
    first_plan_reads = [
        statement
        for statement in statements
        if "FROM session_journal_entries" in statement
        and "ORDER BY session_journal_entries.position" in statement
        and "session_journal_entries.position DESC" not in statement
        and "session_journal_entries.position >" not in statement
    ]
    assert len(first_plan_reads) == 1, first_plan_reads
    # One batch each for the listed run, its family and the page of descendant runs.
    conversation_reads = [
        statement
        for statement in statements
        if "FROM conversations" in statement and "conversations.id IN (" in statement
    ]
    assert len(conversation_reads) == 3, conversation_reads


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
