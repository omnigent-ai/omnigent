"""Project cursors preserve configs across real HTTP and database boundaries."""

from pathlib import Path

import httpx

from tests._helpers.live_server import isolated_local_server


def test_project_pagination_preserves_configs(tmp_path: Path) -> None:
    with (
        isolated_local_server(tmp_path / "server") as base_url,
        httpx.Client(base_url=base_url, trust_env=False, timeout=30) as client,
    ):
        projects = []
        for index in range(3):
            response = client.post("/v1/projects", json={"name": f"Project {index}"})
            response.raise_for_status()
            projects.append(response.json())
        projects.sort(key=lambda project: (project["created_at"], project["id"]))
        cursor = projects[0]["id"]
        config = {"notes": "cursor settings " * 3000}
        response = client.patch(f"/v1/projects/{cursor}", json={"config": config})
        response.raise_for_status()

        first = client.get("/v1/projects", params={"limit": 1})
        first.raise_for_status()
        assert [project["id"] for project in first.json()["data"]] == [cursor]
        assert first.json()["data"][0]["config"] == config
        assert first.json()["has_more"] is True

        for index, project in enumerate(projects):
            response = client.get("/v1/projects", params={"limit": 1, "after": project["id"]})
            response.raise_for_status()
            page = response.json()
            expected = projects[index + 1 : index + 2]
            assert [row["id"] for row in page["data"]] == [row["id"] for row in expected]
            assert page["has_more"] is (index == 0)
            if expected:
                assert page["first_id"] == page["last_id"] == expected[0]["id"]
                assert page["data"][0]["config"] == expected[0]["config"]
            else:
                assert page["first_id"] is None and page["last_id"] is None
