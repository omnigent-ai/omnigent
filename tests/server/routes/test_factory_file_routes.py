"""Factory's project files and ticket attachments: stored under the project's files scope,
read and written only through Factory's routes, at each route's level."""

from __future__ import annotations

import itertools
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from omnigent.db.utils import now_epoch
from omnigent.factory import file_folders, file_lifecycle, files
from omnigent.factory import runtime as runtime_module
from omnigent.factory import ticket_store as ticket_store_module
from omnigent.factory.ticket_store import TicketStoreError
from omnigent.server.auth import LEVEL_EDIT, LEVEL_READ
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.file_store import sqlalchemy_store as file_store_module
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from tests._helpers.statements import recorded_statements
from tests.server.routes.test_factory_routes import (
    AS_ALICE,
    AS_BOB,
    _from_agent,
    _project,
    _share,
)
from tests.server.test_factory_access import _app
from tests.server.test_project_access_provider import ALICE, BOB, _seed_session

pytestmark = pytest.mark.asyncio

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32


@pytest.fixture(autouse=True)
def _ticking_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """Give each saved file its own second, so newest-first follows the save order."""
    ticks = itertools.count(now_epoch())
    monkeypatch.setattr(file_store_module, "now_epoch", lambda: next(ticks))
    monkeypatch.setattr(file_lifecycle, "now_epoch", lambda: next(ticks))


@pytest_asyncio.fixture
async def board(runtime_init: None, db_uri: str, tmp_path: Path) -> AsyncIterator[Any]:
    """A client, the app and Alice's project with Factory on."""
    app, _provider = _app(db_uri, tmp_path, "factory")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        yield client, app, await _project(client, db_uri)
    app.state.factory.close()


def _blobs(app: FastAPI) -> LocalArtifactStore:
    store = app.state.factory.artifact_store
    assert isinstance(store, LocalArtifactStore)
    return store


async def _upload(
    client: httpx.AsyncClient,
    url: str,
    name: str = "notes.md",
    content: bytes = b"# Notes",
    content_type: str = "text/markdown",
    headers: dict[str, str] = AS_ALICE,
    **fields: str,
) -> httpx.Response:
    return await client.post(
        url, files={"file": (name, content, content_type)}, data=fields, headers=headers
    )


def _created(response: httpx.Response) -> Any:
    assert response.status_code == 201, response.text
    return response.json()


def _ok(response: httpx.Response) -> Any:
    assert response.status_code == 200, response.text
    return response.json()


