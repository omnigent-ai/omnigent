"""The project board on a Factory project: one set of stages and one mandate, Factory's.

The board's routes read Factory's stages and mandate, and leave editing them to
Factory's own routes, so the two boards can't drift apart.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.server.auth import LEVEL_EDIT, LEVEL_MANAGE
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests.server.routes.test_factory_routes import ALICE, AS_ALICE, AS_BOB, _from_agent, _share
from tests.server.routes.test_project_share_levels import _board
from tests.server.test_project_access_provider import _seed_session

FACTORY_STAGES = {
    "stages": [
        {"id": "triage", "name": "Triage"},
        {"id": "open", "name": "Open"},
        {"id": "done", "name": "Done", "is_complete": True, "outcome": "done"},
    ],
    "moves": {"in_progress": "done", "review": "done"},
}


@pytest.mark.asyncio
async def test_the_board_shows_factorys_stages_and_moves_tickets_through_them(
    runtime_init: None, db_uri: str, tmp_path: Path
) -> None:
    async with _board(db_uri, tmp_path, factory_on=True) as (_, client, project_id, ticket):
        edited = await client.put(
            f"/v1/projects/{project_id}/factory/stages", json=FACTORY_STAGES, headers=AS_ALICE
        )
        assert edited.status_code == 200, edited.text
        _share(db_uri, project_id, LEVEL_EDIT)
        tickets = f"/v1/projects/{project_id}/tickets"

        for headers in (AS_ALICE, AS_BOB):
            stages = (await client.get(f"{tickets}/stages", headers=headers)).json()
            assert [stage["id"] for stage in stages["stages"]] == ["triage", "open", "done"]
            assert stages["stages"][-1]["is_complete"] is True
        moved = await client.patch(
            f"{tickets}/{ticket}", json={"stage_id": "triage"}, headers=AS_BOB
        )
        assert moved.status_code == 200, moved.text
        assert moved.json()["stage_id"] == "triage"
        # A stage only the board's own defaults have isn't one of the project's.
        refused = await client.patch(
            f"{tickets}/{ticket}", json={"stage_id": "review"}, headers=AS_BOB
        )
        assert refused.status_code == 400, refused.text


CUSTOM_STAGES = [
    {"id": "open", "name": "Triage"},
    {"id": "fixing", "name": "Fixing", "instructions": "Write the failing test first."},
    {"id": "needs_you", "name": "Needs you"},
    {"id": "done", "name": "Done", "is_complete": True, "outcome": "done"},
    {"id": "dropped", "name": "Dropped", "is_complete": True, "outcome": "cancelled"},
]


def _summary(stages: dict[str, Any]) -> list[tuple[str, str, str | None]]:
    return [(stage["id"], stage["name"], stage["outcome"]) for stage in stages["stages"]]


@pytest.mark.asyncio
async def test_the_boards_stage_edit_saves_factorys_stages(
    runtime_init: None, db_uri: str, tmp_path: Path
) -> None:
    """A Lead's or editor's stage edit on the board is Factory's, and both boards show it."""
    async with _board(db_uri, tmp_path, factory_on=True) as (_, client, project_id, ticket):
        project = f"/v1/projects/{project_id}"
        _share(db_uri, project_id, LEVEL_EDIT)
        edited = await client.put(
            f"{project}/tickets/stages",
            json={"stages": CUSTOM_STAGES, "moves": {"in_progress": "fixing", "review": "fixing"}},
            headers=AS_BOB,
        )
        assert edited.status_code == 200, edited.text

        expected = [(stage["id"], stage["name"], stage.get("outcome")) for stage in CUSTOM_STAGES]
        assert _summary(edited.json()) == expected
        board = (await client.get(f"{project}/tickets/stages", headers=AS_ALICE)).json()
        factory = (await client.get(f"{project}/factory", headers=AS_ALICE)).json()
        assert _summary(board) == _summary(factory["stages"]) == expected
        moved = await client.patch(
            f"{project}/tickets/{ticket}", json={"stage_id": "needs_you"}, headers=AS_BOB
        )
        assert moved.status_code == 200, moved.text


@pytest.mark.asyncio
async def test_a_board_keeps_its_own_stages_when_factory_is_turned_on(
    runtime_init: None, db_uri: str, tmp_path: Path
) -> None:
    async with _board(db_uri, tmp_path, factory_on=False) as (_, client, project_id, ticket):
        project = f"/v1/projects/{project_id}"
        edited = await client.put(
            f"{project}/tickets/stages",
            json={"stages": CUSTOM_STAGES, "moves": {"in_progress": "fixing", "review": "fixing"}},
            headers=AS_ALICE,
        )
        assert edited.status_code == 200, edited.text
        moved = await client.patch(
            f"{project}/tickets/{ticket}", json={"stage_id": "needs_you"}, headers=AS_ALICE
        )
        assert moved.status_code == 200, moved.text

        SqlAlchemyFactorySettingsStore(db_uri).update(
            project_id, actor_user_id=ALICE, changes={"enabled": True}
        )

        board = (await client.get(f"{project}/tickets/stages", headers=AS_ALICE)).json()
        assert _summary(board) == [
            (stage["id"], stage["name"], stage.get("outcome")) for stage in CUSTOM_STAGES
        ]
        kept = (await client.get(f"{project}/tickets/{ticket}", headers=AS_ALICE)).json()
        assert kept["stage_id"] == "needs_you"


