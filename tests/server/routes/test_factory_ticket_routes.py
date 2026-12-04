"""Factory's board routes: tickets, comments, activity, sessions, related, search and the
summary, each behind the Factory gate at its level."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import pytest_asyncio
import sqlalchemy as sa

from omnigent.db.db_models import SqlProjectTicketEvent
from omnigent.factory import ticket_routes, ticket_store, tickets
from omnigent.factory.ticket_store import EventActor, SqlAlchemyProjectTicketStore
from omnigent.server import github_pr_status
from omnigent.server.auth import LEVEL_EDIT, LEVEL_MANAGE, LEVEL_READ
from tests._helpers.statements import recorded_statements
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

SHA = "0123456789abcdef0123456789abcdef01234567"
FINAL = (
    "The login page no longer times out for people on slow connections. We raised the "
    "session timeout and added a retry, so a dropped request now recovers by itself. "
    "Nothing changes for anyone else, and the evidence is in the linked pull request."
)


@pytest_asyncio.fixture
async def board(runtime_init: None, db_uri: str, tmp_path: Path) -> AsyncIterator[Any]:
    """A client and the ticket URL of Alice's project with Factory on."""
    app, _provider = _app(db_uri, tmp_path, "factory")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        project_id = await _project(client, db_uri)
        yield client, project_id, f"/v1/projects/{project_id}/tickets"
    app.state.factory.close()


def _assignee(ticket: dict[str, Any]) -> dict[str, Any]:
    return next(label for label in ticket["labels"] if label["key"] == "assignee")


def _ok(response: Any) -> Any:
    assert response.status_code == 200, response.text
    return response.json()


async def test_cursor_catch_up_reads_only_new_events(board: Any) -> None:
    client, _project, board_url = board
    created = _ok(await client.post(board_url, json={"title": "Slow page"}, headers=AS_ALICE))
    url = f"{board_url}/{created['id']}"
    initial = _ok(await client.get(f"{url}/events", headers=AS_ALICE))["data"]
    for text in ("One", "Two", "Three"):
        _ok(await client.post(f"{url}/comments", json={"text": text}, headers=AS_ALICE))
    params = {"since_position": initial[-1]["position"], "limit": 2}
    page = _ok(await client.get(f"{url}/events", params=params, headers=AS_ALICE))
    assert [event["payload"]["text"] for event in page["data"]] == ["One", "Two"]
    params["after"] = page["next_cursor"]
    final = _ok(await client.get(f"{url}/events", params=params, headers=AS_ALICE))
    assert [event["payload"]["text"] for event in final["data"]] == ["Three"]
    assert final["next_cursor"] is None
    reverse_params = {"since_position": 0, "newest_first": True, "limit": 2}
    reverse = _ok(await client.get(f"{url}/events", params=reverse_params, headers=AS_ALICE))
    assert [event["payload"]["text"] for event in reverse["data"]] == ["Three", "Two"]
    reverse_params["after"] = reverse["next_cursor"]
    earlier = _ok(await client.get(f"{url}/events", params=reverse_params, headers=AS_ALICE))
    assert [event["payload"]["text"] for event in earlier["data"]] == ["One"]
    assert earlier["next_cursor"] is None
    assert (
        await client.get(f"{url}/events?since_position=-1", headers=AS_ALICE)
    ).status_code == 422


