"""Project Files: ticket evidence stays on its ticket; shared docs live in real folders."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.runner.project_tickets import execute_ticket_tool
from tests.server.integration.test_sessions_attribution import _bind_runner
from tests.server.routes.test_project_file_comments import _agent_session
from tests.server.routes.test_project_file_comments import multi_user_app as multi_user_app
from tests.server.routes.test_projects_crud import ALICE, _as_user
from tests.server.routes.test_projects_crud import multi_user_client as multi_user_client
from tests.server.routes.test_projects_crud import project_agents as project_agents


async def _project_with_ticket(client) -> tuple[str, str]:
    project_id = (
        await client.post("/v1/projects", json={"name": "Docs"}, headers=_as_user(ALICE))
    ).json()["id"]
    ticket_id = (
        await client.post(
            f"/v1/projects/{project_id}/tickets", json={"title": "Ship"}, headers=_as_user(ALICE)
        )
    ).json()["id"]
    return project_id, ticket_id


@pytest.mark.asyncio
async def test_ticket_files_stay_on_tickets_and_docs_live_in_folders(multi_user_client):
    client = multi_user_client
    project_id, ticket_id = await _project_with_ticket(client)
    base = f"/v1/projects/{project_id}/files"

    async def save(name: str, **form: str) -> dict:
        response = await client.post(
            base,
            files={"file": (name, b"bytes", "text/markdown")},
            data=form,
            headers=_as_user(ALICE),
        )
        assert response.status_code == 201, response.text
        return response.json()

    async def project_files(**params) -> dict:
        response = await client.get(
            base, params={"scope": "project", **params}, headers=_as_user(ALICE)
        )
        assert response.status_code == 200, response.text
        return response.json()

    notes = await save("notes.md")
    evidence = await save("verify.log", ticket_id=ticket_id)
    spec = await save("spec.md", folder="design/research")
    assert (notes["in_project"], notes["folder"]) == (True, "")
    assert (evidence["in_project"], evidence["folder"]) == (False, None)
    assert (spec["in_project"], spec["folder"]) == (True, "design/research")

    listed = await project_files()
    assert {row["id"] for row in listed["data"]} == {notes["id"], spec["id"]}
    assert listed["folders"] == ["design", "design/research"]
    assert [row["id"] for row in (await project_files(folder="design/research"))["data"]] == [
        spec["id"]
    ]
    ticket_only = await client.get(base, params={"scope": "ticket"}, headers=_as_user(ALICE))
    assert [row["id"] for row in ticket_only.json()["data"]] == [evidence["id"]]

    # Adding a ticket's file files the same file, still linked; taking it out undoes that.
    added = await client.patch(
        f"{base}/{evidence['id']}", json={"folder": "Design"}, headers=_as_user(ALICE)
    )
    assert added.status_code == 200, added.text
    assert (added.json()["folder"], added.json()["ticket_id"]) == ("design", ticket_id)
    removed = await client.patch(
        f"{base}/{evidence['id']}", json={"in_project": False}, headers=_as_user(ALICE)
    )
    assert removed.json()["in_project"] is False
    assert evidence["id"] not in {row["id"] for row in (await project_files())["data"]}
    refused = await client.patch(
        f"{base}/{notes['id']}", json={"in_project": False}, headers=_as_user(ALICE)
    )
    assert refused.status_code == 400

    # A clashing name in a folder gets a number; case never splits a folder.
    clash = await save("Spec.md", folder="DESIGN/Research")
    assert (clash["folder"], clash["filename"]) == ("design/research", "Spec (2).md")
    renamed = await client.patch(
        f"{base}/{notes['id']}",
        json={"filename": "spec.md", "folder": "design/research"},
        headers=_as_user(ALICE),
    )
    assert renamed.json()["filename"] == "spec (3).md"


@pytest.mark.asyncio
async def test_folders_can_be_empty_renamed_and_deleted_only_when_empty(multi_user_client):
    client = multi_user_client
    project_id, _ = await _project_with_ticket(client)
    base = f"/v1/projects/{project_id}/files"
    folders = f"{base}/folders"
    created = await client.post(folders, json={"path": "launch/plans"}, headers=_as_user(ALICE))
    assert created.status_code == 201 and created.json() == {"path": "launch/plans"}
    again = await client.post(folders, json={"path": "Launch/Plans"}, headers=_as_user(ALICE))
    assert again.json() == {"path": "launch/plans"}
    plan = (
        await client.post(
            base,
            files={"file": ("plan.md", b"x", "text/markdown")},
            data={"folder": "launch"},
            headers=_as_user(ALICE),
        )
    ).json()

    def project_listing():
        return client.get(base, params={"scope": "project"}, headers=_as_user(ALICE))

    assert (await project_listing()).json()["folders"] == ["launch", "launch/plans"]
    # Folder markers never show as files.
    everything = (await client.get(base, headers=_as_user(ALICE))).json()["data"]
    assert [row["id"] for row in everything] == [plan["id"]]

    into_itself = await client.patch(
        folders, json={"path": "launch", "new_path": "launch/plans/old"}, headers=_as_user(ALICE)
    )
    assert into_itself.status_code == 400
    await client.post(folders, json={"path": "archive"}, headers=_as_user(ALICE))
    taken = await client.patch(
        folders, json={"path": "launch", "new_path": "Archive"}, headers=_as_user(ALICE)
    )
    assert taken.status_code == 409
    moved = await client.patch(
        folders,
        json={"path": "launch", "new_path": "archive/2026 launch"},
        headers=_as_user(ALICE),
    )
    assert moved.json() == {"path": "archive/2026 launch", "moved": 1}
    listing = (await project_listing()).json()
    assert listing["folders"] == ["archive", "archive/2026 launch", "archive/2026 launch/plans"]
    assert listing["data"][0]["folder"] == "archive/2026 launch"

    not_empty = await client.delete(folders, params={"path": "archive"}, headers=_as_user(ALICE))
    assert not_empty.status_code == 409
    empty = await client.delete(
        folders, params={"path": "archive/2026 launch/plans"}, headers=_as_user(ALICE)
    )
    assert empty.status_code == 204
    assert (await project_listing()).json()["folders"] == ["archive", "archive/2026 launch"]


@pytest.mark.asyncio
async def test_agents_save_into_folders_but_leave_folder_moves_to_people(
    multi_user_app, multi_user_client, db_uri, tmp_path: Path
):
    client = multi_user_client
    project_id, ticket_id = await _project_with_ticket(client)
    session_id = _agent_session(db_uri, project_id)
    runner = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=multi_user_app),
        base_url="http://test",
        headers={**_as_user(ALICE), **_bind_runner(db_uri, session_id)},
    )
    (tmp_path / "design.md").write_text("# Design\n")
    (tmp_path / "shot.png").write_bytes(b"png")

    async def tool(name: str, arguments: dict) -> dict:
        return json.loads(await execute_ticket_tool(name, arguments, runner, session_id, tmp_path))

    doc = (await tool("sys_project_artifact_save", {"path": "design.md", "folder": "design"}))[
        "artifact"
    ]
    shot = (await tool("sys_project_artifact_save", {"path": "shot.png", "ticket_id": ticket_id}))[
        "artifact"
    ]
    assert (doc["in_project"], doc["folder"]) == (True, "design")
    assert shot["in_project"] is False
    listed = await tool("sys_project_artifact_list", {"scope": "project"})
    assert ([row["id"] for row in listed["data"]], listed["folders"]) == ([doc["id"]], ["design"])

    refused = await client.patch(
        f"/v1/projects/{project_id}/files/folders",
        json={"path": "design", "new_path": "docs"},
        headers={**_as_user(ALICE), ORCHESTRATION_SOURCE_HEADER: session_id},
    )
    assert refused.status_code == 403
    await runner.aclose()


async def _fill_folder(client, base: str, folder: str, count: int) -> list[str]:
    ids = []
    for index in range(count):
        response = await client.post(
            base,
            files={"file": (f"doc-{index}.md", b"x", "text/markdown")},
            data={"folder": folder},
            headers=_as_user(ALICE),
        )
        assert response.status_code == 201, response.text
        ids.append(response.json()["id"])
    return ids


async def _folders_of_files(client, base: str) -> dict[str, str]:
    listed = await client.get(base, params={"scope": "project"}, headers=_as_user(ALICE))
    return {row["id"]: row["folder"] for row in listed.json()["data"]}


@pytest.mark.asyncio
async def test_folder_rename_moves_every_file_past_one_page(multi_user_client, monkeypatch):
    from omnigent.server.routes import project_files

    client = multi_user_client
    project_id, _ = await _project_with_ticket(client)
    base = f"/v1/projects/{project_id}/files"
    ids = await _fill_folder(client, base, "big/inner", 7)
    # Pages and the capped project list both far smaller than the folder.
    monkeypatch.setattr(project_files, "FOLDER_PAGE_SIZE", 2)
    monkeypatch.setattr(project_files, "LIBRARY_LIMIT", 2)
    moved = await client.patch(
        f"{base}/folders", json={"path": "big", "new_path": "archive/big"}, headers=_as_user(ALICE)
    )
    assert moved.json() == {"path": "archive/big", "moved": 7}
    monkeypatch.setattr(project_files, "LIBRARY_LIMIT", 1000)
    assert set((await _folders_of_files(client, base)).values()) == {"archive/big/inner"}
    assert set(await _folders_of_files(client, base)) == set(ids)


@pytest.mark.asyncio
async def test_a_cut_off_folder_rename_resumes_when_rerun(multi_user_client, monkeypatch):
    from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore

    client = multi_user_client
    project_id, _ = await _project_with_ticket(client)
    base = f"/v1/projects/{project_id}/files"
    ids = await _fill_folder(client, base, "drafts", 5)
    await client.post(f"{base}/folders", json={"path": "drafts/empty"}, headers=_as_user(ALICE))
    original = SqlAlchemyFileStore.update_metadata
    calls = {"count": 0}

    def failing_after_two(self, *args, **kwargs):
        calls["count"] += 1
        if calls["count"] > 2:
            raise RuntimeError("store went away")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(SqlAlchemyFileStore, "update_metadata", failing_after_two)
    rename = {"path": "drafts", "new_path": "published"}
    with pytest.raises(RuntimeError):
        await client.patch(f"{base}/folders", json=rename, headers=_as_user(ALICE))
    monkeypatch.setattr(SqlAlchemyFileStore, "update_metadata", original)
    split = await _folders_of_files(client, base)
    assert {"drafts", "published"} <= set(split.values())

    # The same rename again finishes the move instead of refusing the half-made target.
    resumed = await client.patch(f"{base}/folders", json=rename, headers=_as_user(ALICE))
    assert resumed.status_code == 200, resumed.text
    assert set((await _folders_of_files(client, base)).values()) == {"published"}
    assert set(await _folders_of_files(client, base)) == set(ids)
    listing = await client.get(base, params={"scope": "project"}, headers=_as_user(ALICE))
    assert listing.json()["folders"] == ["published", "published/empty"]
    # Once finished, a rename into that name from another folder is refused again.
    await client.post(f"{base}/folders", json={"path": "other"}, headers=_as_user(ALICE))
    refused = await client.patch(
        f"{base}/folders", json={"path": "other", "new_path": "published"}, headers=_as_user(ALICE)
    )
    assert refused.status_code == 409


@pytest.mark.asyncio
async def test_an_abandoned_rename_does_not_let_a_later_one_merge(multi_user_client, monkeypatch):
    from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore

    client = multi_user_client
    project_id, _ = await _project_with_ticket(client)
    base = f"/v1/projects/{project_id}/files"
    await _fill_folder(client, base, "plans", 3)
    original = SqlAlchemyFileStore.update_metadata

    def failing_after_one(self, *args, **kwargs):
        if failing_after_one.calls >= 1:
            raise RuntimeError("store went away")
        failing_after_one.calls += 1
        return original(self, *args, **kwargs)

    failing_after_one.calls = 0
    monkeypatch.setattr(SqlAlchemyFileStore, "update_metadata", failing_after_one)
    with pytest.raises(RuntimeError):
        await client.patch(
            f"{base}/folders", json={"path": "plans", "new_path": "done"}, headers=_as_user(ALICE)
        )
    monkeypatch.setattr(SqlAlchemyFileStore, "update_metadata", original)
    # The person gives up on "done" and moves the rest of "plans" elsewhere.
    elsewhere = await client.patch(
        f"{base}/folders", json={"path": "plans", "new_path": "kept"}, headers=_as_user(ALICE)
    )
    assert elsewhere.status_code == 200, elsewhere.text
    await _fill_folder(client, base, "plans", 1)
    refused = await client.patch(
        f"{base}/folders", json={"path": "plans", "new_path": "done"}, headers=_as_user(ALICE)
    )
    assert refused.status_code == 409


@pytest.mark.asyncio
async def test_a_cut_off_case_only_rename_finishes_every_file(multi_user_client, monkeypatch):
    from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore

    client = multi_user_client
    project_id, _ = await _project_with_ticket(client)
    base = f"/v1/projects/{project_id}/files"
    ids = await _fill_folder(client, base, "Notes", 4)
    original = SqlAlchemyFileStore.update_metadata
    calls = {"count": 0}

    def failing_after_two(self, *args, **kwargs):
        calls["count"] += 1
        if calls["count"] > 2:
            raise RuntimeError("store went away")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(SqlAlchemyFileStore, "update_metadata", failing_after_two)
    rename = {"path": "Notes", "new_path": "notes"}
    with pytest.raises(RuntimeError):
        await client.patch(f"{base}/folders", json=rename, headers=_as_user(ALICE))
    monkeypatch.setattr(SqlAlchemyFileStore, "update_metadata", original)
    assert (
        await client.patch(f"{base}/folders", json=rename, headers=_as_user(ALICE))
    ).status_code == 200
    folders = await _folders_of_files(client, base)
    assert set(folders) == set(ids) and set(folders.values()) == {"notes"}
