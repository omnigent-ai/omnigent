"""Integration tests for ``POST /v1/sessions/bulk-update``.

The bulk route runs each item through the single PATCH's decide-and-write path, so these
tests pin three things: per-item outcomes match a single PATCH on an identically prepared
session (the access matrix), the response contract holds, and writes to one session are
ordered by arrival whether they come from bulk requests or single PATCHes.
"""

from __future__ import annotations

import asyncio
import contextlib
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from omnigent.runtime.agent_cache import AgentCache
from omnigent.server import session_write_order
from omnigent.server.app import create_app
from omnigent.server.auth import LEVEL_EDIT, LEVEL_READ
from omnigent.server.routes.sessions import routes_core
from omnigent.server.scheduled import session_triggers
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.comment_store.sqlalchemy_store import SqlAlchemyCommentStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests.server.integration.test_sessions_permissions import (
    _create_session_as,
    _grant_permission,
    _revoke_permission,
)

pytestmark = pytest.mark.asyncio

OWNER = "owner-user"
BULK_URL = "/v1/sessions/bulk-update"


# ── Fixtures ─────────────────────────────────────────────────


@pytest.fixture()
def auth_app(runtime_init: None, db_uri: str, tmp_path: Path) -> FastAPI:
    """Auth-enabled app with a permission store, as in ``test_sessions_permissions``."""
    from omnigent.server.auth import UnifiedAuthProvider

    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    return create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifact_store,
        agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
        comment_store=SqlAlchemyCommentStore(db_uri),
        permission_store=SqlAlchemyPermissionStore(db_uri),
        auth_provider=UnifiedAuthProvider(source="header", local_single_user=False),
    )


