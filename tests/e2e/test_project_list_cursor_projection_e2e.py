"""Project paging through a real server keeps cursor reads free of config payloads."""

from __future__ import annotations

import uuid
from pathlib import Path

import httpx

from tests._helpers.live_server import isolated_local_server
from tests._helpers.otlp import OtlpTraceCollector


def test_project_pages_only_select_configs_for_the_page(tmp_path: Path) -> None:
    owner = {"X-Forwarded-Email": "owner@example.test"}
    other = {"X-Forwarded-Email": "other@example.test"}
    with (
        OtlpTraceCollector() as collector,
        isolated_local_server(
            tmp_path / "server",
            env={**collector.exporter_env(), "OMNIGENT_LOCAL_SINGLE_USER": "0"},
        ) as base_url,
        httpx.Client(base_url=base_url, trust_env=False, timeout=60, headers=owner) as client,
    ):
        projects = []
        for index in range(4):
            created = client.post(
                "/v1/projects",
                json={"name": f"Project {index}", "config": {"payload": str(index) * 32768}},
            )
            assert created.status_code == 200, created.text
            projects.append(created.json())
        projects.sort(key=lambda project: (project["created_at"], project["id"]))
        foreign = client.post("/v1/projects", json={"name": "Other owner"}, headers=other)
        assert foreign.status_code == 200, foreign.text

        reads: list[list[str]] = []
        after = None
        for expected in (projects[:2], projects[2:], []):
            params = {"limit": "2"}
            if after is not None:
                params["after"] = after
            response, spans = collector.traced_request(
                client, "GET", "/v1/projects", route_span="GET /v1/projects", params=params
            )
            assert response.status_code == 200, response.text
            page = response.json()
            assert page["data"] == expected
            assert page["has_more"] == (expected == projects[:2])
            assert page["first_id"] == (expected[0]["id"] if expected else None)
            assert page["last_id"] == (expected[-1]["id"] if expected else None)
            if expected:
                after = page["last_id"]
            reads.append(
                [
                    span["attributes"]["db.statement"]
                    for span in spans
                    if "FROM projects" in span["attributes"].get("db.statement", "")
                ]
            )

        for cursor in (foreign.json()["id"], uuid.uuid4().hex):
            refused = client.get("/v1/projects", params={"limit": 2, "after": cursor})
            assert refused.status_code == 400, refused.text
        unchanged = client.get(f"/v1/projects/{projects[0]['id']}")
        assert unchanged.status_code == 200, unchanged.text
        assert unchanged.json() == projects[0]

    select_counts = [len(statements) for statements in reads]
    config_select_counts = [
        sum("projects.config" in statement for statement in statements) for statements in reads
    ]
    print(
        f"PROJECT_CURSOR_E2E project_selects={select_counts} "
        f"config_project_selects={config_select_counts}"
    )
    assert select_counts == [1, 2, 2]
    assert config_select_counts == [1, 1, 1]
