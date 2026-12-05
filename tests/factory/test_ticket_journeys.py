"""Ticket journeys through HTTP, project access, the service and the database."""

import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from omnigent.factory import ticket_routes, ticket_store, tickets
from omnigent.server import github_pr_status
from omnigent.server.auth import LEVEL_EDIT, LEVEL_MANAGE, LEVEL_READ

# These HTTP journeys reuse the server fixtures after moving under Factory tests.
from tests.server.conftest import _first_party_origin_on_asgi as _first_party_origin_on_asgi
from tests.server.conftest import _sqlite_db_template as _sqlite_db_template
from tests.server.conftest import mock_llm as mock_llm
from tests.server.conftest import runtime_init as runtime_init
from tests.server.routes.test_factory_routes import (
    AS_ALICE,
    AS_BOB,
    _from_agent,
    _project,
    _share,
    _token_only,
)
from tests.server.routes.test_factory_routes import server as server
from tests.server.test_project_access_provider import ALICE, BOB

FINAL = (
    "The login page now works for people on slow connections. The fix preserves their "
    "work when a request fails and lets them continue without starting again. The linked "
    "pull request contains the evidence, and no further action is needed from the user."
)
SECRET = "gh" + "p_" + "Example0123456789abcdef"
pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def board(server: Any, db_uri: str) -> Any:
    client, _, app = await server("factory")
    project = await _project(client, db_uri)
    path = f"/v1/projects/{project}/tickets"

    async def request(
        method: str, suffix: str = "", *, user: Any = AS_ALICE, status: int = 200, **body: Any
    ) -> Any:
        response = await client.request(
            method,
            path + suffix,
            headers=user,
            json=body if method in ("POST", "PATCH", "PUT") else None,
        )
        assert response.status_code == status, response.text
        return response.json() if response.content else None

    return SimpleNamespace(
        request=request, client=client, factory=app.state.factory, project=project, path=path
    )


