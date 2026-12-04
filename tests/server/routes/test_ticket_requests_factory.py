"""``GET /v1/inbox/ticket-requests`` for projects with Factory on and off.

A Factory project's tickets carry Factory's own asks: who they're routed to is what
Factory recorded when the ask was raised. The Inbox lists those, links them to the
project, and answers them through Factory's route; a feature-board project's asks
are listed as before.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest_asyncio

from omnigent.factory import tickets
from omnigent.factory.access import FactoryCaller
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.server.auth import LEVEL_EDIT, LEVEL_MANAGE
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests.server.test_factory_access import _app
from tests.server.test_project_access_provider import ALICE, BOB

PATH = "/v1/inbox/ticket-requests"
CAROL = "carol@example.com"


def _as(user: str) -> dict[str, str]:
    return {"X-Forwarded-Email": user}


@pytest_asyncio.fixture
async def server(runtime_init: None, db_uri: str, tmp_path: Path) -> AsyncIterator[Any]:
    app, _provider = _app(db_uri, tmp_path, "factory")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        yield app, client
    app.state.factory.close()


async def _requests(client: httpx.AsyncClient, user: str) -> list[dict[str, Any]]:
    response = await client.get(PATH, headers=_as(user))
    assert response.status_code == 200, response.text
    return [item for item in response.json()["data"] if item["reason"] != "answered"]


async def _project(client: httpx.AsyncClient, name: str) -> str:
    """Alice's project, shared with Bob and Carol as members, with Bob as its product
    approver from the feature board."""
    created = await client.post("/v1/projects", json={"name": name}, headers=_as(ALICE))
    assert created.status_code == 200, created.text
    project_id = created.json()["id"]
    for user in (BOB, CAROL):
        shared = await client.post(
            f"/v1/projects/{project_id}/shares", json={"user_id": user}, headers=_as(ALICE)
        )
        assert shared.status_code == 200, shared.text
    configured = await client.patch(
        f"/v1/projects/{project_id}",
        json={"config": {"product_approvers": [BOB]}},
        headers=_as(ALICE),
    )
    assert configured.status_code == 200, configured.text
    return project_id


def _factory(db_uri: str, project_id: str, *, enabled: bool) -> None:
    SqlAlchemyFactorySettingsStore(db_uri).update(
        project_id, actor_user_id=ALICE, changes={"enabled": enabled}
    )


def _entity(db_uri: str, project_id: str) -> Any:
    project = SqlAlchemyProjectStore(db_uri).get(project_id, user_id=ALICE)
    assert project is not None
    return project


def _carols_feature_awaiting_product_ok(app: Any, db_uri: str, project_id: str) -> str:
    """Carol's feature ticket, with Carol asking for its product-ok through Factory."""
    project = _entity(db_uri, project_id)
    factory, carol = app.state.factory, FactoryCaller(CAROL, project, LEVEL_EDIT)
    ticket = tickets.create_ticket(factory, carol, title="Carol's feature")
    tickets.update_ticket(
        factory,
        FactoryCaller(ALICE, project, LEVEL_MANAGE),
        ticket["id"],
        add_labels=[{"key": "kind", "value": "feature"}],
    )
    tickets.update_ticket(
        factory, carol, ticket["id"], add_labels=[{"key": "needs-human", "value": "product-ok?"}]
    )
    return ticket["id"]


def _asks(page: list[dict[str, Any]], ticket_id: str) -> list[dict[str, Any]]:
    return [item for item in page if item["ticket_id"] == ticket_id]


async def test_a_factory_ask_reaches_only_the_people_factory_routed_it_to(
    server: Any, db_uri: str
) -> None:
    """Regression: a product approver left over from the feature board got Factory's
    product-ok ask in their Inbox, though Factory routed it only to the owner and
    refuses that person's sign-off."""
    app, client = server
    project_id = await _project(client, "Factory board")
    _factory(db_uri, project_id, enabled=True)
    ticket_id = _carols_feature_awaiting_product_ok(app, db_uri, project_id)

    (ask,) = _asks(await _requests(client, ALICE), ticket_id)
    assert _asks(await _requests(client, BOB), ticket_id) == []
    assert (ask["board"], ask["reason"], ask["ask_kind"]) == ("factory", "product-ok", "sign-off")
    assert ask["responders"] == [ALICE]
    assert (ask["question"], ask["raised_by_user_id"]) == ("product-ok?", CAROL)
    assert ask["stage"]["id"] and ask["stage"]["name"]
    assert ask["ask_position"] is not None


async def test_a_factory_question_reaches_the_person_it_mentions(server: Any, db_uri: str) -> None:
    """Regression: the Inbox dropped an owner's @mention question Factory routed."""
    app, client = server
    project_id = await _project(client, "Factory board")
    _factory(db_uri, project_id, enabled=True)
    project = _entity(db_uri, project_id)
    alice = FactoryCaller(ALICE, project, LEVEL_MANAGE)
    ticket = tickets.create_ticket(app.state.factory, alice, title="Pick a branch")
    tickets.update_ticket(
        app.state.factory,
        alice,
        ticket["id"],
        add_labels=[{"key": "needs-human", "value": "@Bob which branch?"}],
    )

    (ask,) = _asks(await _requests(client, BOB), ticket["id"])
    assert (ask["board"], ask["reason"], ask["ask_kind"]) == ("factory", "owner", "question")
    assert ask["question"] == "@Bob which branch?"
    assert _asks(await _requests(client, ALICE), ticket["id"]) == []


async def test_a_feature_board_project_keeps_its_own_routing(server: Any, db_uri: str) -> None:
    """With Factory off, the board's product approver still gets the ask, as before."""
    app, client = server
    project_id = await _project(client, "Feature board")
    _factory(db_uri, project_id, enabled=True)
    ticket_id = _carols_feature_awaiting_product_ok(app, db_uri, project_id)
    _factory(db_uri, project_id, enabled=False)

    (bobs,) = _asks(await _requests(client, BOB), ticket_id)
    assert (bobs["board"], bobs["reason"]) == ("board", "product-ok")
    assert bobs["responders"] == [ALICE, BOB]


async def test_switching_factory_moves_an_ask_between_boards_without_doubling_it(
    server: Any, db_uri: str
) -> None:
    app, client = server
    project_id = await _project(client, "Switched")
    _factory(db_uri, project_id, enabled=True)
    ticket_id = _carols_feature_awaiting_product_ok(app, db_uri, project_id)

    for enabled, board, responders in (
        (True, "factory", [ALICE]),
        (False, "board", [ALICE, BOB]),
        (True, "factory", [ALICE]),
    ):
        _factory(db_uri, project_id, enabled=enabled)
        (ask,) = _asks(await _requests(client, ALICE), ticket_id)
        assert (ask["board"], ask["responders"]) == (board, responders)
        assert len(_asks(await _requests(client, BOB), ticket_id)) == (0 if enabled else 1)