@pytest.fixture()
def events(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """Record every ``session_triggers.notify`` call as ``(event_type, session_id)``."""
    seen: list[tuple[str, str]] = []
    monkeypatch.setattr(
        session_triggers,
        "notify",
        lambda event_type, session_id, occurrence=None, **_: seen.append((event_type, session_id)),
    )
    return seen


@pytest.fixture()
def arrivals(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """Record the session ids of every write ticket, in arrival order."""
    real = session_write_order.enqueue_session_writes
    seen: list[list[str]] = []

    def record(session_ids: Any) -> Any:
        ids = list(session_ids)
        seen.append(ids)
        return real(ids)

    # The single PATCH enqueues through session_write_order, the bulk route directly.
    monkeypatch.setattr(session_write_order, "enqueue_session_writes", record)
    monkeypatch.setattr(routes_core, "enqueue_session_writes", record)
    return seen


class _ArchiveHold:
    """Blocks the next archive write made while armed, until ``gate`` is set.

    Bulk items carry no title, so the hold keys on the archive write itself. Each arm
    consumes one archive write, so one request is held and the rest run normally.
    """

    def __init__(self) -> None:
        self.armed = False
        self.gate = threading.Event()
        self.reached = threading.Event()

    def arm(self) -> None:
        self.gate = threading.Event()
        self.reached = threading.Event()
        self.armed = True


@pytest.fixture()
def archive_hold(monkeypatch: pytest.MonkeyPatch) -> _ArchiveHold:
    hold = _ArchiveHold()
    real = SqlAlchemyConversationStore.update_conversation

    def held(self: Any, session_id: str, *args: Any, **kwargs: Any) -> Any:
        if hold.armed and kwargs.get("archived") is True:
            hold.armed = False
            hold.reached.set()
            hold.gate.wait(timeout=60)
        return real(self, session_id, *args, **kwargs)

    monkeypatch.setattr(SqlAlchemyConversationStore, "update_conversation", held)
    return hold


# ── Helpers ──────────────────────────────────────────────────


async def _bulk(
    client: httpx.AsyncClient, items: list[dict[str, Any]], *, user: str
) -> httpx.Response:
    return await client.post(BULK_URL, json={"items": items}, headers={"X-Forwarded-Email": user})


async def _get(client: httpx.AsyncClient, session_id: str, *, user: str) -> dict[str, Any]:
    resp = await client.get(f"/v1/sessions/{session_id}", headers={"X-Forwarded-Email": user})
    assert resp.status_code == 200, resp.text
    return resp.json()


async def _wait_until(predicate: Callable[[], bool], timeout: float = 30.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        assert loop.time() < deadline, "timed out waiting for the request to arrive"
        await asyncio.sleep(0.01)


def _add_subagent(db_uri: str, parent_id: str) -> str:
    """Create a sub-agent session whose access delegates to ``parent_id``."""
    store = SqlAlchemyConversationStore(db_uri)
    child = store.create_conversation(
        title="child",
        parent_conversation_id=parent_id,
        sub_agent_name="helper",
    )
    return child.id


async def _prepare(client: httpx.AsyncClient, db_uri: str, caller: str) -> tuple[str, str]:
    """Create one session for ``caller``'s case and return ``(caller_user, session_id)``.

    Each call builds an independent session with the same grants, so the single PATCH and the
    bulk route each get an identical starting point.
    """
    if caller == "owner":
        session = await _create_session_as(client, "", OWNER)
        return OWNER, session["id"]
    if caller == "admin":
        SqlAlchemyPermissionStore(db_uri).ensure_user("admin-user", is_admin=True)
        session = await _create_session_as(client, "", OWNER)
        return "admin-user", session["id"]
    if caller == "stranger":
        session = await _create_session_as(client, "", OWNER)
        return "stranger-user", session["id"]
    if caller == "subagent":
        parent = await _create_session_as(client, "", OWNER)
        grant = await _grant_permission(
            client, parent["id"], granter=OWNER, target_user="editor-user", level=LEVEL_EDIT
        )
        assert grant.status_code == 200, grant.text
        child_id = _add_subagent(db_uri, parent["id"])
        return "editor-user", child_id
    if caller == "revoked":
        session = await _create_session_as(client, "", OWNER)
        grant = await _grant_permission(
            client, session["id"], granter=OWNER, target_user="revoked-user", level=LEVEL_EDIT
        )
        assert grant.status_code == 200, grant.text
        revoke = await _revoke_permission(
            client, session["id"], revoker=OWNER, target_user="revoked-user"
        )
        assert revoke.status_code == 204, revoke.text
        return "revoked-user", session["id"]
    level = {"editor": LEVEL_EDIT, "viewer": LEVEL_READ}[caller]
    session = await _create_session_as(client, "", OWNER)
    grant = await _grant_permission(
        client, session["id"], granter=OWNER, target_user=f"{caller}-user", level=level
    )
    assert grant.status_code == 200, grant.text
    return f"{caller}-user", session["id"]


# ── Access matrix: bulk per-id status equals the single PATCH's ──


_FIELD_BODIES: dict[str, dict[str, Any]] = {
    "archived": {"archived": True},
    "project_id": {"project_id": ""},
}


@pytest.mark.parametrize("field", sorted(_FIELD_BODIES))
@pytest.mark.parametrize(
    "caller", ["owner", "editor", "viewer", "stranger", "admin", "subagent", "revoked"]
)
async def test_bulk_item_outcome_matches_single_patch(
    auth_client: httpx.AsyncClient, db_uri: str, caller: str, field: str
) -> None:
    """For each caller and field, the bulk item's status and error code equal the single PATCH's.

    Two identically prepared sessions are used: one for each arm.
    """
    body = _FIELD_BODIES[field]
    user, single_id = await _prepare(auth_client, db_uri, caller)
    _, bulk_id = await _prepare(auth_client, db_uri, caller)

    single = await auth_client.patch(
        f"/v1/sessions/{single_id}", json=body, headers={"X-Forwarded-Email": user}
    )
    bulk = await _bulk(auth_client, [{"session_id": bulk_id, **body}], user=user)

    assert bulk.status_code == 200, bulk.text
    item = bulk.json()["results"][0]
    assert item["session_id"] == bulk_id
    assert item["status"] == single.status_code, (
        f"{caller}/{field}: bulk {item} vs single {single.status_code} {single.text}"
    )
    if single.status_code != 200:
        assert item["error"]["code"] == single.json()["error"]["code"]
    else:
        assert item["archived"] == single.json()["archived"]
        assert item["project_id"] == single.json()["project_id"]


async def test_revoked_grant_is_denied_on_the_next_bulk_request(
    auth_client: httpx.AsyncClient,
) -> None:
    """A grant revoked between two bulk requests is read live by the second one."""
    session = await _create_session_as(auth_client, "", OWNER)
    session_id = session["id"]
    grant = await _grant_permission(
        auth_client, session_id, granter=OWNER, target_user="editor-user", level=LEVEL_EDIT
    )
    assert grant.status_code == 200, grant.text

    first = await _bulk(
        auth_client, [{"session_id": session_id, "project_id": ""}], user="editor-user"
    )
    assert first.json()["results"][0]["status"] == 403, first.text

    grant = await _grant_permission(
        auth_client, session_id, granter=OWNER, target_user="editor-user", level=LEVEL_READ
    )
    assert grant.status_code == 200, grant.text
    # Read access alone still cannot archive; the revoke below removes it entirely.
    read_only = await _bulk(
        auth_client, [{"session_id": session_id, "archived": True}], user="editor-user"
    )
    assert read_only.json()["results"][0]["status"] == 403, read_only.text
    revoke = await _revoke_permission(
        auth_client, session_id, revoker=OWNER, target_user="editor-user"
    )
    assert revoke.status_code == 204, revoke.text
    second = await _bulk(
        auth_client, [{"session_id": session_id, "archived": True}], user="editor-user"
    )
    assert second.json()["results"][0]["status"] == 404, second.text


# ── Contract ─────────────────────────────────────────────────


async def test_results_follow_request_order_and_match_a_fresh_get(
    auth_client: httpx.AsyncClient,
) -> None:
    """Results come back in request order; each success's updated_at equals a following GET's."""
    ids = [(await _create_session_as(auth_client, "", OWNER))["id"] for _ in range(3)]
    s1, s2, s3 = ids
    resp = await _bulk(
        auth_client,
        [
            {"session_id": s3, "project_id": ""},
            {"session_id": s1, "archived": True},
            {"session_id": s2, "archived": True},
        ],
        user=OWNER,
    )
    assert resp.status_code == 200, resp.text
    results = resp.json()["results"]
    assert [r["session_id"] for r in results] == [s3, s1, s2]
    assert all(r["status"] == 200 for r in results), results
    assert results[1]["archived"] is True and results[2]["archived"] is True
    assert results[0]["archived"] is False
    for result in results:
        snap = await _get(auth_client, result["session_id"], user=OWNER)
        assert result["updated_at"] == snap["updated_at"]
        assert result["archived"] == snap["archived"]
        assert result["project_id"] == snap["project_id"]


async def test_delete_worktree_without_archive_is_that_items_400(
    auth_client: httpx.AsyncClient,
) -> None:
    """``delete_worktree`` without ``archived: true`` fails only its own item."""
    s1 = (await _create_session_as(auth_client, "", OWNER))["id"]
    s2 = (await _create_session_as(auth_client, "", OWNER))["id"]
    resp = await _bulk(
        auth_client,
        [
            {"session_id": s1, "delete_worktree": True},
            {"session_id": s2, "archived": True},
        ],
        user=OWNER,
    )
    assert resp.status_code == 200, resp.text
    first, second = resp.json()["results"]
    assert first["status"] == 400
    assert first["error"]["code"] == "invalid_input"
    assert second["status"] == 200
    assert (await _get(auth_client, s1, user=OWNER))["archived"] is False
    assert (await _get(auth_client, s2, user=OWNER))["archived"] is True


async def test_more_than_100_items_is_a_whole_request_400(
    auth_client: httpx.AsyncClient, arrivals: list[list[str]]
) -> None:
    """101 items fail the whole request before any session is looked up or written."""
    items = [{"session_id": f"conv_missing{i:03d}", "archived": True} for i in range(101)]
    resp = await _bulk(auth_client, items, user=OWNER)
    assert resp.status_code == 400, resp.text
    assert resp.json()["error"]["code"] == "invalid_input"
    assert arrivals == []


async def test_an_oversized_item_list_stops_validating_at_the_bound() -> None:
    """The length bound is checked before the items are built: a bad item far past it is
    never reached, so only the length error is reported."""
    from pydantic import ValidationError

    from omnigent.server.schemas import BulkUpdateSessionsRequest

    items: list[dict[str, Any]] = [{"session_id": f"s{i}"} for i in range(10_001)]
    items[5_000] = {"session_id": "s5000", "unknown": True}
    with pytest.raises(ValidationError) as caught:
        BulkUpdateSessionsRequest.model_validate({"items": items})
    assert [error["type"] for error in caught.value.errors()] == ["too_long"]


async def test_an_oversized_session_id_is_a_whole_request_400_without_an_echo(
    auth_client: httpx.AsyncClient, arrivals: list[list[str]]
) -> None:
    """A megabyte session id is refused at validation: no write place, and not echoed."""
    huge = "a" * 1_000_000
    resp = await _bulk(auth_client, [{"session_id": huge, "archived": True}], user=OWNER)
    assert resp.status_code == 400, resp.text[:200]
    assert resp.json()["error"]["code"] == "invalid_input"
    assert len(resp.content) < 1_000
    assert arrivals == []


async def test_duplicate_session_is_a_whole_request_400(
    auth_client: httpx.AsyncClient,
) -> None:
    """A session listed twice fails the whole request, and neither item is written."""
    s1 = (await _create_session_as(auth_client, "", OWNER))["id"]
    resp = await _bulk(
        auth_client,
        [{"session_id": s1, "archived": True}, {"session_id": s1, "project_id": ""}],
        user=OWNER,
    )
    assert resp.status_code == 400, resp.text
    assert (await _get(auth_client, s1, user=OWNER))["archived"] is False


async def test_mixed_200_403_404_in_one_request(auth_client: httpx.AsyncClient) -> None:
    """One request carries an owned success, an editor's 403, a stranger's 404 and a missing id."""
    owned = (await _create_session_as(auth_client, "", "user-b"))["id"]
    shared = (await _create_session_as(auth_client, "", OWNER))["id"]
    grant = await _grant_permission(
        auth_client, shared, granter=OWNER, target_user="user-b", level=LEVEL_EDIT
    )
    assert grant.status_code == 200, grant.text
    hidden = (await _create_session_as(auth_client, "", OWNER))["id"]
    resp = await _bulk(
        auth_client,
        [
            {"session_id": owned, "project_id": ""},
            {"session_id": shared, "archived": True},
            {"session_id": hidden, "archived": True},
            {"session_id": "conv_00000000000000000000000000000000", "archived": True},
        ],
        user="user-b",
    )
    assert resp.status_code == 200, resp.text
    statuses = [r["status"] for r in resp.json()["results"]]
    assert statuses == [200, 403, 404, 404]
    assert (await _get(auth_client, shared, user=OWNER))["archived"] is False


async def test_malformed_and_provisional_ids_are_item_404s_beside_a_committed_archive(
    auth_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ids no row can match fail on their own items as the single PATCH does; the valid
    archive commits and is read back without labels."""
    valid = (await _create_session_as(auth_client, "", OWNER))["id"]
    bad_ids = ["temp:0123456789abcdef0123456789abcdef", "not-a-session-id"]
    singles = [
        await auth_client.patch(
            f"/v1/sessions/{bad}", json={"archived": True}, headers={"X-Forwarded-Email": OWNER}
        )
        for bad in bad_ids
    ]
    reads: list[tuple[str, tuple[str, ...] | None]] = []
    real_read = SqlAlchemyConversationStore.get_conversation

    def spy(self: Any, session_id: str, *args: Any, **kwargs: Any) -> Any:
        reads.append((session_id, kwargs.get("label_keys")))
        return real_read(self, session_id, *args, **kwargs)

    monkeypatch.setattr(SqlAlchemyConversationStore, "get_conversation", spy)

    resp = await _bulk(
        auth_client,
        [{"session_id": sid, "archived": True} for sid in [valid, *bad_ids]],
        user=OWNER,
    )

    assert resp.status_code == 200, resp.text
    first, *failed = resp.json()["results"]
    assert first["status"] == 200 and first["archived"] is True, first
    for item, single in zip(failed, singles, strict=True):
        assert item["status"] == single.status_code == 404, (item, single.text)
        assert item["error"]["code"] == single.json()["error"]["code"]
    # The closing read, after the write, is the last read of the valid row and loads no labels.
    assert [keys for sid, keys in reads if sid == valid][-1] == (), reads
    assert (await _get(auth_client, valid, user=OWNER))["archived"] is True


@contextlib.contextmanager
def _driver_fails_archive_writes_for(session_ids: set[str]) -> Iterator[None]:
    """Make the DB driver fail any UPDATE statement whose parameters name one of the ids."""
    import sqlite3

    from sqlalchemy import event
    from sqlalchemy.engine import Engine

    targets = {bytes.fromhex(session_id) for session_id in session_ids}

    def do_execute(cursor: Any, statement: str, parameters: Any, context: Any) -> None:
        values = parameters.values() if isinstance(parameters, dict) else parameters or ()
        if statement.lstrip().upper().startswith("UPDATE") and targets & set(values):
            raise sqlite3.OperationalError("disk I/O error")

    event.listen(Engine, "do_execute", do_execute)
    try:
        yield
    finally:
        event.remove(Engine, "do_execute", do_execute)


async def test_a_database_error_on_one_item_leaves_the_items_around_it_committed(
    auth_client: httpx.AsyncClient,
) -> None:
    """A driver failure on the middle item is that item's 500, with the single PATCH's
    error object; both neighbours commit."""
    ids = [(await _create_session_as(auth_client, "", OWNER))["id"] for _ in range(3)]
    single_id = (await _create_session_as(auth_client, "", OWNER))["id"]

    with _driver_fails_archive_writes_for({ids[1], single_id}):
        single = await auth_client.patch(
            f"/v1/sessions/{single_id}",
            json={"archived": True},
            headers={"X-Forwarded-Email": OWNER},
        )
        resp = await _bulk(
            auth_client, [{"session_id": s, "archived": True} for s in ids], user=OWNER
        )

    assert single.status_code == 500, single.text
    assert resp.status_code == 200, resp.text
    results = resp.json()["results"]
    assert [r["session_id"] for r in results] == ids
    assert [r["status"] for r in results] == [200, 500, 200], results
    assert results[1]["error"] == single.json()["error"]
    archived = [(await _get(auth_client, s, user=OWNER))["archived"] for s in ids]
    assert archived == [True, False, True]


async def test_a_grant_revoked_during_the_write_fails_the_closing_check_as_on_a_patch(
    auth_app: FastAPI, auth_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The caller loses access while its archive is being written: the single PATCH's
    closing access check answers 404, and so does the bulk item."""
    from omnigent.server.auth import LEVEL_OWNER

    caller = "co-owner-user"
    permissions = auth_app.state.permission_store
    single_id = (await _create_session_as(auth_client, "", OWNER))["id"]
    bulk_id = (await _create_session_as(auth_client, "", OWNER))["id"]
    for session_id in (single_id, bulk_id):
        permissions.grant(caller, session_id, LEVEL_OWNER)
    real = SqlAlchemyConversationStore.update_conversation

    def revoking(self: Any, session_id: str, *args: Any, **kwargs: Any) -> Any:
        written = real(self, session_id, *args, **kwargs)
        if kwargs.get("archived") is True:
            permissions.revoke(caller, session_id)
        return written

    monkeypatch.setattr(SqlAlchemyConversationStore, "update_conversation", revoking)
    single = await auth_client.patch(
        f"/v1/sessions/{single_id}", json={"archived": True}, headers={"X-Forwarded-Email": caller}
    )
    bulk = await _bulk(auth_client, [{"session_id": bulk_id, "archived": True}], user=caller)

    assert single.status_code == 404, single.text
    assert bulk.status_code == 200, bulk.text
    item = bulk.json()["results"][0]
    assert item["status"] == single.status_code, item
    assert item["error"]["code"] == single.json()["error"]["code"]
    assert "updated_at" not in item or item["updated_at"] is None


# ── Events ───────────────────────────────────────────────────


async def test_bulk_archive_emits_the_same_events_as_a_single_patch(
    auth_client: httpx.AsyncClient, events: list[tuple[str, str]]
) -> None:
    """A bulk archive of one session reports the same per-session events as a single PATCH."""
    single_id = (await _create_session_as(auth_client, "", OWNER))["id"]
    bulk_id = (await _create_session_as(auth_client, "", OWNER))["id"]

    events.clear()
    single = await auth_client.patch(
        f"/v1/sessions/{single_id}", json={"archived": True}, headers={"X-Forwarded-Email": OWNER}
    )
    assert single.status_code == 200, single.text
    single_events = [(kind, "target") for kind, sid in events if sid == single_id]
    assert all(sid in (single_id, bulk_id) for _, sid in events)

    events.clear()
    bulk = await _bulk(auth_client, [{"session_id": bulk_id, "archived": True}], user=OWNER)
    assert bulk.json()["results"][0]["status"] == 200, bulk.text
    bulk_events = [(kind, "target") for kind, sid in events if sid == bulk_id]
    assert all(sid in (single_id, bulk_id) for _, sid in events)

    assert single_events == [("session.archived", "target")]
    assert bulk_events == single_events


# ── Ordering ─────────────────────────────────────────────────


async def test_bulk_archive_then_bulk_undo_leaves_every_session_unarchived(
    auth_client: httpx.AsyncClient,
) -> None:
    """Client-serialized archive then Undo on the same ids: every session ends unarchived."""
    ids = [(await _create_session_as(auth_client, "", OWNER))["id"] for _ in range(3)]
    archive = await _bulk(
        auth_client, [{"session_id": s, "archived": True} for s in ids], user=OWNER
    )
    assert [r["status"] for r in archive.json()["results"]] == [200, 200, 200]
    undo = await _bulk(
        auth_client, [{"session_id": s, "archived": False} for s in ids], user=OWNER
    )
    assert [r["status"] for r in undo.json()["results"]] == [200, 200, 200]
    for session_id in ids:
        assert (await _get(auth_client, session_id, user=OWNER))["archived"] is False


async def test_overlapping_bulk_requests_apply_in_arrival_order(
    auth_client: httpx.AsyncClient,
    archive_hold: _ArchiveHold,
    arrivals: list[list[str]],
) -> None:
    """A second bulk request sent while the first is held before its write lands last.

    The first request archives three sessions and is held at its first archive write. The
    second unarchives the same three. Repeated 50 times: every session ends unarchived,
    which is the second request's value.
    """
    ids = [(await _create_session_as(auth_client, "", OWNER))["id"] for _ in range(3)]
    for _rep in range(50):
        base = len(arrivals)
        archive_hold.arm()
        first = asyncio.create_task(
            _bulk(auth_client, [{"session_id": s, "archived": True} for s in ids], user=OWNER)
        )
        assert await asyncio.to_thread(archive_hold.reached.wait, 60), "first request never wrote"
        second = asyncio.create_task(
            _bulk(auth_client, [{"session_id": s, "archived": False} for s in ids], user=OWNER)
        )
        target = base + 2
        await _wait_until(lambda n=target: len(arrivals) >= n)
        archive_hold.gate.set()
        first_resp, second_resp = await asyncio.gather(first, second)
        assert all(r["status"] == 200 for r in first_resp.json()["results"])
        assert all(r["status"] == 200 for r in second_resp.json()["results"])
        for session_id in ids:
            snap = await _get(auth_client, session_id, user=OWNER)
            assert snap["archived"] is False, f"rep {_rep}: second request did not land last"


async def test_single_patch_racing_bulk_keeps_arrival_order(
    auth_client: httpx.AsyncClient,
    archive_hold: _ArchiveHold,
    arrivals: list[list[str]],
) -> None:
    """A single PATCH that arrives while a bulk archive is held lands after it, on that session.

    The bulk request archives two sessions and is held at the first session's write. A single
    unarchive PATCH on the first session arrives meanwhile. The first session must end
    unarchived (the PATCH), and the second, which the bulk request wrote after the hold,
    must end archived.
    """
    s1 = (await _create_session_as(auth_client, "", OWNER))["id"]
    s2 = (await _create_session_as(auth_client, "", OWNER))["id"]
    archive_hold.arm()
    bulk = asyncio.create_task(
        _bulk(
            auth_client,
            [{"session_id": s1, "archived": True}, {"session_id": s2, "archived": True}],
            user=OWNER,
        )
    )
    assert await asyncio.to_thread(archive_hold.reached.wait, 60), "bulk request never wrote"
    base = len(arrivals)
    single = asyncio.create_task(
        auth_client.patch(
            f"/v1/sessions/{s1}", json={"archived": False}, headers={"X-Forwarded-Email": OWNER}
        )
    )
    await _wait_until(lambda: len(arrivals) >= base + 1)
    archive_hold.gate.set()
    bulk_resp, single_resp = await asyncio.gather(bulk, single)
    assert [r["status"] for r in bulk_resp.json()["results"]] == [200, 200]
    assert single_resp.status_code == 200, single_resp.text
    assert (await _get(auth_client, s1, user=OWNER))["archived"] is False
    assert (await _get(auth_client, s2, user=OWNER))["archived"] is True


async def test_patch_without_bulk_fields_takes_no_queue_place(
    auth_client: httpx.AsyncClient, arrivals: list[list[str]]
) -> None:
    """Only a PATCH that sets archived, delete_worktree or project_id joins the session queue.

    A rename or other PATCH skips it, so a runner's silent write-back can't wait behind a
    pending outer PATCH. An archive still joins it.
    """
    session_id = (await _create_session_as(auth_client, "", OWNER))["id"]
    renamed = await auth_client.patch(
        f"/v1/sessions/{session_id}",
        json={"title": "renamed"},
        headers={"X-Forwarded-Email": OWNER},
    )
    assert renamed.status_code == 200, renamed.text
    assert arrivals == []
    archived = await auth_client.patch(
        f"/v1/sessions/{session_id}",
        json={"archived": True},
        headers={"X-Forwarded-Email": OWNER},
    )
    assert archived.status_code == 200, archived.text
    assert arrivals == [[session_id]]
