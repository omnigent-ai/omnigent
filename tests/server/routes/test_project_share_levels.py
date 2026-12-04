"""Share levels on a project board: a viewer reads it and writes nothing.

With Factory on for the project, Factory's level check decides instead, so a revoke,
the sharing mode and the owner's opt-out all apply on the next request.
"""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI

from omnigent.factory.share_provider import SqlProjectShareProvider
from omnigent.server.auth import LEVEL_EDIT, LEVEL_MANAGE, LEVEL_READ, SharingMode
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests.server.routes.test_factory_routes import AS_ALICE, AS_BOB, _project, _share
from tests.server.test_factory_access import _app, _level
from tests.server.test_project_access_provider import ALICE, BOB, _seed_session

FACTORY_BOARDS = pytest.mark.parametrize(
    "factory_on", [False, True], ids=["factory-off", "factory-on"]
)


@contextlib.asynccontextmanager
async def _board(
    db_uri: str, tmp_path: Path, *, factory_on: bool
) -> AsyncIterator[tuple[FastAPI, httpx.AsyncClient, str, str]]:
    """Alice's project with one ticket; Factory is on for it when *factory_on*."""
    app, _provider = _app(db_uri, tmp_path, "factory" if factory_on else "")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        project_id = await _project(client, db_uri, opted_in=factory_on)
        seeded = await client.post(
            f"/v1/projects/{project_id}/tickets", json={"title": "Seed ticket"}, headers=AS_ALICE
        )
        assert seeded.status_code == 201, seeded.text
        yield app, client, project_id, seeded.json()["id"]
    app.state.factory.close()


@pytest.mark.asyncio
@FACTORY_BOARDS
async def test_a_viewer_reads_the_board_and_writes_nothing(
    runtime_init: None, db_uri: str, tmp_path: Path, factory_on: bool
) -> None:
    async with _board(db_uri, tmp_path, factory_on=factory_on) as (_, client, project_id, ticket):
        _share(db_uri, project_id, LEVEL_READ)
        tickets = f"/v1/projects/{project_id}/tickets"

        assert (await client.get(tickets, headers=AS_BOB)).status_code == 200
        assert (await client.get(f"{tickets}/{ticket}", headers=AS_BOB)).status_code == 200
        refused = [
            await client.post(tickets, json={"title": "Viewer ticket"}, headers=AS_BOB),
            await client.patch(f"{tickets}/{ticket}", json={"title": "Renamed"}, headers=AS_BOB),
            await client.post(
                f"{tickets}/{ticket}/comments", json={"text": "A comment"}, headers=AS_BOB
            ),
            await client.put(
                f"{tickets}/{ticket}/read-state", json={"seen_position": 1}, headers=AS_BOB
            ),
            await client.patch(
                f"/v1/projects/{project_id}", json={"name": "Renamed"}, headers=AS_BOB
            ),
            await client.post(
                f"/v1/projects/{project_id}/files",
                files={"file": ("notes.md", b"# Notes", "text/markdown")},
                headers=AS_BOB,
            ),
        ]
        assert [response.status_code for response in refused] == [403] * len(refused)
        unchanged = (await client.get(f"{tickets}/{ticket}", headers=AS_ALICE)).json()
        assert unchanged["title"] == "Seed ticket"


@pytest.mark.asyncio
@FACTORY_BOARDS
async def test_an_editor_creates_and_patches_tickets(
    runtime_init: None, db_uri: str, tmp_path: Path, factory_on: bool
) -> None:
    async with _board(db_uri, tmp_path, factory_on=factory_on) as (_, client, project_id, ticket):
        _share(db_uri, project_id, LEVEL_EDIT)
        tickets = f"/v1/projects/{project_id}/tickets"

        created = await client.post(tickets, json={"title": "Editor ticket"}, headers=AS_BOB)
        assert created.status_code == 201, created.text
        patched = await client.patch(
            f"{tickets}/{ticket}", json={"title": "Edited"}, headers=AS_BOB
        )
        assert patched.status_code == 200, patched.text


@pytest.mark.asyncio
async def test_on_a_factory_board_a_mode_or_a_revoke_applies_to_tickets_and_sessions(
    runtime_init: None, db_uri: str, tmp_path: Path
) -> None:
    async with _board(db_uri, tmp_path, factory_on=True) as (app, client, project_id, _ticket):
        _share(db_uri, project_id, LEVEL_EDIT)
        tickets = f"/v1/projects/{project_id}/tickets"
        session_id = _seed_session(db_uri, ALICE)
        filed = await client.patch(
            f"/v1/sessions/{session_id}", json={"project_id": project_id}, headers=AS_ALICE
        )
        assert filed.status_code == 200, filed.text

        async def create_status() -> int:
            return (
                await client.post(tickets, json={"title": "Edge ticket"}, headers=AS_BOB)
            ).status_code

        assert await create_status() == 201
        assert await _level(client, session_id) == LEVEL_EDIT

        app.state.factory_sharing_mode = lambda: SharingMode.READ_ONLY
        assert await create_status() == 403
        assert (await client.get(tickets, headers=AS_BOB)).status_code == 200
        assert await _level(client, session_id) == LEVEL_READ

        app.state.factory_sharing_mode = lambda: SharingMode.OFF
        assert (await client.get(tickets, headers=AS_BOB)).status_code == 404
        assert await create_status() == 404
        assert await _level(client, session_id) is None

        app.state.factory_sharing_mode = lambda: SharingMode.ON
        assert await create_status() == 201

        project = SqlAlchemyProjectStore(db_uri).get(project_id, user_id=ALICE)
        assert project is not None
        SqlProjectShareProvider(db_uri).revoke(project, BOB, actor=ALICE)
        assert await create_status() == 404
        assert (await client.get(tickets, headers=AS_BOB)).status_code == 404
        assert await _level(client, session_id) is None


