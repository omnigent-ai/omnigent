"""Board read markers and their cleanup through the project routes."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio
import sqlalchemy as sa

from omnigent.db.db_models import SqlPreference
from omnigent.db.preference_rows import upsert_preference_row
from omnigent.db.utils import get_or_create_engine, make_named_managed_session_maker
from omnigent.factory import seen as seen_module
from omnigent.factory.seen import SEEN_MARKERS_MAX, SeenState, seen_key
from omnigent.factory.share_provider import SqlProjectShareProvider
from omnigent.server.auth import LEVEL_EDIT
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests.server.routes.test_factory_routes import (
    AS_ALICE,
    AS_BOB,
    _from_agent,
    _project,
    _share,
    _token_only,
)
from tests.server.test_factory_access import _app
from tests.server.test_project_access_provider import ALICE, BOB

pytestmark = pytest.mark.asyncio
CAROL = "carol@example.com"
AS_CAROL = {"X-Forwarded-Email": CAROL}


@pytest_asyncio.fixture
async def board(runtime_init: None, db_uri: str, tmp_path: Path) -> AsyncIterator[Any]:
    """A client, Alice's project with Factory on, and its ticket URL."""
    app, _provider = _app(db_uri, tmp_path, "factory")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        project_id = await _project(client, db_uri)
        yield client, project_id, f"/v1/projects/{project_id}/tickets"
    app.state.factory.close()


def _ok(response: Any) -> Any:
    assert response.status_code == 200, response.text
    return response.json()


def _fill_markers(db_uri: str, user_id: str, project_id: str, seen_at: int) -> None:
    """Store the most markers *user_id* can have on the board, all for other tickets."""
    others = SeenState(seen={f"{i:032x}": (0, seen_at) for i in range(SEEN_MARKERS_MAX)})
    write = make_named_managed_session_maker(get_or_create_engine(db_uri), query_name_prefix="t")
    with write("seed_seen") as session:
        upsert_preference_row(
            session, user_id=user_id, key=seen_key(project_id), value=others.serialized()
        )
        session.commit()