async def test_the_board_works_through_its_routes(board: Any, db_uri: str) -> None:
    client, project_id, board = board
    builder = _ok(
        await client.post(
            f"/v1/projects/{project_id}/identities", json={"name": "Builder"}, headers=AS_ALICE
        )
    )
    created = _ok(
        await client.post(
            board,
            json={
                "title": "Fix the login",
                "description": "It times out.",
                "labels": [{"key": "assignee", "value": "builder"}],
            },
            headers=AS_ALICE,
        )
    )
    ticket = f"{board}/{created['id']}"
    assert _assignee(created) == {
        "key": "assignee",
        "value": "Builder",
        "identity_id": builder["id"],
    }
    assert (created["stage_id"], created["ask"]) == ("open", None)
    listed = _ok(await client.get(board, params={"stage_id": "open"}, headers=AS_ALICE))
    assert [item["id"] for item in listed["data"]] == [created["id"]]
    assert listed["object"] == "list" and listed["next_cursor"] is None

    moved = _ok(
        await client.patch(
            ticket,
            json={
                "stage_id": "review",
                "add_labels": [{"key": "kind", "value": "fix"}],
                "comment": "Ready for a look",
            },
            headers=AS_ALICE,
        )
    )
    assert moved["stage_id"] == "review" and moved["latest_update"] == "Ready for a look"
    comment = _ok(await client.post(f"{ticket}/comments", json={"text": "Ok"}, headers=AS_ALICE))
    assert comment["comment"]["payload"] == {"text": "Ok", "audience": "human"}
    events = _ok(await client.get(f"{ticket}/events", headers=AS_ALICE))["data"]
    assert [event["kind"] for event in events] == ["created", "updated", "comment", "comment"]

    # The cursor retains its shape and follows the requested direction.
    newest = _ok(
        await client.get(
            f"{ticket}/events", params={"newest_first": True, "limit": 2}, headers=AS_ALICE
        )
    )
    assert [event["position"] for event in newest["data"]] == [3, 2]
    earlier = _ok(
        await client.get(
            f"{ticket}/events",
            params={"newest_first": True, "limit": 2, "after": newest["next_cursor"]},
            headers=AS_ALICE,
        )
    )
    assert [event["position"] for event in earlier["data"]] == [1, 0]
    assert earlier["next_cursor"] is None
    assert (
        await client.get(f"{ticket}/events", params={"newest_first": True}, headers=AS_BOB)
    ).status_code == 404

    session_id = uuid.uuid4().hex
    linked = _ok(
        await client.put(
            f"{ticket}/sessions/{session_id}", json={"involvement": "fixed it"}, headers=AS_ALICE
        )
    )
    assert linked["involvement"] == "fixed it"
    sessions = _ok(await client.get(f"{ticket}/sessions", headers=AS_ALICE))["data"]
    assert [link["session_id"] for link in sessions] == [session_id]
    for removed in (True, False):
        unlinked = await client.delete(f"{ticket}/sessions/{session_id}", headers=AS_ALICE)
        assert _ok(unlinked) == {"removed": removed}

    other = _ok(await client.post(board, json={"title": "Slow page"}, headers=AS_ALICE))
    await client.patch(ticket, json={"related_ids": [other["id"]]}, headers=AS_ALICE)
    related = _ok(await client.get(f"{ticket}/related", headers=AS_ALICE))["data"]
    assert [item["id"] for item in related] == [other["id"]]
    await client.patch(ticket, json={"related_ids": [other["id"], "f" * 32]}, headers=AS_ALICE)
    page = _ok(await client.get(f"{ticket}/related", params={"limit": 1}, headers=AS_ALICE))
    assert [item["id"] for item in page["data"]] == [other["id"]]
    assert page["next_cursor"] == other["id"]
    last = _ok(
        await client.get(
            f"{ticket}/related",
            params={"after": page["next_cursor"], "limit": 1},
            headers=AS_ALICE,
        )
    )
    assert last["data"] == [] and last["next_cursor"] is None
    found = _ok(await client.get(f"{board}/search", params={"q": "LOGIN"}, headers=AS_ALICE))
    assert [item["id"] for item in found["data"]] == [created["id"]]
    summary = _ok(await client.get(f"{board}/summary", headers=AS_ALICE))["stages"]
    assert {stage["id"]: stage["count"] for stage in summary} == {
        "open": 1,
        "in_progress": 0,
        "review": 1,
        "done": 0,
    }

    # Renaming the role through its route carries its tickets with it.
    renamed = await client.patch(
        f"/v1/projects/{project_id}/identities/{builder['id']}",
        json={"name": "Code Builder"},
        headers=AS_ALICE,
    )
    _ok(renamed)
    assert _assignee(_ok(await client.get(ticket, headers=AS_ALICE)))["value"] == "Code Builder"

    # Raising an ask shows who it waits on.
    asked = _ok(
        await client.patch(
            ticket,
            json={"add_labels": [{"key": "needs-human", "value": "Which?"}]},
            headers=AS_ALICE,
        )
    )
    assert asked["ask"]["question"] == "Which?"
    # Bodies are strict, the service's checks still apply, and unknown tickets aren't found.
    for method, url, body in (
        ("POST", board, {"title": "x", "priority": 1}),
        ("PATCH", ticket, {"final": "yes"}),
        ("POST", f"{ticket}/comments", {"text": ""}),
    ):
        refused = await client.request(method, url, json=body, headers=AS_ALICE)
        assert refused.status_code == 422, (method, url, refused.text)
    invalid = await client.patch(ticket, json={"stage_id": "nope"}, headers=AS_ALICE)
    assert invalid.status_code == 400, invalid.text
    assert (await client.get(f"{board}/{uuid.uuid4().hex}", headers=AS_ALICE)).status_code == 404
    too_many = await client.get(board, params={"limit": 101}, headers=AS_ALICE)
    assert too_many.status_code == 422


