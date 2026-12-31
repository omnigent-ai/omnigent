"""Fleet question HTTP and MCP journey."""

from typing import Any

import pytest

from tests.server import test_factory_beta as scenarios

make = scenarios.make
_rpc = scenarios._rpc
_text = scenarios._text


@pytest.mark.asyncio
async def test_fleet_question_routes_and_tools_respect_factory_gate(make: Any) -> None:
    """A session can ask over HTTP and read via MCP; Factory off hides the routes."""
    app, client, project, session_id = await make("factory", opted_in=True)
    base = f"/v1/projects/{project}/fleet-questions"
    response = await client.post(
        base, json={"session_id": session_id, "topic": "storage", "question": "What changed?"}
    )
    assert response.status_code == 200, response.text
    question = response.json()
    assert (await client.get(f"{base}/{question['id']}")).json()["question"] == "What changed?"
    result = (
        await _rpc(
            client,
            session_id,
            "tools/call",
            {
                "name": "fleet_questions_list",
                "arguments": {},
            },
        )
    ).json()["result"]
    assert not result.get("isError") and "What changed?" in _text(result)
    withdrawn = await client.post(f"{base}/{question['id']}/withdraw")
    assert withdrawn.status_code == 200 and withdrawn.json()["state"] == "withdrawn"
    app.state.factory.settings.update(project, actor_user_id=None, changes={"enabled": False})
    assert (await client.get(base)).status_code == 404


@pytest.mark.asyncio
async def test_fleet_question_routes_enforce_project_grants(make: Any, db_uri: str) -> None:
    """A viewer can list questions but cannot create one, and strangers cannot list."""
    from omnigent.factory.share_provider import SqlProjectShareProvider
    from omnigent.server.auth import LEVEL_READ
    from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore

    _, client, project, _ = await make("factory", opted_in=True, people=True)
    entity = SqlAlchemyProjectStore(db_uri).get(project, user_id=scenarios.ALICE)
    assert entity is not None
    SqlProjectShareProvider(db_uri).grant(entity, scenarios.BOB, LEVEL_READ, actor=scenarios.ALICE)
    base = f"/v1/projects/{project}/fleet-questions"
    bob = {"X-Forwarded-Email": scenarios.BOB}
    assert (await client.get(base, headers=bob)).status_code == 200
    assert (
        await client.post(
            base,
            headers=bob,
            json={"session_id": "missing", "topic": "storage", "question": "question"},
        )
    ).status_code == 403
    assert (
        await client.get(base, headers={"X-Forwarded-Email": "other@example.com"})
    ).status_code == 404