@pytest.mark.asyncio
async def test_the_board_leaves_mandate_edits_to_factory(
    runtime_init: None, db_uri: str, tmp_path: Path
) -> None:
    async with _board(db_uri, tmp_path, factory_on=True) as (_, client, project_id, _ticket):
        project = f"/v1/projects/{project_id}"
        mandate_edit = await client.patch(project, json={"mandate": "Ship it"}, headers=AS_ALICE)
        assert mandate_edit.status_code == 409, mandate_edit.text
        assert "Team" in mandate_edit.json()["error"]["message"]
        store = SqlAlchemyProjectStore(db_uri)
        proposal = store.propose_mandate_addition(project_id, "Keep tests green", user_id=ALICE)
        assert proposal is not None
        accepted = await client.post(
            f"{project}/mandate/proposals/{proposal[1].id}/accept", headers=AS_ALICE
        )
        assert accepted.status_code == 409, accepted.text

        # Factory's own mandate edit is the one the board shows.
        saved = await client.patch(
            f"{project}/factory/settings", json={"mandate": "Ship small"}, headers=AS_ALICE
        )
        assert saved.status_code == 200, saved.text
        _share(db_uri, project_id, LEVEL_EDIT)
        for headers in (AS_ALICE, AS_BOB):
            assert (await client.get(project, headers=headers)).json()["mandate"] == "Ship small"
        stored = store.get(project_id, user_id=ALICE)
        assert stored is not None and stored.mandate is None


@pytest.mark.asyncio
async def test_agents_follow_factorys_mandate_and_cant_propose_into_the_board_copy(
    runtime_init: None, db_uri: str, tmp_path: Path
) -> None:
    async with _board(db_uri, tmp_path, factory_on=True) as (_, client, project_id, _ticket):
        project = f"/v1/projects/{project_id}"
        proposed = await client.post(
            f"{project}/mandate/proposals", json={"text": "Keep tests green"}, headers=AS_ALICE
        )
        assert proposed.status_code == 409, proposed.text

        # A copy left from before Factory reaches no session; Factory's own text brings its.
        SqlAlchemyProjectStore(db_uri).update(project_id, user_id=ALICE, mandate="Old rules")
        session_id = _seed_session(db_uri, ALICE)
        SqlAlchemyConversationStore(db_uri).set_conversation_project(session_id, project_id)
        snapshot = await client.get(
            f"/v1/sessions/{session_id}",
            params={"include_items": "false", "include_project_mandate": "true"},
            headers=AS_ALICE,
        )
        assert snapshot.status_code == 200, snapshot.text
        assert snapshot.json()["project_mandate"] is None


async def _team_writes(client: Any, project: str, headers: dict[str, str]) -> list[int]:
    """The status of every agent-team write on the project board's own routes."""
    identities = f"{project}/identities"
    lead = f"{identities}/orchestrator"
    calls = [
        client.post(identities, json={"name": "Reviewer"}, headers=headers),
        client.patch(lead, json={"instructions": "Review everything."}, headers=headers),
        client.post(f"{lead}/retire", json={"reason": "Not needed"}, headers=headers),
        client.post(f"{lead}/restore", headers=headers),
        client.delete(lead, headers=headers),
        client.post(f"{lead}/session", json={"expected_session_id": None}, headers=headers),
        client.post(
            f"{lead}/proposals",
            json={"instructions": "Be brief.", "reason": "Tone"},
            headers=headers,
        ),
        client.post(f"{identities}/proposals/{'0' * 32}/accept", headers=headers),
    ]
    return [(await call).status_code for call in calls]


@pytest.mark.asyncio
async def test_the_boards_agent_team_routes_leave_a_factory_project_to_factory(
    runtime_init: None, db_uri: str, tmp_path: Path
) -> None:
    async with _board(db_uri, tmp_path, factory_on=True) as (_, client, project_id, _ticket):
        project = f"/v1/projects/{project_id}"
        before = (await client.get(f"{project}/identities", headers=AS_ALICE)).json()["data"]

        assert await _team_writes(client, project, AS_ALICE) == [409] * 8
        assert await _team_writes(client, project, _from_agent(db_uri, ALICE)) == [409] * 8
        _share(db_uri, project_id, LEVEL_MANAGE)
        assert await _team_writes(client, project, AS_BOB) == [409] * 8
        # Below Manager the board's own gate refuses first, as on any Factory project.
        _share(db_uri, project_id, LEVEL_EDIT)
        assert await _team_writes(client, project, AS_BOB) == [403] * 8

        listed = await client.get(f"{project}/identities", headers=AS_BOB)
        assert listed.status_code == 200, listed.text
        assert listed.json()["data"] == before


@pytest.mark.asyncio
async def test_the_boards_agent_team_routes_still_serve_a_project_without_factory(
    runtime_init: None, db_uri: str, tmp_path: Path
) -> None:
    async with _board(db_uri, tmp_path, factory_on=False) as (_, client, project_id, _ticket):
        created = await client.post(
            f"/v1/projects/{project_id}/identities", json={"name": "Reviewer"}, headers=AS_ALICE
        )
        assert created.status_code in (200, 201), created.text