async def test_each_board_route_holds_its_level(board: Any, db_uri: str) -> None:
    client, project_id, board = board
    open_ticket = _ok(await client.post(board, json={"title": "Open"}, headers=AS_ALICE))["id"]
    done = _ok(await client.post(board, json={"title": "Done"}, headers=AS_ALICE))["id"]
    await client.patch(f"{board}/{done}", json={"stage_id": "done"}, headers=AS_ALICE)

    async def status(method: str, url: str, body: dict[str, Any] | None = None) -> int:
        return (await client.request(method, url, json=body, headers=AS_BOB)).status_code

    # Without a share the board doesn't exist for Bob.
    assert await status("GET", board) == 404
    _share(db_uri, project_id, LEVEL_READ)
    assert await status("GET", f"{board}/{open_ticket}") == 200
    # Filing and commenting need EDIT, like every other write.
    assert await status("POST", board, {"title": "Mine"}) == 403
    assert await status("POST", f"{board}/{open_ticket}/comments", {"text": "Hi"}) == 403
    assert await status("PATCH", f"{board}/{open_ticket}", {"title": "x"}) == 403
    final = {"text": FINAL, "final": True}
    assert await status("POST", f"{board}/{done}/comments", final) == 403
    session = f"{board}/{open_ticket}/sessions/{uuid.uuid4().hex}"
    assert await status("PUT", session, {}) == 403
    _share(db_uri, project_id, LEVEL_EDIT)
    assert await status("POST", board, {"title": "Mine"}) == 200
    assert await status("POST", f"{board}/{open_ticket}/comments", {"text": "Hi"}) == 200
    assert await status("PATCH", f"{board}/{open_ticket}", {"title": "x"}) == 200
    assert await status("POST", f"{board}/{done}/comments", final) == 200
    assert await status("PUT", session, {}) == 200
    assert (
        await status("PATCH", f"{board}/{open_ticket}", {"add_labels": [{"key": "risk-ok"}]})
        == 403
    )


async def test_sign_offs_for_people_refuse_every_agent_request(board: Any, db_uri: str) -> None:
    client, project_id, board = board
    _share(db_uri, project_id, LEVEL_MANAGE)
    for key, value, person in (
        ("product-ok", "", BOB),
        ("risk-ok", "", BOB),
        ("push-ok", "", BOB),
        ("owner-ok", SHA, ALICE),
        ("approved", SHA, ALICE),
    ):
        ticket = _ok(await client.post(board, json={"title": key}, headers=AS_ALICE))["id"]
        edit = {"add_labels": [{"key": key, "value": value}]}
        for from_agent in (_from_agent(db_uri, person), _token_only(person)):
            refused = await client.patch(f"{board}/{ticket}", json=edit, headers=from_agent)
            assert refused.status_code == 403, (key, refused.text)
        signed = await client.patch(
            f"{board}/{ticket}", json=edit, headers={"X-Forwarded-Email": person}
        )
        assert {"key": key, "value": value} in _ok(signed)["labels"], key


