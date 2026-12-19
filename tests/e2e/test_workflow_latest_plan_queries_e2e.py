"""Workflow run pages retain replans without one latest-plan query per run."""

from __future__ import annotations

from pathlib import Path

import httpx

from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from tests._helpers.live_server import isolated_local_server
from tests._helpers.native_session import create_native_session
from tests._helpers.otlp import OtlpTraceCollector


def test_workflow_run_pages_batch_latest_plans_over_http(tmp_path: Path) -> None:
    page_costs: list[tuple[int, int]] = []
    with (
        OtlpTraceCollector() as collector,
        isolated_local_server(
            tmp_path / "server",
            env={
                **collector.exporter_env(),
                "OMNIGENT_FEATURES": "workflows",
                "OMNIGENT_SKIP_WEB_UI": "true",
            },
        ) as base_url,
        httpx.Client(base_url=base_url, trust_env=False, timeout=60) as client,
    ):
        saved = client.post(
            "/v1/workflows",
            json={
                "name": "Release",
                "description": "Build and verify.",
                "steps": [{"id": "build", "name": "Build"}],
            },
        )
        assert saved.status_code == 200, saved.text
        workflow_id = saved.json()["id"]
        session = create_native_session(client, base_url, harness="claude")
        session_id = session["session_id"]
        journal_url = f"/v1/sessions/{session_id}/journal"
        agent_headers = {ORCHESTRATION_SOURCE_HEADER: session_id}
        expected: dict[str, list[dict[str, str]]] = {}
        for index in range(25):
            first_step = {"id": f"build-{index}", "name": f"Build {index}"}
            started = client.post(
                journal_url,
                headers=agent_headers,
                json={
                    "kind": "plan",
                    "content": {"name": f"Run {index}", "steps": [first_step]},
                    "workflow_id": workflow_id,
                    "idempotency_key": f"start:{index}",
                },
            )
            assert started.status_code == 200, started.text
            steps = [first_step, {"id": f"verify-{index}", "name": f"Verify {index}"}]
            replanned = client.post(
                journal_url,
                headers=agent_headers,
                json={
                    "kind": "plan",
                    "content": {"name": f"Replanned {index}", "steps": steps},
                    "start_run": False,
                    "idempotency_key": f"replan:{index}",
                },
            )
            assert replanned.status_code == 200, replanned.text
            expected[started.json()["id"]] = steps

        newest_first = list(reversed(expected))
        cursor = None
        for offset, page_size in ((0, 20), (20, 5)):
            response, spans = collector.traced_request(
                client,
                "GET",
                f"/v1/workflows/{workflow_id}/runs",
                params={"before": cursor} if cursor else {},
                route_span="GET /v1/workflows/{workflow_id}/runs",
            )
            assert response.status_code == 200, response.text
            page = response.json()
            assert [run["id"] for run in page["data"]] == newest_first[offset : offset + page_size]
            for run in page["data"]:
                assert run["session_id"] == session_id
                assert [
                    {"id": step["id"], "name": step["name"]} for step in run["steps"]
                ] == expected[run["id"]]
                assert run["progress"]["total"] == 2
            cursor = page["next_cursor"]
            assert bool(cursor) == (offset == 0)
            statements = [
                span["attributes"].get("db.statement", span["attributes"].get("db.query.text", ""))
                for span in spans
            ]
            latest_reads = [
                sql for sql in statements if "min(session_journal_entries.position)" in sql
            ]
            page_costs.append((page_size, len(latest_reads)))
            print(
                f"workflow_run_page runs={page_size} latest_plan_selects={len(latest_reads)} "
                f"total_selects={sum(sql.startswith('SELECT') for sql in statements)}"
            )
    assert page_costs == [(20, 1), (5, 1)], page_costs
