"""The Factory beta Slack link: the owner's link routes, the channel claim and the audit."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from omnigent.db import envelope
from omnigent.db.envelope import EnvelopeCipherUnavailableError
from omnigent.db.utils import get_or_create_engine
from omnigent.factory.beta import slack_link
from omnigent.factory.beta.store import WORKSPACE_SCOPE
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.factory.share_provider import SqlProjectShareProvider
from omnigent.server.auth import LEVEL_MANAGE
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests.db.test_envelope import _XorCipher
from tests.factory._beta_helpers import _statements
from tests.server.test_factory_beta import ALICE, BOB, beta_app

CHANNEL = "C0FACTORY"
BOB_HEADERS = {"X-Forwarded-Email": BOB}


@pytest_asyncio.fixture
async def server(
    runtime_init: None, db_uri: str, tmp_path: Path
) -> AsyncIterator[tuple[FastAPI, httpx.AsyncClient]]:
    """A server for people, with Factory on; requests come from Alice unless told otherwise."""
    app = beta_app(db_uri, tmp_path, "factory", people=True)
    transport = httpx.ASGITransport(app=app)
    headers = {"X-Forwarded-Email": ALICE}
    async with httpx.AsyncClient(
        transport=transport, base_url="http://test", headers=headers
    ) as client:
        yield app, client
    app.state.factory.close()


async def _project(client: httpx.AsyncClient, db_uri: str, *, opted_in: bool = True) -> str:
    project = (await client.post("/v1/projects", json={"name": uuid.uuid4().hex})).json()["id"]
    if opted_in:
        settings = SqlAlchemyFactorySettingsStore(db_uri)
        settings.update(project, actor_user_id=ALICE, changes={"enabled": True})
    return project


async def _link(
    client: httpx.AsyncClient, project: str, channel: str = CHANNEL, **headers: str
) -> httpx.Response:
    body = {"channel_id": channel}
    return await client.post(f"/v1/projects/{project}/slack/links", json=body, headers=headers)


def _claim(app: FastAPI, channel: str = CHANNEL) -> dict[str, Any] | None:
    doc = app.state.factory.beta.get_doc(WORKSPACE_SCOPE, slack_link.CLAIM_KIND, channel)
    return None if doc is None else doc.payload


@pytest.mark.asyncio
async def test_only_the_owner_reaches_the_link_routes_and_a_manager_is_refused(
    server: tuple[FastAPI, httpx.AsyncClient], db_uri: str
) -> None:
    app, client = server
    project = await _project(client, db_uri)
    entity = SqlAlchemyProjectStore(db_uri).get(project, user_id=ALICE)
    assert entity is not None
    SqlProjectShareProvider(db_uri).grant(entity, BOB, LEVEL_MANAGE, actor=ALICE)
    links = f"/v1/projects/{project}/slack/links"
    for method, path in (
        ("GET", links),
        ("POST", links),
        ("DELETE", f"{links}/{uuid.uuid4().hex}"),
        ("GET", f"/v1/projects/{project}/slack/audit"),
    ):
        body = {"channel_id": CHANNEL} if method == "POST" else None
        response = await client.request(method, path, json=body, headers=BOB_HEADERS)
        assert response.status_code == 404, (method, path)
    assert _claim(app) is None

    body = {"channel_id": " c0factory ", "team_id": "t0team", "channel_name": "#ops"}
    linked = (await client.post(links, json=body)).json()
    assert linked == {
        "object": "project.slack_link",
        "id": linked["id"],
        "channel_id": CHANNEL,
        "team_id": "T0TEAM",
        "channel_name": "ops",
        "linked_by": ALICE,
        "linked_at": linked["linked_at"],
    }
    # Linking the same channel again returns the link it has.
    assert (await _link(client, project)).json() == linked
    assert (await client.get(links)).json() == {"object": "list", "data": [linked]}
    assert (await client.delete(f"{links}/{linked['id']}")).json()["deleted"] is True
    assert (await client.get(links)).json()["data"] == []
    assert (await client.delete(f"{links}/{linked['id']}")).status_code == 404
    # A direct message's id, free text, and a team id that isn't one are refused.
    for bad in (
        {"channel_id": "D0DIRECT"},
        {"channel_id": "ops chat"},
        {"channel_id": CHANNEL, "team_id": "x"},
    ):
        assert (await client.post(links, json=bad)).status_code == 400


@pytest.mark.asyncio
async def test_a_claim_follows_its_link_through_unlink_and_project_delete(
    server: tuple[FastAPI, httpx.AsyncClient], db_uri: str
) -> None:
    """Each binding names its channel and each claim its binding, so every way a link
    ends frees the channel for another project."""
    app, client = server
    first, second = await _project(client, db_uri), await _project(client, db_uri)

    async def linked(project: str) -> str:
        response = await _link(client, project)
        assert response.status_code == 200, response.text
        binding = app.state.factory.beta.get_doc(
            project, slack_link.BINDING_KIND, response.json()["id"]
        )
        assert binding is not None and binding.payload["channel_id"] == CHANNEL
        claim = _claim(app)
        assert claim is not None and claim["project_id"] == uuid.UUID(project).hex
        return response.json()["id"]

    # The dashed id reaches the same project, and the claim still names it in bare hex.
    binding = await linked(str(uuid.UUID(first)))
    refused = await _link(client, second)
    assert refused.status_code == 409 and first not in refused.text

    # Unlinking frees the channel.
    assert (await client.delete(f"/v1/projects/{first}/slack/links/{binding}")).is_success
    assert _claim(app) is None
    binding = await linked(second)
    assert (await client.delete(f"/v1/projects/{second}/slack/links/{binding}")).is_success

    # So does deleting the project: its claim stays for the sweep to release, and
    # another project takes the channel over meanwhile.
    await linked(first)
    assert (await client.delete(f"/v1/projects/{first}")).is_success
    claim = _claim(app)
    assert claim is not None and claim["project_id"] == first
    await linked(second)


@pytest.mark.asyncio
async def test_a_channel_whose_project_is_gone_is_taken_over_and_audited(
    server: tuple[FastAPI, httpx.AsyncClient], db_uri: str
) -> None:
    app, client = server
    gone, taker = await _project(client, db_uri), await _project(client, db_uri)
    assert (await _link(client, gone)).is_success
    # Delete the project without its Factory cleanup, as happens when Factory is off for
    # its owner at the time.
    assert SqlAlchemyProjectStore(db_uri).delete(gone, user_id=ALICE)

    taken = (await _link(client, taker)).json()["id"]
    claim = _claim(app)
    assert claim is not None and claim["project_id"] == taker

    (event,) = (await client.get(f"/v1/projects/{taker}/slack/audit")).json()["data"]
    assert {key: value for key, value in event.items() if key not in ("id", "created_at")} == {
        "action": "linked",
        "actor": ALICE,
        "binding_id": taken,
        "channel_id": CHANNEL,
        "took_over": True,
    }


@pytest.mark.asyncio
async def test_links_change_nothing_and_answer_503_while_the_cipher_is_unavailable(
    server: tuple[FastAPI, httpx.AsyncClient], db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, client = server
    cipher = _XorCipher()
    monkeypatch.setattr(envelope, "_cipher", cipher)
    holder, taker = await _project(client, db_uri), await _project(client, db_uri)
    binding = (await _link(client, holder)).json()["id"]

    def unavailable(_metadata: dict[str, str], _ciphertext: bytes) -> bytes:
        raise EnvelopeCipherUnavailableError("the key service is down")

    with monkeypatch.context() as patch:
        patch.setattr(cipher, "decrypt", unavailable)
        responses = [
            await _link(client, taker),
            await client.delete(f"/v1/projects/{holder}/slack/links/{binding}"),
        ]
    assert [response.status_code for response in responses] == [503, 503]
    assert all(response.json()["error"]["code"] == "unavailable" for response in responses)
    claim = _claim(app)
    assert claim is not None and claim["project_id"] == holder
    # The same unlink works once the cipher is back.
    assert (await client.delete(f"/v1/projects/{holder}/slack/links/{binding}")).is_success
    assert _claim(app) is None


@pytest.mark.asyncio
async def test_link_changes_are_audited_oldest_first(
    server: tuple[FastAPI, httpx.AsyncClient], db_uri: str
) -> None:
    _, client = server
    project = await _project(client, db_uri)
    binding = (await _link(client, project)).json()["id"]
    await client.delete(f"/v1/projects/{project}/slack/links/{binding}")
    url = f"/v1/projects/{project}/slack/audit"
    pages = [(await client.get(url, params={"limit": 1})).json()]
    pages.append((await client.get(url, params={"after": pages[0]["next_cursor"]})).json())
    events = [event for page in pages for event in page["data"]]
    assert [(event["action"], event["binding_id"]) for event in events] == [
        ("linked", binding),
        ("unlinked", binding),
    ]
    assert {(event["actor"], event["channel_id"]) for event in events} == {(ALICE, CHANNEL)}
    assert pages[1]["next_cursor"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("features", "opted_in"), [("", True), ("factory", False)], ids=["flag-off", "not-opted-in"]
)
async def test_gated_off_link_routes_run_no_beta_statement(
    runtime_init: None, db_uri: str, tmp_path: Path, features: str, opted_in: bool
) -> None:
    app = beta_app(db_uri, tmp_path, features, people=True)
    transport = httpx.ASGITransport(app=app)
    headers = {"X-Forwarded-Email": ALICE}
    async with httpx.AsyncClient(
        transport=transport, base_url="http://test", headers=headers
    ) as client:
        project = await _project(client, db_uri, opted_in=opted_in)
        links = f"/v1/projects/{project}/slack/links"
        with _statements([get_or_create_engine(db_uri)]) as statements:
            responses = [
                await _link(client, project),
                await client.get(links),
                await client.delete(f"{links}/{uuid.uuid4().hex}"),
                await client.get(f"/v1/projects/{project}/slack/audit"),
            ]
    assert [response.status_code for response in responses] == [404] * 4
    assert not any("beta_factory_" in statement for statement in statements)
    assert "beta" not in app.state.factory._stores
    app.state.factory.close()
