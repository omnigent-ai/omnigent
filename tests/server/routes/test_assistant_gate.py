"""Otto is off until its feature is on: its routes answer 404 and nothing is provisioned."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from omnigent.server.assistant_sessions import ASSISTANT_AGENT_ID
from omnigent.stores.assistant_profile_store import AssistantProfileStore
from tests.server.assistant_support import build_app, fake_session_create, person

_ALICE = "alice@example.com"


async def test_with_the_feature_off_otto_is_404_and_nothing_is_provisioned(
    db_uri: str, tmp_path: Path
) -> None:
    app = build_app(db_uri, tmp_path, assistant_on=False)
    created: list[dict[str, Any]] = []
    fake_session_create(app, created=created)

    async with person(app, _ALICE) as alice:
        opened = await alice.get("/v1/assistant")
        seen = await alice.post("/v1/assistant/seen", json={"item_id": "0" * 32})

    assert opened.status_code == 404
    assert seen.status_code == 404
    assert created == []
    assert AssistantProfileStore(db_uri).get(_ALICE) is None


async def test_the_flag_is_advertised_off_by_default_and_on_when_enabled(
    db_uri: str, tmp_path: Path
) -> None:
    off = build_app(db_uri, tmp_path / "off", assistant_on=False)
    on = build_app(db_uri, tmp_path / "on", assistant_on=True)

    async with person(off, _ALICE) as client:
        features_off = (await client.get("/v1/info")).json()["features"]
    async with person(on, _ALICE) as client:
        features_on = (await client.get("/v1/info")).json()["features"]

    assert features_off["assistant"] is False
    assert features_on["assistant"] is True


async def test_the_seeded_agent_stays_hidden_while_the_feature_is_off(
    db_uri: str, tmp_path: Path
) -> None:
    app = build_app(db_uri, tmp_path, assistant_on=False)

    async with person(app, _ALICE) as alice:
        agents = (await alice.get("/v1/agents", params={"limit": 1000})).json()["data"]

    assert ASSISTANT_AGENT_ID not in {agent["id"] for agent in agents}
