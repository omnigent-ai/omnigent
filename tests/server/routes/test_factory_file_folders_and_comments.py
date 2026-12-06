"""Folders and review comments on Factory project files: kept in file metadata, folder
placeholders and the core comments table under reserved scopes, read in bounded pages
and only through Factory's routes, at each route's level."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory import file_comments, file_folders, files, redaction
from omnigent.factory import runtime as runtime_module
from omnigent.factory.access import FactoryCaller
from omnigent.factory.ticket_store import TicketEventCapError
from omnigent.server.auth import LEVEL_EDIT, LEVEL_READ, UnifiedAuthProvider
from omnigent.server.routes.comments import create_comments_router
from omnigent.stores.comment_store.sqlalchemy_store import SqlAlchemyCommentStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests._helpers.statements import recorded_statements
from tests.server.routes.test_factory_file_routes import (  # noqa: F401
    _created,
    _ok,
    _ticking_clock,
    _upload,
    board,
)
from tests.server.routes.test_factory_routes import (
    AS_ALICE,
    AS_BOB,
    _from_agent,
    _project,
    _share,
)
from tests.server.test_project_access_provider import ALICE, BOB

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("by_agent", [False, True], ids=["human", "agent"])
@pytest.mark.parametrize("scan_fails", [False, True], ids=["scan", "scanner_failure"])
async def test_file_metadata_and_comments_scan_agent_text_before_storage(
    board: Any,  # noqa: F811
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    by_agent: bool,
    scan_fails: bool,
) -> None:
    """Critical security journey: agent text is scanned before metadata or comments are stored."""
    client, app, project_id = board
    comments_store = _with_comments(app, db_uri)
    factory = app.state.factory
    secret = "gh" + "p_" + "Example0123456789abcdef"
    caplog.set_level("INFO", logger=redaction.__name__)
    if scan_fails:

        def broken_scan(_text: str) -> Any:
            raise RuntimeError(f"scanner unavailable: {secret}")

        monkeypatch.setattr(redaction, "redact_log_text_with_hits", broken_scan)
    headers = _from_agent(db_uri, ALICE) if by_agent else AS_ALICE
    tickets_url = f"/v1/projects/{project_id}/tickets"
    ticket = _ok(await client.post(tickets_url, json={"title": "Review"}, headers=AS_ALICE))
    saved = _created(
        await _upload(
            client,
            f"{tickets_url}/{ticket['id']}/attachments",
            f"{secret}.md",
            content=secret.encode(),
            title=secret,
            description=secret,
            headers=headers,
        )
    )
    expected = "[REDACTED]" if by_agent else secret
    expected_name = "[REDACTED]" if by_agent and scan_fails else f"{expected}.md"
    assert (saved["filename"], saved["title"], saved["description"]) == (
        expected_name,
        expected,
        expected,
    )
    assert saved["content_type"] == "text/markdown"
    assert factory.artifact_store.get(saved["id"]) == secret.encode()
    stored = factory.file_store.get(saved["id"])
    assert stored.filename == expected_name
    assert stored.source_metadata["factory"]["title"] == expected
    events = factory.tickets.list_events_of_kind(project_id, ticket["id"], "output")
    output = events.items[0].payload
    assert (output["filename"], output["title"], output["description"]) == (
        expected_name,
        expected,
        expected,
    )
    comments_url = f"/v1/projects/{project_id}/files/{saved['id']}/comments"
    comment = _created(
        await client.post(
            comments_url,
            json={"body": secret, "anchor_content": secret, "start_index": 0, "end_index": 1},
            headers=headers,
        )
    )
    assert (comment["body"], comment["anchor_content"]) == (expected, expected)
    assert comments_store.get(comment["id"], files.files_scope(project_id)).body == expected
    # Replies retain the original human anchor; only the newly written body is scanned.
    original = _created(
        await client.post(
            comments_url,
            json={"body": secret, "anchor_content": secret, "start_index": 0, "end_index": 1},
            headers=AS_ALICE,
        )
    )
    caller = FactoryCaller(ALICE, factory.project(project_id), LEVEL_EDIT, saved["session_id"])
    reply = file_comments.reply(factory, caller, saved["id"], original["id"], secret)
    assert (reply["body"], reply["anchor_content"]) == (expected, secret)
    rewritten = await client.patch(
        f"{comments_url}/{original['id']}",
        json={"body": secret},
        headers=headers,
    )
    if by_agent:
        assert rewritten.status_code == 403
    else:
        assert _ok(rewritten)["body"] == secret
    audits = [
        r.args[1]
        for r in caplog.records
        if r.getMessage().startswith("Stored redacted Factory text")
    ]
    rule = "scan_failed" if scan_fails else "github_token"
    assert audits == (
        [
            [
                {"field": f"file.{field}", "rules": [rule]}
                for field in ("filename", "title", "description")
            ],
            [
                {"field": f"file_comment.{field}", "rules": [rule]}
                for field in ("body", "anchor_content")
            ],
            [{"field": "file_comment.body", "rules": [rule]}],
        ]
        if by_agent
        else []
    )
    assert secret not in repr(audits)
    assert secret not in "\n".join(
        r.getMessage() for r in caplog.records if r.name == redaction.__name__
    )
    if by_agent and not scan_fails:
        # Scan the complete normalized basename before truncating it to the column bound.
        assert files._filename("a" * 249 + " " + secret + ".md", []) == "a" * 249 + " [REDA"
    factory.file_lifecycle.mark_project_deleting(project_id)
    caplog.clear()
    before = comments_store.list_page(files.files_scope(project_id))[0]
    refused = await _upload(
        client, f"/v1/projects/{project_id}/files", f"{secret}.md", headers=headers, title=secret
    )
    assert refused.status_code == 409
    with pytest.raises(OmnigentError) as refused_reply:
        file_comments.reply(factory, caller, saved["id"], original["id"], secret)
    assert refused_reply.value.code == ErrorCode.CONFLICT
    assert comments_store.list_page(files.files_scope(project_id))[0] == before
    assert not any(
        r.getMessage().startswith("Stored redacted Factory text") for r in caplog.records
    )


def _with_comments(app: FastAPI, db_uri: str) -> SqlAlchemyCommentStore:
    """Give the app's Factory the server's comment store, with the core comment routes."""
    store = SqlAlchemyCommentStore(db_uri)
    app.state.factory.comment_store = store
    app.include_router(
        create_comments_router(
            store,
            UnifiedAuthProvider(source="header"),
            SqlAlchemyPermissionStore(db_uri),
            SqlAlchemyConversationStore(db_uri),
        ),
        prefix="/v1",
    )
    return store


async def test_files_keep_a_folder_in_their_metadata_and_list_by_it(
    board: Any,  # noqa: F811
    db_uri: str,
) -> None:
    """Integration invariant: files keep a folder in their metadata and list by it."""
    client, _app, project_id = board
    url = f"/v1/projects/{project_id}/files"
    folders_url = f"{url}/folders"
    spec = _created(
        await _upload(client, url, title="Spec", folder=" design / research ", description="v1")
    )
    assert spec["folder"] == "design/research"
    top = _created(await _upload(client, url, "top.md"))
    assert top["folder"] == ""
    tickets_url = f"/v1/projects/{project_id}/tickets"
    ticket = _ok(await client.post(tickets_url, json={"title": "Review"}, headers=AS_ALICE))
    attached = _created(
        await _upload(client, f"{tickets_url}/{ticket['id']}/attachments", folder="design")
    )
    assert (attached["folder"], attached["ticket_id"]) == ("design", ticket["id"])

    # A folder filter keeps that folder's own files from the bounded page, not subfolders'.
    for folder, expected in (("design/research", [spec]), ("design", [attached]), ("", [top])):
        listed = _ok(await client.get(url, params={"folder": folder}, headers=AS_ALICE))
        assert [item["id"] for item in listed["data"]] == [item["id"] for item in expected]
    paged = _ok(await client.get(url, params={"folder": "design", "limit": 1}, headers=AS_ALICE))
    assert paged["data"] == [attached] and paged["next_cursor"] is not None
    # Saving into a folder registered it and its parent, so the folder tree lists them.
    with recorded_statements(db_uri) as statements:
        folders = _ok(await client.get(folders_url, headers=AS_ALICE))
    assert sorted(item["path"] for item in folders["data"]) == ["design", "design/research"]
    scans = [statement for statement in statements if "FROM files" in statement]
    assert scans and all("files.session_id = " in statement for statement in scans)

    # Moving changes only the folder, keeps the file's other metadata, and registers it.
    moved = _ok(
        await client.patch(
            f"{url}/{spec['id']}", json={"folder": "archive/2026"}, headers=AS_ALICE
        )
    )
    assert moved == {**spec, "folder": "archive/2026"}
    assert _ok(await client.get(f"{url}/{spec['id']}", headers=AS_ALICE)) == moved
    back = _ok(await client.patch(f"{url}/{spec['id']}", json={"folder": "/"}, headers=AS_ALICE))
    assert back["folder"] == "" and back["title"] == "Spec"
    paths = [item["path"] for item in _ok(await client.get(folders_url, headers=AS_ALICE))["data"]]
    assert sorted(paths) == ["archive", "archive/2026", "design", "design/research"]

    # Empty folders can be made, and removing one leaves its subfolders and files alone.
    made = _created(await client.post(folders_url, json={"path": " plans/ q1 "}, headers=AS_ALICE))
    assert made == {"object": "factory.folder", "path": "plans/q1"}
    assert (
        _created(await client.post(folders_url, json={"path": "plans/q1"}, headers=AS_ALICE))
        == made
    )
    placeholders = SqlAlchemyFileStore(db_uri).list(file_folders.folders_scope(project_id)).data
    assert sum(row.source_metadata["factory"]["folder"] == "plans/q1" for row in placeholders) == 1
    removed = _ok(await client.delete(folders_url, params={"path": "design/"}, headers=AS_ALICE))
    assert removed == {"path": "design", "object": "factory.folder.deleted", "deleted": True}
    gone = await client.delete(folders_url, params={"path": "design"}, headers=AS_ALICE)
    assert gone.status_code == 404
    paths = [item["path"] for item in _ok(await client.get(folders_url, headers=AS_ALICE))["data"]]
    assert sorted(paths) == ["archive", "archive/2026", "design/research", "plans", "plans/q1"]
    # The removed folder is still named by its file, from which clients show it.
    assert _ok(await client.get(f"{url}/{attached['id']}", headers=AS_ALICE))["folder"] == "design"
    first = _ok(await client.get(folders_url, params={"limit": 2}, headers=AS_ALICE))
    rest = _ok(
        await client.get(folders_url, params={"after": first["next_cursor"]}, headers=AS_ALICE)
    )
    assert [item["path"] for item in first["data"] + rest["data"]] == paths

    # Each entry point refuses an unusable folder; the unit tests below hold the full matrix.
    refused = await client.patch(f"{url}/{top['id']}", json={"folder": "../x"}, headers=AS_ALICE)
    assert refused.status_code == 400
    assert (await _upload(client, url, folder="..")).status_code == 400
    for bad in ("a\x00b", " / "):
        response = await client.post(folders_url, json={"path": bad}, headers=AS_ALICE)
        assert response.status_code == 400, bad
    # Placeholders are never project files.
    listed = _ok(await client.get(url, params={"limit": 100}, headers=AS_ALICE))
    assert {item["id"] for item in listed["data"]} == {spec["id"], top["id"], attached["id"]}
    placeholder = SqlAlchemyFileStore(db_uri).list(file_folders.folders_scope(project_id)).data[0]
    assert (await client.get(f"{url}/{placeholder.id}", headers=AS_ALICE)).status_code == 404


async def test_a_viewer_reads_folders_and_an_agent_moves_only_agents_files(
    board: Any,  # noqa: F811
    db_uri: str,
) -> None:
    """Critical permissions grid: viewers read folders and agents move only artifact files."""
    client, _app, project_id = board
    url = f"/v1/projects/{project_id}/files"
    folders_url = f"{url}/folders"
    upload = _created(await _upload(client, url, folder="docs"))
    _share(db_uri, project_id, LEVEL_READ)
    for read in (folders_url, f"{url}?folder=docs"):
        assert (await client.get(read, headers=AS_BOB)).status_code == 200, read
    move = {"json": {"folder": "elsewhere"}, "headers": AS_BOB}
    assert (await client.patch(f"{url}/{upload['id']}", **move)).status_code == 403
    assert (
        await client.post(folders_url, json={"path": "new"}, headers=AS_BOB)
    ).status_code == 403
    assert (
        await client.delete(folders_url, params={"path": "docs"}, headers=AS_BOB)
    ).status_code == 403

    _share(db_uri, project_id, LEVEL_EDIT)
    agent = _from_agent(db_uri, BOB)
    artifact = _created(await _upload(client, url, "log.txt", b"ok", "text/plain", headers=agent))
    refused = await client.patch(f"{url}/{upload['id']}", json={"folder": "x"}, headers=agent)
    assert refused.status_code == 403 and "agents saved" in refused.text
    moved = await client.patch(f"{url}/{artifact['id']}", json={"folder": "logs"}, headers=agent)
    assert _ok(moved)["folder"] == "logs"
    # Agents add folders but leave removing them to people.
    assert (
        await client.post(folders_url, json={"path": "runs"}, headers=agent)
    ).status_code == 201
    kept = await client.delete(folders_url, params={"path": "docs"}, headers=agent)
    assert kept.status_code == 403
    # Bob, now an Editor, moves Alice's upload in person.
    assert _ok(await client.patch(f"{url}/{upload['id']}", **move))["folder"] == "elsewhere"
    # Another project's file isn't in this one's scope.
    other = await _project(client, db_uri)
    elsewhere = _created(await _upload(client, f"/v1/projects/{other}/files"))
    missing = await client.patch(
        f"{url}/{elsewhere['id']}", json={"folder": "x"}, headers=AS_ALICE
    )
    assert missing.status_code == 404


async def test_file_comments_live_under_the_files_scope_at_each_level(
    board: Any,  # noqa: F811
    db_uri: str,
) -> None:
    """Critical permissions grid: file comments stay scoped and enforce each access level."""
    client, app, project_id = board
    store = _with_comments(app, db_uri)

    class ForwardingStore:
        def __init__(self, wrapped: Any) -> None:
            self.wrapped = wrapped

        def __getattr__(self, name: str) -> Any:
            if name.startswith("_"):
                raise AttributeError(name)
            return getattr(self.wrapped, name)

    # Public capability forwarding suffices without exposing a concrete store's internals.
    app.state.factory.file_store = ForwardingStore(app.state.factory.file_store)
    app.state.factory.comment_store = ForwardingStore(store)
    url = f"/v1/projects/{project_id}/files"
    doc = _created(await _upload(client, url, "design.md", b"# Design\nUse folders."))
    other = _created(await _upload(client, url, "other.md"))
    comments = f"{url}/{doc['id']}/comments"
    anchor = {"start_index": 9, "end_index": 20, "anchor_content": "Use folders"}
    alices = _created(
        await client.post(comments, json={"body": "Why?", **anchor}, headers=AS_ALICE)
    )
    assert (alices["path"], alices["created_by"], alices["status"]) == (doc["id"], ALICE, "draft")
    assert alices["conversation_id"] == files.files_scope(project_id)
    # Two of the scope's comments are on another file, so at least one of them falls on a
    # page before the last, and a one-comment page of this file comes back empty.
    for body in ("x", "y"):
        _created(
            await client.post(
                f"{url}/{other['id']}/comments", json={"body": body, **anchor}, headers=AS_ALICE
            )
        )

    _share(db_uri, project_id, LEVEL_READ)
    listed = _ok(await client.get(comments, headers=AS_BOB))
    assert listed == {"object": "list", "data": [alices], "next_cursor": None}
    viewer_write = await client.post(comments, json={"body": "+1", **anchor}, headers=AS_BOB)
    assert viewer_write.status_code == 403
    _share(db_uri, project_id, LEVEL_EDIT)
    bobs = _created(await client.post(comments, json={"body": "Agreed", **anchor}, headers=AS_BOB))
    # Pages read the scope's comments in id order and keep this file's.
    seen: list[str] = []
    empty_with_cursor = 0
    after: str | None = None
    for _ in range(4):
        page = _ok(
            await client.get(comments, params={"limit": 1, "after": after}, headers=AS_ALICE)
        )
        seen += [item["id"] for item in page["data"]]
        empty_with_cursor += not page["data"] and page["next_cursor"] is not None
        if (after := page["next_cursor"]) is None:
            break
    assert after is None and sorted(seen) == sorted([alices["id"], bobs["id"]])
    assert empty_with_cursor >= 1

    # Any Editor resolves; only the author rewrites; the author or a Manager deletes.
    alice_comment = f"{comments}/{alices['id']}"
    resolved = await client.patch(alice_comment, json={"status": "addressed"}, headers=AS_BOB)
    assert _ok(resolved)["status"] == "addressed"
    rewrite = await client.patch(alice_comment, json={"body": "Mine now"}, headers=AS_BOB)
    assert rewrite.status_code == 403
    assert (await client.delete(alice_comment, headers=AS_BOB)).status_code == 403
    edited = _ok(
        await client.patch(alice_comment, json={"body": "Why folders?"}, headers=AS_ALICE)
    )
    assert (edited["body"], edited["status"]) == ("Why folders?", "addressed")
    assert (
        await client.patch(alice_comment, json={"status": "done"}, headers=AS_ALICE)
    ).status_code == 422
    deleted = _ok(await client.delete(f"{comments}/{bobs['id']}", headers=AS_ALICE))
    assert deleted == {"id": bobs["id"], "object": "factory.file_comment.deleted", "deleted": True}

    # An agent replies signed as an agent, resolves, but never rewrites or deletes.
    agent = _from_agent(db_uri, ALICE)
    reply = _created(await client.post(comments, json={"body": "Done", **anchor}, headers=agent))
    assert reply["created_by"].endswith(" (agent)")
    reopened = await client.patch(alice_comment, json={"status": "draft"}, headers=agent)
    assert _ok(reopened)["status"] == "draft"
    agent_rewrite = await client.patch(alice_comment, json={"body": "x"}, headers=agent)
    assert agent_rewrite.status_code == 403
    assert (await client.delete(alice_comment, headers=agent)).status_code == 403

    # A comment is reached only through its own file, and never through core routes.
    misplaced = f"{url}/{other['id']}/comments/{alices['id']}"
    assert (
        await client.patch(misplaced, json={"status": "draft"}, headers=AS_ALICE)
    ).status_code == 404
    assert (await client.delete(misplaced, headers=AS_ALICE)).status_code == 404
    core = f"/v1/sessions/{files.files_scope(project_id)}/comments"
    assert (await client.get(core, headers=AS_ALICE)).status_code == 404
    assert (await client.delete(f"{core}/{alices['id']}", headers=AS_ALICE)).status_code == 404
    bad = await client.post(
        comments, json={"body": "x", "start_index": 5, "end_index": 1}, headers=AS_ALICE
    )
    assert bad.status_code == 400
    # Offsets stay within the comments table's 32-bit columns.
    huge = {"body": "x", "start_index": 0, "end_index": file_comments.OFFSET_MAX + 1}
    assert (await client.post(comments, json=huge, headers=AS_ALICE)).status_code == 422
    blank = {"body": "  ", "start_index": 0, "end_index": 1}
    assert (await client.post(comments, json=blank, headers=AS_ALICE)).status_code == 400
    assert (
        await client.get(comments, params={"after": "nope"}, headers=AS_ALICE)
    ).status_code == 400

    # Deleting the file makes its comments unreachable; they go with the project.
    _ok(await client.delete(f"{url}/{doc['id']}", headers=AS_ALICE))
    assert (await client.get(comments, headers=AS_ALICE)).status_code == 404
    assert (
        await client.patch(alice_comment, json={"status": "draft"}, headers=AS_ALICE)
    ).status_code == 404
    assert store.get(alices["id"], files.files_scope(project_id)) is not None

    # Declining the capability keeps writes fenced even if reads still delegate.
    app.state.factory.comment_store.transaction_engine = None
    refused = await client.post(
        f"{url}/{other['id']}/comments",
        json={"body": "Unsupported", **anchor},
        headers=AS_ALICE,
    )
    assert refused.status_code == 409


@pytest.mark.parametrize("comment_storage", ["original", "missing", "replacement"])
async def test_project_delete_removes_folders_and_file_comments_in_batches(
    board: Any,  # noqa: F811
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    comment_storage: str,
) -> None:
    """Critical property: project delete removes folders and file comments in batches."""
    client, app, project_id = board
    store = _with_comments(app, db_uri)
    url = f"/v1/projects/{project_id}/files"
    doc = _created(await _upload(client, url, folder="a/b"))
    anchor = {"start_index": 0, "end_index": 1}
    for body in ("one", "two"):
        _created(
            await client.post(
                f"{url}/{doc['id']}/comments", json={"body": body, **anchor}, headers=AS_ALICE
            )
        )
    kept_project = await _project(client, db_uri)
    kept_doc = _created(await _upload(client, f"/v1/projects/{kept_project}/files", folder="k"))
    kept = _created(
        await client.post(
            f"/v1/projects/{kept_project}/files/{kept_doc['id']}/comments",
            json={"body": "kept", **anchor},
            headers=AS_ALICE,
        )
    )
    file_store = SqlAlchemyFileStore(db_uri)
    folders = file_folders.folders_scope(project_id)
    scope = files.files_scope(project_id)
    tickets_url = f"/v1/projects/{project_id}/tickets"
    _ok(await client.post(tickets_url, json={"title": "Open"}, headers=AS_ALICE))
    # A remaining ticket refuses deletion before any folder or comment is drained.
    refused = await client.delete(f"/v1/projects/{project_id}", headers=AS_ALICE)
    assert refused.status_code == 409, refused.text
    assert sorted(row.filename for row in file_store.list(folders).data) == ["a", "b"]
    assert len(store.list_page(scope)[0]) == 2 and file_store.get(doc["id"]) is not None
    cleared = _ok(await client.post(f"{tickets_url}:delete-all", headers=AS_ALICE))
    assert cleared["remaining"] == 0
    if comment_storage != "original":
        app.state.factory.comment_store = (
            None
            if comment_storage == "missing"
            else SqlAlchemyCommentStore(f"sqlite:///{tmp_path / 'replacement-comments.db'}")
        )
    # With Factory turned off for the project, its deletion still cleans up.
    app.state.factory.settings.update(project_id, actor_user_id=ALICE, changes={"enabled": False})
    monkeypatch.setattr(file_folders, "FOLDER_DELETE_BATCH", 1)
    monkeypatch.setattr(file_comments, "COMMENT_DELETE_BATCH", 1)
    monkeypatch.setattr(runtime_module, "PROJECT_DELETE_MAX_BATCHES", 1)
    # Each try deletes one folder or comment per batch, then retries until all are gone.
    statuses = [
        (await client.delete(f"/v1/projects/{project_id}", headers=AS_ALICE)).status_code
        for _ in range(6)
    ]
    assert statuses[:4] == [409, 409, 409, 409] and 200 in statuses, statuses
    assert file_store.list(folders).data == [] and file_store.get(doc["id"]) is None
    assert store.list_page(scope)[0] == []
    [kept_folder] = file_store.list(file_folders.folders_scope(kept_project)).data
    assert kept_folder.filename == "k"
    assert store.get(kept["id"], files.files_scope(kept_project)) is not None


@pytest.mark.parametrize("failed_scope", ["folders", "comments"])
async def test_project_delete_retries_review_cleanup_after_storage_failure(
    board: Any,  # noqa: F811
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failed_scope: str,
) -> None:
    """Critical property: project delete retries review cleanup after storage failure."""
    client, app, project_id = board
    original_comments = _with_comments(app, db_uri)
    url = f"/v1/projects/{project_id}/files"
    doc = _created(await _upload(client, url, folder="old"))
    _created(
        await client.post(
            f"{url}/{doc['id']}/comments",
            json={"body": "review", "start_index": 0, "end_index": 1},
            headers=AS_ALICE,
        )
    )
    # Remove bytes before losing access to storage; the review rows still need cleanup.
    _ok(await client.delete(f"{url}/{doc['id']}", headers=AS_ALICE))
    original_files = app.state.factory.file_store
    replacement_files = SqlAlchemyFileStore(f"sqlite:///{tmp_path / 'other-files.db'}")
    replacement_comments = SqlAlchemyCommentStore(f"sqlite:///{tmp_path / 'other-comments.db'}")
    folder_scope = file_folders.folders_scope(project_id)
    comment_scope = files.files_scope(project_id)
    replacement_files.create("other", 0, session_id=folder_scope)
    replacement_comments.add(comment_scope, "other", "review", 0, 1)
    app.state.factory.file_store = replacement_files
    app.state.factory.comment_store = replacement_comments

    def unavailable(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("storage unavailable")

    store_type, method = (
        (SqlAlchemyFileStore, "delete_session_files_batch")
        if failed_scope == "folders"
        else (SqlAlchemyCommentStore, "delete_conversation_batch")
    )
    with monkeypatch.context() as patched:
        patched.setattr(store_type, method, unavailable)
        refused = await client.delete(f"/v1/projects/{project_id}", headers=AS_ALICE)
    assert refused.status_code == 409, refused.text
    assert (await client.get(f"/v1/projects/{project_id}", headers=AS_ALICE)).status_code == 200
    assert original_comments.list_page(comment_scope)[0]
    # A lifecycle cached before replacement still targets the original project database.
    caller = FactoryCaller(ALICE, app.state.factory.project(project_id), LEVEL_EDIT, None)
    with pytest.raises(OmnigentError) as fenced:
        file_folders.create_folder(app.state.factory, caller, "late")
    assert fenced.value.code == ErrorCode.CONFLICT
    if failed_scope == "folders":
        assert original_files.list(folder_scope).data
    _ok(await client.delete(f"/v1/projects/{project_id}", headers=AS_ALICE))
    assert (
        original_files.list(folder_scope).data == replacement_files.list(folder_scope).data == []
    )
    assert (
        original_comments.list_page(comment_scope)[0]
        == replacement_comments.list_page(comment_scope)[0]
        == []
    )


@pytest.mark.parametrize("raw", ["..", "a/./b", "/".join("x" * 9), "x" * 81, "a\x00b", "a\u200bb"])
async def test_folder_paths_refuse_unusable_names(raw: str) -> None:
    """Critical property: folder paths refuse unusable names."""
    with pytest.raises(OmnigentError) as refused:
        file_folders.folder_path(raw)
    assert refused.value.code == ErrorCode.INVALID_INPUT


async def test_a_folder_is_registered_only_after_its_file_is_saved_or_moved(
    board: Any,  # noqa: F811
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Critical property: a folder is registered only after its file is saved or moved."""
    client, app, project_id = board
    url = f"/v1/projects/{project_id}/files"
    tickets_url = f"/v1/projects/{project_id}/tickets"
    ticket = _ok(await client.post(tickets_url, json={"title": "Full"}, headers=AS_ALICE))
    file_store = SqlAlchemyFileStore(db_uri)
    folders = file_folders.folders_scope(project_id)

    def full(*_args: Any, **_kwargs: Any) -> None:
        raise TicketEventCapError("The ticket has no room left for activity")

    # An attachment whose output can't be recorded is removed, and registers no folder.
    with monkeypatch.context() as patched:
        patched.setattr(app.state.factory.tickets, "append_event", full)
        refused = await _upload(
            client, f"{tickets_url}/{ticket['id']}/attachments", folder="archive", headers=AS_ALICE
        )
    assert refused.status_code == 409, refused.text
    assert file_store.list(folders).data == []

    # A file that saved or moved keeps its folder even if registering it fails.
    def unavailable(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("placeholder storage unavailable")

    with monkeypatch.context() as patched:
        patched.setattr(files, "register_folder", unavailable)
        saved = _created(await _upload(client, url, folder="drafts", headers=AS_ALICE))
        moved = await client.patch(
            f"{url}/{saved['id']}", json={"folder": "final"}, headers=AS_ALICE
        )
    assert saved["folder"] == "drafts" and _ok(moved)["folder"] == "final"
    assert file_store.list(folders).data == []


@pytest.mark.parametrize("barrier", ["deleting", "missing"])
async def test_deletion_marker_refuses_all_file_review_writers(
    board: Any,  # noqa: F811
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    barrier: str,
) -> None:
    """Critical property: deletion marker refuses all file review writers."""
    from sqlalchemy import delete

    from omnigent.db.db_models import SqlProject, current_workspace_id
    from omnigent.factory.access import FactoryCaller

    client, app, project_id = board
    comments_store = _with_comments(app, db_uri)
    factory = app.state.factory
    url = f"/v1/projects/{project_id}/files"
    saved = _created(await _upload(client, url, folder="before"))
    comments = f"{url}/{saved['id']}/comments"
    first = _created(
        await client.post(
            comments,
            json={"body": "Before", "start_index": 0, "end_index": 1},
            headers=AS_ALICE,
        )
    )
    caller = FactoryCaller(ALICE, factory.project(project_id), LEVEL_EDIT)
    file_store = SqlAlchemyFileStore(db_uri)
    before_file = file_store.get(saved["id"])
    before_folders = file_store.list(file_folders.folders_scope(project_id)).data
    # Injected stores must share the project transaction engine.
    with monkeypatch.context() as patch:
        patch.setattr(comments_store, "_engine", object())
        with pytest.raises(OmnigentError) as unsupported:
            file_comments.add_comment(
                factory, caller, saved["id"], body="Unsafe", start_index=0, end_index=1
            )
        assert unsupported.value.code == ErrorCode.CONFLICT
        with pytest.raises(OmnigentError) as unsupported_update:
            file_comments.update_comment(factory, caller, saved["id"], first["id"], body="Unsafe")
        assert unsupported_update.value.code == ErrorCode.CONFLICT
    expected = ErrorCode.CONFLICT if barrier == "deleting" else ErrorCode.NOT_FOUND
    if barrier == "deleting":
        factory.file_lifecycle.mark_project_deleting(project_id)
    else:
        # Simulate a project removed outside the preflight, with its file still present.
        with file_store._session("remove_project_fixture") as session:
            session.execute(
                delete(SqlProject).where(
                    SqlProject.workspace_id == current_workspace_id(), SqlProject.id == project_id
                )
            )
    for method, target, body in (
        ("POST", f"{url}/folders", {"path": "after"}),
        ("PATCH", f"{url}/{saved['id']}", {"folder": "after"}),
        ("POST", comments, {"body": "After", "start_index": 0, "end_index": 1}),
        ("PATCH", f"{comments}/{first['id']}", {"body": "After", "status": "addressed"}),
    ):
        refused = await client.request(method, target, json=body, headers=AS_ALICE)
        assert refused.status_code == (409 if barrier == "deleting" else 404), refused.text
    with pytest.raises(OmnigentError) as refused:
        file_folders.register_folder(factory, caller, "late/child")
    assert refused.value.code == expected
    with pytest.raises(OmnigentError) as reply_refused:
        file_comments.reply(factory, caller, saved["id"], first["id"], "Late reply")
    assert reply_refused.value.code == expected
    assert file_store.get(saved["id"]) == before_file
    assert file_store.list(file_folders.folders_scope(project_id)).data == before_folders
    assert [
        file_comments.comment_view(c)
        for c in comments_store.list_for_conversation(files.files_scope(project_id))
    ] == [first]
    if barrier == "missing":
        return
    # Data written before the barrier is removed in file/folder/comment order.
    _ok(await client.post(f"/v1/projects/{project_id}/tickets:delete-all", headers=AS_ALICE))
    _ok(await client.delete(f"/v1/projects/{project_id}", headers=AS_ALICE))
    assert file_store.get(saved["id"]) is None
    assert file_store.list(file_folders.folders_scope(project_id)).data == []
    assert comments_store.list_for_conversation(files.files_scope(project_id)) == []

    for write in (
        lambda: file_folders.create_folder(factory, caller, "gone"),
        lambda: file_folders.register_folder(factory, caller, "gone"),
        lambda: files.move_file(factory, caller, saved["id"], ""),
        lambda: file_comments.add_comment(
            factory, caller, saved["id"], body="Gone", start_index=0, end_index=1
        ),
        lambda: file_comments.reply(factory, caller, saved["id"], first["id"], "Gone"),
        lambda: file_comments.update_comment(
            factory, caller, saved["id"], first["id"], status="addressed"
        ),
    ):
        with pytest.raises(OmnigentError) as gone:
            write()
        assert gone.value.code == ErrorCode.NOT_FOUND
    assert file_store.list(file_folders.folders_scope(project_id)).data == []
    assert comments_store.list_for_conversation(files.files_scope(project_id)) == []


@pytest.mark.parametrize("operation", ["publish", "queue", "finish", "writer", "folder"])
async def test_same_ids_remain_isolated_between_workspaces(
    board: Any,  # noqa: F811
    db_uri: str,
    tmp_path: Path,
    operation: str,
) -> None:
    """Critical tenant grid: duplicate identifiers never change foreign rows or bytes."""
    import json
    import uuid

    from omnigent.db.db_models import SqlFile, SqlProject, workspace_scope
    from omnigent.factory.file_lifecycle import FILES_DELETING, scope
    from omnigent.stores.artifact_store.local import LocalArtifactStore
    from omnigent.stores.file_store.sqlalchemy_store import merge_file_metadata
    from omnigent.stores.project_store import FACTORY_CONFIG_KEY
    from omnigent.stores.project_store.sqlalchemy_store import (
        SqlAlchemyProjectStore,
        encode_config,
    )

    _, app, _ = board
    factory = app.state.factory
    store, lifecycle = factory.file_store, factory.file_lifecycle
    projects = SqlAlchemyProjectStore(db_uri)
    project_id, file_id = uuid.uuid4().hex, uuid.uuid4().hex
    state = {"publish": "pending", "finish": "deleting"}.get(operation, "active")
    roots = {ws: LocalArtifactStore(str(tmp_path / str(ws))) for ws in (41, 42)}
    for ws in (41, 42):
        with workspace_scope(ws):
            projects.create(project_id, "Isolated files", ALICE)
            roots[ws].put(file_id, b"foreign" if ws == 41 else b"before")
            with store._session("seed_workspace_files") as session:
                session.add(
                    SqlFile(
                        id=file_id,
                        created_at=1,
                        filename="notes.txt",
                        bytes=7 if ws == 41 else 6,
                        content_type="text/plain",
                        session_id=scope(project_id, state),
                        blob_key=file_id,
                        source_metadata=json.dumps({"factory": {"kind": "upload"}}),
                    )
                )
                if ws == 42 and operation == "writer":
                    project = session.get(SqlProject, (ws, project_id))
                    project.config = encode_config({FACTORY_CONFIG_KEY: {FILES_DELETING: True}})
    with workspace_scope(41):
        foreign_project = projects.get(project_id, user_id=ALICE)
        if operation == "folder":
            file_folders.create_folder(
                factory, FactoryCaller(ALICE, foreign_project, LEVEL_EDIT), "plans"
            )
        foreign_file = store.get(file_id)
        foreign_folders = store.list(file_folders.folders_scope(project_id)).data
    with workspace_scope(42):
        before = store.get(file_id)
        if operation == "publish":
            lifecycle.publish(project_id, file_id, b"after", roots[42])
            assert store.get(file_id).session_id == scope(project_id)
            assert roots[42].get(file_id) == b"after"
        elif operation == "queue":
            assert lifecycle.queue_delete(project_id, file_id)
            assert store.get(file_id).session_id == scope(project_id, "deleting")
        elif operation == "finish":
            assert lifecycle.finish_delete(project_id, file_id, roots[42])
            assert store.get(file_id) is None and not roots[42].exists(file_id)
        elif operation == "writer":
            with pytest.raises(OmnigentError) as refused:
                lifecycle.run_locked(
                    project_id,
                    "change_file_folder",
                    lambda session: merge_file_metadata(
                        session,
                        file_id,
                        scope(project_id),
                        "factory",
                        {"folder": "late"},
                        max_bytes=4096,
                    ),
                )
            assert refused.value.code == ErrorCode.CONFLICT
            assert store.get(file_id) == before
        else:
            project = projects.get(project_id, user_id=ALICE)
            file_folders.create_folder(factory, FactoryCaller(ALICE, project, LEVEL_EDIT), "plans")
            placeholders = store.list(file_folders.folders_scope(project_id)).data
            assert [row.id for row in placeholders] == [foreign_folders[0].id]
        if operation not in ("publish", "finish"):
            assert roots[42].get(file_id) == b"before"
    with workspace_scope(41):
        assert store.get(file_id) == foreign_file
        assert store.list(file_folders.folders_scope(project_id)).data == foreign_folders
        assert roots[41].get(file_id) == b"foreign"
        assert projects.get(project_id, user_id=ALICE) == foreign_project


async def test_move_refuses_metadata_overflow_without_creating_a_folder(
    board: Any,  # noqa: F811
) -> None:
    """Critical data-safety cell: a refused move preserves metadata and folder rows."""
    import json

    from omnigent.db.db_models import MAX_STORED_VALUE_BYTES

    client, app, project_id = board
    url = f"/v1/projects/{project_id}/files"
    fields = {"kind": "upload", "title": "t" * 200, "description": "d" * 2000, "user_id": ALICE}
    extra = (MAX_STORED_VALUE_BYTES - len(json.dumps({"factory": fields}).encode()) - 32) // 11
    fields["description"] = "😀" * extra + "d" * (2000 - extra)
    saved = _created(
        await _upload(client, url, title=fields["title"], description=fields["description"])
    )
    store = app.state.factory.file_store
    before = store.get(saved["id"])
    assert (
        MAX_STORED_VALUE_BYTES - 64
        < len(json.dumps(before.source_metadata).encode())
        <= MAX_STORED_VALUE_BYTES
    )
    folders = store.list(file_folders.folders_scope(project_id)).data
    moved = await client.patch(
        f"{url}/{saved['id']}", json={"folder": "/".join(["😀" * 80] * 8)}, headers=AS_ALICE
    )
    assert moved.status_code == 400, moved.text
    assert store.get(saved["id"]) == before
    assert store.list(file_folders.folders_scope(project_id)).data == folders