async def test_shared_roles_hold_their_levels_and_owner_gates(
    board: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    call = board.request
    ticket = "/" + (await call("POST", title="Shared work"))["id"]
    await call("POST", title="Missing source", user=_token_only(ALICE), status=403)
    output = {"type": "pull_request", "url": "https://github.com/example/repo/pull/1"}
    for method, suffix, body in (
        ("POST", "", {"title": "Refused", "unknown": True}),
        ("PATCH", ticket, {"final": "false"}),
        ("POST", ticket + "/comments", {"text": ""}),
        ("PATCH", ticket, {"outputs": [{**output, "type": "link"}]}),
        ("PATCH", ticket, {"outputs": [output] * 11}),
    ):
        await call(method, suffix, status=422, **body)
    for suffix in (
        "?limit=101",
        ticket + "/events?since_position=-1",
        "/lanes?group=other",
        "/counts?group=owner&" + "&".join(f"value=lane{number}" for number in range(9)),
    ):
        await call("GET", suffix, status=422)
    missing = "/" + uuid.uuid4().hex
    for method, suffix, body in (
        ("GET", missing, {}),
        ("PATCH", missing, {"title": "Missing"}),
        ("POST", missing + "/comments", {"text": "Missing"}),
        ("GET", missing + "/events", {}),
        ("GET", missing + "/sessions", {}),
        ("GET", missing + "/related", {}),
        ("GET", missing + "/pull-requests", {}),
    ):
        await call(method, suffix, status=404, **body)
    await call("GET", ticket, user=AS_BOB, status=404)
    for level in (LEVEL_READ, LEVEL_EDIT, LEVEL_MANAGE):
        _share(db_uri, board.project, level)
        await call("GET", ticket, user=AS_BOB)
        expected = 403 if level == LEVEL_READ else 200
        for method, suffix, body in (
            ("POST", "", {"title": "Filed by a collaborator"}),
            ("POST", ticket + "/comments", {"text": "Ready"}),
            ("PATCH", ticket, {"title": "Updated"}),
            ("PATCH", ticket, {}),
        ):
            await call(method, suffix, user=AS_BOB, status=expected, **body)
        response = await board.client.put(
            f"/v1/projects/{board.project}/factory", headers=AS_BOB, json={"enabled": False}
        )
        assert response.status_code == 404
    await call("POST", ticket + "/seen", position=0)
    await call("POST", ticket + "/seen", user=_from_agent(db_uri, ALICE), position=0, status=403)
    board.factory.settings.update(board.project, actor_user_id=ALICE, changes={"enabled": False})
    await call("GET", ticket, status=404)
    _share(db_uri, board.project, LEVEL_READ)
    await call("POST", ":delete-all?dry_run=true", user=AS_BOB, status=403)
    _share(db_uri, board.project, LEVEL_MANAGE)
    before = board.factory.tickets.count_project_tickets(board.project)
    preview = await call("POST", ":delete-all?dry_run=true", user=AS_BOB)
    assert preview == {"deleted": 0, "removed_rows": 0, "remaining": before}
    assert board.factory.tickets.count_project_tickets(board.project) == before
    await call("POST", ":delete-all", user=_from_agent(db_uri, ALICE), status=403)
    for step, expected in ((0, 25), (0.125, 16)):
        calls = []
        ticks = iter(number * step for number in range(100))

        def batch(project: str, calls: list[str] = calls) -> dict[str, int]:
            calls.append(project)
            return {"deleted": 1, "removed_rows": 1, "remaining": 1}

        with monkeypatch.context() as patch:
            patch.setattr(
                ticket_routes, "time", SimpleNamespace(monotonic=lambda ticks=ticks: next(ticks))
            )
            patch.setattr(board.factory.tickets, "delete_project_ticket_batch", batch)
            result = await call("POST", ":delete-all", user=AS_BOB)
        assert len(calls) == result["deleted"] == result["removed_rows"] == expected
        assert result["remaining"] == 1
    assert (await call("POST", ":delete-all", user=AS_BOB))["remaining"] == 0


async def test_ticket_moves_labels_assignees_and_final_updates(board: Any) -> None:
    call = board.request
    identity_path = f"/v1/projects/{board.project}/identities"
    created = await board.client.post(identity_path, headers=AS_ALICE, json={"name": "Builder"})
    assert created.status_code == 200
    role = created.json()["id"]
    labels = [{"key": "assignee", "value": "Builder"}, {"key": "area", "value": "UI"}]
    filed = await call("POST", title="  Ship the fix  ", stage_id="review", labels=labels)
    ticket = "/" + filed["id"]
    assert filed["title"] == "Ship the fix"
    assert filed["stage_id"] == "review" and filed["labels"][0]["identity_id"] == role
    await call("POST", title="Invalid stage", stage_id="missing", status=400)
    await call("PATCH", ticket, final=True, status=400)
    await call("PATCH", ticket, comment=FINAL, final=True, status=400)
    await call("PATCH", ticket, add_labels=[{"key": "kind", "value": "fix"}])
    edited = await call("PATCH", ticket, remove_labels=["area"])
    assert [label["key"] for label in edited["labels"]] == ["assignee", "kind"]
    renamed = await board.client.patch(
        identity_path + "/" + role, headers=AS_ALICE, json={"name": "Maintainer"}
    )
    assert renamed.status_code == 200
    assert (await call("GET", ticket))["labels"][0]["value"] == "Maintainer"
    for changes in (
        {"add_labels": [{"key": f"key{number}"} for number in range(19)]},
        {"add_labels": [{"key": "kind"}], "remove_labels": ["kind"]},
        {"add_labels": [{"key": "duplicate"}, {"key": "duplicate"}]},
    ):
        await call("PATCH", ticket, status=400, **changes)
    await call("POST", ticket + "/comments", text=FINAL, final=True, status=400)
    done = await call("PATCH", ticket, stage_id="done", comment=FINAL, final=True)
    assert done["stage_id"] == "done"
    await call("POST", ticket + "/comments", text="Too short", final=True, status=400)
    events = (await call("GET", ticket + "/events"))["data"]
    assert events[-1]["payload"]["final"] is True
    assert events[-1]["payload"]["audience"] == "human"
    moves = [
        event
        for event in events
        if event["kind"] == "updated" and "stage_id" in event["payload"]["changes"]
    ]
    assert moves[-1]["payload"]["changes"] == {"stage_id": "done"}
    assert (await call("PATCH", ticket, stage_id="open"))["stage_id"] == "open"
    retired = await board.client.post(
        identity_path + "/" + role + "/retire", headers=AS_ALICE, json={"reason": "Finished"}
    )
    assert retired.status_code == 200
    assert (await call("GET", ticket))["labels"][0]["retired"] is True
    await call(
        "POST",
        title="Cannot assign retired work",
        labels=[{"key": "assignee", "value": "Maintainer"}],
        status=400,
    )


async def test_agent_text_is_redacted_and_audited_but_human_text_is_preserved(
    board: Any, db_uri: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO", logger=tickets.__name__)
    call = board.request
    agent = _from_agent(db_uri, ALICE)
    filed = await call(
        "POST",
        user=agent,
        title="Rotate " + SECRET,
        description=SECRET,
        labels=[{"key": "source", "value": SECRET}, {"key": "needs-human", "value": SECRET}],
    )
    ticket = "/" + filed["id"]
    assert SECRET not in repr(filed) and "[REDACTED]" in filed["title"]
    posted = await call(
        "POST", ticket + "/comments", user=agent, text="Replaced " + SECRET, audience="human"
    )
    assert SECRET not in repr(posted) and posted["comment"]["payload"]["redacted"]
    assert any(label["key"] == "needs-human" for label in posted["ticket"]["labels"])
    for key in ("product-ok", "risk-ok", "push-ok", "owner-ok", "approved"):
        value = "a" * 40 if key in ("owner-ok", "approved") else ""
        await call(
            "PATCH", ticket, user=agent, add_labels=[{"key": key, "value": value}], status=403
        )
    edited = await call("PATCH", ticket, user=agent, add_labels=[{"key": "note", "value": SECRET}])
    assert SECRET not in repr(edited)
    changed = await call("PATCH", ticket, user=agent, title=SECRET, description=SECRET)
    assert SECRET not in repr(changed)
    _share(db_uri, board.project, LEVEL_EDIT)
    refreshed = await call(
        "PATCH",
        ticket,
        user=agent,
        add_labels=[{"key": "needs-human", "value": SECRET + "?"}],
        comment=f"@{BOB} please review.",
    )
    assert refreshed["ask"]["responders"] == [BOB]
    assert refreshed["ask"] == (await call("GET", ticket))["ask"]
    events = (await call("GET", ticket + "/events"))["data"]
    assert SECRET not in repr(events) and events[0]["payload"]["redacted"]
    updates = [event for event in events if event["kind"] == "updated"]
    assert updates and all(event["payload"].get("redacted") for event in updates)
    session = uuid.uuid4().hex
    await call("PUT", ticket + "/sessions/" + session, involvement="x" * 501, status=422)
    await call("PUT", ticket + "/sessions/" + session, user=agent, involvement="Used " + SECRET)
    links = (await call("GET", ticket + "/sessions"))["data"]
    assert links[0]["involvement"] == "Used [REDACTED]"
    assert "Stored redacted ticket involvement" in caplog.text and SECRET not in caplog.text
    committed = caplog.text.count("Stored redacted ticket involvement")
    await call(
        "PUT",
        "/" + uuid.uuid4().hex + "/sessions/" + session,
        user=agent,
        involvement=SECRET,
        status=404,
    )
    assert caplog.text.count("Stored redacted ticket involvement") == committed
    mixed = "Ab" * 12 + "0123456789"
    for secret in (SECRET, mixed):
        output = [
            {"type": "pull_request", "url": f"https://git.example.com/group/{secret}/pull/7"}
        ]
        for method, suffix, body in (
            ("PATCH", ticket, {"outputs": output}),
            ("POST", ticket + "/comments", {"text": "Opened", "outputs": output}),
        ):
            await call(method, suffix, user=agent, status=400, **body)
    assert mixed.lower() not in repr((await call("GET", ticket + "/events"))["data"])
    human = await call("POST", ticket + "/comments", text=SECRET)
    assert human["comment"]["payload"]["text"] == SECRET


async def test_search_and_owner_filters_page_at_the_public_maximum(board: Any) -> None:
    call = board.request
    for index in range(101):
        await call("POST", title=f"Login fix {index}", description="Slow connections")
    one = await call("GET", "?limit=1")
    assert len(one["data"]) == 1 and one["next_cursor"]
    page = await call("GET", "?limit=100")
    assert len(page["data"]) == 100 and page["next_cursor"]
    last = await call("GET", "?limit=100&after=" + page["next_cursor"])
    assert len(last["data"]) == 1 and last["next_cursor"] is None
    assert page["data"][0]["id"] != last["data"][0]["id"]
    assert len((await call("GET", "/search?q=login+connections&limit=100"))["data"]) == 100
    assert (await call("GET", "/search?q=login+missing"))["data"] == []
    described = "/" + (await call("POST", title="Different", description="UPPERCASE clue"))["id"]
    assert (await call("GET", "/search?q=UPPERCASE"))["data"][0]["id"] == described[1:]
    await call("GET", "/search?q=%20%20", status=400)
    narrow = await call("GET", "/search?q=login&limit=1")
    assert len(narrow["data"]) == 1 and narrow["next_cursor"]
    owner = await call("GET", "?owner=" + ALICE + "&limit=100")
    assert len(owner["data"]) == 100 and owner["next_cursor"]
    assert (await call("GET", "?owner=missing"))["data"] == []
    await call("GET", "?owner=missing&after=" + owner["next_cursor"], status=400)
    await call("GET", "/search?q=login&after=x:y", status=400)
    await call("GET", "/lanes?group=owner&after=" + "x" * 1401, status=422)


async def test_activity_capacity_preserves_stage_moves_and_final_updates(
    board: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    call = board.request
    monkeypatch.setattr(ticket_store, "TICKET_EVENT_CAP", 8)
    monkeypatch.setattr(ticket_store, "STAGE_MOVE_RESERVE", 3)
    ticket = "/" + (await call("POST", title="Busy ticket"))["id"]
    for index in range(4):
        await call("POST", ticket + "/comments", text=f"Progress {index}")
    await call("POST", ticket + "/comments", text="Too much", status=409)
    await call("PATCH", ticket, stage_id="review", title="Mixed edit", status=409)
    done = await call("PATCH", ticket, stage_id="done", comment=FINAL, final=True)
    assert done["stage_id"] == "done" and done["latest_update"] == FINAL
    assert (await call("PATCH", ticket, stage_id="review"))["stage_id"] == "review"


async def test_outputs_are_distinct_and_activity_cursors_resume_in_both_directions(
    board: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    call = board.request
    ticket = "/" + (await call("POST", title="Link the work"))["id"]
    pr = "https://github.com/example/repo/pull/1"
    outputs = [{"type": "pull_request", "url": url} for url in (pr, pr + "/files")]
    await call("POST", ticket + "/comments", text="Opened the fix", outputs=outputs)
    credential = AsyncMock(return_value=("viewer", None))
    statuses = AsyncMock(return_value=[])
    monkeypatch.setattr(github_pr_status, "viewer_credential", credential)
    monkeypatch.setattr(github_pr_status, "pull_request_statuses", statuses)
    await call(
        "GET", ticket + "/pull-requests/status", user=_from_agent(db_uri, ALICE), status=403
    )
    credential.assert_not_awaited()
    statuses.assert_not_awaited()
    await call("GET", ticket + "/pull-requests/status")
    assert credential.await_args.args[1] == ALICE
    events = (await call("GET", ticket + "/events"))["data"]
    assert [event["kind"] for event in events] == ["created", "comment", "output"]
    assert (await call("GET", ticket + "/pull-requests"))["data"] == [{"url": pr}]
    forward = await call("GET", ticket + "/events?limit=1")
    assert forward["next_cursor"] and forward["data"][0]["position"] == 0
    after = await call("GET", ticket + "/events?since_position=0&limit=1")
    assert after["data"][0]["position"] == 1 and after["next_cursor"]
    resumed = await call("GET", ticket + "/events?after=" + after["next_cursor"])
    assert [event["position"] for event in resumed["data"]] == [2]
    reverse = await call("GET", ticket + "/events?newest_first=true&limit=1")
    assert reverse["data"][0]["position"] == 2 and reverse["next_cursor"]
    monkeypatch.setattr(tickets, "PULL_REQUESTS_MAX", 1)
    await call("PATCH", ticket, outputs=[{"type": "pull_request", "url": pr + "2"}])
    links = await call("GET", ticket + "/pull-requests")
    assert links["next_cursor"]
    assert (await call("GET", ticket + "/pull-requests?after=" + links["next_cursor"]))["data"]
    children = [(await call("POST", title=f"Related {index}"))["id"] for index in range(2)]
    await call("PATCH", ticket, related_ids=[*children, uuid.uuid4().hex])
    await call("GET", ticket + "/related?after=bad", status=400)
    cursor, found = None, []
    for _ in range(3):
        suffix = ticket + "/related?limit=1" + ("&after=" + cursor if cursor else "")
        page = await call("GET", suffix)
        assert len(page["data"]) <= 1
        found += [item["id"] for item in page["data"]]
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert sorted(found) == sorted(children) and cursor is None


@pytest.mark.parametrize("unavailable", [False, True])
@pytest.mark.parametrize("wrapped", [False, True])
async def test_storage_errors_keep_status_retry_advice_and_private_text_separate(
    board: Any,
    monkeypatch: pytest.MonkeyPatch,
    caplog: Any,
    unavailable: bool,
    wrapped: bool,
) -> None:
    from sqlalchemy.exc import StatementError

    from omnigent.db.envelope import EnvelopeCipherUnavailableError, EnvelopeDecodeError

    def fail(*_args: Any, **_kwargs: Any) -> Any:
        error = (EnvelopeCipherUnavailableError if unavailable else EnvelopeDecodeError)(
            "private stored content and key-service details"
        )
        if wrapped:
            raise StatementError("private parameters", "query", {"secret": "private"}, error)
        raise error

    monkeypatch.setattr(tickets, "list_tickets", fail)
    response = await board.client.get(board.path, headers=AS_ALICE)
    assert response.status_code == (503 if unavailable else 500)
    assert response.json()["error"]["code"] == (
        "storage_unavailable" if unavailable else "stored_content_unreadable"
    )
    assert response.headers.get("retry-after") == ("1" if unavailable else None)
    assert "private" not in response.text and "private" not in caplog.text
