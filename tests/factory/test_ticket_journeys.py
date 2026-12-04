"""Ticket journeys through HTTP, project access, the service and the database."""

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from omnigent.factory import ticket_store, tickets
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
)
from tests.server.routes.test_factory_routes import server as server
from tests.server.test_project_access_provider import ALICE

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


async def test_shared_roles_hold_their_levels_and_owner_gates(board: Any, db_uri: str) -> None:
    call = board.request
    ticket = "/" + (await call("POST", title="Shared work"))["id"]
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


async def test_ticket_moves_labels_assignees_and_final_updates(board: Any) -> None:
    call = board.request
    identity_path = f"/v1/projects/{board.project}/identities"
    created = await board.client.post(identity_path, headers=AS_ALICE, json={"name": "Builder"})
    assert created.status_code == 200
    role = created.json()["id"]
    labels = [{"key": "assignee", "value": "Builder"}, {"key": "area", "value": "UI"}]
    filed = await call("POST", title="Ship the fix", stage_id="review", labels=labels)
    ticket = "/" + filed["id"]
    assert filed["stage_id"] == "review" and filed["labels"][0]["identity_id"] == role
    await call("POST", title="Invalid stage", stage_id="missing", status=400)
    await call("PATCH", ticket, add_labels=[{"key": "kind", "value": "fix"}])
    edited = await call("PATCH", ticket, remove_labels=["area"])
    assert [label["key"] for label in edited["labels"]] == ["assignee", "kind"]
    renamed = await board.client.patch(
        identity_path + "/" + role, headers=AS_ALICE, json={"name": "Maintainer"}
    )
    assert renamed.status_code == 200
    assert (await call("GET", ticket))["labels"][0]["value"] == "Maintainer"
    await call("POST", ticket + "/comments", text=FINAL, final=True, status=400)
    done = await call("PATCH", ticket, stage_id="done", comment=FINAL, final=True)
    assert done["stage_id"] == "done"
    events = (await call("GET", ticket + "/events"))["data"]
    assert events[-1]["payload"]["final"] is True
    assert events[-1]["payload"]["audience"] == "human"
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
    board: Any, db_uri: str
) -> None:
    call = board.request
    agent = _from_agent(db_uri, ALICE)
    filed = await call("POST", user=agent, title="Rotate " + SECRET, description=SECRET)
    ticket = "/" + filed["id"]
    assert SECRET not in repr(filed) and "[REDACTED]" in filed["title"]
    posted = await call("POST", ticket + "/comments", user=agent, text="Replaced " + SECRET)
    assert SECRET not in repr(posted) and posted["comment"]["payload"]["redacted"]
    edited = await call("PATCH", ticket, user=agent, add_labels=[{"key": "note", "value": SECRET}])
    assert SECRET not in repr(edited)
    events = (await call("GET", ticket + "/events"))["data"]
    assert SECRET not in repr(events) and events[0]["payload"]["redacted"]
    human = await call("POST", ticket + "/comments", text=SECRET)
    assert human["comment"]["payload"]["text"] == SECRET


async def test_search_and_owner_filters_page_at_the_public_maximum(board: Any) -> None:
    call = board.request
    for index in range(101):
        await call("POST", title=f"Login fix {index}", description="Slow connections")
    page = await call("GET", "?limit=100")
    assert len(page["data"]) == 100 and page["next_cursor"]
    last = await call("GET", "?limit=100&after=" + page["next_cursor"])
    assert len(last["data"]) == 1 and last["next_cursor"] is None
    assert page["data"][0]["id"] != last["data"][0]["id"]
    assert len((await call("GET", "/search?q=login+connections&limit=100"))["data"]) == 100
    assert (await call("GET", "/search?q=login+missing"))["data"] == []
    owner = await call("GET", "?owner=" + ALICE + "&limit=100")
    assert len(owner["data"]) == 100 and owner["next_cursor"]
    assert (await call("GET", "?owner=missing"))["data"] == []
    await call("GET", "?owner=missing&after=" + owner["next_cursor"], status=400)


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
