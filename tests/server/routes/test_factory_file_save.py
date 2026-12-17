"""Conditional project saves guard lost updates across real routes and stores."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy.orm import Session

from omnigent.db.db_models import SqlFile, current_workspace_id
from omnigent.server.auth import LEVEL_EDIT, LEVEL_READ
from omnigent.server.routes.sessions import routes_resources
from tests._helpers.statements import recorded_statements
from tests.server.routes.test_factory_file_routes import PNG, _created, _ok, _upload
from tests.server.routes.test_factory_file_routes import board as board
from tests.server.routes.test_factory_routes import AS_ALICE, AS_BOB, _from_agent, _share
from tests.server.test_factory_access import _app

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize(
    "case,status",
    [
        ("match", 200),
        ("empty", 200),
        ("replace", 409),
        ("rename", 409),
        ("rename-during-save", 409),
        ("missing", 428),
        ("viewer", 403),
        ("editor", 200),
        ("link", 400),
        ("agent", 403),
        ("factory-off", 404),
    ],
)
async def test_conditional_save_grid(
    board: Any, db_uri: str, tmp_path: Path, case: str, status: int
) -> None:
    # Real saves must preserve provenance and refuse stale edits and unauthorized writers.
    client, app, project_id = board
    url = f"/v1/projects/{project_id}/files"
    saved = _created(await _upload(client, url, title="Notes", folder="docs"))
    if case == "link":
        saved = _created(
            await client.post(
                url + "/links",
                headers=AS_ALICE,
                json={"title": "Notes", "link_url": "https://example.com/doc"},
            )
        )
    headers = {**AS_ALICE, "If-Match": f'"{saved["revision"]}"'}

    def rename(filename: str) -> None:
        def write(session: Session) -> None:
            row = session.get(SqlFile, (current_workspace_id(), saved["id"]), with_for_update=True)
            assert row is not None
            row.filename = filename

        app.state.factory.file_lifecycle.run_locked(project_id, "rename_file", write)

    current = saved
    if case == "replace":
        current = _created(await _upload(client, url, content=b"Remote", replace_id=saved["id"]))
    if case in {"rename", "rename-during-save"}:
        rename("renamed.md")
        if case == "rename":
            current = _ok(await client.get(f"{url}/{saved['id']}", headers=AS_ALICE))
    if case == "missing":
        headers.pop("If-Match")
    if case in {"viewer", "editor"}:
        _share(db_uri, project_id, LEVEL_READ if case == "viewer" else LEVEL_EDIT)
        headers.update(AS_BOB)
    if case == "agent":
        headers.update(_from_agent(db_uri, AS_ALICE["X-Forwarded-Email"]))
    content = b"" if case == "empty" else b"Edited"
    if case == "rename-during-save":

        async def body() -> AsyncIterator[bytes]:
            # Restore the If-Match revision after the route has read the temporary name.
            rename(saved["filename"])
            yield content

        response = await client.put(saved["url"], headers=headers, content=body())
    elif case == "factory-off":
        disabled, _ = _app(db_uri, tmp_path / "disabled", "")
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=disabled), base_url="http://test"
            ) as off_client:
                with recorded_statements(db_uri) as statements:
                    response = await off_client.put(saved["url"], headers=headers, content=content)
                assert not statements
        finally:
            disabled.state.factory.close()
    else:
        response = await client.put(saved["url"], headers=headers, content=content)
    assert response.status_code == status, response.text
    if status == 200:
        result = response.json()
        assert result["revision"] != saved["revision"]
        assert result["bytes"] == len(content)
        assert {
            key: value for key, value in result.items() if key not in {"revision", "bytes"}
        } == {key: value for key, value in saved.items() if key not in {"revision", "bytes"}}
        assert (await client.get(saved["url"], headers=AS_ALICE)).content == content
    else:
        assert _ok(await client.get(f"{url}/{saved['id']}", headers=AS_ALICE)) == current
        if status == 409:
            assert response.json()["error"]["revision"] == current["revision"]


async def test_two_conditional_saves_have_one_winner(board: Any) -> None:
    client, _app_instance, project_id = board
    url = f"/v1/projects/{project_id}/files"
    saved = _created(await _upload(client, url))
    headers = {**AS_ALICE, "If-Match": f'"{saved["revision"]}"'}
    winner = _ok(await client.put(saved["url"], headers=headers, content=b"First"))
    loser = await client.put(saved["url"], headers=headers, content=b"Second")
    assert loser.status_code == 409, loser.text
    assert loser.json()["error"] == {
        "code": "conflict",
        "message": "The file changed; reload it before saving",
        "revision": winner["revision"],
    }
    assert _ok(await client.get(f"{url}/{saved['id']}", headers=AS_ALICE)) == winner
    assert (await client.get(saved["url"], headers=AS_ALICE)).content == b"First"


async def test_unfinished_image_save_leaves_gate_available(
    board: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _, project_id = board
    url = f"/v1/projects/{project_id}/files"
    saved = _created(await _upload(client, url, "shot.png", PNG, "image/png"))
    headers = {**AS_ALICE, "If-Match": f'"{saved["revision"]}"'}
    gate = asyncio.Semaphore(1)
    monkeypatch.setattr(routes_resources, "_image_compression_gate", gate)
    pending, finish = asyncio.Event(), asyncio.Event()

    async def body() -> AsyncIterator[bytes]:
        yield PNG
        pending.set()
        await finish.wait()
        yield b"edited"

    save = asyncio.create_task(client.put(saved["url"], headers=headers, content=body()))
    try:
        await asyncio.wait_for(pending.wait(), timeout=5)
        assert not gate.locked()
    finally:
        finish.set()
        response = await save
    assert _ok(response)["bytes"] == len(PNG) + len(b"edited")