@pytest.mark.asyncio
async def test_a_stored_factory_file_link_resolves_on_a_factory_project(
    runtime_init: None, db_uri: str, tmp_path: Path
) -> None:
    async with _board(db_uri, tmp_path, factory_on=True) as (_, client, project_id, _ticket):
        saved = await client.post(
            f"/v1/projects/{project_id}/factory/files",
            files={"file": ("notes.md", b"# Notes", "text/markdown")},
            headers=AS_ALICE,
        )
        assert saved.status_code == 201, saved.text
        file_id = saved.json()["id"]
        # The form Factory wrote before its files moved under /factory/.
        old_link = f"/v1/projects/{project_id}/files/{file_id}/content"

        moved = await client.get(old_link, headers=AS_ALICE)
        assert moved.status_code == 307
        assert moved.headers["location"] == (
            f"/v1/projects/{project_id}/factory/files/{file_id}/content"
        )
        followed = await client.get(old_link, headers=AS_ALICE, follow_redirects=True)
        assert followed.status_code == 200
        assert followed.content == b"# Notes"

        _share(db_uri, project_id, LEVEL_READ)
        viewer = await client.get(old_link, headers=AS_BOB, follow_redirects=True)
        assert viewer.status_code == 200 and viewer.content == b"# Notes"


@pytest.mark.asyncio
@FACTORY_BOARDS
async def test_a_viewer_cannot_file_their_session_into_the_project(
    runtime_init: None, db_uri: str, tmp_path: Path, factory_on: bool
) -> None:
    async with _board(db_uri, tmp_path, factory_on=factory_on) as (_, client, project_id, _ticket):
        _share(db_uri, project_id, LEVEL_READ)
        bob_session = _seed_session(db_uri, BOB)

        filed = await client.patch(
            f"/v1/sessions/{bob_session}", json={"project_id": project_id}, headers=AS_BOB
        )
        assert filed.status_code == 403, filed.text


# A full commit SHA, which owner-ok and approved name.
COMMIT = "a" * 40
SIGN_OFFS = [
    ("product-ok", "yes"),
    ("risk-ok", "yes"),
    ("push-ok", "yes"),
    ("owner-ok", COMMIT),
    ("approved", COMMIT),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("key", "value"), SIGN_OFFS, ids=[key for key, _ in SIGN_OFFS])
async def test_on_a_factory_board_an_editor_cannot_give_a_sign_off(
    runtime_init: None, db_uri: str, tmp_path: Path, key: str, value: str
) -> None:
    """Factory's sign-off rules hold on the feature board's ticket writes too."""
    async with _board(db_uri, tmp_path, factory_on=True) as (_, client, project_id, ticket):
        _share(db_uri, project_id, LEVEL_EDIT)
        tickets = f"/v1/projects/{project_id}/tickets"

        patched = await client.patch(
            f"{tickets}/{ticket}",
            json={"add_labels": [{"key": key, "value": value}]},
            headers=AS_BOB,
        )
        assert patched.status_code == 403, patched.text
        created = await client.post(
            tickets,
            json={"title": "Signed", "labels": [{"key": key, "value": value}]},
            headers=AS_BOB,
        )
        assert created.status_code == 403, created.text


@pytest.mark.asyncio
@pytest.mark.parametrize(("key", "value"), SIGN_OFFS, ids=[key for key, _ in SIGN_OFFS])
async def test_on_a_factory_board_the_owner_gives_each_sign_off(
    runtime_init: None, db_uri: str, tmp_path: Path, key: str, value: str
) -> None:
    async with _board(db_uri, tmp_path, factory_on=True) as (_, client, project_id, ticket):
        patched = await client.patch(
            f"/v1/projects/{project_id}/tickets/{ticket}",
            json={"add_labels": [{"key": key, "value": value}]},
            headers=AS_ALICE,
        )
        assert patched.status_code == 200, patched.text


@pytest.mark.asyncio
async def test_on_a_factory_board_a_manager_gives_push_ok_but_not_the_owners_sign_offs(
    runtime_init: None, db_uri: str, tmp_path: Path
) -> None:
    async with _board(db_uri, tmp_path, factory_on=True) as (_, client, project_id, ticket):
        _share(db_uri, project_id, LEVEL_MANAGE)
        ticket_url = f"/v1/projects/{project_id}/tickets/{ticket}"

        pushed = await client.patch(
            ticket_url, json={"add_labels": [{"key": "push-ok", "value": "yes"}]}, headers=AS_BOB
        )
        assert pushed.status_code == 200, pushed.text
        for key, value in (("owner-ok", COMMIT), ("approved", COMMIT)):
            refused = await client.patch(
                ticket_url, json={"add_labels": [{"key": key, "value": value}]}, headers=AS_BOB
            )
            assert refused.status_code == 403, refused.text