async def test_people_mark_what_they_have_read(
    board: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Human markers are private to their reader and bounded by the ticket's latest event."""
    client, project_id, url = board
    _share(db_uri, project_id, LEVEL_EDIT)
    ticket = _ok(await client.post(url, json={"title": "Read me"}, headers=AS_ALICE))["id"]
    read_state = f"/v1/projects/{project_id}/read-state"
    [state] = _ok(await client.get(read_state, headers=AS_BOB))["data"]
    assert (state["unread"], state["seen_position"], state["last_position"]) == (True, None, 0)
    seen = f"{url}/{ticket}/seen"
    for from_agent in (_from_agent(db_uri, BOB), _token_only(BOB)):
        refused = await client.post(seen, json={"position": 0}, headers=from_agent)
        assert refused.status_code == 403, refused.text
    marked = _ok(await client.post(seen, json={"position": 99}, headers=AS_BOB))
    assert marked == {"ticket_id": ticket, "seen_position": 0}
    [state] = _ok(await client.get(read_state, headers=AS_BOB))["data"]
    assert state["unread"] is False
    await client.post(f"{url}/{ticket}/comments", json={"text": "news"}, headers=AS_ALICE)
    [state] = _ok(await client.get(read_state, headers=AS_BOB))["data"]
    assert (state["unread"], state["seen_position"], state["last_position"]) == (True, 0, 1)
    # Alice's state is her own.
    [own] = _ok(await client.get(read_state, headers=AS_ALICE))["data"]
    assert own["seen_position"] is None
    missing = await client.post(
        f"{url}/{uuid.uuid4().hex}/seen", json={"position": 0}, headers=AS_BOB
    )
    assert missing.status_code == 404
    # With the most markers stored, all as new as the one being written or newer, the
    # mark still keeps its own marker and answers with it.
    now = 1_800_000_000
    monkeypatch.setattr(seen_module, "now_epoch", lambda: now)
    for others_at in (now, now + 1000):
        _fill_markers(db_uri, BOB, project_id, others_at)
        marked = _ok(await client.post(seen, json={"position": 1}, headers=AS_BOB))
        assert marked == {"ticket_id": ticket, "seen_position": 1}
        [state] = _ok(await client.get(read_state, headers=AS_BOB))["data"]
        assert (state["unread"], state["seen_position"]) == (False, 1)


async def test_deleting_the_project_removes_everyones_read_state(
    board: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("omnigent.factory.runtime.PROJECT_DELETE_MAX_BATCHES", 1)
    monkeypatch.setattr("omnigent.factory.runtime.SHARED_PROJECT_PAGE", 1)
    monkeypatch.setattr("omnigent.factory.share_provider.DELETE_BATCH", 1)
    client, project_id, url = board
    _share(db_uri, project_id, LEVEL_EDIT)
    project = SqlAlchemyProjectStore(db_uri).get(project_id, user_id=ALICE)
    assert project is not None
    SqlProjectShareProvider(db_uri).grant(project, CAROL, LEVEL_EDIT, actor=ALICE)
    ticket = _ok(await client.post(url, json={"title": "t"}, headers=AS_ALICE))["id"]
    for headers in (AS_ALICE, AS_BOB, AS_CAROL):
        _ok(await client.post(f"{url}/{ticket}/seen", json={"position": 0}, headers=headers))

    def rows() -> int:
        count = sa.select(sa.func.count()).where(SqlPreference.key == f"factory_seen:{project_id}")
        with get_or_create_engine(db_uri).connect() as conn:
            return conn.execute(count).scalar_one()

    assert rows() == 3
    _ok(await client.post(f"/v1/projects/{project_id}/tickets:delete-all", headers=AS_ALICE))
    # Each full share batch commits its cleanup; the owner stays until final deletion.
    for remaining in (2, 1):
        partial = await client.delete(f"/v1/projects/{project_id}", headers=AS_ALICE)
        assert partial.status_code == 409, partial.text
        assert rows() == remaining
        assert SqlAlchemyProjectStore(db_uri).get(project_id, user_id=ALICE) is not None
    deleted = await client.delete(f"/v1/projects/{project_id}", headers=AS_ALICE)
    assert deleted.status_code in (200, 204), deleted.text
    assert rows() == 0


async def test_read_markers_follow_priority_pages_and_reject_other_order_cursors(
    board: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sorted pages keep each reader's markers, including priority zero, through real cursors."""
    client, project_id, url = board
    _share(db_uri, project_id, LEVEL_EDIT)
    monkeypatch.setattr("omnigent.factory.ticket_store.now_epoch", lambda: 1_800_000_000)
    rows = [
        _ok(
            await client.post(
                url, json={"title": f"Level {level}", "priority": level}, headers=AS_ALICE
            )
        )
        for level in (4, 0, 1, 1, 2)
    ]
    stage_id = rows[0]["stage_id"]
    _ok(await client.post(f"{url}/{rows[2]['id']}/seen", json={"position": 0}, headers=AS_BOB))
    reads_url = f"/v1/projects/{project_id}/read-state"
    params: dict[str, Any] = {"stage_id": stage_id, "order": "priority", "limit": 2}
    markers = []
    expected = sorted(rows, key=lambda row: (row["priority"] or 5, -int(row["id"], 16)))
    first_cursor = None
    while True:
        tickets = _ok(await client.get(url, params=params, headers=AS_BOB))
        reads = _ok(await client.get(reads_url, params=params, headers=AS_BOB))
        assert [row["ticket_id"] for row in reads["data"]] == [
            row["id"] for row in tickets["data"]
        ]
        assert reads["next_cursor"] == tickets["next_cursor"]
        markers.extend(reads["data"])
        if reads["next_cursor"] is None:
            break
        first_cursor = first_cursor or reads["next_cursor"]
        params["after"] = reads["next_cursor"]
    assert [row["ticket_id"] for row in markers] == [row["id"] for row in expected]
    assert {row["ticket_id"]: row["unread"] for row in markers} == {
        row["id"]: row["id"] != rows[2]["id"] for row in rows
    }
    default = _ok(
        await client.get(reads_url, params={"stage_id": stage_id, "limit": 2}, headers=AS_BOB)
    )
    for invalid, status in (
        ({"order": "priority"}, 400),
        ({"stage_id": stage_id, "order": "other"}, 422),
        ({"stage_id": stage_id, "after": first_cursor}, 400),
        ({"stage_id": stage_id, "order": "priority", "after": default["next_cursor"]}, 400),
    ):
        response = await client.get(reads_url, params=invalid, headers=AS_BOB)
        assert response.status_code == status, response.text


async def test_priority_read_state_stays_within_its_project(board: Any, db_uri: str) -> None:
    """Priority pagination must never expose tickets from another project in the same stage."""
    client, project_id, url = board
    other_project = await _project(client, db_uri)
    projects = [
        [
            _ok(
                await client.post(
                    ticket_url,
                    json={"title": f"example.com priority {priority}", "priority": priority},
                    headers=AS_ALICE,
                )
            )
            for priority in (0, 1)
        ]
        for ticket_url in (url, f"/v1/projects/{other_project}/tickets")
    ]
    assert projects[0][0]["stage_id"] == projects[1][0]["stage_id"]
    params = {"stage_id": projects[0][0]["stage_id"], "order": "priority", "limit": 1}
    markers = []
    while True:
        page = _ok(
            await client.get(
                f"/v1/projects/{project_id}/read-state", params=params, headers=AS_ALICE
            )
        )
        markers.extend(row["ticket_id"] for row in page["data"])
        if page["next_cursor"] is None:
            break
        params["after"] = page["next_cursor"]
    assert markers == [row["id"] for row in reversed(projects[0])]
