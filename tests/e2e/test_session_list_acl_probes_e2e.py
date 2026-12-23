"""Exercise session-list visibility and its SQL through a real server process."""

from __future__ import annotations

from pathlib import Path

import httpx

from tests._helpers.live_server import isolated_local_server
from tests._helpers.native_session import create_native_session
from tests._helpers.otlp import OtlpTraceCollector


def test_session_list_reuses_each_viewers_permission_probe(tmp_path: Path) -> None:
    viewer = "viewer@example.test"
    owner_headers = {"X-Forwarded-Email": "owner@example.test"}
    project = "permission-probe"
    with (
        OtlpTraceCollector() as collector,
        isolated_local_server(
            tmp_path / "server",
            env={
                **collector.exporter_env(),
                "OMNIGENT_LOCAL_SINGLE_USER": "0",
                "OMNIGENT_AUTH_HEADER": "X-Forwarded-Email",
                "OMNIGENT_SHARING_MODE": "on",
                "OMNIGENT_DEFAULT_PUBLIC_SESSIONS": "off",
                "OMNIGENT_ACL_RESOLVE_CACHE_TTL_S": "0",
            },
        ) as base_url,
        httpx.Client(
            base_url=base_url,
            headers={"X-Forwarded-Email": viewer},
            trust_env=False,
            timeout=30,
        ) as client,
    ):
        folder = client.post("/v1/projects", json={"name": project}).raise_for_status().json()
        shared_folder = (
            client.post("/v1/projects", json={"name": project}, headers=owner_headers)
            .raise_for_status()
            .json()
        )
        mine = create_native_session(
            client,
            base_url,
            harness="claude",
            metadata={"title": "mine", "project_id": folder["id"]},
        )["session_id"]
        shared = {}
        for title, level in (("read", 1), ("edit", 2), ("manage", 3), ("private", None)):
            session_id = create_native_session(
                client,
                base_url,
                harness="claude",
                metadata={"title": title, "project_id": shared_folder["id"]},
                headers=owner_headers,
            )["session_id"]
            shared[title] = session_id
            if level is not None:
                grant = client.put(
                    f"/v1/sessions/{session_id}/permissions",
                    json={"user_id": viewer, "level": level},
                    headers=owner_headers,
                )
                assert grant.status_code == 200, grant.text

        first, shared_spans = collector.traced_request(
            client,
            "GET",
            "/v1/sessions",
            params={"visibility": "shared", "limit": 2},
            route_span="GET /v1/sessions",
        )
        assert first.status_code == 200, first.text
        page = first.json()
        assert len(page["data"]) == 2
        assert page["has_more"] is True
        second = client.get(
            "/v1/sessions",
            params={"visibility": "shared", "limit": 2, "after": page["last_id"]},
        )
        assert second.status_code == 200, second.text
        assert second.json()["has_more"] is False
        listed = [row["id"] for row in page["data"] + second.json()["data"]]
        expected_shared = {shared["read"], shared["edit"], shared["manage"]}
        assert len(listed) == len(set(listed)) == 3
        assert set(listed) == expected_shared

        owned = client.get("/v1/sessions", params={"visibility": "mine"})
        assert owned.status_code == 200, owned.text
        assert {row["id"] for row in owned.json()["data"]} == {mine}
        all_sessions = client.get("/v1/sessions", params={"visibility": "all"})
        assert all_sessions.status_code == 200, all_sessions.text
        assert {row["id"] for row in all_sessions.json()["data"]} == {mine, *expected_shared}

        filed, owned_spans = collector.traced_request(
            client,
            "GET",
            "/v1/sessions",
            params={"visibility": "all", "project": project},
            route_span="GET /v1/sessions",
        )
        assert filed.status_code == 200, filed.text
        assert [row["id"] for row in filed.json()["data"]] == [mine]

        revoke = client.delete(
            f"/v1/sessions/{shared['read']}/permissions/{viewer}", headers=owner_headers
        )
        assert revoke.status_code == 204, revoke.text
        after_revoke = client.get("/v1/sessions", params={"visibility": "shared"})
        assert after_revoke.status_code == 200, after_revoke.text
        assert {row["id"] for row in after_revoke.json()["data"]} == {
            shared["edit"],
            shared["manage"],
        }
        denied = client.get(f"/v1/sessions/{shared['read']}")
        assert denied.status_code == 404, denied.text

        loose = [
            create_native_session(client, base_url, harness="claude", metadata={"title": title})[
                "session_id"
            ]
            for title in ("one", "two")
        ]
        first_loose = (
            client.get("/v1/sessions", params={"visibility": "all", "project": "", "limit": 1})
            .raise_for_status()
            .json()
        )
        assert first_loose["has_more"]
        next_loose = (
            client.get(
                "/v1/sessions",
                params={
                    "visibility": "all",
                    "project": "",
                    "limit": 1,
                    "after": first_loose["last_id"],
                },
            )
            .raise_for_status()
            .json()
        )
        assert not next_loose["has_more"]
        assert {row["id"] for row in first_loose["data"] + next_loose["data"]} == set(loose)

        client.patch(
            f"/v1/sessions/{loose[0]}", json={"project_id": folder["id"]}
        ).raise_for_status()
        remaining = (
            client.get("/v1/sessions", params={"visibility": "all", "project": ""})
            .raise_for_status()
            .json()
        )
        assert [row["id"] for row in remaining["data"]] == [loose[1]]

        for spans in (shared_spans, owned_spans):
            queries = [
                span["attributes"].get("db.statement", "")
                for span in spans
                if "FROM conversations" in span["attributes"].get("db.statement", "")
                and "session_permissions" in span["attributes"].get("db.statement", "")
            ]
            assert len(queries) == 1, queries
            assert queries[0].count("FROM session_permissions") == 1, queries[0]
