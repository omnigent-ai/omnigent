"""E2E: a listed publisher publishes an agent every user can start; anyone else is refused.

A real multi-user server (header auth, SQLite) runs with
``OMNIGENT_AGENT_PUBLISHERS`` naming one principal. That principal publishes an
agent with ``POST /v1/agents?publish=true``; another user lists and reads it,
is refused when publishing their own, and sees a republish update the same agent
in place.

Run: uv run --no-sync pytest tests/e2e/test_agent_publishing_e2e.py -v
"""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from tests._helpers.live_server import isolated_local_server
from tests.server.helpers import build_agent_bundle

_PUBLISHER = {"X-Forwarded-Email": "publisher@example.com"}
_MEMBER = {"X-Forwarded-Email": "member@example.com"}


def _publish(server: str, headers: dict[str, str], description: str) -> httpx.Response:
    bundle = build_agent_bundle("team-helper", description=description)
    return httpx.post(
        f"{server}/v1/agents",
        params={"publish": "true"},
        headers=headers,
        files={"bundle": ("bundle.tar.gz", bundle, "application/gzip")},
        timeout=30.0,
    )


@pytest.mark.timeout(240)
def test_published_agent_reaches_every_user_and_updates_in_place(tmp_path: Path) -> None:
    env = {
        "OMNIGENT_LOCAL_SINGLE_USER": None,
        "OMNIGENT_AGENT_PUBLISHERS": "publisher@example.com",
    }
    with isolated_local_server(tmp_path, env=env) as server:
        first = _publish(server, _PUBLISHER, "v1")
        assert first.status_code == 200, first.text
        agent_id = first.json()["id"]

        listed = httpx.get(f"{server}/v1/agents", headers=_MEMBER, timeout=30.0)
        assert listed.status_code == 200, listed.text
        assert agent_id in [row["id"] for row in listed.json()["data"]]

        refused = _publish(server, _MEMBER, "hijack")
        assert refused.status_code == 403, refused.text

        second = _publish(server, _PUBLISHER, "v2")
        assert second.status_code == 200, second.text
        assert second.json()["id"] == agent_id
        assert second.json()["version"] == first.json()["version"] + 1
        detail = httpx.get(f"{server}/v1/agents/{agent_id}", headers=_MEMBER, timeout=30.0)
        assert detail.status_code == 200, detail.text
        assert detail.json()["description"] == "v2"
        assert detail.json()["user_owned"] is False