async def test_the_summary_counts_each_stage_up_to_a_bound(
    board: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _project_id, board = board
    for index in range(3):
        _ok(await client.post(board, json={"title": f"t{index}"}, headers=AS_ALICE))
    _ok(await client.post(board, json={"title": "shipped", "stage_id": "done"}, headers=AS_ALICE))
    monkeypatch.setattr(tickets, "SUMMARY_STAGE_COUNT_MAX", 2)
    with recorded_statements(db_uri) as statements:
        summary = _ok(await client.get(f"{board}/summary", headers=AS_ALICE))
    assert summary["stages"][0] == {
        "id": "open",
        "name": "Open",
        "is_complete": False,
        "outcome": None,
        "count": 2,
        "more": True,
    }
    # The default stages end in Done, which delivers.
    assert (summary["delivered"], summary["cancelled"]) == (
        {"count": 1, "more": False},
        {"count": 0, "more": False},
    )
    counted = [statement for statement in statements if "project_tickets" in statement]
    assert len(counted) == 4 and all("LIMIT" in statement.upper() for statement in counted)


@pytest.mark.parametrize("unavailable", [False, True])
@pytest.mark.parametrize("wrapped", [False, True])
async def test_storage_failures_distinguish_damage_from_retryable_outages(
    board: Any,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    unavailable: bool,
    wrapped: bool,
) -> None:
    from sqlalchemy.exc import StatementError

    from omnigent.db.envelope import EnvelopeCipherUnavailableError, EnvelopeDecodeError

    client, _, route = board
    failure = EnvelopeCipherUnavailableError if unavailable else EnvelopeDecodeError

    def fail(*args: Any, **kwargs: Any) -> Any:
        error = failure("private stored content and key-service details")
        if wrapped:
            raise StatementError("private parameters", "query", {"secret": "private"}, error)
        raise error

    monkeypatch.setattr(tickets, "list_tickets", fail)
    response = await client.get(route, headers=AS_ALICE)
    assert response.status_code == (503 if unavailable else 500)
    assert response.json()["error"]["code"] == (
        "storage_unavailable" if unavailable else "stored_content_unreadable"
    )
    assert response.headers.get("retry-after") == ("1" if unavailable else None)
    assert "private" not in response.text and "private" not in caplog.text


@pytest.mark.parametrize(
    ("history_rows", "timed", "interrupted", "expected_removed"),
    [
        pytest.param(400, False, False, 402, id="several-batches"),
        pytest.param(5200, False, False, 5000, id="batch-cap"),
        pytest.param(400, True, False, 400, id="time-budget"),
        pytest.param(400, False, True, 200, id="second-batch-failure"),
    ],
)
async def test_cleanup_commits_short_batches_with_request_limits(
    board: Any,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    history_rows: int,
    timed: bool,
    interrupted: bool,
    expected_removed: int,
) -> None:
    client, project_id, board_url = board
    ticket = _ok(await client.post(board_url, json={"title": "Large history"}, headers=AS_ALICE))
    store = SqlAlchemyProjectTicketStore(db_uri)
    with store._session("seed_cleanup_history") as session:
        session.execute(
            sa.insert(SqlProjectTicketEvent),
            [
                {
                    "workspace_id": 0,
                    "project_id": project_id,
                    "ticket_id": ticket["id"],
                    "id": uuid.uuid4().hex,
                    "position": index + 1,
                    "kind": 2,
                    "payload": {},
                    "created_at": 0,
                    "notification_state": 0,
                }
                for index in range(history_rows)
            ],
        )
    cleanup_url = f"{board_url}:delete-all"
    # Each completed batch advances the clock by a second, without sleeping.
    elapsed = iter([0.0, 1.0, 2.0])
    clock = SimpleNamespace(monotonic=lambda: next(elapsed) if timed else 0.0)
    with monkeypatch.context() as patch:
        patch.setattr(ticket_routes, "time", clock, raising=False)
        if interrupted:
            delete_batch = SqlAlchemyProjectTicketStore.delete_project_ticket_batch
            calls = 0

            def fail_second_batch(self: Any, project: str) -> dict[str, int]:
                nonlocal calls
                calls += 1
                if calls == 2:
                    raise RuntimeError("second batch failed")
                return delete_batch(self, project)

            patch.setattr(
                SqlAlchemyProjectTicketStore, "delete_project_ticket_batch", fail_second_batch
            )
            with pytest.raises(RuntimeError, match="second batch failed"):
                await client.post(cleanup_url, headers=AS_ALICE)
        else:
            progress = _ok(await client.post(cleanup_url, headers=AS_ALICE))
            assert progress == {
                "deleted": int(expected_removed == history_rows + 2),
                "removed_rows": expected_removed,
                "remaining": int(expected_removed < history_rows + 2),
            }
    # A separate session observes the earlier commits, including after an error.
    with store._session("count_cleanup_history") as session:
        remaining_events = session.scalar(
            sa.select(sa.func.count())
            .select_from(SqlProjectTicketEvent)
            .where(SqlProjectTicketEvent.project_id == project_id)
        )
    assert remaining_events == max(0, history_rows + 1 - expected_removed)
    remaining_rows = history_rows + 2 - expected_removed
    assert _ok(await client.post(cleanup_url, headers=AS_ALICE)) == {
        "deleted": int(remaining_rows > 0),
        "removed_rows": remaining_rows,
        "remaining": 0,
    }


@pytest.mark.parametrize("batch_seconds", [0.0, 0.125])
async def test_legacy_cleanup_capacity_depends_on_batch_time(
    board: Any, monkeypatch: pytest.MonkeyPatch, batch_seconds: float
) -> None:
    client, _project_id, board_url = board
    # Simulate a large history so this protocol test does not need millions of DB rows.
    rows_left = 2_500_000
    batch_calls = 0
    elapsed = 0.0

    def delete_batch(self: Any, project_id: str) -> dict[str, int]:
        nonlocal rows_left, batch_calls, elapsed
        elapsed += batch_seconds
        removed = min(200, rows_left)
        rows_left -= removed
        batch_calls += 1
        return {
            "deleted": int(rows_left == 0),
            "removed_rows": removed,
            "remaining": int(rows_left > 0),
        }

    monkeypatch.setattr(SqlAlchemyProjectTicketStore, "delete_project_ticket_batch", delete_batch)
    monkeypatch.setattr(
        ticket_routes, "time", SimpleNamespace(monotonic=lambda: elapsed), raising=False
    )
    removed_rows = 0
    deleted = 0
    for _ in range(500):
        progress = _ok(await client.post(f"{board_url}:delete-all", headers=AS_ALICE))
        assert progress["removed_rows"] == (5_000 if batch_seconds == 0 else 3_200)
        removed_rows += progress["removed_rows"]
        deleted += progress["deleted"]
        if progress["remaining"] == 0:
            break
    if batch_seconds == 0:
        assert removed_rows == 2_500_000
        assert rows_left == 0
        assert deleted == 1
        assert batch_calls == 12_500
    else:
        # Sixteen batches reach the two-second cutoff, so 500 requests leave work to retry.
        assert removed_rows == 1_600_000
        assert rows_left == 900_000
        assert deleted == 0
        assert batch_calls == 8_000


async def test_filtered_reads_page_lanes_and_counts_through_their_routes(
    board: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, project_id, board = board
    settings = _ok(await client.get(f"/v1/projects/{project_id}/factory", headers=AS_ALICE))
    # This server filters and groups by owner, which it compares exactly.
    assert settings["ticket_filters"] is True
    assert settings["ticket_filter_groups"] == ["owner"]
    with monkeypatch.context() as patch:
        patch.setattr(
            ticket_store.SqlAlchemyProjectTicketStore,
            "owner_comparisons_exact",
            lambda self: False,
        )
        inexact = _ok(await client.get(f"/v1/projects/{project_id}/factory", headers=AS_ALICE))
        assert inexact["ticket_filter_groups"] == []
        for path, params in (
            ("", [("owner", ALICE)]),
            ("/lanes", [("group", "owner")]),
            ("/counts", [("group", "owner"), ("value", ALICE)]),
        ):
            refused = await client.get(board + path, params=params, headers=AS_ALICE)
            assert refused.status_code == 409 and "owner" in refused.text, path
        # Unfiltered lists don't compare owners, so they still answer.
        assert (await client.get(board, headers=AS_ALICE)).status_code == 200
    # A viewer reads the lanes; without a share the board doesn't exist.
    assert (await client.get(f"{board}/lanes?group=owner", headers=AS_BOB)).status_code == 404
    _share(db_uri, project_id, LEVEL_READ)
    assert (await client.get(f"{board}/lanes?group=owner", headers=AS_BOB)).status_code == 200
    _share(db_uri, project_id, LEVEL_EDIT)
    for title, headers in (("a1", AS_ALICE), ("a2", AS_ALICE), ("b1", AS_BOB)):
        _ok(await client.post(board, json={"title": title}, headers=headers))
    SqlAlchemyProjectTicketStore(db_uri).create_ticket(
        project_id,
        title="nobody",
        description="",
        stage_id="open",
        actor=EventActor(user_id=ALICE),
        requested_by=None,
    )

    first = _ok(await client.get(board, params={"owner": ALICE, "limit": 1}, headers=AS_ALICE))
    cursor = first["next_cursor"]
    rest = _ok(await client.get(board, params={"owner": ALICE, "after": cursor}, headers=AS_ALICE))
    assert len(first["data"] + rest["data"]) == 2 and rest["next_cursor"] is None
    other = await client.get(board, params={"owner": "", "after": cursor}, headers=AS_ALICE)
    assert other.status_code == 400 and "different filter" in other.text
    nul = await client.get(board, params={"owner": "a\x00b"}, headers=AS_ALICE)
    assert nul.status_code == 400 and "not a user id" in nul.text
    # The sub-paths aren't read as ticket ids, and repeated values reach the service.
    nobody = {"value": "", "no_value": True}
    lanes = _ok(await client.get(f"{board}/lanes", params={"group": "owner"}, headers=AS_ALICE))
    assert lanes["lanes"] == [{"value": ALICE}, {"value": BOB}, nobody]
    assert lanes["has_more"] is False and lanes["next_cursor"] is None
    stale = await client.get(
        f"{board}/lanes", params={"group": "owner", "after": "l1.other.YnVn"}, headers=AS_ALICE
    )
    assert stale.status_code == 400 and "different group" in stale.text
    # Omitted is no filter, present but empty is "no owner", and "none" is a user id.
    for params, titles in (
        ({}, ["a1", "a2", "b1", "nobody"]),
        ({"owner": ""}, ["nobody"]),
        ({"owner": "none"}, []),
    ):
        listed = _ok(await client.get(board, params=params, headers=AS_ALICE))["data"]
        assert sorted(ticket["title"] for ticket in listed) == titles, params
    counts = _ok(
        await client.get(
            f"{board}/counts",
            params=[("group", "owner"), ("value", ALICE), ("value", "")],
            headers=AS_ALICE,
        )
    )
    assert [lane["value"] for lane in counts["lanes"]] == [ALICE, ""]
    assert counts["lanes"][0]["stages"][0] == {"id": "open", "count": 2, "more": False}
    # Only owner is a group; a count names its values, at most eight.
    for path, params in (
        ("lanes", [("group", "stage")]),
        ("lanes", [("group", "assignee")]),
        ("lanes", [("group", "kind")]),
        ("counts", [("group", "kind"), ("value", "bug")]),
        ("counts", [("group", "owner")]),
        ("counts", [("group", "owner"), *[("value", f"u{n}@example.com") for n in range(9)]]),
    ):
        refused = await client.get(f"{board}/{path}", params=params, headers=AS_ALICE)
        assert refused.status_code == 422, (path, params)
    # One lane a page: next_cursor round-trips through the query string to the last page.
    with monkeypatch.context() as patch:
        patch.setattr(ticket_store, "FILTER_LANES_MAX", 1)
        first = _ok(
            await client.get(f"{board}/lanes", params={"group": "owner"}, headers=AS_ALICE)
        )
        last = _ok(
            await client.get(
                f"{board}/lanes",
                params={"group": "owner", "after": first["next_cursor"]},
                headers=AS_ALICE,
            )
        )
    assert first["lanes"] == [{"value": ALICE}] and first["has_more"] is True
    assert last["lanes"] == [{"value": BOB}, nobody] and last["next_cursor"] is None
    too_long = await client.get(
        f"{board}/lanes", params={"group": "owner", "after": "x" * 1401}, headers=AS_ALICE
    )
    assert too_long.status_code == 422


PR = "https://github.com/example/repo/pull/7"
OTHER_PR = "https://gitlab.example.com/group/repo/-/merge_requests/3"


def _pull_requests(*urls: str) -> list[dict[str, str]]:
    return [{"type": "pull_request", "url": url} for url in urls]


async def test_outputs_link_a_tickets_pull_requests_once_each(
    board: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _project_id, board = board
    ticket = (
        f"{board}/{_ok(await client.post(board, json={'title': 'Ship'}, headers=AS_ALICE))['id']}"
    )
    links = f"{ticket}/pull-requests"
    assert _ok(await client.get(links, headers=AS_ALICE)) == {
        "object": "list",
        "data": [],
        "next_cursor": None,
    }
    # A comment adds its pull requests in canonical form, each once, deep links included.
    outputs = _pull_requests(
        f"{PR}/files?w=1#diff",
        PR.replace("github.com", "GitHub.com"),
        "https://github.com/Example/Repo/pull/7/changes",
        f"https://github.com/EXAMPLE/REPO/pull/7/commits/{'a' * 40}",
    )
    body = {"text": "Opened the fix", "outputs": outputs}
    _ok(await client.post(f"{ticket}/comments", json=body, headers=AS_ALICE))
    # An edit adds them without a comment.
    edit = {"outputs": _pull_requests(OTHER_PR)}
    edited = _ok(await client.patch(ticket, json=edit, headers=AS_ALICE))
    assert edited["latest_update"] == "Linked a pull request"
    events = _ok(await client.get(f"{ticket}/events", headers=AS_ALICE))["data"]
    assert [(event["kind"], event["payload"].get("url")) for event in events] == [
        ("created", None),
        ("comment", None),
        ("output", PR),
        ("output", OTHER_PR),
    ]

    with recorded_statements(db_uri) as statements:
        listed = _ok(await client.get(links, headers=AS_ALICE))
    assert listed == {
        "object": "list",
        "data": [{"url": OTHER_PR}, {"url": PR}],
        "next_cursor": None,
    }
    reads = [statement for statement in statements if "project_ticket_events" in statement]
    assert len(reads) == 1 and "LIMIT" in reads[0].upper()

    for url in (
        "https://example.com/docs",
        "https://me:pw@github.com/a/b/pull/1",
        "ftp://x/pull/1",
    ):
        refused = await client.post(
            f"{ticket}/comments",
            json={"text": "x", "outputs": _pull_requests(url)},
            headers=AS_ALICE,
        )
        assert refused.status_code == 400, (url, refused.text)
    for outputs in ([{"type": "link", "url": PR}], _pull_requests(*[PR] * 11)):
        refused = await client.patch(ticket, json={"outputs": outputs}, headers=AS_ALICE)
        assert refused.status_code == 422, refused.text
    assert len(_ok(await client.get(f"{ticket}/events", headers=AS_ALICE))["data"]) == 4

    async def pages() -> list[list[str]]:
        found, after = [], None
        while True:
            params = {"after": after} if after is not None else {}
            page = _ok(await client.get(links, params=params, headers=AS_ALICE))
            found.append([link["url"] for link in page["data"]])
            if (after := page["next_cursor"]) is None:
                return found

    # A page holds at most PULL_REQUESTS_MAX links and continues only when its read found
    # one more.
    monkeypatch.setattr(tickets, "PULL_REQUESTS_MAX", 1)
    assert await pages() == [[OTHER_PR], [PR]]
    # A page reads a bounded window of outputs, so a link repeated many times doesn't hide
    # an older one: it's on a later page.
    monkeypatch.setattr(tickets, "PULL_REQUESTS_MAX", 20)
    monkeypatch.setattr(tickets, "EVENT_PAGE_MAX", 2)
    for _ in range(2):
        repeat = {"outputs": _pull_requests(OTHER_PR)}
        _ok(await client.patch(ticket, json=repeat, headers=AS_ALICE))
    assert await pages() == [[OTHER_PR], [OTHER_PR, PR], []]
    for cursor in ("x", "\u00b2"):
        refused = await client.get(links, params={"after": cursor}, headers=AS_ALICE)
        assert refused.status_code == 400, (cursor, refused.text)


async def test_pull_request_status_reads_as_the_viewer_and_holds_the_board_level(
    board: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, project_id, board = board
    ticket = (
        f"{board}/{_ok(await client.post(board, json={'title': 'Ship'}, headers=AS_ALICE))['id']}"
    )
    edit = {"outputs": _pull_requests(PR, OTHER_PR)}
    _ok(await client.patch(ticket, json=edit, headers=AS_ALICE))
    asked: list[tuple[list[str], str, str | None]] = []

    async def credential(_state: Any, user_id: str | None) -> tuple[str, str | None]:
        return f"user:{user_id}", f"token-for-{user_id}"

    async def statuses(urls: list[str], *, scope: str, token: str | None) -> list[Any]:
        asked.append((list(urls), scope, token))
        # GitHub showed only the first; the other keeps a plain link.
        return [{"url": PR, "state": "MERGED"}]

    monkeypatch.setattr(github_pr_status, "viewer_credential", credential)
    monkeypatch.setattr(github_pr_status, "pull_request_statuses", statuses)
    status_path = f"{ticket}/pull-requests/status"
    expected = {"object": "list", "data": [{"url": PR, "state": "MERGED"}]}
    assert _ok(await client.get(status_path, headers=AS_ALICE)) == expected
    assert asked == [([OTHER_PR, PR], f"user:{ALICE}", f"token-for-{ALICE}")]

    # Bob reads only once shared, as himself, and adding outputs still needs EDIT.
    for path in (f"{ticket}/pull-requests", status_path):
        assert (await client.get(path, headers=AS_BOB)).status_code == 404
    _share(db_uri, project_id, LEVEL_READ)
    assert _ok(await client.get(status_path, headers=AS_BOB)) == expected
    assert asked[-1] == ([OTHER_PR, PR], f"user:{BOB}", f"token-for-{BOB}")
    comment = {"text": "Mine", "outputs": _pull_requests(PR)}
    assert (
        await client.post(f"{ticket}/comments", json=comment, headers=AS_BOB)
    ).status_code == 403
    unknown = f"{board}/{uuid.uuid4().hex}/pull-requests"
    assert (await client.get(unknown, headers=AS_ALICE)).status_code == 404
    # Agents list the links but don't read GitHub through the server as their user.
    agent = _from_agent(db_uri, ALICE)
    assert (await client.get(f"{ticket}/pull-requests", headers=agent)).status_code == 200
    assert (await client.get(status_path, headers=agent)).status_code == 403
    assert len(asked) == 2
