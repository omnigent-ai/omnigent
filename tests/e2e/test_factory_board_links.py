"""Board links on a multi-user server, without a runner or model."""

from pathlib import Path

import httpx

from tests._helpers.live_server import isolated_local_server


def test_edit_a_ticket_by_link_and_revoke_access(tmp_path: Path) -> None:
    """Exercise the server's public edit ceiling and ticket lookup for an unlisted board."""
    env = {
        "OMNIGENT_LOCAL_SINGLE_USER": "0",
        "OMNIGENT_FEATURES": "factory,factory_board_links",
        "OMNIGENT_PUBLIC_SHARING_MAX_LEVEL": "edit",
    }
    owner = {"X-Forwarded-Email": "owner@example.test"}
    guest = {"X-Forwarded-Email": "guest@example.test"}
    with (
        isolated_local_server(tmp_path, env=env) as url,
        httpx.Client(base_url=url, trust_env=False, timeout=60) as client,
    ):
        info = client.get("/v1/info").raise_for_status().json()
        assert info["single_user"] is False
        assert info["factory_available"] is True
        assert info["public_sharing_max_level"] == "edit"
        project = (
            client.post(
                "/v1/projects",
                headers=owner,
                json={"name": "Launch", "config": {"host_type": "managed"}},
            )
            .raise_for_status()
            .json()
        )
        root = f"/v1/projects/{project['id']}"
        client.put(root + "/factory", headers=owner, json={"enabled": True}).raise_for_status()
        link = root + "/factory/board-link"
        tickets = root + "/tickets"
        assert client.get(tickets, headers=guest).status_code == 404
        client.put(link, headers=owner, json={"level": "editor"}).raise_for_status()
        shares = client.get(root + "/factory/shares", headers=owner).raise_for_status().json()
        assert shares["data"] == []
        assert shares["board_link"]["level"] == "editor"
        assert client.get(root, headers=guest).json()["name"] == "Launch"
        ticket = (
            client.post(tickets, headers=guest, json={"title": "Launch checklist"})
            .raise_for_status()
            .json()
        )
        detail = f"{tickets}/{ticket['id']}"
        client.patch(detail, headers=guest, json={"stage_id": "in_progress"}).raise_for_status()
        short = f"{tickets}/numbers/T-{ticket['number']}"
        assert client.get(short, headers=guest).json()["id"] == ticket["id"]
        assert client.get(detail, headers=owner).json()["stage_id"] == "in_progress"
        client.put(link, headers=owner, json={"level": None}).raise_for_status()
        assert client.get(short, headers=guest).status_code == 404
        assert client.patch(detail, headers=guest, json={"stage_id": "done"}).status_code == 404