async def test_saturated_upload_retains_recoverable_failed_compensation(
    board: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Critical property: saturated upload retains recoverable failed compensation."""
    client, app, project_id = board
    lifecycle = app.state.factory.file_lifecycle
    artifacts = _blobs(app)
    held = 0
    while lifecycle._publications.acquire(blocking=False):
        held += 1

    def fail_delete(_key: str) -> None:
        raise OSError("Storage unavailable")

    try:
        with monkeypatch.context() as failure:
            failure.setattr(artifacts, "delete", fail_delete)
            result = await _upload(client, f"/v1/projects/{project_id}/files")
            assert result.status_code == 409 and "Too many file uploads" in result.text
        assert lifecycle._page(project_id, "active", limit=1) == []
        assert lifecycle._page(project_id, "pending", limit=1) == []
        retained = lifecycle._page(project_id, "deleting", limit=2)
        assert len(retained) == 1
        assert not artifacts.exists(retained[0])
    finally:
        for _ in range(held):
            lifecycle._publications.release()
    lifecycle.recover(project_id, artifacts)
    assert app.state.factory.file_store.get(retained[0]) is None
    assert not artifacts.exists(retained[0])


async def test_project_files_upload_list_get_and_delete(board: Any, db_uri: str) -> None:
    """Critical journey: upload, list, read and delete preserve metadata and bytes."""
    client, app, project_id = board
    url = f"/v1/projects/{project_id}/files"
    notes = _created(await _upload(client, url, title="Release notes", description="Draft"))
    assert (notes["kind"], notes["title"], notes["description"]) == (
        "upload",
        "Release notes",
        "Draft",
    )
    assert (notes["user_id"], notes["session_id"], notes["ticket_id"]) == (ALICE, None, None)
    shot = _created(await _upload(client, url, "../screens/shot.png", PNG, "image/png"))
    assert shot["filename"] == "shot.png" and shot["content_type"] == "image/png"
    agent = _created(
        await _upload(client, url, "log.txt", b"ok", "", headers=_from_agent(db_uri, ALICE))
    )
    assert agent["kind"] == "artifact" and agent["session_id"] is not None

    listed = _ok(await client.get(url, headers=AS_ALICE))
    assert [item["id"] for item in listed["data"]] == [agent["id"], shot["id"], notes["id"]]
    assert listed["object"] == "list" and listed["next_cursor"] is None
    first = _ok(await client.get(url, params={"limit": 2}, headers=AS_ALICE))
    rest = _ok(
        await client.get(url, params={"limit": 2, "after": first["next_cursor"]}, headers=AS_ALICE)
    )
    assert [item["id"] for item in first["data"] + rest["data"]] == [
        item["id"] for item in listed["data"]
    ]
    assert rest["next_cursor"] is None
    # Kind and since filter the bounded page in the app.
    uploads = _ok(await client.get(url, params={"kind": "upload", "limit": 2}, headers=AS_ALICE))
    assert [item["id"] for item in uploads["data"]] == [shot["id"]]
    assert uploads["next_cursor"] == first["next_cursor"]
    cutoff = agent["created_at"]
    filtered = _ok(await client.get(url, params={"since": cutoff, "limit": 2}, headers=AS_ALICE))
    assert [item["id"] for item in filtered["data"]] == [agent["id"]]
    assert filtered["next_cursor"] is None
    later = notes["created_at"] + 3600
    assert _ok(await client.get(url, params={"since": later}, headers=AS_ALICE)) == {
        "object": "list",
        "data": [],
        "next_cursor": None,
    }
    malformed = await client.get(url, params={"after": "not-a-cursor"}, headers=AS_ALICE)
    assert malformed.status_code == 400

    assert _ok(await client.get(f"{url}/{notes['id']}", headers=AS_ALICE)) == notes
    content = await client.get(notes["url"], headers=AS_ALICE)
    assert content.status_code == 200 and content.content == b"# Notes"
    assert content.headers["content-disposition"].startswith("attachment;")
    assert content.headers["x-content-type-options"] == "nosniff"
    assert content.headers["content-security-policy"] == "sandbox"
    cached = await client.get(
        notes["url"], headers={**AS_ALICE, "If-None-Match": content.headers["etag"]}
    )
    assert cached.status_code == 304

    deleted = _ok(await client.delete(f"{url}/{notes['id']}", headers=AS_ALICE))
    assert deleted == {"id": notes["id"], "object": "factory.file.deleted", "deleted": True}
    assert not _blobs(app).exists(notes["id"])
    for gone in (f"{url}/{notes['id']}", notes["url"]):
        assert (await client.get(gone, headers=AS_ALICE)).status_code == 404
    assert (await client.delete(f"{url}/{notes['id']}", headers=AS_ALICE)).status_code == 404


async def test_uploads_take_the_session_attachment_types_and_limits(
    board: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Critical property: uploads take the session attachment types and limits."""
    client, _app, project_id = board
    url = f"/v1/projects/{project_id}/files"
    archive = await _upload(client, url, "build.zip", b"PK", "application/zip")
    assert archive.status_code == 400 and "images, PDFs or text" in archive.text
    for name, content_type in [
        ("clip.mp4", "video/mp4"),
        ("clip.webm", "video/webm"),
        ("clip.mov", "video/quicktime"),
        ("clip.ogv", "video/ogg"),
        ("clip.m4v", "video/x-m4v"),
    ]:
        clip = _created(await _upload(client, url, name, b"video", content_type))
        content = await client.get(clip["url"], headers=AS_ALICE)
        assert content.status_code == 200 and content.content == b"video"
        assert content.headers["content-disposition"].startswith("attachment;")
        assert content.headers["x-content-type-options"] == "nosniff"
        assert content.headers["content-security-policy"] == "sandbox"
        assert (await client.get(clip["url"], headers=AS_BOB)).status_code == 404
        assert (
            await _upload(client, url, name, b"video", content_type, headers=AS_BOB)
        ).status_code in (403, 404)
        assert (await client.delete(f"{url}/{clip['id']}", headers=AS_ALICE)).status_code == 200
    for declared in ("video/x-unknown", "application/zip"):
        assert (await _upload(client, url, "clip.mp4", b"video", declared)).status_code == 400
    long_type = await _upload(client, url, content_type="text/" + "x" * 252)
    assert long_type.status_code == 400 and "Content type" in long_type.text
    assert (await _upload(client, url, "empty.txt", b"", "text/plain")).status_code == 400
    missing = await client.post(url, data={"title": "No file"}, headers=AS_ALICE)
    assert missing.status_code == 400
    malformed = await client.post(
        url,
        content=b"invalid boundary\r\n",
        headers={**AS_ALICE, "Content-Type": "multipart/form-data; boundary=test"},
    )
    assert malformed.status_code == 400 and "Malformed multipart" in malformed.text
    long_boundary = await client.post(
        url,
        content=b"",
        headers={**AS_ALICE, "Content-Type": "multipart/form-data; boundary=" + "x" * 257},
    )
    assert long_boundary.status_code == 400 and "Malformed multipart" in long_boundary.text
    too_many_files = await client.post(
        url,
        files=[("file", ("a.txt", b"a")), ("file", ("b.txt", b"b"))],
        headers=AS_ALICE,
    )
    assert too_many_files.status_code == 400
    oversized_metadata = await _upload(client, url, description="😀" * files.DESCRIPTION_MAX_CHARS)
    assert (
        oversized_metadata.status_code == 400 and "too large to store" in oversized_metadata.text
    )
    monkeypatch.setattr(files, "attachment_upload_limit", lambda _content_type: 4)
    assert (await _upload(client, url, "big.txt", b"12345", "text/plain")).status_code == 413
    monkeypatch.setattr(files, "MAX_ATTACHMENT_UPLOAD_BYTES", 4)
    assert (await _upload(client, url, "big.mp4", b"12345", "video/mp4")).status_code == 413
    # A cross-site page can't post a file, since multipart skips the JSON guard.
    foreign = {**AS_ALICE, "Origin": "https://attacker.example.com"}
    assert (await _upload(client, url, headers=foreign)).status_code == 403
    assert _ok(await client.get(url, headers=AS_ALICE))["data"] == []


async def test_ticket_attachments_come_from_the_tickets_output_events(
    board: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Critical property: ticket attachments come from the ticket’s output events."""
    client, app, project_id = board
    tickets_url = f"/v1/projects/{project_id}/tickets"
    ticket = _ok(await client.post(tickets_url, json={"title": "Fix the login"}, headers=AS_ALICE))
    other = _ok(await client.post(tickets_url, json={"title": "Slow page"}, headers=AS_ALICE))
    changes: list[runtime_module.TicketActivityChange] = []
    app.state.factory.on_ticket_events(changes.append)
    ticks = itertools.count(now_epoch())
    monkeypatch.setattr(ticket_store_module, "now_epoch", lambda: next(ticks))
    attachments = f"{tickets_url}/{ticket['id']}/attachments"
    private = {
        ticket_store_module.HANDOFF_PAYLOAD_KEY: {"pending": ["a" * 32]},
        ticket_store_module.BATCH_PAYLOAD_KEY: {
            "session_id": "a" * 32,
            "members": [[ticket["id"], "b" * 32], [other["id"], "c" * 32]],
            "text": "Private delivery snapshots from both tickets",
        },
    }
    append_event = app.state.factory.tickets.append_event

    def append_with_private_metadata(*args: Any, **kwargs: Any) -> Any:
        return append_event(*args, **{**kwargs, "payload": {**kwargs["payload"], **private}})

    # Seed a future worker's payload through the real store, without enabling its writes.
    with monkeypatch.context() as future_worker:
        future_worker.setattr(
            app.state.factory.tickets, "append_event", append_with_private_metadata
        )
        first = _created(await _upload(client, attachments, "trace.txt", b"trace", "text/plain"))
        second = _created(
            await _upload(client, attachments, "shot.png", PNG, "image/png", title="Bug")
        )
        _created(await _upload(client, f"{tickets_url}/{other['id']}/attachments"))
    assert first["ticket_id"] == second["ticket_id"] == ticket["id"]

    events = _ok(await client.get(f"{tickets_url}/{ticket['id']}/events", headers=AS_ALICE))
    outputs = [event for event in events["data"] if event["kind"] == "output"]
    assert [event["payload"]["file_id"] for event in outputs] == [first["id"], second["id"]]
    assert [
        (change.project_id, change.position)
        for change in changes
        if change.ticket_id == ticket["id"]
    ] == [(project_id, event["position"]) for event in outputs]
    assert outputs[1]["payload"] == {
        "ticket_owner_id": ALICE,
        "type": "file",
        "file_id": second["id"],
        "filename": "shot.png",
        "title": "Bug",
        "description": "",
        "kind": "upload",
        "content_type": "image/png",
    }
    listed = _ok(await client.get(attachments, headers=AS_ALICE))
    assert [item["file"]["id"] for item in listed["data"]] == [second["id"], first["id"]]
    assert listed["data"][0]["user_id"] == ALICE
    assert all(not private.keys() & event["payload"].keys() for event in outputs)
    assert [item["output"] for item in listed["data"]] == [
        event["payload"] for event in reversed(outputs)
    ]
    stored = app.state.factory.tickets.list_events(project_id, ticket["id"]).items
    assert all(
        all(event.payload[key] == value for key, value in private.items())
        for event in stored
        if event.kind == "output"
    )
    with recorded_statements(db_uri) as statements:
        filtered = _ok(
            await client.get(attachments, params={"kind": "artifact"}, headers=AS_ALICE)
        )
    assert filtered["data"] == []
    assert not any("FROM files" in statement for statement in statements)
    paged = _ok(await client.get(attachments, params={"limit": 1}, headers=AS_ALICE))
    after = _ok(
        await client.get(
            attachments, params={"limit": 1, "after": paged["next_cursor"]}, headers=AS_ALICE
        )
    )
    assert [item["file"]["id"] for item in paged["data"] + after["data"]] == [
        second["id"],
        first["id"],
    ]
    cutoff = outputs[1]["created_at"]
    assert outputs[0]["created_at"] < cutoff
    recent = _ok(
        await client.get(attachments, params={"since": cutoff, "limit": 1}, headers=AS_ALICE)
    )
    assert [item["file"]["id"] for item in recent["data"]] == [second["id"]]
    assert recent["next_cursor"] == paged["next_cursor"]
    older = _ok(
        await client.get(
            attachments,
            params={"since": cutoff, "limit": 1, "after": recent["next_cursor"]},
            headers=AS_ALICE,
        )
    )
    assert older["data"] == [] and older["next_cursor"] is None
    # The attachments are project files too, and a removed one stays in the activity.
    project_files = _ok(await client.get(f"/v1/projects/{project_id}/files", headers=AS_ALICE))
    assert {second["id"], first["id"]} <= {item["id"] for item in project_files["data"]}
    _ok(await client.delete(f"/v1/projects/{project_id}/files/{first['id']}", headers=AS_ALICE))
    listed = _ok(await client.get(attachments, headers=AS_ALICE))
    assert [item["output"]["file_id"] for item in listed["data"]] == [second["id"], first["id"]]
    assert listed["data"][1]["file"] is None

    missing = f"{tickets_url}/{'0' * 32}/attachments"
    assert (await _upload(client, missing)).status_code == 404
    assert (await client.get(missing, headers=AS_ALICE)).status_code == 404

    failed_files: list[str] = []

    def fail_output(*_args: Any, **kwargs: Any) -> None:
        failed_files.append(kwargs["payload"]["file_id"])
        raise TicketStoreError("Output unavailable")

    monkeypatch.setattr(app.state.factory.tickets, "append_event", fail_output)
    failed = await _upload(client, attachments)
    assert failed.status_code == 400 and "Output unavailable" in failed.text
    [file_id] = failed_files
    assert app.state.factory.file_store.get(file_id) is None
    assert not _blobs(app).exists(file_id)

    def fail_cleanup(_key: str) -> None:
        raise OSError("Cleanup unavailable")

    with monkeypatch.context() as cleanup_failure:
        cleanup_failure.setattr(_blobs(app), "delete", fail_cleanup)
        assert (await _upload(client, attachments)).status_code == 400
    retry_id = failed_files[-1]
    retained = app.state.factory.file_store.get(retry_id)
    assert retained is not None and retained.session_id == file_lifecycle.scope(
        project_id, "deleting"
    )
    assert _blobs(app).exists(retry_id)
    _created(await _upload(client, f"/v1/projects/{project_id}/files"))
    assert app.state.factory.file_store.get(retry_id) is None
    assert not _blobs(app).exists(retry_id)


async def test_a_core_file_route_cannot_read_a_scope_file(board: Any, db_uri: str) -> None:
    """Critical property: a core file route cannot read a scope file."""
    client, _app, project_id = board
    saved = _created(await _upload(client, f"/v1/projects/{project_id}/files"))
    scope = files.files_scope(project_id)
    stored = SqlAlchemyFileStore(db_uri).get(saved["id"])
    assert stored is not None and stored.session_id == scope
    own_session = _seed_session(db_uri, ALICE)
    for session_id in (scope, own_session):
        base = f"/v1/sessions/{session_id}/resources/files"
        listed = await client.get(base, headers=AS_ALICE)
        assert listed.status_code == 404 or saved["id"] not in listed.text
        for path in (f"{base}/{saved['id']}", f"{base}/{saved['id']}/content"):
            response = await client.get(path, headers=AS_ALICE)
            assert response.status_code == 404, path
        deleted = await client.delete(f"{base}/{saved['id']}", headers=AS_ALICE)
        assert deleted.status_code == 404
    assert (await client.get(saved["url"], headers=AS_ALICE)).status_code == 200


async def test_a_viewer_reads_files_and_only_editors_change_them(
    board: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Critical property: a viewer reads files and only editors change them."""
    client, app, project_id = board
    monkeypatch.setattr(app.state.factory, "_enabled_for", lambda owner: owner == ALICE)
    url = f"/v1/projects/{project_id}/files"
    ticket = _ok(
        await client.post(
            f"/v1/projects/{project_id}/tickets", json={"title": "Plan"}, headers=AS_ALICE
        )
    )
    attachments = f"/v1/projects/{project_id}/tickets/{ticket['id']}/attachments"
    upload = _created(await _upload(client, url))
    _share(db_uri, project_id, LEVEL_READ)
    for read in (url, f"{url}/{upload['id']}", upload["url"], attachments):
        assert (await client.get(read, headers=AS_BOB)).status_code == 200, read
    for target in (url, attachments):
        assert (await _upload(client, target, headers=AS_BOB)).status_code == 403
    assert (await client.delete(f"{url}/{upload['id']}", headers=AS_BOB)).status_code == 403

    _share(db_uri, project_id, LEVEL_EDIT)
    bobs = _created(await _upload(client, attachments, headers=AS_BOB))
    assert bobs["user_id"] == BOB
    # An Editor's agent saves artifacts and deletes only files agents saved.
    agent = _from_agent(db_uri, BOB)
    artifact = _created(await _upload(client, url, headers=agent))
    refused = await client.delete(f"{url}/{upload['id']}", headers=agent)
    assert refused.status_code == 403 and "agents saved" in refused.text
    _ok(await client.delete(f"{url}/{artifact['id']}", headers=agent))
    _ok(await client.delete(f"{url}/{upload['id']}", headers=AS_BOB))
    # Another project's file isn't in this one's scope.
    other = await _project(client, db_uri)
    elsewhere = _created(await _upload(client, f"/v1/projects/{other}/files"))
    assert (await client.get(f"{url}/{elsewhere['id']}", headers=AS_ALICE)).status_code == 404


@pytest.mark.parametrize("disabled", [None, "flag", "opt-in"])
async def test_project_delete_removes_its_files_in_batches(
    board: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch, disabled: str | None
) -> None:
    """Critical property: project delete removes its files in batches."""
    client, app, project_id = board
    url = f"/v1/projects/{project_id}/files"
    saved = [_created(await _upload(client, url, f"note{index}.md")) for index in range(3)]
    kept = _created(await _upload(client, f"/v1/projects/{await _project(client, db_uri)}/files"))
    ticket = _ok(
        await client.post(
            f"/v1/projects/{project_id}/tickets",
            json={"title": "Keep history until files are gone"},
            headers=AS_ALICE,
        )
    )
    if disabled == "flag":
        monkeypatch.setattr(app.state.factory, "_enabled_for", lambda _owner: False)
    elif disabled == "opt-in":
        app.state.factory.settings.update(
            project_id, actor_user_id=ALICE, changes={"enabled": False}
        )
    monkeypatch.setattr(files, "FILE_DELETE_BATCH", 1)
    monkeypatch.setattr(runtime_module, "PROJECT_DELETE_MAX_BATCHES", 2)
    file_store = SqlAlchemyFileStore(db_uri)
    before = app.state.factory.project(project_id).config
    with recorded_statements(db_uri) as blocked_statements:
        blocked = await client.delete(f"/v1/projects/{project_id}", headers=AS_ALICE)
    assert blocked.status_code == 409 and "tickets first" in blocked.text
    assert app.state.factory.tickets.get_ticket(project_id, ticket["id"]) is not None
    assert app.state.factory.project(project_id).config == before
    assert all(file_store.get(item["id"]) and _blobs(app).exists(item["id"]) for item in saved)
    assert not any("FROM files" in statement for statement in blocked_statements)
    cleared = _ok(
        await client.post(f"/v1/projects/{project_id}/tickets:delete-all", headers=AS_ALICE)
    )
    assert cleared["remaining"] == 0
    with recorded_statements(db_uri) as statements:
        retry = await client.delete(f"/v1/projects/{project_id}", headers=AS_ALICE)
    assert retry.status_code == 409, retry.text
    assert app.state.factory.project(project_id) is not None
    remaining = [item for item in saved if file_store.get(item["id"]) is not None]
    assert len(remaining) == 1 and not _blobs(app).exists(saved[0]["id"])
    # Two batches inspect three scopes, then the active-scope emptiness check stops.
    scans = [statement for statement in statements if "FROM files" in statement]
    scans = [statement for statement in scans if "ORDER BY files.created_at" in statement]
    assert len(scans) == 7 and all("files.session_id = " in statement for statement in scans)

    _ok(await client.delete(f"/v1/projects/{project_id}", headers=AS_ALICE))
    for item in saved:
        assert file_store.get(item["id"]) is None and not _blobs(app).exists(item["id"])
    assert file_store.get(kept["id"]) is not None and _blobs(app).exists(kept["id"])


async def test_project_delete_cleans_committed_batches_after_a_later_failure(
    board: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Critical property: project delete cleans committed batches after a later failure."""
    client, app, project_id = board
    saved = [
        _created(await _upload(client, f"/v1/projects/{project_id}/files", f"note{index}.md"))
        for index in range(2)
    ]
    file_store = app.state.factory.file_store
    lifecycle = app.state.factory.file_lifecycle
    original_delete = lifecycle.queue_delete
    calls = 0

    def fail_second_batch(project_id: str, file_id: str, **kwargs: Any) -> bool:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("batch unavailable")
        return original_delete(project_id, file_id, **kwargs)

    monkeypatch.setattr(files, "FILE_DELETE_BATCH", 1)
    with monkeypatch.context() as failure:
        failure.setattr(lifecycle, "queue_delete", fail_second_batch)
        assert not files.delete_project_files(app.state.factory, project_id, max_batches=3)
    assert file_store.get(saved[0]["id"]) is None
    assert not _blobs(app).exists(saved[0]["id"])
    assert file_store.get(saved[1]["id"]) is not None
    assert _blobs(app).exists(saved[1]["id"])
    assert files.delete_project_files(app.state.factory, project_id, max_batches=3)
    assert not _blobs(app).exists(saved[1]["id"])


async def test_ticket_delete_removes_the_files_in_its_outputs(board: Any, db_uri: str) -> None:
    """Critical property: ticket delete removes the files in its outputs."""
    client, app, project_id = board
    tickets_url = f"/v1/projects/{project_id}/tickets"
    doomed = _ok(await client.post(tickets_url, json={"title": "Old"}, headers=AS_ALICE))
    kept = _ok(await client.post(tickets_url, json={"title": "New"}, headers=AS_ALICE))
    attached = [
        _created(await _upload(client, f"{tickets_url}/{doomed['id']}/attachments", f"a{n}.md"))
        for n in range(2)
    ]
    others = [
        _created(await _upload(client, f"{tickets_url}/{kept['id']}/attachments")),
        _created(await _upload(client, f"/v1/projects/{project_id}/files")),
    ]
    factory = app.state.factory
    assert factory.delete_ticket(project_id, doomed["id"]) is True
    file_store = SqlAlchemyFileStore(db_uri)
    for item in attached:
        assert file_store.get(item["id"]) is None and not _blobs(app).exists(item["id"])
    for item in others:
        assert file_store.get(item["id"]) is not None and _blobs(app).exists(item["id"])
    assert factory.tickets.get_ticket(project_id, doomed["id"]) is None
    assert factory.delete_ticket(project_id, doomed["id"]) is False


@pytest.mark.parametrize("target", ["file", "project"])
async def test_failed_blob_cleanup_returns_conflict_and_delete_retries(
    board: Any, monkeypatch: pytest.MonkeyPatch, target: str
) -> None:
    """Critical property: failed blob cleanup returns conflict and delete retries."""
    client, app, project_id = board
    file_url = f"/v1/projects/{project_id}/files"
    saved = _created(await _upload(client, file_url))
    delete_url = f"{file_url}/{saved['id']}" if target == "file" else f"/v1/projects/{project_id}"

    def fail_delete(_key: str) -> None:
        raise OSError("Storage unavailable")

    with monkeypatch.context() as failure:
        failure.setattr(_blobs(app), "delete", fail_delete)
        result = await client.delete(delete_url, headers=AS_ALICE)
        assert result.status_code == 409, result.text
    row = app.state.factory.file_store.get(saved["id"])
    assert row is not None and row.session_id == file_lifecycle.scope(project_id, "deleting")
    assert _blobs(app).exists(saved["id"])
    assert (await client.get(f"{file_url}/{saved['id']}", headers=AS_ALICE)).status_code == 404
    _ok(await client.delete(delete_url, headers=AS_ALICE))
    assert app.state.factory.file_store.get(saved["id"]) is None
    assert not _blobs(app).exists(saved["id"])


@pytest.mark.parametrize(
    ("missing", "older_store"),
    [(False, None), (False, "configured"), (False, "project"), (True, None), (True, "project")],
)
async def test_unsupported_file_storage_only_allows_empty_project_deletion(
    board: Any, tmp_path: Path, older_store: str | None, missing: bool
) -> None:
    """Critical property: unsupported file storage only allows empty project deletion."""
    client, app, project_id = board
    separate = SqlAlchemyFileStore(f"sqlite:///{tmp_path / 'separate-files.db'}")
    original = app.state.factory.file_store
    _created(
        await client.post(
            f"/v1/projects/{project_id}/files/folders",
            json={"path": "old"},
            headers=AS_ALICE,
        )
    )
    app.state.factory.file_store = None if missing else separate
    old_files = original if missing or older_store == "project" else separate
    if older_store:
        old_files.create("old.txt", 1, session_id=files.files_scope(project_id))
    upload = await _upload(client, f"/v1/projects/{project_id}/files")
    assert upload.status_code == 400 and "doesn't keep project files" in upload.text
    result = await client.delete(f"/v1/projects/{project_id}", headers=AS_ALICE)
    assert result.status_code == (409 if older_store else 200), result.text
    if older_store:
        assert old_files.list(session_id=files.files_scope(project_id), limit=1).data
        assert original.list(file_folders.folders_scope(project_id)).data
        assert (
            await client.get(f"/v1/projects/{project_id}", headers=AS_ALICE)
        ).status_code == 200
    else:
        assert original.list(file_folders.folders_scope(project_id)).data == []


@pytest.mark.parametrize("missing", ["file_store", "artifact_store"])
async def test_missing_storage_retains_project_with_existing_files(
    board: Any, missing: str
) -> None:
    """Critical property: missing storage retains project with existing files."""
    client, app, project_id = board
    saved = _created(await _upload(client, f"/v1/projects/{project_id}/files"))
    factory = app.state.factory
    original = getattr(factory, missing)
    setattr(factory, missing, None)
    refused = await client.delete(
        f"/v1/projects/{project_id}/files/{saved['id']}", headers=AS_ALICE
    )
    assert refused.status_code == 400, refused.text
    assert "doesn't keep project files" in refused.text
    result = await client.delete(f"/v1/projects/{project_id}", headers=AS_ALICE)
    assert result.status_code == 409, result.text
    assert factory.project(project_id).config["factory"][file_lifecycle.FILES_DELETING] is True
    setattr(factory, missing, original)
    assert factory.file_store.get(saved["id"]) is not None
    _ok(await client.delete(f"/v1/projects/{project_id}", headers=AS_ALICE))
    assert not _blobs(app).exists(saved["id"])


@pytest.mark.parametrize("boundary", ["factory", "project"])
async def test_disabled_file_access_refuses_without_queries(
    board: Any, db_uri: str, tmp_path: Path, boundary: str
) -> None:
    """Both access resolvers refuse disabled Factory before issuing a database query."""
    from fastapi import Request

    from omnigent.errors import ErrorCode, OmnigentError
    from omnigent.factory.access import factory_for, project_access
    from tests.server.test_project_access_provider import ALICE

    _, _, project_id = board
    app, _ = _app(db_uri, tmp_path / "gate", "")
    factory = app.state.factory
    try:
        with recorded_statements(db_uri) as statements:
            with pytest.raises(OmnigentError) as refused:
                if boundary == "factory":
                    factory_for(Request({"type": "http", "app": app}), ALICE)
                else:
                    project_access(factory, project_id, ALICE)
            assert refused.value.code == ErrorCode.NOT_FOUND
        assert not statements
    finally:
        factory.close()


async def test_saved_links_share_scoped_listing_folders_and_ticket_lifecycle(
    board: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Critical journey: blobless links retain file permissions, provenance and cleanup."""
    client, app, project_id = board
    url = f"/v1/projects/{project_id}/files"
    tickets_url = f"/v1/projects/{project_id}/tickets"
    ticket = _ok(await client.post(tickets_url, json={"title": "Design"}, headers=AS_ALICE))
    fields = {
        "title": "Design document",
        "link_url": "https://EXAMPLE.com/doc?q=1#plan",
        "description": "Working draft",
        "folder": "design",
        "ticket_id": ticket["id"],
    }

    def no_blob_io(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("A saved link must not read, write or delete blob bytes")

    artifacts = _blobs(app)
    for operation in ("get", "put", "delete"):
        monkeypatch.setattr(artifacts, operation, no_blob_io)
    saved = _created(await client.post(url + "/links", json=fields, headers=AS_ALICE))
    assert (saved["type"], saved["kind"], saved["bytes"]) == ("link", "upload", 0)
    assert saved["link_url"] == "https://example.com/doc?q=1#plan"
    assert saved["folder"] == "design" and saved["ticket_id"] == ticket["id"]
    assert _ok(await client.get(f"{url}/{saved['id']}", headers=AS_ALICE)) == saved
    # Even cache validation must not pretend a link has downloadable bytes.
    assert (
        await client.get(saved["url"], headers={**AS_ALICE, "If-None-Match": "*"})
    ).status_code == 400
    attachments = f"{tickets_url}/{ticket['id']}/attachments"
    [entry] = _ok(await client.get(attachments, headers=AS_ALICE))["data"]
    assert entry["file"] == saved and entry["output"]["file_id"] == saved["id"]
    assert "link_url" not in entry["output"]
    agent_headers = _from_agent(db_uri, ALICE)
    edit = {"title": "Final design", "link_url": "https://example.com/final"}
    for method, path, body in (
        ("PATCH", f"{url}/{saved['id']}/link", edit),
        ("PATCH", f"{url}/{saved['id']}", {"folder": "other"}),
        ("DELETE", f"{url}/{saved['id']}", None),
    ):
        assert (
            await client.request(method, path, json=body, headers=agent_headers)
        ).status_code == 403
    updated = _ok(await client.patch(f"{url}/{saved['id']}/link", json=edit, headers=AS_ALICE))
    assert updated["title"] == "Final design" and updated["description"] == ""
    assert updated["kind"] == "upload" and updated["ticket_id"] == ticket["id"]
    moved = _ok(
        await client.patch(f"{url}/{saved['id']}", json={"folder": "archive"}, headers=AS_ALICE)
    )
    assert moved["folder"] == "archive" and moved["link_url"] == edit["link_url"]
    [entry] = _ok(await client.get(attachments, headers=AS_ALICE))["data"]
    assert entry["file"]["link_url"] == edit["link_url"]
    assert "link_url" not in entry["output"]
    agent_link = _created(
        await client.post(
            url + "/links", json={**fields, "ticket_id": None}, headers=agent_headers
        )
    )
    assert agent_link["kind"] == "artifact" and agent_link["session_id"] is not None
    first = _ok(await client.get(url, params={"limit": 1}, headers=AS_ALICE))
    rest = _ok(
        await client.get(url, params={"limit": 1, "after": first["next_cursor"]}, headers=AS_ALICE)
    )
    assert [item["id"] for item in first["data"] + rest["data"]] == [agent_link["id"], saved["id"]]
    _ok(await client.patch(f"{url}/{agent_link['id']}/link", json=edit, headers=agent_headers))
    _ok(await client.delete(f"{url}/{agent_link['id']}", headers=agent_headers))
    _share(db_uri, project_id, LEVEL_READ)
    assert (await client.get(f"{url}/{saved['id']}", headers=AS_BOB)).status_code == 200
    assert (await client.post(url + "/links", json=fields, headers=AS_BOB)).status_code == 403
    assert (
        await client.patch(f"{url}/{saved['id']}/link", json=edit, headers=AS_BOB)
    ).status_code == 403
    assert (await client.delete(f"{url}/{saved['id']}", headers=AS_BOB)).status_code == 403
    # Output history survives link deletion without retaining its previous destination.
    _ok(await client.delete(f"{url}/{saved['id']}", headers=AS_ALICE))
    [entry] = _ok(await client.get(attachments, headers=AS_ALICE))["data"]
    assert entry["file"] is None and "link_url" not in entry["output"]
    # Ticket deletion uses its output events and the coordinated blobless cleanup.
    saved = _created(await client.post(url + "/links", json=fields, headers=AS_ALICE))
    assert app.state.factory.delete_ticket(project_id, ticket["id"]) is True
    assert app.state.factory.file_store.get(saved["id"]) is None


async def test_saved_link_validation_and_failed_attachment_leave_no_file(
    board: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Critical data safety: invalid metadata and failed output publication leave no link."""
    client, app, project_id = board
    url = f"/v1/projects/{project_id}/files"
    fields = {"title": "Document", "link_url": "https://example.com/doc"}
    for invalid in (
        {"title": " "},
        {"link_url": "javascript:alert(1)"},
        {"description": "😀" * files.DESCRIPTION_MAX_CHARS},
        {"ticket_id": "0" * 32},
    ):
        assert (
            await client.post(url + "/links", json={**fields, **invalid}, headers=AS_ALICE)
        ).status_code in (400, 404)
    ticket = _ok(
        await client.post(
            f"/v1/projects/{project_id}/tickets", json={"title": "Draft"}, headers=AS_ALICE
        )
    )

    def full(*_args: Any, **_kwargs: Any) -> Any:
        raise ticket_store_module.TicketEventCapError("Activity is full")

    monkeypatch.setattr(app.state.factory.tickets, "append_event", full)
    failed = await client.post(
        url + "/links", json={**fields, "ticket_id": ticket["id"]}, headers=AS_ALICE
    )
    assert failed.status_code == 409
    assert _ok(await client.get(url, headers=AS_ALICE))["data"] == []
    saved = _created(await client.post(url + "/links", json=fields, headers=AS_ALICE))
    oversized = await client.patch(
        f"{url}/{saved['id']}/link",
        json={**fields, "description": "😀" * files.DESCRIPTION_MAX_CHARS},
        headers=AS_ALICE,
    )
    assert oversized.status_code == 400
    assert _ok(await client.get(f"{url}/{saved['id']}", headers=AS_ALICE))["description"] == ""


@pytest.mark.parametrize("kind", ["file", "link"])
async def test_replacement_save_keeps_identity_and_refuses_foreign_or_person_items(
    board: Any, db_uri: str, kind: str
) -> None:
    """A real route journey guards duplicate saves and authorization before storage."""
    client, app, project_id = board
    url = f"/v1/projects/{project_id}/files"
    agent = _from_agent(db_uri, ALICE)

    async def save(headers: dict[str, str], version: str, **fields: str) -> httpx.Response:
        if kind == "file":
            return await _upload(client, url, content=version.encode(), headers=headers, **fields)
        return await client.post(
            url + "/links",
            headers=headers,
            json={"title": version, "link_url": f"https://example.com/{version}", **fields},
        )

    person = _created(await save(AS_ALICE, "person"))
    original = _created(await save(agent, "first", folder="reports", description="Keep this note"))
    store = app.state.factory.file_store
    before = store.get(original["id"])
    if kind == "file":
        # A stable replacement URL must revalidate cached downloads, even before its first edit.
        downloaded = await client.get(original["url"], headers=AS_ALICE)
        assert downloaded.status_code == 200, downloaded.text
        assert downloaded.content == b"first"
        old_etag = downloaded.headers["etag"]
        assert downloaded.headers["cache-control"] == "private, no-cache"
    for _ in range(2):
        replaced = _created(await save(agent, "revised", replace_id=original["id"]))
        assert replaced["id"] == original["id"] and replaced["url"] == original["url"]
        assert replaced["folder"] == "reports"
        assert replaced["description"] == "Keep this note"
        assert replaced["session_id"] == original["session_id"]
    if kind == "file":
        response = await client.get(
            original["url"], headers={**AS_ALICE, "If-None-Match": old_etag}
        )
        assert response.status_code == 200, response.text
        assert response.content == b"revised"
        assert response.headers["etag"] != old_etag
        assert response.headers["cache-control"] == "private, no-cache"
        cached = await client.get(
            original["url"], headers={**AS_ALICE, "If-None-Match": response.headers["etag"]}
        )
        assert cached.status_code == 304, cached.text
        assert cached.headers["etag"] == response.headers["etag"]
        assert cached.headers["cache-control"] == response.headers["cache-control"]
        assert not _blobs(app).exists(before.blob_key or before.id)
    else:
        assert replaced["link_url"] == "https://example.com/revised"

    # Project membership alone never authorizes an agent to overwrite a person's upload.
    refused = await save(agent, "refused", replace_id=person["id"])
    assert refused.status_code == 403, refused.text
    other_project = await _project(client, db_uri)
    foreign = _created(await _upload(client, f"/v1/projects/{other_project}/files"))
    refused = await save(agent, "refused", replace_id=foreign["id"])
    assert refused.status_code == 404, refused.text
    listed = _ok(await client.get(url, headers=AS_ALICE))["data"]
    assert {item["id"] for item in listed} == {original["id"], person["id"]}
    assert app.state.factory.file_lifecycle._page(project_id, "pending", limit=10) == []
    assert app.state.factory.file_lifecycle._page(project_id, "deleting", limit=10) == []


@pytest.mark.parametrize("window", ["before-get", "before-open"])
@pytest.mark.parametrize("replacements", [1, 2, 4], ids=["one-swap", "two-swaps", "busy"])
async def test_content_read_refreshes_metadata_when_replacement_removes_captured_blob(
    board: Any, monkeypatch: pytest.MonkeyPatch, replacements: int, window: str
) -> None:
    """A paused real-store read must survive replacement and return the current ETag."""
    import asyncio
    import threading

    client, app, project_id = board
    url = f"/v1/projects/{project_id}/files"
    original = _created(await _upload(client, url))
    blobs = _blobs(app)
    get = blobs.get
    from tests._helpers.polling import poll_until_async

    captured = [threading.Event() for _ in range(replacements)]
    resume = [threading.Event() for _ in range(replacements)]
    reads = 0

    def pause() -> None:
        nonlocal reads
        index = reads
        reads += 1
        if index < replacements:
            captured[index].set()
            assert resume[index].wait(10), "The replacement did not release the paused read"

    if window == "before-get":

        def pause_old_read(key: str) -> bytes:
            pause()
            return get(key)

        monkeypatch.setattr(blobs, "get", pause_old_read)
    else:
        # Exercise the real local store's existence-check/open race at the filesystem boundary.
        open_file = Path.open
        paused_paths = {blobs._resolve(original["id"])}

        def pause_open(path: Path, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
            if mode == "rb" and path in paused_paths:
                pause()
            return open_file(path, mode, *args, **kwargs)

        monkeypatch.setattr(Path, "open", pause_open)
    reading = asyncio.create_task(client.get(original["url"], headers=AS_ALICE))
    try:
        for index in range(replacements):
            await poll_until_async(
                lambda index=index: captured[index].is_set() or reading.done(), timeout_s=10
            )
            if reading.done():
                break
            _created(
                await _upload(
                    client,
                    url,
                    name="revised.txt",
                    content=f"Revised content {index}".encode(),
                    content_type="text/plain",
                    replace_id=original["id"],
                )
            )
            if window == "before-open":
                stored = app.state.factory.file_store.get(
                    original["id"], session_id=file_lifecycle.scope(project_id)
                )
                assert stored is not None
                paused_paths.add(blobs._resolve(stored.blob_key or stored.id))
            resume[index].set()
    finally:
        for event in resume:
            event.set()
        response = await asyncio.wait_for(reading, timeout=10)
    assert response.status_code == (503 if replacements == 4 else 200), response.text
    if replacements == 4:
        assert response.headers["retry-after"] == "1"
        response = await client.get(original["url"], headers=AS_ALICE)
        assert response.status_code == 200, response.text
    assert not blobs.exists(original["id"])
    assert response.content == f"Revised content {replacements - 1}".encode()
    assert "revised.txt" in response.headers["content-disposition"]
    current = await client.get(original["url"], headers=AS_ALICE)
    assert response.headers["etag"] == current.headers["etag"]
    cached = await client.get(
        original["url"], headers={**AS_ALICE, "If-None-Match": response.headers["etag"]}
    )
    assert cached.status_code == 304


@pytest.mark.parametrize("replacement", ["text-to-image", "small-to-oversized"])
async def test_file_view_rechecks_replacement_before_image_admission_and_read(
    board: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch, replacement: str
) -> None:
    """Replacement retries admit newly eligible images and skip oversized blobs."""
    import asyncio
    import base64
    import json
    import threading

    from omnigent.factory.tools import FactoryTools
    from omnigent.planes import image_admission
    from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
    from omnigent.runtime.content_resolver import IMAGE_UNCOMPRESSED_UPLOAD_BYTES
    from omnigent.runtime.mcp_tool_result import mcp_response_from_tool_result
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
    from tests._helpers.polling import poll_until_async
    from tests._image_fixtures import _TINY_PNG_BASE64

    client, app, project_id = board
    url = f"/v1/projects/{project_id}/files"
    image = base64.b64decode(_TINY_PNG_BASE64)
    was_text = replacement == "text-to-image"
    original = _created(
        await _upload(client, url)
        if was_text
        else await _upload(client, url, "small.png", image, "image/png")
    )
    headers = _from_agent(db_uri, ALICE)
    conversations = SqlAlchemyConversationStore(db_uri)
    session_id = headers[ORCHESTRATION_SOURCE_HEADER]
    assert conversations.set_conversation_project(session_id, project_id)
    source = conversations.get_conversation(session_id)
    assert source is not None
    blobs = _blobs(app)
    get = blobs.get
    captured, resume = threading.Event(), threading.Event()
    read_keys: list[str] = []

    def pause_old_read(key: str) -> bytes:
        read_keys.append(key)
        if key == original["id"]:
            captured.set()
            assert resume.wait(10), "The replacement did not release the paused read"
        return get(key)

    monkeypatch.setattr(blobs, "get", pause_old_read)
    # Leave a permit for the replacement upload while the original image read is paused.
    gate = asyncio.Semaphore(2)
    monkeypatch.setattr(image_admission, "_image_compression_gate", gate)
    reading = asyncio.create_task(
        FactoryTools(app.state.factory).call(
            source, "file_view", {"file_id": original["id"]}, {"run_as": ALICE}
        )
    )
    held = 0
    try:
        await poll_until_async(lambda: captured.is_set() or reading.done(), timeout_s=10)
        assert captured.is_set(), await reading if reading.done() else "read not captured"
        content = image if was_text else image + b"\0" * IMAGE_UNCOMPRESSED_UPLOAD_BYTES
        revised = _created(
            await _upload(
                client, url, "replacement.png", content, "image/png", replace_id=original["id"]
            )
        )
        current = app.state.factory.file_store.get(
            original["id"], session_id=file_lifecycle.scope(project_id)
        )
        assert current is not None
        assert current.blob_key and not blobs.exists(original["id"])
        while not gate.locked():
            await gate.acquire()
            held += 1
        resume.set()
        if was_text:
            await poll_until_async(lambda: bool(gate._waiters) or reading.done(), timeout_s=10)
            assert not reading.done(), "The replacement image bypassed admission"
            assert current.blob_key not in read_keys
        else:
            viewed = await asyncio.wait_for(asyncio.shield(reading), timeout=10)
            assert not viewed["isError"], viewed
            assert current.blob_key not in read_keys
    finally:
        resume.set()
        for _ in range(held):
            gate.release()
        viewed = await asyncio.wait_for(reading, timeout=10)
    assert not viewed["isError"], viewed
    output = viewed["result"]["output"]
    if was_text:
        native = mcp_response_from_tool_result(json.loads(output))
        blocks = native["content"]
        assert isinstance(blocks, list)
        assert blocks[1] == {"type": "image", "mimeType": "image/png", "data": _TINY_PNG_BASE64}
        assert "replacement.png" in blocks[0]["text"]
    else:
        assert revised["bytes"] > IMAGE_UNCOMPRESSED_UPLOAD_BYTES
        assert '"text": null' in output and "without their content" in output
        assert "replacement.png" in output


async def _attach(
    client: httpx.AsyncClient, url: str, name: str, content: bytes, content_type: str
) -> httpx.Response:
    return await _upload(client, url, name, content, content_type)


async def test_person_text_attachments_are_accepted(board: Any) -> None:
    """Critical property: people can attach Markdown and plain-text files to a ticket."""
    client, _app, project_id = board
    ticket = _ok(
        await client.post(
            f"/v1/projects/{project_id}/tickets", json={"title": "Long notes"}, headers=AS_ALICE
        )
    )
    attach = f"/v1/projects/{project_id}/tickets/{ticket['id']}/attachments"
    notes = _created(await _attach(client, attach, "notes.md", b"# Notes\n", "text/markdown"))
    assert notes["filename"] == "notes.md" and notes["content_type"] == "text/markdown"
    plain = _created(await _attach(client, attach, "log.txt", b"plain text", "text/plain"))
    assert plain["content_type"] == "text/plain"
    listed = _ok(await client.get(attach, headers=AS_ALICE))["data"]
    assert [entry["file"]["filename"] for entry in listed] == ["log.txt", "notes.md"]


async def test_html_and_svg_uploads_are_accepted_as_on_main(board: Any) -> None:
    """HTML and SVG uploads are accepted, as on main."""
    client, _app, project_id = board
    ticket = _ok(
        await client.post(
            f"/v1/projects/{project_id}/tickets", json={"title": "Long notes"}, headers=AS_ALICE
        )
    )
    attach = f"/v1/projects/{project_id}/tickets/{ticket['id']}/attachments"
    page = _created(await _attach(client, attach, "page.html", b"<p>Hi</p>", "text/html"))
    assert page["content_type"] == "text/html"
    icon = _created(await _attach(client, attach, "icon.svg", b"<svg/>", "image/svg+xml"))
    assert icon["content_type"] == "image/svg+xml"
    project_page = _created(
        await _upload(
            client, f"/v1/projects/{project_id}/files", "page.html", b"<p>Hi</p>", "text/html"
        )
    )
    assert project_page["content_type"] == "text/html"
